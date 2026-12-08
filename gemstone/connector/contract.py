"""Gemstone's extension of ``lights/1`` (seam S1): what only a Gemstone controller adds.

The base type carries ``power`` and ``brightness_pct``. This adds playing a
saved or library pattern, previewing a design, undo, "keep on until",
"lights off tonight", tonight's Autopilot window, and the admin-only
Autopilot settings and timers (Gemstone's own schedules, which run later on
the controller).

Pattern ids are checked by the connector against the account's folders and
library, not by a dynamic enum: a descriptor is at most 4 KB, which holds
about 50 UUIDs, and the account has hundreds of patterns.

Nothing here imports the rest of the connector, so ``plugin.py`` can read it.
"""

from bdh_sdk.appliance_contracts import STR, ControlDef, Extension, SensorDef

ID = "gemstone.lights/1"
BASE = "lights/1"

#: The nine animations on the Create grid, as (label, Gemstone name).
ANIMATIONS = (
    ("Solid", "motionless"), ("Twinkle", "starry"), ("Chase", "chase"), ("Flow", "flow"),
    ("Wave", "wave"), ("Fireworks", "fireworks"), ("Fade", "fade"), ("Pulse", "pulse"),
    ("Marquee", "marquee"),
)
#: Everything else the controllers know, for "More animations".
MORE_ANIMATIONS = (
    "ghost", "pacman", "accent", "isofade", "around", "multipulse", "sway", "glitter",
    "gradient", "stack", "tremor", "stretch", "spectrum", "pyramid_chase", "smooth",
    "gradient_wave", "flicker", "spotlight", "eyeball", "glitch",
)
ANIMATION_NAMES = frozenset(a for _, a in ANIMATIONS) | frozenset(MORE_ANIMATIONS)
MAX_COLORS = 20
PARAM_MAX = 200

_HEX = {"type": "str", "max_length": 7}
_ID = {"type": "str", "max_length": 80}
_HHMM = {"type": "str", "max_length": 5}
_PARAM = {"type": "int", "min": 0, "max": PARAM_MAX}

#: A design from the Create editor (``core.pattern_from_spec`` checks it again).
SPEC = {
    "animation": {"type": "enum", "values": sorted(ANIMATION_NAMES), "required": True},
    "colors": {"type": "list", "max_items": MAX_COLORS, "items": _HEX, "required": True},
    "brightness": {"type": "int", "min": 1, "max": 100},
    "speed": {"type": "int", "min": 0, "max": 255},
    "direction": {"type": "int", "min": 0, "max": 4},
    "background": _HEX,
    "params": {"type": "object", "fields": {"on": _PARAM, "off": _PARAM, "length": _PARAM, "spacing": _PARAM}},
    "name": {"type": "str", "max_length": 60},
}

#: A schedule from the Plan editor (``core.check_save`` checks it again).
SCHEDULE = {
    "id": _ID,
    "name": {"type": "str", "max_length": 60},
    "lights": {"type": "list", "max_items": 20, "items": _ID, "required": True},
    "repeat": {"type": "enum", "values": ["daily", "weekly", "yearly"], "required": True},
    "days": {"type": "list", "max_items": 7, "items": {"type": "int", "min": 0, "max": 6}},
    "start": _HHMM,
    "end": _HHMM,
    "on": {"type": "str", "max_length": 7, "required": True},
    "on_offset": {"type": "int", "min": -120, "max": 120},
    "off": {"type": "str", "max_length": 7, "required": True},
    "design": _ID,
    "enabled": {"type": "bool"},
}

_TONIGHT = {"on_offset": {"type": "int", "min": -120, "max": 120, "step": 5}, "off_time": _HHMM}

#: Rates: what a guest may do is the same as ``lights/1``'s power and brightness.
_GUEST = {"guest": "30/min", "cap": "60/min"}
_ADMIN = {"admin": "60/h", "cap": "120/h"}

GEMSTONE_LIGHTS = Extension(
    ID, "Gemstone lights", extends=BASE, owner="gemstone",
    sensors={
        "gemstone_pattern_id": SensorDef(STR),
        "gemstone_pattern_name": SensorDef(STR),
    },
    controls={
        "gemstone_play": ControlDef(
            type="object", kind="action", label="Play a pattern",
            # One of ``pattern`` (a saved or library pattern id) or ``color`` (a solid colour).
            fields={"pattern": _ID, "color": _HEX, "name": {"type": "str", "max_length": 40},
                    "brightness": {"type": "int", "min": 1, "max": 100}},
            observe=None, guest=True, rate=_GUEST),
        "gemstone_preview": ControlDef(
            type="object", kind="action", label="Show a design",
            fields={"spec": {"type": "object", "fields": SPEC, "required": True}, "start": {"type": "bool"}},
            observe=None, guest=True, rate=_GUEST),
        "gemstone_undo": ControlDef(
            type="object", kind="action", label="Undo",
            fields={"of": {"type": "str", "max_length": 64, "required": True}},
            observe=None, guest=True, rate=_GUEST),
        "gemstone_keep_on": ControlDef(
            type="object", kind="action", label="Keep on until",
            fields={"until": dict(_HHMM, required=True)},
            observe=None, guest=True, rate=_GUEST),
        "gemstone_dark_tonight": ControlDef(
            type="bool", kind="action", label="Lights off tonight",
            observe=None, guest=True, rate=_GUEST),
        "gemstone_tonight": ControlDef(
            type="object", kind="action", label="Tonight's on and off times",
            fields=_TONIGHT, observe=None, guest=True, rate=_GUEST),
        "gemstone_autopilot": ControlDef(
            type="object", kind="action", label="Change Autopilot",
            fields={
                "enabled": {"type": "bool"},
                "device_ids": {"type": "list", "max_items": 20, "items": _ID},
                "allow_static": {"type": "bool"},
                "allow_animated": {"type": "bool"},
                "brightness": {"type": "int", "min": 1, "max": 100},
                "add_categories": {"type": "list", "max_items": 64, "items": _ID},
                "remove_categories": {"type": "list", "max_items": 64, "items": _ID},
                "schedule": {"type": "object", "fields": _TONIGHT},
            },
            observe=None, guest=False, rate=_ADMIN),
        "gemstone_timer_edit": ControlDef(
            type="object", kind="action", label="Change a schedule",
            fields={
                "op": {"type": "enum", "values": ["save", "enable", "disable", "delete"], "required": True},
                "schedule": {"type": "object", "fields": SCHEDULE},
                "id": _ID,
            },
            observe=None, guest=False, rate=_ADMIN),
    },
)

#: The controls that change a controller now (the rest change Gemstone's settings).
DEVICE_CONTROLS = ("power", "brightness_pct", "gemstone_play", "gemstone_preview", "gemstone_undo",
                   "gemstone_keep_on", "gemstone_dark_tonight")
#: Account-wide controls, sent to the anchor controller (the lowest connected id).
ACCOUNT_CONTROLS = ("gemstone_tonight", "gemstone_autopilot")
TIMER_CONTROL = "gemstone_timer_edit"
CONTROLS = DEVICE_CONTROLS + ACCOUNT_CONTROLS + (TIMER_CONTROL,)
