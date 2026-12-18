"""Exercise Dogma's checkpoint adapter without running a live Codex session."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from slop_code.agent_runner import Agent
from slop_code.agent_runner import build_agent_config
from slop_code.agent_runner.agents.dogma import DogmaAgent
from slop_code.agent_runner.agents.dogma import DogmaConfig
from slop_code.agent_runner.credentials import CredentialType
from slop_code.agent_runner.credentials import ProviderCredential
from slop_code.common.llms import APIPricing
from slop_code.common.llms import ModelDefinition
from slop_code.entrypoints.config.loader import load_run_config
from slop_code.execution import DockerConfig
from slop_code.execution import DockerEnvironmentSpec
from slop_code.execution import LocalEnvironmentSpec
from slop_code.execution import RuntimeResult
from slop_code.execution import Session


@pytest.fixture
def config(tmp_path: Path) -> DogmaConfig:
    run = load_run_config(
        cli_flags={"agent": "dogma"},
        cli_overrides=[f"agent.repo={tmp_path / 'dogma repo'}"],
    )
    config = build_agent_config(run.agent)
    assert isinstance(config, DogmaConfig)
    assert config.repo == (tmp_path / "dogma repo").resolve()
    assert config.cost_limits.max_retries == 0
    return config


@pytest.fixture
def model() -> ModelDefinition:
    return ModelDefinition(
        internal_name="test-model",
        provider="openai",
        provider_slugs={"openai": "test-slug"},
        pricing=APIPricing(input=1),
        agent_specific={"codex": {"thinking": "low"}},
    )


@pytest.fixture
def api_key() -> ProviderCredential:
    return ProviderCredential(
        provider="openai",
        credential_type=CredentialType.ENV_VAR,
        source="OPENAI_API_KEY",
        destination_key="OPENAI_API_KEY",
        value="dummy-key",
    )


def test_factory_rejects_unsupported_credentials_and_token_budgets(
    config: DogmaConfig, model: ModelDefinition, api_key: ProviderCredential
) -> None:
    with pytest.raises(ValueError, match="reasoning effort"):
        Agent.from_config(
            config,
            model,
            api_key,
            "toy",
            verbose=False,
            image=None,
            thinking_max_tokens=500,
        )
    other = api_key.model_copy(update={"provider": "anthropic"})
    with pytest.raises(ValueError, match="credentials"):
        Agent.from_config(
            config, model, other, "toy", verbose=False, image=None
        )


@pytest.mark.parametrize(
    "options",
    [
        {"proof_policy": "strict", "workflow": "prompt"},
        {"version": ""},
        {"timeout": 0},
        {"test_command": []},
        {"test_command": [" "]},
        {"test_command": ["python", "test\0name"]},
    ],
)
def test_invalid_options(
    config: DogmaConfig, options: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        build_agent_config(config.model_dump() | options)


RUNNER = """
import json
import os
import sys
from pathlib import Path

args = dict(zip(sys.argv[1::2], sys.argv[2::2], strict=True))
assert args["--task"] == "-"
workspace = Path(args["--workspace"]).resolve()
out = Path(args["--out"])
assert not out.is_relative_to(workspace)
out.mkdir()
auth = Path(os.environ["CODEX_HOME"]) / "auth.json"
assert json.loads(auth.read_text()) == {"OPENAI_API_KEY": "dummy-key"}
assert auth.stat().st_mode & 0o077 == 0
assert (Path(os.environ["VIRTUAL_ENV"]) / "bin/python").is_file()
with (workspace / "solution.txt").open("a") as f:
    f.write(sys.stdin.read())
(out / "args.json").write_text(json.dumps(args))
(out / "result.json").write_text(json.dumps({
    "workflow": args["--workflow"], "status": "completed", "exit_code": 0,
    "usage": {"input_tokens": 100},
    "observed": {"implementation": {"outcome": "completed"}},
}))
"""


def test_local_checkpoints_keep_solution_and_charge_net_limit(
    config: DogmaConfig,
    model: ModelDefinition,
    api_key: ProviderCredential,
    tmp_path: Path,
) -> None:
    runner = config.repo / "benchmarks/codex.py"
    runner.parent.mkdir(parents=True)
    runner.write_text(RUNNER)
    config.test_command = ["python", "file with 'quotes'.py"]
    config.cost_limits.net_cost_limit = 0.00015
    config.cost_limits.max_retries = 1
    agent = Agent.from_config(
        config,
        model,
        api_key,
        "toy",
        verbose=False,
        image=None,
        thinking_preset="high",
    )
    assert isinstance(agent, DogmaAgent)
    spec = LocalEnvironmentSpec(type="local", name="test")
    with Session.from_environment_spec(
        spec, None, is_agent_infer=True
    ) as session:
        try:
            agent.setup(session)
            task = "Café\nUse 'quotes' and $HOME.\n"
            first = agent.run_checkpoint(task)
            assert not first.had_error, first.error_message
            agent.save_artifacts(tmp_path / "first")
            agent.finish_checkpoint()
            second = agent.run_checkpoint("Extend it.")
            assert second.had_error
            assert "usage limits" in (second.error_message or "")
            assert second.usage.net_tokens.input == 100
            agent.save_artifacts(tmp_path / "second")
            session.finish_checkpoint(tmp_path / "snapshot")
        finally:
            agent.cleanup()

    snapshot = tmp_path / "snapshot"
    assert list(snapshot.iterdir()) == [snapshot / "solution.txt"]
    assert (snapshot / "solution.txt").read_text() == task + "Extend it."
    outputs = set()
    for directory in (tmp_path / "first", tmp_path / "second"):
        args = json.loads((directory / "dogma/args.json").read_text())
        assert args["--model"] == "test-slug"
        assert args["--reasoning-effort"] == "high"
        assert args["--proof-policy"] == "best-effort"
        assert json.loads(args["--test-command"]) == config.test_command
        outputs.add(args["--out"])
        for path in directory.rglob("*"):
            if path.is_file():
                assert b"dummy-key" not in path.read_bytes()
    assert len(outputs) == 2
    assert all(not Path(out).exists() for out in outputs)


def test_docker_retries_original_task_and_keeps_timeout_logs(
    config: DogmaConfig, model: ModelDefinition, tmp_path: Path
) -> None:
    config.workflow = "vanilla"
    config.timeout = 23
    config.cost_limits.max_retries = 1
    credential = ProviderCredential(
        provider="codex_auth",
        credential_type=CredentialType.FILE,
        source="auth.json",
        destination_key="",
        value='{"token": "dummy-token"}',
    )
    agent = Agent.from_config(
        config, model, credential, "toy", verbose=False, image="dogma-image"
    )
    session = MagicMock(spec=Session)
    session.spec = DockerEnvironmentSpec(
        type="docker", name="test", docker=DockerConfig(image="base")
    )
    session.working_dir = tmp_path
    (tmp_path / "requirements.txt").write_text("example-dependency")
    runtime = session.exec.return_value
    success = RuntimeResult(
        exit_code=0,
        stdout="",
        stderr="",
        setup_stdout="",
        setup_stderr="",
        timed_out=False,
        elapsed=0,
    )
    timeout = success.model_copy(update={"timed_out": True, "stderr": "slow"})
    runtime.execute.side_effect = [success, success, timeout, timeout]
    try:
        agent.setup(session)
        result = agent.run_checkpoint("Original spec")
        assert result.had_error and "timed out" in (result.error_message or "")
        _, install, first, second = session.exec.call_args_list
        assert first.kwargs["disable_setup"]
        assert first.kwargs["image"] == "dogma-image"
        ((host, mount),) = first.kwargs["mounts"].items()
        root = Path(mount["bind"])
        assert mount["mode"] == "rw"
        assert shlex.split(install.args[0]) == [
            str(root / "venv/bin/pip"),
            "install",
            "-r",
            "requirements.txt",
        ]
        assert (Path(host) / "codex/auth.json").read_text() == credential.value
        assert "dummy-token" not in str(session.mock_calls)
        assert first.args != second.args
        argv = shlex.split(second.args[0])
        assert "/opt/dogma/benchmarks/codex.py" in argv
        assert Path(argv[argv.index("--out") + 1]).is_relative_to(root)
        assert "--proof-policy" not in argv
        assert argv[argv.index("--reasoning-effort") + 1] == "low"
        assert argv[argv.index("--timeout-secs") + 1] == "23"
        for call in runtime.execute.call_args_list[2:]:
            assert call.kwargs["stdin"] == "Original spec"
            assert call.kwargs["timeout"] > config.timeout
            assert call.kwargs["env"]["CODEX_HOME"] == str(root / "codex")
        assert runtime.cleanup.call_count == 4
        agent.save_artifacts(tmp_path / "artifacts")
    finally:
        agent.cleanup()
    assert not Path(host).exists()
    assert (tmp_path / "artifacts/attempt-1/stderr.log").read_text() == "slow"
    assert (tmp_path / "artifacts/stderr.log").read_text() == "slow"
    assert not list((tmp_path / "artifacts").rglob("auth.json"))
