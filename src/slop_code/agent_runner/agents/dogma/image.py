"""Build the Dogma agent image from a local Dogma checkout."""

from __future__ import annotations

import hashlib
from pathlib import Path

from git import Repo

DOCKER_TEMPLATE = Path(__file__).with_name("docker.j2")

# Keep unrelated local files, trial data, and host binaries out of the build.
_REQUIRED = (
    "Cargo.toml",
    "Cargo.lock",
    "src/main.rs",
    "src/lib.rs",
    "templates/dogma.toml",
    "benchmarks/codex.py",
    "benchmarks/differential.py",
    "benchmarks/enforced.py",
    "benchmarks/evidence.py",
    "benchmarks/final.schema.json",
    "benchmarks/prompt.md",
    "benchmarks/ProofBoundary.lean",
    "benchmarks/proofs.py",
    "benchmarks/workspace.py",
    "skills/dogma/references/differential.md",
    "skills/dogma/scripts/dogma.py",
)


def docker_context(repo: Path) -> dict[str, Path]:
    """Select the checker sources and unattended runner used by this image."""
    repo = repo.resolve()
    names = set(_REQUIRED)
    if (repo / ".git").exists():
        # Use working-tree contents for tracked sources, including local edits.
        with Repo(repo) as checkout:
            tracked = checkout.git.ls_files(
                "-z", "--", "src/*.rs", "src/*.lean"
            )
            names.update(filter(None, tracked.split("\0")))
    else:
        # Also support unpacked source distributions.
        for pattern in ("*.rs", "*.lean"):
            names.update(
                path.relative_to(repo).as_posix()
                for path in (repo / "src").rglob(pattern)
            )

    files = {}
    for name in sorted(names):
        path = repo / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Expected a regular Dogma source file at {path}")
        files[name] = path
    return files


def image_digest(repo: Path, template: Path) -> str:
    """Invalidate cached agent images after checker or runner changes."""
    digest = hashlib.sha256(template.read_bytes())
    for name, path in docker_context(repo).items():
        digest.update(name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:12]
