"""Bridge from the connector's sync world to pygemstone's async client.

One asyncio loop runs on a daemon thread and owns one logged-in
``GemstoneClient``. Writes go out one at a time with a gap between them,
because the Gemstone cloud silently drops a command that overlaps the
previous one. Reads are cached for a short while, per Gemstone account.

A hub command runs :func:`pinned` to the credentials it was checked
against: its reads, its login and its writes use that account, and
:func:`check_pinned` (run right before every write) refuses when the
saved account has changed since, so a command never writes through
another account. Writes are never retried: a write whose reply was lost
may have landed, so it is reported, not sent again.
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

from bdh_sdk import secrets
from bdh_sdk.settings import app_setting

APP = "gemstone"
logger = logging.getLogger(__name__)

#: Seconds between two writes to the cloud.
WRITE_GAP = 2.0
#: Seconds to wait for one cloud call.
CALL_TIMEOUT = 45.0

#: Tests replace this with ``async def factory(email, password) -> client``.
client_factory: Callable[[str, str], Awaitable[Any]] | None = None


class NotConfigured(RuntimeError):
    """No Gemstone email/password has been entered."""


class CloudError(RuntimeError):
    """The Gemstone cloud refused or failed a call."""


class AccountChanged(RuntimeError):
    """The saved Gemstone account isn't the one this command was checked against."""


_pinned: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("gemstone_pinned", default=None)


def saved_credentials() -> tuple[str, str]:
    """The account in the app's settings now (never the pinned one)."""
    email = app_setting(APP, "gemstone_email", "", legacy=("GEMSTONE_EMAIL",)) or ""
    password = secrets.get("gemstone_password", app=APP, legacy=("GEMSTONE_PASSWORD",)) or ""
    return str(email).strip(), password


def credentials() -> tuple[str, str]:
    """The account to use: the command's pinned one inside :func:`pinned`, else the saved one."""
    pin = _pinned.get()
    return pin if pin is not None else saved_credentials()


@contextlib.contextmanager
def pinned(creds):
    """Run the block (one hub command) against ``creds``: reads, login, caches and writes."""
    token = _pinned.set(tuple(creds))
    try:
        yield
    finally:
        _pinned.reset(token)


def check_pinned(read=None) -> None:
    """Right before a write: raise :class:`AccountChanged` when the saved account isn't the pinned one.

    ``read`` reads the saved credentials (the caller's strict read); no-op outside :func:`pinned`.
    """
    pin = _pinned.get()
    if pin is None:
        return
    now = (read or saved_credentials)()
    # The account is the email. A new password for the same account isn't a new account: the
    # command keeps its snapshot, and if that password no longer works the login fails before
    # the permit (nothing sent).
    if account_hash(now) != account_hash(pin):
        raise AccountChanged("The Gemstone account changed after this command was checked")


def configured() -> bool:
    email, password = credentials()
    return bool(email and password)


def account_hash(current=None) -> str:
    """A short opaque id for the signed-in account (its email), never the email itself.

    It is part of every controller's ``local_id``, so lights seen through another
    account are different, unconnected appliances, and ``execute`` refuses a
    command when the account changed under a connected one.
    """
    email = (credentials() if current is None else current)[0]
    return hashlib.sha256(str(email or "").strip().lower().encode()).hexdigest()[:16]


async def _default_factory(email: str, password: str):
    import aiohttp
    from pygemstone import GemstoneClient

    # trust_env so the container's egress proxy (HTTPS_PROXY) is used.
    session = aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=30))
    client = GemstoneClient(email, password, session=session)
    try:
        await client.__aenter__()
        await client.login()
    except BaseException:
        await session.close()
        raise
    client._bdh_session = session  # closed by _close()
    return client


class _Bridge:
    def __init__(self):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None
        self._creds: tuple[str, str] | None = None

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

    async def _client_for(self, creds):
        if self._client is not None and self._creds == creds:
            return self._client
        await self._close()
        factory = client_factory or _default_factory
        self._client = await factory(*creds)
        self._creds = creds
        return self._client

    async def _close(self):
        client, self._client, self._creds = self._client, None, None
        if client is None:
            return
        session = getattr(client, "_bdh_session", None)
        try:
            if hasattr(client, "__aexit__"):
                await client.__aexit__(None, None, None)
        except Exception:
            pass
        if session is not None:
            await session.close()

    async def _call(self, fn, creds, retry):
        client = await self._client_for(creds)
        try:
            return await fn(client)
        except NotConfigured:
            raise
        except Exception as exc:
            if not retry or _is_value_error(exc):
                if not retry and not _is_value_error(exc):
                    # Maybe a stale session: the next call logs in again. This one isn't resent.
                    await self._close()
                raise
            logger.warning("Gemstone read failed (%s); logging in again and retrying once", exc)
            await self._close()
            client = await self._client_for(creds)
            return await fn(client)

    def _required(self):
        creds = credentials()
        if not (creds[0] and creds[1]):
            raise NotConfigured("Gemstone email and password aren't set")
        return creds

    def _run(self, coro_fn) -> Any:
        try:
            return self.submit(coro_fn())
        except (NotConfigured, CloudError):
            raise
        except Exception as exc:
            raise CloudError(str(exc) or exc.__class__.__name__) from exc

    def call(self, fn: Callable[[Any], Awaitable[Any]], *, retry: bool = True) -> Any:
        """``fn(client)``; a read (``retry``) is tried once more after logging in again, a write never."""
        creds = self._required()
        return self._run(lambda: self._call(fn, creds, retry))

    def login(self) -> None:
        """Be logged in to the current account (before a write's permit: the login is a read)."""
        creds = self._required()
        self._run(lambda: self._client_for(creds))

    def reset(self):
        if self._loop is not None and self._loop.is_running():
            try:
                self.submit(self._close())
            except Exception:
                pass
        self._client = None
        self._creds = None


def _is_value_error(exc) -> bool:
    try:
        from pygemstone import GemstoneValueError
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (GemstoneValueError, ValueError))


_bridge = _Bridge()

_write_lock = threading.Lock()
_last_write = 0.0

_cache_lock = threading.Lock()
#: ``"<account hash>|<key>"`` -> (monotonic time, value): one account's reads never answer for another's.
_cache: dict[str, tuple[float, Any]] = {}


def _ck(key: str) -> str:
    return f"{account_hash(credentials())}|{key}"


def read(key: str, ttl: float, fn: Callable[[Any], Awaitable[Any]]) -> Any:
    """``fn(client)``'s result, cached under ``key`` (for this account) for ``ttl`` seconds."""
    ck = _ck(key)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(ck)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = _bridge.call(fn)
    with _cache_lock:
        _cache[ck] = (time.monotonic(), value)
    return value


def peek(key: str, ttl: float) -> Any:
    """``key``'s cached read if it is under ``ttl`` seconds old, else None (never calls the cloud)."""
    ck = _ck(key)
    with _cache_lock:
        hit = _cache.get(ck)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def write(fn: Callable[[Any], Awaitable[Any]], *, invalidate: tuple[str, ...] = (),
          before: Callable[[], None] | None = None) -> Any:
    """Run ``fn(client)`` as the only write in flight, ``WRITE_GAP`` after the last one.

    The login comes first (it is a read, and slow). ``before`` runs right
    before the write, after the gap (the hub's write permit and send-by
    check, ``send.write``); if it raises, nothing is sent and the write
    clock doesn't move. The write is sent once: a failure (a lost reply
    too) raises, and it is never retried.
    """
    global _last_write
    _bridge.login()
    with _write_lock:
        wait = _last_write + WRITE_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        if before is not None:
            before()
        try:
            return _bridge.call(fn, retry=False)
        finally:
            _last_write = time.monotonic()
            if invalidate:
                forget(*invalidate)


def forget(*prefixes: str) -> None:
    """Drop cached reads (every account's) whose key starts with any of ``prefixes`` (all if none)."""
    with _cache_lock:
        if not prefixes:
            _cache.clear()
            return
        for key in [k for k in _cache if k.partition("|")[2].startswith(prefixes)]:
            del _cache[key]


def reset() -> None:
    """Forget the client, the cache and the write clock (tests, new credentials)."""
    global _last_write
    _bridge.reset()
    forget()
    _last_write = 0.0
