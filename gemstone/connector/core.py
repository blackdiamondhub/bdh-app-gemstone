"""The connector's reads of the Gemstone cloud, and the checks and state its writers share.

Nothing here writes to Gemstone: the only writers are ``apply.py`` (the
lights), ``vendor_config.py`` (Autopilot, timers) and ``library.py``
(designs), each through :func:`send.write`. The UI reaches these reads only
through ``reads.py``.
"""
from __future__ import annotations

import contextvars
import copy
import datetime as dt
import itertools
import json
import logging
import os
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bdh_sdk.storage import app_state

from . import cloud
from .contract import (  # noqa: F401
    ANIMATION_NAMES,
    ANIMATIONS,
    MAX_COLORS,
    MORE_ANIMATIONS,
    PARAM_MAX,
)

APP = cloud.APP
logger = logging.getLogger(__name__)

GUEST_FOLDER = "Guest designs"
GUEST_KEEP_DAYS = 30
#: Latest time of day a guest can keep the lights on until.
GUEST_LAST = dt.time(22, 0)
#: A guest's off time must be after tonight's on time; with no location/sunset, after this.
GUEST_FALLBACK = dt.time(17, 0)
#: After the guest limit has passed, how long a guest can still turn lights on for.
GUEST_GRACE = dt.timedelta(minutes=15)
DEFAULT_LEDS = 100
WARM_HEX = "#fff1e0"
WARM_INT = 0xFF000000


_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


class Invalid(ValueError):
    """The request doesn't make sense (400)."""


class Forbidden(PermissionError):
    """Guests can't do this (403)."""


# ---------------------------------------------------------------- activity log
#
# Every command sent to the lights is remembered here (in app state, so it
# survives restarts and updates), with who sent it, so a night where the
# lights did something odd can be explained the next morning.

#: "admin" or "guest" for a request, set by the views; unset for the worker.
actor: contextvars.ContextVar[str | None] = contextvars.ContextVar("gemstone_actor", default=None)
ACTIVITY_KEEP = 300
#: Repeats of the same command on the same lights this close together are one entry.
ACTIVITY_MERGE = dt.timedelta(minutes=2)
_activity_lock = threading.Lock()


def log_command(action: str, ids, now=None, **detail) -> None:
    """Remember a light command. Never fails the command it describes."""
    ids = list(ids)
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        entry = {"at": now.isoformat(), "action": action, "ids": ids}
        if actor.get():
            entry["by"] = actor.get()
        entry.update({k: v for k, v in detail.items() if v is not None})
        with _activity_lock:
            store = app_state(APP)
            items = list(store.get("activity") or [])
            last = items[-1] if items else None
            if (last and all(last.get(k) == entry.get(k) for k in ("action", "ids", "by"))
                    and now - dt.datetime.fromisoformat(last.get("last") or last["at"]) <= ACTIVITY_MERGE):
                last.update({k: v for k, v in entry.items() if k != "at"},
                            n=int(last.get("n", 1)) + 1, last=now.isoformat())
            else:
                items.append(entry)
            store.set("activity", items[-ACTIVITY_KEEP:])
    except Exception:
        logger.exception("Couldn't record %s on %s", action, ids)


def activity() -> list[dict]:
    """The activity log, newest first, with controller names."""
    items = list(app_state(APP).get("activity") or [])
    try:
        by_id = {c["id"]: c["name"] for c in controllers()}
    except Exception:
        by_id = {}
    return [dict(e, names=[by_id.get(i, i) for i in e.get("ids", [])]) for e in reversed(items)]


# ---------------------------------------------------------------- colours

# LED channel values are linear light, so a secondary channel looks far stronger on
# the lights than the same number on a screen: Gemstone's "Orange" is (255, 30, 0),
# which drawn as-is is red. The UI works in screen colours and these two convert,
# keeping the brightest channel (so brightness and pure colours are unchanged) and
# gamma-correcting the others against it.
LED_GAMMA = 2.8


def _rebalance(rgb: tuple[int, int, int], power: float) -> tuple[int, ...]:
    m = max(rgb)
    if not m:
        return rgb
    return tuple(round(m * (c / m) ** power) for c in rgb)


def int_to_hex(value: int) -> str:
    """A device colour as the screen colour that looks like it."""
    n = int(value)
    r, g, b, w = n & 0xFF, (n >> 8) & 0xFF, (n >> 16) & 0xFF, (n >> 24) & 0xFF
    if w and not (r or g or b):
        return WARM_HEX
    r, g, b = _rebalance((r, g, b), 1 / LED_GAMMA)
    if w:  # RGB plus some warm white: lighten towards warm.
        k = w / 255
        r, g, b = (round(c + (t - c) * k * 0.6) for c, t in zip((r, g, b), (255, 241, 224)))
    return f"#{r:02x}{g:02x}{b:02x}"


def hex_to_int(value: str) -> int:
    """A screen colour as the device colour that looks like it."""
    if not isinstance(value, str) or not _HEX.match(value):
        raise Invalid(f"not a colour: {value!r}")
    if value.lower() == WARM_HEX:
        return WARM_INT
    r, g, b = _rebalance((int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16)), LED_GAMMA)
    return r | (g << 8) | (b << 16)


# ---------------------------------------------------------------- pattern parameters

# The ``extraParameters`` the preview draws, per animation, as (cloud key, cloud name,
# UI name). Cloud bodies don't always carry the names, so they're matched by key.
PARAMS = {
    "accent": (("0", "On Length", "on"), ("1", "Off Length", "off")),
    "isofade": (("0", "On Length", "on"), ("1", "Off Length", "off")),
    "motionless": (("1", "Length", "length"),),
    "smooth": (("0", "Length", "length"), ("1", "SECTION_SPACING", "spacing")),
}


def params_json(animation: str, extra) -> dict:
    """The preview's parameters from a cloud ``extraParameters`` body."""
    out = {}
    if not isinstance(extra, dict):
        return out
    for key, _, ui in PARAMS.get(animation, ()):
        entry = extra.get(key)
        value = entry.get("value") if isinstance(entry, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[ui] = max(0, min(PARAM_MAX, int(value)))
    return out


def params_api(animation: str, params) -> dict | None:
    """A cloud ``extraParameters`` body from the editor's parameters."""
    if not isinstance(params, dict) or animation not in PARAMS:
        return None
    body: dict = {}
    for key, name, ui in PARAMS[animation]:
        if ui in params:
            body[key] = {"name": name, "value": _clamp(params[ui], 0, PARAM_MAX, ui)}
    return dict(body, version=0) if body else None


# ---------------------------------------------------------------- patterns

_known: dict[str, dict] = {}  # pattern id -> raw pattern body, for replay
_known_lock = threading.Lock()


def _remember(raw: dict) -> None:
    if raw and raw.get("id"):
        with _known_lock:
            _known[str(raw["id"])] = copy.deepcopy(raw)


def pattern_json(p, **extra) -> dict:
    """A pattern as the UI sees it."""
    raw = dict(getattr(p, "raw", None) or {})
    if not raw:
        raw = {"id": p.id, "name": p.name, "colors": list(p.colors), "animation": p.animation,
               "brightness": p.brightness, "speed": p.speed, "direction": p.direction,
               "backgroundColor": p.background_color}
        if getattr(p, "extra_parameters", None):
            raw["extraParameters"] = p.extra_parameters
    _remember(raw)
    out = {
        "id": p.id,
        "name": p.name or "Untitled",
        "colors": [int_to_hex(c) for c in (p.colors or [])][:MAX_COLORS] or ["#000000"],
        "animation": p.animation or "motionless",
        "brightness": int(p.brightness),
        "speed": int(p.speed),
        "direction": int(p.direction),
    }
    if p.background_color:
        out["background"] = int_to_hex(p.background_color)
    params = params_json(out["animation"], getattr(p, "extra_parameters", None))
    if params:
        out["params"] = params
    out.update(extra)
    return out


def _pattern_cls():
    from pygemstone import Pattern

    return Pattern


def _clamp(value, lo, hi, name) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise Invalid(f"{name} must be a number") from None
    return max(lo, min(hi, n))


def pattern_from_spec(spec: dict, *, name: str = "", pattern_id: str = ""):
    """Build a pygemstone ``Pattern`` from the Create editor's JSON."""
    if not isinstance(spec, dict):
        raise Invalid("pattern must be an object")
    colors = spec.get("colors")
    if not isinstance(colors, list) or not 1 <= len(colors) <= MAX_COLORS:
        raise Invalid(f"a pattern has 1 to {MAX_COLORS} colours")
    animation = spec.get("animation", "motionless")
    if animation not in ANIMATION_NAMES:
        raise Invalid(f"unknown animation {animation!r}")
    brightness = round(_clamp(spec.get("brightness", 100), 1, 100, "brightness") * 255 / 100)
    background = spec.get("background")
    return _pattern_cls()(
        id=pattern_id,
        name=(name or str(spec.get("name") or "Untitled"))[:60],
        colors=[hex_to_int(c) for c in colors],
        animation=animation,
        brightness=brightness,
        speed=_clamp(spec.get("speed", 128), 0, 255, "speed"),
        direction=_clamp(spec.get("direction", 0), 0, 4, "direction"),
        background_color=hex_to_int(background) if background else 0,
        extra_parameters=params_api(animation, spec.get("params")),
        # pygemstone sends a null referencePatternId otherwise, and play/pattern answers 400
        # "Reference Pattern Id cannot be null" (live MI 12-11). A new design is its own reference.
        reference_pattern_id=pattern_id,
    )


# The cloud only accepts UUID pattern ids. Solid colours get a fixed one built from
# the colour so the UI (solidId in gemstone.js) can tell which swatch is playing.
SOLID_ID_PREFIX = "bd450000-0000-4000-8000-000000"


def solid_id(color: str) -> str:
    hex_to_int(color)  # validates
    # The swatch's own hex, not the device round trip (gamma makes that lossy).
    return SOLID_ID_PREFIX + color[1:].lower()


def solid_pattern(color: str, name: str = ""):
    pid = solid_id(color)
    return _pattern_cls()(
        id=pid,
        name=name or "Solid colour",
        colors=[hex_to_int(color)],
        animation="motionless",
        brightness=255,
        reference_pattern_id=pid,  # never null: see pattern_from_spec
    )


def _resolve(ref: dict):
    """The pattern a play request points at."""
    if not isinstance(ref, dict):
        raise Invalid("pattern missing")
    kind = ref.get("kind")
    if kind == "solid":
        return solid_pattern(str(ref.get("color", "")), str(ref.get("name") or "")[:40])
    if kind == "spec":
        return pattern_from_spec(ref.get("spec"), pattern_id=str(uuid.uuid4()))
    pid = str(ref.get("id") or "")
    if not _ID.match(pid):
        raise Invalid("pattern id missing")
    with _known_lock:
        raw = _known.get(pid)
    if raw is None:  # not seen since start: load the lists once
        ours()
        library()
        try:
            tonight_event()  # Autopilot's patterns for tonight's event
        except (cloud.CloudError, Invalid):
            pass
        with _known_lock:
            raw = _known.get(pid)
    if raw is None:
        raise Invalid("that pattern isn't in your folders or the library")
    return _pattern_cls().from_api(copy.deepcopy(raw))


# ---------------------------------------------------------------- reads

def _leds(raw: dict) -> int:
    hub = (raw or {}).get("hub") or {}
    count = hub.get("pixelCount")
    if isinstance(count, list):
        total = sum(int(c or 0) for c in count)
    else:
        try:
            total = int(count or 0)
        except (TypeError, ValueError):
            total = 0
    return total if total > 0 else DEFAULT_LEDS


def controllers() -> list[dict]:
    """The account's controllers: id, name, LED count and whether it's online."""
    async def fetch(client):
        out = []
        for d in await client.devices():
            raw = getattr(getattr(d, "record", None), "raw", None) or getattr(d, "raw", None) or {}
            out.append({"id": str(d.id), "name": d.name or "Lights", "leds": _leds(raw),
                        "online": bool(raw.get("online", True))})
        return out
    return cloud.read("controllers", 300, fetch)


def check_ids(ids) -> list[str]:
    """``ids`` minus duplicates, after checking each is one of ours."""
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list) or not ids:
        raise Invalid("pick at least one controller")
    known = {c["id"] for c in controllers()}
    out = []
    for cid in ids:
        cid = str(cid)
        if cid not in known:
            raise Invalid(f"unknown controller {cid!r}")
        if cid not in out:
            out.append(cid)
    return out


def names(ids) -> str:
    """"House + Hot Tub" for a list of controller ids."""
    by_id = {c["id"]: c["name"] for c in controllers()}
    return " + ".join(by_id.get(i, i) for i in ids)


def state(cid: str) -> dict:
    async def fetch(client):
        # When Gemstone was asked (before the answer, so never later than the state it describes). It stays
        # with the cached copy: a report's ``sampled_at`` is this, never when the copy was packaged.
        read_at = time.time()
        s = await client.device_state(cid)
        return {"on": bool(s.on_state),
                "pattern": pattern_json(s.pattern) if s.pattern else None,
                "raw": copy.deepcopy(s.pattern.raw) if s.pattern and s.pattern.raw else None,
                "read_at": read_at}
    return cloud.read(f"state:{cid}", 15, fetch)


def public_state(cid: str) -> dict:
    s = state(cid)
    # ``read_at``: when Gemstone was asked, so the page knows a reading is newer than a change Gemstone
    # confirmed (and replaces it) or older (a cached copy, and doesn't).
    return {"on": s["on"], "pattern": s["pattern"], "read_at": s.get("read_at")}


async def _all_folder_patterns(client) -> list:
    seen, out = set(), []
    for page in range(1, 21):
        batch = await client.folder_patterns(page)
        if not batch:
            break
        fresh = 0
        for fp in batch:
            key = (fp.folder_id, fp.pattern.id or fp.id)
            if key in seen:
                continue
            seen.add(key)
            fresh += 1
            out.append(fp)
        if not fresh:
            break
    return out


def _deleted(fp) -> bool:
    raw = getattr(fp, "raw", None) or {}
    return bool(raw.get("deleteAfter") or raw.get("deletedAt") or getattr(fp, "hidden", False))


def ours() -> dict:
    """The account's folders and the patterns in them."""
    async def fetch(client):
        folders = [f for f in await client.folders() if not f.hidden]
        pats = [fp for fp in await _all_folder_patterns(client) if not _deleted(fp)]
        counts: dict[str, int] = {}
        for fp in pats:
            counts[fp.folder_id] = counts.get(fp.folder_id, 0) + 1
        return {
            "folders": [{"id": f.folder_id, "name": f.name, "count": counts.get(f.folder_id, 0),
                         "guest": f.name == GUEST_FOLDER and not f.gemstone_managed,
                         "managed": bool(f.gemstone_managed)} for f in folders],
            "patterns": [pattern_json(fp.pattern, folder=fp.folder_id, fav=bool(fp.is_favorite),
                                      created=fp.created_at.isoformat() if fp.created_at else None)
                         for fp in pats],
        }
    return _mark_owners(cloud.read("ours", 60, fetch))


def _lib_ids() -> set[str]:
    return set(app_state(APP).get("lib_ids") or [])


def _mark_owners(data: dict) -> dict:
    """Tag each saved pattern ``stock`` (Gemstone's: a managed folder or a hearted
    library copy, which keeps the library id) or ``guest`` (in Guest designs)."""
    folders = {f["id"]: f for f in data["folders"]}
    lib = _lib_ids()
    pats = []
    for p in data["patterns"]:
        f = folders.get(p.get("folder")) or {}
        pats.append(dict(p, stock=bool(f.get("managed")) or p["id"] in lib, guest=bool(f.get("guest"))))
    return dict(data, patterns=pats)


def library() -> list[dict]:
    """Gemstone's curated pattern library, with each pattern's category."""
    async def fetch(client):
        out, seen = [], set()
        for page in range(1, 41):
            batch = await client.downloadable_patterns(page)
            if not batch:
                break
            fresh = 0
            for d in batch:
                if d.pattern.id in seen:
                    continue
                seen.add(d.pattern.id)
                fresh += 1
                p = d.pattern
                if d.pattern_name and not p.name:
                    p.name = d.pattern_name
                out.append(pattern_json(p, category=(d.category or "More").strip().title(),
                                        downloads=int(getattr(d, "downloads", 0) or 0)))
            if not fresh:
                break
        # Remembered so a hearted library copy (same id, in our folder) counts as stock.
        app_state(APP).set("lib_ids", [p["id"] for p in out])
        return out
    return cloud.read("library", 6 * 3600, fetch)


# ---------------------------------------------------------------- writes


_playing_lock = threading.Lock()
#: How long after the hub plays something on a controller its readings are not taken as someone
#: else's play: Gemstone's cloud shows the old pattern for several seconds after a write, which
#: counted the old pattern, then ours again, as outside plays (+3 for one play).
OWN_SETTLE = 60.0


def _mark_playing(by_cid: dict, *, ours: bool = True) -> None:
    """Remember what each controller was last seen or told to play (``note_outside_plays``).
    ``ours``: the hub just told it to (its readings settle for OWN_SETTLE seconds)."""
    with _playing_lock:
        store = app_state(APP)
        playing = dict(store.get("playing") or {})
        marked = {cid: str(pid) for cid, pid in by_cid.items() if pid}
        playing.update(marked)
        store.set("playing", playing)
        if ours and marked:
            at = dict(store.get("playing_at") or {})
            at.update({cid: time.time() for cid in marked})
            store.set("playing_at", at)


def note_outside_plays(now=None) -> list[str]:
    """Count designs started somewhere else (the Gemstone app, a timer) as plays, so
    they show in Recently played. A design on several controllers counts once.
    Returns the pattern ids counted."""
    store = app_state(APP)
    seen = dict(store.get("playing") or {})
    ours_at = dict(store.get("playing_at") or {})
    wall = time.time()
    now_playing, counted = {}, []
    for c in controllers():
        if wall - float(ours_at.get(c["id"]) or 0) < OWN_SETTLE:
            continue  # the hub just played on it: the cloud may still show what was on before
        try:
            s = state(c["id"])
        except cloud.CloudError:
            continue
        pid = (s.get("pattern") or {}).get("id")
        if not s.get("on") or not pid:
            continue
        now_playing[c["id"]] = pid
        if seen.get(c["id"]) != pid and pid not in counted:
            counted.append(pid)
    for pid in counted:
        record_play(pid, now)
    if now_playing:
        _mark_playing(now_playing, ours=False)
    return counted


PLAYS_KEEP = 500
_plays_lock = threading.Lock()


def record_play(pattern_id, now=None) -> None:
    """Count a play of ``pattern_id`` on this hub (drives "Recently played" and group order)."""
    if not pattern_id:
        return
    now = now or dt.datetime.now(dt.timezone.utc)
    with _plays_lock:
        store = app_state(APP)
        plays = dict(store.get("plays") or {})
        prev = plays.get(str(pattern_id)) or {}
        plays[str(pattern_id)] = {"n": int(prev.get("n", 0)) + 1, "at": now.isoformat()}
        if len(plays) > PLAYS_KEEP:
            keep = sorted(plays.items(), key=lambda kv: kv[1].get("at", ""), reverse=True)[:PLAYS_KEEP]
            plays = dict(keep)
        store.set("plays", plays)


def plays() -> dict:
    return dict(app_state(APP).get("plays") or {})


# ---------------------------------------------------------------- keep on until

def _zone():
    """The hub's zone as the runtime got it (``BDH_TIME_ZONE``, Django's ``TIME_ZONE`` too)."""
    try:
        return ZoneInfo(os.environ.get("BDH_TIME_ZONE") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return dt.timezone.utc


def _local_now(now=None) -> dt.datetime:
    zone = _zone()
    if now is None:
        return dt.datetime.now(zone)
    if now.tzinfo is None:
        raise ValueError("now must be aware")
    return now.astimezone(zone)


def guest_deadline(now=None) -> dt.datetime:
    """The latest a guest can keep the lights on until."""
    now = _local_now(now)
    limit = now.replace(hour=GUEST_LAST.hour, minute=GUEST_LAST.minute, second=0, microsecond=0)
    return limit if now < limit else now + GUEST_GRACE


def _next_at(hhmm: str, now) -> dt.datetime:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(hhmm or ""))
    if not m:
        raise Invalid("time must be HH:MM")
    at = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
    return at if at > now else at + dt.timedelta(days=1)


#: Bumped when "keep on until" / "lights off tonight" change meaning. 3: hub commands arm them,
#: per controller; rules saved by 0.2 (armed from the app's own pages) are dropped once.
RULES_VERSION = 3


def drop_legacy_rules() -> bool:
    """Drop "keep on until" and "lights off tonight" saved before hub commands armed them, once.

    Runs before every read of either rule (so before anything arms a new one) and on the
    worker's tick: a rule armed by a hub command right after an upgrade is never dropped.
    """
    store = app_state(APP)
    if store.get("rules_version") == RULES_VERSION:
        return False
    store.delete("until")
    store.delete("dark")
    store.set("rules_version", RULES_VERSION)
    logger.info("Dropped keep-on and lights-off rules from an older version; set them again on the hub")
    return True


def _rules_account() -> str:
    """The account armed rules belong to: the running operation's (a command's, a poll's)."""
    return cloud.account_hash(cloud.credentials())


def _until_store() -> tuple[dict, dict]:
    """This account's ``(active rules by controller, retiring rules by rule id)``."""
    drop_legacy_rules()
    v = app_state(APP).get("until")
    if not isinstance(v, dict) or not isinstance(v.get("lights"), dict) or v.get("account") != _rules_account():
        return {}, {}
    lights = {str(k): dict(r) for k, r in v["lights"].items() if isinstance(r, dict) and r.get("at")}
    old = v.get("retiring") if isinstance(v.get("retiring"), dict) else {}
    retiring = {str(k): dict(r) for k, r in old.items() if isinstance(r, dict) and r.get("at") and r.get("cid")}
    return lights, retiring


def until_rules() -> dict:
    """``{controller id: {"at", "from", "guest", "rule"}}``: "keep on until", per controller, for this account.

    Stored as ``{"account", "lights", "retiring"}``: rules armed under another
    account (the settings changed since) are never enforced or shown.
    """
    return _until_store()[0]


def all_until_rules() -> tuple[dict, dict]:
    """``(until_rules(), retiring_rules())`` read together, in one read."""
    return _until_store()


def retiring_rules() -> dict:
    """``{rule id: {"cid", "at", ...}}``: due rules a guest's new rule replaced, kept on their own id
    until the worker has turned their light off (see :func:`arm_until`)."""
    return _until_store()[1]


def save_until(lights: dict, retiring: dict | None = None) -> None:
    """Replace this account's rules (callers hold :data:`rules_lock`; see :func:`change_until`).

    ``retiring`` None keeps the saved retiring rules.
    """
    store = app_state(APP)
    if retiring is None:
        retiring = _until_store()[1]
    if lights or retiring:
        store.set("until", {"account": _rules_account(), "lights": lights, "retiring": retiring})
    else:
        store.delete("until")


#: Every read-modify-write of the armed rules ("keep on until", "lights off tonight") holds this,
#: so two commands (or a command and the worker) never lose each other's change.
rules_lock = threading.RLock()

_controller_locks_guard = threading.Lock()
_controller_locks: dict[str, threading.RLock] = {}


def controller_lock(cid) -> threading.RLock:
    """The one lock for controller ``cid``'s state transitions.

    Every change to a controller runs under it: the vendor write together with
    the rule it arms or clears (power, play, preview, undo, brightness, "keep on
    until", timers, and the worker's off writes). So a guest's light never goes
    on between another transition's write and its rule change. Taken one
    controller at a time, before :data:`rules_lock` and the cloud's write lock,
    never the other way round.
    """
    with _controller_locks_guard:
        return _controller_locks.setdefault(str(cid), threading.RLock())


def rules_for(cid) -> list:
    """The ids of ``cid``'s rules now, active and retiring (a cleanup clears only these)."""
    rules, retiring = _until_store()
    out = [rules[str(cid)].get("rule")] if str(cid) in rules else []
    return out + [rid for rid, r in retiring.items() if r["cid"] == str(cid)]


def new_rule(at, now, *, guest: bool) -> dict:
    """One controller's "keep on until": its own id, so the worker clears only the rule it enforced."""
    return {"at": at.isoformat(), "from": now.isoformat(), "guest": bool(guest), "rule": uuid.uuid4().hex}


def change_until(fn) -> dict:
    """``fn(rules)`` changes a copy of this account's rules in place, atomically; the rules saved."""
    with rules_lock:
        rules = until_rules()
        before = copy.deepcopy(rules)
        fn(rules)
        if rules != before:
            save_until(rules)
        return rules


def arm_until(cids, at, now, *, guest: bool, keep_earlier: bool) -> dict:
    """Give each of ``cids`` a fresh rule (a new id) for ``at``, atomically; this account's rules.

    Arming never keeps an old rule's id, so a worker that is turning the old rule's
    light off can't clear the new rule when it finishes. ``keep_earlier``: a time
    still to come that is earlier than ``at`` is kept (as the fresh rule's time).
    For a guest, a rule already due isn't dropped: it moves to the retiring rules on
    its own id, and the worker still turns that light off and clears only it. The
    guest's light then goes on under the fresh rule, with its own deadline.
    """
    with rules_lock:
        rules, retiring = _until_store()
        for cid in cids:
            cid = str(cid)
            cur = rules.get(cid)
            when = at
            if cur:
                cur_at = dt.datetime.fromisoformat(cur["at"])
                if cur_at <= now:
                    if guest:
                        retiring[cur.get("rule") or uuid.uuid4().hex] = dict(cur, cid=cid)
                elif keep_earlier and cur_at <= at:
                    when = cur_at
            rules[cid] = new_rule(when, now, guest=guest)
        save_until(rules, retiring)
        return rules


def rule_live(cid: str, rule_id) -> bool:
    """Whether ``rule_id`` is still ``cid``'s active rule or one of its retiring ones."""
    rules, retiring = _until_store()
    cur = rules.get(str(cid))
    if cur is not None and cur.get("rule") == rule_id:
        return True
    old = retiring.get(str(rule_id))
    return old is not None and old["cid"] == str(cid)


def clear_until_if(cid: str, rule_id) -> bool:
    """Drop rule ``rule_id`` of ``cid`` only if it is still there (the one the worker enforced)."""
    with rules_lock:
        rules, retiring = _until_store()
        cur = rules.get(str(cid))
        if cur is not None and cur.get("rule") == rule_id:
            del rules[str(cid)]
        elif str(rule_id) in retiring and retiring[str(rule_id)]["cid"] == str(cid):
            del retiring[str(rule_id)]
        else:
            return False
        save_until(rules, retiring)
        return True


def until() -> dict | None:
    """The armed "keep on until" rules: ``{"at": earliest, "ids", "guest", "lights": per controller}``."""
    rules = until_rules()
    if not rules:
        return None
    first = min(rules.values(), key=lambda r: dt.datetime.fromisoformat(r["at"]))
    return {"at": first["at"], "ids": sorted(rules), "guest": any(r.get("guest") for r in rules.values()),
            "lights": rules}


# ---------------------------------------------------------------- autopilot and its schedule
#
# Gemstone's "Autopilot" (``/events/settings``) is one object per home group:
# which controllers it drives, which holidays/teams it celebrates, and the
# daily window (on at sunset +/- an offset, off at a clock time) the lights
# run in. There's no on/off flag: the Gemstone app treats "no controllers" as
# off, so that's what the master switch here does too.

#: Sunset offset bounds and step, in minutes.
ON_OFFSET_MIN, ON_OFFSET_MAX, ON_OFFSET_STEP = -120, 120, 5
#: Off times before this belong to the night before ("past midnight").
NIGHT_ENDS = dt.time(6, 0)
EVENT_PAGES = 5

_EMOJI = {
    "maple_leaf": "🍁", "usa": "🇺🇸", "rabbit_face": "🐰", "airplane": "✈️",
    "christmas_tree": "🎄", "candle": "🕎", "diya_lamp": "🪔", "new_moon": "🌙",
    "sparkler": "🎇", "light_bulb": "💡", "pumpkin": "🎃", "heart": "❤️",
    "shamrock": "☘️", "fireworks": "🎆", "turkey": "🦃",
}
_NAME_EMOJI = (("thanksgiving", "🦃"), ("halloween", "🎃"), ("valentine", "❤️"),
               ("patrick", "☘️"), ("new year", "🎆"))


def emoji(icon: str | None, name: str = "") -> str:
    """An emoji for a Gemstone category icon name (``"maple_leaf"``, ``"assets/icons/airplane.svg"``)."""
    low = (name or "").lower()
    for word, mark in _NAME_EMOJI:
        if word in low:
            return mark
    key = (icon or "").lower()
    if "/" in key:
        key = key.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return _EMOJI.get(key, "✨")


def argb_hex(value) -> str | None:
    """``0xFFRRGGBB`` (the Gemstone app's colour ints) as ``#rrggbb``."""
    if value is None:
        return None
    try:
        return f"#{int(value) & 0xFFFFFF:06x}"
    except (TypeError, ValueError):
        return None


def _hhmm(value) -> dt.time:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(value or ""))
    if not m:
        raise Invalid("time must be HH:MM")
    return dt.time(int(m[1]), int(m[2]))


def homegroup_id() -> str:
    """The home group whose autopilot we edit: the only one, or the first with controllers."""
    async def fetch(client):
        groups = await client.homegroups()
        if len(groups) == 1:
            return groups[0].id
        for g in groups:
            if await client.devices(g.id):
                return g.id
        return groups[0].id if groups else ""
    hg = cloud.read("homegroup", 3600, fetch)
    if not hg:
        raise Invalid("this Gemstone account has no home group")
    return hg


def _settings(ttl: float = 120):
    hg = homegroup_id()
    return cloud.read("autopilot:settings", ttl, lambda c: c.events_settings(hg))


def _events() -> list:
    hg = homegroup_id()

    async def fetch(client):
        out, seen = [], set()
        for page in range(EVENT_PAGES):
            batch = await client.subscribed_events(hg, page)
            fresh = [e for e in batch if e.event_id not in seen]
            if not fresh:
                break
            seen.update(e.event_id for e in fresh)
            out.extend(fresh)
        return sorted(out, key=lambda e: (e.start_date, e.name))
    return cloud.read("autopilot:events", 1800, fetch)


def _categories() -> list:
    return cloud.read("autopilot-categories", 6 * 3600, lambda c: c.events_categories())


def _pct(level) -> int | None:
    return None if level is None else max(1, round(int(level) * 100 / 255))


def _schedule_json(s) -> dict:
    w = s.schedule
    return {"on_time": (w.on_time if w else "") or "sunset",
            "on_offset": int(w.on_offset_minutes) if w else 0,
            "off_time": (w.off_time if w else "") or "",
            "off_offset": int(w.off_offset_minutes) if w else 0}


def _settings_json(s) -> dict:
    return {"enabled": bool(s.device_ids), "device_ids": list(s.device_ids),
            "category_ids": list(s.category_ids),
            "allow_static": bool(s.allow_static_patterns),
            "allow_animated": bool(s.allow_animated_patterns),
            "brightness": _pct(s.brightness), "schedule": _schedule_json(s)}


def _event_json(e, *, patterns: bool = False) -> dict:
    raw = e.raw or {}
    out = {"id": e.event_id, "name": e.name, "category_id": e.category_id,
           "category": e.category_name, "emoji": emoji(e.icon, e.name),
           "color": argb_hex(e.background_color), "start": e.start_date, "end": e.end_date,
           "home": bool(raw.get("isHomeTeam")),
           "count": len(e.static_patterns) + len(e.animated_patterns)}
    if patterns:
        out["patterns"] = ([pattern_json(p, kind="static") for p in e.static_patterns]
                           + [pattern_json(p, kind="animated") for p in e.animated_patterns])
    return out


def categories() -> dict:
    """Autopilot's catalogue, split into holidays (``general``) and sports teams by league."""
    general, teams, leagues = [], [], []
    for c in _categories():
        if c.group == "general":
            general.append({"id": c.id, "name": c.name, "emoji": emoji(c.icon, c.name),
                            "color": argb_hex(c.background_color)})
        else:
            league = (c.group or "other").upper()
            if league not in leagues:
                leagues.append(league)
            teams.append({"id": c.id, "name": c.name, "league": league})
    return {"general": general, "teams": teams, "leagues": leagues}


def _event_day(e, day: dt.date) -> bool:
    try:
        start = dt.date.fromisoformat(str(e.start_date)[:10])
        end = dt.date.fromisoformat(str(e.end_date or e.start_date)[:10])
    except ValueError:
        return False
    return start <= day <= end


def tonight_event(now=None) -> dict | None:
    """Tonight's autopilot event, with its patterns, or None on an ordinary night."""
    day = _local_now(now).date()
    for e in _events():
        if _event_day(e, day):
            return _event_json(e, patterns=True)
    return None


def autopilot(now=None) -> dict:
    """Everything the Autopilot settings page shows."""
    day = _local_now(now).date()
    upcoming = []
    for e in _events():
        try:
            end = dt.date.fromisoformat(str(e.end_date or e.start_date)[:10])
        except ValueError:
            continue
        if end >= day:
            upcoming.append(dict(_event_json(e), tonight=_event_day(e, day)))
    return {"settings": _settings_json(_settings()), "categories": categories(),
            "upcoming": upcoming, "controllers": controllers(), "schedule": schedule(now)}


# --- sunset

def _sun(day: dt.date, lat: float, lon: float, tz, *, rise: bool) -> dt.datetime | None:
    """Sunrise or sunset on ``day`` at ``lat``/``lon`` (NOAA's approximation, about a minute out)."""
    import math

    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    phi = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl))
              - math.tan(phi) * math.tan(decl))
    if not -1 <= cos_ha <= 1:
        return None
    ha = math.degrees(math.acos(cos_ha))
    minutes = 720 - 4 * (lon + (ha if rise else -ha)) - eqtime
    midnight = dt.datetime.combine(day, dt.time(0), tzinfo=dt.timezone.utc)
    return (midnight + dt.timedelta(minutes=minutes)).astimezone(tz)


def sunset(day: dt.date, lat: float, lon: float, tz) -> dt.datetime | None:
    """Sunset on ``day`` at ``lat``/``lon``, or None at the poles."""
    return _sun(day, lat, lon, tz, rise=False)


def sunrise(day: dt.date, lat: float, lon: float, tz) -> dt.datetime | None:
    """Sunrise on ``day`` at ``lat``/``lon``, or None at the poles."""
    return _sun(day, lat, lon, tz, rise=True)


def _site():
    try:
        from bdh_sdk.location import location
    except ImportError:  # pragma: no cover - older bdh-sdk
        return None
    try:
        where = location()
    except Exception:
        return None
    return where if where and where.has_coordinates else None


def sunset_today(now=None) -> dt.datetime | None:
    now = _local_now(now)
    where = _site()
    if where is None:
        return None
    return sunset(now.date(), where.latitude, where.longitude, now.tzinfo)


# --- lights off tonight

def dark() -> dict | None:
    """``{"until": iso, "ids"}`` while the lights are being kept off for the night (this account's)."""
    drop_legacy_rules()
    v = app_state(APP).get("dark")
    if not isinstance(v, dict) or v.get("account") != _rules_account():
        return None
    return v


def save_dark(value: dict | None) -> None:
    """Replace "lights off tonight" (callers hold :data:`rules_lock`)."""
    store = app_state(APP)
    if value:
        store.set("dark", dict(value, account=_rules_account()))
    else:
        store.delete("dark")


def change_dark(fn) -> dict | None:
    """``fn(current)`` -> the new value (None to clear), atomically; the value saved.

    Each saved value gets a new ``rule`` id, so the worker's expiry clears only the one it saw.
    """
    with rules_lock:
        current = dark()
        new = fn(copy.deepcopy(current) if current else None)
        if new != current:
            save_dark(dict(new, rule=uuid.uuid4().hex) if new else None)
        return dark()


def clear_dark_if(rule_id) -> bool:
    with rules_lock:
        current = dark()
        if not current or current.get("rule") != rule_id:
            return False
        save_dark(None)
        return True


# --- which part of a schedule edit went out

PARTIAL_KEEP = 20
_partial_lock = threading.Lock()


def remember_partial(command_id, text: str) -> None:
    """Keep what a schedule edit that stopped partway changed, for the page (the last few)."""
    if not command_id:
        return
    with _partial_lock:
        store = app_state(APP)
        kept = [p for p in (store.get("partial") or []) if isinstance(p, list) and p[0] != str(command_id)]
        kept.append([str(command_id), str(text)[:400]])
        store.set("partial", kept[-PARTIAL_KEEP:])


def partial(command_id) -> str | None:
    for cid, text in app_state(APP).get("partial") or []:
        if cid == str(command_id):
            return text
    return None


def _morning(now) -> dt.datetime:
    at = now.replace(hour=NIGHT_ENDS.hour, minute=NIGHT_ENDS.minute, second=0, microsecond=0)
    return at if at > now else at + dt.timedelta(days=1)


# --- autopilot off-time backstop
#
# Gemstone's cloud turns Autopilot's lights off at the off time, but not
# always: a controller sent a command during the evening (a slider nudge, a
# pattern) can be skipped and left on all night. So once the off time has
# passed, anything Autopilot drives that's still on gets turned off here.

#: How long after the off time to check, so Gemstone gets to do it first.
AUTOPILOT_OFF_GRACE = dt.timedelta(minutes=3)


def _autopilot_off_due(s, now) -> tuple[dt.date, dt.datetime] | None:
    """(night, when to check) for tonight's off time, or None if it can't be worked out."""
    w = s.schedule
    try:
        off = _hhmm(getattr(w, "off_time", None))
    except Invalid:
        return None
    night = now.date() if now.time() >= NIGHT_ENDS else now.date() - dt.timedelta(days=1)
    day = night + dt.timedelta(days=1) if off < NIGHT_ENDS else night
    at = dt.datetime.combine(day, off, tzinfo=now.tzinfo)
    return night, at + dt.timedelta(minutes=getattr(w, "off_offset_minutes", 0) or 0) + AUTOPILOT_OFF_GRACE


# --- the schedule

def schedule(now=None) -> dict:
    """Tonight's schedule as the Tonight screen shows it."""
    now = _local_now(now)
    s = _settings()
    out = dict(_schedule_json(s), autopilot=bool(s.device_ids), dark=dark(),
               sunset=None, on_at=None)
    sun = sunset_today(now)
    if sun is not None:
        out["sunset"] = sun.strftime("%H:%M")
    on_time = out["on_time"]
    if on_time == "sunset" and sun is not None:
        out["on_at"] = (sun + dt.timedelta(minutes=out["on_offset"])).strftime("%H:%M")
    elif on_time not in ("sunset", "sunrise"):
        try:
            out["on_at"] = _hhmm(on_time).strftime("%H:%M")
        except Invalid:
            pass
    return out


def _check_offset(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise Invalid("the sunset offset must be a number of minutes") from None
    if not ON_OFFSET_MIN <= n <= ON_OFFSET_MAX:
        raise Invalid(f"the sunset offset must be between {ON_OFFSET_MIN} and {ON_OFFSET_MAX} minutes")
    if n % ON_OFFSET_STEP:
        raise Invalid(f"the sunset offset goes in steps of {ON_OFFSET_STEP} minutes")
    return n


def _night_minutes(t: dt.time) -> int:
    """Minutes into the evening's night: times before ``NIGHT_ENDS`` are after midnight."""
    m = t.hour * 60 + t.minute
    return m + 24 * 60 if t < NIGHT_ENDS else m


def _on_at(w, now=None) -> dt.time | None:
    """When window ``w`` turns the lights on tonight, or None if that can't be worked out."""
    on_time = getattr(w, "on_time", None) or "sunset"
    if on_time == "sunset":
        sun = sunset_today(now)
        if sun is None:
            return None
        return (sun + dt.timedelta(minutes=w.on_offset_minutes or 0)).time().replace(second=0, microsecond=0)
    if on_time == "sunrise":
        return None
    try:
        return _hhmm(on_time)
    except Invalid:
        return None


def guest_off_after(w, now=None) -> dt.time:
    """A guest's off time must be strictly after this: tonight's on time, or ``GUEST_FALLBACK``."""
    return _on_at(w, now) or GUEST_FALLBACK


def _check_off_time(value, *, admin: bool, after: dt.time | None = None) -> str:
    t = _hhmm(value)
    if not admin:
        last = GUEST_LAST.strftime("%H:%M")
        if _night_minutes(t) > _night_minutes(GUEST_LAST):
            raise Invalid(f"Guests can have the lights go off by {last} at the latest")
        if after is not None and _night_minutes(t) <= _night_minutes(after):
            raise Invalid(f"Pick an off time after the lights come on at {after.strftime('%H:%M')} "
                          f"(and by {last})")
    return t.strftime("%H:%M")


def _apply_schedule(s, *, on_offset=None, off_time=None, admin: bool, now=None) -> bool:
    """Change ``s.schedule`` in place. True if anything changed."""
    from pygemstone.models import EventsScheduleWindow

    w = copy.deepcopy(s.schedule) or EventsScheduleWindow(on_time="sunset", off_time="22:00")
    changed = False
    if on_offset is not None:
        n = _check_offset(on_offset)
        if w.on_time not in ("sunset", "sunrise"):
            w.on_time = "sunset"  # only sunset-relative on times are offered here
        changed |= n != w.on_offset_minutes or s.schedule is None
        w.on_offset_minutes = n
    after = None if admin else guest_off_after(w, now)
    if off_time is not None:
        same = False
        try:
            same = _hhmm(off_time) == _hhmm(w.off_time)
        except Invalid:
            pass
        if not same:  # a guest can leave an admin's later time alone
            w.off_time = _check_off_time(off_time, admin=admin, after=after)
            w.off_offset_minutes = 0
            changed = True
    if after is not None:
        # Whatever a guest changed, the lights must still go off after they come on.
        try:
            current = _hhmm(w.off_time)
        except Invalid:
            current = None
        if current is not None and _night_minutes(current) <= _night_minutes(after):
            raise Invalid(f"The lights would go off at {current.strftime('%H:%M')}, before they come on at "
                          f"{after.strftime('%H:%M')} — pick a later off time")
    s.schedule = w
    return changed


# ---------------------------------------------------------------- schedules
#
# A "schedule" is what the Gemstone app calls a timer: a saved design that
# plays between an on and an off time on some days. Timers belong to one
# controller each, so a schedule on two lights is two timers; timers with the
# same name, days, times and design are shown (and edited) as one schedule.
#
# Timer writes land on the controller a few seconds later, and a second write
# to the same controller while one is pending is dropped, so every write here
# waits for the timer list to show it before the next one goes out. That can
# take longer than a web request may, so the views run saves as a background
# job and the page polls it.

#: What wins when several things want the same lights (measured on a real
#: controller, plus Gemstone's docs): the higher tier, then the latest start,
#: then ``TIE``. When the winner ends the controller goes back to whatever
#: else is still inside its window.
TIER = {"yearly": 3, "autopilot": 2, "weekly": 1, "daily": 1}
TIE = {"weekly": 1}
REPEATS = ("daily", "weekly", "yearly")
SUN_TIMES = ("sunset", "sunrise")
#: Coming up: two weeks, or the season.
PLAN_DAYS = (14, 90)
SUNRISE_FALLBACK = dt.time(7, 0)
TIMER_WAIT = 25.0
_MM_DD = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _timers() -> list:
    hg = homegroup_id()
    return cloud.read("timers", 120, lambda c: c.timers_by_homegroup(hg))


def _timer_key(t) -> tuple:
    return (t.name, json.dumps(t.timer_data.to_api(), sort_keys=True), t.pattern.id if t.pattern else "")


def _groups(timers, known) -> list[dict]:
    """Timers bundled into schedules: ``[{cid: timer}]``, in a stable order."""
    groups: list[dict] = []
    open_: dict[tuple, dict] = {}
    for t in sorted(timers, key=lambda t: t.id):
        if t.timer_data is None or t.assignee_id not in known:
            continue
        key = _timer_key(t)
        g = open_.get(key)
        if g is None or t.assignee_id in g:
            g = open_[key] = {}
            groups.append(g)
        g[t.assignee_id] = t
    return groups


def _sched_json(members: dict, ctrls: list[dict]) -> dict:
    timers = sorted(members.values(), key=lambda t: t.id)
    first = timers[0]
    td = first.timer_data
    lights = [c["id"] for c in ctrls if c["id"] in members]
    by_id = {c["id"]: c["name"] for c in ctrls}
    repeat = td.timer_type if td.timer_type in REPEATS else "daily"
    return {
        "id": first.id, "name": first.name or "Schedule",
        "enabled": all(t.enabled for t in timers),
        "timers": {cid: members[cid].id for cid in lights},
        "lights": lights, "light_names": [by_id[c] for c in lights],
        "repeat": repeat,
        "days": sorted(int(d) for d in (td.days_of_week or [])) if repeat != "daily" else [],
        "start": td.start_date if repeat == "yearly" else None,
        "end": td.end_date if repeat == "yearly" else None,
        "on": td.on_time, "on_offset": int(td.on_offset_minutes or 0) if td.on_time in SUN_TIMES else 0,
        "off": td.off_time,
        "design": pattern_json(first.pattern) if first.pattern else None,
    }


def schedules() -> list[dict]:
    """The home group's schedules, as the Plan tab lists them."""
    ctrls = controllers()
    known = {c["id"] for c in ctrls}
    return [_sched_json(g, ctrls) for g in _groups(_timers(), known)]


def _members(sid: str) -> tuple[dict, dict]:
    """(schedule json, {cid: timer}) for a schedule id."""
    ctrls = controllers()
    known = {c["id"] for c in ctrls}
    for g in _groups(_timers(), known):
        out = _sched_json(g, ctrls)
        if out["id"] == sid:
            return out, g
    raise NotFound("That schedule is gone — it may have been changed in the Gemstone app")


# --- when things play

def _sun_fn(tz):
    """``sun(day, "sunset"|"sunrise")`` for this site, cached, with a fallback when there's no location."""
    where = _site()
    cache: dict = {}

    def sun(day: dt.date, kind: str) -> dt.datetime:
        key = (day, kind)
        if key not in cache:
            at = None
            if where is not None:
                at = (sunrise if kind == "sunrise" else sunset)(day, where.latitude, where.longitude, tz)
            if at is None:
                at = dt.datetime.combine(day, SUNRISE_FALLBACK if kind == "sunrise" else GUEST_FALLBACK,
                                         tzinfo=tz)
            cache[key] = at.replace(second=0, microsecond=0)
        return cache[key]
    return sun


def _sched_on(on: str, offset, day: dt.date, sun, tz) -> dt.datetime:
    if on in SUN_TIMES:
        return sun(day, on) + dt.timedelta(minutes=int(offset or 0))
    return dt.datetime.combine(day, _hhmm(on), tzinfo=tz)


def _sched_off(off: str, start: dt.datetime, sun, tz, offset=0) -> dt.datetime:
    """The first ``off`` after ``start`` (an off before the on is the next morning)."""
    day = start.date()
    for d in (day, day + dt.timedelta(days=1)):
        if off in SUN_TIMES:
            at = sun(d, off)
        else:
            at = dt.datetime.combine(d, _hhmm(off), tzinfo=tz)
        at += dt.timedelta(minutes=int(offset or 0))
        if at > start:
            return at
    return start + dt.timedelta(days=1)


def _weekday(day: dt.date) -> int:
    """Gemstone's day numbers: 0 = Sunday."""
    return (day.weekday() + 1) % 7


def occurs(s: dict, day: dt.date) -> bool:
    """Does schedule ``s`` start on ``day``?"""
    repeat = s["repeat"]
    if repeat == "weekly":
        return _weekday(day) in s["days"]
    if repeat == "yearly":
        if s["days"] and _weekday(day) not in s["days"]:
            return False
        md, a, b = day.strftime("%m-%d"), s["start"] or "", s["end"] or ""
        return a <= md <= b if a <= b else (md >= a or md <= b)
    return True


def _days(first: dt.date, last: dt.date):
    d = first
    while d <= last:
        yield d
        d += dt.timedelta(days=1)


def _entries(scheds, first: dt.date, last: dt.date, tz, sun) -> list[dict]:
    """Every time an enabled schedule plays between two dates."""
    out = []
    for s in scheds:
        if not s["enabled"]:
            continue
        design = s.get("design") or {}
        for day in _days(first, last):
            if not occurs(s, day):
                continue
            try:
                start = _sched_on(s["on"], s["on_offset"], day, sun, tz)
                end = _sched_off(s["off"], start, sun, tz)
            except Invalid:
                break
            out.append({"key": s["id"], "kind": s["repeat"], "name": s["name"], "lights": set(s["lights"]),
                        "start": start, "end": end, "schedule": s["id"],
                        "colors": design.get("colors"), "design": design.get("name")})
    return out


def _autopilot_entries(first: dt.date, last: dt.date, tz, sun) -> list[dict]:
    """Autopilot's nights (its event days) between two dates."""
    try:
        s = _settings()
        events = _events() if s.device_ids else []
    except (cloud.CloudError, Invalid):
        return []
    w = s.schedule
    if not events or w is None:
        return []
    out = []
    for day in _days(first, last):
        e = next((e for e in events if _event_day(e, day)), None)
        if e is None:
            continue
        try:
            start = _sched_on(w.on_time or "sunset", w.on_offset_minutes, day, sun, tz)
            end = _sched_off(w.off_time or NIGHT_ENDS.strftime("%H:%M"), start, sun, tz, w.off_offset_minutes)
        except Invalid:
            return out
        color = argb_hex(e.background_color)
        out.append({"key": f"autopilot:{e.event_id}", "kind": "autopilot",
                    "name": f"{emoji(e.icon, e.name)} {e.name}", "lights": set(s.device_ids),
                    "start": start, "end": end, "schedule": None,
                    "colors": [color] if color else None, "design": None})
    return out


def rank(entry: dict) -> tuple:
    """How strongly an entry claims the lights. Bigger wins."""
    return (TIER.get(entry["kind"], 0), entry["start"], TIE.get(entry["kind"], 0), entry["key"])


def winner(entries, at: dt.datetime) -> dict | None:
    """What plays at ``at``: the strongest entry whose window holds it."""
    live = [e for e in entries if e["start"] <= at < e["end"]]
    return max(live, key=rank) if live else None


def segments(entries, start: dt.datetime, end: dt.datetime) -> list[dict]:
    """Who wins when between ``start`` and ``end``: ``[{entry, start, end}]``."""
    points = {start, end}
    for e in entries:
        for t in (e["start"], e["end"]):
            if start < t < end:
                points.add(t)
    points = sorted(points)
    out: list[dict] = []
    for a, b in itertools.pairwise(points):
        win = winner(entries, a)
        if win is None:
            continue
        if out and out[-1]["entry"] is win and out[-1]["end"] == a:
            out[-1]["end"] = b
        else:
            out.append({"entry": win, "start": a, "end": b})
    return out


def _seg_json(seg) -> dict:
    e = seg["entry"]
    return {"key": e["key"], "kind": e["kind"], "name": e["name"], "design": e["design"],
            "colors": e["colors"], "schedule": e["schedule"],
            "start": seg["start"].isoformat(), "end": seg["end"].isoformat()}


def _loser_json(e) -> dict:
    return {"key": e["key"], "kind": e["kind"], "name": e["name"],
            "start": e["start"].isoformat(), "end": e["end"].isoformat()}


def _night_start(now) -> dt.date:
    return now.date() if now.time() >= NIGHT_ENDS else now.date() - dt.timedelta(days=1)


def plan(days: int = PLAN_DAYS[0], now=None, scheds=None) -> list[dict]:
    """Coming up: what plays each night, per group of lights, with what it beats.

    Nights where the same things win merge into one row:
    ``[{first, last, groups: [{lights, names, segments, losers}]}]``.
    """
    now = _local_now(now)
    tz = now.tzinfo
    sun = _sun_fn(tz)
    ctrls = controllers()
    scheds = schedules() if scheds is None else scheds
    first = _night_start(now)
    last = first + dt.timedelta(days=days - 1)
    entries = (_entries(scheds, first - dt.timedelta(days=1), last + dt.timedelta(days=1), tz, sun)
               + _autopilot_entries(first - dt.timedelta(days=1), last + dt.timedelta(days=1), tz, sun))
    rows: list[dict] = []
    for night in _days(first, last):
        w0 = dt.datetime.combine(night, NIGHT_ENDS, tzinfo=tz)
        w1 = dt.datetime.combine(night + dt.timedelta(days=1), NIGHT_ENDS, tzinfo=tz)
        if night == first:
            w0 = max(w0, now.replace(second=0, microsecond=0))
        here = [e for e in entries if e["start"] < w1 and e["end"] > w0]
        groups: dict[tuple, dict] = {}
        for c in ctrls:
            mine = [e for e in here if c["id"] in e["lights"]]
            segs = segments(mine, w0, w1)
            won = {s["entry"]["key"] for s in segs}
            losers, seen = [], set()
            for e in sorted(mine, key=lambda e: e["start"]):
                if e["key"] not in won and e["key"] not in seen:
                    seen.add(e["key"])
                    losers.append(e)
            if not segs and not losers:
                continue
            sig = (tuple(s["entry"]["key"] for s in segs), tuple(e["key"] for e in losers))
            g = groups.get(sig)
            if g is None:
                g = groups[sig] = {"lights": [], "names": [], "segments": [_seg_json(s) for s in segs],
                                   "losers": [_loser_json(e) for e in losers]}
            g["lights"].append(c["id"])
            g["names"].append(c["name"])
        sig = tuple(sorted((tuple(g["lights"]), k) for k, g in groups.items()))
        if rows and rows[-1]["_sig"] == sig:
            rows[-1]["last"] = night.isoformat()
            continue
        rows.append({"_sig": sig, "first": night.isoformat(), "last": night.isoformat(),
                     "groups": list(groups.values())})
    for r in rows:
        del r["_sig"]
    return rows


def _first_state(lights) -> dict | None:
    for cid in lights:
        try:
            return state(cid)
        except cloud.CloudError:
            continue
    return None


def schedule_now(now=None) -> dict | None:
    """The Tonight line for schedules (shown to everyone, so names and times only).

    ``{"name", "until"}`` while a schedule is playing, ``{"name", "resumes"}``
    once someone has played something else (or turned the lights off) during
    one, ``{"name", "starts", "until"}`` when a schedule wins later today, or
    None when no schedule has the lights tonight.
    """
    now = _local_now(now)
    scheds = [s for s in schedules() if s["enabled"]]
    if not scheds:
        return None
    tz = now.tzinfo
    sun = _sun_fn(tz)
    day = now.date()
    entries = (_entries(scheds, day - dt.timedelta(days=1), day + dt.timedelta(days=8), tz, sun)
               + _autopilot_entries(day - dt.timedelta(days=1), day + dt.timedelta(days=1), tz, sun))
    upcoming = None
    for c in controllers():
        mine = [e for e in entries if c["id"] in e["lights"]]
        win = winner(mine, now)
        if win is None:
            nxt = min((e for e in mine if now < e["start"] and e["start"].date() == day
                       and e["kind"] != "autopilot" and winner(mine, e["start"]) is e),
                      key=lambda e: e["start"], default=None)
            if nxt and (upcoming is None or nxt["start"] < upcoming["start"]):
                upcoming = nxt
            continue
        if win["kind"] == "autopilot":
            continue
        s = _first_state([c["id"]])
        sched = next(x for x in scheds if x["id"] == win["key"])
        playing = (sched.get("design") or {}).get("id")
        if s and s["on"] and (s["pattern"] or {}).get("id") == playing:
            return {"name": win["name"], "until": win["end"].isoformat()}
        nxt = min((e for e in mine if e["start"] > now and e["kind"] != "autopilot"),
                  key=lambda e: e["start"], default=None)
        if nxt is None:
            return None
        return {"name": nxt["name"], "resumes": nxt["start"].isoformat()}
    if upcoming:
        return {"name": upcoming["name"], "starts": upcoming["start"].isoformat(),
                "until": upcoming["end"].isoformat()}
    return None


# --- checking and saving

def _check_mmdd(value, label) -> str:
    value = str(value or "")
    if not _MM_DD.match(value):
        raise Invalid(f"pick a {label} date")
    try:
        dt.date(2024, int(value[:2]), int(value[3:]))
    except ValueError:
        raise Invalid(f"pick a real {label} date") from None
    return value


def _check_time(value, label, allowed) -> str:
    value = str(value or "")
    if value in allowed:
        return value
    if not _HHMM.match(value):
        raise Invalid(f"pick a {label} time")
    return value


def _check_schedule(body: dict) -> dict:
    """The editor's JSON as a schedule (same shape as :func:`schedules`), checked."""
    if not isinstance(body, dict):
        raise Invalid("schedule must be an object")
    lights = check_ids(body.get("lights"))
    pid = str(body.get("design") or "")
    if not pid:
        raise Invalid("pick a design")
    pattern = _resolve({"id": pid})
    repeat = body.get("repeat", "daily")
    if repeat not in REPEATS:
        raise Invalid("pick how it repeats")
    days: list[int] = []
    if repeat != "daily":
        raw = body.get("days")
        if repeat == "yearly" and not raw:
            raw = list(range(7))
        if not isinstance(raw, list) or not raw:
            raise Invalid("pick at least one day")
        try:
            days = sorted({int(d) for d in raw})
        except (TypeError, ValueError):
            raise Invalid("days must be 0 (Sun) to 6 (Sat)") from None
        if any(not 0 <= d <= 6 for d in days):
            raise Invalid("days must be 0 (Sun) to 6 (Sat)")
    start = end = None
    if repeat == "yearly":
        start = _check_mmdd(body.get("start"), "start")
        end = _check_mmdd(body.get("end") or start, "end")
    on = _check_time(body.get("on"), "on", SUN_TIMES)
    off = _check_time(body.get("off"), "off", ("sunrise",))
    offset = 0
    if on in SUN_TIMES:
        offset = _check_offset(body.get("on_offset", 0))
    if on == off:
        raise Invalid("the off time has to be different from the on time")
    name = " ".join(str(body.get("name") or "").split())[:60] or pattern.name or "Schedule"
    return {"id": str(body.get("id") or "") or None, "name": name, "lights": lights, "repeat": repeat,
            "days": days, "start": start, "end": end, "on": on, "on_offset": offset, "off": off,
            "enabled": bool(body.get("enabled", True)), "pattern": pattern,
            "design": {"id": pattern.id, "name": pattern.name}}


def _clash(s: dict, others: list[dict], today: dt.date) -> dict | None:
    """Another enabled schedule that would start at exactly the same moment on the same lights.

    That's the one case the controller doesn't settle predictably, so saving it is refused.
    """
    for o in others:
        if (o["id"] == s["id"] or not o["enabled"] or TIER[o["repeat"]] != TIER[s["repeat"]]
                or (o["on"], o["on_offset"]) != (s["on"], s["on_offset"])
                or not set(o["lights"]) & set(s["lights"])):
            continue
        if any(occurs(s, d) and occurs(o, d) for d in _days(today, today + dt.timedelta(days=366))):
            return o
    return None


def _check_clash(s: dict, others: list[dict], now=None) -> None:
    other = _clash(s, others, _local_now(now).date())
    if other is not None:
        raise Invalid(f"“{other['name']}” already starts at that time on those lights — "
                      "pick a different on time")


def _timer_data(s: dict):
    from pygemstone import TimerData

    td = TimerData(timer_type=s["repeat"], on_time=s["on"], off_time=s["off"],
                   days_of_week=s["days"] or None, start_date=s["start"], end_date=s["end"],
                   on_offset_minutes=s["on_offset"] if s["on"] in SUN_TIMES else None)
    try:
        td.validate()
    except ValueError as exc:
        raise Invalid(str(exc)) from None
    return td


def check_save(body: dict, now=None) -> dict:
    """Check an edit before it's saved (fast, so the editor gets errors straight away)."""
    s = _check_schedule(body)
    current = schedules()
    if s["id"] and not any(o["id"] == s["id"] for o in current):
        raise NotFound("That schedule is gone — it may have been changed in the Gemstone app")
    if s["enabled"]:
        _check_clash(s, current, now)
    return s


def check_toggle(sid: str, enabled: bool, now=None) -> dict:
    s, _ = _members(str(sid or ""))
    if enabled:
        _check_clash(dict(s, enabled=True), schedules(), now)
    return s


# --- the background job


# ---------------------------------------------------------------- designs and folders

def _folder_list() -> list:
    return cloud.read("folders", 60, lambda c: c.folders())


def _owner_id() -> str:
    async def fetch(client):
        return (await client.account_profile()).id
    return cloud.read("owner", 3600, fetch)


def _clean_name(name) -> str:
    return " ".join(str(name or "").split())[:60]


def _design(design_id) -> dict | None:
    if not design_id:
        return None
    for p in ours()["patterns"]:
        if p["id"] == design_id:
            return p
    return None


class NotFound(LookupError):
    """The design (or undo token) isn't there any more (404)."""

