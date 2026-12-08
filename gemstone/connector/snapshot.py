"""What the hub last said about each controller (``proposed``, ``connected``, ``refused``), in memory.

The worker writes it after every poll; the pages read it through ``reads``
and ``write`` uses it to find the connected controllers. Nothing here is
authority: the hub decides who may do what. A restart starts empty and the
first poll fills it.
"""

import copy
import threading

_lock = threading.Lock()
_data = {}


def clear():
    with _lock:
        _data.clear()


def registered(account, cid, status, key):
    with _lock:
        if _data.get("account") != account:
            _data.clear()
            _data["account"] = account
        _data.setdefault("registrations", {})[cid] = {"status": status, "key": key}


def forget_missing(account, cids):
    """Drop controllers that are no longer on the account."""
    with _lock:
        if _data.get("account") != account:
            return
        regs = _data.get("registrations") or {}
        for cid in [c for c in regs if c not in cids]:
            del regs[cid]


def registrations():
    """``{controller id: {"status", "key"}}`` for the current account."""
    with _lock:
        return copy.deepcopy(_data.get("registrations") or {})


def connected_ids():
    return {cid for cid, r in registrations().items() if r.get("status") == "connected" and r.get("key")}


def key_of(cid):
    r = registrations().get(cid) or {}
    return r.get("key") if r.get("status") == "connected" else None
