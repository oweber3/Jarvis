"""browserTabs: list and close the tabs of open browser windows (``browser_tabs.spec.md``)."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from ...base import Tool
from ...request_scope import from_phone
from ...types import StepNote, ToolExecutionResult
from ....debug import debug_log
from ....utils.redact import redact
from .desktop_control import _redact_data
from ._common import ActionOutcomeUnknown, unknown_outcome

ACTIONS = ('list', 'close')
_ARGUMENTS = ('action', 'tabs')
_LIST_TIMEOUT_SEC = 8
_CLOSE_TIMEOUT_SEC = 20
_CLOSE_SEC_PER_TAB = 0.4
_READ_BACK_TITLES = 8
_READ_BACK_CHARS = 60
FROM_PHONE = 'Browser tabs on the PC can be listed or closed only at the PC, not for a request from the phone.'


def _clip(text: str) -> str:
    return text if len(text) <= _READ_BACK_CHARS else text[:_READ_BACK_CHARS - 1].rstrip() + '…'


class BrowserTabsTool(Tool):
    # Tab titles are written by web pages (routines.spec.md, Prompt-injection boundary).
    returns_outside_content = True

    name = 'browserTabs'
    description = ('List, count or close Chrome browser tabs across all open windows, e.g. close every tab '
                   'unrelated to a task. Never guess what tabs are open: call list first, then close all chosen '
                   'tab ids in one call. NOT for closing an app window (use windowControl).')

    @property
    def inputSchema(self):
        return {
            'type': 'object',
            'properties': {
                'action': {'type': 'string', 'enum': list(ACTIONS), 'description': (
                    'list returns every tab with an id, its title and which tab each window shows; close '
                    'closes the tabs named in tabs.')},
                'tabs': {'type': 'array', 'items': {'type': 'string'}, 'description': (
                    'close only: ids such as "t3" from the latest list result. Keep every tab the user '
                    'wants kept out of this list.')},
            },
            'required': ['action'],
            'additionalProperties': False,
        }

    @staticmethod
    def _parse(args: Any) -> Tuple[str, List[str]]:
        if not isinstance(args, dict) or set(args) - set(_ARGUMENTS):
            raise ValueError('Invalid browserTabs arguments.')
        action = args.get('action')
        if action not in ACTIONS:
            raise ValueError('Unsupported action; use list or close.')
        if action == 'list':
            return action, []
        tabs = args.get('tabs')
        if not isinstance(tabs, list) or not tabs or not all(isinstance(t, str) and t.strip() for t in tabs):
            raise ValueError('Give the ids of the tabs to close, from a list result, in tabs.')
        return action, list(dict.fromkeys(t.strip().casefold() for t in tabs))

    def classify_safety(self, args: Optional[Dict[str, Any]], cfg: Any):
        from ...confirmation import ConfirmationRequest, SafetyTier

        def request(tier, action=''):
            return ConfirmationRequest(tool_name=self.name, tier=tier, action=action or self.name, target='',
                                       parameters=dict(args or {}))

        try:
            action, tabs = self._parse(args)
        except ValueError:
            return request(SafetyTier.SAFE)
        if not getattr(cfg, 'windows_tools_enabled', True) or from_phone():
            return request(SafetyTier.SAFE)  # nothing is read; run() refuses the call
        if action != 'close' or len(tabs) < 2:
            return request(SafetyTier.SAFE, action)
        from ....platform.windows import browser_tabs as bt
        titles = bt.titles_for(tabs)
        if titles is None:
            return request(SafetyTier.SAFE, action)  # run() refuses ids that are not current
        shown = ', '.join(f'"{redact(_clip(t))}"' for t in titles[:_READ_BACK_TITLES])
        rest = len(titles) - _READ_BACK_TITLES
        more = f' and {rest} more' if rest > 0 else ''
        # Titles are written by web pages, so they stay out of action, which the safety rules search.
        req = request(SafetyTier.CONFIRM_VOICE, f'close {len(titles)} browser tabs')
        req.read_back = f'close {len(titles)} browser tabs: {shown}{more}'
        req.consequence = f'Tabs to close: {shown}{more}. They stay in the browser\'s recently closed list.'
        return req

    def run(self, args, context):
        try:
            if not context.cfg.windows_tools_enabled:
                raise ValueError("Windows control is disabled; set 'windows_tools_enabled' to true to use it.")
            action, tabs = self._parse(args)
            if from_phone():
                debug_log(f'{self.name} refused: the request came from a phone.', 'windows')
                raise ValueError(FROM_PHONE)
            from ....platform.windows import browser_tabs as bt
            from ....platform.windows._bounded import run_bounded
            if action == 'list':
                data = run_bounded(bt.list_tabs, _LIST_TIMEOUT_SEC)
                context.user_print(f'🗂️ Listed {sum(len(w["tabs"]) for w in data["windows"])} browser tabs.')
            else:
                data = run_bounded(lambda: bt.close_tabs(tabs), _CLOSE_TIMEOUT_SEC + _CLOSE_SEC_PER_TAB * len(tabs), mutating=True)
                context.user_print(f'🗂️ Closed {data["closed"]} browser tabs.')
            return ToolExecutionResult(success=True, reply_text=json.dumps(_redact_data(data), ensure_ascii=False))
        except ValueError as exc:
            debug_log(f'{self.name} could not act ({type(exc).__name__}).', 'windows')
            return ToolExecutionResult(success=False, reply_text=None, error_message=redact(str(exc)))
        except ActionOutcomeUnknown as exc:
            return unknown_outcome(exc)
        except (OSError, TimeoutError) as exc:
            debug_log(f'{self.name} failed ({type(exc).__name__}).', 'windows')
            return ToolExecutionResult(success=False, reply_text=None, error_message=redact(str(exc)))

    def step_note(self, args, result) -> Optional[StepNote]:
        try:
            data = json.loads(result.reply_text or '')
        except (TypeError, ValueError):
            return None
        if isinstance(data, dict) and isinstance(data.get('closed'), int):
            return StepNote(f'Closed {data["closed"]} browser tabs')
        if isinstance(data, dict) and isinstance(data.get('windows'), list):
            return StepNote('Listed browser tabs')
        return None
