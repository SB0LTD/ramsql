# Qualified release publication

A successful full release matrix publishes its exact assembled bundle. Manual
runs with `publish=false` produce a unique GitHub
prerelease named `ci-v<VERSION>-run.<RUN_ID>.<RUN_ATTEMPT>`. These releases use
`--prerelease --latest=false`: the normal release and latest designation stay
unchanged. Package names and embedded versions retain their source version;
the release notes identify the tested revision and workflow evidence.

Tag pushes and manual runs with `publish=true` retain the existing normal
`v<VERSION>` release behavior. Development source versions remain prereleases;
stable normal releases still require the production gate. Candidate publication
requires the same complete matrix, checksums and exact-image evidence. It does
not assert production readiness or universal benchmark superiority.

Candidate tags start with `ci-`, outside the `v*` release trigger, so publication
cannot recursively launch another full matrix even when performed by a maintainer.
Neither normal nor candidate publication moves an existing tag or overwrites a
release. A full rerun gets a new run-attempt suffix.

A pull request with the `full-qualification` label runs the same matrix and keeps
its bundle as a workflow artifact. It is never attested or published, from a fork
or from this repository. A maintainer can dispatch the revision from a branch in
this repository to publish its candidate. No `pull_request_target` elevation or external write token is used.
All publication follows successful assembly; failed or incomplete matrices cannot
publish. The source checkout in the publishing job is the exact validated commit.

Validation: `python tools/test_release_publication.py` and
`python tools/test_release.py`. The policy contract starts red without the new
module and covers normal/development tags, manual validation, unique run identity,
pull request isolation and malformed contexts. Hosted qualification proves actual uploads.

## Pull request checks and full qualification

PRs and pushes to `main` run a Linux ReleaseSafe source job and build every
release package and SB0 image with the release's own workflow files, unless the
changed files cannot affect them ([CI](modules/ramsql/ci.md)). The source job checks
the packaged toolchain and build, CLI, capacity planning, TCP framing, independent
PostgreSQL/MySQL/SQL Server clients, SCRAM, concurrent writes and durable restart.
One of five read-path suites is picked from the tested commit SHA and recorded
in the run summary. ZPM pin changes still trigger the focused PostgreSQL
inventory workflow.

**Rotating qualification** runs one broader lane nightly on the default branch.
Each shuffled cycle of eight scheduled runs covers four native OS lanes and the
memory and durable-SCRAM lanes for PostgreSQL 16 and 18. Rerunning a job selects
the same lane. If GitHub drops a scheduled event before creating a run, the
next run takes the next slot. Review any failed or cancelled lane in Actions.

Apply `full-qualification` to start the complete release matrix on the current
PR revision. Reapply it after a change when a fresh qualification is needed.
Maintainers can also run **CI** for the full source matrix, or **Release matrix**
for the complete exact-artifact qualification and publication.

```sh
gh workflow run ci.yml --ref <branch>
gh workflow run ci.yml --ref <branch> -f stock_tooling_only=true
gh workflow run release.yml --ref <branch> -f publish=false
gh workflow run release.yml --ref main -f tag=v0.4.0-supremacy.1 -f publish=true -f release_title=Supremacy
```
