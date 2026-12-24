"""The public-docs check rejects private names and the repository is clean of them."""

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("check_public_docs", ROOT / "scripts/check_public_docs.py")
assert _SPEC is not None
assert _SPEC.loader is not None
checker = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(checker)


def test_repository_has_no_private_names() -> None:
    assert checker.violations(ROOT) == []


def test_private_names_are_reported(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "mcp_server").mkdir()
    (tmp_path / "README.md").write_text("fine\nsee gm-mcp-server-tci\n")
    (tmp_path / "CHANGELOG.md").write_text("runs on lux\n")
    (tmp_path / "docs" / "a.md").write_text("kept in planning-archive\n")
    (tmp_path / "mcp_server" / "m.py").write_text("# gm-foo-ab1 note\n")

    found = checker.violations(tmp_path)

    assert len(found) == 4
    assert "README.md:2: tracker id" in found
