"""Preferences and headless review tests; no network or credentials required."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from textual.app import App
from textual.widgets import DataTable

from herald.app import ReviewScreen
from herald.config import DEFAULT_COLUMNS, UserPrefs, load_prefs
from herald.jira import _issue_url, format_jira_field, get_issue_fields, jira_field_value
from herald.llm import TokenUsage
from herald.status_analysis import MANIFEST_SCHEMA_VERSION


@pytest.mark.parametrize("content", ["", '[llm]\nmodel = "test"'])
def test_default_columns(tmp_path, content):
    path = tmp_path / "prefs.toml"
    assert load_prefs(path).columns == list(DEFAULT_COLUMNS)
    path.write_text(content)
    assert load_prefs(path).columns == list(DEFAULT_COLUMNS)


def test_columns_from_prefs(tmp_path):
    path = tmp_path / "prefs.toml"
    path.write_text('[tui]\ncolumns = ["action", "target_version", "key"]\n'
                    '[jira]\ntarget_version_field = "fixVersions"')
    prefs = load_prefs(path)
    assert prefs.columns == ["action", "target_version", "key"]
    assert prefs.target_version_field == "fixVersions"


@pytest.mark.parametrize("value", ['[]', '"key"', '["key", "key"]', '["typo"]', '[1]'])
def test_invalid_columns(tmp_path, value):
    path = tmp_path / "prefs.toml"
    path.write_text(f"[tui]\ncolumns = {value}")
    with pytest.raises(ValueError, match=r"\[tui\] columns"):
        load_prefs(path)


@pytest.mark.parametrize("value", [
    '""', '" "', 'false', '[]', '123',
    '"Target Version"',  # Display name, not a field ID.
    '"*all"',            # Would request every field.
    '"priority.name"',   # Dotted paths are not supported for this value.
])
def test_invalid_version_field(tmp_path, value):
    path = tmp_path / "prefs.toml"
    path.write_text(f"[jira]\ntarget_version_field = {value}")
    with pytest.raises(ValueError, match="target_version_field"):
        load_prefs(path)


def test_version_field_is_stripped(tmp_path):
    path = tmp_path / "prefs.toml"
    path.write_text('[jira]\ntarget_version_field = " fixVersions "')
    assert load_prefs(path).target_version_field == "fixVersions"


@pytest.mark.parametrize(("key", "path"), [
    ("ABC-1", "/rest/api/3/issue/ABC-1"),
    ("../search", "/rest/api/3/issue/..%2Fsearch"),          # No dot-segment resolution.
    ("ABC-1?fields=*all", "/rest/api/3/issue/ABC-1%3Ffields%3D%2Aall"),  # No query injection.
    ("ABC%31", "/rest/api/3/issue/ABC%2531"),                 # No percent decoding.
    ("ABC-2#comment", "/rest/api/3/issue/ABC-2%23comment"),   # No fragment truncation.
])
def test_issue_url_keeps_key_in_one_segment(key, path):
    assert _issue_url("https://jira/", key) == "https://jira" + path


@pytest.mark.parametrize(("fields", "expected"), [
    ({"customfield_10855": [{"name": "4.22"}, {"name": "4.23"}, {"name": "4.22"}],
      "fixVersions": [{"name": "4.21"}]}, ["4.22", "4.23"]),
    ({"customfield_10855": [], "fixVersions": [{"name": "4.21"}]}, ["4.21"]),
    ({"fixVersions": []}, []),
    ({"customfield_10855": "4.22"}, ["4.22"]),
    ({"customfield_10855": {"value": "4.22"}}, ["4.22"]),
])
def test_target_versions(fields, expected):
    response = AsyncMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {"fields": fields}
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    assert asyncio.run(get_issue_fields(
        session, "https://jira/", {}, "ABC-1", ["customfield_10855", "fixVersions", "customfield_10855"],
    )) == fields
    assert session.get.call_args.args == ("https://jira/rest/api/3/issue/ABC-1",)
    assert session.get.call_args.kwargs["params"] == {
        "fields": "customfield_10855,fixVersions",
    }
    response.raise_for_status.assert_called_once()
    assert format_jira_field(fields.get("customfield_10855") or fields.get("fixVersions")) == (", ".join(expected) or "-")


class ReviewApp(App):
    def __init__(self, review):
        super().__init__()
        self.review = review

    def on_mount(self):
        self.push_screen(self.review)


def make_review(columns):
    return ReviewScreen(
        [{"key": "ABC-1", "summary": "First", "status": "In Progress", "assignee": "alice"},
         {"key": "ABC-2", "summary": "Second"}],
        {"ABC-1": "* Color Status: Green\nWork is progressing.", "ABC-2": "invalid"},
        {}, {}, None, "model", TokenUsage(), "https://jira", {},
        prefs=UserPrefs(columns=columns),
    )


@pytest.mark.parametrize("columns", [
    list(DEFAULT_COLUMNS),
    ["action", "target_version", "color", "summary", "key", "status", "assignee"],
    ["summary"],
])
def test_review_actions_with_configured_columns(monkeypatch, columns):
    lookup = AsyncMock(return_value={"customfield_10855": ["4.22", "4.23"]})
    monkeypatch.setattr("herald.app.get_issue_fields", lookup)

    async def run():
        review = make_review(columns)
        app = ReviewApp(review)
        async with app.run_test() as pilot:
            await pilot.pause()
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert [key.value for key in table.columns] == columns
            assert review._current_key() == "ABC-1"
            if "target_version" in columns:
                assert str(table.get_cell("ABC-1", "target_version")) == "4.22, 4.23"
                assert lookup.await_count == 2
                lookup.return_value = {}
                await review._load_jira_columns(["ABC-1"])
                assert str(table.get_cell("ABC-1", "target_version")) == "-"
            else:
                lookup.assert_not_awaited()
            if "assignee" in columns:
                assert table.get_cell("ABC-1", "assignee") == "alice"
                assert table.get_cell("ABC-2", "assignee") == "-"
            review.action_skip()
            assert review.results["ABC-1"].action == "skipped"
            assert review._current_key() == "ABC-2"
            review.action_approve()  # Invalid draft must be safe with color/action hidden.
            assert "ABC-2" not in review.results
            if "action" in columns:
                assert table.get_cell("ABC-1", "action") == "Skipped"
                assert table.get_cell("ABC-2", "action") == "Invalid draft"
            review._do_search("abc-1")  # Search by key even when that column is hidden.
            assert review._current_key() == "ABC-1"
            review.action_cursor_down()
            monkeypatch.setattr("herald.app.request_changes_api", AsyncMock(
                return_value="* Color Status: Yellow\nWaiting for approval.",
            ))
            await review._do_request_changes("ABC-2", "invalid", "", "Fix draft")
            if "color" in columns:
                assert table.get_cell("ABC-2", "color") == "Yellow"
            monkeypatch.setattr(review, "_start_jira_update", MagicMock())
            review.action_approve()
            review._start_jira_update.assert_called_once()
            assert review.results["ABC-2"].action == "approved"
            assert review._current_key() == "ABC-2"
    asyncio.run(run())


def test_version_lookup_failure_is_visible_and_recoverable(monkeypatch):
    lookup = AsyncMock(side_effect=aiohttp.ClientError("offline"))
    monkeypatch.setattr("herald.app.get_issue_fields", lookup)

    async def run():
        review = make_review(["target_version", "summary"])
        app = ReviewApp(review)
        async with app.run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert str(table.get_cell("ABC-1", "target_version")) == "Unavailable"
            lookup.side_effect = None
            lookup.return_value = {"customfield_10855": ["4.23"]}
            await review._load_jira_columns(["ABC-1"])
            assert str(table.get_cell("ABC-1", "target_version")) == "4.23"
            review.action_skip()
            assert review.results["ABC-1"].action == "skipped"
    asyncio.run(run())


def test_unexpected_field_error_is_logged_and_degrades(monkeypatch, caplog):
    """A bug (not an outage) still shows Unavailable, but leaves a traceback."""
    lookup = AsyncMock(side_effect=KeyError("fields"))
    monkeypatch.setattr("herald.app.get_issue_fields", lookup)

    async def run():
        review = make_review(["target_version"])
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert str(table.get_cell("ABC-1", "target_version")) == "Unavailable"

    with caplog.at_level(logging.ERROR, logger="herald.app"):
        asyncio.run(run())
    assert "Unexpected error loading Jira fields for ABC-1" in caplog.text
    assert any(record.exc_info for record in caplog.records)


def test_manifest_display_fields_render_structured_values():
    """A gatherer emitting structured summary/status/assignee must not crash the table."""
    review = ReviewScreen(
        [{"key": "ABC-1", "summary": {"text": "ignored"}, "status": ["Done"],
          "assignee": {"displayName": "alice"}}],
        {"ABC-1": "* Color Status: Green\nWork is progressing."},
        {}, {}, None, "model", TokenUsage(), "https://jira", {},
        prefs=UserPrefs(columns=["key", "summary", "status", "assignee", "color", "action"]),
    )

    async def run():
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert str(table.get_cell("ABC-1", "summary")).startswith('{"text"')
            assert str(table.get_cell("ABC-1", "status")) == "Done"
            assert table.get_cell("ABC-1", "assignee") == "alice"
    asyncio.run(run())


def test_superseded_load_does_not_warn_or_overwrite(monkeypatch):
    """An in-flight load must not overwrite or warn after a newer load starts."""
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def lookup(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:  # The superseded request: delayed, then fails late.
            started.set()
            await release.wait()
            raise RuntimeError("late failure")
        return {"priority": {"name": "Second" if calls == 4 else "Mount"}}

    monkeypatch.setattr("herald.app.get_issue_fields", lookup)
    notify = MagicMock()
    monkeypatch.setattr(ReviewApp, "notify", notify)

    async def run():
        review = make_review([{"field": "priority.name", "label": "Priority"}])
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()  # Initial on-mount load.
            table = review.query_one(DataTable)
            column = "jira:priority.name"
            assert str(table.get_cell("ABC-1", column)) == "Mount"
            first = asyncio.create_task(review._load_jira_columns(["ABC-1"]))
            await started.wait()
            second = asyncio.create_task(review._load_jira_columns(["ABC-1"]))
            await second
            assert str(table.get_cell("ABC-1", column)) == "Second"
            release.set()
            await first
            assert str(table.get_cell("ABC-1", column)) == "Second"
            assert calls == 4  # One request per issue on mount, then the overlapping pair.
            notify.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("refresh_all", [False, True])
@pytest.mark.parametrize("columns", [["assignee", "action", "status", "target_version", "color"], ["summary"]])
def test_refresh_updates_configured_columns(monkeypatch, tmp_path, refresh_all, columns):
    lookup = AsyncMock(return_value={"customfield_10855": ["4.22"]})
    monkeypatch.setattr("herald.app.get_issue_fields", lookup)
    updated = {"key": "ABC-1", "summary": "Updated", "status": "Done", "assignee": "bob"}
    monkeypatch.setattr("herald.app.run_gather", AsyncMock(
        return_value=(tmp_path, {"issues": [updated, {"key": "ABC-2", "summary": "Second"}]}),
    ))
    draft = "* Color Status: Yellow\nWaiting for approval."
    monkeypatch.setattr("herald.app.draft_ryg", AsyncMock(return_value=draft))
    monkeypatch.setattr("herald.app.batch_draft", AsyncMock(return_value=(
        {"ABC-1": draft}, {}, [], {"ABC-1": "drafted"},
    )))
    monkeypatch.setattr("herald.app.save_draft_input", MagicMock())
    monkeypatch.setattr("herald.app._drafts_path", lambda _: tmp_path / "drafts.json")
    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "ABC-1.json").write_text(json.dumps({
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "issue": {"key": "ABC-1"},
        "prs": [],
        "missing_prs": [],
        "events_in_window": [],
        "events_in_window_complete": True,
    }))

    async def run():
        review = make_review(columns)
        monkeypatch.setattr(review, "_save_drafts", MagicMock())
        app = ReviewApp(review)
        async with app.run_test():
            await review.workers.wait_for_complete()
            lookup.return_value = {"customfield_10855": ["4.23"]}
            if refresh_all:
                await review._do_refresh_all()
            else:
                await review._do_refresh("ABC-1")
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert review.drafts["ABC-1"] == draft
            if "status" in columns:
                assert table.get_cell("ABC-1", "status") == "Done"
                assert table.get_cell("ABC-1", "assignee") == "bob"
                assert str(table.get_cell("ABC-1", "target_version")) == "4.23"
                assert table.get_cell("ABC-1", "color") == "Yellow"
                assert table.get_cell("ABC-1", "action") == "-"
            else:
                assert table.get_cell("ABC-1", "summary") == "Updated"
                lookup.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("refresh_all", [False, True])
def test_refresh_shows_new_draft_after_loading(monkeypatch, tmp_path, refresh_all):
    """The draft written while the loading indicator covers the panel must be visible."""
    monkeypatch.setattr("herald.app.get_issue_fields", AsyncMock(return_value={}))
    manifest = {"issues": [{"key": "ABC-1"}, {"key": "ABC-2"}]}

    async def slow_gather(*args, **kwargs):
        # Long enough for the loading indicator to be laid out over the panel.
        await asyncio.sleep(0.2)
        return tmp_path, manifest

    draft = "* Color Status: Yellow\nWaiting for approval."
    monkeypatch.setattr("herald.app.run_gather", slow_gather)
    monkeypatch.setattr("herald.app.draft_ryg", AsyncMock(return_value=draft))
    monkeypatch.setattr("herald.app.batch_draft", AsyncMock(return_value=(
        {"ABC-1": draft}, {}, [], {"ABC-1": "drafted"},
    )))
    monkeypatch.setattr("herald.app.save_draft_input", MagicMock())
    monkeypatch.setattr("herald.app._drafts_path", lambda _: tmp_path / "drafts.json")
    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "ABC-1.json").write_text(json.dumps({
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "issue": {"key": "ABC-1"},
        "prs": [],
        "missing_prs": [],
        "events_in_window": [],
        "events_in_window_complete": True,
    }))

    async def run():
        review = make_review(list(DEFAULT_COLUMNS))
        review.args = MagicMock()
        monkeypatch.setattr(review, "_save_drafts", MagicMock())
        async with ReviewApp(review).run_test() as pilot:
            await review.workers.wait_for_complete()
            await pilot.pause()
            if refresh_all:
                review.action_refresh_all()
            else:
                review.action_refresh()
            await review.workers.wait_for_complete()
            await pilot.pause()
            panel = review.query_one("#draft-panel")
            text = "\n".join(line.text for line in panel.lines)
            assert "New draft — ABC-1" in text
            assert "Color Status: Yellow" in text
    asyncio.run(run())


def test_custom_columns_from_prefs(tmp_path):
    path = tmp_path / "prefs.toml"
    path.write_text('''[tui]
columns = ["key", {label = "Priority", field = "priority.name"},
           {field = "customfield_12345"}, "action"]
''')
    prefs = load_prefs(path)
    assert [(column.key, column.label, column.field) for column in prefs.resolved_columns] == [
        ("key", "Key", None),
        ("jira:priority.name", "Priority", "priority.name"),
        ("jira:customfield_12345", "customfield_12345", "customfield_12345"),
        ("action", "Action", None),
    ]


@pytest.mark.parametrize("columns", [
    [{"label": "Missing field"}], [{"field": ""}], [{"field": 123}],
    [{"field": "priority..name"}], [{"field": "priority,*all"}],
    [{"field": "priority", "label": ""}], [{"field": "priority", "label": False}],
    [{"field": "priority", "typo": "Priority"}],
    [{"field": "priority"}, {"field": "priority", "label": "Again"}],
])
def test_invalid_custom_columns(columns):
    with pytest.raises(ValueError, match=r"\[tui\] columns"):
        UserPrefs(columns=columns)


@pytest.mark.parametrize(("reference", "expected"), [
    ("priority.name", "High"), ("components.name", "Networking, API"),
    ("assignee", "Alice"), ("customfield_12345", "0"),
    ("customfield_12346", "false"), ("missing.name", "-"),
    ("components.missing", "-"), ("labels", "alpha, [red]literal[/red]"),
    ("details", '{"nested":{"count":2}}'),
])
def test_custom_field_rendering(reference, expected):
    fields = {
        "priority": {"name": "High"},
        "components": [{"name": "Networking"}, {"name": "API"}],
        "assignee": {"displayName": "Alice", "name": "alice123"},
        "customfield_12345": 0, "customfield_12346": False,
        "labels": ["alpha", "[red]literal[/red]"],
        "details": {"nested": {"count": 2}},
    }
    assert format_jira_field(jira_field_value(fields, reference)) == expected


@pytest.mark.parametrize("with_target", [False, True])
def test_custom_columns_share_requests_and_refresh(monkeypatch, with_target):
    columns = [
        {"field": "priority.name", "label": "Priority"},
        {"field": "priority.id", "label": "Priority ID"},
        {"field": "components.name"}, {"field": "labels"},
        {"field": "customfield_12345"}, "action",
    ]
    if with_target:
        columns += ["target_version", {"field": "customfield_10855"}]
    lookup = AsyncMock(return_value={
        "priority": {"name": "High", "id": "1"},
        "components": [{"name": "API"}, {"name": "Networking"}],
        "labels": ["[red]literal[/red]"], "customfield_10855": [{"name": "4.22"}],
    })
    monkeypatch.setattr("herald.app.get_issue_fields", lookup)

    async def run():
        review = make_review(columns)
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(DataTable)
            assert lookup.await_count == 2  # One request per issue, regardless of column count.
            requested = ["priority", "components", "labels", "customfield_12345"]
            if with_target:
                requested += ["customfield_10855", "fixVersions"]
            assert lookup.call_args.args[-1] == requested
            assert str(table.get_cell("ABC-1", "jira:priority.name")) == "High"
            assert str(table.get_cell("ABC-1", "jira:priority.id")) == "1"
            assert str(table.get_cell("ABC-1", "jira:components.name")) == "API, Networking"
            # Placeholders skip width recalculation; final values must still fit.
            assert table.columns["jira:components.name"].width >= len("API, Networking")
            assert str(table.get_cell("ABC-1", "jira:customfield_12345")) == "-"
            assert table.get_cell("ABC-1", "jira:labels").plain == "[red]literal[/red]"
            if with_target:
                assert str(table.get_cell("ABC-1", "target_version")) == "4.22"
                assert str(table.get_cell("ABC-1", "jira:customfield_10855")) == "4.22"
            lookup.side_effect = aiohttp.ClientError("offline")
            await review._load_jira_columns(["ABC-1"])
            assert str(table.get_cell("ABC-1", "jira:priority.name")) == "Unavailable"
            review.action_skip()
            assert table.get_cell("ABC-1", "action") == "Skipped"
            lookup.side_effect = None
            lookup.return_value = {"priority": {"name": "Low"}}
            await review._load_jira_columns(["ABC-1"])
            assert str(table.get_cell("ABC-1", "jira:priority.name")) == "Low"
    asyncio.run(run())


def test_column_resize_mouse():
    """Header divider drag resizes a column; double-click auto-fits."""
    from rich.style import Style
    from textual import events

    from herald.app import IssueTable

    async def run():
        review = make_review(["key", "summary", "color"])
        async with ReviewApp(review).run_test(size=(100, 20)) as pilot:
            await pilot.pause()
            table = review.query_one(IssueTable)
            # _set_col_width enforces a minimum and disables auto_width.
            table._set_col_width("summary", 50)
            assert table.columns["summary"].width == 50
            assert not table.columns["summary"].auto_width
            table._set_col_width("summary", 2)
            assert table.columns["summary"].width == table.MIN_COL_WIDTH
            table._fit_col("summary")
            assert table.columns["summary"].auto_width

            # Drag the first column divider 5 cells wider.
            label_w = int(table._row_label_column_width) if hasattr(table, "_row_label_column_width") else 0
            first_key = table.ordered_columns[0].key
            divider_x = label_w + table.ordered_columns[0].get_render_width(table) - int(table.scroll_x)
            style = Style(meta={"row": -1, "column": 0})
            down = events.MouseDown(table, x=divider_x, y=0, delta_x=0, delta_y=0, button=1, shift=False, meta=False, ctrl=False, style=style)
            before_width = table.columns[first_key].width if not table.columns[first_key].auto_width else table.columns[first_key].content_width
            table.on_mouse_down(down)
            assert table._drag_key == first_key
            move = events.MouseMove(table, x=divider_x + 5, y=0, delta_x=5, delta_y=0, button=1, shift=False, meta=False, ctrl=False, style=style)
            table.on_mouse_move(move)
            assert table.columns[first_key].width == before_width + 5
            assert not table.columns[first_key].auto_width
            up = events.MouseUp(table, x=divider_x + 5, y=0, delta_x=0, delta_y=0, button=1, shift=False, meta=False, ctrl=False, style=style)
            table.on_mouse_up(up)
            assert table._drag_key is None

            # Double-click divider auto-fits.
            table._set_col_width(first_key, 40)
            assert not table.columns[first_key].auto_width
            divider_x2 = (int(table._row_label_column_width) if hasattr(table, "_row_label_column_width") else 0) + table.ordered_columns[0].get_render_width(table) - int(table.scroll_x)
            style2 = Style(meta={"row": -1, "column": 0})
            down2 = events.MouseDown(table, x=divider_x2, y=0, delta_x=0, delta_y=0, button=1, shift=False, meta=False, ctrl=False, style=style2)
            table.on_mouse_down(down2)
            table.on_mouse_down(down2)  # second quick click
            assert table.columns[first_key].auto_width

    asyncio.run(run())


def test_natural_sort_key():
    """Embedded numbers compare numerically and never mix types."""
    from herald.app import IssueTable

    ordered = sorted(
        ["P10", "P2", "p1", "2.10.0", "2.9.0", "Unavailable"],
        key=IssueTable._natural_key,
    )
    assert ordered == ["2.9.0", "2.10.0", "p1", "P2", "P10", "Unavailable"]


def test_header_sort_keeps_cursor_and_sinks_placeholders(monkeypatch):
    """Sorting follows the highlighted row (panels stay in sync) and
    placeholder cells sink to the bottom in both directions."""
    from herald.app import IssueTable

    async def run():
        review = make_review(["key", "summary", "status"])
        async with ReviewApp(review).run_test() as pilot:
            await review.workers.wait_for_complete()
            table = review.query_one(IssueTable)

            # Spy on panel refreshes: the RowHighlighted posted by the
            # post-sort cursor re-anchor must drive the panes.
            seen = []
            real_update_panels = review._update_panels
            monkeypatch.setattr(review, "_update_panels", lambda: (
                seen.append(review._current_key()), real_update_panels(),
            ))

            key_col = table.key_column
            summary_col = table.columns["summary"].key
            status_col = table.columns["status"].key
            assert review._current_key() == "ABC-1"

            # Descending key sort flips the rows; the cursor must follow
            # ABC-1 to its new index instead of highlighting ABC-2.
            table.sort_by_column(key_col)   # ascending: no change
            table.sort_by_column(key_col)   # descending
            assert [row.key.value for row in table.ordered_rows] == ["ABC-2", "ABC-1"]
            assert review._current_key() == "ABC-1"
            await pilot.pause()
            assert seen and seen[-1] == "ABC-1"

            # ABC-2 has no status ("-"): a placeholder that must sink to
            # the bottom even under reverse=True.
            table.sort_by_column(status_col)  # ascending
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]
            table.sort_by_column(status_col)  # descending: still sunk
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]

            # Third click on the same header restores the arrival order
            # (the order the issues were gathered in), not the previous
            # sort's order.
            table.sort_by_column(status_col)
            assert table._sort_column is None
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]
            table.sort_by_column(summary_col)  # sanity: sortable again after restore
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]
            assert review._current_key() == "ABC-1"

    asyncio.run(run())


def test_search_after_sort_jumps_to_matching_issue():
    """Search matches are issue keys, so n/N land on the right row even
    when the table order no longer matches the gather order."""
    from herald.app import IssueTable

    async def run():
        review = make_review(["key", "summary", "status"])
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(IssueTable)
            table.sort_by_column(table.columns["summary"].key)
            table.sort_by_column(table.columns["summary"].key)  # descending
            assert [row.key.value for row in table.ordered_rows] == ["ABC-2", "ABC-1"]

            review._do_search("abc")  # matches ABC-1 and ABC-2
            assert review._current_key() == "ABC-1"
            review.action_search_next()  # n → next match
            assert review._current_key() == "ABC-2"
            review.action_search_prev()  # N → wraps back
            assert review._current_key() == "ABC-1"

    asyncio.run(run())


def test_sort_reapplied_when_async_values_arrive(monkeypatch):
    """An active sort re-runs after background Jira loads, so the table
    never sits unsorted under a live sort indicator."""
    from herald.app import IssueTable

    async def lookup(session, url, headers, key, fields):
        return {"customfield_10855": ["9.9"] if key == "ABC-1" else ["10.0"]}

    monkeypatch.setattr("herald.app.get_issue_fields", lookup)

    async def run():
        review = make_review(["key", "target_version"])
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(IssueTable)
            tv_col = table.columns["target_version"].key
            table.sort_by_column(tv_col)  # ascending: 9.9 before 10.0
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]
            assert "▲" in table.columns["target_version"].label.plain

            async def lookup2(session, url, headers, key, fields):
                return {"customfield_10855": ["99.0"] if key == "ABC-1" else ["10.0"]}

            monkeypatch.setattr("herald.app.get_issue_fields", lookup2)
            await review._load_jira_columns(["ABC-1", "ABC-2"])
            assert [row.key.value for row in table.ordered_rows] == ["ABC-2", "ABC-1"]
            assert "▲" in table.columns["target_version"].label.plain

    asyncio.run(run())


def test_sort_unavailable_without_key_column():
    """Sorting routes row identity through the key column; without one it
    must disable itself instead of showing a stale indicator."""
    from herald.app import IssueTable

    async def run():
        review = make_review(["summary"])
        async with ReviewApp(review).run_test():
            await review.workers.wait_for_complete()
            table = review.query_one(IssueTable)
            assert table.key_column is None
            table.sort_by_column(table.columns["summary"].key)
            assert table._sort_column is None
            assert "▲" not in table.columns["summary"].label.plain
            assert [row.key.value for row in table.ordered_rows] == ["ABC-1", "ABC-2"]

    asyncio.run(run())
