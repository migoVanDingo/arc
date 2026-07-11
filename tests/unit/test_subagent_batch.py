"""0029: dispatch_many scatter-gather + guard reservation + child recording.

Same mocked-provider harness as test_subagent_runner.py; batch-specific
properties: index-ordered joins, partial settlement, atomic quota clamp,
batch events, cooperative cancellation, stagger, and recorded children
with session.dispatched lineage.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from arc.config import (
    BootstrapConfig,
    Config,
    PluginsConfig,
    ProviderConfig,
    RetryConfig,
    RuntimeConfig,
    SubAgentDispatchConfig,
    ToolsConfig,
    TUIConfig,
)
from arc.runtime.bus import EventBus, HookRegistry
from arc.runtime.events import EventType, RuntimeEvent
from arc.runtime.hooks import ContentBlock, LLMRequest, LLMResponse
from arc.runtime.subagents.guards import DispatchGuard
from arc.runtime.subagents.registry import SubAgentRegistry
from arc.runtime.subagents.runner import SubAgentRunner
from arc.subagent_api import SubAgentSpec
from arc.tools.base import ToolRegistry


def _parent_config() -> Config:
    return Config(
        runtime=RuntimeConfig(
            workspace=".",
            max_iterations=50, max_tool_calls_per_turn=30,
            show_thinking=False, log_level="info",
            system_prompt="parent prompt",
            iteration_cap_message="wrap up",
            tool_call_cap_message="wrap up",
            cycle_detection_threshold=3,
            cycle_detected_message="cycle",
        ),
        provider=ProviderConfig(
            name="fake", model="fake-1", api_key_env="X", base_url=None,
            timeout_seconds=10.0,
            retry=RetryConfig(max_attempts=1, backoff_base_seconds=0.01,
                              backoff_max_seconds=0.05),
            params={},
        ),
        tools=ToolsConfig(enabled=[], config={}),
        plugins=PluginsConfig(
            failure_threshold=3, exception_message_max_chars=500, enabled=[],
        ),
        tui=TUIConfig(
            enabled=False, theme="default", inline_mode=True,
            spinner_style="dots", prompt_prefix="❯ ",
            show_token_counts=False, show_event_count=False,
            show_thinking=False, tool_output_max_lines=30,
            toolbar_enabled=False, input_history_enabled=False,
        ),
        bootstrap=BootstrapConfig(create_workspace_dir=False,
                                  write_example_session=False),
        source_path=Path("/tmp/fake.yml"),
    )


class EchoProvider:
    """Stateless per-child provider: answers `done:<chunk marker>` derived
    from the task text, so index→output mapping needs no shared state."""
    name = "fake"

    def __init__(self, delay_s: float = 0.0):
        self._delay = delay_s
        self.first_call_at: float | None = None

    def chat(self, req: LLMRequest) -> LLMResponse:
        if self.first_call_at is None:
            self.first_call_at = time.monotonic()
        if self._delay:
            time.sleep(self._delay)
        task_text = ""
        for m in reversed(req.messages):
            if m.role == "user":
                task_text = str(m.content)
                break
        marker = re.search(r"chunk-\d+", task_text)
        return LLMResponse(
            content=[ContentBlock(
                type="text",
                text=f"done:{marker.group(0) if marker else task_text[:20]}")],
            stop_reason="end_turn", input_tokens=5, output_tokens=3, raw={},
        )


class FailingProvider:
    name = "fake"

    def chat(self, req: LLMRequest) -> LLMResponse:
        raise ValueError("child exploded")  # logical (non-transient) error


def _spec(**over) -> SubAgentSpec:
    kw = dict(
        name="echo", description="d", provider="anthropic",
        model="claude-haiku-4-5", system_prompt="say hello", tools=(),
        timeout_s=30.0, max_turns=2,
    )
    kw.update(over)
    return SubAgentSpec(**kw)


def _runner(spec, monkeypatch, *, provider_factory=None, sessions_dir=None,
            dispatch_cfg=None):
    reg = SubAgentRegistry(builtins={spec.name: spec},
                           entry_point_loader=lambda: [])
    reg.discover({})
    parent_reg = HookRegistry(failure_threshold=3,
                              exception_message_max_chars=500)
    parent_bus = EventBus(parent_reg)
    captured: list[RuntimeEvent] = []

    class _Capture:
        name = "_capture"
        def on_event(self, ctx, event):
            captured.append(event)

    parent_reg.register(_Capture(), hooks_order={"on_event": 200})

    factory = provider_factory or (lambda cfg: EchoProvider())
    monkeypatch.setattr("arc.providers.build", factory)

    runner = SubAgentRunner(
        registry=reg, parent_bus=parent_bus, parent_tools=ToolRegistry(),
        parent_config=_parent_config(), arc_home=Path("/tmp"),
        sessions_dir=sessions_dir,
        dispatch_config=dispatch_cfg or SubAgentDispatchConfig(
            stagger_ms=0, record_children=sessions_dir is not None),
    )
    return runner, captured


# ── dispatch_many basics ──────────────────────────────────────────────────


def test_batch_results_are_index_ordered(monkeypatch):
    spec = _spec()
    runner, captured = _runner(spec, monkeypatch)
    tasks = [f"work on chunk-{i}" for i in range(5)]

    batch = runner.dispatch_many("echo", tasks, parent_session_id="p1")

    assert batch.granted == 5 and batch.n_clamped == 0
    assert [r.status for r in batch.results] == ["ok"] * 5
    assert [r.output for r in batch.results] == [
        f"done:chunk-{i}" for i in range(5)]  # index order, not completion

    types = [e.type for e in captured]
    assert types.count(EventType.SUBAGENT_BATCH_STARTED) == 1
    assert types.count(EventType.SUBAGENT_BATCH_SETTLED) == 1
    assert types.count(EventType.SUBAGENT_DISPATCHED) == 5

    started = next(e for e in captured if e.type == EventType.SUBAGENT_BATCH_STARTED)
    settled = next(e for e in captured if e.type == EventType.SUBAGENT_BATCH_SETTLED)
    assert started.payload["n_tasks"] == 5
    assert settled.payload["n_ok"] == 5
    assert settled.payload["batch_id"] == started.payload["batch_id"]

    dispatched = [e for e in captured if e.type == EventType.SUBAGENT_DISPATCHED]
    assert sorted(e.payload["batch_index"] for e in dispatched) == list(range(5))
    assert all(e.payload["batch_id"] == started.payload["batch_id"]
               for e in dispatched)


def test_batch_partial_failure_settles(monkeypatch):
    spec = _spec(max_consecutive_failures=99, max_dispatches_per_session=99)
    calls = {"n": 0}
    lock = threading.Lock()

    def factory(cfg):
        with lock:
            calls["n"] += 1
            # every 3rd child explodes
            return FailingProvider() if calls["n"] % 3 == 0 else EchoProvider()

    runner, captured = _runner(spec, monkeypatch, provider_factory=factory)
    batch = runner.dispatch_many(
        "echo", [f"chunk-{i}" for i in range(6)], parent_session_id="p1")

    counts = batch.counts()
    assert counts["n_ok"] == 4 and counts["n_error"] == 2
    assert len(batch.results) == 6  # join always settles with every index
    settled = next(e for e in captured if e.type == EventType.SUBAGENT_BATCH_SETTLED)
    assert settled.payload["n_error"] == 2


def test_batch_quota_clamp(monkeypatch):
    spec = _spec(max_dispatches_per_session=2)
    runner, captured = _runner(spec, monkeypatch)

    batch = runner.dispatch_many(
        "echo", [f"chunk-{i}" for i in range(5)], parent_session_id="p1")

    assert batch.granted == 2 and batch.n_clamped == 3
    assert [r.status for r in batch.results[:2]] == ["ok", "ok"]
    for r in batch.results[2:]:
        assert r.status == "cancelled"
        assert "clamped" in (r.error_message or "")
    started = next(e for e in captured if e.type == EventType.SUBAGENT_BATCH_STARTED)
    assert started.payload["n_clamped"] == 3

    # payload JSON carries the clamp for the model
    payload = json.loads(batch.to_tool_result())
    assert payload["n_clamped"] == 3 and payload["n_ok"] == 2
    assert [row["index"] for row in payload["results"]] == list(range(5))


def test_batch_total_denial(monkeypatch):
    spec = _spec(max_dispatches_per_session=1)
    runner, captured = _runner(spec, monkeypatch)
    runner.dispatch("echo", "chunk-0", parent_session_id="p1")  # burn quota

    batch = runner.dispatch_many("echo", ["chunk-1"], parent_session_id="p1")
    assert batch.granted == 0
    assert "quota exceeded" in (batch.denied_reason or "")
    types = [e.type for e in captured]
    assert EventType.SUBAGENT_QUOTA_EXCEEDED in types
    assert EventType.SUBAGENT_BATCH_STARTED not in types  # nothing ran


def test_batch_deadline_cancels_cooperatively(monkeypatch):
    spec = _spec()
    runner, captured = _runner(
        spec, monkeypatch,
        provider_factory=lambda cfg: EchoProvider(delay_s=0.4),
        dispatch_cfg=SubAgentDispatchConfig(
            max_parallel=1, stagger_ms=0, batch_timeout_s=0.1,
            record_children=False),
    )
    batch = runner.dispatch_many(
        "echo", ["chunk-0", "chunk-1"], parent_session_id="p1")

    # Cooperative semantics (design 0029 D4): chunk 0 was mid-flight at the
    # deadline and a single-iteration child completes before its next
    # pause_check — its work is kept ("ok"). Chunk 1 never started: cancelled.
    assert [r.status for r in batch.results] == ["ok", "cancelled"]
    assert "deadline" in (batch.results[1].error_message or "")
    settled = next(e for e in captured if e.type == EventType.SUBAGENT_BATCH_SETTLED)
    assert settled.payload["n_cancelled"] == 1
    assert settled.payload["n_ok"] == 1


def test_batch_stagger_desyncs_first_wave(monkeypatch):
    spec = _spec()
    providers: list[EchoProvider] = []
    lock = threading.Lock()

    def factory(cfg):
        p = EchoProvider()
        with lock:
            providers.append(p)
        return p

    runner, _ = _runner(
        spec, monkeypatch, provider_factory=factory,
        dispatch_cfg=SubAgentDispatchConfig(
            max_parallel=2, stagger_ms=120, record_children=False),
    )
    batch = runner.dispatch_many(
        "echo", ["chunk-0", "chunk-1"], parent_session_id="p1")

    assert [r.status for r in batch.results] == ["ok", "ok"]
    starts = sorted(p.first_call_at for p in providers)
    assert starts[1] - starts[0] >= 0.08  # second worker staggered


def test_batch_recursion_tripwire(monkeypatch):
    from arc.runtime.subagents.errors import SubAgentRecursionError
    from arc.runtime.subagents.tripwire import subagent_scope

    spec = _spec()
    runner, _ = _runner(spec, monkeypatch)
    with subagent_scope():
        with pytest.raises(SubAgentRecursionError):
            runner.dispatch_many("echo", ["chunk-0"], parent_session_id="p1")


# ── guard reservation ─────────────────────────────────────────────────────


def test_reserve_clamps_and_denies():
    g = DispatchGuard()
    r1 = g.reserve("s", 3, max_dispatches=5, max_consecutive_failures=3)
    assert r1.granted == 3
    r2 = g.reserve("s", 3, max_dispatches=5, max_consecutive_failures=3)
    assert r2.granted == 2  # clamped to remaining
    r3 = g.reserve("s", 1, max_dispatches=5, max_consecutive_failures=3)
    assert r3.granted == 0
    assert "quota exceeded" in (r3.denied_reason or "")
    assert r3.fired_event_type is not None  # first denial fires the event
    r4 = g.reserve("s", 1, max_dispatches=5, max_consecutive_failures=3)
    assert r4.fired_event_type is None  # subsequent denials silent


def test_reserve_denies_on_tripped_circuit():
    g = DispatchGuard()
    for _ in range(3):
        g.record_outcome("s", status="error", max_consecutive_failures=3)
    r = g.reserve("s", 2, max_dispatches=10, max_consecutive_failures=3)
    assert r.granted == 0
    assert "circuit tripped" in (r.denied_reason or "")


def test_reserve_never_oversubscribes_under_concurrency():
    g = DispatchGuard()
    cap = 10
    granted: list[int] = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        for _ in range(5):
            r = g.reserve("s", 1, max_dispatches=cap, max_consecutive_failures=3)
            granted.append(r.granted)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(granted) == cap  # exactly cap slots handed out, never more
    assert g.dispatches_used("s") == cap


# ── child recording (D8) ──────────────────────────────────────────────────


def test_single_dispatch_records_child_session(tmp_path, monkeypatch):
    spec = _spec()
    runner, _ = _runner(spec, monkeypatch, sessions_dir=tmp_path)

    result = runner.dispatch("echo", "work on chunk-7",
                             parent_session_id="SES_PARENT",
                             parent_turn_id="TRN_1")
    assert result.status == "ok"

    child_dir = tmp_path / result.child_session_id
    assert child_dir.is_dir()
    events = [json.loads(ln) for ln in
              (child_dir / "events.jsonl").read_text().splitlines() if ln.strip()]
    dispatched = [e for e in events if e["type"] == EventType.SESSION_DISPATCHED]
    assert len(dispatched) == 1
    assert dispatched[0]["payload"]["parent_session_id"] == "SES_PARENT"
    assert dispatched[0]["payload"]["spec_name"] == "echo"

    meta = json.loads((child_dir / "meta.json").read_text())
    assert meta["dispatched_from"] == "SES_PARENT"
    assert meta["spec_name"] == "echo"
    assert meta["ended_at"] is not None  # child finalized

    # the snapshot must be a LOADABLE config describing the child
    from arc.config import load as load_config
    child_cfg = load_config(child_dir / "config.snapshot.yml")
    assert child_cfg.provider.name == "anthropic"
    assert child_cfg.provider.model == "claude-haiku-4-5"
    assert child_cfg.runtime.system_prompt.startswith("say hello")


def test_batch_children_record_lineage(tmp_path, monkeypatch):
    spec = _spec()
    runner, captured = _runner(
        spec, monkeypatch, sessions_dir=tmp_path,
        dispatch_cfg=SubAgentDispatchConfig(stagger_ms=0, record_children=True))

    batch = runner.dispatch_many(
        "echo", ["chunk-0", "chunk-1"], parent_session_id="SES_PARENT")

    for i, r in enumerate(batch.results):
        meta = json.loads((tmp_path / r.child_session_id / "meta.json").read_text())
        assert meta["dispatched_from"] == "SES_PARENT"
        assert meta["batch_id"] == batch.batch_id
        assert meta["batch_index"] == i


def test_record_children_false_records_nothing(tmp_path, monkeypatch):
    spec = _spec()
    runner, _ = _runner(
        spec, monkeypatch, sessions_dir=tmp_path,
        dispatch_cfg=SubAgentDispatchConfig(stagger_ms=0, record_children=False))

    result = runner.dispatch("echo", "chunk-0", parent_session_id="p1")
    assert result.status == "ok"
    assert not (tmp_path / result.child_session_id).exists()


# ── timeline integration ──────────────────────────────────────────────────


def test_timeline_scan_derives_dispatch_edges(tmp_path, monkeypatch):
    from arc.timeline.scan import scan_forest

    spec = _spec()
    runner, _ = _runner(spec, monkeypatch, sessions_dir=tmp_path)
    result = runner.dispatch("echo", "chunk-0",
                             parent_session_id="SES_PARENT", parent_turn_id="TRN_1")

    forest = scan_forest(tmp_path)
    child = next(n for n in forest.nodes if n.sid == result.child_session_id)
    assert child.dispatched_from == "SES_PARENT"
    assert child.is_subagent
    assert child.spec_name == "echo"
    edges = [e for e in forest.edges if e.kind == "dispatch"]
    assert len(edges) == 1
    assert edges[0].child_sid == result.child_session_id
