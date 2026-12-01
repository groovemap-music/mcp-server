"""Regression coverage for the isolated Docker config used by the image build."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
DOCKER = shutil.which("docker")


def _required_executable(executable: str | None, name: str) -> str:
    if executable is None:
        raise RuntimeError(f"required test executable is unavailable: {name}")
    return executable


def _write_isolated_config(home: Path, config_dir: Path, *, docker_config: str | None = None) -> dict:
    environment = {"PATH": os.environ["PATH"], "HOME": str(home)}
    if docker_config is not None:
        environment["DOCKER_CONFIG"] = docker_config
    subprocess.run(  # noqa: S603
        [_required_executable(BASH, "bash"), str(ROOT / "scripts" / "isolated-docker-config.sh"), str(config_dir)],
        cwd=ROOT,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads((config_dir / "config.json").read_text(encoding="utf-8"))


def test_isolated_config_points_at_operator_plugins_without_credentials(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugins = home / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)

    config = _write_isolated_config(home, tmp_path / "isolated")

    assert config == {"cliPluginsExtraDirs": [str(plugins)]}
    assert "auths" not in config
    assert "credsStore" not in config
    assert "credHelpers" not in config


def test_isolated_config_honours_docker_config_environment(tmp_path: Path) -> None:
    home = tmp_path / "home"
    operator_config = tmp_path / "operator-docker"
    plugins = operator_config / "cli-plugins"
    plugins.mkdir(parents=True)

    config = _write_isolated_config(home, tmp_path / "isolated", docker_config=str(operator_config))

    assert config == {"cliPluginsExtraDirs": [str(plugins)]}


def test_isolated_config_points_at_plugin_dir_even_when_absent(tmp_path: Path) -> None:
    # Linux CI keeps plugins in system directories. The key is still written; Docker
    # ignores a missing extra directory, so behaviour there is unchanged.
    home = tmp_path / "home"
    home.mkdir()

    config = _write_isolated_config(home, tmp_path / "isolated")

    assert config == {"cliPluginsExtraDirs": [str(home / ".docker" / "cli-plugins")]}


def test_build_uses_isolated_config_and_buildx_load() -> None:
    build_script = (ROOT / "scripts" / "build-image.sh").read_text(encoding="utf-8")

    assert 'bash "${repo_root}/scripts/isolated-docker-config.sh" "${docker_config}"' in build_script
    assert 'docker --config "${docker_config}" buildx version' in build_script
    assert 'docker --config "${docker_config}" buildx build --load' in build_script
    assert 'docker --config "${docker_config}" build ' not in build_script


@pytest.mark.skipif(DOCKER is None, reason="docker CLI is not installed")
def test_isolated_config_discovers_buildx_plugin(tmp_path: Path) -> None:
    operator = subprocess.run(  # noqa: S603
        [DOCKER, "buildx", "version"], check=False, capture_output=True, text=True
    )
    if operator.returncode != 0:
        pytest.skip("docker buildx is not available to the operator's Docker config")

    isolated = tmp_path / "isolated"
    _write_isolated_config(Path(os.environ["HOME"]), isolated)

    result = subprocess.run(  # noqa: S603
        [DOCKER, "--config", str(isolated), "buildx", "version"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "unknown command" not in result.stderr
