"""SubAgentRunner — sync dispatch of a child AgentSession.

One runner per parent session. Owns the per-spec DispatchGuard state.
Each dispatch:
  1. Checks the tripwire (recursion prohibition layer 2)
  2. Asks the guard whether to allow this attempt
  3. Builds a child Config + AgentSession (real, full)
  4. Runs the child in a watchdog thread with timeout
  5. Retries transient errors per spec.max_transient_retries
  6. Collects metrics from the child's bus
  7. Updates the guard with the outcome
  8. Emits subagent.* events on the PARENT's bus
  9. Returns a SubAgentResult

The child has its own bus, its own session dir, its own everything.
Cross-bus event propagation is forbidden — telemetry that needs both
queries each events.jsonl separately.
"""
from __future__ import annotations

import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arc.config import (
    Config,
    ProviderConfig,
    RuntimeConfig,
    SubAgentDispatchConfig,
)
from arc.runtime.bus import EventBus, HookRegistry
from arc.runtime.events import EventType, RuntimeEvent, Severity
from arc.runtime.hooks import Cancelled
from arc.runtime.ids import new_batch_id, new_session_id
from arc.runtime.scope import scoped
from arc.runtime.subagents.errors import (
    SubAgentError,
)
from arc.runtime.subagents.guards import DispatchGuard, classify_error
from arc.runtime.subagents.registry import SubAgentRegistry
from arc.runtime.subagents.result import BatchResult, SubAgentResult
from arc.runtime.subagents.spec import SubAgentSpec
from arc.runtime.subagents.tripwire import inside_subagent, subagent_scope
from arc.tools.base import ToolRegistry

# Default API key env vars per provider — used when spec doesn't override.
_DEFAULT_API_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ollama": "OLLAMA_API_KEY",
    "llama_cpp": "LLAMA_CPP_API_KEY",
    "openai": "OPENAI_API_KEY",
}


# Backoff schedule for transient-error retries (seconds).
# Three slots so we can retry up to spec.max_transient_retries (default 2).
_BACKOFF_SCHEDULE = (0.5, 2.0, 8.0)


# H1: sub-agent child sessions get a hard-denylist guard built from the parent's
# guard config — the parent's blocklist (rm -rf, dd, mkfs, the docker block, …)
# applies inside sub-agents too. Deliberately NOT propagated to the child:
#   - escalation patterns (curl/wget): they'd prompt the parent's interactive
#     gate from the child's dispatch thread (hang/corrupt the TUI), and the
#     container sub-agent legitimately needs curl for health checks.
#   - safety_gate: its confirm-or-deny model can't run headless (a NoOp gate
#     would auto-deny the `>` redirect the sub-agent uses to write Dockerfiles).
#   - delegate_only_tools: that rule is parent-only (inside_subagent()-gated).
# So the child guard = blocklist only, empty escalation, NoOp gate. Hard denies
# are enforced; curl / file writes / cos tools stay available.


@dataclass
class _BatchContext:
    """Shared state for one dispatch_many fan-out (0029).

    Lives for the duration of the batch; each chunk's _dispatch_once
    registers its cancel flag here so batch-level cancellation (deadline,
    cost budget, Ctrl+C via the global cancel registry) reaches running
    children.
    """
    batch_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cancel_reason: str = "batch cancelled"
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _chunk_flags: set = field(default_factory=set)
    _cost_usd: float = 0.0

    def register_chunk_flag(self, flag: threading.Event) -> None:
        with self._lock:
            self._chunk_flags.add(flag)
        if self.cancel_event.is_set():
            flag.set()

    def unregister_chunk_flag(self, flag: threading.Event) -> None:
        with self._lock:
            self._chunk_flags.discard(flag)

    def cancel(self, reason: str) -> None:
        """Idempotent: first reason wins (it's the one reported)."""
        with self._lock:
            if not self.cancel_event.is_set():
                self.cancel_reason = reason
            flags = list(self._chunk_flags)
        self.cancel_event.set()
        for f in flags:
            f.set()

    def add_cost(self, cost_usd: float) -> float:
        with self._lock:
            self._cost_usd += cost_usd
            return self._cost_usd

    @property
    def cost_usd(self) -> float:
        with self._lock:
            return self._cost_usd


class SubAgentRunner:
    """One per parent session. Owns guard state."""

    def __init__(
        self,
        *,
        registry: SubAgentRegistry,
        parent_bus: EventBus,
        parent_tools: ToolRegistry,
        parent_config: Config,
        arc_home: Path,
        sessions_dir: Path | None,
        dispatch_config: SubAgentDispatchConfig | None = None,
    ) -> None:
        self._registry = registry
        self._parent_bus = parent_bus
        self._parent_tools = parent_tools
        self._parent_config = parent_config
        self._arc_home = arc_home
        # Real ARC_HOME/sessions dir when the parent has a recorder (child
        # sessions record beside it); None disables child recording.
        self._sessions_dir = sessions_dir
        self._dispatch_cfg = dispatch_config or SubAgentDispatchConfig()
        self._guard = DispatchGuard()

    @property
    def guard(self) -> DispatchGuard:
        """Exposed for tests + future telemetry."""
        return self._guard

    # ── Public dispatch ────────────────────────────────────────────────────

    def dispatch(
        self,
        spec_name: str,
        task: str,
        *,
        context_bundle: str | None = None,
        parent_session_id: str,
        parent_turn_id: str | None = None,
        count_against_quota: bool = True,
    ) -> SubAgentResult:
        """Run one sub-agent dispatch end-to-end.

        Sync — blocks until the child finishes or times out. The result is
        a SubAgentResult; callers in the tool-adapter path convert error
        statuses to ToolError so the parent agent can recover.
        """
        from arc.runtime.subagents.errors import SubAgentRecursionError

        if inside_subagent():
            # Tripwire — recursion prohibition layer 2.
            raise SubAgentRecursionError(
                f"sub-agent {spec_name!r} attempted to dispatch from inside another sub-agent"
            )

        spec = self._registry.get(spec_name)

        # ── Guard pre-check ─────────────────────────────────────────────
        if count_against_quota:
            outcome = self._guard.try_acquire(
                spec_name,
                max_dispatches=spec.max_dispatches_per_session,
                max_consecutive_failures=spec.max_consecutive_failures,
            )
            if not outcome.allowed:
                if outcome.fired_event_type:
                    self._parent_bus.emit(RuntimeEvent(
                        type=outcome.fired_event_type,  # already canonical event string
                        stage="SubAgentRunner",
                        severity=Severity.WARN,
                        payload={
                            "spec_name": spec_name,
                            "cap": spec.max_dispatches_per_session,
                            "denied_task_chars": len(task),
                        },
                    ))
                # Denial surfaces as an error result. The tool adapter
                # converts to ToolError.
                return SubAgentResult(
                    status="error",
                    output="",
                    error_message=outcome.reason,
                    child_session_id="",
                    cost_usd=0.0,
                    turns=0,
                    tool_calls=0,
                    wallclock_s=0.0,
                )
            self._guard.record_attempt(spec_name)

        return self._dispatch_with_retries(
            spec=spec,
            task=task,
            context_bundle=context_bundle,
            parent_session_id=parent_session_id,
            parent_turn_id=parent_turn_id,
        )

    # ── Batch dispatch (0029) ──────────────────────────────────────────────

    def dispatch_many(
        self,
        spec_name: str,
        tasks: list[str],
        *,
        context_bundle: str | None = None,
        parent_session_id: str,
        parent_turn_id: str | None = None,
    ) -> BatchResult:
        """Scatter-gather fan-out: run `tasks` chunks on a bounded pool.

        Always settles — the BatchResult is index-ordered with per-chunk
        status; partial failure is data, never an exception. Quota is
        reserved atomically upfront (oversized batches clamp); budgets and
        cancellation are cooperative (see design 0029 D4).
        """
        from arc.runtime.subagents import cancel as _cancel
        from arc.runtime.subagents.errors import SubAgentRecursionError

        if inside_subagent():
            raise SubAgentRecursionError(
                f"sub-agent {spec_name!r} attempted a batch dispatch from "
                f"inside another sub-agent"
            )

        spec = self._registry.get(spec_name)
        cfg = self._dispatch_cfg
        wall_start = time.monotonic()
        batch_id = new_batch_id()
        n_tasks = len(tasks)

        reservation = self._guard.reserve(
            spec_name, n_tasks,
            max_dispatches=spec.max_dispatches_per_session,
            max_consecutive_failures=spec.max_consecutive_failures,
        )
        if reservation.fired_event_type:
            self._parent_bus.emit(RuntimeEvent(
                type=reservation.fired_event_type,
                stage="SubAgentRunner",
                severity=Severity.WARN,
                payload={
                    "spec_name": spec_name,
                    "cap": spec.max_dispatches_per_session,
                    "denied_task_chars": sum(len(t) for t in tasks),
                },
            ))
        granted = reservation.granted
        if granted == 0:
            return BatchResult(
                batch_id=batch_id, results=[], n_tasks=n_tasks, granted=0,
                denied_reason=reservation.denied_reason,
                total_cost_usd=0.0, wallclock_s=time.monotonic() - wall_start,
            )

        max_workers = max(1, min(cfg.max_parallel, granted))
        self._parent_bus.emit(RuntimeEvent(
            type=EventType.SUBAGENT_BATCH_STARTED,
            stage="SubAgentRunner",
            payload={
                "spec_name": spec_name,
                "batch_id": batch_id,
                "n_tasks": n_tasks,
                "n_clamped": n_tasks - granted,
                "max_parallel": max_workers,
                "parent_turn": parent_turn_id,
            },
        ))

        batch = _BatchContext(batch_id=batch_id)
        # Register the batch cancel event in the global cancel registry so
        # Ctrl+C stage 1 stops queued chunks too, not only in-flight ones
        # (in-flight chunk flags are individually registered as always).
        _cancel.register(batch.cancel_event)

        stagger_s = max(0, cfg.stagger_ms) / 1000.0

        def _cancelled_result(reason: str) -> SubAgentResult:
            return SubAgentResult(
                status="cancelled", output="", error_message=reason,
                child_session_id="", cost_usd=0.0, turns=0, tool_calls=0,
                wallclock_s=0.0,
            )

        def _worker(index: int, task: str) -> SubAgentResult:
            # De-sync the first wave's request phases (thundering herd).
            if index < max_workers and stagger_s:
                time.sleep(index * stagger_s)
            if batch.cancel_event.is_set():
                return _cancelled_result(batch.cancel_reason)
            if cfg.batch_max_cost_usd > 0 and batch.cost_usd >= cfg.batch_max_cost_usd:
                # Chunk-start check only; up to max_parallel in-flight chunks
                # can overshoot (documented bound, design 0029 D4).
                return _cancelled_result(
                    f"batch cost budget reached "
                    f"(${batch.cost_usd:.4f} >= ${cfg.batch_max_cost_usd:.4f})"
                )
            result = self._dispatch_with_retries(
                spec=spec, task=task, context_bundle=context_bundle,
                parent_session_id=parent_session_id,
                parent_turn_id=parent_turn_id,
                batch_ctx=batch, batch_index=index,
            )
            batch.add_cost(result.cost_usd)
            return result

        def _safe_worker(index: int, task: str) -> SubAgentResult:
            # The join must always settle: a bug in a worker becomes an
            # error result, never a lost future.
            try:
                return _worker(index, task)
            except Exception as exc:  # noqa: BLE001
                return SubAgentResult(
                    status="error", output="",
                    error_message=f"{type(exc).__name__}: {exc}",
                    child_session_id="", cost_usd=0.0, turns=0,
                    tool_calls=0, wallclock_s=0.0,
                )

        deadline_timer: threading.Timer | None = None
        if cfg.batch_timeout_s > 0:
            deadline_timer = threading.Timer(
                cfg.batch_timeout_s,
                lambda: batch.cancel(
                    f"batch deadline reached ({cfg.batch_timeout_s:.0f}s)"),
            )
            deadline_timer.daemon = True
            deadline_timer.start()

        results: list[SubAgentResult] = [
            _cancelled_result(
                f"clamped: quota allowed {granted} of {n_tasks} chunks")
            for _ in range(n_tasks)
        ]
        try:
            with ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix=f"arc-batch-{spec_name}",
            ) as pool:
                futures = {}
                for i, task in enumerate(tasks[:granted]):
                    # Fresh context copy per chunk: propagates session/turn/
                    # scope AND parent_event_id onto the worker thread so
                    # per-child events parent to the subagent_* tool call
                    # exactly as in serial dispatch. (A Context can only be
                    # entered by one thread at a time — hence per-chunk.)
                    ctx = contextvars.copy_context()
                    futures[pool.submit(ctx.run, _safe_worker, i, task)] = i
                for fut, i in futures.items():
                    results[i] = fut.result()
        finally:
            if deadline_timer is not None:
                deadline_timer.cancel()
            _cancel.unregister(batch.cancel_event)

        wallclock = time.monotonic() - wall_start
        batch_result = BatchResult(
            batch_id=batch_id, results=results, n_tasks=n_tasks,
            granted=granted, denied_reason=None,
            total_cost_usd=batch.cost_usd, wallclock_s=wallclock,
        )
        counts = batch_result.counts()
        self._parent_bus.emit(RuntimeEvent(
            type=EventType.SUBAGENT_BATCH_SETTLED,
            stage="SubAgentRunner",
            payload={
                "spec_name": spec_name,
                "batch_id": batch_id,
                **counts,
                "n_clamped": batch_result.n_clamped,
                "wallclock_s": wallclock,
                "total_cost_usd": batch.cost_usd,
            },
        ))
        return batch_result

    def _dispatch_with_retries(
        self,
        *,
        spec: SubAgentSpec,
        task: str,
        context_bundle: str | None,
        parent_session_id: str,
        parent_turn_id: str | None,
        batch_ctx: _BatchContext | None = None,
        batch_index: int | None = None,
    ) -> SubAgentResult:
        """The transient-retry loop + guard outcome bookkeeping around
        _dispatch_once. Quota must already be acquired/reserved by the
        caller — this never touches the dispatch counter."""
        spec_name = spec.name

        # ── Transient-retry loop ────────────────────────────────────────
        retries_attempted = 0
        last_error: BaseException | None = None
        for attempt in range(spec.max_transient_retries + 1):
            try:
                result = self._dispatch_once(
                    spec=spec,
                    task=task,
                    context_bundle=context_bundle,
                    parent_session_id=parent_session_id,
                    parent_turn_id=parent_turn_id,
                    retries_so_far=retries_attempted,
                    batch_ctx=batch_ctx,
                    batch_index=batch_index,
                )
                # Update guard based on outcome status. Don't re-trip if
                # already tripped.
                tripped = self._guard.record_outcome(
                    spec_name,
                    status=result.status,
                    max_consecutive_failures=spec.max_consecutive_failures,
                )
                if tripped:
                    self._parent_bus.emit(RuntimeEvent(
                        type=EventType.SUBAGENT_CIRCUIT_TRIPPED,
                        stage="SubAgentRunner",
                        severity=Severity.WARN,
                        payload={
                            "spec_name": spec_name,
                            "consecutive_failures": self._guard.consecutive_failures(spec_name),
                            "triggering_child_session_id": result.child_session_id,
                        },
                    ))
                return result
            except _TransientError as te:
                last_error = te.original
                retries_attempted += 1
                if attempt >= spec.max_transient_retries:
                    break
                backoff = _BACKOFF_SCHEDULE[min(attempt, len(_BACKOFF_SCHEDULE) - 1)]
                self._parent_bus.emit(RuntimeEvent(
                    type=EventType.SUBAGENT_RETRY_ATTEMPTED,
                    stage="SubAgentRunner",
                    severity=Severity.WARN,
                    payload={
                        "spec_name": spec_name,
                        "attempt": attempt + 1,
                        "error_class": type(te.original).__name__,
                        "backoff_s": backoff,
                    },
                ))
                time.sleep(backoff)

        # All transient retries exhausted.
        msg = f"{type(last_error).__name__}: {last_error}" if last_error else "transient error"
        result = SubAgentResult(
            status="error",
            output="",
            error_message=msg,
            child_session_id="",
            cost_usd=0.0,
            turns=0,
            tool_calls=0,
            wallclock_s=0.0,
            retries_attempted=retries_attempted,
        )
        tripped = self._guard.record_outcome(
            spec_name,
            status="error",
            max_consecutive_failures=spec.max_consecutive_failures,
        )
        if tripped:
            self._parent_bus.emit(RuntimeEvent(
                type=EventType.SUBAGENT_CIRCUIT_TRIPPED,
                stage="SubAgentRunner",
                severity=Severity.WARN,
                payload={
                    "spec_name": spec_name,
                    "consecutive_failures": self._guard.consecutive_failures(spec_name),
                    "triggering_child_session_id": "",
                },
            ))
        return result

    # ── Internal: one attempt ──────────────────────────────────────────────

    def _dispatch_once(
        self,
        *,
        spec: SubAgentSpec,
        task: str,
        context_bundle: str | None,
        parent_session_id: str,
        parent_turn_id: str | None,
        retries_so_far: int,
        batch_ctx: _BatchContext | None = None,
        batch_index: int | None = None,
    ) -> SubAgentResult:
        """One dispatch attempt. Raises _TransientError for retryable failures.

        Logical failures (timeout, tool error, malformed model output) are
        returned as SubAgentResult(error/timeout/cancelled).
        """
        child_session_id = new_session_id()
        wall_start = time.monotonic()
        # Batch labels ride every parent-side event for this chunk (0029).
        batch_fields: dict[str, Any] = {}
        if batch_ctx is not None:
            batch_fields = {"batch_id": batch_ctx.batch_id,
                            "batch_index": batch_index}

        # Resolve the child's tool list from the spec's allowlist intersected
        # with the parent's registry. Missing tools are a hard error.
        child_tools = self._build_child_tool_registry(spec)

        # Build the child config.
        child_config = self._build_child_config(spec)

        # Emit subagent.dispatched on parent's bus BEFORE building child
        # infrastructure so the event chain is clean.
        self._parent_bus.emit(RuntimeEvent(
            type=EventType.SUBAGENT_DISPATCHED,
            stage="SubAgentRunner",
            payload={
                "spec_name": spec.name,
                "provider": spec.provider,
                "model": spec.model,
                "child_session_id": child_session_id,
                "parent_turn": parent_turn_id,
                "task_chars": len(task),
                "retry_attempt": retries_so_far,
                **batch_fields,
            },
        ))

        # Build the child's provider. Late import to avoid circular at
        # module load time.
        from arc.providers import build as build_provider
        try:
            child_provider = build_provider(child_config.provider)
        except Exception as exc:
            reason = classify_error(exc)
            if reason:
                raise _TransientError(exc) from exc
            # Logical failure — surface immediately.
            self._parent_bus.emit(RuntimeEvent(
                type=EventType.SUBAGENT_ABORTED,
                stage="SubAgentRunner",
                severity=Severity.ERROR,
                payload={
                    "spec_name": spec.name,
                    "child_session_id": child_session_id,
                    "reason": "provider_error",
                    "turns": 0,
                    "wallclock_s": time.monotonic() - wall_start,
                },
                content={"error_message": f"{type(exc).__name__}: {exc}"},
            ))
            return SubAgentResult(
                status="error",
                output="",
                error_message=f"{type(exc).__name__}: {exc}",
                child_session_id=child_session_id,
                cost_usd=0.0,
                turns=0,
                tool_calls=0,
                wallclock_s=time.monotonic() - wall_start,
                retries_attempted=retries_so_far,
            )

        # Construct a fresh registry + bus for the child. CRITICAL: this is
        # NOT the parent's bus — events are isolated.
        child_registry = HookRegistry(
            failure_threshold=child_config.plugins.failure_threshold,
            exception_message_max_chars=child_config.plugins.exception_message_max_chars,
        )
        child_bus = EventBus(child_registry)

        # Watchdog cancellation flag — set by the timer when timeout expires.
        # The child's pause_check observer (registered below) checks it
        # between turns and raises Cancelled.
        cancel_flag = threading.Event()
        timeout_flag = threading.Event()  # distinguishes timeout vs. external cancel

        # Single observer that handles pause_check (cancellation), on_event
        # (metrics collection), AND bridges interesting child events back to
        # the PARENT's bus as SUBAGENT_PROGRESS events. The bridging gives
        # the TUI + log_writer visibility into what the child is doing in
        # real time without breaking context isolation — the parent's LLM
        # still only sees the dispatched/returned pair as a single tool call.
        parent_bus_ref = self._parent_bus
        spec_name_ref = spec.name
        child_sid_ref = child_session_id
        batch_fields_ref = batch_fields

        class _ChildObserver:
            name = "_subagent_runner_observer"

            def __init__(self, metrics_collector):
                self._metrics = metrics_collector

            def pause_check(self, ctx) -> None:
                if cancel_flag.is_set():
                    raise Cancelled()

            def on_event(self, ctx, event: RuntimeEvent) -> None:
                self._metrics.on_event(ctx, event)
                _bridge_progress(event, parent_bus_ref, spec_name_ref,
                                 child_sid_ref, batch_fields_ref)

        # Lazy-load PricingTable so cost lookup on subagent.returned shows
        # real numbers instead of a 0.0 placeholder. Failures (no network,
        # no cache) leave cost at 0.0 — same as max_cost's behavior.
        pricing_table = None
        try:
            from arc.bootstrap import paths_for
            from arc.tui.pricing import PricingTable
            cache_path = paths_for(self._arc_home).home / "pricing_cache.json"
            pricing_table = PricingTable(cache_path=cache_path)
        except Exception:
            pricing_table = None

        metrics = _ChildMetricsObserver(
            provider=spec.provider,
            model=spec.model,
            pricing_table=pricing_table,
        )
        child_registry.register(
            _ChildObserver(metrics),
            hooks_order={"pause_check": 1, "on_event": 100},
        )

        # H1: police the child's tools with a hard-denylist guard (see the
        # module comment on why blocklist-only).
        child_guard = self._child_policy_guard()
        if child_guard is not None:
            child_registry.register(child_guard, hooks_order={"before_tool_call": 10})

        # 0029 D8: children record their own top-level session dirs, built
        # through the same plugin-builder path as real sessions. Disabled
        # when the parent has no recorder (sessions_dir unknown) or via
        # subagent_dispatch.record_children: false.
        recording = (self._dispatch_cfg.record_children
                     and self._sessions_dir is not None)
        if recording:
            self._register_child_recording_plugins(
                child_registry, child_bus, child_config, child_session_id)

        # Build the child AgentSession.
        from arc.runtime.loop import AgentSession
        child_session = AgentSession(
            config=child_config,
            provider=child_provider,
            tools=child_tools,
            registry=child_registry,
            bus=child_bus,
            session_id=child_session_id,
        )

        lineage: dict[str, Any] = {
            "dispatched_from": parent_session_id,
            "dispatch_turn": parent_turn_id,
            "spec_name": spec.name,
        }
        if batch_ctx is not None:
            lineage["batch_id"] = batch_ctx.batch_id
            lineage["batch_index"] = batch_index

        # Watchdog timer — fires once after timeout_s.
        def _watchdog():
            timeout_flag.set()
            cancel_flag.set()

        timer = threading.Timer(spec.timeout_s, _watchdog)
        timer.daemon = True
        timer.start()

        full_task = task if not context_bundle else f"{context_bundle}\n\n{task}"

        outcome_status = "ok"
        error_message: str | None = None
        final_text = ""
        child_started = False
        child_ended = False
        # Expose this dispatch's cancel_flag so a SIGINT (Ctrl+C) can trip it —
        # the child observes it at its next iteration boundary. See cancel.py.
        from arc.runtime.subagents import cancel as _cancel
        _cancel.register(cancel_flag)
        if batch_ctx is not None:
            # Batch-level cancellation (deadline / Ctrl+C on queued chunks)
            # reaches this chunk through its own flag.
            batch_ctx.register_chunk_flag(cancel_flag)
        try:
            with subagent_scope(), scoped(f"subagent:{spec.name}"):
                child_session.start()
                child_started = True
                if recording:
                    # Lineage: event first (the durable record), meta stamp
                    # second (the scanner fast-path). Eager so a hard kill
                    # mid-dispatch still leaves an attributable child.
                    child_bus.emit(RuntimeEvent(
                        type=EventType.SESSION_DISPATCHED,
                        stage="SubAgentRunner",
                        payload={
                            "parent_session_id": parent_session_id,
                            "parent_turn": parent_turn_id,
                            "spec_name": spec.name,
                            **batch_fields,
                        },
                        session_id=child_session_id,
                    ))
                    self._stamp_child_meta(child_session_id, lineage)
                turn_outcome = child_session.run_turn(full_task)
                final_text = turn_outcome.final_response
                if turn_outcome.error == "cancelled" and timeout_flag.is_set():
                    outcome_status = "timeout"
                    error_message = f"sub-agent timed out after {spec.timeout_s:.0f}s"
                elif turn_outcome.error == "cancelled":
                    outcome_status = "cancelled"
                    error_message = "sub-agent cancelled"
                elif not turn_outcome.success:
                    outcome_status = "error"
                    error_message = turn_outcome.error or "sub-agent reported failure"
                child_session.end()
                child_ended = True
        except Exception as exc:
            reason = classify_error(exc)
            if reason:
                timer.cancel()
                raise _TransientError(exc) from exc
            outcome_status = "error"
            error_message = f"{type(exc).__name__}: {exc}"
        finally:
            timer.cancel()
            _cancel.unregister(cancel_flag)
            if batch_ctx is not None:
                batch_ctx.unregister_chunk_flag(cancel_flag)
            # A recorded child must always finalize (meta ended_at, index
            # line) even when the turn raised — and the recorder rewrites
            # meta at end, so the lineage stamp is re-applied after.
            if child_started and not child_ended:
                try:
                    with subagent_scope(), scoped(f"subagent:{spec.name}"):
                        child_session.end()
                except Exception:
                    pass
            if recording and child_started:
                self._stamp_child_meta(child_session_id, lineage)

        wallclock = time.monotonic() - wall_start

        # Emit subagent.returned or subagent.aborted on parent's bus.
        if outcome_status == "ok":
            self._parent_bus.emit(RuntimeEvent(
                type=EventType.SUBAGENT_RETURNED,
                stage="SubAgentRunner",
                payload={
                    "spec_name": spec.name,
                    "child_session_id": child_session_id,
                    "status": "ok",
                    "cost_usd": metrics.cost_usd,
                    "turns": metrics.turns,
                    "tool_calls": metrics.tool_calls,
                    "wallclock_s": wallclock,
                    "output_chars": len(final_text),
                    **batch_fields,
                },
            ))
        else:
            self._parent_bus.emit(RuntimeEvent(
                type=EventType.SUBAGENT_ABORTED,
                stage="SubAgentRunner",
                severity=Severity.WARN,
                payload={
                    "spec_name": spec.name,
                    "child_session_id": child_session_id,
                    "reason": outcome_status,
                    "turns": metrics.turns,
                    "wallclock_s": wallclock,
                    **batch_fields,
                },
                content={"error_message": error_message},
            ))

        return SubAgentResult(
            status=outcome_status,  # type: ignore[arg-type]
            output=final_text,
            error_message=error_message,
            child_session_id=child_session_id,
            cost_usd=metrics.cost_usd,
            turns=metrics.turns,
            tool_calls=metrics.tool_calls,
            wallclock_s=wallclock,
            retries_attempted=retries_so_far,
        )

    # ── Child recording (0029 D8) ──────────────────────────────────────────

    def _register_child_recording_plugins(
        self, child_registry: HookRegistry, child_bus: EventBus,
        child_config: Config, child_session_id: str,
    ) -> None:
        """Give the child a recorder (+ log_writer when the parent has one)
        via the same build_plugins path top-level sessions use, so hook
        priorities and quarantine semantics stay identical."""
        from arc.config import PluginEntry, PluginsConfig
        from arc.plugins import PluginBuildContext
        from arc.plugins import build as build_plugins

        entries = [PluginEntry(
            name="jsonl-recorder", enabled=True, config={},
            hooks_order={"on_session_start": 10, "on_event": 100,
                         "on_session_end": 10},
        )]
        parent_log_writer = next(
            (e for e in self._parent_config.plugins.enabled
             if e.name == "log-writer" and e.enabled), None)
        if parent_log_writer is not None:
            entries.append(PluginEntry(
                name="log-writer", enabled=True,
                config=dict(parent_log_writer.config),
                hooks_order=dict(parent_log_writer.hooks_order) or
                            {"on_session_start": 20, "on_event": 110,
                             "on_session_end": 20},
            ))

        built = build_plugins(
            PluginsConfig(
                failure_threshold=child_config.plugins.failure_threshold,
                exception_message_max_chars=child_config.plugins.exception_message_max_chars,
                enabled=entries,
            ),
            PluginBuildContext(
                sessions_dir=self._sessions_dir,
                session_id=child_session_id,
                config_snapshot_yaml=_child_snapshot_yaml(child_config),
                user_gate=None,
                bus=child_bus,
            ),
        )
        for b in built:
            child_registry.register(b.instance, hooks_order=b.hooks_order)

    def _stamp_child_meta(self, child_session_id: str, lineage: dict) -> None:
        from arc.cli.wiring import stamp_session_meta
        try:
            stamp_session_meta(self._sessions_dir, child_session_id, lineage)
        except Exception:
            pass  # lineage meta is a fast-path; the event is the record

    # ── Child policy / config / tool construction ──────────────────────────

    def _child_policy_guard(self):
        """A hard-denylist guard for the child, built from the parent's guard
        config. blocklist only — no escalation, no gate, no delegate rule.
        Returns None if the parent has no guard blocklist configured."""
        guard_cfg: dict = {}
        for entry in self._parent_config.plugins.enabled:
            if entry.name == "guard" and entry.enabled:
                guard_cfg = entry.config or {}
                break
        if not guard_cfg.get("blocklist_patterns"):
            return None
        from arc.plugins.guard import GuardPlugin
        from arc.user_gate import NoOpGate
        return GuardPlugin(
            allowlist_tools=list(guard_cfg.get("allowlist_tools", [])),
            blocklist_patterns=list(guard_cfg.get("blocklist_patterns", [])),
            escalation_required_patterns=[],   # no interactive prompts from the child thread
            delegate_only_tools={},            # delegate rule is parent-only
            user_gate=NoOpGate(verbose=False),
        )

    def _build_child_tool_registry(self, spec: SubAgentSpec) -> ToolRegistry:
        """Intersect spec.tools with the parent's registry. Missing = error."""
        child = ToolRegistry()
        for name in spec.tools:
            try:
                tool = self._parent_tools.get(name)
            except KeyError as exc:
                raise SubAgentError(
                    f"sub-agent {spec.name!r} declares tool {name!r} but it is "
                    f"not available in the parent's registry"
                ) from exc
            child.register(tool)
        return child

    def _build_child_config(self, spec: SubAgentSpec) -> Config:
        """Construct a child Config by swapping fields off the parent's."""
        parent = self._parent_config

        # Provider — pin to spec's provider/model. Inherit retry/timeout
        # from parent (reasonable defaults; spec can override env/url).
        # spec.params is merged INTO parent's provider params (spec wins on
        # key collision) so sub-agents can supply provider-specific config
        # like vertex_gemini's project_id + region.
        api_key_env = spec.api_key_env or _DEFAULT_API_KEY_ENV.get(spec.provider, "")
        merged_params = {**dict(parent.provider.params), **dict(spec.params)}
        child_provider = ProviderConfig(
            name=spec.provider,
            model=spec.model,
            api_key_env=api_key_env,
            base_url=spec.base_url,
            timeout_seconds=parent.provider.timeout_seconds,
            retry=parent.provider.retry,
            params=merged_params,
        )

        # Runtime — override system prompt + cap iterations to spec.max_turns.
        sys_prompt = spec.system_prompt
        if spec.expected_output:
            sys_prompt = (
                f"{sys_prompt}\n\n"
                f"Your final message MUST follow this output shape: {spec.expected_output}"
            )

        child_runtime = RuntimeConfig(
            workspace=parent.runtime.workspace,
            max_iterations=min(parent.runtime.max_iterations, spec.max_turns),
            max_tool_calls_per_turn=parent.runtime.max_tool_calls_per_turn,
            show_thinking=False,
            log_level=parent.runtime.log_level,
            system_prompt=sys_prompt,
            iteration_cap_message=parent.runtime.iteration_cap_message,
            tool_call_cap_message=parent.runtime.tool_call_cap_message,
            cycle_detection_threshold=parent.runtime.cycle_detection_threshold,
            cycle_detected_message=parent.runtime.cycle_detected_message,
        )

        # Plugins — empty for v0.1. Child runs with no recorder/log_writer.
        # Future: spec can opt in via a `plugins:` field.
        from arc.config import PluginsConfig
        child_plugins = PluginsConfig(
            failure_threshold=parent.plugins.failure_threshold,
            exception_message_max_chars=parent.plugins.exception_message_max_chars,
            enabled=[],
        )

        # Keep tui/bootstrap as the parent's; child won't render.
        return Config(
            runtime=child_runtime,
            provider=child_provider,
            tools=parent.tools,
            plugins=child_plugins,
            tui=parent.tui,
            bootstrap=parent.bootstrap,
            source_path=parent.source_path,
        )


# ── Internal helpers ───────────────────────────────────────────────────────


class _TransientError(Exception):
    """Wraps an underlying transient exception so the retry loop can catch it."""
    def __init__(self, original: BaseException) -> None:
        self.original = original
        super().__init__(repr(original))


def _child_snapshot_yaml(child_config: Config) -> str:
    """Serialize the child's EFFECTIVE config as a loadable config.yml.

    Replay reconstructs a session from its snapshot — a recorded child must
    replay on the config it actually ran with (spec-pinned provider/model,
    allowlisted tools), not the parent's file. Mirrors every key the
    `_parse_*` functions in arc/config.py require.
    """
    import yaml

    c = child_config
    data = {
        "runtime": {
            "workspace": c.runtime.workspace,
            "max_iterations": c.runtime.max_iterations,
            "max_tool_calls_per_turn": c.runtime.max_tool_calls_per_turn,
            "show_thinking": c.runtime.show_thinking,
            "log_level": c.runtime.log_level,
            "system_prompt": c.runtime.system_prompt,
            "iteration_cap_message": c.runtime.iteration_cap_message,
            "tool_call_cap_message": c.runtime.tool_call_cap_message,
            "cycle_detection_threshold": c.runtime.cycle_detection_threshold,
            "cycle_detected_message": c.runtime.cycle_detected_message,
        },
        "provider": {
            "name": c.provider.name,
            "model": c.provider.model,
            "api_key_env": c.provider.api_key_env,
            "base_url": c.provider.base_url,
            "timeout_seconds": c.provider.timeout_seconds,
            "retry": {
                "max_attempts": c.provider.retry.max_attempts,
                "backoff_base_seconds": c.provider.retry.backoff_base_seconds,
                "backoff_max_seconds": c.provider.retry.backoff_max_seconds,
            },
            "params": dict(c.provider.params),
        },
        "tools": {
            "enabled": list(c.tools.enabled),
            "config": {k: dict(v) for k, v in c.tools.config.items()},
        },
        "plugins": {
            "failure_threshold": c.plugins.failure_threshold,
            "exception_message_max_chars": c.plugins.exception_message_max_chars,
            "enabled": [
                {"name": e.name, "enabled": e.enabled,
                 "config": dict(e.config), "hooks_order": dict(e.hooks_order)}
                for e in c.plugins.enabled
            ],
        },
        "tui": {
            "enabled": c.tui.enabled,
            "theme": c.tui.theme,
            "inline_mode": c.tui.inline_mode,
            "spinner_style": c.tui.spinner_style,
            "prompt_prefix": c.tui.prompt_prefix,
            "show_token_counts": c.tui.show_token_counts,
            "show_event_count": c.tui.show_event_count,
        },
        "bootstrap": {
            "create_workspace_dir": c.bootstrap.create_workspace_dir,
            "write_example_session": c.bootstrap.write_example_session,
        },
    }
    header = "# arc sub-agent child session — effective config snapshot (0029)\n"
    return header + yaml.safe_dump(data, sort_keys=False)


def _bridge_progress(
    event: RuntimeEvent,
    parent_bus: EventBus,
    spec_name: str,
    child_session_id: str,
    batch_fields: dict | None = None,
) -> None:
    """Forward a SUMMARY of certain child events to the parent's bus as
    SUBAGENT_PROGRESS. Lets the parent's TUI + log_writer show the user
    what the sub-agent is actually doing during dispatch.

    Only forwards events the user would want to see (tool starts/ends,
    LLM calls). Filters out internal events (hook fires, plugin
    discovery, etc.) that would just clutter the UI.

    Bus emission is sync — happens on the dispatch thread. Receivers on
    the parent's bus (TUI status spinner, log_writer) see it immediately.
    """
    t = event.type
    extra: dict[str, Any] = {}
    if t == EventType.TOOL_CALL_STARTED:
        tool_name = event.payload.get("tool_name", "?")
        message = f"calling {tool_name}"
        extra = {"tool_name": tool_name, "tool_input": (event.content or {}).get("input", {})}
    elif t == EventType.TOOL_CALL_COMPLETED:
        tool_name = event.payload.get("tool_name", "?")
        message = f"{tool_name} done"
        extra = {"tool_name": tool_name}
    elif t == EventType.TOOL_CALL_FAILED:
        tool_name = event.payload.get("tool_name", "?")
        err = event.payload.get("error_message", "")
        message = f"{tool_name} failed: {err[:80]}"
        extra = {"tool_name": tool_name, "error": err}
    elif t == EventType.LLM_CALL_STARTED:
        model = event.payload.get("model", "?")
        message = f"calling {model}"
    elif t == EventType.LLM_CALL_COMPLETED:
        in_t = event.payload.get("input_tokens", 0) or 0
        out_t = event.payload.get("output_tokens", 0) or 0
        message = f"LLM done ({in_t}→{out_t} tokens)"
    elif t == EventType.LLM_CALL_FAILED:
        err = event.payload.get("exception_message", "")
        message = f"LLM failed: {err[:80]}"
        extra = {"error": err}
    elif t == EventType.TURN_STARTED:
        message = "turn started"
    else:
        return

    parent_bus.emit(RuntimeEvent(
        type=EventType.SUBAGENT_PROGRESS,
        stage="SubAgentRunner",
        payload={
            "spec_name": spec_name,
            "child_session_id": child_session_id,
            "message": message,
            "child_event_type": t,
            **(batch_fields or {}),
            **extra,
        },
    ))


class _ChildMetricsObserver:
    """Subscribes to the child's bus + on_event hook; sums tokens/cost/turns.

    Cost is computed on-the-fly using PricingTable so `subagent.returned`
    events carry real numbers, not placeholders. Looks up the rate per
    (provider, model) once and caches it. Misses (unknown model in the
    pricing table) leave cost as 0.0 — same behavior as max_cost plugin.
    """

    def __init__(
        self,
        *,
        provider: str = "",
        model: str = "",
        pricing_table=None,
    ) -> None:
        self.turns = 0
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cost_usd = 0.0
        self._provider = provider
        self._model = model
        self._pricing = pricing_table
        self._rates_cache: dict | None = None
        self._rate_lookup_attempted = False

    def _lookup_rates(self) -> dict | None:
        """Resolve per-token rates lazily; cache result (incl. None for misses)."""
        if self._rate_lookup_attempted:
            return self._rates_cache
        self._rate_lookup_attempted = True
        if self._pricing is None or not self._provider or not self._model:
            return None
        try:
            self._rates_cache = self._pricing.lookup_for(
                provider=self._provider, model=self._model,
            )
        except Exception:
            self._rates_cache = None
        return self._rates_cache

    def on_bus_event(self, event: RuntimeEvent) -> None:
        """Bus subscription — catches every emitted event on the child's bus."""
        t = event.type
        if t == EventType.TURN_ENDED:
            self.turns += 1
        elif t == EventType.TOOL_CALL_COMPLETED:
            self.tool_calls += 1
        elif t == EventType.LLM_CALL_COMPLETED:
            in_t = int(event.payload.get("input_tokens", 0) or 0)
            out_t = int(event.payload.get("output_tokens", 0) or 0)
            self.input_tokens += in_t
            self.output_tokens += out_t
            rates = self._lookup_rates()
            if rates:
                self.cost_usd += (
                    in_t * float(rates.get("input_cost_per_token", 0.0))
                    + out_t * float(rates.get("output_cost_per_token", 0.0))
                )

    def on_event(self, ctx, event: RuntimeEvent) -> None:
        """Hook contract — same as on_bus_event but signature matches OnEvent protocol."""
        self.on_bus_event(event)
