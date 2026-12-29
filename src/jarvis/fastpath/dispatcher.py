"""Fast routing context and presentation; execution belongs to the registry."""
import json

from ..debug import debug_log
from ..utils.redact import redact
from .matcher import match, FastMatch

# The reply when a tool raises instead of returning a result.
UNEXPECTED_FAILURE = 'That did not work: the action failed with an unexpected error.'


def match_command(text, cfg, language=None, addressed=True, ambient=False, limited=True):
    """Check availability and the central policy before offering a routine route. ``addressed`` is false for a
    voice request engaged only by the hot window, which never gets a route marked ``needs_wake_word``. ``ambient``
    is true for speech nobody addressed to Jarvis, which gets only routes marked ``ambient``. A request with a
    policy (``tools/request_policy.py``) gets only routes to its own tools; ``limited=False`` matches the whole
    catalogue all the same, to tell what was asked for and never to run it."""
    if not getattr(cfg, 'fast_commands_enabled', True):
        return None
    try:
        lang = (language or 'en').casefold().replace('_', '-').split('-')[0]
        if lang not in getattr(cfg, 'fast_commands_locales', ('en',)):
            return None
        from ..tools.registry import BUILTIN_TOOLS
        from ..tools.confirmation import evaluate_safety, SafetyTier
        from ..tools.request_policy import current_policy
        policy = current_policy() if limited else None
        available = set(BUILTIN_TOOLS) if policy is None else set(policy.visible(BUILTIN_TOOLS))
        if not cfg.windows_tools_enabled:
            available -= {'appControl', 'windowControl', 'workspaceControl', 'systemVolume', 'mediaControl',
                          'systemInfo', 'openPath', 'systemSettings', 'inputControl', 'pdfNavigate'}
        if ambient:
            # Only fixed phrases are ever ambient, so names (apps, TV apps, routines) are not looked up.
            result = match(redact(text), lang, available_tools=available)
            if result is None or not result.ambient:
                return None
            ready = getattr(BUILTIN_TOOLS[result.tool_name], 'fast_available', None)
            if ready is None or not ready(cfg, result.args):
                return None
            safety = evaluate_safety(result.tool_name, result.args, cfg, tool=BUILTIN_TOOLS[result.tool_name],
                                     language=lang)
            return result if safety.tier == SafetyTier.SAFE else None
        tv_apps = BUILTIN_TOOLS['tvControl'].fast_targets(cfg) if 'tvControl' in available else ()
        routines = BUILTIN_TOOLS['routineControl'].fast_targets(cfg) if 'routineControl' in available else ()
        # Fixed phrases, TV apps and routines first; smart home names join the application names in the second
        # pass, so a name both could mean ("open office": an app, or the Office Blind) matches twice and falls
        # through to the model, and a TV phrase is never shadowed by a device whose name holds "TV".
        result = match(redact(text), lang, tv_apps=tv_apps, routines=routines,
                       available_tools=available - {'homeControl'})
        apps = bool(cfg.windows_tools_enabled and available & {'appControl', 'workspaceControl'})
        if (result is None or result.tool_name == 'routineControl') and (apps or 'homeControl' in available):
            targets = BUILTIN_TOOLS['appControl'].fast_targets(cfg) if apps and 'appControl' in available else ()
            workspaces = (BUILTIN_TOOLS['workspaceControl'].fast_targets(cfg)
                          if apps and 'workspaceControl' in available else ())
            home_devices, home_areas = (BUILTIN_TOOLS['homeControl'].fast_targets(cfg) if 'homeControl' in available
                                        else ((), ()))
            saved_paths = (BUILTIN_TOOLS['openPath'].fast_targets(cfg)
                           if apps and 'openPath' in available else ())
            # A routine may share its name with an application ("start chrome"), and so may a saved file name:
            # with every target offered, the single-match rule makes such an utterance fall through to the model.
            result = match(redact(text), lang, targets=targets, workspaces=workspaces, tv_apps=tv_apps,
                           routines=routines, home_devices=home_devices, home_areas=home_areas,
                           saved_paths=saved_paths, available_tools=available)
        if result is not None and result.needs_wake_word and not addressed:
            debug_log(f'Fast route {result.command_id} needs the wake word; using LLM_ROUTE.', 'routing')
            return None
        # A tool can make its routes depend on live state (pdfNavigate: a PDF viewer is in front; gestureControl
        # clicks: gesture snapping is running).
        ready = getattr(BUILTIN_TOOLS[result.tool_name], 'fast_available', None) if result else None
        if ready is not None and not ready(cfg, result.args):
            debug_log(f'Fast route {result.command_id} not available now; using LLM_ROUTE.', 'routing')
            return None
        if result is not None and evaluate_safety(
                result.tool_name, result.args, cfg, tool=BUILTIN_TOOLS[result.tool_name],
                language=lang).tier == SafetyTier.SAFE:
            return result
    except Exception as exc:
        debug_log(f'Fast matcher unavailable ({type(exc).__name__}); using LLM_ROUTE.', 'routing')
    return None


def dispatch(result: FastMatch, db, cfg, text, language=None, *, executor=None, quiet=False, own_words=True):
    """Execute through central validation/confirmation, including reclassification. ``own_words``: ``text`` is what
    the user said or typed, so the tool runs as their own command (``request_scope.user_command``)."""
    from ..tools.registry import BUILTIN_TOOLS
    from ..tools.request_scope import user_commanding
    if executor is None:
        from ..tools.registry import run_tool_with_retries
        executor = run_tool_with_retries
    # Targets can contain local identifiers. Log redacted normalised arguments, or only their names for a
    # tool whose arguments are the user's own names (routineControl).
    if getattr(BUILTIN_TOOLS.get(result.tool_name), 'log_arguments', True):
        args_log = redact(json.dumps(result.args, ensure_ascii=False, sort_keys=True))
    else:
        args_log = json.dumps(sorted(result.args))
    debug_log(f'FAST_ROUTE family={result.family} tool={result.tool_name} args={args_log}', 'routing')
    try:
        with user_commanding(result.tool_name if own_words else None):
            outcome = executor(db=db, cfg=cfg, tool_name=result.tool_name, tool_args=result.args,
                               system_prompt='', original_prompt=text, redacted_text=redact(text),
                               max_retries=1, language=language, quiet=quiet)
    except Exception as exc:  # noqa: BLE001 - a tool's unexpected error is a failed action, not a failed turn
        # The message can carry paths or device details, so only its type is logged and none of it is said.
        debug_log(f'FAST_ROUTE {result.command_id} raised {type(exc).__name__}; reporting failure.', 'routing')
        return UNEXPECTED_FAILURE
    if outcome.outcome_unknown:
        from ..tools.types import OUTCOME_UNKNOWN_REPLY
        return redact(outcome.reply_text or OUTCOME_UNKNOWN_REPLY)
    if not outcome.success:
        # A tool whose failure text carries data for the model (fenced device lists) says its short error
        # message instead.
        if getattr(BUILTIN_TOOLS.get(result.tool_name), 'fast_reply_from_error', False) and outcome.error_message:
            return redact(outcome.error_message)
        return redact(outcome.reply_text or outcome.error_message or 'Action failed.')
    if result.silent:
        return ''  # done without a word
    if result.reply_template:
        return redact(result.reply_template.format(**result.slots))
    return redact(outcome.reply_text or 'Action completed.')
