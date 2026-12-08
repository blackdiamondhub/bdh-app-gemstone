"""Every Gemstone write goes through :func:`write`; a hub command's first write takes the hub's permit.

``write.py`` runs a command's writer inside :func:`permitted`. Right before
each vendor write (after the login, the reads and the cloud's write gap):

1. the saved Gemstone account must still be the one the command was checked
   against (``cloud.check_pinned``);
2. the first write calls ``ap.preflight(cmd)``, and a refusal stops it with
   :class:`Refused`: nothing is sent;
3. one permit is one vendor write. Only a schedule edit (one timer per
   light, ``writes=None``) sends more, and each of those is checked against
   the command's send-by time right before it goes; past it, nothing more
   is sent and the command ends uncertain.

The worker's automations write with no command (they report
``cause="connector_schedule"``) and take no permit.
"""
from __future__ import annotations

import contextlib
import contextvars
import time

from bdh_sdk import appliances as ap
from bdh_sdk import settings as sdk_settings

from . import cloud

_permit: contextvars.ContextVar[_Permit | None] = contextvars.ContextVar("gemstone_permit", default=None)


class Refused(Exception):
    """The hub's preflight said no: nothing was sent."""

    def __init__(self, refused):
        super().__init__(refused.reason)
        self.refused = refused


class SendByPassed(RuntimeError):
    """A later write of a multi-write command found its send-by time gone: not sent."""


class TooManyWrites(RuntimeError):
    """A second vendor write under a one-write permit: not sent."""


def _strict_saved():
    with sdk_settings.strict(time.monotonic() + 5):
        return cloud.saved_credentials()


class _Permit:
    def __init__(self, check, send_by=None, writes=1):
        self.check = check
        self.send_by = send_by
        self.writes = writes  # None: any number (a schedule edit), each checked against send_by
        self.sent = 0
        self.passed = False

    def _account(self):
        try:
            cloud.check_pinned(_strict_saved)
        except cloud.AccountChanged:
            if not self.passed:
                raise Refused(ap.Refused("connector_changed", "The Gemstone account changed. Nothing was sent."))
            raise
        except Exception:
            if not self.passed:
                raise Refused(ap.Refused("hub_unreachable",
                                         "The hub couldn't confirm the Gemstone account. Nothing was sent."))
            raise

    def __call__(self, write=False):
        """Before a vendor write (``write``) or before arming the connector's own state."""
        if write:
            self._account()
        if not self.passed:
            refused = self.check()
            if refused:
                raise Refused(refused)
            self.passed = True
        elif write:
            if self.writes is not None and self.sent >= self.writes:
                raise TooManyWrites("one vendor write per command")
            if self.send_by is not None and ap._clock() >= self.send_by:
                raise SendByPassed("the command's send-by time passed before this write")
        if write:
            self.sent += 1


@contextlib.contextmanager
def permitted(check, *, send_by=None, writes=1):
    """Run the block's writes under one permit; ``check()`` is None (go) or an ``ap.Refused``.

    ``writes`` is how many vendor writes the permit allows (None: any, each before
    ``send_by``). Yields the permit; its ``passed`` says whether any write may have been sent.
    """
    permit = _Permit(check, send_by, writes)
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
    permit = _permit.get()
    return cloud.write(fn, invalidate=invalidate, before=(lambda: permit(write=True)) if permit else None)
