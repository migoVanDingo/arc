"""SubAgentTool — adapts a SubAgentSpec into the parent's tool registry.

The parent's LLM sees a tool named `subagent_<spec_name>`. Calling it
invokes the runner. On `ok` results, the tool returns the serialized
SubAgentResult as a JSON string. On error/timeout/cancelled, it raises
ToolError so the parent agent can recover or surface the failure.
"""
from __future__ import annotations

from typing import Any, ClassVar

from arc.runtime.scope import current_session_id, current_turn_id
from arc.runtime.subagents.runner import SubAgentRunner
from arc.runtime.subagents.spec import SubAgentSpec
from arc.tools.base import ToolError, ToolInputSchema


class SubAgentTool:
    """One per enabled spec. Lives in the parent's tool registry."""

    # Tool protocol requires ClassVars, but our tool is per-instance.
    name: ClassVar[str] = ""        # set per-instance in __init__
    description: ClassVar[str] = ""

    def __init__(self, spec: SubAgentSpec, runner: SubAgentRunner) -> None:
        self._spec = spec
        self._runner = runner
        # Per-instance shadows of the ClassVars — Python allows this.
        # The tool registry / loop read .name / .description off the instance.
        self.name = f"subagent_{spec.name}"
        self.description = (
            f"{spec.description}  "
            f"[sub-agent: pinned to {spec.provider}/{spec.model}; "
            f"returns JSON {{status, output, error, child_session_id, metrics}}. "
            f"For independent chunks pass `tasks` (a list) instead of `task` — "
            f"they run in parallel and return a settled JSON array with "
            f"per-chunk status. Parallel chunks share the workspace: fan out "
            f"read/analyze work only, never concurrent writes.]"
        )

    @property
    def input_schema(self) -> ToolInputSchema:
        return ToolInputSchema(
            properties={
                "task": {
                    "type": "string",
                    "description": (
                        "The task string handed to the sub-agent. Be concrete and "
                        "self-contained — the sub-agent does not see the parent's "
                        "transcript."
                    ),
                },
                "tasks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Alternative to `task`: independent task chunks to run "
                        "in PARALLEL (one sub-agent each, bounded pool). Results "
                        "return index-ordered with per-chunk status — failed "
                        "chunks don't fail the batch. Read/analyze work only; "
                        "chunks share the workspace, so no concurrent writes."
                    ),
                },
                "context_bundle": {
                    "type": "string",
                    "description": (
                        "Optional. Additional context the sub-agent needs that "
                        "wouldn't fit in `task` (e.g., a snippet of code to analyze, "
                        "a list of file paths). Prepended to the task (every chunk "
                        "when using `tasks`)."
                    ),
                },
            },
            required=[],
        )

    def execute(self, input: dict[str, Any]) -> str:
        task = input.get("task")
        tasks = input.get("tasks")
        if task is not None and tasks is not None:
            raise ToolError("pass either `task` or `tasks`, not both")

        context_bundle = input.get("context_bundle")
        if context_bundle is not None and not isinstance(context_bundle, str):
            raise ToolError("`context_bundle` must be a string when provided")

        parent_sid = current_session_id() or ""
        parent_tid = current_turn_id()

        # ── Batch path (0029): settles with partials, never raises for
        #    per-chunk failure. ToolError only for schema errors and total
        #    denial (quota exhausted / circuit tripped → nothing ran).
        if tasks is not None:
            if not isinstance(tasks, list) or not tasks:
                raise ToolError("`tasks` must be a non-empty list of strings")
            clean = [str(t).strip() for t in tasks]
            if any(not t for t in clean):
                raise ToolError("`tasks` entries must be non-empty strings")

            batch = self._runner.dispatch_many(
                self._spec.name,
                clean,
                context_bundle=context_bundle if context_bundle else None,
                parent_session_id=parent_sid,
                parent_turn_id=parent_tid,
            )
            if batch.granted == 0:
                raise ToolError(
                    f"sub-agent {self._spec.name} batch denied: "
                    f"{batch.denied_reason}"
                )
            return batch.to_tool_result()

        # ── Single path: unchanged contract — non-ok raises ToolError.
        task = str(task or "").strip()
        if not task:
            raise ToolError("`task` is required and must be non-empty")

        result = self._runner.dispatch(
            self._spec.name,
            task,
            context_bundle=context_bundle if context_bundle else None,
            parent_session_id=parent_sid,
            parent_turn_id=parent_tid,
        )

        if result.status == "ok":
            return result.to_tool_result()

        # Non-OK statuses surface as ToolError so the parent agent's loop
        # treats them as tool failures and can recover.
        raise ToolError(
            f"sub-agent {self._spec.name} {result.status}: {result.error_message}"
        )
