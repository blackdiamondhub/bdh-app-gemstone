"""The rest of the app's only way into the connector (``bdh_sdk.lint`` enforces it).

Readings (controllers, what they're playing, tonight's plan, the library) and
the hub's view of each controller come from here. So do the library edits
(saving a design, a folder, a favourite): they change Gemstone's design
list, never what the lights do, so they don't go through a hub command.
Anything that changes the lights is a hub command to ``execute``.

Every read and edit here runs in a ``cloud.operation``: the page request's
(:func:`operation`, opened once per request by the views), or one of its own
when called outside one (the homepage tile, the assistant).
"""

import functools

from . import cloud, core, library, snapshot


def operation():
    """One page request's operation: the saved account read once, one client, for all its reads."""
    return cloud.operation()


def _in_operation(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        if cloud.active() is not None:
            return fn(*args, **kwargs)
        with cloud.operation():
            return fn(*args, **kwargs)
    return run


# Errors the pages turn into responses.
CloudError = cloud.CloudError
NotConfigured = cloud.NotConfigured
Invalid = core.Invalid
Forbidden = core.Forbidden
NotFound = core.NotFound

# Constants the pages show.
APP = core.APP
GUEST_FOLDER = core.GUEST_FOLDER
GUEST_LAST = core.GUEST_LAST
GUEST_FALLBACK = core.GUEST_FALLBACK
GUEST_KEEP_DAYS = core.GUEST_KEEP_DAYS
ANIMATIONS = core.ANIMATIONS
MORE_ANIMATIONS = core.MORE_ANIMATIONS
PLAN_DAYS = core.PLAN_DAYS

#: "admin" or "guest" while a page request runs, for the activity log.
actor = core.actor

configured = cloud.configured
peek = cloud.peek

# Reads.
controllers = _in_operation(core.controllers)
state = _in_operation(core.state)
public_state = _in_operation(core.public_state)
until = _in_operation(core.until)
dark = _in_operation(core.dark)
guest_deadline = _in_operation(core.guest_deadline)
schedule = _in_operation(core.schedule)
schedule_now = _in_operation(core.schedule_now)
tonight_event = _in_operation(core.tonight_event)
library_patterns = _in_operation(core.library)
ours = _in_operation(core.ours)
plays = _in_operation(core.plays)
autopilot = _in_operation(core.autopilot)
schedules = _in_operation(core.schedules)
plan = _in_operation(core.plan)
activity = _in_operation(core.activity)
check_save = _in_operation(core.check_save)
check_toggle = _in_operation(core.check_toggle)

# Library edits (no effect on the lights).
save_design = _in_operation(library.save_design)
delete_design = _in_operation(library.delete_design)
restore_design = _in_operation(library.restore_design)
set_favorite = _in_operation(library.set_favorite)
new_folder = _in_operation(library.new_folder)
partial = core.partial

def hub(cid):
    """What the hub said about controller ``cid``: ``{"status", "key"}`` (status ``unknown`` before a poll)."""
    r = snapshot.registrations().get(str(cid)) or {}
    status = r.get("status") or "unknown"
    return {"status": status, "key": r.get("key") if status == "connected" else None}


def connected_ids():
    return snapshot.connected_ids()


def poke():
    """Ask the worker for a poll now (after a command)."""
    from . import worker

    worker.poke()
