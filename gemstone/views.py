import inspect
import json
import logging

from bdh_sdk import appliances as ap
from bdh_sdk import is_admin
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import layout
from .connector import reads

log = logging.getLogger(__name__)
MAX_UPLOAD = 9 * 1024 * 1024


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def _error(msg, status=400):
    return JsonResponse({"error": str(msg)}, status=status)


def _guarded(fn):
    """Turn the connector's errors into JSON responses."""
    def wrapper(request, *args, **kwargs):
        token = reads.actor.set("admin" if is_admin(request) else "guest")
        try:
            # One operation per request: the account is read once, and every read uses it.
            with reads.operation():
                return fn(request, *args, **kwargs)
        except reads.NotConfigured:
            return _error("Gemstone isn't set up yet — an admin needs to enter the account in Settings", 409)
        except (reads.Forbidden, PermissionError) as exc:
            return _error(exc, 403)
        except reads.NotFound as exc:
            return _error(exc, 404)
        except (reads.Invalid, layout.Invalid) as exc:
            return _error(exc, 400)
        except reads.CloudError as exc:
            log.warning("Gemstone cloud error: %s", exc)
            return _error("Gemstone didn't respond — try again in a moment", 502)
        finally:
            reads.actor.reset(token)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _admin_only(request):
    if not is_admin(request):
        raise reads.Forbidden("Only a hub admin can do that")


def _controller_json(c):
    data = layout.get(c["id"])
    hub = reads.hub(c["id"])
    # "connected" controls work; anything else shows its readings with the controls off.
    return dict(c, layout=data, key=hub["key"], hub=hub["status"], connected=hub["status"] == "connected")


def _state(request):
    with reads.operation():  # the account is read once for the whole page state
        return _state_in(request)


def _state_in(request):
    admin = is_admin(request)
    out = {"admin": admin, "configured": reads.configured(), "guest_folder": reads.GUEST_FOLDER,
           "guest_last": reads.GUEST_LAST.strftime("%H:%M"),
           "guest_fallback": reads.GUEST_FALLBACK.strftime("%H:%M"), "keep_days": reads.GUEST_KEEP_DAYS,
           "animations": [{"label": a, "name": n} for a, n in reads.ANIMATIONS],
           "more_animations": list(reads.MORE_ANIMATIONS), "controllers": [], "until": None}
    if not out["configured"]:
        return out
    try:
        ctrls = reads.controllers()
        out["controllers"] = [dict(_controller_json(c), state=reads.public_state(c["id"])) for c in ctrls]
        out["until"] = reads.until()
        out["guest_deadline"] = reads.guest_deadline().isoformat()
    except reads.CloudError as exc:
        out["error"] = "Can't reach Gemstone right now"
        log.warning("state: %s", exc)
        return out
    # Autopilot is a nice-to-have on Tonight: don't let it break the page.
    try:
        out["schedule"] = reads.schedule()
        out["tonight_event"] = reads.tonight_event()
    except (reads.CloudError, reads.Invalid) as exc:
        log.warning("state (autopilot): %s", exc)
    # Same for schedules (names and times only: guests see this too).
    try:
        out["schedule_now"] = reads.schedule_now()
    except (reads.CloudError, reads.Invalid, reads.NotFound) as exc:
        log.warning("state (schedules): %s", exc)
    return out


def index(request):
    return render(request, "gemstone/index.html", {"state": _state(request)})


@require_GET
def settings_page(request):
    # Settings → Gemstone → Photos & light paths. Admins only, like the rest of Settings.
    if not is_admin(request):
        raise Http404
    return render(request, "gemstone/settings.html", {"active": "gemstone", "state": _state(request)})



@require_GET
def state(request):
    return JsonResponse(_state(request))


@require_GET
@_guarded
def library(request):
    return JsonResponse({"patterns": reads.library_patterns()})


@require_GET
@_guarded
def ours(request):
    data = reads.ours()
    data = dict(data, plays=reads.plays())
    if not is_admin(request):
        # Guests see the house's folders, but only save into their own.
        data = dict(data, folders=[dict(f, locked=not f["guest"]) for f in data["folders"]])
    return JsonResponse(data)


@require_GET
@_guarded
def autopilot_api(request):
    _admin_only(request)
    data = reads.autopilot()
    # Autopilot's light picks say which lights the hub hasn't connected (they can't be changed).
    data["controllers"] = [dict(c, connected=reads.hub(c["id"])["status"] == "connected")
                           for c in data.get("controllers") or []]
    return JsonResponse(data)


@require_GET
@_guarded
def plan(request):
    """The Plan tab: schedules and what's coming up (admins only)."""
    _admin_only(request)
    try:
        days = int(request.GET.get("days", reads.PLAN_DAYS[0]))
    except ValueError:
        days = reads.PLAN_DAYS[0]
    if days not in reads.PLAN_DAYS:
        days = reads.PLAN_DAYS[0]
    scheds = reads.schedules()
    return JsonResponse({"schedules": scheds, "timeline": reads.plan(days, scheds=scheds), "days": days})


#: How long a command request waits for the lights before the page polls instead.
COMMAND_WAIT = 8.0


#: SDK 0.67 words a final ``dispatched`` as "Sent" with no waiting line and ``confirmed`` as "Confirmed by
#: <app>"; 0.66 has neither argument (and never sees those results).
_TEXT_067 = {"final", "app"} <= set(inspect.signature(ap.result_text).parameters)
#: The admin's words when appliance control is paused (P1); guests get the SDK's guest-safe line.
PAUSED_ADMIN = "Control is paused for maintenance."


def result(res, admin=False):
    """A :class:`~bdh_sdk.appliances.CommandResult` and the words the page shows for it."""
    extra = {"final": res.final, "app": "Gemstone Lights"} if _TEXT_067 else {}
    text = ap.result_text(res.state, res.reason, done="Done", waiting="Waiting for the lights",
                          unconfirmed="Check the lights", **extra).to_dict()
    if res.reason == "paused" and admin:
        text = dict(text, detail=PAUSED_ADMIN)
    part = reads.partial(res.command_id) if res.command_id else None
    if part:
        # A schedule edit that stopped partway: say which lights changed.
        text = dict(text, detail=part)
    return {**res.to_dict(), "final": res.final, "text": text}


@require_POST
def command(request):
    """Send one hub command for one controller: ``{cid, control, value, request_id, correlation_id, bdh_ticket}``.

    The page gets the ticket from ``bdh.ticket`` for exactly this key, control and
    value; the hub checks who asked and what they may do, and the connector's
    ``execute`` does the write. Answers the command's state after waiting up to
    :data:`COMMAND_WAIT` seconds (``final`` false: poll ``api/command/<id>/``).
    """
    b = _body(request)
    hub = reads.hub(str(b.get("cid") or ""))
    if not hub["key"]:
        return _error("These lights aren't connected to the hub yet", 409)
    ticket = ap.ticket(request)
    if not ticket:
        return _error("Open this on the hub to change the lights", 403)
    control = b.get("control")
    if not isinstance(control, str) or not control:
        return _error("control missing")
    try:
        res = ap.client.command(hub["key"], control, b.get("value"), ticket,
                                request_id=b.get("request_id") or None,
                                correlation_id=b.get("correlation_id") or None)
        if res.command_id and not res.final:
            res = ap.client.wait(res.command_id, timeout=COMMAND_WAIT)
    except ValueError as exc:
        return _error(exc)
    except ap.HubError as exc:
        log.info("Command unavailable (%s)", exc.code)
        return _error("The hub couldn't take that right now", 503)
    finally:
        reads.poke()
    return JsonResponse(result(res, admin=is_admin(request)))


@require_GET
@never_cache
def command_status(request, command_id):
    try:
        res = ap.client.status(command_id)
    except ValueError:
        return _error("Unknown request.", 404)
    except ap.HubError as exc:
        if exc.code == "not_found":
            return _error("Unknown request.", 404)
        log.info("Command status unavailable (%s)", exc.code)
        return _error("The hub couldn't say.", 503)
    return JsonResponse(result(res, admin=is_admin(request)))


@require_GET
@_guarded
def activity(request):
    """What was sent to the lights, newest first (admins only)."""
    _admin_only(request)
    return JsonResponse({"activity": reads.activity()})


@require_POST
@_guarded
def design(request):
    b = _body(request)
    admin = is_admin(request)
    out = reads.save_design(b.get("pattern"), admin=admin, design_id=b.get("id", ""),
                              folder_id=b.get("folder", "") if admin else "",
                              name=b.get("name", ""))
    return JsonResponse(out)


@require_POST
@_guarded
def design_delete(request):
    return JsonResponse(reads.delete_design(_body(request).get("id"), admin=is_admin(request)))


@require_POST
@_guarded
def design_restore(request):
    return JsonResponse(reads.restore_design(_body(request).get("token", "")))


@require_POST
@_guarded
def fav(request):
    b = _body(request)
    return JsonResponse(reads.set_favorite(b.get("id"), b.get("fav"), admin=is_admin(request)))


@require_POST
@_guarded
def folders(request):
    _admin_only(request)
    return JsonResponse(reads.new_folder(_body(request).get("name", "")))


@require_http_methods(["GET", "POST"])
@_guarded
def layout_view(request, cid):
    layout.check_cid(cid)
    ctrl = next((c for c in reads.controllers() if c["id"] == cid), None)
    if ctrl is None:
        raise Http404
    if request.method == "GET":
        return JsonResponse(layout.get(cid))
    _admin_only(request)
    b = _body(request)
    return JsonResponse(layout.save(cid, b.get("runs")))


@require_POST
@_guarded
def photo_upload(request, cid):
    _admin_only(request)
    layout.check_cid(cid)
    ctrl = next((c for c in reads.controllers() if c["id"] == cid), None)
    if ctrl is None:
        raise Http404
    if request.POST.get("remove"):
        return JsonResponse(layout.remove_photo(cid))
    f = request.FILES.get("photo")
    if f is None:
        return _error("choose a photo")
    if f.size > MAX_UPLOAD:
        return _error("that photo is too big (9 MB max)")
    return JsonResponse(layout.upload_photo(cid, f.read()))


@require_GET
def photo(request, cid):
    try:
        data = layout.photo_bytes(cid)
    except layout.Invalid:
        raise Http404
    if data is None:
        raise Http404
    resp = HttpResponse(data, content_type="image/jpeg")
    resp["Cache-Control"] = "max-age=86400"
    return resp


