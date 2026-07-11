"""0029 phase b regression: a recorded sub-agent dispatch replays mode-2 clean.

This was a latent 0020 gap: live recordings contain runner-emitted
subagent.* events that a replay (stubbed dispatch tool, no runner) can
never re-emit — every dispatch session failed mode-2 diff until the
operational-event filter landed. Fake providers throughout; no network.
"""
from __future__ import annotations

import json
from collections import deque

from arc.bootstrap import paths_for
from arc.cli import main
from arc.cli.wiring import build_session
from arc.config import load as load_config
from arc.runtime.events import EventType
from arc.runtime.hooks import ContentBlock, LLMResponse
from arc.runtime.subagents.registry import SubAgentRegistry
from arc.subagent_api import SubAgentSpec
from arc.tools import build as build_tools


class ScriptedProvider:
    name = "fake"

    def __init__(self, responses):
        self._q = deque(responses)

    def chat(self, req):
        return self._q.popleft()


def _text(t):
    return LLMResponse(content=[ContentBlock(type="text", text=t)],
                       stop_reason="end_turn", input_tokens=5,
                       output_tokens=3, raw={})


def _tool_use(name, input_):
    return LLMResponse(
        content=[ContentBlock(type="tool_use", tool_use_id="tu_1",
                              tool_name=name, tool_input=input_)],
        stop_reason="tool_use", input_tokens=8, output_tokens=4, raw={},
    )


def test_recorded_dispatch_replays_mode_2(tmp_path, monkeypatch):
    home = tmp_path / "arc-home"
    monkeypatch.setenv("ARC_HOME", str(home))
    assert main(["bootstrap"]) == 0
    paths = paths_for(home)
    cfg = load_config(paths.config_file)

    # Child provider — one text turn per dispatch.
    monkeypatch.setattr("arc.providers.build",
                        lambda pcfg: ScriptedProvider([_text("child says hi")]))

    spec = SubAgentSpec(
        name="echo", description="echo", provider="anthropic",
        model="claude-haiku-4-5", system_prompt="say hi", tools=(),
        timeout_s=30.0, max_turns=2,
    )
    reg = SubAgentRegistry(builtins={"echo": spec}, entry_point_loader=lambda: [])
    reg.discover({})

    # Parent: calls the dispatch tool, then finishes.
    parent_provider = ScriptedProvider([
        _tool_use("subagent_echo", {"task": "say hi"}),
        _text("the child said hi"),
    ])
    built = build_session(
        cfg, paths,
        provider=parent_provider,
        tools=build_tools(cfg.tools),
        subagent_registry=reg,
        gate=None,
    )
    built.session.start()
    outcome = built.session.run_turn("ask the child to say hi")
    built.session.end()
    assert outcome.success, outcome.error

    sid = built.session_id
    events = [json.loads(ln) for ln in
              (paths.sessions_dir / sid / "events.jsonl")
              .read_text().splitlines() if ln.strip()]
    types = [e["type"] for e in events]
    # Preconditions: the recording really contains the operational events
    # that can't re-emit under replay, and a recorded child exists.
    assert EventType.SUBAGENT_DISPATCHED in types
    assert EventType.SUBAGENT_RETURNED in types
    returned = next(e for e in events
                    if e["type"] == EventType.SUBAGENT_RETURNED)
    child_sid = returned["payload"]["child_session_id"]
    child_dir = paths.sessions_dir / child_sid
    assert child_dir.is_dir()  # 0029 D8: child recorded
    child_meta = json.loads((child_dir / "meta.json").read_text())
    assert child_meta["dispatched_from"] == sid

    # Mode-2 replay of the PARENT: stubbed LLM + stubbed tools, then diff.
    rc = main(["replay", sid])
    assert rc == 0, "mode-2 replay of a dispatch session must diff clean"

    # The replayed session must NOT have re-dispatched: exactly one recorded
    # child exists (the replay stub returned the recorded tool output).
    children = [d for d in paths.sessions_dir.iterdir()
                if d.is_dir() and (d / "meta.json").is_file()
                and "dispatched_from" in json.loads((d / "meta.json").read_text())]
    assert len(children) == 1


def test_recorded_batch_replays_mode_2(tmp_path, monkeypatch):
    home = tmp_path / "arc-home"
    monkeypatch.setenv("ARC_HOME", str(home))
    assert main(["bootstrap"]) == 0
    paths = paths_for(home)
    cfg = load_config(paths.config_file)

    made = []

    def child_factory(pcfg):
        p = ScriptedProvider([_text(f"child {len(made)}")])
        made.append(p)
        return p

    monkeypatch.setattr("arc.providers.build", child_factory)

    spec = SubAgentSpec(
        name="echo", description="echo", provider="anthropic",
        model="claude-haiku-4-5", system_prompt="say hi", tools=(),
        timeout_s=30.0, max_turns=2,
    )
    reg = SubAgentRegistry(builtins={"echo": spec}, entry_point_loader=lambda: [])
    reg.discover({})

    parent_provider = ScriptedProvider([
        _tool_use("subagent_echo", {"tasks": ["chunk a", "chunk b", "chunk c"]}),
        _text("all three children reported"),
    ])
    built = build_session(
        cfg, paths,
        provider=parent_provider,
        tools=build_tools(cfg.tools),
        subagent_registry=reg,
        gate=None,
    )
    built.session.start()
    outcome = built.session.run_turn("fan out three chunks")
    built.session.end()
    assert outcome.success, outcome.error

    sid = built.session_id
    events = [json.loads(ln) for ln in
              (paths.sessions_dir / sid / "events.jsonl")
              .read_text().splitlines() if ln.strip()]
    types = [e["type"] for e in events]
    assert types.count(EventType.SUBAGENT_BATCH_STARTED) == 1
    assert types.count(EventType.SUBAGENT_BATCH_SETTLED) == 1
    assert types.count(EventType.SUBAGENT_DISPATCHED) == 3

    # The parent-visible tool result is the settled batch JSON.
    completed = [e for e in events if e["type"] == "tool.call.completed"]
    payload = json.loads(completed[0]["content"]["output"])
    assert payload["status"] == "settled"
    assert payload["n_ok"] == 3

    rc = main(["replay", sid])
    assert rc == 0, "mode-2 replay of a batch session must diff clean"
