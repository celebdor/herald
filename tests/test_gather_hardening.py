"""Credential lookup, prefs validation, and how gather warnings reach the UI."""

import asyncio
import logging
import os
import stat
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.text import Text

from herald import gather as gather_module
from herald.app import (
    ReviewScreen,
    StatusUpdateApp,
    _gather_warning_sink,
    _summarize_gather_warnings,
)
from herald.config import load_prefs
from herald.gather import _gather_github_token, is_gather_warning
from herald.status_analysis import DateRange, GatherConfig


# ─── GitHub token lookup ─────────────────────────────────────────────────────


def _fake_gh(tmp_path: Path, body: str) -> str:
    """Put an executable ``gh`` stub on a fresh bin dir; return a PATH for it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!/bin/sh\n{body}\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    # Prepend, so the stub shadows any real gh but sh builtins/coreutils
    # (sleep) still resolve.
    return f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"


def test_github_token_env_wins_without_running_gh(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "from-env")
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert asyncio.run(_gather_github_token()) == "from-env"
    spawn.assert_not_called()


def test_github_token_falls_back_to_gh_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("PATH", (_fake_gh(tmp_path, 'echo "  gh-token  "')))
    assert asyncio.run(_gather_github_token()) == "gh-token"


def test_github_token_gh_failure_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv(
        "PATH", (_fake_gh(tmp_path, 'echo "not logged in" >&2; exit 1'))
    )
    with pytest.raises(RuntimeError, match="gh auth token"):
        asyncio.run(_gather_github_token())


def test_github_token_gh_empty_output_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("PATH", (_fake_gh(tmp_path, "exit 0")))
    with pytest.raises(RuntimeError, match="gh auth token"):
        asyncio.run(_gather_github_token())


def test_github_token_gh_missing_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(RuntimeError, match="gh auth token"):
        asyncio.run(_gather_github_token())


def test_github_token_lookup_does_not_block_the_event_loop(tmp_path, monkeypatch):
    """Other tasks keep running while ``gh`` is slow to answer."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("PATH", (_fake_gh(tmp_path, "sleep 0.3; echo tok")))
    ticks = []

    async def ticker():
        while True:
            ticks.append(None)
            await asyncio.sleep(0.02)

    async def main():
        task = asyncio.create_task(ticker())
        try:
            return await _gather_github_token()
        finally:
            task.cancel()

    assert asyncio.run(main()) == "tok"
    assert len(ticks) >= 5


# ─── [gather] prefs table ────────────────────────────────────────────────────


@pytest.mark.parametrize("value", ['"fast"', "3", "[1, 2]"])
def test_load_prefs_rejects_non_table_gather(tmp_path, value):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text(f"gather = {value}\n")
    with pytest.raises(ValueError, match=r"\[gather\] must be a table"):
        load_prefs(prefs_file)


def test_load_prefs_without_gather_table_uses_defaults(tmp_path):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text("[llm]\nmodel = \"m\"\n")
    prefs = load_prefs(prefs_file)
    assert prefs.github_batch_size is None
    assert prefs.github_max_concurrent_requests is None


# ─── Warning detection ───────────────────────────────────────────────────────


def _streamed_lines(emit) -> list[str]:
    """Run _run_gatherer with a fake gather() that logs via ``emit``."""
    config = GatherConfig(
        project="X", jira_url="https://x", jira_token="t", jira_username="u",
        github_token="g", output_dir=Path("/tmp"),
        date_range=DateRange(start=date(2026, 10, 21), end=date(2026, 10, 28)),
    )
    lines: list[str] = []

    async def fake_gather(self):
        emit(logging.getLogger("herald.status_analysis.gatherer"))
        return {}

    async def callback(line):
        lines.append(line)

    with patch.object(gather_module.StatusDataGatherer, "gather", fake_gather):
        asyncio.run(gather_module._run_gatherer(config, callback))
    return lines


@pytest.mark.parametrize("level", ["warning", "error", "critical"])
def test_streamed_problem_records_are_warnings(level):
    """Ties is_gather_warning to the real handler's line format."""
    lines = _streamed_lines(lambda log: getattr(log, level)("trouble"))
    assert len(lines) == 1
    assert is_gather_warning(lines[0])


def test_streamed_info_records_are_not_warnings():
    lines = _streamed_lines(lambda log: log.info("Step 1/8: Fetching root issues"))
    assert len(lines) == 1
    assert not is_gather_warning(lines[0])


def test_streamed_debug_records_are_dropped():
    assert _streamed_lines(lambda log: log.debug("noise")) == []


def test_run_gatherer_restores_logger_state():
    logger = logging.getLogger("herald.status_analysis")
    before = (logger.level, logger.propagate, list(logger.handlers))
    _streamed_lines(lambda log: log.warning("x"))
    assert (logger.level, logger.propagate, list(logger.handlers)) == before


@pytest.mark.parametrize("line", [
    "Warning: gather returned no issues; not caching this empty result",
    "Warning: reporting window unresolved; dated events cannot be classified",
])
def test_herald_messages_are_warnings(line):
    assert is_gather_warning(line)


@pytest.mark.parametrize("line", [
    "Using cached data from /tmp/x",
    "12:00:00 [INFO] Found 3 unique PRs",
])
def test_routine_lines_are_not_warnings(line):
    assert not is_gather_warning(line)


def test_warning_sink_collects_only_warnings():
    warnings, collect = _gather_warning_sink()

    async def feed():
        await collect("12:00:00 [INFO] Step 1/8")
        await collect("12:00:01 [WARNING] P-1: 1 linked PR(s) could not be fetched")
        await collect("Warning: reporting window unresolved")

    asyncio.run(feed())
    assert warnings == [
        "12:00:01 [WARNING] P-1: 1 linked PR(s) could not be fetched",
        "Warning: reporting window unresolved",
    ]


def test_summarize_gather_warnings_caps_and_counts():
    warnings = [f"w{i}" for i in range(5)]
    assert _summarize_gather_warnings(warnings) == "w0\nw1\nw2\n(+2 more)"
    assert _summarize_gather_warnings(["only"]) == "only"


# ─── Review screen refreshes surface gatherer warnings ───────────────────────


def _review(tmp_path, **overrides):
    values = dict(
        args=SimpleNamespace(output_dir=str(tmp_path / "out")),
        prefs=None, issues=[{"key": "ABC-1"}], outcomes={}, drafts={},
        summaries={}, results={}, date_dir=None, _publication_tasks={},
        _update_cell=MagicMock(), _update_issue_metadata=MagicMock(),
        _load_jira_columns=MagicMock(), run_worker=MagicMock(),
        _save_drafts=MagicMock(), _update_draft_panel=MagicMock(), call_after_refresh=MagicMock(),
        query_one=lambda *args: MagicMock(),
        app=SimpleNamespace(notify=MagicMock()),
    )
    values.update(overrides)
    review = SimpleNamespace(**values)
    review._notify_gather_warnings = (
        lambda warnings, title: ReviewScreen._notify_gather_warnings(
            review, warnings, title
        )
    )
    return review


def _gather_emitting(lines, result=None, error=None):
    async def fake_run_gather(*args, line_callback=None, **kwargs):
        assert line_callback is not None, "refresh must stream gather lines"
        for line in lines:
            await line_callback(line)
        if error:
            raise error
        return result

    return fake_run_gather


def _warning_toasts(review):
    return [
        call for call in review.app.notify.call_args_list
        if call.kwargs.get("severity") == "warning"
        and "Gather warnings" in call.kwargs.get("title", "")
    ]


def test_single_refresh_shows_gather_warnings(tmp_path, monkeypatch):
    from herald import app as app_module

    monkeypatch.setattr(app_module, "run_gather", _gather_emitting(
        [
            "12:00:00 [INFO] Step 7/8",
            "12:00:01 [WARNING] ABC-1: PR activity incomplete [/x]",
        ],
        result=(tmp_path, {"issues": [{"key": "ABC-1"}]}),
    ))
    review = _review(tmp_path)

    asyncio.run(ReviewScreen._do_refresh(review, "ABC-1"))

    toasts = _warning_toasts(review)
    assert len(toasts) == 1
    message = toasts[0].args[0]
    assert "PR activity incomplete" in message
    assert "[INFO]" not in message
    assert "ABC-1" in toasts[0].kwargs["title"]
    # Gatherer text is shown verbatim, never parsed as markup.
    assert toasts[0].kwargs["markup"] is False


def test_single_refresh_without_warnings_shows_no_toast(tmp_path, monkeypatch):
    from herald import app as app_module

    monkeypatch.setattr(app_module, "run_gather", _gather_emitting(
        ["12:00:00 [INFO] Step 1/8"],
        result=(tmp_path, {"issues": [{"key": "ABC-1"}]}),
    ))
    review = _review(tmp_path)

    asyncio.run(ReviewScreen._do_refresh(review, "ABC-1"))

    assert _warning_toasts(review) == []


def test_single_refresh_shows_warnings_even_when_gather_fails(tmp_path, monkeypatch):
    from herald import app as app_module

    monkeypatch.setattr(app_module, "run_gather", _gather_emitting(
        ["12:00:01 [ERROR] GraphQL batch 1: GitHub API error 401"],
        error=RuntimeError("boom"),
    ))
    review = _review(tmp_path)

    asyncio.run(ReviewScreen._do_refresh(review, "ABC-1"))

    assert len(_warning_toasts(review)) == 1
    titles = [c.kwargs.get("title") for c in review.app.notify.call_args_list]
    assert "Refresh failed" in titles


def test_refresh_all_shows_gather_warnings(tmp_path, monkeypatch):
    from herald import app as app_module

    async def fake_batch_draft(*args, **kwargs):
        return {}, {}, [], {}

    monkeypatch.setattr(app_module, "run_gather", _gather_emitting(
        ["Warning: gather returned no issues; not caching this empty result"],
        result=(tmp_path, {"issues": []}),
    ))
    monkeypatch.setattr(app_module, "batch_draft", fake_batch_draft)
    review = _review(tmp_path, issues=[])

    asyncio.run(ReviewScreen._do_refresh_all(review))

    toasts = _warning_toasts(review)
    assert len(toasts) == 1
    assert "no issues" in toasts[0].args[0]


def test_refresh_all_shows_warnings_even_when_gather_fails(tmp_path, monkeypatch):
    from herald import app as app_module

    monkeypatch.setattr(app_module, "run_gather", _gather_emitting(
        ["12:00:01 [WARNING] Rate limited by Jira!"],
        error=RuntimeError("boom"),
    ))
    review = _review(tmp_path)

    asyncio.run(ReviewScreen._do_refresh_all(review))

    assert len(_warning_toasts(review)) == 1


# ─── Initial gather log ──────────────────────────────────────────────────────


@pytest.mark.parametrize("line", [
    "12:00:01 [WARNING] Jira API returned 400: closing [/x] tag",
    "12:00:01 [INFO] summary with [bold]brackets[/bold]",
])
def test_gather_log_lines_are_rendered_literally(line):
    written = []
    shim = SimpleNamespace(_log=written.append)

    asyncio.run(StatusUpdateApp._log_gather_line(shim, line))

    assert len(written) == 1
    # RichLog(markup=True) parses what it is given; it must round-trip.
    assert Text.from_markup(written[0]).plain == line
