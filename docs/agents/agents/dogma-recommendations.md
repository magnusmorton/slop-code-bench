# Dogma recommendations after the circuit_eval pilot

**Review the model's assumptions before requiring proofs.** In this pilot,
the generated Lean model and Python implementation shared a mistaken
assumption about one-bit vectors. Even a successful proof could have left
the benchmark failure in place.

## What the pilot showed

On 16 December 2026, vanilla Codex and Dogma's `prompt` workflow each ran
all eight checkpoints of `circuit_eval` locally with GPT-6.2 Sol, medium
reasoning and the `just-solve` prompt.

| Measure | Vanilla | Dogma prompt |
| --- | ---: | ---: |
| Final benchmark tests passed | 565/566 | 564/566 |
| Checkpoints passing all tests, including regressions | 4/8 | 3/8 |
| Checkpoints passing all newly introduced tests | 7/8 | 6/8 |
| Wall time | 23m 55s | 1h 13m 01s |
| Agent execution time | 21m 06s | 50m 23s |
| Output tokens | 56,304 | 133,214 |

One trial per workflow on one problem cannot establish whether Dogma
improves correctness. Two failures show where to focus the next experiment.

**Checkpoint 4 exposed an assumption inherited from checkpoint 3.**
The benchmark distinguishes a scalar `a` from an explicitly declared
one-bit vector `a[0:0]`. Both have width one. In three-valued mode, the
vector accepts the sized input `1'bX` and prints `X`. The Dogma submission
applied scalar input rules to both declarations. Vanilla kept track of
whether the declaration was a vector.

The generated Lean model expected `1'bX` to fail at width one. The trace
generator included that literal, but the adapter always rendered width
one as a scalar. The proof check failed and differential comparison was
skipped. Even if it had run, the adapter could never have exercised the
explicit vector declaration.

**Checkpoint 5 exposed a gap in coverage.** Both submissions failed the
BENCH error test on different inputs. Vanilla accepted an illegal literal.
Dogma reported a parse error where the benchmark expected a duplicate
definition error. All 16 Dogma declaration audits and 134 comparisons for
this checkpoint passed. The model checked isolated operations on tokenized
inputs and missed how the full parser chose which error to report.

## 1. Check the specification independently

These are proposed workflow changes. The existing runner options are
described in the [Dogma agent guide](dogma.md).

1. **Use an independent reviewer before implementation.** Give a fresh
   session the original requirements and ask it to derive examples and
   expected results before showing it the proposed model. Have it identify
   disagreements and cite the requirement behind each one.
2. **Audit assumptions at each checkpoint.** Record each assumption, its
   source, a plausible alternative and an example that distinguishes them.
   Revisit inherited assumptions when the problem adds new behavior.
   In this case, a rule about formatting one-bit outputs became a
   restriction on accepted inputs.
3. **Generate adversarial tests independently.** Give a separate test
   author the public requirements without the model or implementation.
   Include boundary cases and inputs with competing errors. Run these
   tests against the actual CLI. Keep SCBench grading tests private.
4. **Check what the model and adapters can represent.** Map each relevant
   distinction to a model input, a concrete program input and an expected
   observation. Flag any pair of distinct cases that becomes identical
   during conversion. Keep end-to-end tests for behavior outside the model.

For this pilot, verify that the adapter can emit both `input a` and
`input a[0:0]`. Exercise both with `X` and `1'bX`. For BENCH, test a
duplicate definition alone and together with a later syntax error.
Use these cases to diagnose the workflow, then evaluate its generality on
fresh problems.

## 2. Fix verification and snapshot overhead

- **Investigate Lean audit failures.** Checkpoints 1, 2 and 8 hit kernel
  audit rejections involving generated `_unsafe_rec` helpers. Reduce each
  to a small reproducer, check whether the model can use total definitions
  and add regression tests for the auditor. Keep the kernel checks intact.
  Checkpoint 4 had a separate Lean syntax error involving `prefix`. Run a
  final Lean compilation check after repairs.
- **Prebuild Dogma for local runs.** Follow the [local setup](dogma.md#run-a-problem)
  and export `DOGMA_BIN` in the shell that launches SCBench. This avoids
  the Cargo fallback building into the submitted workspace.
- **Keep generated binaries out of snapshots.** The prompt run spent
  about 18m 23s creating archives. Its final snapshot occupied about
  940 MiB, including 449 MiB under `target/`. Put rebuildable Rust and
  Lean artifacts outside the workspace or exclude them during archiving.
  Preserve sources, build scripts, traces and verification reports.
  Confirm that a restored snapshot can still be evaluated and its
  verification evidence reproduced.

## 3. Compare workflows before scaling up

Start with a fresh local trial using the same settings as the pilot.
Use a separate output directory for each workflow and repetition. Keep
the model, reasoning effort, prompt, catalog, environment and time budget
fixed. The [run config](../../../configs/runs/dogma.yaml) defaults to
Docker, so select `--environment local-py` to match this pilot.

| Order | CLI overrides | Question |
| --- | --- | --- |
| 1 | `agent.workflow=vanilla` | How much does the baseline vary across trials? |
| 2 | `agent.workflow=prompt` | How much overhead remains after moving build artifacts? |
| 3 | `agent.workflow=enforced agent.proof_policy=best-effort` | Does runner-controlled verification and repair improve results when implementation may still proceed? |
| 4 | `agent.workflow=enforced agent.proof_policy=strict` | What happens when implementation requires a successful proof check? |

Run strict mode after investigating the audit failures. A failed proof
gate skips implementation and stops that problem. Record where it stopped
and how many checkpoints it reached. Comparing only completed checkpoints
would hide that cost.

Repeat the comparison on several problems, including ones where vanilla
has more room to improve. Track independent benchmark results, regressions,
proof outcomes, comparisons run or skipped, wall time, archive time,
snapshot size and token usage. Change one part of the workflow at a time
so that improvements can be attributed to a specific change.

## Pilot evidence

The original runs remain in these local directories under the repository
root. Generated artifacts may contain private prompts and source code.

- `outputs/vanilla/gpt-6.2-sol/dogma-0.178.0_just-solve_medium_20261216T1641/`
- `outputs/prompt/gpt-6.2-sol/dogma-0.178.0_just-solve_medium_20261216T1710/`

For each run, start with `result.json` and `circuit_eval/infer.log`.
Within each `circuit_eval/checkpoint_N/`, compare `evaluation.json` and
`evaluation/report.json` with `agent/dogma/result.json`. The prompt run's
checkpoint 3 assumption is in `snapshot/models/vectors/spec.md`. At
checkpoint 4, inspect `Model.lean`, `implementation.py` and trace
`buf-151` in `traces.jsonl` under `snapshot/models/three_val/`.
