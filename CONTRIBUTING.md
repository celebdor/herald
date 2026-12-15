# Contributing to Herald

Thanks for contributing! Please read the guidelines below before opening a
pull request.

## Commit messages — Conventional Commits (required)

All commits **must** follow the
[Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/)
specification. This keeps history readable and lets tooling derive changelogs
and version bumps.

Format:

```
<type>[optional scope]: <description>

[optional body]

[optional footer(s)]
```

Allowed `type` values:

| Type       | Use for                                                        |
| ---------- | -------------------------------------------------------------- |
| `feat`     | A new feature                                                  |
| `fix`      | A bug fix                                                      |
| `docs`     | Documentation-only changes                                     |
| `test`     | Adding or correcting tests                                     |
| `refactor` | A code change that neither fixes a bug nor adds a feature      |
| `perf`     | A performance improvement                                      |
| `build`    | Build system or dependency changes                             |
| `ci`       | CI configuration and scripts                                   |
| `chore`    | Routine maintenance that doesn't touch `src`                   |
| `revert`   | Reverting a previous commit                                    |

Rules:

- The description is a short, imperative-mood summary ("add", not "added").
- Keep the subject line at 72 characters or fewer; don't end it with a period.
- Use the optional body to explain *what* and *why*, not *how*.
- Breaking changes **must** be flagged with a `!` after the type/scope
  (e.g. `feat!: drop Python 3.10 support`) and/or a `BREAKING CHANGE:` footer.
- A scope is encouraged when it clarifies the area touched, e.g.
  `feat(cli): ...`, `fix(config): ...`.

Examples:

```
feat(cli): support all CLI options as profile keys in prefs
fix(config): expire gather cache at UTC day boundary
docs: document profile keys in the README
```

Release notes for each tag are generated from these commits with
[git-cliff](https://git-cliff.org) (see `cliff.toml` and
`.github/workflows/release.yml`): each type becomes a section of the
GitHub Release notes, so the subject line you write is what readers see.

## Development setup

```bash
git clone https://github.com/celebdor/herald.git
cd herald
uv sync
```

Run the app from the checkout with `uv run herald` (see [README.md](README.md)
for configuration and usage).

## Running tests

```bash
uv run pytest tests/ -v
```

Note: if an editable install of Herald from another checkout exists on your
machine, it can shadow `src/`. If tests behave as if your changes aren't
there, check where the package resolves from:

```bash
uv run python -c "import herald.app; print(herald.app.__file__)"
```

and run against the checkout explicitly with `PYTHONPATH=src uv run pytest`.

## Before you open a PR

- Run the test suite: `uv run pytest tests/ -v`.
- Keep changes focused; prefer one logical change per commit.

## Releasing

Releases are cut by pushing a signed `vX.Y.Z` tag on `main`. The version comes
from the tag (via setuptools-scm), so there is no version to bump in
`pyproject.toml`.

```bash
git switch main && git pull
git tag -s v0.2.0 -m "herald v0.2.0"
git push origin v0.2.0
```

The [Release workflow](.github/workflows/release.yml) then runs the tests,
builds the sdist and wheel, publishes them to PyPI as `herald-tui` through
Trusted Publishing, and creates a GitHub Release with generated notes and the
artifacts attached. Pick the version from the Conventional Commits since the
last tag: `feat` bumps the minor, `fix` the patch, and breaking changes the
major (minor while we are on 0.x).

One-time setup per repository: a PyPI trusted publisher
for project `herald-tui`, owner `celebdor`, repository `herald`, workflow
`release.yml`, environment `pypi`, plus a `pypi` environment in the GitHub
repository settings.

## Re-running with an older gather cache

Herald caches gathered data per UTC day, so a normal run re-gathers once the
calendar rolls over. When iterating on the TUI or the drafting pipeline you
usually don't need fresh evidence — you can reuse a previous day's gather and
drafts to start the app in seconds without touching Jira, GitHub, or the LLM.

There are two caches (see [specs/data-flows.md](specs/data-flows.md) for the
full design):

1. **Gather cache** — `~/.cache/herald/<key>/cache_meta.json` (Linux; the
   platform cache directory on macOS/Windows). The key is a hash of the gather
   parameters (project, component, label, assignees, exclusions, days,
   explicit date range), and the entry is only considered fresh if the meta
   file's mtime falls on the current UTC day. The file stores the `date_dir`
   of the gathered data (`$XDG_DATA_HOME/herald/weekly-status/<end-date>`, or
   `~/.local/share/herald/weekly-status/<end-date>` on Linux, by default).
2. **Draft cache** — `~/.local/state/herald/drafts/<id>/<date>/drafts.json`,
   reused automatically whenever the fingerprint of the pruned input for an
   issue is unchanged. Draft reuse has no expiry — only changed inputs
   invalidate it.

To re-run against an older gather, refresh the meta file's mtime:

```bash
# Find the entry pointing at the date you want
for d in ~/.cache/herald/*/; do echo "$d: $(cat "$d/cache_meta.json")"; done

# Mark it fresh for today
touch ~/.cache/herald/<key>/cache_meta.json
```

Then run with exactly the same arguments (or profile) as the original run —
the cache key hashes them, so different flags resolve to a different
directory. The pipeline will log `Using cached data from …`, every issue whose
input is unchanged will report `Loaded <KEY> (cached draft)`, and the review
screen appears without any network or LLM calls.

Caveats:

- A relative `--output-dir` is resolved against the launch directory, so
  re-runs must start from the same place. The default XDG data path is
  absolute and has no such constraint; the draft cache is keyed by the
  resolved output-directory path.
- The evidence is still from the original gather date — the reporting window
  and any temporal framing in drafts reflect that day, not today.
- Use `--redraft` if you want to regenerate drafts (LLM calls) while keeping
  the gathered data, and `--refresh` to re-gather the data itself.

## Testing a worktree checkout against existing data

Gather output and draft state live in the platform data/state directories, so
every checkout of the same user shares them. A worktree run therefore sees the
main checkout's gathered data and drafts without any special setup; pass
`--output-dir` if you want an isolated data set instead.

```bash
cd ~/code/<path>/herald/.claude/worktrees/<name>
uv run herald <args>
```
