"""Offline coverage for the automation pin verifier, run on recorded git ls-remote output."""

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("verify_automation_pin", ROOT / "scripts" / "verify-automation-pin.py")
assert _spec is not None and _spec.loader is not None
verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verifier)

SHA = "8e00573c94eac5e4f9a5cad6b989b51f6572fde5"
TAG_OBJECT = "1127a8f8a7e9a9202bbe69aed94aa52ffb01795a"
OTHER = "0123456789abcdef0123456789abcdef01234567"
USES = "uses: groovemap-music/automation/.github/workflows/reusable-ci.yml"
GOOD = f"    {USES}@{SHA} # v0.1.0\n"

ANNOTATED = f"{TAG_OBJECT}\trefs/tags/v0.1.0\n{SHA}\trefs/tags/v0.1.0^{{}}\n"
LIGHTWEIGHT = f"{SHA}\trefs/tags/v0.1.0\n"


def test_pin_shape_is_not_a_fixed_sha() -> None:
    assert verifier.parse_workflow("ci.yml", GOOD) == [("ci.yml", "reusable-ci.yml", SHA, "v0.1.0")]
    bumped = f"- {USES}@{OTHER} # v12.3.45\n"
    assert verifier.parse_workflow("ci.yml", bumped) == [("ci.yml", "reusable-ci.yml", OTHER, "v12.3.45")]


def test_annotated_tag_matches_peeled_commit() -> None:
    verifier.check_pin(SHA, "v0.1.0", ANNOTATED)


def test_lightweight_tag_matches_direct_line() -> None:
    verifier.check_pin(SHA, "v0.1.0", LIGHTWEIGHT)


def test_mismatched_sha_fails() -> None:
    with pytest.raises(verifier.PinError, match="not the commit"):
        verifier.check_pin(OTHER, "v0.1.0", ANNOTATED)


def test_tag_object_sha_is_not_the_commit() -> None:
    with pytest.raises(verifier.PinError, match="not the commit"):
        verifier.check_pin(TAG_OBJECT, "v0.1.0", ANNOTATED)


@pytest.mark.parametrize("output", ["", "\n"])
def test_missing_tag_fails(output: str) -> None:
    with pytest.raises(verifier.PinError, match="does not exist"):
        verifier.check_pin(SHA, "v0.1.0", output)


@pytest.mark.parametrize(
    "output",
    [
        f"{SHA}\trefs/heads/x/refs/tags/v0.1.0\n",
        f"{SHA} refs/tags/v0.1.0\n",
        f"{SHA[:10]}\trefs/tags/v0.1.0\n",
        f"{SHA}\trefs/tags/v0.1.0\n{OTHER}\trefs/tags/v0.1.0\n",
    ],
)
def test_malformed_ls_remote_output_fails_closed(output: str) -> None:
    with pytest.raises(verifier.PinError, match="unexpected ls-remote line"):
        verifier.check_pin(SHA, "v0.1.0", output)


@pytest.mark.parametrize(
    "line",
    [
        f"    {USES}@{SHA}",
        f"    {USES}@{SHA} # v0.1",
        f"    {USES}@{SHA}  # main",
        f"    {USES}@{SHA.upper()} # v0.1.0",
        f"    {USES}@{SHA[:39]} # v0.1.0",
        f"    {USES}@v0.1.0 # v0.1.0",
        f"    {USES}@{SHA} # v0.1.0 extra",
        f"    {USES.upper()}@{SHA} # v0.1.0",
        f"    GrooveMap-Music/Automation/x@{SHA}",
        f"    {USES}@{SHA} # v0.1.0\u00a0",
        "    # groovemap-music/automation",
        f"    uses: 'groovemap-music/automation/.github/workflows/reusable-ci.yml@{SHA} # v0.1.0'",
        f'    uses: "{USES[6:]}@{SHA} # v0.1.0"',
        f"    - {{ {USES}@{SHA} # v0.1.0 }}",
        f"    uses: &pin {USES[6:]}@{SHA} # v0.1.0",
        f"    uses: >-\n      {USES[6:]}@{SHA} # v0.1.0",
    ],
)
def test_malformed_or_obfuscated_reference_fails(line: str) -> None:
    with pytest.raises(verifier.PinError):
        verifier.parse_workflow("ci.yml", line + "\n")


@pytest.mark.parametrize(
    "text",
    [
        f"    {USES}@{SHA} # v0.1.0\n    run: echo a\\\n",
        "    uses: groovemap-music/auto\\x6dation/.github/workflows/a.yml@" + SHA + " # v0.1.0\n",
        f"    {USES}@{SHA} # v0.1.0\r\n",
        "    uses: groovemap-music/automation/.github/workflows/a.yml@" + SHA + " # v0.1.0\r    run: x\n",
        "    run: |\n      echo hi\\\n",
    ],
)
def test_backslash_and_carriage_return_rejected(text: str) -> None:
    with pytest.raises(verifier.PinError):
        verifier.parse_workflow("ci.yml", text)


@pytest.mark.parametrize(
    "line",
    [
        '    "uses": actions/checkout@abc',
        "    'uses': actions/checkout@abc",
        "    - {uses: actions/checkout@abc}",
        "    uses: &a actions/checkout@abc",
        "    uses: *a",
        "    uses: !!str actions/checkout@abc",
        "    uses: |\n      actions/checkout@abc",
        "    ? uses",
    ],
)
def test_unusual_uses_syntax_rejected(line: str) -> None:
    with pytest.raises(verifier.PinError, match="unusual uses"):
        verifier.parse_workflow("ci.yml", line + "\n")


def test_ordinary_uses_lines_pass() -> None:
    text = "    - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n    # uses: docs\n"
    assert verifier.parse_workflow("ci.yml", text) == []


def test_bare_carriage_return_in_workflow_file_is_rejected(tmp_path: Path) -> None:
    # Write the raw bytes and go through the file-reading path: read_text would turn a bare CR into LF.
    (tmp_path / "ci.yml").write_bytes(f"    {USES}@{SHA} # v0.1.0\r    run: x\n".encode())
    with pytest.raises(verifier.PinError, match="carriage return"):
        verifier.load_pins(tmp_path)


def test_invalid_utf8_workflow_file_fails_the_check(tmp_path: Path) -> None:
    (tmp_path / "ci.yml").write_bytes(b"    run: \xff\xfe\n")
    with pytest.raises(UnicodeDecodeError):
        verifier.load_pins(tmp_path)


def test_repository_workflows_are_pinned_to_one_verified_shape() -> None:
    pins = verifier.load_pins(ROOT / ".github" / "workflows")
    assert {(f, r) for f, r, _, _ in pins} == {("ci.yml", "reusable-ci.yml"), ("release.yml", "reusable-release.yml")}
    assert len({(sha, tag) for _, _, sha, tag in pins}) == 1
