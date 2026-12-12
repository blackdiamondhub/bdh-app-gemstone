"""``execute(appliance, cmd)`` (``PluginSpec.connector``): one hub command attempt on one controller.

This is the only way a person changes the lights. Every command:

1. Checks the controller it was connected as: the Gemstone account and the
   controller id in ``local_id`` (``connector_changed`` otherwise). The
   command then runs as one ``cloud.operation``: that account snapshot, a
   client of its own, its send-by time (checked at each write) and, for a
   schedule edit, the timers it checked. Every write first checks the saved
   account is still it.
2. Checks the value and what it points at (the pattern is in the account's
   folders or library; the lights named by an admin edit are all connected).
3. Runs the writer under :func:`send.permitted`: the hub's one write permit
   (``ap.preflight``) is taken right before the first vendor write, or right
   before the connector arms "keep on until" / "lights off tonight".
4. Once the permit is taken it never returns ``Refused``: an error after that
   raises, and the runtime answers ``uncertain``. One permit is one vendor
   write, never resent (a schedule edit is the one multi-write command: one
   timer per light, each checked against send-by before it goes; if it stops
   partway, which lights changed is kept for the page).

Account-wide controls (tonight's window, Autopilot, timers) go to the
*anchor*: the connected controller with the lowest id. Anything else is
refused, so one change can't arrive twice through two controllers.
"""

from __future__ import annotations

import logging
import threading

from bdh_sdk import appliances as ap

from . import (  # noqa: F401
    apply,
    cloud,
    contract,
    core,
    library,
    send,
    snapshot,
    vendor_config,
)

log = logging.getLogger(__name__)

#: The controls with no sensor to check them against (``observe=None``): when Gemstone positively
#: acknowledged every write (a transaction id for play/on-off, a timer read back), the result is
#: ``Confirmed`` ("Confirmed by Gemstone Lights"); otherwise ``Accepted`` (a final "Sent"). Power and
#: brightness wait for a reading.
CONFIRMS = frozenset(name for name, c in contract.GEMSTONE_LIGHTS.controls.items() if c.observe is None)
#: SDK 0.67's ``Confirmed``; on 0.66 these stay ``Accepted`` (the hub there has no confirmed result).
_CONFIRMED = getattr(ap, "Confirmed", None)

#: Undo tokens by (controller id, the hub's command id of the play or "Show on house" start). The page
#: undoes by that command id (``{"of": command_id}``, from the hub's answer to the start): never by a
#: correlation id, which the hub rewrites (a page's own id becomes a UUID the page never sees).
_undo: dict[tuple[str, str], str] = {}
_undo_order: list[tuple[str, str]] = []
_undo_lock = threading.Lock()
UNDO_KEEP = 200


class _Refuse(Exception):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason
        self.message = message


def _keep_undo(cid, cmd, token):
    if not token or not cmd.command_id:
        return
    key = (cid, str(cmd.command_id))
    with _undo_lock:
        _undo[key] = token
        _undo_order.append(key)
        while len(_undo_order) > UNDO_KEEP:
            _undo.pop(_undo_order.pop(0), None)


def _take_undo(cid, of):
    with _undo_lock:
        return _undo.pop((cid, str(of)), None)


def parse_local_id(value):
    """``(account, controller id)`` from ``local_id``; None when it isn't one of ours."""
    account, sep, cid = str(value or "").partition(":")
    return (account, cid) if sep and account and cid else None


def local_id(account, cid):
    return f"{account}:{cid}"


def _connected_ids():
    return snapshot.connected_ids()


def _anchor(cid):
    ids = sorted(_connected_ids())
    if not ids or ids[0] != cid:
        raise _Refuse("invalid_value", "Send account-wide changes to the first connected controller.")


def _all_connected(ids, what):
    if not isinstance(ids, list):
        return
    missing = [str(i) for i in ids if str(i) not in _connected_ids()]
    if missing:
        raise _Refuse("not_bound", f"{what} names lights that aren't connected to the hub.")


def _obj(value):
    if not isinstance(value, dict):
        raise _Refuse("invalid_value", "That value isn't one this control takes.")
    return value


def _run(cid, cmd, admin):
    """The writer for ``cmd`` on controller ``cid``; its result (for the log only)."""
    control, value = cmd.control, cmd.value
    if control == "power":
        if type(value) is not bool:
            raise _Refuse("invalid_value", "Power is on or off.")
        return apply.power([cid], value, admin=admin)
    if control == "brightness_pct":
        if type(value) is not int or not 1 <= value <= 100:
            raise _Refuse("invalid_value", "Brightness is 1 to 100 %.")
        return apply.brightness([cid], value, admin=admin)
    if control == "gemstone_play":
        value = _obj(value)
        if value.get("pattern"):
            ref = {"id": value["pattern"]}
        elif value.get("color"):
            ref = {"kind": "solid", "color": value["color"], "name": value.get("name") or ""}
        else:
            raise _Refuse("invalid_value", "Pick a pattern or a colour.")
        out = apply.play([cid], ref, brightness=value.get("brightness"), admin=admin)
        _keep_undo(cid, cmd, out.get("undo"))
        return out
    if control == "gemstone_preview":
        value = _obj(value)
        out = apply.live([cid], value.get("spec"), start=bool(value.get("start")), admin=admin)
        _keep_undo(cid, cmd, out.get("undo"))
        return out
    if control == "gemstone_undo":
        token = _take_undo(cid, _obj(value).get("of"))
        if token is None:
            log.info("Undo on %s refused: nothing kept under command %s", cid, str(_obj(value).get("of"))[:64])
            raise _Refuse("invalid_value", "There's nothing to undo on these lights.")
        return apply.undo(token, admin=admin)
    if control == "gemstone_keep_on":
        return apply.set_until([cid], _obj(value).get("until"), admin=admin)
    if control == "gemstone_dark_tonight":
        if type(value) is not bool:
            raise _Refuse("invalid_value", "Lights off tonight is on or off.")
        return apply.set_dark(value, allowed={cid})
    if control == "gemstone_tonight":
        _anchor(cid)
        value = _obj(value)
        return vendor_config.set_schedule(on_offset=value.get("on_offset"), off_time=value.get("off_time"),
                                          admin=admin)
    if control == "gemstone_autopilot":
        if not admin:
            raise _Refuse("not_bound", "Only a hub admin can change Autopilot.")
        _anchor(cid)
        value = _obj(value)
        _all_connected(value.get("device_ids"), "Autopilot")
        if value.get("enabled") is True and "device_ids" not in value:
            # Turning it on picks the lights it had (or all of them): every light on the
            # account must be connected, since which ones it picks is decided later.
            _all_connected([c["id"] for c in core.controllers()], "Autopilot")
        return vendor_config.set_autopilot(value, admin=True)
    if control == "gemstone_timer_edit":
        if not admin:
            raise _Refuse("not_bound", "Only a hub admin can change schedules.")
        _anchor(cid)
        return _timer(_obj(value))
    raise _Refuse("invalid_value", f"Gemstone lights have no {control} control.")


def _members(sid):
    """``{controller id: timer}`` for schedule ``sid`` now (one read; the edit writes only these)."""
    return dict(core._members(sid)[1]) if sid else {}


def _timer(value):
    """A schedule edit. Every controller it will touch (the schedule's lights now, and the ones it
    names) must be connected, checked before any write: otherwise the whole edit is refused. The
    timers checked are fixed in the operation (its targets): the writer touches only those."""
    op = cloud.current()
    kind = value.get("op")
    if kind == "save":
        body = _obj(value.get("schedule"))
        lights = body.get("lights")
        members = _members(str(body.get("id") or ""))
        _all_connected(sorted(set(members) | set(lights if isinstance(lights, list) else [])), "That schedule")
        s = core.check_save(body)
        _all_connected(sorted(set(members) | set(s["lights"])), "That schedule")
        op.resolve({**{cid: None for cid in s["lights"]}, **members})
        vendor_config.save_schedule(s)
        return {"saved": s["id"]}
    sid = str(value.get("id") or "")
    if kind in ("enable", "disable", "delete"):
        s = core.check_toggle(sid, kind == "enable")
        members = _members(s["id"])
        _all_connected(sorted(set(s["lights"]) | set(members)), "That schedule")
        op.resolve(members)
        if kind == "delete":
            vendor_config.delete_schedule(s["id"])
            return {"deleted": s["id"]}
        vendor_config.toggle_schedule(s["id"], kind == "enable")
        return {"toggled": s["id"]}
    raise _Refuse("invalid_value", "Save, enable, disable or delete.")


def _and(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def partial_text(exc) -> str:
    """Which part of a schedule edit went out: "Changed on House. Hot Tub may not have changed. ..." """
    try:
        by_id = {c["id"]: c["name"] for c in core.controllers()}
    except Exception:
        by_id = {}
    name = lambda cid: by_id.get(cid) or cid  # noqa: E731
    out = []
    if exc.changed:
        out.append(f"Changed on {_and(name(c) for c in exc.changed)}.")
    out.append(f"{name(exc.unsure)} may not have changed.")
    if exc.untouched:
        out.append(f"Not changed on {_and(name(c) for c in exc.untouched)}.")
    return " ".join(out)


def _unknown(cmd, exc):
    """A write may have gone out and its reply didn't come back (or a later write wasn't sent).

    It is never sent again: answering nothing after the permit makes the runtime
    report the attempt uncertain, and the hub settles it from the readings
    (observed, or "not confirmed" when they don't show it).
    """
    cause = exc.__cause__ or exc.__context__
    why = type(exc).__name__
    if cause is not None and cause is not exc:
        why += f" from {type(cause).__name__}"
        status = getattr(cause, "status", None)
        if isinstance(status, int):
            why += f" HTTP {status}"  # the vendor's status, never its text
    log.warning("Gemstone %s %s: outcome unknown (%s)", cmd.control, cmd.attempt_id, why)
    return None


def execute(appliance, cmd):
    if cmd.control not in contract.CONTROLS:
        return ap.Refused("invalid_value", f"Gemstone lights have no {cmd.control} control.")
    pin = parse_local_id(appliance.local_id)
    try:
        # Asked now, never a cached email: a changed account must refuse before anything is sent.
        current = cloud.strict_saved()
    except Exception:
        return ap.Refused("hub_unreachable", "The hub couldn't confirm the Gemstone account. Nothing was sent.")
    if pin is None or not all(current) or cloud.account_hash(current) != pin[0]:
        return ap.Refused("connector_changed", "The Gemstone account changed. Nothing was sent.")
    cid = pin[1]
    admin = cmd.principal_class == "admin"
    token = core.actor.set("admin" if admin else ("guest" if cmd.principal_class == "guest" else "hub"))
    # A schedule edit writes one timer per light; every other control is one vendor write.
    writes = None if cmd.control == "gemstone_timer_edit" else 1
    try:
        # The whole command is one operation: this account snapshot, its own client, its send-by.
        with cloud.operation(current, send_by=cmd.send_by) as op:
            with send.permitted(lambda: ap.preflight(cmd), writes=writes) as permit:
                try:
                    if cid not in {c["id"] for c in core.controllers()}:
                        raise _Refuse("connector_changed", "Those lights aren't on the Gemstone account any more.")
                    _run(cid, cmd, admin)
                except send.Refused as exc:
                    return exc.refused
                except vendor_config.PartlyDone as exc:
                    try:
                        core.remember_partial(cmd.command_id, partial_text(exc))
                    except Exception:
                        log.warning("Couldn't keep which part of %s went out", cmd.command_id)
                    return _unknown(cmd, exc)
                except _Refuse as exc:
                    if permit.passed:
                        return _unknown(cmd, exc)
                    return ap.Refused(exc.reason, exc.message)
                except (core.Invalid, core.NotFound) as exc:
                    if permit.passed:
                        return _unknown(cmd, exc)
                    return ap.Refused("invalid_value", str(exc))
                except core.Forbidden as exc:
                    if permit.passed:
                        return _unknown(cmd, exc)
                    # A guest past what guests may do (clearing a time limit): nothing changed.
                    return ap.Refused("invalid_value", str(exc))
                except (cloud.CloudError, cloud.NotConfigured) as exc:
                    if permit.passed:
                        return _unknown(cmd, exc)
                    log.info("Gemstone %s not sent (%s)", cmd.control, type(exc).__name__)
                    return ap.Refused("offline", "Gemstone didn't answer. Nothing was sent.")
                except Exception as exc:
                    if permit.passed:
                        return _unknown(cmd, exc)
                    log.warning("Gemstone %s not sent (%s)", cmd.control, type(exc).__name__)
                    return ap.Refused("offline", "Gemstone didn't answer. Nothing was sent.")
            if not permit.passed:
                # Nothing needed changing (brightness on lights that are off, an empty edit): still
                # take the permit, so an accepted command always had one.
                try:
                    op.check_account()
                except cloud.AccountChanged:
                    return ap.Refused("connector_changed", "The Gemstone account changed. Nothing was sent.")
                except Exception:
                    return ap.Refused("hub_unreachable",
                                      "The hub couldn't confirm the Gemstone account. Nothing was sent.")
                refused = ap.preflight(cmd)
                if refused:
                    return refused
    finally:
        core.actor.reset(token)
        from . import worker
        worker.poke()
        o = locals().get("op")
        if o is not None and o.wrote and cmd.control in worker.FOLLOWS:
            # A vendor write started (sent, maybe without a reply): read the lights until they show it or
            # the hub stops looking. A write stopped before it went (account check, send-by) isn't followed.
            try:
                worker.follow(cid, cmd.key, cmd.observe_by or cmd.send_by + 25,
                              {worker.FOLLOWS[cmd.control]: cmd.value}, control=cmd.control,
                              account=o.account, order=(cmd.issued_at, str(cmd.command_id)))
            except Exception:  # noqa: BLE001 - the result stands; following is only for a faster reading
                log.warning("Couldn't follow %s %s", cmd.control, cmd.attempt_id)
    if permit.confirmed and cmd.control in CONFIRMS and _CONFIRMED is not None:
        # Gemstone acknowledged every vendor write for it (send.has_tx / send.landed). These controls have
        # no sensor to check them against (observe=None), so this is the result. A reply without the
        # acknowledgment, or an effect only on the connector's own state, stays Accepted.
        return _CONFIRMED("Gemstone took the change.")
    return ap.Accepted("Sent to the lights.")
