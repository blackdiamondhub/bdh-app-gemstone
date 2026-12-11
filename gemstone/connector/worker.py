"""The connector's background work: propose and report controllers, and run the armed automations.

Every controller on the Gemstone account is proposed to the hub
(``register``) and stays ``proposed`` until an admin connects it in
Settings -> Connectors; only then is it reported, and only connected
controllers are ever written to. Each pass also:

- turns lights off when "keep on until" runs out;
- keeps "lights off tonight" lights off till morning;
- turns off Autopilot's lights it left on after its off time;
- counts designs started somewhere else as plays;
- deletes guest designs older than a week (daily).

The automations only act on rules a hub command armed, and report what they
changed with ``cause="connector_schedule"``. A "keep on until" or "lights off
tonight" saved by an older version (no hub command armed it) is dropped once
on upgrade.
"""

from __future__ import annotations

import datetime as dt
import inspect
import logging
import os
import threading
import time

from bdh_sdk import appliances as ap
from bdh_sdk.storage import app_state

from . import apply, cloud, contract, core, library, snapshot
from .write import local_id

log = logging.getLogger(__name__)

APP_ID = "gemstone"
TYPE = "lights/1"
TICK = 30
CLEANUP_EVERY = dt.timedelta(days=1)
#: After a failed cleanup, try again this much later.
CLEANUP_RETRY = dt.timedelta(hours=1)
#: Bumped when armed-rule storage changes; older rules are dropped once.
RULES_VERSION = core.RULES_VERSION
drop_legacy_rules = core.drop_legacy_rules

OFFLINE = ap.Signal("offline", "offline", ap.CHECK, True, "Gemstone: the controller is offline")

# Which signals this process last raised, so signals are sent on change only. Readings are not
# deduplicated: every pass reports every connected controller, so a controller removed and connected
# again under the same key between two passes (which ``register`` can't tell apart) has its reading
# at once. The hub's history keeps unchanged values only as heartbeats.
_said: dict = {}


def reset():
    """Forget what this process told the hub (tests; a new account)."""
    _said.clear()
    with _follow_lock:
        _follows.clear()
        _follow_order.clear()


def _forget_unconnected(keys):
    """A light that isn't connected now gets fresh signals when it is again."""
    for sk in [k for k in _said if k[0] not in keys]:
        del _said[sk]


def _say(key, sig, active):
    # An active signal is said every pass (like readings, so a same-key reconnect has it at once);
    # a clear only when it changes.
    if not active and _said.get((key, sig.code)) is active:
        return
    s = sig if active else ap.Signal(sig.code, sig.family, sig.severity, False, "")
    if ap.signal(key, s):
        _said[(key, sig.code)] = active


def values(cid, online=True):
    """The ``lights/1`` + ``gemstone.lights/1`` sensors for controller ``cid``."""
    return values_at(cid, online)[0]


def values_at(cid, online=True):
    """:func:`values` and when Gemstone was asked for them (``None`` when unknown)."""
    s = core.state(cid)
    raw = s.get("raw") or {}
    out = {"online": bool(online), "on": bool(s["on"])}
    level = raw.get("brightness")
    if isinstance(level, (int, float)) and not isinstance(level, bool) and level > 0:
        out["brightness_pct"] = max(1, min(100, round(level * 100 / 255)))
    pattern = s.get("pattern") or {}
    if pattern.get("id"):
        out["gemstone_pattern_id"] = str(pattern["id"])[:200]
    if pattern.get("name"):
        out["gemstone_pattern_name"] = str(pattern["name"])[:200]
    return out, s.get("read_at")


#: SDK 0.67 reports carry when the vendor read the values; only those can settle a command (S16).
SAMPLED = "sampled_at" in inspect.signature(ap.report).parameters


def _report(key, vals, read_at, **kw):
    """``ap.report`` with ``sampled_at`` = Gemstone's read time, on an SDK that takes it."""
    if SAMPLED and read_at is not None:
        kw["sampled_at"] = read_at
    return ap.report(key, vals, **kw)


def report(key, cid, online=True, *, cause=None, now=None):
    vals, read_at = values_at(cid, online)
    return _report(key, vals, read_at, cause=cause) if cause else _report(key, vals, read_at)


def sync_once(now=None):
    """Propose every controller, report the connected ones; their ``{controller id: key}``.

    Runs in the poll's operation: every read is that account's. If the saved account
    changed after the reads, nothing is proposed or reported (the next poll uses the new one).
    """
    op = cloud.current()
    if not all(op.creds):
        return {}
    account = op.account
    try:
        ctrls = core.controllers()
    except cloud.CloudError as exc:
        log.warning("Gemstone poll unavailable (%s)", type(exc).__name__)
        return {}
    if not op.still_current():
        log.info("Gemstone account changed during a poll; its results are dropped")
        return {}
    connected = {}
    for c in ctrls:
        reg = ap.register(local_id(account, c["id"]), TYPE, (c["name"] or "Lights")[:80],
                          identity={"brand": "Gemstone Lights", "model": None, "serial": None},
                          extends=contract.ID)
        snapshot.registered(account, c["id"], reg.status, reg.key)
        if not reg.connected:
            continue
        connected[c["id"]] = reg.key
        try:
            vals, read_at = values_at(c["id"], c.get("online", True))
        except cloud.CloudError as exc:
            log.info("Gemstone state for %s unavailable (%s)", reg.key, type(exc).__name__)
        else:
            if not op.still_current():
                log.info("Gemstone account changed during a poll; its results are dropped")
                return {}
            _report(reg.key, vals, read_at)
        _say(reg.key, OFFLINE, c.get("online") is False)
    snapshot.forget_missing(account, {c["id"] for c in ctrls})
    _forget_unconnected(set(connected.values()))
    return connected


def _automate(connected, now=None):
    """Run the armed automations on connected controllers; report what they changed."""
    allowed = set(connected)
    changed = set()
    for name, fn in (("keep-on-until", apply.enforce_until), ("lights-off-tonight", apply.enforce_dark),
                     ("autopilot off-time", apply.enforce_autopilot_off)):
        try:
            changed.update(fn(now, allowed=allowed) or ())
        except Exception:
            log.exception("%s check failed", name)
    if changed and not cloud.current().still_current():
        return sorted(changed)  # written under the old account (each write checked it): not reported
    for cid in sorted(changed):
        try:
            report(connected[cid], cid, cause="connector_schedule", now=now)
        except Exception:
            log.warning("Couldn't report %s after an automation", cid)
    return sorted(changed)


def cleanup_due(now=None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    nxt = app_state(APP_ID).get("cleanup_next")
    return not nxt or dt.datetime.fromisoformat(nxt) <= now


def run_cleanup(now=None) -> int | None:
    """Delete old guest designs if a day has passed. Returns the count, None if not run."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not cleanup_due(now) or not cloud.configured():
        return None
    store = app_state(APP_ID)
    try:
        count = library.cleanup(now)
    except (cloud.CloudError, cloud.NotConfigured) as exc:
        log.warning("Guest design cleanup failed: %s", exc)
        store.set("cleanup_next", (now + CLEANUP_RETRY).isoformat())
        return None
    store.set("cleanup_next", (now + CLEANUP_EVERY).isoformat())
    store.set("cleanup_last", {"at": now.isoformat(), "deleted": count})
    if count:
        log.info("Deleted %d guest design(s) older than %d days", count, core.GUEST_KEEP_DAYS)
    return count


def tick(now=None):
    """One poll, in one operation: the account read once, its own client, every read and write
    fenced on that account (a change mid-poll drops the rest of the poll)."""
    try:
        drop_legacy_rules()
    except Exception:
        log.exception("legacy rule check failed")
    connected = {}
    with cloud.operation() as op:
        try:
            connected = sync_once(now)
        except Exception as exc:
            log.error("Gemstone poll failed (%s)", type(exc).__name__)
        if connected and op.still_current():
            _automate(connected, now)
        if not all(op.creds) or not op.still_current():
            return connected
        try:
            run_cleanup(now)
        except Exception:
            log.exception("guest cleanup failed")
        try:
            core.note_outside_plays(now)
        except Exception:
            log.exception("outside play check failed")
    return connected


# -- the thread ----------------------------------------------------------------------------------

_wake = threading.Event()
_started = None
_start_lock = threading.Lock()


def poke():
    _wake.set()


# -- following a sent change ----------------------------------------------------------------------
# Gemstone's cloud reports a change several seconds after it took it, so the poll a write pokes
# (well under a second later) still reads the old state, and the next one (TICK) comes after the
# hub's observe window has closed: power and brightness never settled. A change waiting for a
# reading is followed: its controller is read again every FOLLOW_EVERY seconds, uncached, and
# reported, until a reading shows the value it was sent or its window (``observe_by``) ends.

FOLLOW_EVERY = 2.0
#: The sensor that shows each followed control.
FOLLOWS = {"power": "on", "brightness_pct": "brightness_pct"}
#: (cid, control) -> _Follow. One entry per control, so a brightness edit never ends a power follow.
_follows: dict = {}
#: (cid, control) -> the newest write order seen, so a late completion of an older write never brings
#: back an entry a newer one replaced (or one that already ended).
_follow_order: dict = {}
_follow_lock = threading.Lock()
#: Wall clock for follow deadlines (``observe_by`` is epoch s); tests replace it.
_clock = time.time


class _Follow(tuple):
    """``(key, until, want, account, order)``: hub key, deadline (epoch s), the sensor values that end
    it, the account hash that sent the write, and its write order (the hub's ``issued_at``, command id)."""
    __slots__ = ()

    def __new__(cls, key, until, want, account, order):
        return super().__new__(cls, (key, until, dict(want or {}), account, order))

    key = property(lambda s: s[0])
    until = property(lambda s: s[1])
    want = property(lambda s: s[2])
    account = property(lambda s: s[3])
    order = property(lambda s: s[4])


def follow(cid, key, until, want=None, *, control=None, account=None, order=None):
    """Read controller ``cid`` (hub ``key``) every FOLLOW_EVERY s until ``until`` (epoch s), or until
    a reading has every ``want`` sensor value. One entry per (cid, ``control``); a write older than the
    newest one seen for it (``order``, the hub's write order) is ignored."""
    order = order if order is not None else (_clock(), "")
    k = (cid, control)
    with _follow_lock:
        last = _follow_order.get(k)
        if last is not None and order < last:
            return False
        _follow_order[k] = order
        _follows[k] = _Follow(key, until, want, account, order)
    _wake.set()
    return True


def following():
    with _follow_lock:
        return dict(_follows)


def _drop(k, entry):
    with _follow_lock:
        if _follows.get(k) is entry:
            del _follows[k]


def follow_once(now=None):
    """One pass over the followed changes, in one operation: at most one read per controller.

    Before each read: entries past their deadline are dropped (with or without credentials), and
    entries sent through another account than the saved one are dropped unread. A follow read is
    never retried and never logs in again: any error (a 429 included) drops that controller's
    follows (the normal poll still runs). An entry ends when a reading shows its value and the
    report was taken; a report the hub didn't take is tried again next pass, until the deadline.
    """
    clock = (lambda: now) if now is not None else _clock
    items = list(following().items())
    if not items:
        return
    by_cid: dict = {}
    for k, entry in items:
        by_cid.setdefault(k[0], []).append((k, entry))
    try:  # the saved account asked of the hub now (a cached one would read through an old account)
        saved = cloud.strict_saved()
    except Exception:  # noqa: BLE001 - the hub can't say: no follow reads this pass
        saved = ("", "")
    with cloud.operation(saved, retry=False) as op:
        creds = all(op.creds)
        for cid, entries in by_cid.items():
            t = clock()
            live = []
            for k, entry in entries:
                if t > entry.until or not creds or entry.account != op.account:
                    _drop(k, entry)
                else:
                    live.append((k, entry))
            if not live:
                continue
            cloud.forget(f"state:{cid}")
            try:
                vals, read_at = values_at(cid)
            except Exception as exc:  # noqa: BLE001 - a follow read is never retried
                log.info("Gemstone follow-up read for %s failed (%s); not following it",
                         live[0][1].key, type(exc).__name__)
                for k, entry in live:
                    _drop(k, entry)
                continue
            if not op.still_current():
                return
            key = live[0][1].key
            took = _report(key, vals, read_at)
            for k, entry in live:
                if entry.want and all(vals.get(s) == v for s, v in entry.want.items()) and took:
                    _drop(k, entry)


def _run(stop):
    # Let the server finish starting before the first cloud call.
    _wake.wait(20)
    due = 0.0
    poked = True
    while not stop.is_set():
        if poked or time.monotonic() >= due:
            _wake.clear()
            _guarded_tick()
            due = time.monotonic() + TICK
        elif following():
            _guarded_follow()
        left = max(0.0, due - time.monotonic())
        poked = _wake.wait(min(left, FOLLOW_EVERY) if following() else left)


def _guarded_follow():
    try:
        follow_once()
    except Exception as exc:  # noqa: BLE001 - keep polling; never log upstream text
        log.error("Gemstone follow-up read failed (%s)", type(exc).__name__)


def _guarded_tick():
    """One poll that can never end the thread. Anything a poll raises (a broker that is
    restarting, a credentials read, the operation itself) is logged by type and the next poll
    runs on schedule; a dead worker would stop registering and reporting until a restart."""
    try:
        tick()
    except Exception as exc:  # noqa: BLE001 - keep polling; never log upstream text
        log.error("Gemstone poll failed (%s); trying again in %ss", type(exc).__name__, TICK)


def should_start():
    """Only inside this app's container: never in tests, migrations or hub_smoke."""
    if os.environ.get("BDH_GEMSTONE_WORKER", "").lower() in ("0", "false", "off", "no"):
        return False
    return os.environ.get("BDH_APP_ID") == APP_ID


def start():
    """Start the worker thread once, when :func:`should_start`."""
    global _started
    with _start_lock:
        if _started is not None or not should_start():
            return None
        _started = threading.Event()
    threading.Thread(target=_run, args=(_started,), name="gemstone-worker", daemon=True).start()
    return _started
