"""SubAgentResult — the structured outcome of one dispatch.

The parent agent sees this serialized as JSON via `to_tool_result()`.
That string is the entire contribution to the parent's LLM context; the
child's transcript stays in its own session dir.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

ResultStatus = Literal["ok", "error", "timeout", "cancelled"]


@dataclass(frozen=True)
class SubAgentResult:
    """Frozen outcome of one sub-agent dispatch."""

    status: ResultStatus
    output: str                          # final assistant text or structured-output JSON string
    error_message: str | None
    child_session_id: str
    cost_usd: float
    turns: int
    tool_calls: int
    wallclock_s: float
    retries_attempted: int = 0           # transient retries the runner absorbed

    def to_tool_result(self) -> str:
        """Serialize as the string returned by the parent's tool call.

        Stable JSON shape — sub-agent authors and parent system prompts
        can rely on it. Use compact separators so it fits parent context
        efficiently.
        """
        return json.dumps(
            {
                "status": self.status,
                "output": self.output,
                "error": self.error_message,
                "child_session_id": self.child_session_id,
                "metrics": {
                    "cost_usd": self.cost_usd,
                    "turns": self.turns,
                    "tool_calls": self.tool_calls,
                    "wallclock_s": self.wallclock_s,
                    "retries_attempted": self.retries_attempted,
                },
            },
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class BatchResult:
    """Settled outcome of one dispatch_many fan-out (0029).

    `results` is index-ordered and always len == n_tasks — clamped chunks
    (quota) settle as `cancelled` with the clamp reason. The batch never
    raises for partial failure; partial failure is data.
    """

    batch_id: str
    results: list[SubAgentResult]        # index-ordered, len == n_tasks
    n_tasks: int
    granted: int                          # chunks that actually ran
    denied_reason: str | None
    total_cost_usd: float
    wallclock_s: float

    @property
    def n_clamped(self) -> int:
        return self.n_tasks - self.granted

    def counts(self) -> dict[str, int]:
        c = {"n_ok": 0, "n_error": 0, "n_timeout": 0, "n_cancelled": 0}
        for r in self.results:
            c[f"n_{r.status}"] += 1
        return c

    def to_tool_result(self) -> str:
        """The settled-batch JSON the parent's LLM sees (design 0029 D5)."""
        counts = self.counts()
        return json.dumps(
            {
                "status": "settled",
                "batch_id": self.batch_id,
                "results": [
                    {
                        "index": i,
                        "status": r.status,
                        "output": r.output,
                        "error": r.error_message,
                        "child_session_id": r.child_session_id,
                        "cost_usd": r.cost_usd,
                        "wallclock_s": r.wallclock_s,
                    }
                    for i, r in enumerate(self.results)
                ],
                "n_ok": counts["n_ok"],
                "n_failed": counts["n_error"] + counts["n_timeout"],
                "n_cancelled": counts["n_cancelled"],
                "n_clamped": self.n_clamped,
                "total_cost_usd": self.total_cost_usd,
                "wallclock_s": self.wallclock_s,
            },
            separators=(",", ":"),
        )
