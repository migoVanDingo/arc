"""0028 acceptance: in-TUI rewind × model swap across REAL providers.

Drives TUIApp end-to-end (real config, recorder, gemini provider), then
`/rewind 1 anthropic/<model>` + a follow-up prompt — the branch runs on
Anthropic seeded with a Gemini-recorded prefix that contains a tool call,
so the cross-provider history translation (0010/0019) is exercised at a
non-tip branch point.

Requires GEMINI_API_KEY and ANTHROPIC_API_KEY; auto-skips otherwise.
"""
from __future__ import annotations

import io
import json
import os
from collections import deque
from pathlib import Path

import pytest
from rich.console import Console

ANTHROPIC_MODEL = "claude-haiku-4-5"


def _load_dotenv() -> None:
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()

pytestmark = pytest.mark.skipif(
    not (os.environ.get("GEMINI_API_KEY") and os.environ.get("ANTHROPIC_API_KEY")),
    reason="GEMINI_API_KEY and ANTHROPIC_API_KEY both required",
)


def test_rewind_swap_gemini_to_anthropic_keeps_tool_call_prefix(tmp_path, monkeypatch):
    from arc.bootstrap import paths_for
    from arc.cli import main
    from arc.cli.wiring import build_session
    from arc.config import load
    from arc.providers import build as build_provider
    from arc.tools import build as build_tools
    from arc.tui.app import TUIApp

    home = tmp_path / "arc-home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("ARC_HOME", str(home))
    assert main(["bootstrap"]) == 0
    cfg_text = (home / "config.yml").read_text()
    cfg_text = cfg_text.replace('workspace: "."', f'workspace: "{workspace}"')
    (home / "config.yml").write_text(cfg_text)

    paths = paths_for(home)
    cfg = load(paths.config_file)
    built = build_session(
        cfg, paths,
        provider=build_provider(cfg.provider),
        tools=build_tools(cfg.tools),
        subagent_registry=None,
        gate=None,
    )

    out = io.StringIO()
    console = Console(file=out, force_terminal=False, width=120, color_system=None)
    queue = deque([
        "Use bash to run exactly `echo arc-0028-marker` and tell me what it printed.",
        "This branch takes a different path — ignore the marker for now.",
        f"/rewind 1 anthropic/{ANTHROPIC_MODEL}",
        "What exact marker did the echo command print earlier? "
        "Reply with just the marker string.",
    ])

    def prompt_fn(prefix: str) -> str:
        if not queue:
            raise EOFError
        return queue.popleft()

    app = TUIApp(config=cfg, session=built.session, home_display=str(home),
                 prompt_fn=prompt_fn, console=console, paths=paths)
    app.run()

    metas = {}
    for d in paths.sessions_dir.iterdir():
        if (d / "meta.json").is_file():
            metas[d.name] = json.loads((d / "meta.json").read_text())
    child_sid, child = next(
        (sid, m) for sid, m in metas.items() if "provider_override" in m)

    assert child["branched_at_turn"] == 1
    assert child["provider_override"] == {
        "name": "anthropic", "model": ANTHROPIC_MODEL}

    events = [json.loads(ln) for ln in
              (paths.sessions_dir / child_sid / "events.jsonl")
              .read_text().splitlines() if ln.strip()]
    swapped = [e for e in events if e["type"] == "provider.swapped"]
    assert swapped and swapped[0]["payload"]["from_provider"] == "gemini"

    # The Anthropic branch answered from the Gemini-recorded tool result —
    # proof the translated prefix (tool call + result) survived the swap.
    responses = [e for e in events if e["type"] == "llm.call.completed"]
    final_text = json.dumps(responses[-1].get("content", {}))
    assert "arc-0028-marker" in final_text

    snapshot = (paths.sessions_dir / child_sid / "config.snapshot.yml").read_text()
    assert "anthropic" in snapshot and ANTHROPIC_MODEL in snapshot
