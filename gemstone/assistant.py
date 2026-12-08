"""Assistant tools: what the Gemstone lights are doing.

``set_lights`` stays listed so the assistant knows the lights exist, but it
only says to use the Gemstone tile: changing the lights is a hub command,
and the assistant can't send one until the hub gives tools a ticket.
"""
import datetime as dt
import logging
import threading

from bdh_sdk import ALL_MODES
from bdh_sdk.plugins import ADMIN
from bdh_sdk.tools import Tool, ToolError

from .connector import reads
from .matching import (Ambiguous, NoMatch, Zones, pct)

log = logging.getLogger(__name__)

LIGHTS_STATUS = "lights_status"
SET_LIGHTS = "set_lights"
STEP = 20
CONTROLLERS_TTL = 300
LIBRARY_TTL = 6 * 3600

DOWN = "Gemstone isn't answering right now. Try again in a minute."
NOT_SET_UP = "The Gemstone lights aren't set up yet."
FAILED = "The Gemstone lights didn't respond."

_warming = threading.Lock()


def _warm():
    """Load the controllers and the pattern library in the background, so listing
    tools stays fast and a pattern only in Gemstone's library can be found."""
    if not reads.configured() or not _warming.acquire(blocking=False):
        return

    def run():
        try:
            reads.controllers()
            reads.library_patterns()
        except Exception:  # noqa: BLE001 - only a warm-up
            log.debug("gemstone assistant warm-up failed", exc_info=True)
        finally:
            _warming.release()
    threading.Thread(target=run, name="gemstone-assistant-warm", daemon=True).start()


# ---------------------------------------------------------------- zones

def _primary(ctrls):
    return max(ctrls, key=lambda c: c.get("leds", 0))["id"] if len(ctrls) > 1 else None


def _label(c, primary):
    # The main controller is often named after the product ("BDL-Gemstone"): call it the house.
    if c["id"] == primary and "gemstone" in c["name"].casefold():
        return "House"
    return c["name"]


def _zones(ctrls):
    primary = _primary(ctrls)
    return Zones([{"id": c["id"], "name": c["name"], "label": _label(c, primary)} for c in ctrls], primary)


def _controllers():
    try:
        return reads.controllers()
    except reads.NotConfigured:
        raise ToolError(NOT_SET_UP) from None
    except reads.CloudError:
        raise ToolError(DOWN) from None


def _targets(text):
    ctrls = _controllers()
    try:
        found = _zones(ctrls).resolve(text)
    except (NoMatch, Ambiguous) as exc:
        raise ToolError(str(exc)) from None
    return found


# ---------------------------------------------------------------- times

def _local(value):
    from django.utils import timezone

    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value)
    return timezone.localtime(value) if timezone.is_aware(value) else value


def _clock(value):
    """"4 PM", "4:46 PM" for a datetime, ISO string or "HH:MM"."""
    if isinstance(value, str) and len(value) == 5 and value[2] == ":":
        value = dt.datetime.combine(dt.date.today(), dt.time.fromisoformat(value))
    else:
        value = _local(value)
    hour = value.hour % 12 or 12
    ampm = "AM" if value.hour < 12 else "PM"
    return f"{hour} {ampm}" if value.minute == 0 else f"{hour}:{value.minute:02d} {ampm}"


def _until_note(ids=None):
    u = reads.until()
    if not u or (ids is not None and not set(ids) & set(u.get("ids") or ())):
        return ""
    return f" They turn off at {_clock(u['at'])}."


# ---------------------------------------------------------------- status

def _state(cid):
    try:
        return reads.state(cid)
    except reads.CloudError:
        return None


def _schedule_line():
    parts = []
    try:
        now = reads.schedule_now()
    except Exception:  # noqa: BLE001 - nice to have
        now = None
    if now:
        if now.get("until") and not now.get("starts"):
            parts.append(f"The {now['name']} schedule runs until {_clock(now['until'])}.")
        elif now.get("starts"):
            parts.append(f"The {now['name']} schedule turns them on at {_clock(now['starts'])}"
                         + (f" until {_clock(now['until'])}." if now.get("until") else "."))
        elif now.get("resumes"):
            parts.append(f"The {now['name']} schedule comes back at {_clock(now['resumes'])}.")
    try:
        s = reads.schedule()
    except Exception:  # noqa: BLE001
        s = None
    if s and s.get("autopilot") and not now:
        text = "Autopilot is on"
        if s.get("on_at"):
            text += f" from {_clock(s['on_at'])}"
        if s.get("off_time"):
            text += f" {'to' if s.get('on_at') else 'until'} {_clock(s['off_time'])}"
        try:
            ev = reads.tonight_event()
        except Exception:  # noqa: BLE001
            ev = None
        if ev and ev.get("name"):
            text += f", showing {ev['name']}"
        parts.append(text + ".")
    if s and s.get("dark"):
        parts.append("They're being kept off tonight.")
    return " ".join(parts)


def _status(args):
    found = _targets(args.get("zone"))
    lines = []
    for z in found:
        s = _state(z["id"])
        if s is None:
            lines.append(f"{z['label']}: not answering")
            continue
        p = s.get("pattern") or {}
        if s["on"]:
            line = f"{z['label']}: on"
            if p.get("name"):
                line += f", {p['name']}"
            if p.get("brightness") is not None:
                line += f", {pct(p['brightness'])}%"
        else:
            line = f"{z['label']}: off"
        lines.append(line)
    text = ". ".join(lines) + "."
    if any((_state(z["id"]) or {}).get("on") for z in found):
        text += _until_note([z["id"] for z in found])
    extra = _schedule_line()
    return text + (" " + extra if extra else "")


# ---------------------------------------------------------------- set

#: What ``set_lights`` says until voice can send hub commands (it needs a tool ticket from the hub).
NO_VOICE = "I can't change the outside lights by voice right now. Use the Gemstone tile on the screen."


def _set(args, mode):
    """Changing the lights is a hub command now, and voice can't send one yet: say where to do it."""
    return NO_VOICE


# ---------------------------------------------------------------- tools

def _zone_names():
    ctrls = reads.peek("controllers", CONTROLLERS_TTL)
    if ctrls is None:
        _warm()
        return []
    primary = _primary(ctrls)
    return [_label(c, primary) for c in ctrls]


def tools(mode=None):
    names = _zone_names()
    extra = f" The lights are: {', '.join(names)}." if names else ""
    zone = {"type": "string",
            "description": "Which lights, in the guest's words. Leave it out (or say outside / all) for every "
                           "Gemstone light; 'house' is the lights on the building." + extra}
    return [
        Tool(
            id=LIGHTS_STATUS,
            title="Outside lights status",
            description="What the Gemstone lights (the permanent coloured outdoor lights on the lodge) are "
                        "doing: on or off, the pattern and brightness, and tonight's schedule.",
            params={"type": "object", "properties": {"zone": zone}},
            modes=ALL_MODES,
            readonly=True,
        ),
        Tool(
            id=SET_LIGHTS,
            title="Set outside lights",
            description="Control the Gemstone lights (permanent coloured outdoor lights on the lodge): turn on "
                        "or off, play a saved pattern (e.g. Christmas, Canucks), a solid colour, or set "
                        "brightness. Dim = brightness_change down. Not for indoor lights.",
            params={"type": "object", "properties": {
                "zone": zone,
                "on": {"type": "boolean", "description": "true to turn on, false to turn off"},
                "pattern": {"type": "string",
                            "description": "A pattern name or theme in the guest's words, e.g. 'christmas', "
                                           "'halloween', 'canucks'. Turns the lights on."},
                "color": {"type": "string",
                          "description": "A solid colour, e.g. blue, red, warm white, purple. Turns the "
                                         "lights on."},
                "brightness": {"type": "integer", "minimum": 0, "maximum": 100,
                               "description": "Brightness percent (0 turns them off)"},
                "brightness_change": {"type": "string", "enum": ["up", "down"],
                                      "description": "Brighter or dimmer than now, instead of brightness"},
                "by": {"type": "integer", "minimum": 1, "maximum": 100,
                       "description": f"How much brighter or dimmer, in percent (default {STEP})"},
            }},
            modes=ALL_MODES,
        ),
    ]


RUNNERS = {LIGHTS_STATUS: lambda a, m: _status(a), SET_LIGHTS: _set}


def run_tool(tool_id, args, mode=None):
    runner = RUNNERS.get(tool_id)
    if runner is None:
        raise ToolError(f"Unknown tool {tool_id!r}")
    token = reads.actor.set("admin" if mode == ADMIN else "guest")
    try:
        return runner(args or {}, mode)
    except ToolError:
        raise
    except reads.NotConfigured:
        raise ToolError(NOT_SET_UP) from None
    except reads.CloudError:
        raise ToolError(DOWN) from None
    except reads.Invalid as exc:
        raise ToolError(str(exc)) from None
    except Exception:  # noqa: BLE001
        log.exception("assistant tool %s failed", tool_id)
        raise ToolError(FAILED) from None
    finally:
        reads.actor.reset(token)
