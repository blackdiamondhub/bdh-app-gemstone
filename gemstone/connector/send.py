"""Every Gemstone write goes through :func:`write`; a hub command's first write takes the hub's permit.

``write.py`` runs a command inside its own ``cloud.operation`` (the account
it was checked against, its own client, its send-by time) and its writer
inside :func:`permitted`. Right before each vendor write (after the login,
the reads and the cloud's write gap):

1. the saved Gemstone account must still be the operation's;
2. the first write calls ``ap.preflight(cmd)``, and a refusal stops it with
   :class:`Refused`: nothing is sent. The account is checked again after
   preflight, right before the write (same permit, same send-by time); if it
   changed meanwhile, nothing is sent. The permit was taken, so the S4 seam
   allows no refusal any more: the attempt ends with no answer and the hub
   reports it uncertain ("Not confirmed"), never a write through the new account;
3. one permit is one vendor write. Only a schedule edit (one timer per
   light, ``writes=None``) sends more;
4. the operation checks the send-by time at the write itself; past it,
   nothing more is sent and the command ends uncertain.

The worker's automations write with no command (they report
``cause="connector_schedule"``) and take no permit; their operation checks
the account before each write.
"""
from __future__ import annotations

import contextlib
import contextvars

from bdh_sdk import appliances as ap

from . import cloud

_permit: contextvars.ContextVar[_Permit | None] = contextvars.ContextVar("gemstone_permit", default=None)

SendByPassed = cloud.SendByPassed


class Refused(Exception):
    """The hub's preflight said no: nothing was sent."""

    def __init__(self, refused):
        super().__init__(refused.reason)
        self.refused = refused


class TooManyWrites(RuntimeError):
    """A second vendor write under a one-write permit: not sent."""


class _Permit:
    def __init__(self, check, writes=1):
        self.check = check
        self.writes = writes  # None: any number (a schedule edit)
        self.sent = 0
        self.acked = 0  # writes whose reply carried that endpoint's positive acknowledgment
        self.passed = False

    @property
    def confirmed(self):
        """Gemstone positively acknowledged everything this command did: at least one vendor write, and
        every write sent came back with its endpoint's acknowledgment (:func:`write`'s ``ack``). A command
        whose effect is only the connector's own state (Keep On, ending Lights off tonight) took the permit with
        :func:`take` and sent nothing, so it is never confirmed."""
        return self.sent > 0 and self.acked == self.sent

    def _account(self):
        try:
            cloud.current().check_account()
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
            if write:
                # The account may have changed while the hub answered: check it again right
                # before the write (no new permit, no new deadline). AccountChanged: nothing is sent.
                self._account()
        elif write and self.writes is not None and self.sent >= self.writes:
            raise TooManyWrites("one vendor write per command")
        if write:
            self.sent += 1


@contextlib.contextmanager
def permitted(check, *, writes=1):
    """Run the block's writes under one permit; ``check()`` is None (go) or an ``ap.Refused``.

    ``writes`` is how many vendor writes the permit allows (None: any). Yields the
    permit; its ``passed`` says whether any write may have been sent.
    """
    permit = _Permit(check, writes)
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


def write(fn, *, invalidate=(), cid=None, label=None, ack=None):
    """``cloud.write`` in the running operation, with the current command's permit if there is one.

    ``ack(reply)`` says whether the reply is that endpoint's positive acknowledgment (:func:`has_tx`,
    :func:`landed`); without one, the write is sent but never counts toward ``Confirmed``.
    """
    permit = _permit.get()
    out = cloud.write(fn, invalidate=invalidate, before=(lambda: permit(write=True)) if permit else None,
                      cid=cid, label=label)
    if permit is not None and ack is not None and ack(out):
        permit.acked += 1
    return out


def has_tx(reply) -> bool:
    """``deviceControl`` (play, on/off): Gemstone acknowledges with a transaction id. The client answers
    :func:`cloud.tx_id` (``""`` when the reply had none, was null or blank): sent, but not acknowledged.
    The text ``"None"``/``"null"`` (what an unchecked ``str(None)`` gives) is never an id either."""
    return isinstance(reply, str) and reply.strip().lower() not in ("", "none", "null")


def landed(reply) -> bool:
    """Timers: the writer returns True only after reading the timer back in its new state."""
    return reply is True