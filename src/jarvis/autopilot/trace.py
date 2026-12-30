"""Allowlisted evidence for one request, including its revisions and continuations."""
from __future__ import annotations

import time
import traceback
from collections import deque
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from . import diagnostics

_current = ContextVar("autopilot_decision", default=None)


def _optional(method):
    """A malformed diagnostic must never affect the work it describes."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        if self.log and not self.log.failed:
            try:
                return method(self, *args, **kwargs)
            except Exception as exc:
                self.log.fail(exc)
    return guarded


def _action(act):
    data = {"kind": act.kind}
    if act.kind == "type":
        data["length"] = len(act.text)
    elif act.kind == "key":
        data["key"] = act.text
    elif act.kind == "site":
        data["name"] = diagnostics.host(act.text)
    elif act.kind == "app":
        data["name"] = act.text
    elif act.kind == "window":
        data.update(application=act.window.application, operation=act.text, title=act.window.title)
    if act.place:
        data["operation"] = act.place
    if act.target and getattr(act.target, "id", "").startswith("e"):
        data.update(name=act.target.name, type=act.target.kind)
    return data


def unusable(answer, attempt):
    trace = _current.get()
    if trace:
        trace.unusable(answer, attempt)


def recheck(stop, checked):
    trace = getattr(stop, "trace", None)
    if isinstance(trace, Trace):
        trace.safety(checked, "recheck")
    return checked


def central(request):
    """Called for the internal action only, after the central policy has had its say."""
    from .session import get_service
    service = get_service()
    loop = service.loop if service else None
    pending = getattr(loop, "_pending", None)
    if pending and pending.token == request.parameters.get("token"):
        pending.task.trace.central(pending, request)


class Trace:
    def __init__(self, log=None):
        self.log = log
        self.finished = False
        self.uncertain = False
        self.last = "request stopped"
        self.words = deque()
        if log:
            log.requests += 1
            self.number = log.requests

    def event(self, event, **data):
        if self.log:
            self.log.send(self.number, event, **data)

    @_optional
    def request(self, text, *, final=True, addressed=None, typed=False, control=False):
        fields = dict(final=final, addressed=addressed, typed=typed)
        # A later action can type part of the instruction. Keep Control wording in memory
        # until its input is known. Metadata still survives an interrupted request.
        if control:
            self.event("reading", **fields)
            if len(self.words) >= 128:
                raise OverflowError("Too many revisions")
            self.words.append(dict(text=text[:8192], deferred=True, **fields))
        else:
            self.event("request", text=text, **fields)

    @_optional
    def finish(self, reason):
        if not self.finished:
            self.finished = True
            while self.words:
                self.event("request", **self.words.popleft())
            self.event("request_end", reason=reason)

    @_optional
    def exception(self, exc):
        frames = traceback.walk_tb(exc.__traceback__)
        stack = [f"{Path(frame.f_code.co_filename).name}:{line} {frame.f_code.co_name}"
                 for frame, line in frames]
        self.event("exception", exception=type(exc).__name__, traceback=stack[-12:])

    def look(self, observer, **kwargs):
        if not self.log:
            return observer.look(**kwargs)
        began = time.monotonic()
        try:
            seen = observer.look(**kwargs)
        except Exception as exc:
            self.event("look", duration_ms=_ms(began), failure=type(exc).__name__, captured=False)
            self.exception(exc)
            raise
        self._seen(seen, began)
        return seen

    @_optional
    def _seen(self, seen, began):
        if seen.captured:
            self.event("_hide", values=[t.name for t in seen.targets if t.id.startswith("t")])
        self.event("look", duration_ms=_ms(began), application=seen.application, title=seen.title,
                   targets=len(seen.targets), texts=len(seen.texts), captured=seen.captured)

    def decide(self, fn, *args, **kwargs):
        if not self.log:
            return fn(*args, **kwargs)
        token = _current.set(self)
        self.began = time.monotonic()
        try:
            step = fn(*args, **kwargs)
            if step is not None:
                self._decision(step)
            return step
        except Exception as exc:
            self.event("model_failure", failure=type(exc).__name__, duration_ms=_ms(self.began))
            raise
        finally:
            _current.reset(token)

    @_optional
    def direct(self, step, started, *, early):
        self.began = started
        self.event("direct", early=early)
        self._decision(step)

    @_optional
    def _decision(self, step):
        self.last = step.kind
        if values := [a.text for a in step.actions if a.kind == "type"]:
            self.event("_hide", values=values)
        self.event("decision", duration_ms=_ms(self.began), kind=step.kind, say=step.say, last=step.last,
                   actions=[_action(a) for a in step.actions], more=step.more, marks=len(step.marks))

    @_optional
    def unusable(self, answer, attempt):
        from .brains import first_object
        obj = first_object(answer or "")
        shape = dict(characters=len(answer or ""), object=isinstance(obj, dict))
        reason = "empty answer" if not answer else "no complete JSON object"
        if isinstance(obj, dict):
            shape.update({k: type(obj[k]).__name__ for k in ("kind", "do", "marks", "say", "last") if k in obj})
            kind = obj.get("kind")
            reason = {"act": "no valid actions or targets", "show": "no valid marks or words",
                      "say": "missing words", "done": "missing words"}.get(str(kind), "unknown or missing kind")
        self.event("unusable", attempt=attempt, reason=reason, shape=shape, duration_ms=_ms(self.began))
        self.began = time.monotonic()

    @_optional
    def action(self, act):
        self.event("action", **_action(act))

    @_optional
    def result(self, work, words):
        if not work.asked:
            from .loop import LOST, NO_PROGRESS, STEP_LIMIT
            reason = {LOST: "no usable decision", NO_PROGRESS: "nothing changed", STEP_LIMIT: "step limit"}
            self.finish(reason.get(words, self.last if self.last != "act" else "action result"))

    def unknown(self):
        if not self.uncertain:
            self.uncertain = True
            self.event("outcome", outcome="unknown")
            self.finish("unknown outcome")

    @_optional
    def approved(self, pending, *, direct=False):
        if pending.problem:
            from .control import Changed
            self.event("outcome", outcome="changed" if isinstance(pending.problem, Changed) else "refused")
        if pending.done:
            from .loop import ON_IT
            self.event("reply", say="I clicked it." if direct else ON_IT)

    @_optional
    def launch(self, request):
        self.event("safety", stage="launch", tier=request.tier.value, rule=request.tool_name,
                   reason=request.reason or request.consequence or "routine launch")

    @_optional
    def safety(self, judged, stage="action"):
        data = {}
        hit = judged.hit
        if hit and hit.chain and not any(e.password for e in hit.chain):
            data.update(name=hit.chain[0].name, type=hit.chain[0].kind)
        rule = judged.rule or ("routine" if judged.tier == "SAFE" else "protected target")
        reason = rule.replace("_", " ")
        self.event("safety", stage=stage, tier=judged.tier, rule=rule, reason=judged.reason or reason, **data)

    @_optional
    def central(self, pending, request):
        judged = pending.judgement
        tier = request.tier.value
        if judged is None or judged.tier != tier:
            self.event("safety", stage="central", tier=tier, rule="central_policy",
                       reason=request.reason or request.consequence or "central policy")
        # Reclassification after approval must not create another question.
        if tier.startswith("CONFIRM") and not pending.question_logged:
            pending.question_logged = True
            self.log.questions[request.id] = self
            self.event("question", question=request.read_back or request.action,
                       channel="dialog" if tier == "CONFIRM_DIALOG" else "chat" if pending.task.typed else "voice")


def _ms(start):
    return round((time.monotonic() - start) * 1000)
