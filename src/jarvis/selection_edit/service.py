"""Bind the local preview and the user's single decision to one immutable selection."""
from __future__ import annotations

import threading

from ..debug import debug_log
from ..memory.activity_log import mark_turn_private
from ..platform.windows import selection
from ..platform.windows._bounded import ActionOutcomeUnknown, run_bounded
from ..platform.windows.input_control import write_clipboard
from ..reply.cancellation import RequestCancelled, cancel_scope, check_cancelled, current_cancel
from ..tools.confirmation import (ConfirmationRequest, SafetyTier, get_confirmation_store,
                                  get_dialog_callback, get_locale_phrases)
from ..tools.types import OUTCOME_UNKNOWN_REPLY, ToolExecutionResult
from .rewrite import RewriteError, rewrite

_BUSY = "Finish the open confirmation before starting another edit."
_FAILED = "I could not verify the selection. Check the editor and select the text again."
_NO_DESKTOP = "Open the Jarvis desktop app to preview edits."
_EDITING = threading.Lock()


def _failure(reason):
    return ToolExecutionResult(False, reason, reason)


def _show(context, result, reason=""):
    selected = context["selection"]
    reason = reason or selected.reason
    presenter = get_dialog_callback()
    if presenter is None:
        return _failure(_NO_DESKTOP)
    voice = not reason and get_locale_phrases(context["language"]) is not None
    request = ConfirmationRequest(
        tool_name="editSelection", action="replace the selected text", target="", parameters={},
        tier=SafetyTier.CONFIRM_VOICE if voice else SafetyTier.CONFIRM_DIALOG,
        preview={"original": selected.text, "result": result, "reason": reason, "hwnd": selected.target.hwnd},
    )
    context.pop("edit_choice", None)
    cancel = context["cancel_event"]
    if cancel.is_set():
        return _failure("Edit cancelled.")
    store = get_confirmation_store()
    if not store.begin_dialog(request, context, presenter):
        return _failure(_BUSY if store.has_pending() else _NO_DESKTOP)
    debug_log("Selection preview opened (copy only)." if reason else "Selection preview opened.", "safety")
    question = "Review the edit and accept or cancel on your desktop."
    if reason:
        question = reason + " Use Copy to keep the edit."
    elif voice:
        question = "Check the preview. Say yes to replace the selection, or no to cancel."
    return ToolExecutionResult(False, question)


def begin(cfg, instruction, target, request_ref, language):
    """The public tool can only propose an edit. It cannot supply the original, result or decision."""
    if get_dialog_callback() is None:
        return _failure(_NO_DESKTOP)
    if not target or not instruction.strip():
        return _failure("Select text in a foreground editor and ask again by voice.")
    if get_confirmation_store().has_pending() or not _EDITING.acquire(blocking=False):
        return _failure(_BUSY)
    try:
        check_cancelled()
        mark_turn_private("editSelection")
        selected = selection.capture(target)
        check_cancelled()
        result = rewrite(cfg, instruction, selected.text)
        check_cancelled()
        return _show(dict(cfg=cfg, language=language or "en", instruction=instruction, selection=selected,
                          request_ref=request_ref, cancel_event=current_cancel() or threading.Event(),
                          origin="voice"), result)
    except (selection.SelectionError, RewriteError) as exc:
        debug_log(f"Selection edit unavailable ({type(exc).__name__}).", "windows")
        return _failure(str(exc))
    except Exception as exc:
        debug_log(f"Selection edit failed ({type(exc).__name__}).", "windows")
        return _failure(_FAILED)
    finally:
        _EDITING.release()


def finish(action):
    """Called by the confirmation store on its worker after claiming this decision exactly once."""
    mark_turn_private("editSelection")
    context = action.execution_context
    preview = action.request.preview
    result, reason = preview["result"], preview["reason"]
    selected = context["selection"]
    choice = context.get("edit_choice", "accept")
    if not _EDITING.acquire(blocking=False):
        return _failure(_BUSY)
    try:
        cancel = context["cancel_event"]
        if cancel.is_set():
            return _failure("Edit cancelled.")
        if choice == "copy":
            run_bounded(lambda: write_clipboard(result), 3, mutating=True)
            return ToolExecutionResult(True, "Copied the edit.")
        if choice == "retry":
            with cancel_scope(cancel):
                result = rewrite(context["cfg"], context["instruction"], selected.text, retry=True)
            return _show(context, result, reason)
        if choice == "accept" and not reason and selection.replace(selected, result):
            debug_log("Selection replacement sent to the verified editor.", "windows")
            return ToolExecutionResult(True, "Sent the edit to your editor.")
        reason = reason or "The editor cannot safely replace this selection."
    except ActionOutcomeUnknown:
        debug_log("Selection action outcome unknown.", "windows")
        return ToolExecutionResult(False, OUTCOME_UNKNOWN_REPLY, outcome_unknown=True)
    except RequestCancelled:
        return _failure("Edit cancelled.")
    except Exception as exc:
        debug_log(f"Selection decision failed ({type(exc).__name__}).", "windows")
        reason = "I could not verify the edit. Check the editor first."
    finally:
        _EDITING.release()
    return _show(context, result, reason)
