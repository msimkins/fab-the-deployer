# Contributing to fab-the-deployer

Thanks for considering a contribution. This document explains how changes are proposed,
reviewed, tested, and accepted.

## Before you start

- Search existing issues and pull requests before opening a new one.
- Open an issue for behavior changes, new tasks, configuration keys, or changes to remote
  command semantics. Small documentation fixes and typo corrections can go straight to a
  pull request.
- Security concerns should be reported privately to the maintainers rather than in a public
  issue. Do not include credentials, private keys, hostnames, database dumps, or `.env`
  contents in issues, logs, commits, or test fixtures.

## Development environment

Requirements: Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pre-commit install
uv run pre-commit run --all-files
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Use `uv add` / `uv remove` to change runtime dependencies and `uv add --dev` for development
dependencies. Commit the updated `uv.lock` with the change. Do not add a parallel
`requirements.txt` for the deployment tool itself.

`pre-commit` is configured in `.pre-commit-config.yaml` and is required for contributions.
Install the hook once per clone with `uv run pre-commit install`. The hooks enforce file
hygiene, Ruff linting with autofix, Ruff formatting, and the pytest suite. A pull request
must be clean under `uv run pre-commit run --all-files`.

The project targets Python 3.11+. Avoid syntax or APIs that require a newer interpreter.
Remote commands must work with POSIX sh-compatible shell syntax unless the task explicitly
uses a manager command that requires something else.

## What makes a change acceptable

A pull request is ready to merge when all of the following are true:

1. **The problem and behavior are clear.** The pull request explains the user-visible
   change, not just the implementation. Link the issue it closes.
2. **The change is scoped.** Unrelated refactors, formatting churn, or drive-by behavior
   changes are separate pull requests.
3. **Tests cover the change.** New behavior has automated tests where practical. Remote
   operations should be tested at the command-construction/config layer, as existing tests
   do. A bug fix should include a regression test.
4. **The full suite passes.** `uv run pytest`, `uv run ruff check .`, and
   `uv run ruff format --check .` all pass locally and in CI.
5. **Documentation is updated.** README examples, configuration tables, task docs, and
   `deploy.example.yaml` stay accurate. User-visible changes get a `CHANGELOG.md` entry
   under `Unreleased`.
6. **Secrets and privileged behavior are safe.** No credentials in code, tests, logs, or
   command lines. New sudo usage must be narrowly scoped, documented in README, and justified
   in the pull request.
7. **Backwards compatibility is considered.** Existing `deploy.yaml` files and task names
   should keep working unless a breaking change was discussed and approved. Destructive
   tasks must keep explicit confirmation or safety backups.
8. **The diff is reviewable.** Include tests and docs in the same commit series where that
   makes the change easier to understand.

At least one maintainer approval is required. The maintainer may ask for changes, split the
work, or decline a change that does not fit the project's scope. Approval is not final until
CI is green and the branch is up to date with the base branch.

## Branch and commit workflow

- Fork the repository and create a topic branch from the default branch.
- Use short, imperative commit subjects, for example:
  - `Add certbot renewal task`
  - `Detect Poetry projects during deploy`
  - `Fix SQLite restore backup path`
- Keep commits focused. Squash fixup commits before requesting final review when practical.
- Do not force-push a branch while a review is in progress unless the reviewer asks; if you
  must rewrite history, leave a comment explaining why.
- Do not commit generated archives, virtualenvs, `.env`, database dumps, logs, or editor
  state.
- Commit messages should explain **why** for non-obvious changes. Tests and docs can be in
  the same commit as the behavior they describe.

## Review process

1. Open a pull request with a summary, test plan, and linked issue.
2. CI checks run automatically: lint, formatting, and pytest.
3. A maintainer reviews for correctness, security, task ergonomics, documentation, and
   consistency with existing patterns.
4. Address review comments with additional commits. Reply to each thread when it is
   resolved so the reviewer can re-check it.
5. Once approved and green, a maintainer merges. Maintainers may use squash merge to keep
   the history readable.

Review is best-effort. If a pull request has no response for a reasonable period, a polite
comment is fine; do not repeatedly bump it. A change can be rejected when it adds
maintenance burden, duplicates an external tool, undermines self-contained deployment, or
requires broad privileged access without a compelling reason.

## Testing guidance

- Unit tests live in `tests/` and must not require SSH, a real VPS, sudo, or network access.
- Use fake contexts or pure helpers for command construction. If you add new remote behavior,
  split command generation from execution so it can be tested.
- Test both configuration-selected behavior and auto-detection where relevant.
- Template changes should be tested by rendering the template and asserting the important
  directives, as with the nginx/Apache tests.
- Archive changes should verify that secrets, virtualenvs, local databases, and excluded
  directories never enter a release.
- If a change affects database restore, verify that safety backups and service stop/start
  ordering remain intact.

## Documentation and changelog

- Update `README.md` for every new task, configuration key, manager, or privilege.
- Add a concise `Added`, `Changed`, `Fixed`, `Deprecated`, `Removed`, or `Security` entry to
  the `Unreleased` section of `CHANGELOG.md`.
- Keep examples using `uv run fab ...` and `DEPLOY_ENV=...` consistent with the project.
- Do not document behavior that is not implemented or tested.

## Security and privacy

- Never log secrets. Remote `.env` modes, temporary database credential files, and backup
  permissions are intentional; do not weaken them without discussion.
- Do not add a task that runs arbitrary local input as a privileged shell command. Quote
  values that become remote shell arguments.
- Treat SSH host names, deployment paths, certificate paths, and database names as
  potentially sensitive.
- Report suspected vulnerabilities privately to the maintainers.

## Contribution terms

By submitting a contribution you confirm that you have the right to submit the work and
that you are not knowingly including third-party code with incompatible terms. No separate
contributor license agreement is required.
