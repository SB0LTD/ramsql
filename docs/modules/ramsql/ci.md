# Module: CI workflows (`ci.yml`, `postgres.yml`)

| Field | Value |
| --- | --- |
| Repository / path | `ramsql/.github/workflows/ci.yml` (181 lines), `postgres.yml` (84 lines) |
| Pinned revision | ZPM `2f060c2` (from `build.sig.zon:7`) / RAMSQL `6d677ee` (origin/main) |
| Layer | RAMSQL delivery infrastructure (GitHub Actions) |
| Size | 265 lines, 12 KB |
| Owner lane | `A4` (the only lane that edits `.github/workflows/*`, GIT_WORKFLOW §4) |
| Status | runs on every PR to `main`; **not required for merge** (require **CI result**) |
| Formatting | not applicable; no `actionlint` or `zizmor` run |

> **0.5.2 update.** Sections 1, 2 and 5 describe the workflows as they are now.
> The findings and the line numbers in the other sections are the 2026-10-30
> audit of the pinned revision above.

## 1. Purpose and scope

CI answers two questions before a merge: do the tests pass, and could this
commit be released. The second used to be asked only by `release.yml`, when we
published. Pull requests and pushes to `main` now build every release package
and the SB0 images with the same workflow files the release calls. CI publishes
nothing, signs nothing and uses no secret.

| File | Does | Called by |
| --- | --- | --- |
| `ci.yml` | plans the run, starts the parts below, reports the result | pull request, `main`, dispatch, `release.yml`, `rotation.yml` |
| `native.yml` | contracts, profiles and runtime tests on one operating system | `ci.yml` |
| `packages.yml` | the six hosted packages: build, package, verify, install, first login | `ci.yml`, `release.yml` |
| `sb0.yml` | native Sig compiler, SB0X server, channel SB0X, SB0K, their checks and packages | `ci.yml`, `release.yml` |
| `dialects.yml` | MySQL and SQL Server drivers against RAMSQL and the real servers | `ci.yml`, `release.yml` |
| `postgres.yml`, `batches.yml` | PostgreSQL differential qualification | full runs, `release.yml` |
| `conformance.yml` | PostgreSQL inventory and features | pull requests that move the ZPM pin |
| `rotation.yml` | one broader lane every night | schedule |

## 2. What runs when

`tools/ci_plan.py` compares the changed files with the base and selects jobs. A
file it does not know selects everything.

| Changed | Runs |
| --- | --- |
| Only documents, the website, recorded benchmarks | the plan job, which tests the release and CI tooling |
| Only `tools/test_*.py`, other tools, `tests/` | the above and the Linux sample |
| Only the MySQL or SQL Server client tests or drivers | the above and `dialects.yml` |
| Only SB0 tools or the SB0X evidence | plan and `sb0.yml` |
| `src/`, `build.sig`, `build.sig.zon`, `toolchains/`, `.github/`, anything else | everything in the table below |

One pull request that changes source, in machine minutes. The first four rows
are measured on runs 52269268762 and 52183793969 of 2026-12-27/28 plus set-up;
the clients row is an estimate.

| Job | Minutes |
| --- | --- |
| Plan, result | 2 |
| Linux sample: ReleaseSafe build, clients | 10 |
| Packages: linux-x64 8, linux-arm64 9, macos 19, windows 23, install on Windows 2 | 61 |
| SB0 with the cached compiler (7 when the Sig pin moved) | 3 |
| MySQL and SQL Server clients | about 8 |
| **Total** | **about 84**, 25 minutes on the clock |

A pull request uses no macOS machine. The macOS packages are built and verified
on Linux; `main` also installs the Apple silicon and Windows ARM ones, and a
full run installs all six. A newer push cancels the older run of the same
branch.

`gh workflow run ci.yml --ref <branch>` is the full run: four operating systems,
both PostgreSQL references, every package. Run it on a release branch.

### The result job, and macOS

The last job, **CI result**, passes only if every selected job passed. It is the
one to require in a branch rule. It lists each job that did not pass and why:

- *failed*: the step that failed;
- *no machine*: GitHub found no machine for the job and cancelled it (run
  52269266668 lost six macOS jobs this way after 50 minutes in the queue). None
  of its tests ran. The run is red because the commit is not fully tested, not
  because a test failed;
- *cancelled*: stopped by a person or a newer commit.

It prints the command that runs only those jobs again and keeps the rest:

```sh
gh run rerun <run> --failed
```

GitHub gives an account few macOS machines at a time. The full suite asked for
16; it now asks for 6. One machine builds the test binaries and runs the
clients, reads and durability lanes, one runs the four profiles, and four run
two contract groups each. No test was dropped, and one failure does not stop the
other tests on the same machine. `tools/test_ci_plan.py` checks that the shared
layout still names every group, profile and lane.

### MySQL and SQL Server client tests

`dialects.yml` runs these when they exist and lists the others as *not run*:
`test_mysql_clients.py`, `test_mysql_dialect.py`, `test_tds_clients.py`,
`test_tsql_dialect.py`. `tools/run_dialect_tests.py` documents how they are
called (`--binary`, `--report`) and the environment they get. Drivers are pinned
in `tools/clients`: Python by version, Java and .NET packages by hash, Node by
lock file, Go by `go.sum`. The references are MySQL 8.4 and SQL Server 2022
containers, pinned by digest, on loopback, with a random password per run. The
SQL Server container is the free Developer edition; starting it accepts
Microsoft's licence for it.

## 3. Dependencies and layering

- Sig compiler: asset and SHA-256 come from `tools/release_matrix.py
  --compiler-host` and are downloaded from `SB0LTD/sig` releases
  (`ci.yml:46-55`, `postgres.yml:53-58`).
- Runtime and stdlib: `tools/prepare_sig_runtime.py`, pinned by
  `toolchains/sig-runtime.json`.
- Python clients: `tools/requirements-test.txt`, version pins without hashes.
- Actions: `actions/checkout@v4`, `setup-python@v5`, `upload-artifact@v4`,
  `download-artifact@v4`. All are tag pins.
- PostgreSQL reference: Docker images pinned by digest and pulled with
  `--pull-reference` (`postgres.yml:75-77`, `qualify_postgres.py:20-21`).
- Callers: `release.yml:82-87` (`ci.yml` with `skip_differential: true`) and
  `release.yml:89-95` (`postgres.yml` on the exact Linux artifact).

## 4. Invariants

- **INV-CI-1**: the token is read-only (`ci.yml:15-16`, `postgres.yml:14-15`).
  PRs use `pull_request`, not `pull_request_target`, so fork PRs get no secrets.
- **INV-CI-2**: the compiler archive is checked against its SHA-256 before it
  runs (`ci.yml:52-55`, `postgres.yml:58`).
- **INV-CI-3**: multi-command PowerShell steps check `$LASTEXITCODE` after each
  native command (for example `ci.yml:83-92`). Single-command steps rely on the
  runner's PowerShell wrapper, which exits with `$LASTEXITCODE`. That wrapper
  behavior is GitHub's and was not re-verified here.
- **INV-CI-4**: differential runs check out the revision under test
  (`postgres.yml:28-33`), and the qualification report records the binary SHA-256.

## 5. Current status and evidence

- `main` had no protection and no ruleset at the audit. Green CI is a
  convention, not a gate. **CI result** is made to be the required check.
- Actions are pinned by major version tag (REPO-05 is open).
- `tools/test_workflows.py` keeps the rules in this page: no
  `pull_request_target`, no secret, write permission only in the release's
  `attest` and `publish` jobs and never for a pull request, the release and pull
  requests calling the same build files, and no artifact read from another run.
- The compiler cache and the Sig archives are checked against their pins after
  they are restored. A pull request's cache is not visible to `main`.
- No workflow raises the compiler's stack limit. Sig 0.6.15 needed that; the main
  thread of 0.7.1 has a 60 MiB stack.

## 6. Findings

| Id | Sev | Category | Evidence (`file:line`) | Remedy | Lane |
| --- | --- | --- | --- | --- | --- |
| REPO-01 | high | ci | `main` has no protection or ruleset (gh api, 2026-10-30); public repo | Ruleset on `main` and `int/*`: the required checks below, no force-push, no deletion | A4 |
| REPO-05 | medium | supply-chain | Tag pins in `ci.yml:39-40` and `postgres.yml:31,34,39,78`; no `dependabot.yml` | Pin full SHAs; add Dependabot for `github-actions` and `pip` | A4 |
| REPO-07 | medium | ci | `release.yml:6-12` runs on PRs and calls `ci.yml` again (`release.yml:82-87`), so the 4-OS suite runs twice per PR; no `concurrency` in `ci.yml`; no cache | Move the release matrix to the merge queue or a label; add `concurrency: cancel-in-progress`; cache the Sig archive keyed by its SHA-256 | A4 |
| REPO-17 | low | ci | No schedule, Debug build, fuzz, link check or license check; `-latest` runner labels; CI lacks the `macos-15-intel` and `windows-11-arm` runners that release ships (`release_matrix.py:41-45`) | Add the nightly and PR jobs below; pin runner images | A4 |
| REPO-18 | low | supply-chain | `requirements-test.txt:1-3` has no hashes; the direct-run default image is a tag (`test_postgres_compat.py:495`) | `pip install --require-hashes`; use the digest by default | A4 |
| REPO-21 | medium | ci | No workflow runs `sig fmt`. The format audit reported that `sig fmt --check` fails for all 16 RAMSQL `.sig` files on main and for 24 of 39 shipped ZPM SQL, db and platform files at 2f060c2 (not re-run for this page) | One formatting commit per repo, then a required `lint` job | A4 |
| TST-03 | medium | ci | ZPM's `native-sig` check fails on merged ZPM PRs (#76, #80), so a red check on the dependency RAMSQL pins has become normal. RAMSQL CI does not consume ZPM's check status for the pinned commit. | Fix or quarantine `native-sig` with an owner (A0.4); make RAMSQL's contract manifest (A3.4) the authority for the pinned ZPM commit. | A0, A4 |

## 7. Security considerations

- A moved action tag runs arbitrary code inside a job. In CI the token is
  read-only, but the same actions upload the artifacts that `release.yml`
  assembles and attests, so a compromised action could poison a release.
  SHA pins (REPO-05) close this.
- `pip` installs from PyPI without hashes (REPO-18). Docker images are pinned
  by digest.
- Denial of service: per-job timeouts of 20 and 45 minutes bound runaway tests.

## 8. Tests

- **Existing:** see the step list in section 2 and the inventory in
  [tools-integration-tests.md](tools-integration-tests.md).
- **Missing:** see REPO-17, REPO-18 and REPO-21 and the proposed gates below.

Proposed gates. "Required" means a required status check in the `main` /
`int/*` ruleset.

| Job | Trigger | Proves | Required |
| --- | --- | --- | --- |
| `lint` | PR, push | `sig fmt --check`, `sig ast-check`, forbidden-pattern lint (STRATEGY L0), ruff, `actionlint` + `zizmor` (SHA pins, permissions) | yes |
| `tooling-unit` | PR, push | release, packaging and qualification contracts (`tests/tooling/`), Linux only | yes |
| `contracts (os × Debug, ReleaseSafe)` | PR, push | `sig build test` on all 6 hosted release runners | yes |
| `integration (os)` | PR, push | pytest L5/L6 against the build, JUnit report, minimum assertion counts | yes |
| `differential (PG16/18 × mode)` | PR, push | L7 parity with digest-pinned PostgreSQL | yes |
| `docs-consistency` | PR | link check; versions agree across `build.sig.zon`, `src/root.sig`, `zpm.pkg.zon`, the RELEASE heading and CHANGELOG; license string matches LICENSE | yes |
| `supply-chain` | PR | dependency review, `pip --require-hashes` | yes |
| `bench-smoke` | PR | every bench and profile script runs on tiny inputs; S1 instruction counts (METHODOLOGY §6) | no, until stable |
| `fuzz-smoke` | PR (5 min) | L4 targets build and run without a trap | no, until stable |
| `nightly` | schedule | `test_large_runtime`, `test_production_postgres`, long fuzz, S2-S4 on a dedicated host | no |
| `release-matrix` | merge queue, tags | exact-artifact execution ([release-pipeline.md](release-pipeline.md)) | merge queue only |

## 9. Verification obligations

| Id | Kind | Statement | Status |
| --- | --- | --- | --- |
| VO-CI-1 | review | the ruleset's required checks equal the "yes" rows above | not started |
| VO-CI-2 | lint | every `uses:` is a 40-hex SHA and every job declares least-privilege permissions | not started |
| VO-CI-3 | manifest | every contract suite in the pinned ZPM is run or excluded with a reason (OVERVIEW §6) | not started (A3) |

## 10. Benchmarks

`ci.yml:149-154` builds and runs `ramsql-bench` (ReleaseFast) as a smoke test
with no threshold. `ci.yml:156-164` validates replay of production traces. No
PR performance gate exists yet. METHODOLOGY §6 specifies instruction-count
gates for PRs and wall-clock gates only on a dedicated host.

## 11. Open questions

- Merge queue, or a required label, for running `release-matrix` before merge?
- Who owns a dedicated benchmark host for nightly wall-clock gates (C7)?
- Should the 5 tooling unit tests stay on all 4 OSes?
