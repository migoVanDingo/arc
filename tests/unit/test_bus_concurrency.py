"""0029 phase a: the event bus under concurrent emission.

Parallel sub-agent dispatch bridges child progress onto the parent's bus
from worker threads. These tests pin the two properties that makes safe:
the recorder's events.jsonl stays valid line-per-event JSONL, and the
registry's failure/quarantine bookkeeping doesn't lose updates.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

from arc.plugins.jsonl_recorder import JSONLRecorder
from arc.runtime.bus import EventBus, HookRegistry
from arc.runtime.events import RuntimeEvent


def _bus(threshold: int = 3) -> tuple[EventBus, HookRegistry]:
    registry = HookRegistry(failure_threshold=threshold,
                            exception_message_max_chars=500)
    return EventBus(registry), registry


def _session_ctx() -> SimpleNamespace:
    return SimpleNamespace(
        started_at="2026-07-09T00:00:00Z", provider_name="fake",
        provider_model="fake-1", workspace=".",
    )


def _hammer(bus: EventBus, n_threads: int, per_thread: int) -> None:
    barrier = threading.Barrier(n_threads)

    def worker(tid: int) -> None:
        barrier.wait()
        for i in range(per_thread):
            bus.emit(RuntimeEvent(
                type="test.hammer",
                stage="test",
                payload={"tid": tid, "i": i},
            ))

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def test_concurrent_emit_produces_valid_jsonl(tmp_path):
    bus, registry = _bus()
    recorder = JSONLRecorder(sessions_dir=tmp_path, session_id="SES_HAMMER")
    registry.register(recorder, hooks_order={
        "on_event": 100, "on_session_start": 100, "on_session_end": 100})
    recorder.on_session_start(_session_ctx())

    n_threads, per_thread = 8, 200
    _hammer(bus, n_threads, per_thread)

    lines = (tmp_path / "SES_HAMMER" / "events.jsonl").read_text().splitlines()
    events = [json.loads(ln) for ln in lines if ln.strip()]  # every line parses
    assert len(events) == n_threads * per_thread
    # No lost or torn writes: every (tid, i) pair present exactly once.
    seen = {(e["payload"]["tid"], e["payload"]["i"]) for e in events}
    assert len(seen) == n_threads * per_thread


def test_quarantine_counters_exact_under_concurrency(tmp_path):
    threshold = 3
    bus, registry = _bus(threshold=threshold)

    calls = []

    class ExplodingObserver:
        name = "exploder"

        def on_event(self, ctx, event):
            calls.append(1)
            raise RuntimeError("boom")

    registry.register(ExplodingObserver(), hooks_order={"on_event": 100})

    _hammer(bus, n_threads=8, per_thread=25)

    # Disabled after exactly `threshold` failures — no lost counter updates
    # letting extra calls through, no premature disable.
    assert "exploder" in registry._disabled
    assert registry._failures["exploder"] == threshold
    assert len(calls) == threshold


def test_emit_reentrancy_from_failing_non_observer_hook(tmp_path):
    # A failing before_tool_call re-emits plugin.hook.failed through the same
    # bus. With worker threads emitting concurrently, that nested emit must
    # not deadlock (RLock) and must land in the recorder.
    bus, registry = _bus()
    recorder = JSONLRecorder(sessions_dir=tmp_path, session_id="SES_REENTER")
    registry.register(recorder, hooks_order={
        "on_event": 100, "on_session_start": 100, "on_session_end": 100})
    recorder.on_session_start(_session_ctx())

    class BadPolicy:
        name = "bad-policy"

        def before_tool_call(self, ctx, call):
            raise RuntimeError("policy boom")

    registry.register(BadPolicy(), hooks_order={"before_tool_call": 10})

    done = threading.Event()

    def emitter():
        while not done.is_set():
            bus.emit(RuntimeEvent(type="test.bg", stage="test", payload={}))

    t = threading.Thread(target=emitter)
    t.start()
    try:
        for _ in range(5):
            registry.fire("before_tool_call",
                          SimpleNamespace(tool_call_id="t", name="x"), ctx=None)
    finally:
        done.set()
        t.join()

    lines = (tmp_path / "SES_REENTER" / "events.jsonl").read_text().splitlines()
    events = [json.loads(ln) for ln in lines if ln.strip()]
    failed = [e for e in events if e["type"] == "plugin.hook.failed"]
    assert len(failed) == 3  # threshold; then bad-policy is quarantined
