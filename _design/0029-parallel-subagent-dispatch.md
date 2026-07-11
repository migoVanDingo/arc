# 0029 — Parallel sub-agent dispatch (scatter-gather batch)

## Status: IMPLEMENTED (2026-07-09, feature/0029-parallel-dispatch — phases a–g).
## v2 design revised per `0029-critique.md` review (config shape, replay policy,
## atomic quota reservation, child-recording mechanics, cancellation honesty);
## implementation deviations: `_deviations/0003`.
## Related: 0020 (dispatch-as-a-tool), 0021 (GCS spillover), 0024 (containers —
## the isolation upgrade path), 0027 (timeline).

## Motivation

The model identifies that a job is parallelizable, chunks it, fans the chunks
out to sub-agents, and joins the results:

> "Summarize the exported functions of these 9 binaries" → 9 chunks →
> `subagent_analyzer` × 9 on a bounded pool → one joined result the parent
> synthesizes from.

The RE workload is full of this shape: per-function analysis, per-binary
sweeps, per-document extraction. All of it is **read-parallel** — that
matters below.

## What 0020 already provides (≈80% of the feature)

`SubAgentRunner.dispatch()` is a complete single-agent orchestrator: per-spec
quotas, consecutive-failure circuit breaker, timeout watchdog, transient-retry
with backoff, cost/token metrics, hard-denylist child guard, two-stage Ctrl+C
cancellation, `subagent.*` events. And because dispatch is a **tool**, the
parent's model-visible replay story survives parallelism: the recorded tool
result (the join) is the replay stub — children never re-run.

What does NOT exist is concurrency:

- The child runs **on the parent's turn thread** (`cancel.py`: "a dispatch
  runs the child on the main thread"). Dispatch is fully serial.
- The ReAct loop executes tool_use blocks from one LLM response **serially,
  in order** (`loop.py` §3i). Even a model that emits three dispatch calls
  in one response gets them run one at a time.

## The actual problem: a single-threaded observability spine

The pool is the easy 10%. The feature is making the bus → recorder → replay →
timeline spine safe under concurrent children without giving up byte-faithful
replay. Verified thread-unsafe today:

| Surface | Hazard under N dispatch threads |
|---|---|
| `EventBus.emit` / jsonl_recorder | no locks; concurrent `_bridge_progress` emissions from worker threads interleave writes into the parent's events.jsonl → corrupt lines → broken replay (tenets #2, #4) |
| `HookRegistry` failure counters | quarantine bookkeeping (`fire_observer` exception counting, disabled-set mutation) was only ever exercised serially |
| Parent `on_event` plugins | log_writer/TUI internal state assumes serial delivery |
| Rich console (`tui.subagent_activity`) | N children's `↳` lines interleave meaninglessly |
| `DispatchGuard` counters | unlocked `try_acquire`/`record_attempt`/`record_outcome`; worse, check-then-increment is **two calls** — a lock per method still oversubscribes quota (see D6) |
| `scope.py` contextvars | not inherited by new threads — session/turn/scope AND `parent_event_id` (event causation) all silently reset on a bare worker thread |
| Shared tool instances | `_build_child_tool_registry` registers the **same tool objects** from the parent's registry into each child; N children call one instance concurrently (see D9) |
| `cancel.py` | **already safe** — a lock-protected *set* of flags; Ctrl+C stage 1 trips every active child unmodified |

## Design decisions

### D1 — Fan out inside the runner, not the loop

Two candidate surfaces:

- (a) Teach `loop.py` to execute independent tool_use blocks concurrently.
  Rejected for v1: it changes ordering semantics for **every** tool, races
  guard/gate hooks that assume serial `before_tool_call`, and puts
  concurrency in the runtime core where every consumer inherits it.
- (b) A batch entry point on `SubAgentRunner` — `dispatch_many(spec_name,
  tasks, ...)` — with a `ThreadPoolExecutor` whose workers each run the
  existing `_dispatch_once` + transient-retry loop. Chosen: blast radius is
  one file, the loop stays serial, and "runtime mediates" holds — the model
  declares chunks; the runtime owns threads, caps, and the join.

Workers run under `contextvars.copy_context()` captured at `dispatch_many()`
entry — session/turn/scope **and `parent_event_id`** propagate, so per-child
`subagent.*` events parent to the `tool.call.started` of the `subagent_*`
call exactly as they do in serial dispatch. (Bare threads would silently
drop causation; re-entering `subagent_scope()` alone is not enough.)

### D2 — Static chunk list, bounded pool, barrier join

"A queue of work until all the work is done" conflates two designs:

- A bounded executor queue over a **static** chunk list: this design.
- A **dynamic** queue where workers discover and enqueue more work: NOT this
  design. Children cannot dispatch (recursion tripwire, layer 2 — deliberate),
  and lifting that means quota accounting across a tree, cancellation trees,
  and unbounded cost topology. Deferred until a real task demands it; the
  model can always run a second batch from the join results (fan-out rounds
  driven by the model beat a work-stealing queue we have to make replayable).

### D3 — Read-parallel honesty (workspace isolation deferred to 0024)

`_build_child_config` inherits `parent.runtime.workspace` verbatim — N
children share one filesystem. Parallel **writers** will conflict; nothing in
this design prevents it beyond the existing child denylist guard. v1 is
documented and prompted (spec/tool description) as **analyze/read fan-out**.
Write-heavy parallelism is the 0024 job-dispatch path (container per chunk,
explicit mounts) — `dispatch_many` is designed as the seam a container
backend slots in behind, same join semantics.

### D4 — Join semantics: index-ordered, partial, cooperatively bounded

- Results return **ordered by chunk index, not completion order** —
  completion order is nondeterministic and would make the recorded join (and
  therefore replay/compare) noisy across runs.
- The join **always settles with partials**: per-chunk status (`ok|error|
  timeout|cancelled`), never an exception for a partial batch. The model
  re-dispatches failures if it wants; quotas already cap runaway.
- **Cancellation is cooperative and the design says so.** Child cancel flags
  are observed at `pause_check` — between child iterations. A child blocked
  inside `provider.chat()` or a long tool call does not stop until that call
  returns; the effective hard bound is `provider.timeout_seconds` + tool
  runtime, and each chunk's own `spec.timeout_s` watchdog has the same
  cooperative limit. So `batch_timeout_s` (0 = off) means: **request**
  cancellation of remaining chunks at the deadline, then join with that
  bounded grace — not a hard wall-clock kill. "Never blocks" is bounded-by-
  provider-timeout, not instant.
- Cost budget (`batch_max_cost_usd`, 0 = off) is checked at chunk **start**
  (cost sums from `llm.call.completed`; mid-chunk interruption is the same
  cooperative story). Documented overshoot bound: up to `max_parallel`
  chunks may already be in flight when the budget trips — worst case
  overshoot ≈ `max_parallel × per-chunk cost`.

### D5 — Model surface: `tasks[]` on the existing tool, split error behavior

No new tool. `subagent_<spec>` gains a `tasks: string[]` input, mutually
exclusive with `task`; `context_bundle` is prepended to every chunk. Result
for a batch is JSON:

```json
{"status": "settled",
 "results": [{"index": 0, "status": "ok", "output": "…",
              "child_session_id": "SES…", "cost_usd": 0.011,
              "wallclock_s": 21.4}, …],
 "n_ok": 8, "n_failed": 1, "n_clamped": 0, "total_cost_usd": 0.09}
```

The adapter's error behavior **branches**, and this is deliberate because it
changes the provider-visible conversation shape:

- `task` (single) path: unchanged — non-`ok` raises `ToolError`, exactly
  today's recovery contract.
- `tasks` (batch) path: settled JSON **even when chunks failed/timed out/
  cancelled** — partial failure is data, not an exception. `ToolError` only
  for schema/input errors and total batch denial (quota exhausted, circuit
  already tripped → nothing ran).

### D6 — Atomic quota reservation in `DispatchGuard`

Today's `dispatch()` calls `try_acquire()` then `record_attempt()` as two
operations. Locking each method independently still oversubscribes under
concurrency (check and increment aren't atomic as a pair). The guard gains
one atomic operation:

```python
reserve(spec_name, requested, *, max_dispatches, max_consecutive_failures)
    -> Reservation  # {granted: int, denied_reason: str | None}
```

`reserve` clamps to remaining quota, increments `dispatches_used` by
`granted` under the guard lock, and reports the clamp (surfaced as
`n_clamped` in the batch result). Workers then dispatch their chunk with the
**existing** `count_against_quota=False` path — no per-worker accounting.
`record_outcome` / circuit bookkeeping also moves under the lock.

### D7 — Thread-safe parent bus (the prerequisite)

- `EventBus.emit` gets a per-bus lock **held across the full observer fire**
  (`fire_observer("on_event", ...)`), serializing the recorder, log_writer,
  TUI, and — critically — `HookRegistry`'s failure-counter/quarantine
  mutation, which is core-runtime behavior and gets its own concurrency
  tests, not just JSONL integrity.
- Alternative considered — queue-and-drain on the parent thread — rejected
  for v1: the parent thread is *blocked inside the join barrier*, so nothing
  would drain until settle, starving live TUI progress.
- Emissions are short (hook fan-out + a file append); contention at N≤4 is
  noise.

### D8 — Children become recorded sessions (mechanism, not just goal)

0020 v0.1 ships children with `plugins.enabled=[]` — no recorder, no session
dir. Tolerable at N=1; at N=8 observability *is* the product (tenet #2).

- **Mechanism:** the runner builds child plugins through the same
  `build_plugins` path top-level sessions use, with a child `PluginsConfig`
  enabling `jsonl-recorder` (+ `log_writer` when the parent has it). Not
  hand-constructed plugin instances — the builder path keeps hooks_order
  and quarantine semantics identical to real sessions.
- **Layout:** top-level `sessions/<child_sid>/`, NOT nested under the parent
  dir. **This supersedes 0020's original nested-children wording** — top-
  level dirs mean the 0027 scanner, `arc show/log/replay`, and `arc
  sessions` work on children with zero changes.
- **Lineage lives in events first, meta second** (the 0026/0027 rule): the
  child's recording opens with a new `session.dispatched` event —
  `{parent_session_id, parent_turn, spec_name, batch_id, batch_index}` —
  and the same fields stamp the child's `meta.json` as the scanner fast-
  path. The parent-side `subagent.dispatched` event already carries
  `child_session_id`, closing the loop from both ends.
- `record_children: true` config knob; `false` restores 0020 v0.1 behavior.
- Applies to single dispatch too, not just batches — this phase lands
  independently and improves today's observability on its own.

### D9 — Shared tool instances: an explicit thread-safety contract

Child registries hold the parent's tool *objects*. Under a batch, N children
call one instance concurrently. v1 position (documented in
`tool-authoring.md` + `plugin-authoring.md`):

- **Contract: any tool allowlisted in a sub-agent spec must be thread-safe
  for concurrent `execute()`.** Built-ins qualify (`ls`/`bash_exec` are
  stateless per-call; MCP tools funnel through `McpManager.call_tool`, which
  is `run_coroutine_threadsafe` onto the manager's single background loop —
  serialized per server by the actor design).
- Tools with `bind_bus(bus)` are bound to the **parent's** bus (already true
  serially); their emissions are serialized by the D7 lock.
- A `clone_for_child()` factory protocol was considered and deferred — no
  current tool needs it; adding protocol surface before a consumer exists
  violates YAGNI. If an external plugin ships a stateful tool, quarantine
  catches the crash and the contract line in the authoring guide catches
  the review.

### D10 — Config shape: new top-level `subagent_dispatch:` block

The v1 draft put scalars under `subagents:` — **that cannot parse**: the
existing block is strictly `spec_name -> mapping` (`config.py::
_parse_subagents` raises `"subagents.max_parallel must be a mapping"` on a
scalar). Options considered: reshape `subagents:` into `{settings, specs}`
(breaks every existing config; migration churn), reserved `settings:` key
inside the map (collides with a legal spec name), per-spec fields (wrong
altitude — the pool is per-batch, not per-spec). Chosen: a new optional
top-level section, same pattern as `subagents:` itself (added to
`KNOWN_TOP_LEVEL`, default-on-missing so older configs keep loading):

```yaml
subagent_dispatch:
  max_parallel: 3          # pool width per batch
  stagger_ms: 250          # worker start de-sync (thundering-herd, D11)
  batch_timeout_s: 0       # cooperative batch deadline (0 = off; see D4)
  batch_max_cost_usd: 0.0  # batch cost budget (0 = off; overshoot bound in D4)
  record_children: true    # D8
```

### D11 — Thundering herd

N children share one API key. Each child's provider retries internally AND
the runner retries transients on top — under parallel load a 429 becomes a
synchronized storm. Mitigations: `max_parallel` defaults low (3); worker
starts staggered by `stagger_ms` (default 250) to de-sync request phases;
transient-retry backoff already jitters per the existing `_BACKOFF_SCHEDULE`.

## Replay policy (explicit — this was wrong in v1)

v1 assumed mode-2 comparison "must already normalize" runner-emitted
`subagent.*` events. **It does not**: `replay/diff.py::normalize_event`
strips volatile IDs/timestamps only — there is no subagent filter. Recorded
live sessions contain `subagent.dispatched/progress/returned/aborted` (+
retry/circuit/quota) emitted inside the real tool execution; during replay
the `subagent_*` tool is a stub, the runner never runs, and those events
never re-emit. **Any session containing a dispatch would fail mode-2 diff
today** — a latent 0020 gap masked by replay fixtures that contain no
dispatches.

Policy, adopted as a normalization rule (not an assumption):

- **Filter operational sub-agent events from replay comparison**: all
  `subagent.*` plus the new `subagent.batch.*` and the child-side
  `session.dispatched`. They are telemetry about *how* the tool result was
  produced; the parent's model-visible truth — `tool.call.started/completed/
  failed` for the `subagent_*` call — stays in the comparison and is fully
  deterministic (index-ordered join, D4).
- Regression tests: (1) a recorded **single** dispatch replays mode-2 clean
  — this fixes the latent 0020 gap and ships before any batch code; (2) a
  recorded batch dispatch replays mode-2 clean.
- Children are independently replayable as ordinary sessions once D8 lands.

Live-log ordering of progress events across workers remains scheduler-
dependent (valid JSONL via D7, order nondeterministic). That is acceptable
*because* they're filtered from comparison; buffering per-worker progress
for deterministic ordering was considered and rejected — it delays live TUI
feedback to protect a property (operational-event byte-order) nothing
consumes.

## Events

New (+ `log_writer/formatter.py` entries, per convention):

- `subagent.batch.started` — `{spec_name, batch_id, n_tasks, n_clamped,
  max_parallel, parent_turn}` (parent bus)
- `subagent.batch.settled` — `{spec_name, batch_id, n_ok, n_error,
  n_timeout, n_cancelled, wallclock_s, total_cost_usd}` (parent bus)
- `session.dispatched` — child-side lineage (D8)

Existing per-child events are unchanged in shape; payloads gain `batch_id` +
`batch_index` (absent for single dispatch). Parentage: batch + per-child
events parent to the `tool.call.started` of the `subagent_*` call via the
copied context (D1).

## TUI

- Batch progress replaces interleaved child streams: one status line
  aggregated **by `batch_id`/`batch_index`** — `⑂ analyzer batch 3/8 done ·
  1 failed · $0.04` — updated from settle-relevant events, not raw worker
  progress.
- With `tui.subagent_activity` on, child `↳` lines are prefixed `[i/n]`
  (delivery serialized by the D7 lock).
- Toolbar gains a transient segment while a batch is in flight.

## Timeline

`dispatch` edge kind (solid, distinct color) from parent turn → child lane;
scanner reads `session.dispatched` events with the meta stamp as fast-path
(same dual-source rule as `session.branched`). Per-child `session.html`
comes free once children record.

## Testing

- **Hammer**: N threads × M events through one locked bus + recorder →
  events.jsonl parses line-for-line, count exact; plugin-failure quarantine
  counters exact under concurrent observer exceptions (D7).
- **Replay**: single-dispatch recording diffs clean under mode 2 (the 0020
  latent-gap fix); batch recording diffs clean; filter list enforced by
  test.
- **Guard**: `reserve()` under concurrent batches — no oversubscription,
  clamp math exact, circuit interactions.
- **Unit batch** (fake providers, per-child queues): index-ordered results;
  partials on chunk failure/timeout; `n_clamped` reported; batch events;
  cancellation trips all in-flight chunks; stagger honored; adapter
  branching (single raises, batch settles).
- **Unit lineage**: child session dirs with `session.dispatched` + meta;
  timeline scan produces `dispatch` edges.
- **Integration** (auto-skip): 3-chunk real-API fan-out, join synthesis.

## Phases

- **a.** Thread-safe parent bus: emit lock across full observer fire, hammer
  + quarantine-under-concurrency tests. (Core-runtime behavior change —
  smallest possible diff, soaks first.)
- **b.** Replay normalization: subagent filter in `diff.py`, single-dispatch
  replay regression. Fixes the latent 0020 gap; ships before any batch code.
- **c.** Child recording + lineage (D8): builder-path plugins,
  `session.dispatched`, meta stamp, `record_children` knob, timeline
  `dispatch` edges. Independently valuable for today's serial dispatch.
- **d.** `DispatchGuard.reserve()` atomicity (D6).
- **e.** `dispatch_many()`: pool + `copy_context` workers, stagger,
  index-ordered partial join, batch events, budgets with documented
  overshoot, batch cancellation.
- **f.** Tool surface: `tasks[]`, adapter error branching (D5),
  `subagent_dispatch:` config section (D10), spec/tool description guidance
  ("read/analyze fan-out; don't parallelize writes").
- **g.** TUI batch aggregation + toolbar segment.

## Deferred, explicitly

- Dynamic work queues / work-stealing (D2 — model-driven fan-out rounds
  instead).
- Recursion depth > 1 (tripwire stays).
- Child↔child communication — isolation is a feature: results flow only
  through the join, which keeps parent context clean and replay sane.
- Container-isolated workers — 0024, behind the same `dispatch_many` seam.
- `clone_for_child()` tool factory protocol (D9 — no consumer yet).
- Concurrent execution of generic tool calls in `loop.py` (revisit only for
  read-only tools, after this ships and the locks have soaked).
