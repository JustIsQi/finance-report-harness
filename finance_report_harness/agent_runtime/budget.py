"""Step, wall-clock, crop, and token budget accounting for AgentTool sessions."""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Mapping, Optional


class SessionBudget:
    """Bounded resource tracker for one multi-turn agent extraction session."""

    def __init__(
        self,
        max_steps: int = 20,
        max_wall_seconds: float = 300.0,
        max_crops: int = 6,
        max_total_tokens: int = 120_000,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_steps < 0:
            raise ValueError("max_steps must be non-negative")
        if not math.isfinite(max_wall_seconds) or max_wall_seconds < 0:
            raise ValueError("max_wall_seconds must be finite and non-negative")
        if max_crops < 0:
            raise ValueError("max_crops must be non-negative")
        if max_total_tokens < 0:
            raise ValueError("max_total_tokens must be non-negative")

        self.max_steps = int(max_steps)
        self.max_wall_seconds = float(max_wall_seconds)
        self.max_crops = int(max_crops)
        self.max_total_tokens = int(max_total_tokens)
        self._clock = clock
        self.started_at = float(clock())

        self.steps_used = 0
        self.crops_used = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.llm_calls = 0

    def elapsed_seconds(self) -> float:
        return max(0.0, float(self._clock()) - self.started_at)

    def remaining_wall_seconds(self) -> float:
        return max(0.0, self.max_wall_seconds - self.elapsed_seconds())

    def deadline_monotonic(self) -> float:
        """Return the session's wall-clock deadline in ``time.monotonic()`` coordinates."""
        if self._clock is time.monotonic:
            return self.started_at + self.max_wall_seconds
        return time.monotonic() + self.remaining_wall_seconds()

    def remaining_steps(self) -> int:
        return max(0, self.max_steps - self.steps_used)

    def remaining_crops(self) -> int:
        return max(0, self.max_crops - self.crops_used)

    def remaining_tokens(self) -> int:
        return max(0, self.max_total_tokens - self.total_tokens)

    def exhausted_reason(self) -> Optional[str]:
        """Return the first exhausted budget dimension, or None if budget remains."""
        if self.steps_used >= self.max_steps:
            return "max_steps"
        if self.elapsed_seconds() >= self.max_wall_seconds:
            return "max_wall_seconds"
        if self.total_tokens >= self.max_total_tokens:
            return "max_total_tokens"
        return None

    def can_step(self) -> bool:
        """Whether the session may start another LLM turn."""
        return self.exhausted_reason() is None

    def record_step(self, count: int = 1) -> None:
        if count < 0:
            raise ValueError("step count must be non-negative")
        self.steps_used += int(count)

    def can_crop(self) -> bool:
        """Whether the session may render another visual PDF crop."""
        return (
            self.crops_used < self.max_crops
            and self.elapsed_seconds() < self.max_wall_seconds
        )

    def record_crop(self, count: int = 1) -> None:
        if count < 0:
            raise ValueError("crop count must be non-negative")
        self.crops_used += int(count)

    def record_usage(self, usage: Optional[Mapping[str, Any]]) -> None:
        """Accumulate token usage returned by an LLM call."""
        self.llm_calls += 1
        if not isinstance(usage, Mapping):
            return
        prompt_tokens = max(0, int(usage.get("prompt_tokens") or 0))
        completion_tokens = max(0, int(usage.get("completion_tokens") or 0))
        raw_total = usage.get("total_tokens")
        if raw_total is None:
            total_tokens = prompt_tokens + completion_tokens
        else:
            total_tokens = max(0, int(raw_total))
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        self.total_tokens += total_tokens

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable accounting snapshot."""
        return {
            "steps_used": self.steps_used,
            "max_steps": self.max_steps,
            "crops_used": self.crops_used,
            "max_crops": self.max_crops,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "max_total_tokens": self.max_total_tokens,
            "llm_calls": self.llm_calls,
            "elapsed_seconds": round(self.elapsed_seconds(), 3),
            "max_wall_seconds": self.max_wall_seconds,
            "exhausted_reason": self.exhausted_reason(),
        }
