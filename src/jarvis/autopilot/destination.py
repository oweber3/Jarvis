"""Whom a message goes to, what a payment comes to and what a deletion takes, as far as the window says so.

Named in the question before such an action and read again right before it, so that a yes to one recipient can never
reach another. Labels come from the control word catalogues. See ``autopilot.spec.md``, Safety.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Tuple

from ..tools.builtin.windows.ui_control import destination_label, message_recipient

EFFECTS = frozenset({"send", "buy", "delete"})
_ROWS = frozenset({"listitem", "treeitem", "dataitem"})
_MAX_SPOKEN = 3
_CLIP = 60


@dataclass(frozen=True)
class Destination:
    spoken: str = ""                 # for the question, empty when the window does not say
    evidence: Tuple[str, ...] = ()   # everything it was read from, to compare
    places: Tuple[Tuple[int, int], ...] = ()   # known from the picture alone, so only the picture can tell a change


def read(view: Any, effect: str, read_lines: Tuple[Any, ...] = ()) -> Destination:
    """The destination of ``effect`` in ``view``. ``read_lines`` are text targets of an earlier look at a window whose controls
    say nothing."""
    items = [tuple(i) for i in view.items] or [
        *((kind, name, rect, state, "") for kind, name, rect, state in sorted(view.controls)),
        *(("text", text, None, "", "") for text in view.texts)]
    chosen = [name for kind, name, _rect, state, _value in items if kind in _ROWS and "selected" in state.split()]
    if effect == "delete":
        return Destination(_listed("", chosen), tuple(chosen))
    amounts = effect == "buy"
    found = _addressed(items, amounts)
    places: Tuple[Tuple[int, int], ...] = ()
    if not found and read_lines:
        found = _addressed([("text", t.name, t.rect, "", "") for t in read_lines], amounts)
        places = tuple(((t.rect[0] + t.rect[2]) // 2, (t.rect[1] + t.rect[3]) // 2) for t in read_lines
                       if any(t.name in names or destination_label(t.name, amounts)[0] for _label, names in found))
    # The chosen conversation says nothing certain, but another one means another recipient.
    evidence = [f"{label} {name}" for label, names in found for name in names] + [
        "chosen " + name.split()[0] for name in chosen if name.split()]
    return Destination("" if places and not found else ", ".join(_listed(label, names) for label, names in found),
                       tuple(evidence) if not places else (), places)


def _addressed(items: List[tuple], amounts: bool) -> List[Tuple[str, List[str]]]:
    found: List[Tuple[str, List[str]]] = []

    def add(label: str, names: List[str]) -> None:
        names = [n for n in dict.fromkeys(" ".join(name.split()) for name in names) if n]
        if names and not any(label == known and set(names) <= set(there) for known, there in found):
            found.append((label, names))

    for kind, name, rect, _state, value in items:
        if kind in ("edit", "document") and (person := message_recipient(name)):
            add("to", [person])
        label, rest = destination_label(name, amounts)
        if not label:
            continue
        if rest:
            add(label, [rest])
            continue
        beside = [other for k, other, place, _s, _v in items
                  if rect and place and place != rect and (k != "button" or "@" in other)
                  and k not in ("edit", "document", "combobox", "list", "group", "pane")
                  and rect[1] <= (place[1] + place[3]) // 2 < rect[3] and place[0] >= rect[0]
                  and not destination_label(other, True)[0]]
        add(label, [value] if value.strip() else beside)
    return found


def _listed(label: str, names: List[str]) -> str:
    shown = [n if len(n) <= _CLIP else n[:_CLIP - 1] + "…" for n in names[:_MAX_SPOKEN]]
    more = len(names) - len(shown)
    return " ".join(filter(None, (label, ", ".join(shown) + (f" and {more} more" if more else ""))))
