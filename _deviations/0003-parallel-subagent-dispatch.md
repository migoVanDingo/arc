# Deviations — 0029 parallel sub-agent dispatch

Running log of where the implementation departs from
`_design/0029-parallel-subagent-dispatch.md` (v2, post-critique), with
rationale. For review.

**Build status:** all phases (a–g) implemented in one pass. 861 unit tests
pass (was 822 at 0028; +39 net: bus concurrency hammer, replay filter,
dispatch-replay regressions, batch suite, adapter batch surface). Full-suite
failures are all pre-existing on clean `main` (verified by stash-run):
`test_python_dash_m_arc_cli_still_works` (env: arc not installed in the
resolved interpreter), `test_hello_world::test_session_metadata_persists`
(stale expected model string), and real-API flakes in `test_poem_workflow` /
`test_replay_acceptance`. End-to-end smoke: 4-chunk batch → recorded parent
+ 4 recorded children → timeline with `dispatch` edges and `↳analyzer#N`
lanes → mode-2 replay clean. ruff-clean on the diff (5 remaining findings in
touched files pre-date this change).

## D1 — Replay filter grew `plugin.tools_registered` (second latent gap)

**Plan:** filter `subagent.*` + `session.dispatched` from mode-2 comparison.

**Found while testing:** the new dispatch-replay regression failed on a
DIFFERENT event first: `plugin.tools_registered` (source: subagents). Replay
deliberately disables ALL tool merges (`merge_contributed_tools=False` — the
stub registry already holds every recorded tool name), so live-session
registration events can never re-emit — for subagent tools, plugin tools, or
MCP tools. **Any session with contributed tools fails mode-2 diff on main
today**; existing replay fixtures simply don't contain any. Added
`plugin.tools_registered` to the operational filter with the same rationale
(setup telemetry replay reproduces differently by design). This widens the
0029 replay policy by one event type; the alternative — leaving a known
always-diverges event in the comparison — would make the new regression
impossible to satisfy.

## D2 — Batch deadline: a single-iteration child completes, not cancels

**Plan (D4):** cooperative cancellation, "request cancellation at the
deadline, then join with bounded grace."

**Built, with one sharper consequence than the doc spelled out:** a child
blocked in `provider.chat()` whose turn then ENDS (no tool calls → loop
breaks) never reaches another `pause_check`, so a one-shot child that was
mid-flight at the deadline settles `ok`, not `cancelled` — its work is
complete and kept. Queued chunks settle `cancelled`. The test suite pins
this exact behavior (`test_batch_deadline_cancels_cooperatively`). This is
the honest reading of "cooperative"; a hard kill would require interruptible
providers (out of scope, same as the design says).

## D3 — Timeline dispatch edges attach at lane end, not the dispatching turn

**Plan (D8/timeline):** "fan-out lanes hanging off the parent turn."

**Built:** `dispatch` edges carry `parent_turn=None` (attach at the parent
lane's end, like resume edges). The runner knows the parent's turn *id*
(`TRN…`), not its turn *number*, and mapping id→number would need a scan of
the parent's recording at dispatch time (or at scan time, a cross-session
join the scanner doesn't do for any other edge kind). The child's meta
carries `dispatch_turn` (the turn id) so the mapping can be added later
without re-recording. Cosmetic gap only; lanes, `↳spec#i` labels, and the
detail panel all land as designed.

## D4 — TUI: no toolbar segment for in-flight batches

**Plan (TUI):** "Toolbar gains a transient segment while a batch is in
flight."

**Dropped:** prompt_toolkit's bottom toolbar only re-renders between
prompts (documented gotcha in CLAUDE.md), and a batch runs strictly
mid-turn — the segment could never be seen while true. The printed
aggregate progress line (`⑂ batch analyzer 3/8 done · 1 failed · $…`) plus
the spinner carry the live story instead.

## D5 — Runner resolves sessions_dir from the parent's recorder

**Plan (D8):** children record "beside the parent"; mechanism unspecified
for how the runner learns the sessions dir (0020 passed a placeholder).

**Built:** `AgentSession._recorder_sessions_dir()` walks the registry for
the jsonl-recorder's `_session_dir.parent` — the same pattern the TUI's
`_find_sessions_dir` uses — and passes it to the runner; `None` (no parent
recorder) disables child recording regardless of `record_children`. This
keeps `AgentSession`'s constructor unchanged (no `paths` threading through
every build site).

## D6 — Child config snapshot is a generated full config.yml

**Plan (D8):** children record via the builder path; snapshot content
unspecified.

**Built:** `_child_snapshot_yaml()` serializes the child's EFFECTIVE config
(spec-pinned provider/model, spec tools, child runtime caps) as a fully
loadable config.yml — `arc.config.load()` on a child's snapshot round-trips,
enforced by test. This is the first Config→YAML serializer in the tree;
it lives in runner.py as a private helper rather than config.py public API
until a second consumer exists.

## Notes (not deviations)

- `EventBus._emit_lock` is an **RLock**: a failing non-observer hook
  re-emits `plugin.hook.failed` through the same bus (re-entrancy pinned by
  `test_emit_reentrancy_from_failing_non_observer_hook`).
- The tool schema's `required` moved from `["task"]` to `[]` (task XOR
  tasks, enforced in `execute()`); the one unit test pinning the old shape
  was updated — it's the designed surface change, not drift.
- Stagger applies to the first `max_parallel` wave only; later chunks are
  already de-synced by pool scheduling.
- Sub-agent spec default `max_dispatches_per_session=5` interacts with
  batches exactly as designed (clamp): a 6-chunk batch on a default spec
  runs 5 and reports `n_clamped=1`. Worth a mention in spec docs if users
  hit it — the batch JSON says so explicitly.
