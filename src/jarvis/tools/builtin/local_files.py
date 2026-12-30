"""Local files tool: find, list, read, write, append, delete, move, copy and rename.

See ``local_files.spec.md``. Reading and changing files stays inside the home folder; ``find`` reports
names, dates and sizes from the local index or a folder scan and never changes anything.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Dict, Any, Optional

from ..base import Tool, ToolContext
from ..types import ToolExecutionResult
from ...debug import debug_log
from ...platform import file_find
from ...platform.path_match import existing_variant
from ...utils.path_safety import is_network_or_device_path

KNOWN_FOLDERS = ('desktop', 'documents', 'downloads', 'pictures', 'music', 'videos')
OPERATIONS = ('find', 'list', 'read', 'write', 'append', 'delete', 'move', 'copy', 'rename')
# A copy, or a move to another drive, larger than this is refused so a reply never waits on a long transfer.
MAX_TRANSFER_BYTES = 2 * 1024 ** 3
MAX_TRANSFER_ITEMS = 10_000
MAX_LIST_ITEMS = 50
MAX_LIST_SCAN = 500
_SENSITIVE_READ_DIRS = {'.ssh', '.aws', '.gnupg'}
_BROWSER_PROFILE_PARTS = (
    ('google', 'chrome', 'user data'),
    ('microsoft', 'edge', 'user data'),
    ('bravesoftware', 'brave-browser', 'user data'),
    ('vivaldi', 'user data'),
    ('chromium', 'user data'),
    ('mozilla', 'firefox', 'profiles'),
    ('opera software', 'opera stable'),
    ('opera software', 'opera gx stable'),
    ('.config', 'google-chrome'),
    ('.config', 'chromium'),
    ('.mozilla', 'firefox'),
)


def _is_sensitive_read_location(path: Path) -> bool:
    """Whether reading ``path`` could expose keys, credentials, browser profiles or dotenv secrets."""
    parts = tuple(part.rstrip('. ').casefold() if sys.platform == 'win32' else part.casefold()
                  for part in path.parts)
    if not parts:
        return False
    name = parts[-1]
    if name == '.env' or name.startswith('.env.'):
        return True
    if any(part in _SENSITIVE_READ_DIRS for part in parts):
        return True
    for marker in _BROWSER_PROFILE_PARTS:
        size = len(marker)
        if any(parts[i:i + size] == marker for i in range(len(parts) - size + 1)):
            return True
    return False

_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
# A file extension: up to ten letters or digits with at least one letter, so the ".1" of "v2.1" is not one.
_EXTENSION = re.compile(r'\.(?=[^\W_]*[^\W\d_])[^\W_]{1,10}', re.UNICODE)
_PAST = {'move': 'moved', 'copy': 'copied', 'rename': 'renamed'}
DELETE_OFF = ("File deletion is turned off, so no file was deleted. It can be turned on in Settings, "
              "Privacy, Screen and files, Allow File Deletion.")


def _private_log(path: Path, cfg: Any) -> bool:
    """A diagnostic file must never become tool output, even through a copy."""
    from ...autopilot.diagnostics import folder
    db_path = getattr(cfg, "db_path", None)
    if not db_path or db_path == ":memory:" or is_network_or_device_path(db_path):
        return False
    logs = folder(db_path).resolve()
    return path == logs or logs in path.parents or path in logs.parents and logs.exists()


def _delete_allowed(cfg: Any) -> bool:
    """Deleting needs ``file_delete_enabled`` to be exactly true; anything else keeps it off."""
    return getattr(cfg, 'file_delete_enabled', False) is True


def known_folder(name: str) -> str:
    """The user's real Desktop, Documents, ... (redirection respected on Windows), else ``~/<Name>``."""
    if sys.platform == 'win32':
        from ...platform.windows.files import known_folder as windows_known_folder
        try:
            return windows_known_folder(name)
        except OSError:
            pass
    return os.path.join(os.path.expanduser('~'), name.title())


def _home() -> Path:
    return Path(os.path.expanduser('~')).resolve()


def resolve_path(raw: Any) -> Path:
    """An absolute, ``~`` or home-relative path; a leading known folder name is the real folder. A path
    that does not exist as written but names one existing item once retyped punctuation and redaction
    placeholders are allowed for (``platform/path_match.py``) is that item; anything else, such as a new
    destination, is returned as written."""
    text = str(raw).strip()
    if is_network_or_device_path(text):
        # Refused from the text: resolving a network path would already connect to that computer.
        raise PermissionError(f'Network and device paths are not allowed: {text}')
    if text == '~' or text.startswith(('~/', '~\\')):
        path = Path(os.path.expanduser('~'), text[2:])
    else:
        path = Path(text)
        if not (path.is_absolute() or path.drive):
            parts = path.parts
            if parts and parts[0].casefold() in KNOWN_FOLDERS:
                path = Path(known_folder(parts[0].casefold()), *parts[1:])
            else:
                path = _home() / path
    path = path.resolve()
    if not path.exists():
        variant = existing_variant(path)
        if variant is not None:
            debug_log('localFiles path matched an existing item after allowing retyped punctuation or '
                      'redaction.', 'files')
            return variant.resolve()
    return path


def _saved_folder(raw: Any, cfg: Any) -> Any:
    """The path of a folder the user gave a name to (memory/saved_places.spec.md), or ``raw`` when it already
    names something or is not a saved name."""
    from ...memory import saved_places
    text = str(raw).strip()
    if any(char in text for char in '\\/:~') or text.casefold() in KNOWN_FOLDERS or resolve_path(text).exists():
        return raw
    return saved_places.lookup(getattr(cfg, 'db_path', None), text) or raw


def inside_home(path: Path) -> bool:
    home = _home()
    return path == home or home in path.parents


def _within_home(raw: Any) -> Path:
    resolved = resolve_path(raw)
    if not inside_home(resolved):
        raise PermissionError(f'Path not allowed: {resolved}')
    return resolved


def _new_name(source: Path, new_name: Any) -> str:
    name = str(new_name if new_name is not None else '').strip()
    if (not name or name in ('.', '..') or _INVALID_NAME.search(name) or name[-1] in '. '
            or name.split('.')[0].casefold() in _RESERVED_NAMES):
        raise ValueError(f'"{name}" is not a usable name. Use a single name without folder separators '
                         'or any of <>:"/\\|?*.')
    if source.is_file() and source.suffix and not _EXTENSION.fullmatch(Path(name).suffix):
        name += source.suffix
    return name


def _plan(operation: str, args: Dict[str, Any]) -> tuple[Path, Path]:
    """The source and final path of a move, copy or rename, validated; nothing on disk changes."""
    if not args.get('path'):
        raise ValueError(f'{operation} needs the full path of the item; use find to get it.')
    source = _within_home(args['path'])
    if not source.exists():
        raise FileNotFoundError(f'Not found: {source}. Use find to get the full path.')
    if operation == 'rename':
        if not args.get('new_name'):
            raise ValueError('rename needs new_name.')
        folder = source.parent
    else:
        if not args.get('destination'):
            raise ValueError(f'{operation} needs a destination folder.')
        folder = _within_home(args['destination'])
        if folder.exists() and not folder.is_dir():
            raise NotADirectoryError(f'The destination is a file, not a folder: {folder}')
    name = _new_name(source, args['new_name']) if args.get('new_name') else source.name
    final = folder / name
    if str(final) == str(source):
        raise ValueError(f'The item is already there with that name: {source}')
    if source.is_dir() and (final == source or source in final.parents):
        raise ValueError('A folder cannot be moved or copied into itself.')
    if final.exists() and not (operation != 'copy' and os.path.normcase(str(final)) == os.path.normcase(str(source))):
        raise FileExistsError(f'Something called {final.name} already exists in {folder}; nothing was replaced.')
    return source, final


def _check_transfer_size(source: Path) -> None:
    """Refuse a transfer above the size or item caps, counting no further than the caps."""
    if source.is_file():
        if source.stat().st_size > MAX_TRANSFER_BYTES:
            raise ValueError('That is too large to copy here (over 2 GiB); use File Explorer for it.')
        return
    total = items = 0
    for root, folders, files in os.walk(source):
        items += len(folders) + len(files)
        for name in files:
            try:
                total += os.stat(os.path.join(root, name), follow_symlinks=False).st_size
            except OSError:
                continue
        if items > MAX_TRANSFER_ITEMS or total > MAX_TRANSFER_BYTES:
            raise ValueError('That folder is too large to copy here (over 2 GiB or 10,000 items); '
                             'use File Explorer for it.')


def _same_drive(source: Path, folder: Path) -> bool:
    existing = folder
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    return os.stat(source).st_dev == os.stat(existing).st_dev


def _copy_file(source: Path, final: Path) -> None:
    """Exclusive create, so an item that appears meanwhile is never replaced."""
    with source.open('rb') as reader, final.open('xb') as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
    shutil.copystat(source, final)


def _whole_number(value: Any) -> Optional[int]:
    """Model output such as 5, 5.0 or "5"; ``None`` for anything else."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else None


def _local_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M')


def _json(data: Dict[str, Any]) -> ToolExecutionResult:
    return ToolExecutionResult(success=True, reply_text=json.dumps(data, ensure_ascii=False))


def _find_backends(scope: Optional[str]) -> list:
    if sys.platform == 'win32':
        from ...platform.windows import file_search
        return file_search.find_backends(scoped=scope is not None)
    return [file_find.ScanBackend()]


class LocalFilesTool(Tool):
    """Find files, and read or change files inside the user's home folder."""

    # Its results carry outside content (routines.spec.md, Prompt-injection boundary).
    returns_outside_content = True

    @property
    def name(self) -> str:
        return "localFiles"

    @property
    def description(self) -> str:
        return ("Find files by name, type or date, and read, write, list, move, copy, rename or delete files in "
                "your home folder. find returns full paths with dates and sizes (e.g. the PDF downloaded "
                "yesterday, the biggest files in Downloads); move, copy and rename need a full path, so find "
                "the item first. Nothing is ever replaced by move, copy or rename. To open a file use openPath.")

    @property
    def inputSchema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": list(OPERATIONS), "description": "What to do."},
                "path": {"type": "string", "description": (
                    "File or folder: a full path, a path relative to your home folder, or Desktop, Documents, "
                    "Downloads, Pictures, Music or Videos (optionally followed by a subfolder, e.g. "
                    "Documents/Taxes). For find, the folder to search in; omit it to search everywhere.")},
                "content": {"type": "string", "description": "Text to write or append."},
                "glob": {"type": "string", "description": "list: glob pattern (default *)."},
                "recursive": {"type": "boolean", "description": "list: include subfolders."},
                "name": {"type": "string", "description": "find: words that must all appear in the name."},
                "type": {"type": "string", "description": (
                    "find: document, spreadsheet, presentation, image, video, audio, archive, program or "
                    "folder, or extensions such as \"pdf\" or \"docx, xlsx\".")},
                "when": {"type": "string", "enum": list(file_find.WHEN), "description": (
                    "find: a date range on the computer's clock. Not with after/before.")},
                "after": {"type": "string", "description": "find: on or after this local date, YYYY-MM-DD or YYYY-MM-DDTHH:MM."},
                "before": {"type": "string", "description": "find: strictly before this local date, YYYY-MM-DD or YYYY-MM-DDTHH:MM."},
                "sort": {"type": "string", "enum": list(file_find.SORTS), "description": "find: newest (default), oldest or largest."},
                "limit": {"type": "integer", "description": f"find: how many items to return, 1 to {file_find.MAX_LIMIT} (default {file_find.DEFAULT_LIMIT})."},
                "destination": {"type": "string", "description": "move/copy: the folder to put the item in (created if missing)."},
                "new_name": {"type": "string", "description": (
                    "rename, or move/copy: the new name. A file keeps its extension when none is given.")},
            },
            "required": ["operation"],
        }

    def classify_safety(self, args: Optional[Dict[str, Any]], cfg: Any) -> Any:
        from ..confirmation import ConfirmationRequest, SafetyTier, is_system_or_important_location

        def request(tier=SafetyTier.SAFE, action=self.name, target='', **extra):
            return ConfirmationRequest(tool_name=self.name, tier=tier, action=action, target=target,
                                       parameters=dict(args or {}), **extra)

        if not (args and isinstance(args, dict)):
            return request()
        operation = str(args.get("operation") or "").strip().lower()
        if operation in ('move', 'copy', 'rename'):
            try:
                source, final = _plan(operation, args)
            except (OSError, ValueError):
                # Refused by run before anything changes; the target still lets the central policy look.
                return request(action=f'{operation} file', target=str(args.get('path') or ''), mutates=True)
            if _private_log(source, cfg):
                return request(SafetyTier.DENY, reason="Autopilot logs are private.")
            changed = [final] if operation == 'copy' else [source, final]
            important = any(is_system_or_important_location(str(path)) for path in changed)
            target = str(final if operation == 'copy' else source)
            if important:
                return request(SafetyTier.CONFIRM_DIALOG, f'{operation} file', target, mutates=True,
                               consequence=f'This will {operation} an item in or into an important system or user folder.')
            if _is_sensitive_read_location(source):
                # Otherwise the file could be put somewhere ordinary and read there without a question.
                return request(SafetyTier.CONFIRM_DIALOG, f'{operation} sensitive file', str(source), mutates=True,
                               consequence='This item may contain passwords, keys or saved sign-ins.')
            return request(action=f'{operation} file', target=target, mutates=True)
        path_arg = args.get("path")
        if not operation or not path_arg:
            return request()
        refused = False
        try:
            target_path = resolve_path(path_arg)
        except (OSError, ValueError):
            # Refused by run before anything is touched, so nothing here looks at the path either.
            refused = True
            target_path = Path(str(path_arg))

        if operation == "delete":
            if not _delete_allowed(cfg):
                # Refused before any confirmation, so no "yes" can lead to a deletion.
                return request(SafetyTier.DENY, "delete file", str(target_path), reason=DELETE_OFF)
            return request(SafetyTier.CONFIRM_VOICE, "delete file", str(target_path), mutates=True,
                           consequence="The file will be permanently deleted.")
        if operation == "write":
            if not refused and target_path.exists():
                return request(SafetyTier.CONFIRM_VOICE, "overwrite file", str(target_path), mutates=True,
                               consequence="The existing file will be overwritten with new content.")
            return request(action="write file", target=str(target_path), mutates=True)
        if operation == "read" and not refused and _private_log(target_path, cfg):
            return request(SafetyTier.DENY, reason="Autopilot logs are private.")
        if operation == "read" and _is_sensitive_read_location(target_path):
            return request(SafetyTier.CONFIRM_DIALOG, "read sensitive file", str(target_path),
                           consequence="This file may contain passwords, keys or saved sign-ins.")
        return request(action=f"{operation} file", target=str(target_path), mutates=operation == "append")

    def run(self, args: Optional[Dict[str, Any]], context: ToolContext) -> ToolExecutionResult:
        """Execute the local files tool."""
        try:
            if not (args and isinstance(args, dict)):
                return ToolExecutionResult(success=False, reply_text="localFiles requires a JSON object with at least 'operation' and 'path'.")

            operation = str(args.get("operation") or "").strip().lower()
            if operation in ('find', 'list') and args.get('path'):
                args = {**args, 'path': _saved_folder(args['path'], context.cfg)}
            if operation == 'find':
                return self._find(args, context)
            if operation in ('move', 'copy', 'rename'):
                return self._transfer(operation, args, context)

            path_arg = args.get("path")
            if not operation or not path_arg:
                return ToolExecutionResult(success=False, reply_text="localFiles requires 'operation' and 'path'.")

            target = _within_home(path_arg)

            # list
            if operation == "list":
                if not target.exists():
                    return ToolExecutionResult(success=False, reply_text=f"Path not found: {target}")
                if target.is_file():
                    return ToolExecutionResult(success=True, reply_text=f"File: {target.name}")

                glob_pattern = args.get("glob", "*")
                recursive = bool(args.get("recursive", False))
                pattern = Path(str(glob_pattern))
                if pattern.anchor or '..' in pattern.parts:
                    return ToolExecutionResult(success=False, reply_text=(
                        "glob must be a pattern inside the folder, without '..' or a drive."))

                try:
                    iterator = target.rglob(glob_pattern) if recursive else target.glob(glob_pattern)
                    files = []
                    seen = 0
                    truncated = False
                    for entry in iterator:
                        seen += 1
                        if seen > MAX_LIST_SCAN:
                            truncated = True
                            break
                        try:
                            if inside_home(entry.resolve()):
                                files.append(entry)
                        except OSError:
                            continue

                    if not files:
                        if truncated:
                            return ToolExecutionResult(
                                success=True,
                                reply_text=(f"No files found matching '{glob_pattern}' in {target} "
                                            f"(listing stopped after scanning {MAX_LIST_SCAN} entries)"))
                        return ToolExecutionResult(success=True, reply_text=f"No files found matching '{glob_pattern}' in {target}")

                    file_list = []
                    for f in sorted(files)[:MAX_LIST_ITEMS]:
                        relative_path = f.relative_to(target)
                        file_type = "DIR" if f.is_dir() else "FILE"
                        file_list.append(f"  {file_type}: {relative_path}")

                    result = f"Contents of {target}:\n" + "\n".join(file_list)
                    remaining = len(files) - MAX_LIST_ITEMS
                    if truncated:
                        if remaining > 0:
                            result += (f"\n... and more than {remaining} more files "
                                       f"(listing stopped after scanning {MAX_LIST_SCAN} entries)")
                        else:
                            result += f"\n... (listing stopped after scanning {MAX_LIST_SCAN} entries)"
                    elif remaining > 0:
                        result += f"\n... and {remaining} more files"

                    return ToolExecutionResult(success=True, reply_text=result)
                except Exception as e:
                    return ToolExecutionResult(success=False, reply_text=f"List failed: {e}")

            # read
            if operation == "read":
                if _private_log(target, context.cfg):
                    raise PermissionError("Autopilot logs are private.")
                if not target.exists() or not target.is_file():
                    return ToolExecutionResult(success=False, reply_text=f"File not found: {target}")
                try:
                    max_chars = 10000
                    with target.open("r", encoding="utf-8", errors="replace") as handle:
                        data = handle.read(max_chars + 1)
                    if len(data) > max_chars:
                        data = data[:max_chars] + f"\n... (truncated, showing first {max_chars} chars)"
                    return ToolExecutionResult(success=True, reply_text=data)
                except Exception as e:
                    return ToolExecutionResult(success=False, reply_text=f"Read failed: {e}")

            # write
            if operation == "write":
                content = args.get("content")
                if not isinstance(content, str):
                    return ToolExecutionResult(success=False, reply_text="Write requires string 'content'.")
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    return ToolExecutionResult(success=True, reply_text=f"Wrote {len(content)} characters to {target}")
                except Exception as e:
                    return ToolExecutionResult(success=False, reply_text=f"Write failed: {e}")

            # append
            if operation == "append":
                content = args.get("content")
                if not isinstance(content, str):
                    return ToolExecutionResult(success=False, reply_text="Append requires string 'content'.")
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("a", encoding="utf-8", errors="replace") as f:
                        f.write(content)
                    return ToolExecutionResult(success=True, reply_text=f"Appended {len(content)} characters to {target}")
                except Exception as e:
                    return ToolExecutionResult(success=False, reply_text=f"Append failed: {e}")

            # delete
            if operation == "delete":
                # Checked again here: an action confirmed before the switch went off must not run.
                if not _delete_allowed(context.cfg):
                    debug_log("localFiles delete refused: file deletion is turned off", "tools")
                    return ToolExecutionResult(success=False, reply_text=DELETE_OFF)
                try:
                    if target.exists() and target.is_file():
                        target.unlink()
                        return ToolExecutionResult(success=True, reply_text=f"Deleted file: {target}")
                    return ToolExecutionResult(success=False, reply_text=f"File not found: {target}")
                except Exception as e:
                    return ToolExecutionResult(success=False, reply_text=f"Delete failed: {e}")

            return ToolExecutionResult(success=False, reply_text=f"Unknown localFiles operation: {operation}")
        except PermissionError as pe:
            return ToolExecutionResult(success=False, reply_text=f"Permission error: {pe}")
        except Exception as e:
            return ToolExecutionResult(success=False, reply_text=f"localFiles error: {e}")

    def _find(self, args: Dict[str, Any], context: ToolContext) -> ToolExecutionResult:
        try:
            scope = None
            if args.get('path'):
                scope = resolve_path(args['path'])
                if not scope.is_dir():
                    return ToolExecutionResult(success=False, reply_text=f'Folder not found: {scope}')
            elif sys.platform != 'win32':
                scope = _home()
            limit = _whole_number(args.get('limit', file_find.DEFAULT_LIMIT))
            if limit is None or not 1 <= limit <= file_find.MAX_LIMIT:
                raise ValueError(f'limit must be a whole number from 1 to {file_find.MAX_LIMIT}.')
            extensions, kind = file_find.parse_type(args.get('type'))
            after, before = file_find.date_range(args.get('when'), args.get('after'), args.get('before'))
            criteria = file_find.FindCriteria(
                tokens=file_find.name_tokens(args.get('name') or ''), extensions=extensions, kind=kind, after=after,
                before=before, scope=str(scope) if scope else None, sort=str(args.get('sort') or 'newest'),
                limit=limit)
            outcome = file_find.find(criteria, _find_backends(criteria.scope))
        except file_find.SearchUnavailable:
            debug_log('localFiles find: no search backend answered.', 'tools')
            message = ('Searching everywhere is not available right now (no file index answered). '
                       'Name a folder to search, such as Downloads or Documents.' if scope is None else
                       'That folder could not be searched right now.')
            return ToolExecutionResult(success=False, reply_text=message)
        except (ValueError, PermissionError) as exc:
            return ToolExecutionResult(success=False, reply_text=str(exc))
        data: Dict[str, Any] = {'action': 'found', 'scope': criteria.scope or 'everywhere'}
        if after is not None or before is not None:
            data['range'] = {key: _local_time(value) for key, value in (('after', after), ('before', before))
                             if value is not None}
        data.update(count=outcome.count, complete=outcome.complete, items=[
            {'name': item.name, 'path': item.path, 'kind': item.kind, 'date': _local_time(item.date),
             **({'size': item.size} if item.kind == 'file' and item.size is not None else {})}
            for item in outcome.items])
        context.user_print(f'🔎 Found {outcome.count} item(s).')
        return _json(data)

    def _transfer(self, operation: str, args: Dict[str, Any], context: ToolContext) -> ToolExecutionResult:
        try:
            source, final = _plan(operation, args)
            if _private_log(source, context.cfg):
                raise PermissionError("Autopilot logs are private.")
            kind = 'folder' if source.is_dir() else 'file'
            same_drive = _same_drive(source, final.parent)
            if operation == 'copy' or not same_drive:
                _check_transfer_size(source)
            final.parent.mkdir(parents=True, exist_ok=True)
            if operation == 'copy':
                if kind == 'folder':
                    shutil.copytree(source, final)
                else:
                    _copy_file(source, final)
            elif same_drive:
                # A rename on disk: instant, and it refuses an existing target on Windows.
                os.rename(source, final)
            else:
                shutil.move(str(source), str(final))
        except (OSError, ValueError) as exc:
            debug_log(f'localFiles {operation} refused ({type(exc).__name__}).', 'tools')
            return ToolExecutionResult(success=False, reply_text=str(exc))
        debug_log(f'localFiles {operation} done ({kind}).', 'tools')
        context.user_print(f'📁 {_PAST[operation].capitalize()} 1 {kind}.')
        return _json({'action': _PAST[operation], 'kind': kind, 'from': str(source), 'to': str(final)})
