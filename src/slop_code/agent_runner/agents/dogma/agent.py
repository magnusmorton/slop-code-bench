"""Run one unattended Dogma trial for each SCBench checkpoint."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Literal

from jinja2 import Template
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator

from slop_code.agent_runner.agent import Agent
from slop_code.agent_runner.agent import AgentConfigBase
from slop_code.agent_runner.agents.dogma.image import DOCKER_TEMPLATE
from slop_code.agent_runner.agents.dogma.image import docker_context
from slop_code.agent_runner.agents.dogma.image import image_digest
from slop_code.agent_runner.agents.dogma.results import record_result
from slop_code.agent_runner.credentials import CredentialType
from slop_code.agent_runner.credentials import ProviderCredential
from slop_code.agent_runner.models import AgentError
from slop_code.agent_runner.models import AgentSetupError
from slop_code.agent_runner.registry import register_agent
from slop_code.common.llms import ModelDefinition
from slop_code.common.llms import ThinkingPreset
from slop_code.execution import DockerEnvironmentSpec
from slop_code.execution import RuntimeResult
from slop_code.execution import Session


class DogmaConfig(AgentConfigBase):
    """Settings for Dogma's benchmarks/codex.py and its Codex CLI."""

    type: Literal["dogma"] = "dogma"
    version: str
    docker_template: Path = DOCKER_TEMPLATE
    repo: Path = Field(
        default_factory=lambda: Path(os.environ.get("DOGMA_REPO", "../dogma")),
        validate_default=True,
    )
    workflow: Literal["vanilla", "prompt", "enforced"] = "enforced"
    proof_policy: Literal["best-effort", "strict"] = "best-effort"
    timeout: int = Field(default=3600, gt=0)
    test_command: list[str] | None = None

    @field_validator("repo")
    @classmethod
    def _resolve_repo(cls, path: Path) -> Path:
        return path.expanduser().resolve()

    @model_validator(mode="after")
    def _validate_options(self) -> DogmaConfig:
        if self.proof_policy == "strict" and self.workflow != "enforced":
            raise ValueError("Strict proof policy requires workflow=enforced")
        command = self.test_command
        if command is not None and (
            not command
            or not command[0].strip()
            or any("\0" in a for a in command)
        ):
            raise ValueError("test_command must be a nonempty argv list")
        return self

    def get_image(self, env_name: str) -> str:
        digest = image_digest(self.repo, self.docker_template)
        return f"{super().get_image(env_name)}-{digest}"

    def get_docker_context(self) -> dict[str, Path]:
        return docker_context(self.repo)

    def get_docker_file(self, base_image: str) -> str:
        return Template(self.docker_template.read_text()).render(
            base_image=base_image, version=self.version
        )


class DogmaAgent(Agent):
    """Keep the evolving solution in the session and trial logs outside it."""

    # Enforced workspaces reject links, including a conventional .venv.
    uses_resume_commands = False

    def __init__(
        self,
        config: DogmaConfig,
        model: ModelDefinition,
        credential: ProviderCredential,
        problem_name: str,
        verbose: bool,  # noqa: FBT001
        image: str | None,
        effort: ThinkingPreset | None,
    ) -> None:
        super().__init__(
            "dogma", problem_name, config.cost_limits, model.pricing, verbose
        )
        self.config = config
        self.model = model.get_model_slug(credential.provider)
        self.credential = credential
        self.image = image
        self.effort = effort
        self._session: Session | None = None
        self._temp: tempfile.TemporaryDirectory[str] | None = None
        self._mounts: dict[str, dict[str, str] | str] = {}
        self._env: dict[str, str] = {}
        self._attempts: list[Path] = []
        self._task: str | None = None

    @classmethod
    def _from_config(
        cls,
        config: AgentConfigBase,
        model: ModelDefinition,
        credential: ProviderCredential,
        problem_name: str,
        verbose: bool,  # noqa: FBT001
        image: str | None,
        thinking_preset: ThinkingPreset | None = None,
        thinking_max_tokens: int | None = None,
    ) -> DogmaAgent:
        if not isinstance(config, DogmaConfig):
            raise TypeError("Expected DogmaConfig")
        if credential.provider not in {"codex_auth", "openai"}:
            raise ValueError("Dogma requires codex_auth or openai credentials")
        if thinking_preset is None and thinking_max_tokens is None:
            thinking_preset, thinking_max_tokens = model.get_thinking_config(
                "codex"
            )
        if thinking_max_tokens is not None:
            raise ValueError("Dogma requires a reasoning effort preset")
        return cls(
            config,
            model,
            credential,
            problem_name,
            verbose,
            image,
            thinking_preset,
        )

    def setup(self, session: Session) -> None:
        self._session = session
        self._temp = tempfile.TemporaryDirectory(prefix="scbench-dogma-")
        host = Path(self._temp.name).resolve()
        if isinstance(session.spec, DockerEnvironmentSpec):
            if not self.image:
                raise AgentSetupError("Missing Dogma Docker image")
            self._root = Path("/tmp/dogma-trial")  # noqa: S108
            self._mounts[str(host)] = {"bind": str(self._root), "mode": "rw"}
            self._env["HOME"] = "/tmp/agent_home"  # noqa: S108
            self._runner = Path("/opt/dogma/benchmarks/codex.py")
            self._python = "python3"
        else:
            self._root = host
            self._runner = self.config.repo / "benchmarks/codex.py"
            if not self._runner.is_file():
                raise AgentSetupError(
                    f"Missing {self._runner}. Set DOGMA_REPO to a Dogma checkout."
                )
            self._python = sys.executable
            self._env["DOGMA_REPO"] = str(self.config.repo)
            path = session.spec.get_full_env({}).get("PATH", os.defpath)
            self._env["PATH"] = f"{host}/venv/bin{os.pathsep}{path}"

        venv = self._root / "venv"
        self._env["VIRTUAL_ENV"] = str(venv)
        self._env["CODEX_HOME"] = str(self._root / "codex")
        self._prepare_environment([self._python, "-m", "venv", str(venv)])
        # A resumed snapshot can already declare solution dependencies.
        if (session.working_dir / "requirements.txt").is_file():
            self._prepare_environment(
                [str(venv / "bin/pip"), "install", "-r", "requirements.txt"]
            )

        # Keep credentials out of docker run arguments and saved artifacts.
        auth = self.credential.value
        if self.credential.credential_type == CredentialType.ENV_VAR:
            auth = json.dumps({"OPENAI_API_KEY": auth})
        auth_file = host / "codex/auth.json"
        auth_file.parent.mkdir(mode=0o700)
        auth_file.write_text(auth, encoding="utf-8")
        auth_file.chmod(0o600)

    def _prepare_environment(self, argv: list[str]) -> None:
        result = self._execute(argv, stdin=None, timeout=300)
        if result.timed_out or result.exit_code:
            raise AgentSetupError(
                f"Cannot prepare Dogma environment ({result.exit_code}): "
                f"{result.stderr[-1024:]}"
            )

    def _execute(
        self, argv: list[str], *, stdin: str | None, timeout: int
    ) -> RuntimeResult:
        if self._session is None:
            raise AgentSetupError("Call setup before running Dogma")
        runtime = self._session.exec(
            shlex.join(argv),
            mounts=self._mounts,
            image=self.image,
            disable_setup=True,
        )
        try:
            return runtime.execute(env=self._env, stdin=stdin, timeout=timeout)
        finally:
            runtime.cleanup()

    def _command(self, out: Path) -> list[str]:
        command = [
            self._python,
            "-B",
            str(self._runner),
            "--workspace",
            ".",
            "--task",
            "-",
            "--out",
            str(out),
            "--model",
            self.model,
            "--workflow",
            self.config.workflow,
            "--timeout-secs",
            str(self.config.timeout),
        ]
        if self.config.workflow == "enforced":
            command.extend(["--proof-policy", self.config.proof_policy])
        if self.effort and self.effort not in {"none", "disabled"}:
            command.extend(["--reasoning-effort", self.effort])
        if self.config.test_command:
            command.extend(
                ["--test-command", json.dumps(self.config.test_command)]
            )
        return command

    def run(self, task: str) -> None:
        if self._temp is None:
            raise AgentSetupError("Call setup before running Dogma")
        self._task = task
        # The wrapper creates --out itself and requires a fresh path.
        attempt = Path(tempfile.mkdtemp(dir=self._temp.name))
        self._attempts.append(attempt)
        result = self._execute(
            self._command(self._root / attempt.name / "dogma"),
            stdin=task,
            # Let Dogma stop its children and write a timeout report first.
            timeout=self.config.timeout + 30,
        )
        (attempt / "stdout.json").write_text(result.stdout, encoding="utf-8")
        (attempt / "stderr.log").write_text(result.stderr, encoding="utf-8")
        if result.timed_out:
            raise AgentError("Dogma process timed out")
        out = attempt / "dogma"
        if result.exit_code and not (out / "result.json").is_file():
            raise AgentError(
                f"Dogma exited with {result.exit_code}: {result.stderr[-1024:]}"
            )
        record_result(
            out,
            workflow=self.config.workflow,
            usage=self.usage,
            pricing=self.pricing,
        )
        if result.exit_code:
            raise AgentError(f"Dogma exited with {result.exit_code}")
        if self.cost_limits.is_above_limits(self.usage, self.prior_cost):
            raise AgentError("Dogma exceeded configured usage limits")

    def retry(self) -> None:
        # Dogma sessions are ephemeral. A retry needs the original spec.
        if self._task is None:
            raise AgentError("No Dogma task to retry")
        if self.cost_limits.is_above_limits(self.usage, self.prior_cost):
            raise AgentError("Dogma exceeded configured usage limits")
        self.run(self._task)

    def save_artifacts(self, path: Path) -> None:
        for index, attempt in enumerate(self._attempts, start=1):
            dest = (
                path
                if attempt == self._attempts[-1]
                else path / f"attempt-{index}"
            )
            shutil.copytree(attempt, dest, dirs_exist_ok=True, symlinks=True)

    def reset(self) -> None:
        self._task = None
        for attempt in self._attempts:
            shutil.rmtree(attempt)
        self._attempts.clear()

    def cleanup(self) -> None:
        self._session = None
        self._attempts.clear()
        self._mounts.clear()
        self._env.clear()
        self._task = None
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None


register_agent("dogma", DogmaAgent)
