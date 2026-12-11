"""The Python dependencies are pinned, so uv locks only the release Renovate chose (kube-infra#2127).

kube-infra's Renovate proposes a release only once it is 3 days old (its global
`minimumReleaseAge`, kube-infra#2105). With `>=` ranges that wait ended at the floor Renovate
wrote: it locks with `uv lock --upgrade-package <name>`, with no version, so uv took the newest
release the floor allowed, however young. cluster-agent#56 locked fastapi 0.165.2, 11 hours old,
over a floor of 0.165.0. With `==` pins uv can lock only the version Renovate chose. Decided
2026-12-06 on kube-infra#2127 (option 1).
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
RENOVATE: dict[str, Any] = json.loads((ROOT / "renovate.json").read_text())

# A manager named outright. A glob, a regex or a negation (`!npm`) is not evaluated here.
_PLAIN_MANAGER = re.compile(r"[a-z][a-z0-9._-]*")


def _matchers(rule: dict[str, Any]) -> set[str]:
    return {key for key in rule if key.startswith("match")}


def _can_reach_pep621(rule: dict[str, Any]) -> bool:
    """A rule can apply to a pep621 dependency unless it names only other managers, outright."""
    managers = rule.get("matchManagers")
    if managers is None:
        return True
    return any(m == "pep621" or not _PLAIN_MANAGER.fullmatch(m) for m in managers)


def _requirements() -> list[str]:
    """Every requirement pyproject.toml lists: dependencies, extras and dependency groups."""
    tomllib = pytest.importorskip("tomllib")  # in the standard library from Python 3.11
    pyproject: dict[str, Any] = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = pyproject["project"]
    found = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        found += group
    for group in pyproject.get("dependency-groups", {}).values():
        found += [item for item in group if isinstance(item, str)]  # not {include-group = …}
    return found


def test_renovate_pins_every_python_dependency() -> None:
    rules: list[dict[str, Any]] = RENOVATE["packageRules"]
    pins = [
        index
        for index, rule in enumerate(rules)
        if rule.get("rangeStrategy") == "pin"
        and rule.get("matchManagers") == ["pep621"]
        and _matchers(rule) == {"matchManagers"}
    ]
    assert pins, (
        "no packageRule pins every pep621 dependency (`matchManagers: [pep621]`, "
        "`rangeStrategy: pin`, no other matcher): with a `>=` floor uv locks the newest "
        "release, however young, not the one Renovate waited 3 days for (kube-infra#2127)"
    )
    # A later rule wins. One that sets another strategy and can reach a pep621 dependency would
    # unpin some or all of them again.
    unpinning = [
        rule.get("description", rule)
        for rule in rules[pins[-1] + 1 :]
        if rule.get("rangeStrategy", "pin") != "pin" and _can_reach_pep621(rule)
    ]
    assert not unpinning, f"these rules unpin Python dependencies again: {unpinning}"


def _is_pinned(text: str) -> bool:
    requirement = Requirement(text)
    if requirement.url:  # a dependency by URL (git) has no version to pin
        return True
    specs = list(requirement.specifier)
    return len(specs) == 1 and specs[0].operator == "==" and "*" not in specs[0].version


def test_every_python_dependency_is_pinned() -> None:
    unpinned = [text for text in _requirements() if not _is_pinned(text)]
    assert not unpinned, (
        f"not pinned to one version (`==`): {unpinned}. uv locks the newest release a range "
        "allows, however young (kube-infra#2127); add a dependency as `==<version>`"
    )


def _pyproject() -> dict[str, Any]:
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_every_build_requirement_is_pinned() -> None:
    # uv builds this project (`uv sync`, `uv run`, ./manage.sh) in an environment it resolves from
    # `[build-system] requires` alone, at build time: uv.lock never covers it. An unversioned
    # entry took the newest release, however young, and its dependencies with it
    # (kube-infra#2140). Pinned here, each one waits the 3 days like the other pins.
    build = list(_pyproject()["build-system"]["requires"])
    assert any(Requirement(text).name == "hatchling" for text in build), (
        f"hatchling, the build backend, is not in [build-system] requires: {build}"
    )
    unpinned = [text for text in build if not _is_pinned(text)]
    assert not unpinned, (
        f"[build-system] requires, not pinned to one version (`==`): {unpinned}. uv resolves "
        "the build environment from this list alone, outside uv.lock (kube-infra#2140)"
    )


def test_the_git_dependency_builds_with_a_pinned_setuptools() -> None:
    # truenas-api-client comes from git with only a setup.py, so uv builds it with setuptools,
    # resolved at build time like the backend above (kube-infra#2140). Renovate reads nothing in
    # build-constraint-dependencies: the pin there is moved by hand.
    constraints = (
        _pyproject().get("tool", {}).get("uv", {}).get("build-constraint-dependencies", [])
    )
    assert any(Requirement(text).name == "setuptools" for text in constraints), (
        f"setuptools is not in [tool.uv] build-constraint-dependencies: {constraints}"
    )
    unpinned = [text for text in constraints if not _is_pinned(text)]
    assert not unpinned, f"build-constraint-dependencies, not pinned (`==`): {unpinned}"


def _locked_versions() -> dict[str, set[Version]]:
    """Each package's versions in uv.lock, by its normalised name."""
    tomllib = pytest.importorskip("tomllib")
    lock: dict[str, Any] = tomllib.loads((ROOT / "uv.lock").read_text())
    locked: dict[str, set[Version]] = {}
    for package in lock.get("package", []):
        if "version" in package:
            name = canonicalize_name(package["name"])
            locked.setdefault(name, set()).add(Version(package["version"]))
    return locked


def test_uv_lock_holds_every_pin() -> None:
    # A pin holds only if uv.lock locks its version. Before uv 0.13.10, `uv lock --check` compares
    # the requirements uv.lock recorded, not the versions it locked (measured 2026-12-06: 0.13.9
    # passes, 0.13.10 fails): a Lock file maintenance PR built before the pins and merged after
    # them kept the newer versions it had locked, and the check passed.
    locked = _locked_versions()
    off = []
    for text in _requirements():
        requirement = Requirement(text)
        if requirement.url or not _is_pinned(text):
            continue  # test_every_python_dependency_is_pinned reports an unpinned one
        pinned = Version(next(iter(requirement.specifier)).version)
        have = locked.get(canonicalize_name(requirement.name), set())
        if have != {pinned}:
            found = ", ".join(sorted(str(version) for version in have)) or "nothing"
            off.append(f"{requirement.name} =={pinned}, locked: {found}")
    assert not off, (
        f"uv.lock does not lock these pins: {off}. Re-lock with "
        "`uv lock --upgrade-package <name>`; before uv 0.13.10, plain `uv lock` leaves it"
    )


def test_requires_python_stays_out_of_the_pins() -> None:
    # The pin rule matches every pep621 dependency, requires-python included. That one is set by
    # hand (its rule's description says why), so a rule keeps Renovate off it.
    assert any(
        "pep621" in rule.get("matchManagers", [])
        and rule.get("matchDepTypes") == ["requires-python"]
        and rule.get("enabled") is False
        for rule in RENOVATE["packageRules"]
    ), "no packageRule disables Renovate for `requires-python`, which the pin rule would pin"
