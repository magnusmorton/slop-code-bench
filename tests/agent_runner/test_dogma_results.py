from __future__ import annotations

import json
from pathlib import Path

import pytest

from slop_code.agent_runner.agents.dogma.results import record_result
from slop_code.agent_runner.models import AgentError
from slop_code.agent_runner.models import UsageTracker
from slop_code.common.llms import APIPricing
from slop_code.common.llms import APIPricingTier
from slop_code.common.llms import TokenUsage


def _write_report(directory: Path, **fields: object) -> None:
    report = {"workflow": "enforced", "status": "completed", "exit_code": 0}
    (directory / "result.json").write_text(
        json.dumps(report | fields), encoding="utf-8"
    )


def test_accounts_per_session_and_accepts_failed_checks(tmp_path: Path) -> None:
    _write_report(
        tmp_path,
        usage={"input_tokens": 150, "output_tokens": 40},
        stages=[
            {
                "stage": "specify",
                "usage": {
                    "input_tokens": 80,
                    "cached_input_tokens": 20,
                    "output_tokens": 30,
                    "reasoning_output_tokens": 12,
                },
            },
            {"stage": "proofs", "commands": []},
            {
                "stage": "implement",
                "usage": {"input_tokens": 70, "output_tokens": 10},
            },
            {"stage": "tests", "commands": []},
        ],
        observed={
            "proofs": {"outcome": "failed"},
            "tests": {"outcome": "failed"},
            "implementation": {"outcome": "completed"},
        },
    )
    usage = UsageTracker()
    pricing = APIPricing(
        input=10,
        prompt_tiers=[
            APIPricingTier(
                max_input_tokens=100, input=2, output=4, cache_read=0.5
            )
        ],
    )
    record_result(tmp_path, workflow="enforced", usage=usage, pricing=pricing)

    assert usage.steps == 2
    assert usage.net_tokens == TokenUsage(
        input=150, output=40, cache_read=20, reasoning=12
    )
    assert usage.current_tokens == TokenUsage(input=70, output=10)
    assert usage.cost == pytest.approx((130 * 2 + 20 * 0.5 + 40 * 4) / 1e6)


@pytest.mark.parametrize("workflow", ["vanilla", "prompt"])
def test_supports_unreported_tokens(tmp_path: Path, workflow: str) -> None:
    _write_report(
        tmp_path, workflow=workflow, stages=[{"stage": workflow, "usage": None}]
    )
    usage = UsageTracker()
    record_result(tmp_path, workflow=workflow, usage=usage, pricing=None)
    assert usage.steps == 1
    assert usage.net_tokens == TokenUsage()


def test_strict_skip_is_an_error_even_on_exit_zero(tmp_path: Path) -> None:
    _write_report(
        tmp_path,
        proof_policy="strict",
        usage={"input_tokens": 12},
        observed={
            "implementation": {
                "outcome": "not_checked",
                "detail": "strict proof policy",
            }
        },
    )
    usage = UsageTracker()
    with pytest.raises(AgentError, match="strict proof policy"):
        record_result(tmp_path, workflow="enforced", usage=usage, pricing=None)
    assert usage.net_tokens.input == 12


@pytest.mark.parametrize(
    ("status", "code"),
    [("timeout", 124), ("codex_failed", 0), ("completed", 2)],
)
def test_failed_trials_keep_usage(
    tmp_path: Path, status: str, code: int
) -> None:
    _write_report(
        tmp_path,
        status=status,
        exit_code=code,
        error="runner diagnostic",
        stages=[{"stage": "specify", "usage": {"output_tokens": 42}}],
    )
    usage = UsageTracker()
    with pytest.raises(AgentError, match="runner diagnostic"):
        record_result(tmp_path, workflow="enforced", usage=usage, pricing=None)
    assert usage.net_tokens.output == 42


@pytest.mark.parametrize("content", [None, "{", "{}", "[]"])
def test_missing_or_invalid_report(tmp_path: Path, content: str | None) -> None:
    if content is not None:
        (tmp_path / "result.json").write_text(content, encoding="utf-8")
    with pytest.raises(AgentError, match="result.json"):
        record_result(
            tmp_path, workflow="enforced", usage=UsageTracker(), pricing=None
        )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"workflow": "vanilla"}, "Expected Dogma workflow"),
        ({"usage": {"input_tokens": -8}}, "result.json"),
        ({"exit_code": False}, "result.json"),
        ({}, "missing implementation"),
    ],
)
def test_invalid_enforced_report(
    tmp_path: Path, fields: dict[str, object], message: str
) -> None:
    _write_report(tmp_path, **fields)
    with pytest.raises(AgentError, match=message):
        record_result(
            tmp_path, workflow="enforced", usage=UsageTracker(), pricing=None
        )
