"""Read a Dogma benchmark trial and account for its Codex sessions."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel
from pydantic import Field
from pydantic import NonNegativeInt
from pydantic import ValidationError

from slop_code.agent_runner.models import AgentError
from slop_code.agent_runner.models import UsageTracker
from slop_code.common.llms import APIPricing
from slop_code.common.llms import TokenUsage


class _Usage(BaseModel):
    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0
    cached_input_tokens: NonNegativeInt = 0
    reasoning_output_tokens: NonNegativeInt = 0

    def tokens(self) -> TokenUsage:
        return TokenUsage(
            input=self.input_tokens,
            output=self.output_tokens,
            cache_read=self.cached_input_tokens,
            reasoning=self.reasoning_output_tokens,
        )


class _Stage(BaseModel):
    stage: str
    usage: _Usage | None = None


class _Observation(BaseModel):
    outcome: str
    detail: str = ""


class _Result(BaseModel):
    workflow: str
    status: str
    exit_code: int
    error: str | None = None
    usage: _Usage | None = None
    stages: list[_Stage] = Field(default_factory=list)
    observed: dict[str, _Observation] = Field(default_factory=dict)


def record_result(
    out_dir: Path,
    *,
    workflow: str,
    usage: UsageTracker,
    pricing: APIPricing | None,
) -> None:
    """Charge each Codex session once, including work before a trial failed."""
    try:
        result = _Result.model_validate_json(
            (out_dir / "result.json").read_bytes(), strict=True
        )
    except (OSError, ValidationError) as exc:
        raise AgentError(f"Cannot read Dogma result.json: {exc}") from exc

    if result.workflow != workflow:
        raise AgentError(
            f"Expected Dogma workflow {workflow}, got {result.workflow}"
        )

    # Price each session separately for models with prompt-size pricing tiers.
    # Only Codex sessions have a usage key, which can be null.
    sessions = [
        stage.usage
        for stage in result.stages
        if "usage" in stage.model_fields_set
    ]
    if not sessions and result.usage is not None:
        sessions = [result.usage]
    for session in sessions:
        tokens = session.tokens() if session else TokenUsage()
        usage.step(pricing.get_cost(tokens) if pricing else 0.0, tokens)

    if result.status != "completed" or result.exit_code != 0:
        raise AgentError(
            f"Dogma {result.status} (exit {result.exit_code}): "
            f"{result.error or 'unexpected trial result'}"
        )

    # Strict proof policy can skip implementation with exit 0. Other check
    # failures still leave an implementation for SCBench to grade.
    if workflow == "enforced":
        implementation = result.observed.get("implementation")
        if implementation is None:
            raise AgentError("Dogma result.json missing implementation outcome")
        if implementation.outcome != "completed":
            raise AgentError(
                "Dogma did not complete implementation: "
                f"{implementation.detail or implementation.outcome}"
            )
