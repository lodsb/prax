"""What a step is: the three halves of one pass, in one object.

The door hands out a batch (``hand_out``), a worker does it and posts the
results (``run``, which fetches, does and posts), and the door applies
them (``take_in``). They used to be three ``if step == …`` chains in two
modules, and a new pass was three edits in the same order with the same
shape (docs/audit/engineering-2026-09-25.md, finding 1). What the
protocol does for every step stays in ``prax.work``: the budget gate,
the leases, what a worker defers, who asked when.

The three shapes that repeat are here once: handing out documents a
batch at a time, applying results a document at a time, and a worker's
pass over a local model.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from prax import models, store
from prax.ml import usage

from . import leases

Log = Callable[[str], None]


@dataclass
class HandOut:
    """What the door knows when a worker asks for a batch."""

    con: Any
    step: str
    limit: int
    scope: str
    worker: str
    now: float
    # whether a reading asked for ``store.LATER`` may go out now, by its
    # extractor (``work.may_do_later``); a hand-out without one offers none
    later: Callable[[str], bool] | None = None

    def free(self, item: int, step: str | None = None) -> bool:
        return leases.free(step or self.step, item, self.now)

    def lease(self, items: list[int], step: str | None = None) -> None:
        leases.lease(step or self.step, items, self.worker)

    def batch(self, items: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        """The answer: the items, and how long they are leased."""
        return {
            "step": self.step,
            "items": items,
            "lease_seconds": leases.LEASE_SECONDS,
            **extra,
        }

    def nothing(self, **extra: Any) -> dict[str, Any]:
        """The answer when there is nothing, or the step is off."""
        return {"step": self.step, "items": [], "lease_seconds": 0, **extra}

    def documents(
        self,
        candidates: Iterable[Any],
        build: Callable[[Any], dict[str, Any] | None],
        *,
        scoped: bool = True,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Documents a batch at a time: each candidate that is not leased
        and is in scope becomes an item by ``build`` (None skips it), up
        to the limit, and the batch is leased by document id. A candidate
        is a document id, or a tuple whose first element is one."""
        cap = self.limit if limit is None else limit
        items: list[dict[str, Any]] = []
        for c in candidates:
            doc_id = c[0] if isinstance(c, tuple) else c
            if len(items) >= cap or not self.free(doc_id):
                continue
            if scoped and not leases.in_scope(self.con, doc_id, self.scope):
                continue
            item = build(c)
            if item is not None:
                items.append(item)
        self.lease([i["doc_id"] for i in items])
        return self.batch(items)


@dataclass
class TakeIn:
    """What the door knows when a worker posts results."""

    con: Any
    step: str
    payload: dict[str, Any]
    results: list[dict[str, Any]]
    worker: str
    out: dict[str, Any] = field(default_factory=dict)

    def run(self, prefix: str | None = None) -> str:
        """The batch's run name: what the worker said, or one of the
        step's own stamped now."""
        return str(self.payload.get("run") or store.run_name(prefix or self.step))

    def release(self, items: list[int], step: str | None = None) -> None:
        leases.release(step or self.step, items)

    def each(
        self,
        apply: Callable[[int, dict[str, Any]], str | None],
        *,
        key: str = "doc_id",
        tried: Callable[[int, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Results a document at a time: released either way, an error
        counted against its item, a ``tried`` result recorded and skipped,
        and ``apply`` for the rest, one failure never stopping the others.
        ``apply`` may name what it did, and the names are counted."""
        actions: dict[str, int] = {}
        for r in self.results:
            item = int(r[key])
            self.release([item])
            if r.get("error"):
                self.out["errors"].append({key: item, "error": r["error"]})
                continue
            if tried is not None and r.get("tried"):
                tried(item, r)
                self.out["skipped"] += 1
                continue
            try:
                action = apply(item, r)
            except Exception as exc:  # noqa: BLE001 - one result must not stop the rest
                self.out["errors"].append(
                    {key: item, "error": f"{type(exc).__name__}: {exc}"}
                )
                continue
            if action is not None:
                actions[action] = actions.get(action, 0) + 1
            self.out["applied"] += 1
        return actions


@dataclass
class Pass:
    """What a worker's pass knows: the door it asks, and how it was told
    to run."""

    door: Any
    scope: str = "captures"
    limit: int = 10
    workers: int = 3
    session: int | None = None
    spend: bool = False
    log: Log | None = None
    # the steps that found their model down this pass (``wait_for_model``):
    # the nightly pass runs them again once the server is up
    waited: list[str] = field(default_factory=list)

    def fetch(self, step: str, **params: Any) -> dict[str, Any]:
        got: dict[str, Any] = self.door.get_json(
            f"/work/{step}", {"limit": self.limit, "scope": self.scope, **params}
        )
        return got

    def post(self, step: str, body: dict[str, Any]) -> dict[str, Any]:
        """Results to the door, with what the paid calls behind them used
        (``prax.ml.usage``, as ``spent``), which the door writes to the
        ledger.

        How a step's spending goes home, said once: a paid call records into
        ``prax.ml.usage`` (``ClaudeRuntime.create``, a keyed
        ``OpenAIRuntime.chat``, ``top_logprobs``) and this post carries it,
        which is the way for a new step. A result that carries its usage
        itself is charged by its own ``take_in``, and its call is made with
        ``record=False`` so it is charged once: an ``Extraction``'s
        (extract, promote), the Claude adjudicator's ``usage``, a reading's
        ``usage`` (parse). A post the door did not take keeps its spending
        for the next one (quality review 2026-11-11, findings 19 and 35)."""
        spent = usage.take()
        if spent:
            body = {**body, "spent": spent}
        try:
            got: dict[str, Any] = self.door.post_json(f"/work/{step}", body)
        except Exception:
            # the door did not take it (restarting, an error): the next
            # post carries the spending, so the ledger still sees it
            for model, tokens in spent.items():
                usage.record(model, tokens)
            raise
        return got

    def note(self, text: str, **extra: Any) -> None:
        """A line on the worker's session, where the Jobs view shows it."""
        if self.session:
            self.door.post_json(
                f"/work/session/{self.session}", {"note": text, **extra}
            )

    def say(self, text: str) -> None:
        say(self.log, text)


class Step:
    """One pass. ``run`` returns the line a worker's pass reports for the
    step, or None when there was nothing to do and nothing to say."""

    name: str = ""
    # whether a worker given --spend may run it with a paid model
    # (``paid_refusal``); a step that says nothing never spends
    spend_allowed: bool = False

    def hand_out(self, h: HandOut) -> dict[str, Any]:
        raise NotImplementedError

    def take_in(self, t: TakeIn) -> dict[str, Any]:
        raise NotImplementedError

    def run(self, p: Pass) -> str | None:
        raise NotImplementedError


# a worker's pass asks a batch step (``BatchStep``) for batch after batch
# for this long: one batch of ten a pass read 14,000 photos of a first
# crawl at some ten a minute (2026-10-26), and a preview is read in some
# 45 ms (2026-10-27)
BATCH_SECONDS = 90


def first_error(rep: dict[str, Any]) -> str:
    """The first error the door answered a post with, for the pass's line."""
    errors = rep.get("errors") or []
    if not errors:
        return ""
    e = errors[0]
    return f"; the first, doc {e.get('doc_id')}: {str(e.get('error'))[:160]}"


class BatchStep(Step):
    """A step a worker does itself, batch after batch for ``BATCH_SECONDS``
    a pass (the photos, places and faces of pictures): ``batch`` reads
    one fetched batch (the hand-out's whole answer is ``self.handed``)
    into the body it posts, with any counts of its own,
    and ``line`` says what the pass did from the counts, the door's
    ``applied``, ``errors`` and its ``actions``, and the first error. A
    batch nothing of which landed ends the pass's run of it: the next pass
    tries again."""

    handed: dict[str, Any]  # the hand-out's answer, set by ``batches``

    def batch(
        self, p: Pass, items: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], dict[str, int]]:
        raise NotImplementedError

    def line(self, tally: dict[str, int], first: str) -> str:
        raise NotImplementedError

    def batches(self, p: Pass) -> str | None:
        start = time.monotonic()
        tally: dict[str, int] = {"applied": 0, "errors": 0}
        first = ""
        while time.monotonic() - start < BATCH_SECONDS:
            self.handed = p.fetch(self.name)
            items = self.handed.get("items") or []
            if not items:
                break
            body, counted = self.batch(p, items)
            rep = p.post(self.name, body)
            tally["applied"] += int(rep.get("applied", 0))
            tally["errors"] += len(rep.get("errors") or [])
            for key, n in {**(rep.get("actions") or {}), **counted}.items():
                tally[key] = tally.get(key, 0) + int(n)
            first = first or first_error(rep)
            if tally["errors"] and not tally["applied"]:
                break
        if not any(tally.values()):
            return None
        return self.line(tally, first)


# a step whose model or data could not be had rests this long before it
# tries again, so a host that cannot fetch it does not try on every pass
REST_SECONDS = 3600.0
_resting: dict[str, float] = {}


def resting(step: str) -> bool:
    """Whether ``step`` is resting after its resource could not be had."""
    return time.monotonic() < _resting.get(step, 0.0)


def ready(step: str, load: Callable[[], Any]) -> str | None:
    """Load what ``step`` needs before anything is fetched: None when it is
    here, or the pass's line when it cannot be had (offline, a download
    cut short, a file that fails its checksum), after which the step
    rests ``REST_SECONDS``. A missing model is the step's trouble, not the
    pass's: the steps after it still run."""
    try:
        load()
    except Exception as exc:  # noqa: BLE001 - any failure to load rests the step
        _resting[step] = time.monotonic() + REST_SECONDS
        why = f"{type(exc).__name__}: {str(exc)[:160]}"
        return f"not run: {why}; tried again in an hour"
    _resting.pop(step, None)
    return None


def paid_refusal(
    step: str,
    spec: models.ModelSpec | None,
    spend: bool = False,
    *,
    spend_allowed: bool = False,
) -> str | None:
    """Why a worker will not run a step whose model costs money, or None
    when it may: a step that allows it (``Step.spend_allowed``: promote,
    adjudicate, a reading a person asked for) runs paid when the worker was
    given ``--spend``, the others never. Asked before anything is fetched:
    a batch fetched and not done sits leased for a quarter of an hour. Five
    steps wrote this with their own words until 2026-11-09 (structure
    review finding 21)."""
    if spec is None or not spec.paid or (spend_allowed and spend):
        return None
    hint = "; --spend runs it" if spend_allowed else ""
    return f"skipped: the {step} step is {spec.name} (paid){hint}"


def model_down(spec: models.ModelSpec | None) -> bool:
    """Whether the step's model says it cannot answer now
    (``models.ready``: a server that is not up, a key that is not set).
    A batch fetched for a server that was down was built, leased and
    given back on every pass: in the database-only days of 2026-10 that
    was some 9 s of the door's time each 20 s, for work nobody could do."""
    return spec is not None and not models.ready(spec).get("ok", True)


def wait_for_model(p: Pass, step: str, spec: models.ModelSpec | None) -> bool:
    """True when the step's model cannot answer now (``model_down``): the
    worker then fetches no batch, and leaves the step's name with the door
    instead (``GET /work/{step}?want=true``), the key that says which model
    its work waits for. The door wants the step if it has work, and the
    supervisor starts the server that model is on (``work.demand``, ``prax
    up``'s ``idle_minutes``). A door that cannot be reached is asked again
    next pass."""
    if not model_down(spec):
        return False
    p.waited.append(step)
    with contextlib.suppress(Exception):
        p.door.get_json(f"/work/{step}", {"limit": 1, "scope": p.scope, "want": "true"})
    return True


class ModelStep(Step):
    """A step whose worker asks a local model about each item and posts
    the answers with a run name: titles, summaries, sections, vocabulary.
    What differs is ``do`` and the line ``report`` makes of the reply."""

    def do(self, items: list[dict[str, Any]], runtime: Any, log: Log | None) -> Any:
        raise NotImplementedError

    def report(self, rep: dict[str, Any], results: list[dict[str, Any]]) -> str:
        raise NotImplementedError

    def available(self, spec: models.ModelSpec | None) -> bool:
        """Whether this worker can do the step: it has the step's model. A
        worker without one asks for nothing, rather than taking a batch and
        marking every document tried for want of a model it does not have
        (a worker without the host's prax.yaml did that, 2026-09-30)."""
        return spec is not None

    def run(self, p: Pass) -> str | None:
        spec = models.resolve(self.name)
        if not self.available(spec):
            return None  # the step is off on this worker: nothing to say
        refused = paid_refusal(
            self.name, spec, p.spend, spend_allowed=self.spend_allowed
        )
        if refused:
            return refused
        if wait_for_model(p, self.name, spec):
            return None
        batch = p.fetch(self.name)
        items = batch.get("items") or []
        if not items:
            return None
        p.note(f"{self.name}: {len(items)} items", total=len(items), done=0)
        runtime = models.runtime(spec) if spec else None
        results = self.do(items, runtime, p.log)
        rep = p.post(self.name, {"results": results, "run": store.run_name(self.name)})
        return self.report(rep, results)


_log = logging.getLogger("prax.worker")


def say(logger: Log | None, text: str) -> None:
    """A line of a worker's pass: to the caller's logger, or the worker's."""
    if logger:
        logger(text)
    else:
        _log.info(text)
