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


def test_requires_python_stays_out_of_the_pins() -> None:
    # The pin rule matches every pep621 dependency, requires-python included. That one is set by
    # hand (its rule's description says why), so a rule keeps Renovate off it.
    assert any(
        "pep621" in rule.get("matchManagers", [])
        and rule.get("matchDepTypes") == ["requires-python"]
        and rule.get("enabled") is False
        for rule in RENOVATE["packageRules"]
    ), "no packageRule disables Renovate for `requires-python`, which the pin rule would pin"
