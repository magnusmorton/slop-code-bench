# Dogma

The [Dogma agent](../../../configs/agents/dogma.yaml) runs
`benchmarks/codex.py` once per checkpoint. SCBench supplies the rendered
prompt on stdin, maintains the solution workspace across checkpoints, and
grades each snapshot independently. Each trial starts fresh Codex sessions.

## Run a problem

From the SCBench checkout, use a sibling `../dogma` checkout containing the
unattended runner, or set `DOGMA_REPO` to its absolute path. The
[example run](../../../configs/runs/dogma.yaml) uses the Codex login in
`~/.codex/auth.json` and runs every checkpoint of `circuit_eval`.

```sh
uv sync --python 3.12
uv run slop-code sync v1.0
uv run slop-code run --config configs/runs/dogma.yaml
```

The default environment uses Docker. SCBench builds a Linux checker from the
local Dogma source, installs Lean 4.35.0 and the configured Codex CLI version,
and mounts a private directory for each problem. The Docker host must allow
Codex's nested sandbox to run. Changes to the packaged Dogma files invalidate
the image cache.

For local execution, install Codex on PATH and Lean 4.35.0 under Elan.
Prebuild Dogma to keep compilation outside the trial. Use a trusted,
disposable host since generated code, tests and adapters run with your
permissions and `local-py` inherits your environment.

```sh
export DOGMA_REPO="$(cd ../dogma && pwd)"
cargo build --locked --manifest-path "$DOGMA_REPO/Cargo.toml"
export DOGMA_BIN="$DOGMA_REPO/target/debug/dogma"
uv run slop-code run --config configs/runs/dogma.yaml --environment local-py
```

You can also select the agent directly. To use `OPENAI_API_KEY`, replace
`codex_auth` with `openai` in the model argument.

```sh
uv run slop-code run --agent dogma --model codex_auth/gpt-6.2-sol \
  --problem circuit_eval thinking=medium agent.workflow=prompt save_dir=outputs/prompt
```

## Compare workflows

Use separate output directories for each comparison. Keep the model,
thinking preset, time limit, prompt, problem catalog and environment fixed.

| CLI overrides | Behaviour |
| --- | --- |
| `agent.workflow=vanilla` | Codex receives the original SCBench task. |
| `agent.workflow=prompt` | A single Codex session follows Dogma's unattended instructions and reports its checks. |
| `agent.workflow=enforced agent.proof_policy=best-effort` | Default. Dogma controls verification, repairs and testing. Implementation can proceed after failed or unavailable verification. |
| `agent.workflow=enforced agent.proof_policy=strict` | A failed proof gate skips implementation. SCBench records an agent error and stops that problem. |

`agent.timeout=3600` sets a one-hour deadline for the whole checkpoint,
including all stages. Cost and step limits are checked after the runner
returns. A step counts one Codex session reporting usage. Outer retries
default to zero because Dogma manages repairs internally.

The agent keeps a Python virtual environment outside the workspace and
restores dependencies from `requirements.txt` on resume. Enforced trials
require regular files without links. If a project has a fixed public test
command, set `test_command` in the agent YAML to a list of literal arguments.
Otherwise enforced mode uses the command proposed by Codex. Keep SCBench's
grading tests separate.

## Inspect a checkpoint

- `agent/dogma/result.json` contains trial status, usage, stage paths and
  checks. In enforced mode compare `first` with `observed` to inspect repairs.
- `snapshot/` contains the submitted files, including generated models and
  tests. These can contribute to whole-tree quality metrics.
- `evaluation.json` contains SCBench's independent correctness results.
  A completed Dogma trial can still fail these tests.

Treat saved artifacts as private. They can include source, prompts, command
output and diagnostics.
