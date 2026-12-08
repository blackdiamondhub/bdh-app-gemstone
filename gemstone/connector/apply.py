"""Writes to the lights themselves: the only module that plays, powers or dims a controller.

Called by ``write.py`` for a hub command (after ``ap.preflight``) and by the
worker's automations (``cause="connector_schedule"``).

Anyone but an admin who turns lights on (power, play, a "Show on house"
preview, an undo back to on) gets the guest off-time for each controller it
turned on (:func:`_guest_keep_on`), armed before the write: a controller
already held to an earlier time keeps it.
"""

from __future__ import annotations

import copy
import datetime as dt
import threading
import uuid

from bdh_sdk.storage import app_state

from . import cloud, send
from .core import (
    APP,
    NIGHT_ENDS,
    Forbidden,
    Invalid,
    _autopilot_off_due,
    _clamp,
    _local_now,
    _mark_playing,
    _morning,
    _next_at,
    _pattern_cls,
    _resolve,
    _settings,
    all_until_rules,
    arm_until,
    change_dark,
    check_ids,
    clear_dark_if,
    clear_until_if,
    controllers,
    dark,
    drop_until,
    guest_deadline,
    log_command,
    logger,
    names,
    pattern_from_spec,
    record_play,
    rule_live,
    state,
    until_rules,
)

_undo: dict[str, list[dict]] = {}


_undo_order: list[str] = []


_undo_lock = threading.Lock()


def _snapshot(ids) -> list[dict]:
    out = []
    for cid in ids:
        try:
            s = state(cid)
        except cloud.CloudError:
            continue
        out.append({"id": cid, "on": s["on"], "raw": s["raw"]})
    return out


def _restore(snapshot) -> None:
    """Put each controller back with one write: off if it was off, else what it was playing."""
    Pattern = _pattern_cls()
    for item in snapshot:
        cid = item["id"]
        if not item["on"]:
            send.write(lambda c, cid=cid: c.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
        elif item.get("raw"):
            send.write(lambda c, cid=cid, raw=item["raw"]: c.play_pattern(cid, Pattern.from_api(copy.deepcopy(raw))),
                       invalidate=(f"state:{cid}",), cid=cid)
            _mark_playing({cid: item["raw"].get("id")})


def _keep_undo(snapshot) -> str:
    token = uuid.uuid4().hex
    with _undo_lock:
        _undo[token] = snapshot
        _undo_order.append(token)
        while len(_undo_order) > 20:
            _undo.pop(_undo_order.pop(0), None)
    return token


def _play(ids, pattern) -> None:
    for cid in ids:
        send.write(lambda c, cid=cid: c.play_pattern(cid, pattern), invalidate=(f"state:{cid}",), cid=cid)
    _mark_playing({cid: getattr(pattern, "id", None) for cid in ids})


def play(ids, ref, *, admin: bool, brightness=None, now=None) -> dict:
    """Play ``ref`` on ``ids``; ``brightness`` (1-100 %) overrides the pattern's own."""
    ids = check_ids(ids)
    pattern = _resolve(ref)
    if brightness is not None:
        pattern.brightness = round(_clamp(brightness, 1, 100, "brightness") * 255 / 100)
        if pattern.raw:  # to_api() sends raw as-is
            pattern.raw = dict(pattern.raw, brightness=pattern.brightness)
    snapshot = _snapshot(ids)
    if not admin:
        _guest_keep_on(ids, now)
    _play(ids, pattern)
    log_command("play", ids, pattern=pattern.name)
    _end_dark(ids)
    record_play(getattr(pattern, "id", None))
    return {"undo": _keep_undo(snapshot), "name": pattern.name, "on": names(ids)}


def undo(token: str, *, admin: bool, now=None) -> dict:
    with _undo_lock:
        snapshot = _undo.pop(str(token), None)
    if snapshot is None:
        raise Invalid("nothing to undo")
    back_on = [s["id"] for s in snapshot if s["on"] and s.get("raw")]
    if back_on and not admin:
        _guest_keep_on(back_on, now)
    _restore(snapshot)
    log_command("undo", [s["id"] for s in snapshot])
    return {"restored": [s["id"] for s in snapshot]}


def live(ids, spec, *, admin: bool, start: bool = False, now=None) -> dict:
    """Push the design being edited straight to the lights.

    ``start`` marks the first push of a "Show on house" try: what the lights
    were doing is kept so "Back" (``undo``) can put it back, including off.
    """
    ids = check_ids(ids)
    pattern = pattern_from_spec(spec, pattern_id=str(uuid.uuid4()))
    snapshot = _snapshot(ids) if start else None
    if not admin:
        _guest_keep_on(ids, now)
    _play(ids, pattern)
    log_command("live", ids, pattern=pattern.name or None)
    _end_dark(ids)
    out = {"on": names(ids)}
    if snapshot is not None:
        out["undo"] = _keep_undo(snapshot)
    return out


def power(ids, on: bool, *, admin: bool, now=None) -> dict:
    ids = check_ids(ids)
    if on and not admin:
        _guest_keep_on(ids, now)
    for cid in ids:
        send.write(lambda c, cid=cid: c.set_on_state(cid, bool(on)), invalidate=(f"state:{cid}",), cid=cid)
    log_command("on" if on else "off", ids)
    if on:
        _end_dark(ids)
    if not on:
        _drop_until(ids)
    return {"on": bool(on)}


def brightness(ids, pct) -> dict:
    """Replay each controller's current pattern at ``pct`` percent.

    Controllers that are off are left off: replaying a pattern turns a
    controller on, and a brightness nudge mustn't do that.
    """
    ids = check_ids(ids)
    pct = _clamp(pct, 1, 100, "brightness")
    level = round(pct * 255 / 100)
    Pattern = _pattern_cls()
    changed = []
    for cid in ids:
        current = state(cid)
        raw = current["raw"]
        if not raw or not current["on"]:
            continue
        raw = dict(raw, brightness=level)
        send.write(lambda c, cid=cid, raw=raw: c.play_pattern(cid, Pattern.from_api(raw)),
                    invalidate=(f"state:{cid}",), cid=cid)
        changed.append(cid)
    if changed:
        log_command("brightness", changed, level=round(pct))
    return {"brightness": level, "changed": changed}


def set_until(ids, hhmm, *, admin: bool, now=None) -> dict | None:
    """Keep ``ids`` on until ``hhmm`` (next occurrence), then turn them off.

    Guests are held to :func:`guest_deadline` and can't clear the limit.
    """
    ids = check_ids(ids)
    now = _local_now(now)
    if hhmm in (None, ""):
        if not admin:
            raise Forbidden("Guests can't remove the time limit")
        send.take()
        _drop_until(ids)
        return None
    at = _next_at(hhmm, now)
    if not admin:
        at = min(at, guest_deadline(now))
    send.take()
    # Per controller: a fresh rule replaces that controller's old one (and only that one).
    arm_until(ids, at, now, guest=not admin, keep_earlier=False)
    return {"at": at.isoformat(), "from": now.isoformat(), "guest": not admin, "ids": ids}


def _guest_keep_on(ids, now=None) -> None:
    """Not an admin turning lights on: each controller goes off by the guest deadline at the latest.

    Armed (persisted) before the write: after the command's permit, so a refused
    command arms nothing, and the light goes on only once its rule is saved. A
    controller held to an earlier time still to come keeps that time. Every
    arming is a fresh rule with a new id (:func:`core.arm_until`): a due rule the
    worker is turning off stays on its own id, so the worker's clear can't remove
    the guest's new one. Each controller is changed under the rules lock, so two
    guests' commands on different controllers both keep their deadline.
    """
    now = _local_now(now)
    deadline = guest_deadline(now)
    send.take()
    arm_until(ids, deadline, now, guest=True, keep_earlier=True)


def _drop_until(ids) -> None:
    drop_until(ids)


def enforce_until(now=None, *, allowed=None) -> list[str]:
    """Turn lights off when their time is up; the ids it turned off.

    Each controller has its own time. Only controllers in ``allowed`` (the connected
    ones, when given) are touched; the others keep their rule for when they are.
    A rule is cleared only if it is still the one enforced: a command that armed a
    new time meanwhile keeps it (and that controller isn't turned off if it came first).
    """
    rules, retiring = all_until_rules()
    if not rules and not retiring:
        return []
    now = _local_now(now)
    due = [(cid, r.get("rule")) for cid, r in sorted(rules.items()) if dt.datetime.fromisoformat(r["at"]) <= now]
    due += [(r["cid"], rid) for rid, r in sorted(retiring.items())]
    due = [(cid, rid) for cid, rid in due if allowed is None or cid in allowed]
    done = []
    for cid, rule_id in due:
        if not rule_live(cid, rule_id):
            continue  # re-armed (or cleared) since: not ours to enforce
        try:
            send.write(lambda c, cid=cid: c.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
        except cloud.CloudError:
            logger.warning("Couldn't turn %s off at the time limit; will retry", cid)
            continue
        if cid not in done:
            done.append(cid)
        clear_until_if(cid, rule_id)
    if done:
        log_command("off", done, source="keep on until")
    return done


def set_dark(on: bool, now=None, *, allowed=None) -> dict | None:
    """Keep every controller (in ``allowed``, when given) off until morning (``on``), or let the
    schedule run again."""
    ids = [c["id"] for c in controllers() if allowed is None or c["id"] in allowed]
    if not on:
        send.take()
        _end_dark(ids)
        return None
    now = _local_now(now)
    until_at = _morning(now).isoformat()
    send.take()

    # One command per controller: several arriving for the same night add up.
    def arm(current):
        if current and current.get("until") == until_at:
            merged = sorted(set(current.get("ids") or []) | set(ids))
        else:
            merged = sorted(ids)
        return {"until": until_at, "from": now.isoformat(), "ids": merged}

    value = change_dark(arm)
    for cid in ids:
        send.write(lambda c, cid=cid: c.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
    log_command("off", ids, source="lights off tonight")
    _drop_until(ids)
    return value


def _end_dark(ids) -> None:
    # Someone turned these lights on by hand: that beats "lights off tonight" for them.
    def end(current):
        if not current:
            return None
        left = [i for i in current.get("ids") or [] if i not in ids]
        if left == list(current.get("ids") or []):
            return current
        return dict(current, ids=left) if left else None

    change_dark(end)


def enforce_dark(now=None, *, allowed=None) -> list[str]:
    """While "lights off tonight" is set, turn off anything (in ``allowed``) that comes on; the ids."""
    current = dark()
    if not current:
        return []
    now = _local_now(now)
    if dt.datetime.fromisoformat(current["until"]) <= now:
        clear_dark_if(current.get("rule"))  # only the night it saw: a new one armed meanwhile stays
        return []
    did = []
    armed = set(current.get("ids") or [])
    for c in controllers():
        cid = c["id"]
        if cid not in armed or (allowed is not None and cid not in allowed):
            continue
        try:
            if not state(cid)["on"]:
                continue
            if cid not in set((dark() or {}).get("ids") or []):
                continue  # turned on by hand since: that beats "lights off tonight"
            send.write(lambda cl, cid=cid: cl.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
            log_command("off", [cid], source="lights off tonight")
            did.append(cid)
        except cloud.CloudError:
            logger.warning("Couldn't keep %s off for the night; will retry", cid)
    return did


def enforce_autopilot_off(now=None, *, allowed=None) -> list[str]:
    """Once a night, after Autopilot's off time, turn off its controllers that are still on.

    Lights under an active "keep on until" are left to that. Returns the ids turned off.
    """
    now = _local_now(now)
    s = _settings()
    known = {c["id"] for c in controllers()}
    ids = [cid for cid in s.device_ids if cid in known and (allowed is None or cid in allowed)]
    due = _autopilot_off_due(s, now) if ids else None
    if due is None:
        return []
    night, at = due
    morning = dt.datetime.combine(night + dt.timedelta(days=1), NIGHT_ENDS, tzinfo=now.tzinfo)
    store = app_state(APP)
    if not at <= now < morning or store.get("autopilot_off_last") == night.isoformat():
        return []
    kept = {cid for cid, r in until_rules().items() if dt.datetime.fromisoformat(r["at"]) > now}
    done = []
    for cid in ids:
        if cid in kept:
            continue
        try:
            if not state(cid)["on"]:
                continue
            send.write(lambda c, cid=cid: c.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
        except cloud.CloudError:
            logger.warning("Couldn't turn %s off after Autopilot's off time; will retry", cid)
            if done:
                log_command("off", done, source="autopilot backstop")
            return done
        done.append(cid)
    if done:
        logger.info("Autopilot left %s on after its off time; turned off", done)
        log_command("off", done, source="autopilot backstop")
    store.set("autopilot_off_last", night.isoformat())
    return done
