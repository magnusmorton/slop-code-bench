"""Check the Dogma build context without a Docker daemon or Dogma installation."""

from __future__ import annotations

import tarfile
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from docker.errors import ImageNotFound
from git import Repo

from slop_code.agent_runner.agents.dogma import DogmaConfig
from slop_code.agent_runner.agents.dogma import image
from slop_code.agent_runner.models import AgentCostLimits
from slop_code.entrypoints.commands.common import build_agent_docker
from slop_code.execution import DockerEnvironmentSpec
from slop_code.execution.docker_runtime import DockerConfig


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for name in (*image._REQUIRED, "src/backend/audit.lean"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    with Repo.init(tmp_path) as repo:
        repo.index.add([*image._REQUIRED, "src/backend/audit.lean"])
    return tmp_path


def test_agent_build_sends_only_dogma_sources(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOGMA_REPO", str(checkout))
    agent = DogmaConfig(
        version="0.178.0",
        cost_limits=AgentCostLimits(cost_limit=0, net_cost_limit=0),
    )
    environment = DockerEnvironmentSpec(
        type="docker", name="test", docker=DockerConfig(image="python")
    )
    for name in ("out/report.json", "src/untracked.rs", "benchmarks/.env"):
        path = checkout / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("private")

    client = MagicMock()
    client.images.get.side_effect = ImageNotFound("uncached")
    client.images.build.return_value = (MagicMock(), [])
    with (
        patch("docker.from_env", return_value=client),
        patch("slop_code.execution.docker_runtime.build_base_image"),
    ):
        tag = build_agent_docker(agent, environment)

    request = client.images.build.call_args.kwargs
    assert tag == request["tag"]
    with tarfile.open(fileobj=request["fileobj"]) as context:
        assert set(context.getnames()) == {
            "Dockerfile",
            *image._REQUIRED,
            "src/backend/audit.lean",
        }
        dockerfile = context.extractfile("Dockerfile")
        assert dockerfile is not None
        assert b"@openai/codex@0.178.0" in dockerfile.read()

    (checkout / "benchmarks/codex.py").write_text("updated")
    assert tag != f"slop-code:{agent.get_image(environment.name)}"


def test_image_rejects_links_to_other_files(checkout: Path) -> None:
    runner = checkout / "benchmarks/codex.py"
    runner.unlink()
    runner.symlink_to(checkout / "Cargo.toml")
    with pytest.raises(ValueError, match="codex.py"):
        image.docker_context(checkout)
