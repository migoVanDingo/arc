"""0029 phase b: operational sub-agent events are filtered from replay diff.

Live recordings contain runner-emitted subagent.* events from inside the
subagent_* tool execution. Replay stubs that tool — the runner never runs —
so those events can't re-emit. Without the filter, ANY recorded dispatch
session fails mode-2 verification (latent 0020 gap).
"""
from __future__ import annotations

import json
from pathlib import Path

from arc.replay.diff import diff_event_logs, is_operational_event


def _evt(t, payload=None, content=None):
    return {
        "event_id": f"EVT_{t}", "session_id": "SES_X", "turn_id": "TRN_X",
        "scope": "main", "parent_event_id": None,
        "ts": "2026-07-09T00:00:00", "ts_monotonic_ns": 0,
        "type": t, "stage": "test", "severity": "info", "duration_ms": None,
        "payload": payload or {}, "content": content or {}, "schema_version": 1,
    }


def _write(path: Path, events: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return path


_PARENT_FLOW = [
    _evt("session.started"),
    _evt("turn.started", {"n": 1}),
    _evt("tool.call.started", {"tool_name": "subagent_echo"}),
    _evt("tool.call.completed", {"tool_name": "subagent_echo"},
         {"output": '{"status":"ok"}'}),
    _evt("turn.ended", {"n": 1}),
    _evt("session.ended"),
]

_OPERATIONAL = [
    _evt("subagent.dispatched", {"spec_name": "echo"}),
    _evt("subagent.progress", {"message": "calling bash"}),
    _evt("subagent.returned", {"status": "ok"}),
    _evt("subagent.batch.started", {"n_tasks": 3}),
    _evt("subagent.batch.settled", {"n_ok": 3}),
    _evt("session.dispatched", {"parent_session_id": "SES_P"}),
]


def test_live_log_with_subagent_events_matches_replayed_without(tmp_path):
    # Live log: operational events interleaved inside the tool call window.
    live = _PARENT_FLOW[:3] + _OPERATIONAL + _PARENT_FLOW[3:]
    replayed = list(_PARENT_FLOW)  # replay stub → none of them re-emit

    result = diff_event_logs(
        _write(tmp_path / "a.jsonl", live),
        _write(tmp_path / "b.jsonl", replayed),
    )
    assert result.matched, result.unified_diff
    assert result.n_events_a == result.n_events_b == len(_PARENT_FLOW)


def test_filter_does_not_mask_real_divergence(tmp_path):
    live = _PARENT_FLOW[:3] + _OPERATIONAL + _PARENT_FLOW[3:]
    replayed = [dict(e) for e in _PARENT_FLOW]
    replayed[3] = _evt("tool.call.completed", {"tool_name": "subagent_echo"},
                       {"output": '{"status":"DIFFERENT"}'})

    result = diff_event_logs(
        _write(tmp_path / "a.jsonl", live),
        _write(tmp_path / "b.jsonl", replayed),
    )
    assert not result.matched
    assert result.first_divergence_index == 3  # the tool result, post-filter


def test_is_operational_event_catalog():
    for e in _OPERATIONAL:
        assert is_operational_event(e), e["type"]
    for e in _PARENT_FLOW:
        assert not is_operational_event(e), e["type"]
    # future subagent.* types ride the prefix rule automatically
    assert is_operational_event(_evt("subagent.quota_exceeded"))
    assert is_operational_event(_evt("subagent.circuit_tripped"))
    assert is_operational_event(_evt("subagent.retry_attempted"))
    # replay disables tool merges, so live registration events never re-emit
    assert is_operational_event(_evt("plugin.tools_registered"))
    # session.branched is REAL lineage the replayed session re-emits — not filtered
    assert not is_operational_event(_evt("session.branched"))
