"""Every Gemstone write goes through :func:`write`; a hub command's first write takes the hub's permit.

``write.py`` runs a command's writer inside :func:`permitted`. The first
vendor write then calls ``ap.preflight(cmd)`` right before it is sent (after
the cloud's write gap), and a refusal stops it with :class:`Refused`:
nothing is sent. The command's later writes (an undo's play and then off)
go out under the same permit. The worker's automations write with no
command (they report ``cause="connector_schedule"``) and take no permit.
"""
from __future__ import annotations

import contextlib
import contextvars

from . import cloud

_permit: contextvars.ContextVar[_Permit | None] = contextvars.ContextVar("gemstone_permit", default=None)


class Refused(Exception):
    """The hub's preflight said no: nothing was sent."""

    def __init__(self, refused):
        super().__init__(refused.reason)
        self.refused = refused


class _Permit:
    def __init__(self, check):
        self.check = check
        self.passed = False

    def __call__(self):
        if self.passed:
            return
        refused = self.check()
        if refused:
            raise Refused(refused)
        self.passed = True


@contextlib.contextmanager
def permitted(check):
    """Run the block's writes under one permit; ``check()`` is None (go) or an ``ap.Refused``.

    Yields the permit; its ``passed`` says whether any write may have been sent.
    """
    permit = _Permit(check)
    token = _permit.set(permit)
    try:
        yield permit
    finally:
        _permit.reset(token)


def take():
    """Take the current command's permit now (no-op outside a command).

    For a command whose first effect is the connector's own state (arming
    "keep on until" or "lights off tonight"), not a vendor write: the permit
    must come before that state changes, or a refused command would still arm it.
    """
    permit = _permit.get()
    if permit is not None:
        permit()


def write(fn, *, invalidate=()):
    """``cloud.write`` with the current command's permit, if there is one."""
    return cloud.write(fn, invalidate=invalidate, before=_permit.get())
