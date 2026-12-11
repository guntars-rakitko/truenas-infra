"""manage.sh's venv holds exactly what uv.lock locks (kube-infra#2140).

Until then manage.sh built its venv with `uv pip install -e ".[dev]"` (or pip, without uv), which
resolves pyproject.toml afresh: every transitive package came at its newest release, whatever
uv.lock said. Now it runs `uv sync --frozen` at every start, which installs the lock as it is and
removes what the lock doesn't list, and it refuses to run without uv, since pip can't read
uv.lock.
"""

import re
from pathlib import Path


def _code(repo_root: Path) -> str:
    """manage.sh without its comment lines (they may name the old commands)."""
    text = (repo_root / "manage.sh").read_text(encoding="utf-8")
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_manage_sh_installs_exactly_the_lock(repo_root: Path) -> None:
    code = _code(repo_root)
    assert re.search(r"\buv sync --frozen --extra dev\b", code), (
        "manage.sh does not sync its venv with `uv sync --frozen --extra dev`"
    )
    assert "pip install" not in code, (
        "manage.sh still installs with pip / `uv pip install`, which re-resolves pyproject.toml "
        "instead of installing uv.lock"
    )
    assert not re.search(r"python3? -m venv", code), "manage.sh still has a pip venv path"


def test_manage_sh_refuses_to_run_without_uv(repo_root: Path) -> None:
    code = _code(repo_root)
    # The first `if ! command -v uv` looks in ~/.local/bin and ~/.cargo/bin; the second exits.
    assert re.search(
        r"if ! command -v uv &>/dev/null; then\n(?:[^\n]*\n){0,4}?\s*exit 1\n", code
    ), "manage.sh does not exit when uv is missing"
    assert "PKG_MGR" not in code, "manage.sh still chooses a package manager"
