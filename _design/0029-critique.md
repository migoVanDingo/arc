# Critique of `_design/0029-parallel-subagent-dispatch.md`

## Verdict

0029 is directionally the right plan. The core architectural choice is sound:
parallelism should be expressed as a sub-agent batch operation inside
`SubAgentRunner`, not by making `AgentSession` execute arbitrary tool calls in
parallel. That preserves the runtime's current serial tool semantics, keeps
policy hooks predictable, and confines concurrency to the one subsystem whose
domain actually needs scatter-gather.

It is not yet implementation-ready. The design correctly identifies the
single-threaded observability spine as the hard part, but it understates the
blast radius and has a few stale or incompatible assumptions about today's
code. The biggest fixes needed before implementation are config shape, replay
normalization, atomic quota reservation, and a more explicit child-recording
strategy.

## What 0029 Gets Right

The plan's strongest call is D1: fan out inside the runner rather than inside
`loop.py`. The current loop walks `tool_use` blocks serially and fires
`before_tool_call` / `after_tool_call` around each one in order
(`src/arc/runtime/loop.py`, tool dispatch loop). Teaching that loop generic
parallelism would affect every tool, every policy plugin, and replay ordering.
Keeping the parent loop serial while adding `dispatch_many()` to the runner is
the right seam.

D2 is also right. A static chunk list with a bounded pool and barrier join is a
good v1. Dynamic work queues would create a replay, quota, and cancellation
tree problem that the current sub-agent model deliberately avoids. Model-driven
second-round fan-out is a better fit for arc's "model drives, runtime mediates"
principle.

D3's "read-parallel honesty" is important and should stay prominent. The child
runtime currently inherits `parent.runtime.workspace`, so parallel child writers
share a filesystem. A read/analyze contract is honest; container-backed workers
belong behind a later isolation backend.

D4's index-ordered result join is the right determinism choice. Completion
order is nondeterministic by definition, so result serialization must be by
input index if replay/compare is going to remain readable.

D8 is also on target. Parallel child calls can turn one 429 into a synchronized
retry storm. Low default parallelism, staggered starts, and batch-level budgets
are appropriate safeguards.

## Issues To Fix Before Building

### 1. The Proposed Config Shape Conflicts With Current `subagents:`

0029 proposes:

```yaml
subagents:
  max_parallel: 3
  stagger_ms: 250
  batch_timeout_s: 0
  batch_max_cost_usd: 0.0
  record_children: true
```

That does not fit the current parser. `subagents:` is currently a mapping of
`spec_name -> fields`; every value must be a dict. A scalar such as
`max_parallel: 3` would be parsed as a sub-agent named `max_parallel` and fail
with `subagents.max_parallel must be a mapping`.

This needs a design adjustment, not just parser work. Better options:

- Put global batch settings in a separate top-level section, for example
  `subagent_runtime:` or `subagent_dispatch:`.
- Or reshape `subagents:` into `{settings: ..., specs: ...}`, with a migration
  path for the existing flat spec map.
- Or keep `subagents:` as specs only and make `max_parallel` et al per-spec
  fields, with optional parent-level defaults elsewhere.

The least disruptive option is a new top-level `subagent_dispatch:` section.
It preserves existing config-only specs and avoids making every registry call
understand a mixed mapping.

### 2. Replay Work Is Larger Than The Plan Says

0029 says mode-2 comparison "must already normalize" runner-emitted
`subagent.*` events because 0020 replay is green. That is not true in the
current code. `src/arc/replay/diff.py` normalizes volatile IDs/timestamps and
some tool payload fields, but it does not filter `subagent.*` events.

This matters because a recorded live parent session contains events like
`subagent.dispatched`, `subagent.progress`, and `subagent.returned`, emitted
inside the real `subagent_*` tool execution. During deterministic replay, the
sub-agent tool is a replay stub: it returns the recorded `tool.call.completed`
output and never invokes `SubAgentRunner`, so those runner events will not be
emitted. A replay of any sub-agent session is likely to diff unless a specific
filter or synthetic-event strategy exists.

0029 should make an explicit replay policy:

- Filter operational sub-agent events from replay comparison, probably
  `subagent.dispatched`, `subagent.progress`, `subagent.returned`,
  `subagent.aborted`, quota/circuit/retry, and the proposed batch events.
- Keep `tool.call.started/completed/failed` for the parent-visible
  `subagent_*` tool call as the replay source of truth.
- Add a replay regression that records a sub-agent dispatch and proves mode-2
  diff passes.

Filtering is acceptable because the parent's LLM-visible result is still
recorded as the tool output. But the design should admit that this is a replay
normalization rule, not something already guaranteed.

### 3. `EventBus.emit` Locking Is Necessary But Not Sufficient

Adding a per-bus lock around `EventBus.emit()` is necessary for parent-bus
events emitted from worker threads. It will serialize `jsonl_recorder` writes
and make parent `session.log` ordering coherent enough.

But the plan should call out the surrounding mutable state:

- `HookRegistry.fire_observer()` mutates plugin failure counters and disabled
  plugin state on exceptions.
- Parent `on_event` plugins can have internal mutable state that was only ever
  exercised serially.
- TUI sub-agent activity is not just a Rich-console issue; it becomes a
  shared status-aggregation problem if progress events arrive from N workers.

The practical implementation can still be simple: hold the bus lock across the
full `fire_observer("on_event", ...)` call. That serializes recorder, log
writer, and TUI observer access. The critique is that this is a core-runtime
behavior change and should be treated as such, with tests for plugin-failure
quarantine under concurrent emits as well as JSONL integrity.

### 4. Quota Reservation Must Be Atomic

0029 says batch chunks acquire against `max_dispatches_per_session` upfront and
oversized batches are clamped. That is the right behavior, but the current
guard API cannot implement it safely by just adding a lock around existing
methods.

Today `dispatch()` calls `try_acquire()` and then `record_attempt()` as separate
operations. Under parallel workers, separate locks around those methods still
allow oversubscription because the check and increment are not atomic as a
pair.

The runner needs a new guard operation, something like:

```python
reserve(spec_name, requested, max_dispatches, max_consecutive_failures) -> Reservation
```

That method should clamp, increment `dispatches_used`, report whether quota or
circuit blocked the batch, and ensure no worker separately consumes quota for
the reserved chunks. A worker-level `dispatch(..., count_against_quota=False)`
already exists and can be reused once the batch has reserved slots.

### 5. Batch Error Semantics Conflict With The Current Tool Adapter

0029 says a batch join always returns a settled JSON result with per-chunk
statuses and never raises for partial failure. That is a good model-facing
surface.

But today's `SubAgentTool.execute()` raises `ToolError` for any non-`ok`
single-dispatch result. If the same tool gains `tasks[]`, the adapter must
branch:

- `task` path keeps current behavior for backwards compatibility.
- `tasks` path returns a settled batch JSON even when some chunks failed,
  timed out, or were cancelled.
- Only schema/input errors and total batch denial should raise `ToolError`.

That distinction should be stated directly, because it affects provider
conversation shape and parent-agent recovery.

### 6. Child Recording Is Stale And Needs A Concrete Mechanism

0029 says children currently have `plugins.enabled=[]` and no recorder/session
dir. That is still true in `_build_child_config()`: child plugins are empty.
However, the runner code and comments already evolved toward "child has its
own bus/session/everything"; it just does not install recorder/log-writer.

D7 is therefore not wrong as a goal, but it is stale as a diagnosis and thin as
an implementation plan. To record children, the runner must construct and
register child-scoped recorder/log-writer plugins manually or build child
plugins through the same plugin builder path used by top-level sessions. It
also needs to decide the directory layout.

0020 originally described nested children under the parent session. 0029
proposes top-level `sessions/<child_sid>/` with lineage metadata. Top-level
child sessions are probably better for timeline scanning and standalone replay,
but the design should explicitly declare that this supersedes the older nested
layout.

Lineage also cannot be only `meta.json`; it should have an event counterpart
if timeline/replay tooling is expected to derive from `events.jsonl` as the
source of truth.

### 7. Batch Timeout And Cost Budget Need Real Cancellation Semantics

0029 says a batch-level timeout "trips the remaining chunks' cancel flags" and
settles with timeout statuses. The current child cancellation model observes a
flag at `pause_check`, i.e. between child iterations. If a child is blocked in
`provider.chat()` or a long-running tool, cancellation is cooperative and may
not settle promptly.

That may be acceptable, but the plan should say so. `batch_timeout_s` is not a
hard wall-clock deadline unless providers/tools are interruptible. A better
description is "request cancellation at the batch deadline, then join with
bounded grace or report still-cancelling states." If the implementation simply
waits for every worker after setting flags, the "never blocking" promise is too
strong.

Cost budget has a similar limitation. Checking at chunk start is fine, but
under a thread pool several chunks can start simultaneously before any cost is
known. With `max_parallel=3`, overshoot can be up to three in-flight chunks.
The plan mentions mid-chunk enforcement is impossible; it should also state the
expected overshoot bound.

### 8. Shared Tool Instances May Be A Hidden Concurrency Risk

The child tool registry is currently built by registering the same tool objects
from the parent's registry into the child registry. That is fine for serial
dispatch. In parallel, N children may call the same tool instance concurrently.

Many tools are probably stateless, but plugin-contributed tools may cache
session state, hold handles, or assume serial use. 0029's "read-parallel" scope
does not fully address object-level thread safety.

The design needs a position:

- Declare sub-agent-allowlisted tools must be thread-safe for batch dispatch.
- Or add an optional clone/factory protocol for tools used by child sessions.
- Or serialize per-tool execution inside batch workers, which would reduce
  parallelism but protect existing plugins.

For v1, documentation plus tests against known built-ins may be enough, but it
should be an explicit contract.

### 9. Event Ordering And Parentage Need A Determinism Rule

Index-ordered result JSON solves the model-visible join, but the event log will
still receive interleaved progress events from worker threads. With a bus lock,
the log is valid JSONL, but the sequence order remains scheduler-dependent.

That is fine only if replay comparison filters those operational events. If
the design wants to preserve them in comparisons, it needs a deterministic
ordering scheme, such as buffering per-worker progress and emitting summaries
at settle time. I would filter live progress from replay comparison and keep
the parent-visible batch result deterministic.

The new `subagent.batch.started/settled` events should also define parentage.
Ideally, batch events and per-child `subagent.*` parent to the parent
`tool.call.started` event for the `subagent_*` tool. Today the runner emits
inside `Tool.execute()` under the loop's `parent_event(started.event_id)`,
so this mostly falls out naturally, but worker threads will not inherit that
contextvar. Batch workers must pass/restore the parent event id explicitly, not
just re-enter `subagent_scope()` and `scoped()`.

## Recommended Revision To 0029

I would keep the high-level design and revise the implementation phases:

1. Thread-safe parent bus:
   Add an `RLock` or `Lock` to `EventBus.emit()` around full `on_event`
   dispatch. Add hammer tests for JSONL integrity and plugin failure counters.

2. Replay normalization for sub-agent operational events:
   Add an explicit event filter in `diff_event_logs()` or replay compare, then
   test a recorded single sub-agent dispatch. Do this before batch work.

3. Config shape:
   Add `subagent_dispatch:` or an equivalent non-conflicting config section.
   Do not put scalar globals directly under current `subagents:`.

4. Guard reservation:
   Add atomic `reserve_many()` / `try_reserve()` semantics to `DispatchGuard`.
   Use the existing `count_against_quota=False` path for reserved worker calls.

5. Child recording:
   Decide top-level vs nested child session layout, implement recorder/log
   writer registration for children, and add lineage both to `meta.json` and a
   canonical event.

6. `dispatch_many()`:
   Implement the pool, stagger, index-ordered results, partial settlement, and
   batch events. Treat batch timeout as cooperative cancellation unless a hard
   kill mechanism is actually added.

7. Tool surface:
   Add `tasks[]` mutually exclusive with `task`; preserve single-dispatch error
   behavior; return settled JSON for batch partials.

8. TUI/timeline:
   Build on the now-stable event contract. Batch UI should aggregate by
   `batch_id`/`batch_index` instead of printing raw worker progress.

## Bottom Line

I agree with 0029's architecture: runner-level scatter-gather is the right
pattern and generic parallel tool execution would be a bad first move. The plan
is good, but not "best plan in the world" yet. It needs to be tightened around
current config reality, replay behavior, atomic guard accounting, child
recording mechanics, and cooperative cancellation limits.

Once those are fixed, the design is a strong and natural extension of 0020.
