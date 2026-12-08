"""Writes to the account's design library: folders, designs, favourites. No device effect.
"""

from __future__ import annotations

import copy
import datetime as dt
import threading
import time
import uuid

from . import cloud, send
from .core import (
    _ID,
    GUEST_FOLDER,
    GUEST_KEEP_DAYS,
    Forbidden,
    Invalid,
    NotFound,
    _all_folder_patterns,
    _clean_name,
    _deleted,
    _design,
    _folder_list,
    _known,
    _known_lock,
    _owner_id,
    _pattern_cls,
    _remember,
    library,
    log_command,
    ours,
    pattern_from_spec,
)


def _create_folder(name: str):
    now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    folder_id = str(uuid.uuid4())
    body = {"folderId": folder_id, "ownerId": _owner_id(), "name": name, "icon": "file_folder",
            "backgroundColor": 0, "isSynchronized": True, "createdAt": now_ms, "newFolder": True}
    folder = send.write(lambda c: c.save_folder(folder_id, body), invalidate=("folders", "ours"))
    return folder.folder_id or folder_id


def guest_folder_id(create: bool = True) -> str | None:
    for f in _folder_list():
        if f.name == GUEST_FOLDER and not f.gemstone_managed and not f.hidden:
            return f.folder_id
    if not create:
        return None
    return _create_folder(GUEST_FOLDER)


def new_folder(name: str) -> dict:
    name = " ".join(str(name or "").split())[:40]
    if not name:
        raise Invalid("give the folder a name")
    if name == GUEST_FOLDER:
        raise Invalid("that name is kept for guest designs")
    for f in _folder_list():
        if f.name.lower() == name.lower() and not f.gemstone_managed:
            return {"id": f.folder_id, "name": f.name}
    return {"id": _create_folder(name), "name": name}


def save_design(spec, *, admin: bool, design_id: str = "", folder_id: str = "",
                name: str = "", now=None) -> dict:
    """Save the design being edited; called on every change (auto-save).

    Guests always save into "Guest designs" and can only update their own
    folder's designs. Admins also pick the folder. Everyone names their design.
    """
    design_id = str(design_id or "")
    if design_id and not _ID.match(design_id):
        raise Invalid("bad design id")
    existing = _design(design_id)
    guest_id = guest_folder_id(create=not admin)
    if not admin:
        folder_id = guest_id
        if existing and existing["folder"] != guest_id:
            existing, design_id = None, ""  # a guest can't edit the house's own designs
        name = _clean_name(name) or (existing or {}).get("name") or "Untitled"
    else:
        folders = {f.folder_id: f for f in _folder_list()}
        if not folder_id:
            folder_id = existing["folder"] if existing else ""
        if not folder_id:
            folder_id = _house_folder_id()
            folders = {f.folder_id: f for f in _folder_list()}
        folder = folders.get(folder_id)
        if folder is None or folder.gemstone_managed:
            raise Invalid("pick one of your own folders")
        name = _clean_name(name) or (existing or {}).get("name") or "Untitled"
    if not existing:
        design_id = ""
    moved_from = existing["folder"] if existing and existing["folder"] != folder_id else None
    if moved_from:
        design_id = ""
    pattern = pattern_from_spec(spec, name=name, pattern_id=design_id or str(uuid.uuid4()))
    send.write(lambda c: c.save_pattern(folder_id, pattern), invalidate=("ours",))
    if moved_from:
        old = existing["id"]
        send.write(lambda c: c.delete_pattern(moved_from, old), invalidate=("ours",))
    folder_name = next((f.name for f in _folder_list() if f.folder_id == folder_id), "")
    _remember({"id": pattern.id, "name": pattern.name, "colors": pattern.colors,
               "animation": pattern.animation, "brightness": pattern.brightness,
               "speed": pattern.speed, "direction": pattern.direction, "backgroundColor": 0})
    return {"id": pattern.id, "name": pattern.name, "folder": {"id": folder_id, "name": folder_name},
            "locked": not admin}


def _house_folder_id() -> str:
    """The first of the house's own folders, made if there isn't one."""
    mine = [f for f in _folder_list() if not f.gemstone_managed and f.name != GUEST_FOLDER and not f.hidden]
    return mine[0].folder_id if mine else new_folder("Our designs")["id"]


def set_favorite(pattern_id, fav, *, admin: bool) -> dict:
    """Heart or un-heart a pattern.

    A saved pattern just has its favourite flag changed. Hearting a library
    pattern saves a copy into the house's folder (a guest's into "Guest
    designs") as a favourite.
    """
    pid = str(pattern_id or "")
    if not _ID.match(pid):
        raise Invalid("pattern id missing")
    fav = bool(fav)
    mine = next((p for p in ours()["patterns"] if p["id"] == pid), None)
    if mine is None:
        lib = next((p for p in library() if p["id"] == pid), None)
        if lib is None:
            raise Invalid("that pattern isn't in your folders or the library")
        if not fav:
            return {"id": pid, "fav": False, "saved": False}
        folder_id = _house_folder_id() if admin else guest_folder_id(create=True)
    else:
        folder_id = mine["folder"]
    with _known_lock:
        raw = copy.deepcopy(_known.get(pid))
    if raw is None:
        raise Invalid("that pattern isn't in your folders or the library")
    # The copy keeps the library pattern's id, so the library list can leave out what's saved.
    pattern = _pattern_cls().from_api(raw)
    send.write(lambda c: c.save_pattern(folder_id, pattern, is_favorite=fav), invalidate=("ours",))
    return {"id": pid, "fav": fav, "folder": folder_id, "saved": mine is None, "name": pattern.name}


DELETE_UNDO_SECONDS = 5 * 60


_deleted_undo: dict[str, dict] = {}  # token -> {"raw", "folder", "fav", "at"}


_deleted_lock = threading.Lock()


def delete_design(design_id, *, admin: bool) -> dict:
    """Delete a user-made design, keeping it briefly so it can be restored.

    Gemstone's own patterns (managed folders, hearted library copies) can't be
    deleted. Admins can delete any other design; guests only Guest designs.
    The lights are left alone even if the design is playing.
    """
    pid = str(design_id or "")
    if not _ID.match(pid):
        raise Invalid("design id missing")
    mine = _design(pid)
    if mine is None:
        raise NotFound("that design is already gone")
    if mine.get("stock"):
        raise Forbidden("Gemstone's own patterns can't be deleted")
    folder_id = mine["folder"]
    if not admin and folder_id != guest_folder_id(create=False):
        raise Forbidden("guests can only delete guest designs")
    with _known_lock:
        raw = copy.deepcopy(_known.get(pid)) or {}
    if not raw:
        raise NotFound("that design is already gone")
    name = mine.get("name") or raw.get("name") or "Untitled"
    send.write(lambda c: c.delete_pattern(folder_id, pid), invalidate=("ours",))
    token = uuid.uuid4().hex
    now = time.monotonic()
    with _deleted_lock:
        for t in [t for t, v in _deleted_undo.items() if now - v["at"] > DELETE_UNDO_SECONDS]:
            del _deleted_undo[t]
        _deleted_undo[token] = {"raw": raw, "folder": folder_id, "fav": bool(mine.get("fav")), "at": now}
    log_command("delete", [], design=pid, name=name)
    return {"ok": True, "token": token, "name": name}


def restore_design(token) -> dict:
    """Put back a design :func:`delete_design` removed (within a few minutes)."""
    with _deleted_lock:
        item = _deleted_undo.pop(str(token or ""), None)
    if item is None or time.monotonic() - item["at"] > DELETE_UNDO_SECONDS:
        raise NotFound("too late to undo that")
    pattern = _pattern_cls().from_api(copy.deepcopy(item["raw"]))
    folder_id, fav = item["folder"], item["fav"]
    send.write(lambda c: c.save_pattern(folder_id, pattern, is_favorite=fav), invalidate=("ours",))
    _remember(item["raw"])
    log_command("restore", [], design=pattern.id, name=pattern.name)
    return {"ok": True, "id": pattern.id, "name": pattern.name}


def cleanup(now=None) -> int:
    """Delete guest designs older than ``GUEST_KEEP_DAYS``. Returns how many."""
    folder_id = guest_folder_id(create=False)
    if not folder_id:
        return 0
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=GUEST_KEEP_DAYS)
    cloud.forget("ours")
    pats = cloud.read("cleanup-scan", 0, _all_folder_patterns)
    old = [fp for fp in pats
           if fp.folder_id == folder_id and fp.created_at and fp.created_at < cutoff and not _deleted(fp)]
    for fp in old:
        pid = fp.pattern.id or fp.id
        send.write(lambda c, pid=pid: c.delete_pattern(folder_id, pid), invalidate=("ours",))
    return len(old)
