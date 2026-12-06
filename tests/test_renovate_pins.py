"""Renovate pins the Python dependencies, so uv locks the release Renovate chose (kube-infra#2127).

kube-infra's Renovate proposes a release only once it is 3 days old (its global
`minimumReleaseAge`, kube-infra#2105). With `>=` ranges that wait ended at the floor Renovate
wrote: it locks with `uv lock --upgrade-package <name>`, with no version, so uv took the newest
release the floor allowed, however young. cluster-agent#56 locked fastapi 0.165.2, 11 hours old,
over a floor of 0.165.0. With `==` pins uv can lock only the version Renovate chose. Decided
2026-12-06 on kube-infra#2127 (option 1).
"""

import json
from pathlib import Path
from typing import Any

RENOVATE: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parents[1] / "renovate.json").read_text()
)


def _matchers(rule: dict[str, Any]) -> set[str]:
    return {key for key in rule if key.startswith("match")}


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
    # A later rule wins. One that sets another strategy and can reach a pep621 dependency
    # (it names pep621, or no manager at all) would unpin some or all of them again.
    unpinning = [
        rule.get("description", rule)
        for rule in rules[pins[-1] + 1 :]
        if rule.get("rangeStrategy", "pin") != "pin"
        and "pep621" in rule.get("matchManagers", ["pep621"])
    ]
    assert not unpinning, f"these rules unpin Python dependencies again: {unpinning}"
