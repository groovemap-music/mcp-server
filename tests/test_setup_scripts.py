"""The setup scripts run on a stock Mac and for any TMPDIR, and say what is missing."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")


def _run(script: str, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(  # noqa: S603 -- fixed script from this repository
        [BASH, str(ROOT / "scripts" / script)], cwd=cwd, env=env, capture_output=True, text=True, timeout=60, check=False
    )


def test_check_image_names_the_missing_timeout_instead_of_blaming_the_image(tmp_path: Path) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()

    done = _run("check-image.sh", cwd=tmp_path, env={"PATH": str(empty)})

    assert done.returncode == 2
    assert "timeout or gtimeout" in done.stderr
    assert "The image failed" not in done.stderr


@pytest.mark.parametrize("tmpdir_name", ["tmp with space", "plain"])
def test_prepare_library_wheels_accepts_any_tmpdir_and_removes_its_checkout(tmp_path: Path, tmpdir_name: str) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    # Stand-ins for the network and the build: the script's own flow is what is under test.
    (stubs / "git").write_text('#!/bin/sh\n[ "$3" = "--is-inside-work-tree" ] && echo false\nexit 0\n', encoding="utf-8")
    (stubs / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    scratch = tmp_path / tmpdir_name
    scratch.mkdir()
    work = tmp_path / "work"
    work.mkdir()

    done = _run(
        "prepare-library-wheels.sh",
        cwd=work,
        env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "TMPDIR": str(scratch)},
    )

    assert done.returncode == 0, done.stderr
    assert list(scratch.iterdir()) == []
