"""Thunder: the navbar search box and the Thunder AI chat behind it."""
import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from .. import context_processors
from ..models import AuditLog
from ..permissions import admin_required
from ..services import assistant, thunder
from .helpers import throttle_view

MAX_TURNS = 20
MAX_CHARS = 4000


@login_required
def thunder_search(request):
    q = (request.GET.get("q") or "")[:100]
    nav = context_processors.nav(request)["nav"]
    return JsonResponse({"pages": thunder.search_modules(q, nav),
                         "records": thunder.search_records(q, request.user, nav)})


@admin_required  # the bot reads every table — salaries and every employee's book included
@require_POST
@throttle_view(max_requests=20, window_seconds=60, key_prefix="thunder.ask", json_response=True)
def thunder_ask(request):
    try:
        turns = json.loads(request.body or b"{}").get("messages") or []
        history = [{"role": t["role"], "text": str(t["text"])[:MAX_CHARS]} for t in turns[-MAX_TURNS:]
                   if t.get("role") in ("user", "assistant") and str(t.get("text", "")).strip()]
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({"ok": False, "error": "Bad request."}, status=400)
    while history and history[0]["role"] != "user":
        history.pop(0)
    if not history or history[-1]["role"] != "user":
        return JsonResponse({"ok": False, "error": "Ask a question."}, status=400)

    nav = context_processors.nav(request)["nav"]
    try:
        reply, used, drafts = assistant.ask(history, request.user, nav)
    except Exception:
        assistant.log.exception("Thunder AI failed")
        return JsonResponse({"ok": False, "error": "Thunder AI is unavailable right now — try again."}, status=502)
    # Who asked what of the whole book: the same trail as any sensitive read.
    AuditLog.objects.create(action="assistant.ask", actor=request.user,
                            summary=history[-1]["text"][:255], details={"tools": used})
    return JsonResponse({"ok": True, "reply": reply, "actions": drafts})


@admin_required
@require_POST
@throttle_view(max_requests=30, window_seconds=60, key_prefix="thunder.act", json_response=True)
def thunder_act(request):
    """Save a change Thunder AI drafted — only ever on a person's Confirm tap."""
    try:
        token = str(json.loads(request.body or b"{}").get("token") or "")
    except (ValueError, AttributeError):
        token = ""
    if not token:
        return JsonResponse({"ok": False, "error": "Nothing to confirm."}, status=400)
    try:
        done = assistant.confirm(token, request.user)
    except assistant.ToolError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    AuditLog.objects.create(action="assistant.act", actor=request.user,
                            summary=done["message"][:255], details={"url": done.get("url")})
    return JsonResponse({"ok": True, **done})
