# End-to-end data flows

## Pipeline

```mermaid
flowchart TD
    C[CLI arguments and preferences] --> G[External Jira/GitHub gatherer]
    G --> F[Local manifest and per-issue JSON]
    F --> P[Prune one issue into JSON prompt]
    S[Analysis docs, format docs, writing rules] --> L[Anthropic or Vertex drafting API]
    P --> L
    L --> D[Saved drafts]
    D --> R[TUI review]
    F --> R
    R --> E[Editor or AI revision]
    E --> D
    R --> J[Markdown to ADF and Jira PUT]
    J --> V[Jira read-back content verification]
    V --> O[Published, failed, or unconfirmed outcome]
```

Source entry points are [`cli.py`](../src/herald/cli.py),
[`StatusUpdateApp._run_pipeline`](../src/herald/app.py), and
[`gather.py`](../src/herald/gather.py). The diagram shows conceptual data
dependencies; the pipeline currently completes batch drafting before review.

## Field discovery and review columns

`herald fields [query] [--issue KEY] [--json]` branches from the CLI before
resolving the external gatherer or starting the reporting app. It loads prefs
and Jira credentials, reads the field catalog from `GET /rest/api/3/field`, and
optionally reads `GET /rest/api/3/issue/<key>?fields=*all`. The destination is
`prefs.jira_url`. Field discovery does not require a reporting project, GitHub
credentials, or an LLM client.

[`fields.py`](../src/herald/fields.py) searches names and IDs case-insensitively,
plus raw JSON values when an issue is supplied. An exact ID match takes
precedence. Issue fields absent from the catalog are included using their IDs
as names. Human-readable output contains value previews and a TOML column
entry for a single match. JSON output preserves full values and distinguishes
an absent field (`present: false`) from a returned null value. Neither mode
writes preferences or gathered artifacts.

`[tui] columns` is an ordered array of built-in names and custom entries such
as `{label = "Priority", field = "priority.name"}`. Custom references resolve
relative to an issue's `fields` object; dotted paths traverse objects and arrays.
See the [configuration examples](../README.md#finding-column-fields).

On review mount and single/all-issue refresh, `ReviewScreen._load_jira_columns`
fetches the visible custom fields and target-version fields in the background.
It deduplicates root field IDs into one request per issue, with at most ten
concurrent requests per load. A later refresh supersedes an older response for
the same issue. Values render as plain text, with `-` for empty/missing values
and `Unavailable` plus a warning on request failure. Hiding all custom columns
and `target_version` skips these requests.

These live display values are independent of gathered evidence and draft
caching: they are not persisted or added to the LLM prompt. Configuring a column
therefore changes the review display, not the evidence used to generate a draft.

## Configuration and gathering boundary

`load_prefs` reads the requested TOML file or the XDG configuration location.
Named profile values fill options the user did not pass on the command line.

`run_gather` calls the bundled `StatusDataGatherer` in-process with a
`GatherConfig` built from the parsed options and preferences: project, output
directory, optional custom JQL, optional component and label, repeated
assignees/excluded assignees, lookback days, optional start/end dates, and
optional individual issue keys. Credentials come from `JIRA_USERNAME` and
`JIRA_API_TOKEN`; the GitHub token comes from `GITHUB_TOKEN` or `gh auth
token`. Gathering uses `prefs.jira_url`, the same URL as publishing. `[gather]`
preferences set the GitHub batch size, retry attempts, retry delay, and
concurrency directly on `GatherConfig`.

`--jql` is forwarded verbatim to the gatherer, where it replaces the entire
built-in root-issue query — including the `status != Closed` and
`status != "Release Pending"` guards. A profile that sets `jql` therefore owns
its own status filtering, and its `project`, `component`, `label`, `assignee`,
and `exclude` values have no effect on root selection. Explicit `--issue` keys
still take precedence over `--jql`. Either `project` or `jql` must be supplied.

The gatherer owns the API queries, pagination, PR matching, and descendant
traversal. Its logs are forwarded to the pipeline log, and an exception
propagates as a gather failure. The returned manifest is validated against
`MANIFEST_SCHEMA_VERSION` and must provide `config.date_range.start`/`end` and
an `issues` list with issue keys. Herald constructs the artifact directory as
`<output-dir>/<end-date>`. Issue entries may also carry optional `summary`,
`status`, and `assignee` display fields, which the review table's built-in
columns show directly; missing values fall back to `-`. These are expected as
strings — structured values are rendered best-effort rather than trusted — and,
like the Jira-sourced columns, are display-only: they never reach the LLM
prompt.

| Artifact | Writer | Consumers |
| --- | --- | --- |
| `<date-dir>/manifest.json` | Herald only — the gatherer returns the manifest without writing it. Herald stamps `gathered_at` and per-issue capture times, merges single-issue refreshes into the existing file, and never persists a zero-issue gather | Gather-cache loader, pipeline issue list, temporal prompt context |
| `<date-dir>/issues/<key>.json` | Bundled gatherer | Draft pruning, previous-status display, refresh, optional coding agent |
| `<state-dir>/drafts/<output-dir-id>/<date>/drafts.json` | Herald | Batch reuse, review edits/revisions |
| `<state-dir>/drafts/<output-dir-id>/<date>/draft_inputs.json` | Herald | Confirms that a saved draft matches the exact current pruned evidence input |
| `<platform-cache>/herald/<cache-key>/cache_meta.json` | Herald | Gather-cache lookup; stores `date_dir` |
| Temporary draft/prompt Markdown files | Herald | External editor or coding agent; removed after handoff |

On Linux, `<state-dir>` is `$XDG_STATE_HOME/herald` or `~/.local/state/herald`.
Existing `<date-dir>/drafts.json` and `draft_inputs.json` files are read as a
legacy fallback; the next save writes them under `<state-dir>`.

For the temporal evidence contract, Herald resolves `reporting_window` from the
manifest: a valid recorded window (offset-aware `start`, `end_exclusive`, IANA
`timezone`) is used as-is, and otherwise Herald derives one from the gatherer's
date-only `config.date_range` — `start` at midnight UTC of the start date,
`end_exclusive` at midnight UTC of the day after the end date, `timezone`
`"UTC"` — and writes it back into the persisted manifest. The interval is
half-open. The gatherer selects events by comparing each timestamp's own date,
inclusive at both ends, without timezone conversion; the midnight-UTC half-open
bounds reproduce that selection for the UTC-offset timestamps Jira and GitHub
emit. A window that cannot be resolved is represented to the model as unknown
and produces a warning. Herald adds a UTC `gathered_at` timestamp after each
fresh full gather and records capture times in `issue_gathered_at`. A
single-issue refresh updates only that issue's time and carries the freshly
resolved window; untouched legacy issue data stays unknown.
An unresolved window is represented to the model as unknown. Manifest and
per-issue files carry `schema_version`; a cache entry with a different version
is discarded rather than parsed defensively. Issue files must provide dated
`events_in_window`, `carry_forward_context`, and explicit `undated_activity`;
Herald checks event timestamps against the manifest window. PR state and
activity counts are not treated as events; the gatherer emits individual dated
merge, commit, review, comment, and transition events.

The gathered issue files contain more context than the reduced drafting input.
The [initial drafting contract](initial-drafting.md) lists every forwarded
field. Previous status is loaded separately from each issue file's
`issue.current_status_summary`; it is a gather-time snapshot, not necessarily
the previous calendar week's report or a freshly re-read Jira value.

## Caching

There are two separate caches:

1. **Gather reuse:** a SHA-256-derived key covers project, custom JQL, component,
   label, sorted assignees/exclusions, days, and explicit start/end dates. Every
   one of these values is hashed even when custom JQL makes the filters
   irrelevant to root selection, so only identical option sets share a cache
   entry. Cache metadata must have been written on the current UTC day and point
   to an existing manifest with the current schema version. A hit skips the
   gather. `--refresh` bypasses this lookup.
2. **Draft reuse:** State `drafts.json` maps issue keys to text for each output
   directory and date. `draft_inputs.json` stores a SHA-256 fingerprint of the exact pruned JSON
   input. Herald reuses a draft only when that fingerprint matches; source,
   reporting-window, gather-time, or evidence changes trigger a new draft.
   `--redraft` bypasses draft reuse while leaving gather-cache reuse enabled.
   Existing drafts in the gathered-data directory are read as a migration
   fallback and copied into XDG state on the next save. The model and
   writing-rules configuration are not part of the fingerprint.

Gather cache identity omits Jira instance and output directory. Draft storage
is scoped by output directory and end date, not by filters or complete range;
input fingerprints prevent reuse when the resulting issue evidence differs.
Changing only the model or writing rules does not invalidate a draft. These
broader cache identity limitations remain tracked in
[issue #5](https://github.com/celebdor/herald/issues/5).

## Review and revision

Review initially receives manifest issues, draft strings, the reduced issue
summaries, and previous filed statuses. The table and stacked text panes show
draft and previous status. There is currently no Evidence pane or persistent
review-decision storage.

| Revision path | Inputs | Access / output |
| --- | --- | --- |
| `$EDITOR` | Current draft in a temporary Markdown file | User edits locally; resulting text replaces and saves the draft; comment lines beginning `#` are removed |
| API revision | Reduced issue summary, current draft, user's instruction | One or more Anthropic/Vertex calls (a truncated response is retried once with a doubled output limit) with the temporal evidence rules and formatting instruction; no tools or conversation history; output limit from `[llm].max_tokens` (default 8192) |
| Coding-agent revision | Summary, instruction, temporary draft path, gathered issue/data-directory paths when available | External CLI receives the temporal evidence rules, can read fuller gathered JSON and use tools such as `gh`; revised draft file is read back and saved |

API revisions do not reuse the initial analysis documents or writing-rules
system prompt, but they retain the temporal evidence rules and issue summary.
A configured coding agent is used only when its executable can
be resolved; otherwise revision falls back to the API path. Agent behavior
depends on its own environment/configuration and can access more than the
initial drafting API.

## Refresh

Single-issue refresh bypasses gather caching, gathers that issue in-process,
merges its manifest entries, reloads its issue JSON, prunes it, and makes
a new initial-style drafting call using the session's system prompt. It
replaces the working draft and summary and clears that issue's review result.

Refresh-all gathers the whole scope, deletes the saved draft cache before
batch drafting, and updates working drafts and summaries. At this baseline it
retains the existing review issue list and previous-status snapshots rather
than rebuilding them from the new manifest. Neither refresh path has draft
version history or protection for manual edits. See
[issue #4](https://github.com/celebdor/herald/issues/4).

## Jira publication

`a` starts publication and `p` retries a failed/unconfirmed publication.
[`update_jira_status`](../src/herald/jira.py) converts the draft Markdown to
ADF and PUTs `fields.customfield_10814` to
`<prefs.jira_url>/rest/api/3/issue/<key>`. A successful HTTP write is followed by
a GET for that field and normalized ADF comparison with the submitted value.
Normalization ignores `version` keys and mark ordering, but preserves content
array order.

- A matching read-back is **published** and counts under Updated.
- A rejected write is **failed** in the review flow.
- Transport uncertainty, failed read-back, absent field, or mismatched content
  is **unconfirmed** and does not count as published.

Duplicate writes for an issue are blocked while publishing, and already
published results cannot be published again through the same action. Quitting
review waits for its tracked publications before closing the HTTP session and
showing the summary. Outcomes and decisions remain in memory; they are not
restored on reopening ([issue #3](https://github.com/celebdor/herald/issues/3)).

The API write and read-back do not send further data to the drafting model.
The session's final summary also fetches model-pricing metadata separately to
estimate cost; that request does not include the issue payload.

## Planned contract changes

- [PR #8](https://github.com/celebdor/herald/pull/8): draft validation and
  separate quiet/missing-data/drafting-failure/invalid-output outcomes; the
  batch return tuple gains an outcomes mapping.
- [Issue #6](https://github.com/celebdor/herald/issues/6): a hidden-by-default,
  toggleable Evidence pane. Saved raw issue data must remain distinguishable
  from the narrower context actually supplied to a particular model call.
- [Issue #3](https://github.com/celebdor/herald/issues/3): durable session outcomes.
- [Issue #4](https://github.com/celebdor/herald/issues/4): recoverable draft history.
- [Issue #5](https://github.com/celebdor/herald/issues/5): reliable cache context/freshness.

Change these sections to implemented behavior when the corresponding code
lands, including any changed field mappings in the initial drafting contract.
