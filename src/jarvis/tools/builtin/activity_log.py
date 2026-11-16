"""What the user was doing on this PC in the past, from the opt-in activity log.

Read only. It returns raw aggregates (time per application and redacted window title, or ordered
sessions) or the files and folders opened (from Windows' own Recent items) for an ISO 8601 range; the
reply model writes the answer. Offered only when the user has
turned the activity log on, and to Codex and Claude reply modes only when they have also allowed
sharing it. See ``memory/activity_log.spec.md``.
"""
import json
import os
import time
from typing import Any, Dict, Optional

from ...debug import debug_log
from ...memory import activity_log
from ..base import Tool, ToolContext
from ..types import ToolExecutionResult


class ActivityLogTool(Tool):
    # Its results carry outside content (routines.spec.md, Prompt-injection boundary).
    returns_outside_content = True
    # Arguments are private (the questions name the user's own apps and times): consoles and logs show only their names.
    log_arguments = False

    @property
    def name(self) -> str:
        return "activityLog"

    @property
    def description(self) -> str:
        return ("Recall what the user was doing on this PC in the past: which apps and windows they used "
                "(summary: time per app and window title; timeline: sessions in order) and which files and "
                "folders they opened (files: name, path, when last opened). For \"what was I working on\", "
                "\"what was that file I had open yesterday\". Needs ISO 8601 start and end in local time. "
                "NOT for what is open right now (use windowControl), CPU or RAM use (use systemInfo), finding "
                "files by name or date saved (use localFiles), or things said in conversation (use memory).")

    @property
    def inputSchema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["summary", "timeline", "files"],
                           "description": "summary totals time per app and window title; timeline lists "
                                          "the sessions in order; files lists the files and folders "
                                          "opened in the range, newest first."},
                "start": {"type": "string", "description": "Range start, ISO 8601 (for example "
                                                           "2026-10-03T12:00:00). Local time unless it has an offset."},
                "end": {"type": "string", "description": "Range end, ISO 8601. Defaults to now."},
                "limit": {"type": "integer", "description": "Timeline and files: most entries to return."},
            },
            "required": ["action", "start"],
        }

    def run(self, args: Optional[Dict[str, Any]], context: ToolContext) -> ToolExecutionResult:
        args = args or {}

        def fail(message: str) -> ToolExecutionResult:
            return ToolExecutionResult(success=False, reply_text=None, error_message=message)

        action = args.get("action")
        if action not in ("summary", "timeline", "files"):
            return fail("Use action summary, timeline or files.")
        try:
            start = activity_log.parse_time(args.get("start", ""))
            end = activity_log.parse_time(args["end"]) if args.get("end") else time.time()
        except ValueError:
            return fail("start and end must be ISO 8601 dates or times, for example 2026-10-03T12:00:00.")
        if end <= start:
            return fail("end must be after start.")

        limit = args.get("limit")
        if action == "files":
            from ...platform.windows.recent_items import RecentItemsUnavailable
            try:
                result = self._files(context.cfg, start, end,
                                     limit if isinstance(limit, int) else activity_log.FILES_DEFAULT_LIMIT)
            except RecentItemsUnavailable:
                return fail("Windows' list of recently opened files could not be read.")
            count = len(result["files"])
            activity_log.mark_turn_private(self.name)
            debug_log(f"activityLog files: {count} of {result['total_files']} entries", "activity")
            return ToolExecutionResult(success=True, reply_text=json.dumps(result, ensure_ascii=False))

        store = activity_log.ActivityStore(context.cfg.db_path)
        try:
            if action == "summary":
                result = activity_log.summarise(store, start, end)
                count = len(result["apps"])
            else:
                result = activity_log.timeline(
                    store, start, end, limit if isinstance(limit, int) else activity_log.TIMELINE_DEFAULT_LIMIT)
                count = len(result["sessions"])
        finally:
            store.close()
        # The reply quotes this data, so the turn must stay out of the diary.
        activity_log.mark_turn_private(self.name)
        debug_log(f"activityLog {action}: {count} entries", "activity")
        return ToolExecutionResult(success=True, reply_text=json.dumps(result, ensure_ascii=False))

    @staticmethod
    def _files(cfg: Any, start: float, end: float, limit: int) -> Dict[str, Any]:
        """Windows' Recent items in the range, held to the activity log's own boundaries: only items opened
        while it was recording, within its retention period, and nothing its exclusions cover."""
        from ...platform.windows import recent_items

        retention_days = max(1, int(getattr(cfg, "activity_log_retention_days", 30) or 30))
        now = time.time()
        first = max(start, now - retention_days * 86400)
        limit = max(1, min(int(limit), activity_log.FILES_MAX_LIMIT))
        excluded = getattr(cfg, "activity_log_excluded_processes", None)
        markers = getattr(cfg, "activity_log_private_title_markers", None)
        excluded = activity_log.default_excluded_processes() if excluded is None else excluded
        markers = activity_log.default_private_title_markers() if markers is None else markers

        store = activity_log.ActivityStore(cfg.db_path)
        try:
            recorded = activity_log.recorded_when(store, first, end, now)
            since = store.earliest_start()
        finally:
            store.close()

        def allowed(path: str) -> bool:
            return activity_log.file_allowed(path, recent_items.default_handler(path), excluded, markers)

        items, total = ([], 0) if end <= first else recent_items.recent_items(
            first, end, limit, recorded=recorded, allowed=allowed)
        return activity_log.recent_files(items, total, start, end, os.path.expanduser("~"), limit, since)
