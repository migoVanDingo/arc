# 0028 — Rewind × model swap (staged branch overrides)

## Status: IMPLEMENTED (2026-07-08, feature/0028-rewind-model-compose — phases a–c).
## Fixes a 0026 design/impl divergence. Deviations: `_deviations/0002`.

## Motivation

The workflow this exists for:

> Turn 1: "research new agent security architectures" → good survey, one
> result looks PoC-worthy. Turn 2: "build the poc" → Claude builds it.
> `/rewind 1`, swap to gemini, "build the poc" → Gemini builds it in a
> sibling branch. Two tabs, alt+2/alt+3 to compare; the 0027 timeline shows
> both branches forking from the same node, one badged with the model swap.

0026 explicitly promised this ("Composes with `/rewind`: rewind first, then
`/model`, then prompt — the branch runs on the new model from turn N",
0026 §`/model`). The implementation diverged: the two commands share the
core primitive but are mutually exclusive at the UX layer.

### Why neither ordering works today

- **`/rewind 1` then `/model X`**: `_handle_model` sets
  `_rewind_target = None` and rebuilds at the **tip** — the armed rewind is
  silently discarded and the new branch already contains the turn you were
  trying to fork before. User intent thrown away without a word.
- **`/model X` then `/rewind 1`**: the swap branch's own recording has zero
  completed turns (inherited history lives in `initial_messages`, never
  becomes events — 0026 §rebuild), and `/rewind` counts only own turns.
  You cannot rewind into the inherited prefix, by design.

Everything hard is already built. `_rebuild_session(max_turns, provider=,
provider_cfg=)` accepts both knobs in one call — truncation point AND
provider override — and the downstream machinery (cross-provider message
translation, effective-config snapshot via `render_provider_override`,
`provider.swapped` event, `provider_override` lineage meta, 0027 rendering)
is knob-agnostic. Nobody passes both. This design is UX wiring only: no new
events, no new config keys, no meta changes, no provider work.

## Design: one staged branch intent

0026 gave `/rewind` branch-on-submit semantics (no session exists until a
prompt is committed) but left `/model` branching **immediately** — a
`/model` followed by `/exit` mints a zero-turn branch, exactly the timeline
litter branch-on-submit was written to prevent. Rather than special-casing
"swap while rewind armed", unify:

> **Every branch-creating command stages intent; the session is created
> only when a prompt is submitted.** The staged intent is a pair:
> *(branch point, provider override)* — each part optional, defaulting to
> *(tip, current provider)*.

`_rewind_target: int | None` grows a sibling:

```python
self._rewind_target: int | None = None
self._staged_swap: tuple[Provider, ProviderConfig] | None = None
```

- `/rewind N` (or the walker) sets `_rewind_target`, as today.
- `/model X` **stages** the swap instead of rebuilding: construct the
  provider immediately (fail-fast on bad name / missing key, same as today
  — a bad `/model` must abort with the session untouched), hold the
  instance, print what will happen:

  ```
  ⑇ staged: next prompt continues on gemini/gemini-2.5-pro
  ```

  Provider instances carry no session state (0026 §rebuild notes), so
  holding one across the prompt loop is safe.
- Prompt submit passes both through:

  ```python
  n = self._rewind_target if self._rewind_target is not None else total
  self._rebuild_session(n, provider=staged[0], provider_cfg=staged[1])
  ```

  Order-independent: `/rewind 1` then `/model X` ≡ `/model X` then
  `/rewind 1`.

### Behavior change to `/model` (accepted)

`/model X` alone no longer branches at command time — the branch (still at
the tip, still with full history) is created on the next prompt. The swap
banner moves from command time to submit time; a staged-but-abandoned swap
creates nothing. This is strictly closer to 0026's stated philosophy and
kills the zero-turn-branch case. `/model` with no args additionally prints
any staged swap.

### Cancel / invalidation semantics

One rule: **anything that invalidates the branch point clears the whole
staged intent, loudly.** The staged pair is a single intent — half-applying
it (swap without the rewind) is the current bug.

- **Empty input**: clears both. Message covers what was dropped
  ("rewind + staged swap cancelled — back at the tip on
  anthropic/claude-sonnet-5").
- **Tab switch**: clears both (`_rewind_target` is already tab-local
  intent, app.py:860; the staged swap follows it).
- **`/clear`**: clears both (already clears `_rewind_target`).
- **Re-staging**: a second `/model Y` replaces the staged swap. `/rewind M`
  re-arms the target and keeps the staged swap — the swap references no
  turn, so a moved branch point doesn't invalidate it.
- **`/retry`**: consumes the staged swap if present (see below); an armed
  `_rewind_target` is still discarded by `/retry` as today (retry is
  defined as tip−1).

### Prompt + toolbar surface both halves

The armed state must be visible or it will be forgotten mid-thought:

- Prompt prefix: `⑂1 ⑇gemini ❯` (rewind-only stays `⑂1 ❯`, swap-only shows
  `⑇gemini ❯`).
- Toolbar segment: `⑂ branch@1 ⑇ gemini/gemini-2.5-pro`.

### Sugar

- **`/rewind N <provider>/<model>`** — arm both in one line, for users who
  already know the target (same audience as `/rewind N`). Parse: second
  token int, optional third token passed through `/model`'s resolution.
- **`/retry <provider>/<model>`** — same prompt, different model: the
  sharpest A/B tool this enables (`/retry gemini/gemini-2.5-pro` re-asks
  the last prompt verbatim on Gemini). Implementation is `_handle_retry`
  resolving the override and passing it to its existing
  `_rebuild_session(total - 1, ...)` call.
- **The walker needs nothing.** Enter exits the walker back to the main
  prompt with the rewind armed — `/model` staging composes there. No `m`
  keybinding, no text input inside the walker Application.

## Rebuild mechanics

No change to `_rebuild_session` — it already does everything when both
params are passed:

- emits `session.branched` + `provider.swapped` (both in the new session),
- stamps `resumed_from` / `branched_at_turn` / `provider_override` meta,
- carries the effective provider into `config.snapshot.yml` via
  `render_provider_override` so `arc replay` of the branch uses the model
  it actually ran on,
- cross-provider history translation via the provider-neutral message path
  (0010/0019) — the same path `/model` exercises today, at a different
  truncation point.

The only touched code is `TUIApp`: staged-state fields, `_handle_model`
(stage instead of rebuild), the submit path (pass both), `_handle_retry` /
`_handle_rewind` (sugar), prefix/toolbar renderers, cancel sites.

## 0027 timeline

No scanner changes — `provider.swapped` and `provider_override` meta are
already read. Verify (and fix under 0027 phase e if absent): a branch edge
whose child carries `provider_override` should badge the model on the edge,
since "same prompt, different model" siblings are indistinguishable
otherwise.

## Testing

- Unit (fake `prompt_fn`): `/rewind 1` + `/model X` + prompt → one new
  session, `branched_at_turn: 1`, `provider_override` in meta, snapshot
  carries the override, no session created before submit. Reverse order ≡.
- Unit: empty input after staging → nothing created, both halves cleared.
  Tab switch and `/clear` likewise.
- Unit: `/model X` alone + prompt → branch at tip on X (behavior parity
  with today's `/model`, one prompt later). `/model` + `/exit` → **no**
  branch session dir.
- Unit: `/retry prov/model` resends verbatim with override; bad provider
  in `/model` leaves session and staged state untouched.
- Integration (auto-skip without keys): the 0026 cross-provider matrix at a
  non-tip branch point — anthropic→gemini rewind-swap where the kept prefix
  contains thinking blocks + tool calls.
- Replay regression: rewind-swap branch replays from its own snapshot.

## Phases

- **a.** Staged-swap state + `/model` staging + submit-path composition +
  cancel/invalidate sites + prefix/toolbar + unit tests.
- **b.** Sugar: `/rewind N X`, `/retry X` + tests.
- **c.** `/help` update, tab-completion, cross-provider integration test,
  timeline badge check (fold into 0027 phase e if it lands first).
