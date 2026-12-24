# Release compliance

No repository validation command publishes a package, image, tag, release, deployment, or
repository setting. Publication requires an approved annotated version tag and the separately
controlled hosted release workflow.

```mermaid
flowchart TD
    Change[Pull request, main push, schedule, or Dependabot] --> CI[Required shared CI]
    CI --> Contract[MCP tool and transport contracts]
    CI --> Tests[Python tests and coverage]
    CI --> Policy[Audit, licenses, and secret scans]
    CI --> Package[Wheel build and install smoke test]
    CI --> Image[mcp-server image]
    Tag[Separately approved version tag] --> Release[Shared release workflow]
    Release --> Evidence[Checksums, notices, SBOM, and provenance]
    Release --> Registry[GHCR publication]
```

## Local gates

- `just check` verifies formatting, linting, documentation, promoted contracts, types, the MCP
  protocol surface, tests and coverage, package construction, installed-wheel behavior,
  dependency licenses, secret scans, publication hygiene, and version consistency. Publication
  hygiene runs the script fetched by `just setup` from the `reusable-ci.yml` revision that
  `ci.yml` pins, the same script CI runs.
- The version and changelog come from commit subjects alone (the `cz_subject_conventional_commits`
  rule in `tools/commitizen-rule`, a dev-only package installed by `just setup`), so text quoted in a
  commit body, such as the upstream release notes in a Dependabot squash merge, cannot bump the
  version. Mark a breaking change with `!` in the subject. `just bump-preview` fails when the
  release it would cut has an empty changelog section.
- `just audit` checks every dependency pinned in `uv.lock`, read from a hashed export rather than the local virtual environment, for known vulnerabilities.
- `just image` builds and inspects the repository-named non-root image with its exact source
  revision and MIT license metadata.
- `just release-dry-run` creates the wheel, source archive, checksums, notices, SBOM, and
  provenance locally without publishing anything.

## Automation

The thin CI and release callers pin `groovemap-music/automation` by a reviewed forty-character
commit and its release tag, written exactly `@<40 lowercase hex> # vX.Y.Z`: `ci.yml` pins
`reusable-ci.yml` and `release.yml` pins `reusable-release.yml`, both at the same release
(currently `8e00573c94eac5e4f9a5cad6b989b51f6572fde5 # v0.1.0`). Dependabot moves the pin release
by release. `scripts/check-automation.py` checks only the shape of the pin, so a bump needs no
other edit.

`scripts/verify-automation-pin.py` proves that each pinned SHA is the commit its tag peels to. It
asks `git ls-remote` for `refs/tags/vX.Y.Z` and `refs/tags/vX.Y.Z^{}` in `groovemap-music/automation`
only, and never resolves the SHA itself, which would also accept a fork commit. It fails closed on
any automation reference that is not exactly that shape, and on backslashes, carriage returns, and
quoted, flow, or anchored `uses:` syntax. `just hygiene --fetch` runs it before fetching any
automation code, and the caller-owned `Automation pin` job in `ci.yml` runs it on every pull request
with `contents: read`, no secrets, and no setup actions. It stays out of `just check`, which is offline.

The repository ruleset must list `Automation pin` as a required status check, next to the
reusable CI checks. That is a repository setting that the operator changes. `.github/CODEOWNERS`
covers `.github/workflows/` and the verifier.

CI runs for pushes to `main`,
ordinary and Dependabot-authored pull requests, manual dispatches, and weekly scheduled
validation. Every pull request uses one required job graph;
there is no actor-specific skip or reduced dependency-update path.

Complete validation fetches the public `python-libraries` repository at the immutable revision
recorded in `pyproject.toml`. Neither workflow accepts a first-party repository credential or
inherits secrets. CI maps only `CODECOV_TOKEN` explicitly, and uploads fail closed. Repository
policy rejects the retired GitHub App credential markers and mutable workflow references.

The release caller sets `platforms: linux/amd64,linux/arm64`. The shared workflow builds each
platform on a native runner without emulation, attests each platform manifest, and publishes one
version-tagged index that is also attested. Pin the index digest so each host pulls its native image.

## Historical publication note

Before this repository became public, raw migration plans were preserved in private
`planning-archive` and removed from both the published tree and its reachable object graph. The
retained [historical publication record](history-rewrite-gate.md) describes that completed
boundary. No validation or release recipe rewrites history or changes repository visibility.
