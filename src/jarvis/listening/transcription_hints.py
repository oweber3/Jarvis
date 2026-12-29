"""Small local vocabulary for command recognition."""

from itertools import chain

_MAX_NAMES = 24
_MAX_CHARACTERS = 200


def _device_names():
    from jarvis.smarthome.service import get_home

    home = get_home()
    if home is not None:
        for device in home.registry.devices():
            yield device.name


def command_hints(cfg) -> list[str]:
    """Prefer explicit hints. Read only alias keys and already exposed device names."""
    candidates = chain(
        (cfg.wake_word,),
        getattr(cfg, "whisper_hint_words", ()),
        getattr(cfg, "windows_app_aliases", {}),
        getattr(cfg, "windows_workspaces", {}),
        _device_names(),
    )
    names = []
    seen = set()
    remaining = _MAX_CHARACTERS
    for candidate in candidates:
        if not isinstance(candidate, str) or len(candidate) > _MAX_CHARACTERS:
            continue
        name = " ".join(candidate.split())
        key = name.casefold()
        cost = len(name) + (2 if names else 0)
        if not name or key in seen or cost > remaining:
            continue
        names.append(name)
        seen.add(key)
        remaining -= cost
        if len(names) == _MAX_NAMES or remaining < 3:
            break
    return names
