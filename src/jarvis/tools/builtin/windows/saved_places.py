"""``savedPlaces``: the names the user gave to files and folders. See ``memory/saved_places.spec.md``."""
import json

from ...base import Tool
from ...types import ToolExecutionResult
from ....debug import debug_log
from ....memory import saved_places
from ....utils.path_safety import is_network_or_device_path
from ....utils.redact import redact
from .desktop_control import _redact_data

_ACTIONS = ('save', 'list', 'forget')
_TIMEOUT_SEC = 12


class SavedPlacesTool(Tool):
    name = 'savedPlaces'
    # Offered to Codex and Claude only while that mode shares long-term memory (bridge.spec.md).
    personal_data = True
    # Names and paths are the user's own: logs show argument names only.
    log_arguments = False
    description = ('Remember what the user calls a file or folder ("my school stuff is in the Fall 2026 folder", '
                   '"when I say the budget I mean this file"), list those names or forget one. NOT for opening or '
                   'looking something up: openPath takes the name straight away and already knows the saved ones. '
                   'NOT for finding files (localFiles) or other notes (noteControl).')
    inputSchema = {
        'type': 'object',
        'properties': {
            'action': {'type': 'string', 'enum': list(_ACTIONS), 'description': (
                'save remembers or changes a name; list shows every saved name; forget removes a name, never '
                'the file.')},
            'name': {'type': 'string', 'description': (
                'For save and forget: what the user calls it, e.g. "school stuff" or "the budget".')},
            'path': {'type': 'string', 'description': (
                'For save: the file or folder, as a full path copied from a tool result or the name the user said. '
                'Omit for the file or folder just opened.')},
        },
        'required': ['action'],
    }

    def run(self, args, context):
        from ...request_scope import outside_content_seen
        from ....platform.windows._bounded import run_bounded
        args = args if isinstance(args, dict) else {}
        action = args.get('action')
        try:
            if not context.cfg.windows_tools_enabled:
                raise ValueError('Windows control is disabled.')
            if action not in _ACTIONS:
                raise ValueError(f'Use one of these actions: {", ".join(_ACTIONS)}.')
            if action != 'list' and outside_content_seen():
                # Text in a page or a file must never decide what a name opens.
                raise ValueError('Saved names cannot be changed in a request that read outside content. '
                                 'Ask the user to say it again on its own.')
            data = run_bounded(lambda: getattr(self, f'_{action}')(args, context.cfg), _TIMEOUT_SEC,
                               mutating=action != 'list')
        except (OSError, ValueError) as exc:
            debug_log(f'savedPlaces {action if action in _ACTIONS else "call"} failed ({type(exc).__name__}).',
                      'places')
            candidates = getattr(exc, 'data', None)
            return ToolExecutionResult(success=False, error_message=redact(str(exc)),
                                       reply_text=json.dumps(_redact_data(candidates), ensure_ascii=False)
                                       if candidates else None)
        context.user_print({'save': '📌 Place remembered', 'list': f'📌 {len(data.get("places", ()))} saved places',
                            'forget': '🗑️ Saved place forgotten'}[action])
        return ToolExecutionResult(success=True, reply_text=json.dumps(_redact_data(data), ensure_ascii=False))

    @staticmethod
    def _save(args, cfg):
        from ....platform.windows import files
        name = str(args.get('name') or '').strip()
        if files.is_reserved_name(name):
            raise ValueError('That cannot be a saved name; use a few plain words other than a Windows folder name.')
        if saved_places.place_key(name) in map(saved_places.place_key, cfg.windows_path_aliases):
            raise ValueError('That name is set in config.json (windows_path_aliases); change it there.')
        target = str(args.get('path') or '').strip() or saved_places.last_opened(saved_places.window_sec(cfg))
        if not target:
            raise ValueError('Say which file or folder; nothing was opened recently.')
        if is_network_or_device_path(target):
            raise ValueError('Network and device paths cannot be saved.')
        path, kind, _source = files.resolve_path(target, aliases=cfg.windows_path_aliases,
                                                 saved=lambda text: saved_places.lookup(cfg.db_path, text))
        replaced = saved_places.save(cfg.db_path, name, str(path))
        return {'action': 'saved', 'name': ' '.join(name.split()), 'path': str(path), 'kind': kind,
                'replaced': replaced}

    @staticmethod
    def _list(args, cfg):
        return {'action': 'listed', 'places': saved_places.places(cfg.db_path)}

    @staticmethod
    def _forget(args, cfg):
        name = saved_places.forget(cfg.db_path, str(args.get('name') or ''))
        if name is None:
            known = ', '.join(saved_places.names(cfg.db_path)) or 'none'
            raise ValueError(f'There is no saved name like that. Saved names: {known}.')
        return {'action': 'forgotten', 'name': name}
