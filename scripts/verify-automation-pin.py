"""Verify that every groovemap-music/automation pin is the release its comment names.

A caller pin reads `@<40 lowercase hex> # vX.Y.Z`. The SHA must be the commit that the
annotated (or lightweight) tag `vX.Y.Z` in groovemap-music/automation points at. The tag is
looked up with `git ls-remote` against that repository only, never by resolving the SHA, because
resolving a SHA would also accept a commit that exists only in a fork.

Parsing fails closed: anything that could hide a reference from line matching is an error.

Usage:
    verify-automation-pin.py [--workflows DIR]                  verify every pin against the remote
    verify-automation-pin.py --print-pin FILE [--workflows DIR]  print the pinned SHA of reusable FILE (offline)
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


REMOTE = "https://github.com/groovemap-music/automation.git"
NAME = "groovemap-music/automation"

PIN_LINE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?uses:[ \t]+groovemap-music/automation/\.github/workflows/"
    r"(?P<file>[A-Za-z0-9._-]+\.yml)@(?P<sha>[0-9a-f]{40})[ \t]+#[ \t]+(?P<tag>v[0-9]+\.[0-9]+\.[0-9]+)[ \t]*$"
)
# A plain `uses:` entry whose value starts with a plain scalar character.
PLAIN_USES = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]+[^\s\"'&*!{\[|>?%@`#,]")
USES_WORD = re.compile(r"(?<![A-Za-z0-9_-])uses(?![A-Za-z0-9_-])")
SHA = re.compile(r"^[0-9a-f]{40}$")


class PinError(Exception):
    pass


def parse_workflow(name: str, text: str) -> list[tuple[str, str, str, str]]:
    """Return (workflow file, reusable file, sha, tag) for each automation pin, or raise PinError."""
    if "\\" in text:
        raise PinError(f"{name}: a backslash can hide a reference from line matching")
    if "\r" in text:
        raise PinError(f"{name}: a carriage return can hide a reference from line matching")
    pins = []
    for number, line in enumerate(text.split("\n"), start=1):
        where = f"{name}:{number}"
        if NAME in line.casefold():
            match = PIN_LINE.match(line)
            if not match:
                raise PinError(f"{where}: automation reference is not exactly '@<40 lowercase hex> # vX.Y.Z': {line!r}")
            pins.append((name, match["file"], match["sha"], match["tag"]))
        elif USES_WORD.search(line) and not PLAIN_USES.match(line) and not line.lstrip(" \t").startswith("#"):
            raise PinError(f"{where}: quoted, flow, anchored or otherwise unusual uses: syntax: {line!r}")
    return pins


def load_pins(workflows: Path) -> list[tuple[str, str, str, str]]:
    files = sorted(p for p in workflows.iterdir() if p.suffix in {".yml", ".yaml"})
    pins: list[tuple[str, str, str, str]] = []
    for path in files:
        # Decode the raw bytes: read_text() would translate a bare CR to LF before parse_workflow sees it.
        pins.extend(parse_workflow(path.name, path.read_bytes().decode("utf-8")))
    return pins


def peeled_commit(tag: str, output: str) -> str:
    """Return the commit that `tag` peels to from `git ls-remote <tag> <tag>^{}` output, or raise PinError."""
    direct = f"refs/tags/{tag}"
    peeled = f"{direct}^{{}}"
    found: dict[str, str] = {}
    for line in output.split("\n"):
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2 or not SHA.match(parts[0]) or parts[1] not in (direct, peeled) or parts[1] in found:
            raise PinError(f"unexpected ls-remote line for {tag}: {line!r}")
        found[parts[1]] = parts[0]
    if peeled in found:
        return found[peeled]
    if direct in found:
        return found[direct]
    raise PinError(f"tag {tag} does not exist in {NAME}")


def check_pin(sha: str, tag: str, output: str) -> None:
    commit = peeled_commit(tag, output)
    if commit != sha:
        raise PinError(f"pin {sha} is not the commit tag {tag} peels to ({commit})")


def ls_remote(tag: str) -> str:
    result = subprocess.run(  # noqa: S603  (fixed argv; the tag matches a validated vX.Y.Z shape)
        ["git", "ls-remote", REMOTE, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PinError(f"git ls-remote failed: {result.stderr.strip()}")
    return result.stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workflows", type=Path, default=Path(".github/workflows"))
    parser.add_argument("--print-pin", metavar="REUSABLE", help="print the pinned SHA of this reusable workflow (offline)")
    args = parser.parse_args()
    try:
        pins = load_pins(args.workflows)
        if args.print_pin:
            shas = {sha for _, file, sha, _ in pins if file == args.print_pin}
            if len(shas) != 1:
                raise PinError(f"{args.print_pin} must be pinned to exactly one commit, found {len(shas)}")
            print(shas.pop())
            return 0
        if not pins:
            raise PinError("no groovemap-music/automation pin found")
        for sha, tag in sorted({(sha, tag) for _, _, sha, tag in pins}):
            check_pin(sha, tag, ls_remote(tag))
            print(f"OK {sha} # {tag}")
    except PinError as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
