"""Bridge from the connector's sync world to pygemstone's async client, one operation at a time.

Every Gemstone call is made inside an :class:`Operation` (:func:`operation`):
one hub command, one worker poll, or one page request. An operation is
created once and never changes:

- the account it runs as (email and password, snapshotted when it opens);
- its own logged-in client, checked out for it alone (from a small idle
  pool for that account, or logged in fresh) and never swapped by anything
  outside it: a settings change, :func:`reset` or another operation can't
  change which account or session its writes go through;
- the command's send-by time, checked right at each vendor write;
- the targets it was checked against (a schedule edit's lights and timers),
  set once; a write to any other controller is refused.

Writes go out one at a time with a gap between them, because the Gemstone
cloud silently drops a command that overlaps the previous one. Each is sent
once: a write whose reply was lost may have landed, so it is reported, never
sent again. Right before each write the saved account must still be the
operation's (the command's permit does that check; any other write does it
here). Reads are cached for a short while per account: an operation reads
and fills only its own account's entries.

Outside an operation nothing reaches the cloud (:class:`NoOperation`).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import logging
import threading
import time
from typing import Any, Awaitable, Callable

from bdh_sdk import appliances as ap
from bdh_sdk import secrets
from bdh_sdk import settings as sdk_settings
from bdh_sdk.settings import app_setting

APP = "gemstone"
logger = logging.getLogger(__name__)

#: Seconds between two writes to the cloud.
WRITE_GAP = 2.0
#: Seconds to wait for one cloud call.
CALL_TIMEOUT = 45.0
#: Idle logged-in clients kept per account, for the next operation.
POOL_SIZE = 2

#: Tests replace this with ``async def factory(email, password) -> client``.
client_factory: Callable[[str, str], Awaitable[Any]] | None = None


class NotConfigured(RuntimeError):
    """No Gemstone email/password has been entered."""


class CloudError(RuntimeError):
    """The Gemstone cloud refused or failed a call."""


class AccountChanged(RuntimeError):
    """The saved Gemstone account isn't the one this operation was opened with."""


class SendByPassed(RuntimeError):
    """The command's send-by time passed before this write: not sent."""


class NoOperation(RuntimeError):
    """A cloud call outside an operation (a bug: every call belongs to a command, a poll or a page)."""


class OutsideTargets(RuntimeError):
    """A write to a controller the operation wasn't checked against: not sent."""


_current: contextvars.ContextVar[Operation | None] = contextvars.ContextVar("gemstone_operation", default=None)


def saved_credentials() -> tuple[str, str]:
    """The account in the app's settings now (never an operation's)."""
    email = app_setting(APP, "gemstone_email", "", legacy=("GEMSTONE_EMAIL",)) or ""
    password = secrets.get("gemstone_password", app=APP, legacy=("GEMSTONE_PASSWORD",)) or ""
    return str(email).strip(), password


def strict_saved(seconds: float = 5.0) -> tuple[str, str]:
    """:func:`saved_credentials` asked of the hub now (never a cached value); raises if it can't say."""
    with sdk_settings.strict(time.monotonic() + seconds):
        return saved_credentials()


def active() -> Operation | None:
    return _current.get()


def current() -> Operation:
    op = _current.get()
    if op is None:
        raise NoOperation("Gemstone calls run inside cloud.operation()")
    return op


def credentials() -> tuple[str, str]:
    """The running operation's account, else the saved one."""
    op = _current.get()
    return op.creds if op is not None else saved_credentials()


def configured() -> bool:
    email, password = credentials()
    return bool(email and password)


def account_hash(current=None) -> str:
    """A short opaque id for an account (its email), never the email itself.

    It is part of every controller's ``local_id``, so lights seen through another
    account are different, unconnected appliances, and ``execute`` refuses a
    command when the account changed under a connected one. The account is the
    email: a new password for the same email is the same account.
    """
    email = (credentials() if current is None else current)[0]
    return hashlib.sha256(str(email or "").strip().lower().encode()).hexdigest()[:16]


def tx_id(payload) -> str:
    """The ``deviceControl`` transaction id in a raw reply, checked before anything turns it into text.

    Gemstone acknowledges a play or an on/off with ``data.txId``. pygemstone 0.3.0 returns
    ``str(data.get("txId", ""))``, so a JSON ``null`` becomes the text ``"None"`` and looks like an id.
    Only a non-blank string is an acknowledgment; ``null``, missing, empty, non-strings and the text
    ``"None"``/``"null"`` give ``""`` (sent, never acknowledged).
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    tx = data.get("txId") if isinstance(data, dict) else None
    if not isinstance(tx, str):
        return ""
    tx = tx.strip()
    return "" if tx.lower() in ("", "none", "null") else tx


def _client_class():
    """pygemstone's client with play and on/off answering the raw-checked :func:`tx_id` (our side, no patching)."""
    from pygemstone import GemstoneClient

    class AckClient(GemstoneClient):
        async def set_on_state(self, device_or_group_id: str, on: bool) -> str:
            return tx_id(await self._put("/deviceControl/onState", params={"deviceOrGroupId": device_or_group_id},
                                         json_body={"onState": bool(on)}))

        async def play_pattern(self, device_or_group_id: str, pattern) -> str:
            return tx_id(await self._put("/deviceControl/play/pattern",
                                         params={"deviceOrGroupId": device_or_group_id},
                                         json_body={"pattern": pattern.to_api()}))

    return AckClient


async def _default_factory(email: str, password: str):
    import aiohttp

    GemstoneClient = _client_class()

    # trust_env so the container's egress proxy (HTTPS_PROXY) is used.
    session = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=30))
    client = GemstoneClient(email, password, session=session)
    try:
        await client.__aenter__()
        await client.login()
    except BaseException:
        await session.close()
        raise
    client._bdh_session = session  # closed by _close_client()
    return client


async def _close_client(client) -> None:
    session = getattr(client, "_bdh_session", None)
    try:
        if hasattr(client, "__aexit__"):
            await client.__aexit__(None, None, None)
    except Exception:
        pass
    if session is not None:
        await session.close()


def _is_value_error(exc) -> bool:
    try:
        from pygemstone import GemstoneValueError
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (GemstoneValueError, ValueError))


class _Loop:
    """The asyncio loop thread, and the idle clients waiting for their account's next operation."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._idle: dict[tuple[str, str], list] = {}
        self.generation = 0

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None or not self._loop.is_running():
                loop = asyncio.new_event_loop()
                ready = threading.Event()

                def run():
                    asyncio.set_event_loop(loop)
                    loop.call_soon(ready.set)
                    loop.run_forever()

                threading.Thread(target=run, name="gemstone-cloud", daemon=True).start()
                ready.wait(5)
                self._loop = loop
            return self._loop

    def submit(self, coro) -> Any:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(CALL_TIMEOUT)
        except TimeoutError:
            future.cancel()
            raise CloudError("The Gemstone cloud didn't answer in time")

    def run(self, coro) -> Any:
        try:
            return self.submit(coro)
        except (NotConfigured, CloudError, SendByPassed, AccountChanged, OutsideTargets):
            raise
        except Exception as exc:
            raise CloudError(str(exc) or exc.__class__.__name__) from exc

    def take_idle(self, creds):
        with self._lock:
            idle = self._idle.get(creds)
            return (idle.pop() if idle else None), self.generation

    def give_back(self, creds, client, generation, reusable) -> None:
        if reusable:
            with self._lock:
                if generation == self.generation:
                    idle = self._idle.setdefault(creds, [])
                    if len(idle) < POOL_SIZE and all(c is not client for c in idle):
                        idle.append(client)
                        return
        self.close(client)

    def close(self, client) -> None:
        if client is None or self._loop is None or not self._loop.is_running():
            return
        try:
            self.submit(_close_client(client))
        except Exception:
            pass

    def reset(self) -> None:
        with self._lock:
            self.generation += 1
            idle, self._idle = self._idle, {}
        for clients in idle.values():
            for client in clients:
                self.close(client)


_loop = _Loop()

_write_lock = threading.Lock()
_last_write = 0.0

_cache_lock = threading.Lock()
#: ``"<account hash>|<key>"`` -> (monotonic time, value): one account's reads never answer for another's.
_cache: dict[str, tuple[float, Any]] = {}


class Operation:
    """One command, poll or page request against one Gemstone account. See the module docstring."""

    __slots__ = ("creds", "account", "send_by", "_client", "_generation", "_reusable", "_wrote",
                 "_targets", "done", "_closed", "_retry")

    def __init__(self, creds, *, send_by=None, retry=True):
        email, password = (tuple(creds) + ("", ""))[:2]
        object.__setattr__(self, "creds", (str(email or "").strip(), password or ""))
        object.__setattr__(self, "account", account_hash(self.creds))
        object.__setattr__(self, "send_by", send_by)
        object.__setattr__(self, "_client", None)
        object.__setattr__(self, "_generation", None)
        object.__setattr__(self, "_reusable", True)
        object.__setattr__(self, "_wrote", False)
        object.__setattr__(self, "_targets", None)
        object.__setattr__(self, "done", [])
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_retry", bool(retry))

    def __setattr__(self, name, value):
        raise AttributeError("an Operation doesn't change once opened")

    def _set(self, name, value):
        object.__setattr__(self, name, value)

    # -- targets

    @property
    def targets(self):
        return self._targets

    def resolve(self, targets) -> None:
        """Fix what this operation was checked against (once): ``{controller id: ...}`` or a set of ids."""
        if self._targets is not None:
            raise RuntimeError("an operation's targets are set once")
        self._set("_targets", dict(targets) if isinstance(targets, dict) else {str(t): None for t in targets})

    # -- the account

    def check_account(self, read=None) -> None:
        """Raise :class:`AccountChanged` when the saved account isn't this operation's.

        ``read`` reads the saved credentials (default: asked of the hub now). A new password
        for the same email isn't a new account: the operation keeps its snapshot.
        """
        now = (read or strict_saved)()
        if account_hash(now) != self.account:
            raise AccountChanged("The Gemstone account changed after this was checked")

    def still_current(self) -> bool:
        """Whether the saved account is still this one (False when the hub can't say)."""
        try:
            self.check_account()
        except Exception:
            return False
        return True

    # -- the client

    async def _client_now(self):
        if self._closed:
            raise NoOperation("this operation has ended")
        if self._client is None:
            if not (self.creds[0] and self.creds[1]):
                raise NotConfigured("Gemstone email and password aren't set")
            client, generation = _loop.take_idle(self.creds)
            if client is None:
                client = await (client_factory or _default_factory)(*self.creds)
            self._set("_client", client)
            self._set("_generation", generation)
        return self._client

    async def _relogin(self):
        old = self._client
        self._set("_client", None)
        self._set("_reusable", True)
        if old is not None:
            await _close_client(old)
        client = await (client_factory or _default_factory)(*self.creds)
        self._set("_client", client)
        return client

    def login(self) -> None:
        """Be logged in (a read; before a write's permit)."""
        _loop.run(self._client_now())

    async def _call(self, fn):
        client = await self._client_now()
        try:
            return await fn(client)
        except NotConfigured:
            raise
        except Exception as exc:
            if _is_value_error(exc) or self._wrote or not self._retry:
                raise
            # Maybe a stale session. A read is tried once more with a fresh login of this
            # operation's own (never after this operation has written).
            logger.warning("Gemstone read failed (%s); logging in again and retrying once", exc)
            client = await self._relogin()
            return await fn(client)

    # -- reads

    def _ck(self, key: str) -> str:
        return f"{self.account}|{key}"

    def read(self, key: str, ttl: float, fn: Callable[[Any], Awaitable[Any]]) -> Any:
        """``fn(client)``'s result, cached under ``key`` (for this account) for ``ttl`` seconds."""
        ck = self._ck(key)
        now = time.monotonic()
        with _cache_lock:
            hit = _cache.get(ck)
            if hit and now - hit[0] < ttl:
                return hit[1]
        value = _loop.run(self._call(fn))
        with _cache_lock:
            _cache[ck] = (time.monotonic(), value)
        return value

    def peek(self, key: str, ttl: float) -> Any:
        ck = self._ck(key)
        with _cache_lock:
            hit = _cache.get(ck)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        return None

    # -- writes

    @property
    def wrote(self) -> bool:
        """A vendor write started in this operation (sent, whatever its reply): the real send boundary."""
        return self._wrote

    async def _send(self, fn):
        # Right at the write: past the command's send-by time, nothing goes out.
        if self.send_by is not None and ap._clock() >= self.send_by:
            raise SendByPassed("the command's send-by time passed before this write")
        client = self._client
        if client is None:
            raise CloudError("not logged in")
        self._set("_wrote", True)
        try:
            return await fn(client)
        except Exception:
            # Maybe a stale session: this client isn't reused. The write isn't resent.
            self._set("_reusable", False)
            raise

    def write(self, fn: Callable[[Any], Awaitable[Any]], *, invalidate: tuple[str, ...] = (),
              before: Callable[[], None] | None = None, cid: str | None = None, label: str | None = None) -> Any:
        """Run ``fn(client)`` as the only write in flight, ``WRITE_GAP`` after the last one.

        The login comes first (a read, and slow). Then, after the gap and right
        before the write: ``before`` (a command's permit: account, preflight,
        write count), or this operation's own account check when there's no
        permit; then the send-by time. If any of them raises, nothing is sent
        and the write clock doesn't move. ``cid`` is the controller written; an
        operation with targets refuses any other. The write is sent once.
        """
        global _last_write
        if self._targets is not None and (cid is None or str(cid) not in self._targets):
            raise OutsideTargets(f"{cid!r} isn't one of the lights this change was checked for")
        self.login()
        with _write_lock:
            wait = _last_write + WRITE_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if before is not None:
                before()
            else:
                self.check_account()
            sent = False
            try:
                out = _loop.run(self._send(fn))
                sent = True
                return out
            finally:
                if self._wrote:
                    _last_write = time.monotonic()
                    if invalidate:
                        forget(*invalidate)
                if sent and label:
                    self.done.append(label)

    def close(self) -> None:
        if self._closed:
            return
        self._set("_closed", True)
        client = self._client
        self._set("_client", None)
        if client is not None:
            _loop.give_back(self.creds, client, self._generation, self._reusable)


@contextlib.contextmanager
def operation(creds=None, *, send_by=None, retry=True):
    """Open an :class:`Operation` for the block: ``creds`` (default: the saved account, read now)."""
    op = Operation(saved_credentials() if creds is None else creds, send_by=send_by, retry=retry)
    token = _current.set(op)
    try:
        yield op
    finally:
        _current.reset(token)
        op.close()


# The connector's calls go to the running operation.

def read(key: str, ttl: float, fn: Callable[[Any], Awaitable[Any]]) -> Any:
    return current().read(key, ttl, fn)


def write(fn, *, invalidate: tuple[str, ...] = (), before=None, cid=None, label=None) -> Any:
    return current().write(fn, invalidate=invalidate, before=before, cid=cid, label=label)


def peek(key: str, ttl: float) -> Any:
    """``key``'s cached read (for the running operation's account, else the saved one); never calls the cloud."""
    op = _current.get()
    if op is not None:
        return op.peek(key, ttl)
    ck = f"{account_hash(saved_credentials())}|{key}"
    with _cache_lock:
        hit = _cache.get(ck)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def forget(*prefixes: str) -> None:
    """Drop cached reads (every account's) whose key starts with any of ``prefixes`` (all if none)."""
    with _cache_lock:
        if not prefixes:
            _cache.clear()
            return
        for key in [k for k in _cache if k.partition("|")[2].startswith(prefixes)]:
            del _cache[key]


def reset() -> None:
    """Close idle clients, forget the cache and the write clock (tests, new credentials).

    An operation already running keeps its own client to its end (then it's closed, not pooled).
    """
    global _last_write
    _loop.reset()
    forget()
    _last_write = 0.0