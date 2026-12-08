"""The rest of the app's only way into the connector (``bdh_sdk.lint`` enforces it).

Readings (controllers, what they're playing, tonight's plan, the library) and
the hub's view of each controller come from here. So do the library edits
(saving a design, a folder, a favourite): they change Gemstone's design
list, never what the lights do, so they don't go through a hub command.
Anything that changes the lights is a hub command to ``execute``.
"""

from . import cloud, core, library, snapshot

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
controllers = core.controllers
state = core.state
public_state = core.public_state
until = core.until
dark = core.dark
guest_deadline = core.guest_deadline
schedule = core.schedule
schedule_now = core.schedule_now
tonight_event = core.tonight_event
library_patterns = core.library
ours = core.ours
plays = core.plays
autopilot = core.autopilot
schedules = core.schedules
plan = core.plan
activity = core.activity
check_save = core.check_save
check_toggle = core.check_toggle

# Library edits (no effect on the lights).
save_design = library.save_design
delete_design = library.delete_design
restore_design = library.restore_design
set_favorite = library.set_favorite
new_folder = library.new_folder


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
