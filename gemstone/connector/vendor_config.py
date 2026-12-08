"""Writes to Gemstone's own schedules: Autopilot settings and per-controller timers.

They take effect later, on the controller (``cause="vendor_schedule"``).
Only ``write.py`` calls these, for an admin's hub command.
"""

from __future__ import annotations

import copy
import json
import uuid

from bdh_sdk.storage import app_state

from . import cloud, send
from .core import (
    APP,
    TIMER_WAIT,
    Forbidden,
    Invalid,
    _apply_schedule,
    _categories,
    _clamp,
    _members,
    _settings,
    _settings_json,
    _timer_data,
    _timer_key,
    check_ids,
    controllers,
    homegroup_id,
    log_command,
    schedule,
)


def _save(s) -> None:
    send.write(lambda c: c.update_events_settings(s), invalidate=("autopilot:",))
    w = s.schedule
    log_command("autopilot", list(s.device_ids), off=getattr(w, "off_time", None),
                on_offset=getattr(w, "on_offset_minutes", None))


def set_schedule(*, on_offset=None, off_time=None, admin: bool, now=None) -> dict:
    """Change tonight's Autopilot window. Anyone can; a guest's off time must be after tonight's on time
    and no later than ``GUEST_LAST``. ("Lights off tonight" is ``apply.set_dark``.)"""
    if on_offset is None and off_time is None:
        raise Invalid("nothing to change")
    s = copy.deepcopy(_settings(ttl=0))
    if _apply_schedule(s, on_offset=on_offset, off_time=off_time, admin=admin, now=now):
        _save(s)
    return schedule(now)


def set_autopilot(changes, *, admin: bool) -> dict:
    """Change the Autopilot settings (admins only). Returns the settings as saved."""
    if not admin:
        raise Forbidden("Only a hub admin can change Autopilot")
    if not isinstance(changes, dict) or not changes:
        raise Invalid("nothing to change")
    known = {"enabled", "device_ids", "allow_static", "allow_animated", "brightness",
             "add_categories", "remove_categories", "schedule"}
    unknown = set(changes) - known
    if unknown:
        raise Invalid(f"can't change {', '.join(sorted(unknown))}")
    s = copy.deepcopy(_settings(ttl=0))
    store = app_state(APP)
    if "device_ids" in changes:
        s.device_ids = check_ids(changes["device_ids"])
    if "enabled" in changes:
        if not changes["enabled"]:
            if s.device_ids:
                store.set("autopilot_devices", list(s.device_ids))
            s.device_ids = []
        elif not s.device_ids:
            mine = [c["id"] for c in controllers()]
            kept = [i for i in (store.get("autopilot_devices") or []) if i in mine]
            s.device_ids = kept or mine
            s.setup_yet = True
    if "allow_static" in changes:
        s.allow_static_patterns = bool(changes["allow_static"])
    if "allow_animated" in changes:
        s.allow_animated_patterns = bool(changes["allow_animated"])
    if not (s.allow_static_patterns or s.allow_animated_patterns):
        raise Invalid("Autopilot needs static or animated patterns, or both")
    if "brightness" in changes:
        s.brightness = round(_clamp(changes["brightness"], 1, 100, "brightness") * 255 / 100)
    if "add_categories" in changes or "remove_categories" in changes:
        valid = {c.id for c in _categories()}
        add, remove = changes.get("add_categories") or [], changes.get("remove_categories") or []
        if not isinstance(add, list) or not isinstance(remove, list):
            raise Invalid("categories must be a list")
        bad = [str(i) for i in add if str(i) not in valid]
        if bad:
            raise Invalid(f"unknown category {bad[0]!r}")
        ids = [i for i in s.category_ids if i not in {str(r) for r in remove}]
        ids += [str(i) for i in add if str(i) not in ids]
        s.category_ids = ids
    if "schedule" in changes:
        sch = changes["schedule"]
        if not isinstance(sch, dict):
            raise Invalid("schedule must be an object")
        _apply_schedule(s, on_offset=sch.get("on_offset"), off_time=sch.get("off_time"), admin=True)
    _save(s)
    return _settings_json(s)


def _settled(hg: str, tid: str, predicate=None):
    async def wait(client):
        return await client.wait_for_timer(hg, tid, predicate, timeout=TIMER_WAIT)
    return wait


async def _listed(client, hg: str) -> dict:
    return {t.id: t for t in await client.timers_by_homegroup(hg)}


def _create(hg: str, cid: str, tid: str, s: dict, td) -> None:
    async def go(client):
        if tid not in await _listed(client, hg):  # a retry after the first try went through
            await client.create_timer(cid, hg, name=s["name"], on_time=td.on_time, off_time=td.off_time,
                                      pattern=s["pattern"], timer_type=td.timer_type,
                                      days_of_week=td.days_of_week, start_date=td.start_date,
                                      end_date=td.end_date, on_offset_minutes=td.on_offset_minutes,
                                      timer_id=tid)
        await _settled(hg, tid)(client)
    send.write(go, invalidate=("timers",))


def _update(hg: str, cid: str, timer, s: dict, td) -> None:
    from pygemstone import Timer

    sent = (s["name"], td.to_api(), s["pattern"].id)

    def landed(t):
        return t.timer_data is not None and (t.name, t.timer_data.to_api(),
                                             t.pattern.id if t.pattern else "") == sent

    async def go(client):
        # Sent enabled: the cloud re-enables on every update anyway, and
        # pygemstone's own disable-after-update would be a second, unwaited write.
        await client.update_timer(Timer(id=timer.id, name=s["name"], homegroup_id=hg, assignee_id=cid,
                                        enabled=True, timer_data=td, pattern=s["pattern"]))
        await _settled(hg, timer.id, landed)(client)
    send.write(go, invalidate=("timers",))


def _enable(hg: str, cid: str, tid: str, enabled: bool) -> None:
    async def go(client):
        await client.set_timer_enabled(cid, tid, enabled)
        await _settled(hg, tid, lambda t: t.enabled == enabled)(client)
    send.write(go, invalidate=("timers",))


def _delete(hg: str, cid: str, tid: str) -> None:
    async def go(client):
        if tid in await _listed(client, hg):
            await client.delete_timer(cid, tid)
        await client.wait_for_timer(hg, tid, present=False, timeout=TIMER_WAIT)
    send.write(go, invalidate=("timers",))


def save_schedule(s: dict) -> None:
    """Write a checked schedule: one timer per light, one write at a time."""
    hg = homegroup_id()
    members = _members(s["id"])[1] if s["id"] else {}
    td = _timer_data(s)
    want = (s["name"], json.dumps(td.to_api(), sort_keys=True), s["pattern"].id)
    for cid, timer in members.items():
        if cid not in s["lights"]:
            _delete(hg, cid, timer.id)
    for cid in s["lights"]:
        timer = members.get(cid)
        if timer is None:
            tid = str(uuid.uuid4())
            _create(hg, cid, tid, s, td)
            enabled = True
        else:
            tid = timer.id
            enabled = timer.enabled
            if _timer_key(timer) != want:
                _update(hg, cid, timer, s, td)
                enabled = True
        if enabled != s["enabled"]:
            _enable(hg, cid, tid, s["enabled"])
    cloud.forget("timers")


def toggle_schedule(sid: str, enabled: bool) -> None:
    hg = homegroup_id()
    for cid, timer in _members(sid)[1].items():
        if timer.enabled != enabled:
            _enable(hg, cid, timer.id, enabled)
    cloud.forget("timers")


def delete_schedule(sid: str) -> None:
    hg = homegroup_id()
    for cid, timer in _members(sid)[1].items():
        _delete(hg, cid, timer.id)
    cloud.forget("timers")
