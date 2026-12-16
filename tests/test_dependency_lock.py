"""Offline guard: the lock never ships a JSON codec with known, unfixed advisories.

``groovemap-runtime`` used to pull ``orjson`` 3.12.0, which carries PYSEC-2026-4403, -4404, -4405
and -4406 with no fixed upstream release. python-libraries moved the runtime to ``meteorjson``
3.13.0 (published from trailofbits/meteorjson with a PyPI trusted-publisher attestation). ``just audit``
catches this online; this test keeps ``just check`` red offline if a dependency bump or a python-libraries
pin brings ``orjson`` or a pre-fix ``meteorjson`` back. It does not require meteorjson itself: which codec
the runtime uses is python-libraries' decision.
"""

import tomllib
from pathlib import Path
from typing import Any

from packaging.version import Version


ROOT = Path(__file__).resolve().parents[1]

# orjson has no release that fixes PYSEC-2026-4403..4406, so no version of it may be locked.
FORBIDDEN_PACKAGES = {"orjson": "PYSEC-2026-4403..4406 have no fixed orjson release; use meteorjson"}
# Lowest release of each package, when locked, that is clear of the advisories above.
MINIMUM_VERSIONS = {"meteorjson": Version("3.13.0")}


def lock_problems(lock: dict[str, Any]) -> list[str]:
    """Return every reason the given parsed ``uv.lock`` would ship a vulnerable JSON codec."""
    problems = []
    packages = lock.get("package", [])
    locked = {package["name"]: package for package in packages}
    for name, reason in FORBIDDEN_PACKAGES.items():
        if name in locked:
            problems.append(f"{name} {locked[name]['version']} is locked: {reason}")
        for package in packages:
            dependency_lists = [package.get("dependencies", [])]
            dependency_lists += list(package.get("optional-dependencies", {}).values())
            if any(dependency["name"] == name for dependencies in dependency_lists for dependency in dependencies):
                problems.append(f"{package['name']} depends on {name}: {reason}")
    for name, minimum in MINIMUM_VERSIONS.items():
        if name in locked and Version(locked[name]["version"]) < minimum:
            problems.append(f"{name} {locked[name]['version']} is below {minimum}")
    return problems


def test_locked_dependencies_ship_no_vulnerable_json_codec() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))

    assert lock_problems(lock) == []


def test_guard_rejects_the_lock_that_shipped_orjson_3_12_0() -> None:
    # The shape of uv.lock before python-libraries moved the runtime off orjson.
    old_lock = {
        "package": [
            {"name": "groovemap-runtime", "version": "0.1.0", "dependencies": [{"name": "orjson"}, {"name": "structlog"}]},
            {"name": "orjson", "version": "3.12.0"},
            {"name": "structlog", "version": "26.1.0"},
        ]
    }

    problems = lock_problems(old_lock)

    assert sorted(problems) == [
        "groovemap-runtime depends on orjson: PYSEC-2026-4403..4406 have no fixed orjson release; use meteorjson",
        "orjson 3.12.0 is locked: PYSEC-2026-4403..4406 have no fixed orjson release; use meteorjson",
    ]


def test_guard_accepts_a_lock_without_any_listed_codec() -> None:
    lock = {"package": [{"name": "groovemap-runtime", "version": "0.1.0", "dependencies": [{"name": "structlog"}]}]}

    assert lock_problems(lock) == []


def test_guard_rejects_a_meteorjson_release_before_the_fix() -> None:
    lock = {"package": [{"name": "meteorjson", "version": "3.12.9"}]}

    assert lock_problems(lock) == ["meteorjson 3.12.9 is below 3.13.0"]


def test_guard_rejects_a_pre_release_of_the_fix() -> None:
    lock = {"package": [{"name": "meteorjson", "version": "3.13.0rc1"}]}

    assert lock_problems(lock) == ["meteorjson 3.13.0rc1 is below 3.13.0"]
