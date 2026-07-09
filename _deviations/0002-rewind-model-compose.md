# Deviations — 0028 rewind × model swap

Running log of where the implementation departs from
`_design/0028-rewind-model-compose.md`, with rationale. For review.

**Build status:** all 3 phases implemented in one pass. 835 unit tests pass
(was 822; +12 new in `test_tui_rewind.py`, +1 in `test_timeline_render.py`;
the 0026 `/model` tests pass unchanged). ruff-clean on the diff (the two
remaining B007s in `app.py` predate this change).
New cross-provider integration test (`tests/integration/test_tui_time_travel.py`)
passes live: gemini→anthropic rewind-swap at turn 1 with a bash tool call in
the kept prefix — the Anthropic branch answers from the Gemini-recorded tool
result. End-to-end smoke of the motivating scenario (research → PoC on model
A → `/rewind 1` + `/model` → PoC on model B, tabs + timeline badge) verified
against a scratch ARC_HOME. Deviations D1–D3 below.

## D1 — Prompt prefix shows the staged **model**, not the provider

**Plan:** `⑂1 ⑇gemini ❯` (provider name in the prefix example).

**Built:** `⑂1 ⑇gemini-2.5-pro ❯` — the model name.

**Why:** the common same-provider case (`/model claude-opus-4-8` while on
anthropic) would render `⑇anthropic`, which tells you nothing about what you
staged. The model string disambiguates in both cases. The toolbar segment
shows the full `⑇ provider/model` as designed.

## D2 — Sugar accepts a bare model, not only `provider/model`

**Plan:** `/rewind N <provider>/<model>` and `/retry <provider>/<model>`.

**Built:** both also accept a bare `<model>` (same-provider swap), because
they share `/model`'s resolution helper (`_resolve_model_arg`). A superset
of the designed surface; matching `/model`'s grammar everywhere is less to
remember.

## D3 — 0026's cross-provider integration matrix turned out not to exist

**Plan (0028 phase c):** "cross-provider integration test — fold into the
0026 matrix."

**Found:** 0026's design doc promised a gemini↔anthropic `/model` matrix,
but no such integration test was ever built — nothing under
`tests/integration/` exercised `/model` at all. So there was no matrix to
extend; `test_tui_time_travel.py` is new and covers the strictest single
case (non-tip branch point, tool call + result in the translated prefix,
both real APIs, auto-skip without both keys). The reverse direction
(anthropic→gemini) and thinking-block prefixes remain untested at the
integration level — same gap 0026 shipped with, now at least documented.

## Notes (not deviations)

- The pre-existing `/model` unit tests pass **unchanged** — staging is
  behavior-identical one prompt later, which was the design's intent
  ("behavior parity with today's `/model`, one prompt later").
- Pre-existing failures on this machine (also fail on clean `main`, not
  touched by this change): `test_python_dash_m_arc_cli_still_works` (arc
  not installed into the framework Python that `sys.executable` resolves
  to) and 4–5 real-API integration cases in `test_poem_workflow.py` /
  `test_replay_acceptance.py`.
- The timeline lane badge (`⑇model` next to the session id) truncates the
  model at 14 chars to keep long names out of the lane gutter; the full
  string is in the click-detail panel.
