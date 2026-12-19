"""Unit tests for herald — all offline, no API keys required."""

import argparse
import asyncio
import base64
import io
import json
import logging
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text
from textual.app import App

from herald.app import (
    ReviewResult,
    ReviewScreen,
    edit_in_editor,
    extract_color,
    publish_validated_draft,
)
from herald.config import (
    DEFAULT_MAX_TOKENS,
    MAX_CONFIGURED_MAX_TOKENS,
    UserPrefs,
    _cache_key,
    default_output_dir,
    load_prefs,
    methodology_path,
)
from herald.gather import (
    _ensure_reporting_window,
    _field_to_text,
    _prune_issue,
    _window_is_valid,
    batch_draft,
    is_significant,
    load_current_statuses,
    run_gather,
)
from herald.jira import _normalized_adf, get_jira_auth, update_jira_status
from herald.status_analysis import (
    MANIFEST_SCHEMA_VERSION,
    DateRange,
    GatherConfig,
)
from herald.llm import (
    TokenUsage,
    TruncatedResponseError,
    _first_text,
    build_system_prompt,
    call_with_truncation_retry,
    draft_ryg,
    load_methodology,
    request_changes_api,
)


# ─── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolate_draft_state(tmp_path, monkeypatch):
    """Keep batch_draft's draft cache out of the user's global state dir.

    Draft state is keyed by the gathered output path, and pytest recycles
    ``pytest-N`` basetemps across sessions, so tests reusing a path could load
    a stale draft from a previous run and never exercise the code under test.
    """
    from herald import gather

    monkeypatch.setattr(gather, "_get_state_dir", lambda: tmp_path / "state")


# ─── build_system_prompt ─────────────────────────────────────────────────────


def test_build_system_prompt_includes_methodology():
    methodology = load_methodology()
    prefs = UserPrefs(writing_rules=["No fractions"])

    prompt = build_system_prompt(prefs)

    assert "You are a Jira status analyst" in prompt
    assert methodology in prompt
    assert "No fractions" in prompt
    # The methodology must come before user rules
    assert prompt.index(methodology) < prompt.index("No fractions")
    # Key normative rules are part of the bundled methodology
    assert "output starts with `* Color Status:`" in prompt
    assert "owner/repo#number" in prompt


def test_build_system_prompt_no_user_rules():
    prompt = build_system_prompt(UserPrefs())
    assert "Additional writing rules" not in prompt


def test_build_system_prompt_missing_methodology_raises(tmp_path):
    prefs = UserPrefs()
    with patch("herald.llm.methodology_path", return_value=tmp_path / "gone.md"):
        with pytest.raises(FileNotFoundError, match="methodology not found"):
            build_system_prompt(prefs)


def test_build_system_prompt_uses_configured_methodology(tmp_path):
    custom = "# My Methodology\n\n* Color Status: Red|Yellow|Green"
    custom_file = tmp_path / "herald-methodology.md"
    custom_file.write_text(custom)
    prefs = UserPrefs(methodology=str(custom_file))

    prompt = build_system_prompt(prefs)

    assert "You are a Jira status analyst" in prompt
    assert custom in prompt
    # The bundled document is fully replaced by the override
    assert load_methodology() not in prompt


def test_build_system_prompt_missing_override_raises(tmp_path):
    prefs = UserPrefs(methodology=str(tmp_path / "gone.md"))
    with pytest.raises(FileNotFoundError, match=r"\[llm\] methodology file not found"):
        build_system_prompt(prefs)


def test_build_system_prompt_empty_override_raises(tmp_path):
    custom_file = tmp_path / "empty.md"
    custom_file.write_text("  \n")
    prefs = UserPrefs(methodology=str(custom_file))
    with pytest.raises(ValueError, match=r"\[llm\] methodology file is empty"):
        build_system_prompt(prefs)


# ─── stop_reason handling ────────────────────────────────────────────────────


def test_first_text_skips_thinking_blocks():
    response = SimpleNamespace(
        stop_reason="end_turn",
        content=[
            SimpleNamespace(thinking="reasoning about the evidence"),
            SimpleNamespace(text="* Color Status: Green\nUpdate"),
        ],
    )
    assert _first_text(response) == "* Color Status: Green\nUpdate"


def test_first_text_falls_back_to_thinking_without_a_text_block():
    response = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(thinking="reasoning only")],
    )
    assert _first_text(response) == "reasoning only"


def test_first_text_raises_when_response_hits_max_tokens():
    response = SimpleNamespace(
        stop_reason="max_tokens",
        content=[
            SimpleNamespace(thinking="long reasoning trace"),
            SimpleNamespace(text="partial output"),
        ],
    )
    with pytest.raises(TruncatedResponseError, match="max_tokens=8192"):
        _first_text(response, 8192)


def test_call_with_truncation_retry_doubles_cap_and_notifies():
    caps = []
    notices = []

    async def call(max_tokens):
        caps.append(max_tokens)
        if len(caps) == 1:
            raise TruncatedResponseError("truncated")
        return "complete draft"

    result = asyncio.run(call_with_truncation_retry(call, 4096, notices.append))

    assert result == "complete draft"
    assert caps == [4096, 8192]
    assert notices == [8192]


def test_call_with_truncation_retry_caps_at_configured_max():
    caps = []

    async def call(max_tokens):
        caps.append(max_tokens)
        raise TruncatedResponseError("truncated")

    with pytest.raises(TruncatedResponseError):
        asyncio.run(call_with_truncation_retry(call, MAX_CONFIGURED_MAX_TOKENS))
    assert caps == [MAX_CONFIGURED_MAX_TOKENS, MAX_CONFIGURED_MAX_TOKENS]


def test_call_with_truncation_retry_propagates_second_truncation():
    caps = []

    async def call(max_tokens):
        caps.append(max_tokens)
        raise TruncatedResponseError("truncated")

    with pytest.raises(TruncatedResponseError):
        asyncio.run(call_with_truncation_retry(call, 4096))
    assert caps == [4096, 8192]


def test_draft_ryg_sends_configured_max_tokens_and_raises_on_truncation():
    captured = {}

    class Messages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                stop_reason="max_tokens",
                content=[SimpleNamespace(thinking="reasoning only")],
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=8192,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
            )

    usage = TokenUsage()
    with pytest.raises(TruncatedResponseError):
        asyncio.run(
            draft_ryg(
                SimpleNamespace(messages=Messages()),
                "model",
                "system",
                "summary",
                usage,
                max_tokens=4096,
            )
        )
    assert captured["max_tokens"] == 4096
    assert usage.calls == 1
    assert usage.output_tokens == 8192


def test_request_changes_api_sends_configured_max_tokens_and_raises_on_truncation():
    captured = {}

    class Messages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                stop_reason="max_tokens",
                content=[SimpleNamespace(thinking="reasoning only")],
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=4096,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
            )

    usage = TokenUsage()
    with pytest.raises(TruncatedResponseError):
        asyncio.run(
            request_changes_api(
                SimpleNamespace(messages=Messages()),
                "model",
                "draft",
                "summary",
                "instruction",
                usage,
                max_tokens=4096,
            )
        )
    assert captured["max_tokens"] == 4096
    assert usage.calls == 1


def test_request_changes_api_uses_configured_methodology(tmp_path):
    custom = "# My Methodology\n\nCustom revision rules"
    custom_file = tmp_path / "herald-methodology.md"
    custom_file.write_text(custom)
    captured = {}

    class Messages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(text="* Color Status: Green\n  * ok")],
                usage=SimpleNamespace(
                    input_tokens=1,
                    output_tokens=1,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=0,
                ),
            )

    asyncio.run(
        request_changes_api(
            SimpleNamespace(messages=Messages()),
            "model",
            "draft",
            "summary",
            "instruction",
            TokenUsage(),
            prefs=UserPrefs(methodology=str(custom_file)),
        )
    )
    assert custom in captured["system"]
    assert "revising a Jira R/Y/G status update" in captured["system"]


# ─── load_prefs ──────────────────────────────────────────────────────────────


@pytest.mark.skipif(
    sys.platform == "darwin" or os.name == "nt",
    reason="XDG data dir applies on Linux",
)
def test_default_output_dir_uses_xdg_data_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert default_output_dir() == str(tmp_path / "herald" / "weekly-status")


def test_load_prefs_defaults_when_file_missing(tmp_path):
    prefs = load_prefs(tmp_path / "nonexistent.toml")
    assert prefs.model == "claude-sonnet-5"
    assert prefs.max_tokens == DEFAULT_MAX_TOKENS
    assert prefs.writing_rules == []
    assert prefs.jira_url == "https://redhat.atlassian.net"
    assert prefs.profiles == {}
    assert prefs.github_batch_size is None
    assert prefs.github_retry_attempts is None
    assert prefs.github_retry_delay_seconds is None
    assert prefs.github_max_concurrent_requests is None


def test_load_prefs_from_toml(tmp_path):
    content = """
[llm]
model = "claude-haiku-4-5"
max_tokens = 4096
methodology = "/custom/methodology.md"
writing_rules = ["No fractions", "No percentages"]

[jira]
url = "https://example.atlassian.net"

[profiles.myprofile]
project = "TEST"
"""
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text(content)

    prefs = load_prefs(prefs_file)

    assert prefs.model == "claude-haiku-4-5"
    assert prefs.max_tokens == 4096
    assert prefs.methodology == "/custom/methodology.md"
    assert "No fractions" in prefs.writing_rules
    assert prefs.jira_url == "https://example.atlassian.net"
    assert "myprofile" in prefs.profiles


def test_load_prefs_github_gather_overrides(tmp_path):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text("""
[gather]
github_batch_size = 5
github_retry_attempts = 4
github_retry_delay_seconds = 2
github_max_concurrent_requests = 3
""")

    prefs = load_prefs(prefs_file)

    assert prefs.github_batch_size == 5
    assert prefs.github_retry_attempts == 4
    assert prefs.github_retry_delay_seconds == 2
    assert prefs.github_max_concurrent_requests == 3


def test_load_prefs_invalid_github_overrides_use_gatherer_defaults(
    tmp_path, capsys,
):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text("""
[gather]
github_batch_size = 0
github_retry_attempts = "lots"
github_retry_delay_seconds = -1
github_max_concurrent_requests = true
""")

    prefs = load_prefs(prefs_file)

    assert prefs.github_batch_size is None
    assert prefs.github_retry_attempts is None
    assert prefs.github_retry_delay_seconds is None
    assert prefs.github_max_concurrent_requests is None
    assert capsys.readouterr().err.count("invalid [gather].") == 4


def test_cache_key_separates_distinct_custom_jql():
    base = dict(
        project=None, component=None, label=None,
        assignee=None, exclude=None, days=7,
        start_date=None, end_date=None,
    )
    first = _cache_key(argparse.Namespace(jql="project = A", **base))
    second = _cache_key(argparse.Namespace(jql="project = B", **base))
    none_jql = _cache_key(argparse.Namespace(jql=None, **base))

    assert len({first, second, none_jql}) == 3


def test_cache_key_accepts_jql_only_invocation():
    """JQL-only runs have project=None; the key must still be derivable."""
    key = _cache_key(argparse.Namespace(jql="project = A", project=None))

    assert isinstance(key, str) and len(key) == 16


def test_load_prefs_partial_fills_defaults(tmp_path):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text('[llm]\nmodel = "claude-opus-5"\n')
    prefs = load_prefs(prefs_file)
    assert prefs.model == "claude-opus-5"
    assert prefs.max_tokens == DEFAULT_MAX_TOKENS
    assert prefs.writing_rules == []


@pytest.mark.parametrize("value", ["8192", 0, -1, True, 1.5, 1_000_001])
def test_load_prefs_rejects_invalid_max_tokens(tmp_path, value):
    prefs_file = tmp_path / "prefs.toml"
    prefs_file.write_text(f"[llm]\nmax_tokens = {json.dumps(value)}\n")
    assert load_prefs(prefs_file).max_tokens == DEFAULT_MAX_TOKENS


# ─── TokenUsage.cost ─────────────────────────────────────────────────────────


def test_token_usage_cost_arithmetic():
    usage = TokenUsage(
        input_tokens=1_000,
        output_tokens=500,
        cache_write_tokens=2_000,
        cache_read_tokens=4_000,
        calls=5,
    )
    pricing = {"input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.30}
    expected = (
        1_000 * 3.0 / 1_000_000
        + 500 * 15.0 / 1_000_000
        + 2_000 * 3.75 / 1_000_000
        + 4_000 * 0.30 / 1_000_000
    )
    assert abs(usage.cost(pricing) - expected) < 1e-10


def test_token_usage_cost_zero():
    pricing = {"input": 3.0, "output": 15.0, "cache_write": 3.75, "cache_read": 0.30}
    assert TokenUsage().cost(pricing) == 0.0


# ─── get_jira_auth ───────────────────────────────────────────────────────────


def test_get_jira_auth_produces_correct_base64():
    with patch.dict(
        os.environ, {"JIRA_USERNAME": "user@example.com", "JIRA_API_TOKEN": "tok"}
    ):
        headers = get_jira_auth()
    expected = base64.b64encode(b"user@example.com:tok").decode()
    assert headers["Authorization"] == f"Basic {expected}"
    assert headers["Accept"] == "application/json"
    assert headers["Content-Type"] == "application/json"


def test_get_jira_auth_raises_when_env_missing():
    with patch.dict(os.environ, {"JIRA_USERNAME": "", "JIRA_API_TOKEN": ""}):
        with pytest.raises(ValueError, match="JIRA_USERNAME and JIRA_API_TOKEN"):
            get_jira_auth()


class _Response:
    def __init__(self, status, data=None, text=""):
        self.status = status
        self.data = data
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def text(self):
        return self._text

    async def json(self):
        return self.data


class _Session:
    def __init__(self, put_status=204, get_status=200, field=None, error=""):
        self.put_status = put_status
        self.get_status = get_status
        self.field = field
        self.error = error

    def put(self, *args, **kwargs):
        if self.error:
            raise OSError(self.error)
        return _Response(self.put_status, text=self.error)

    def get(self, *args, **kwargs):
        return _Response(self.get_status, {"fields": {"customfield_10814": self.field}})


def test_jira_403_is_rejected():
    result = asyncio.run(
        update_jira_status(
            _Session(put_status=403), "https://jira", {}, "ABC-1", "draft"
        )
    )
    assert not result.ok
    assert result.state == "rejected"
    assert "permission" in result.error


def test_jira_network_failure_is_unconfirmed():
    result = asyncio.run(
        update_jira_status(
            _Session(error="connection reset"), "https://jira", {}, "ABC-1", "draft"
        )
    )
    assert not result.ok
    assert result.state == "unconfirmed"
    assert "connection reset" in result.error


def test_jira_matching_adf_readback_confirms_publication():
    from herald.jira import _text_to_adf

    expected = _text_to_adf("* Color Status: Green\nDone")
    result = asyncio.run(
        update_jira_status(
            _Session(field=expected),
            "https://jira",
            {},
            "ABC-1",
            "* Color Status: Green\nDone",
        )
    )
    assert result.ok
    assert result.state == "published"


def test_jira_old_or_different_content_is_unconfirmed():
    result = asyncio.run(
        update_jira_status(
            _Session(
                field={
                    "type": "doc",
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "old"}],
                        }
                    ],
                }
            ),
            "https://jira",
            {},
            "ABC-1",
            "new",
        )
    )
    assert not result.ok
    assert result.state == "unconfirmed"
    assert "does not match" in result.error


def test_adf_normalization_ignores_version_and_mark_order():
    left = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "text", "text": "x", "marks": [{"type": "strong"}, {"type": "em"}]}
        ],
    }
    right = {
        "version": 99,
        "content": [
            {"marks": [{"type": "em"}, {"type": "strong"}], "text": "x", "type": "text"}
        ],
        "type": "doc",
    }
    assert _normalized_adf(left) == _normalized_adf(right)


def test_publication_failure_retry_publishes_once(monkeypatch):
    from herald import app as app_module
    from herald.jira import JiraUpdateResult

    draft = "* Color Status: Green\nImplementation complete."
    review = SimpleNamespace(
        results={"ABC-1": ReviewResult("ABC-1", "approved", "Green", draft)},
        _publication_tasks={"ABC-1": object()},
        _aiohttp_session=SimpleNamespace(closed=False),
        jira_url="https://jira",
        auth_headers={},
        _mark_action=lambda *args: None,
        app=SimpleNamespace(notify=lambda *args, **kwargs: None),
    )
    outcomes = [
        JiraUpdateResult(False, "permission denied", "rejected"),
        JiraUpdateResult(True),
    ]

    async def fake_update(*args):
        return outcomes.pop(0)

    monkeypatch.setattr(app_module, "update_jira_status", fake_update)
    asyncio.run(ReviewScreen._do_jira_update(review, "ABC-1", draft))
    assert review.results["ABC-1"].publication_state == "failed"
    assert review.results["ABC-1"].publication_error == "permission denied"

    review.results["ABC-1"].publication_state = "pending"
    review._publication_tasks["ABC-1"] = object()
    asyncio.run(ReviewScreen._do_jira_update(review, "ABC-1", draft))
    assert review.results["ABC-1"].publication_state == "published"
    assert [
        r for r in review.results.values() if r.publication_state == "published"
    ] == [review.results["ABC-1"]]


def test_quit_waits_for_pending_publication():
    result = ReviewResult(
        "ABC-1", "approved", "Green", "draft", publication_state="pending"
    )
    review = SimpleNamespace(
        _publication_tasks={"ABC-1": object()},
        _aiohttp_session=None,
        results={"ABC-1": result},
        app=SimpleNamespace(notify=lambda *args, **kwargs: None),
        dismissed=None,
    )
    review.dismiss = lambda results: setattr(review, "dismissed", results)

    async def finish_write():
        await asyncio.sleep(0.02)
        result.publication_state = "published"
        review._publication_tasks.clear()

    async def run_quit():
        asyncio.create_task(finish_write())
        await ReviewScreen.action_quit_review(review)

    asyncio.run(run_quit())
    assert review.dismissed == [result]
    assert result.publication_state == "published"


# ─── _update_panels markdown rendering ───────────────────────────────────────

class _RecordingPanel:
    """Stand-in for a RichLog panel that records write() calls."""

    def __init__(self):
        self.writes = []

    def clear(self):
        self.writes.clear()

    def write(self, item):
        self.writes.append(item)

    def scroll_home(self, animate=False):
        pass


def _panels_review():
    review = SimpleNamespace(
        drafts={"ABC-1": "Worked on [owner/repo#1](https://example.com/pull/1)."},
        current_statuses={"ABC-1": "Fixed in [owner/repo#2](https://example.com/pull/2)."},
        results={},
        _current_key=lambda: "ABC-1",
    )
    panels = {"#draft-panel": _RecordingPanel(), "#current-panel": _RecordingPanel()}
    review.query_one = lambda selector, expect=None: panels[selector]
    return review, panels["#draft-panel"], panels["#current-panel"]


def test_update_panels_writes_draft_and_status_bodies_as_markdown():
    review, draft_panel, current_panel = _panels_review()
    ReviewScreen._update_panels(review)

    for panel in (draft_panel, current_panel):
        bodies = [w for w in panel.writes if isinstance(w, Markdown)]
        assert len(bodies) == 1
    assert any("New draft — ABC-1" in w for w in draft_panel.writes if isinstance(w, str))
    assert any("Previous status — ABC-1" in w for w in current_panel.writes if isinstance(w, str))


def test_update_panels_renders_pr_references_as_osc8_hyperlinks():
    review, draft_panel, current_panel = _panels_review()
    ReviewScreen._update_panels(review)

    for panel in (draft_panel, current_panel):
        body = next(w for w in panel.writes if isinstance(w, Markdown))
        console = Console(file=io.StringIO(), force_terminal=True, width=80)
        console.print(body)
        rendered = console.file.getvalue()
        assert "\x1b]8;" in rendered, "expected an OSC 8 hyperlink escape"
        assert "owner/repo#" in rendered, "expected the link label to survive rendering"


def test_update_panels_none_filed_placeholder_stays_plain():
    review, _, current_panel = _panels_review()
    review.current_statuses = {}
    ReviewScreen._update_panels(review)
    assert current_panel.writes == ["[bold]Previous status — ABC-1[/bold]\n\n[dim](none filed)[/dim]"]


def test_update_panels_keeps_unknown_html_visible():
    # rich.markdown silently drops HTML other than <kbd>; placeholders like
    # <repo> and generics like <T> must survive instead of vanishing.
    review, draft_panel, _ = _panels_review()
    review.drafts = {
        "ABC-1": "See <repo>#1, generics <T>, and code `<repo>`.\n\n<repo>\n"
    }
    ReviewScreen._update_panels(review)

    body = next(w for w in draft_panel.writes if isinstance(w, Markdown))
    console = Console(file=io.StringIO(), force_terminal=False, width=80)
    console.print(body)
    rendered = console.file.getvalue()
    assert "<repo>#1" in rendered
    assert "<T>" in rendered
    assert rendered.count("<repo>") == 3  # inline, code span, and block line


def test_update_panels_keeps_bracketed_publication_error():
    # Raw Jira errors can contain [bracketed] field names, which the console
    # markup parser would swallow if interpolated into a markup string.
    review, draft_panel, _ = _panels_review()
    review.results = {
        "ABC-1": ReviewResult(
            "ABC-1", "approved", "Green", "draft",
            publication_state="failed",
            publication_error="The field [customfield_10814] is invalid",
        )
    }
    ReviewScreen._update_panels(review)

    errors = [w for w in draft_panel.writes if isinstance(w, Text)]
    assert len(errors) == 1
    assert "[customfield_10814]" in str(errors[0])


def test_panels_fit_narrow_terminal_without_horizontal_scrollbar():
    class ReviewProbe(App):
        def __init__(self):
            super().__init__()
            self.review = ReviewScreen(
                issues=[{"key": "ABC-1", "summary": "A summary"}],
                drafts={"ABC-1": "* Color Status: Green\nDraft body with a link."},
                summaries={},
                current_statuses={"ABC-1": "Previous status body."},
                client=None, model="model", usage=None,
                jira_url="https://example.com", auth_headers={},
            )

        def on_mount(self):
            self.push_screen(self.review)

    async def check():
        app = ReviewProbe()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.pause()
            for selector in ("#draft-panel", "#current-panel"):
                panel = app.review.query_one(selector)
                assert not panel.show_horizontal_scrollbar
                assert panel.virtual_size.width == panel.scrollable_content_region.width

    asyncio.run(check())


# ─── extract_color ───────────────────────────────────────────────────────────


def test_extract_color_green():
    assert extract_color("* Color Status: Green\nSome text") == "Green"


def test_extract_color_yellow():
    assert extract_color("* Color Status: Yellow\nAt risk") == "Yellow"


def test_extract_color_red():
    assert extract_color("* Color Status: Red\nBlocked") == "Red"


def test_extract_color_unknown_when_missing_or_ambiguous():
    assert extract_color("No color line here") == "Unknown"
    assert (
        extract_color("* Color Status: Red\n* Color Status: Green\nUpdate") == "Unknown"
    )


def test_extract_color_case_sensitive():
    assert extract_color("* Color Status: green\nUpdate details") == "Green"


def test_invalid_drafts_never_call_jira_writer():
    calls = []

    async def writer(*args):
        calls.append(args)

    for text in (
        "",
        "Not a status update",
        "* Color Status: Green",
        "* Color Status: Blue\nUpdate",
    ):
        result, error = asyncio.run(
            publish_validated_draft(writer, None, "url", {}, "ABC-1", text)
        )
        assert result is None
        assert error
    assert calls == []


def test_valid_draft_remains_publishable():
    async def writer(*args):
        return "written"

    result, error = asyncio.run(
        publish_validated_draft(
            writer, None, "url", {}, "ABC-1", "* Color Status: Yellow\nUpdate details"
        )
    )
    assert result == "written"
    assert error is None


@pytest.mark.parametrize("draft", ["", "Not a status update", "* Color Status: Green"])
def test_invalid_draft_does_not_start_publication(draft):
    table = MagicMock()
    review = SimpleNamespace(
        _current_key=lambda: "ABC-1", drafts={"ABC-1": draft},
        _publication_tasks={}, results={}, _update_cell=MagicMock(),
        query_one=lambda *args: table,
        app=SimpleNamespace(notify=MagicMock()),
        _start_jira_update=MagicMock(),
        _advance=MagicMock(),
    )
    ReviewScreen.action_approve(review)
    review._start_jira_update.assert_not_called()
    review._advance.assert_not_called()
    assert review.results == {}
    review.app.notify.assert_called_once()


def test_invalid_worker_draft_clears_pending_publication(monkeypatch):
    from herald import app as app_module

    writer = MagicMock()
    monkeypatch.setattr(app_module, "update_jira_status", writer)
    review = SimpleNamespace(
        results={"ABC-1": ReviewResult("ABC-1", "approved", "Unknown", "")},
        _publication_tasks={"ABC-1": object()},
        _aiohttp_session=SimpleNamespace(closed=False),
        jira_url="https://jira",
        auth_headers={},
        _mark_action=MagicMock(),
        app=SimpleNamespace(notify=MagicMock()),
    )
    asyncio.run(ReviewScreen._do_jira_update(review, "ABC-1", ""))
    writer.assert_not_called()
    assert review._publication_tasks == {}
    assert review.results["ABC-1"].publication_state == "failed"
    assert review.results["ABC-1"].publication_error
    review._mark_action.assert_called_once_with("ABC-1", "Invalid draft")


def test_batch_draft_distinguishes_quiet_skip_and_missing_data(tmp_path):
    from herald import gather

    issues = [{"key": "QUIET-1"}, {"key": "MISSING-1"}]
    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "QUIET-1.json").write_text(
        json.dumps(_issue_payload("QUIET-1", issue={}))
    )
    usage = TokenUsage()
    drafts, summaries, failed, outcomes = asyncio.run(
        batch_draft(
            None, "model", "prompt", tmp_path, issues, usage, only_significant=True
        )
    )
    assert drafts == {}
    assert outcomes == {"QUIET-1": "quiet_skip", "MISSING-1": "missing_data"}
    assert failed == ["MISSING-1"]


def test_batch_draft_rejects_malformed_llm_output(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))

    async def malformed(*args, **kwargs):
        return "No status here"

    monkeypatch.setattr(gather, "draft_ryg", malformed)
    drafts, summaries, failed, outcomes = asyncio.run(
        batch_draft(None, "model", "prompt", tmp_path, [{"key": "ABC-1"}], TokenUsage())
    )
    assert drafts == {}
    assert failed == ["ABC-1"]
    assert outcomes == {"ABC-1": "invalid_draft"}


def test_batch_draft_classifies_llm_failure_separately(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))

    async def broken(*args, **kwargs):
        raise RuntimeError("offline")

    async def no_wait(*args):
        return None

    monkeypatch.setattr(gather, "draft_ryg", broken)
    monkeypatch.setattr(gather.asyncio, "sleep", no_wait)
    drafts, summaries, failed, outcomes = asyncio.run(
        batch_draft(None, "model", "prompt", tmp_path, [{"key": "ABC-1"}], TokenUsage())
    )
    assert drafts == {}
    assert failed == ["ABC-1"]
    assert outcomes == {"ABC-1": "draft_failed"}


def test_batch_draft_classifies_truncation_as_draft_failure(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))
    caps = []

    async def truncated(client, model, prompt, summary, usage, *, max_tokens):
        caps.append(max_tokens)
        raise TruncatedResponseError("Response was truncated at max_tokens=8192")

    monkeypatch.setattr(gather, "draft_ryg", truncated)
    drafts, summaries, failed, outcomes = asyncio.run(
        batch_draft(None, "model", "prompt", tmp_path, [{"key": "ABC-1"}], TokenUsage())
    )
    assert caps == [DEFAULT_MAX_TOKENS, DEFAULT_MAX_TOKENS * 2]
    assert drafts == {}
    assert failed == ["ABC-1"]
    assert outcomes == {"ABC-1": "draft_failed"}


def test_batch_draft_retries_truncation_with_doubled_cap(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))
    caps = []

    async def truncated_then_ok(client, model, prompt, summary, usage, *, max_tokens):
        caps.append(max_tokens)
        if len(caps) == 1:
            raise TruncatedResponseError("truncated")
        return "* Color Status: Green\nUpdate"

    monkeypatch.setattr(gather, "draft_ryg", truncated_then_ok)
    drafts, _, failed, outcomes = asyncio.run(
        batch_draft(
            None,
            "model",
            "prompt",
            tmp_path,
            [{"key": "ABC-1"}],
            TokenUsage(),
            max_tokens=4096,
        )
    )
    assert caps == [4096, 8192]
    assert failed == []
    assert outcomes == {"ABC-1": "drafted"}
    assert drafts["ABC-1"].startswith("* Color Status: Green")


def test_batch_draft_retries_truncation_after_prior_failures(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))
    caps = []

    async def fail_then_truncate(client, model, prompt, summary, usage, *, max_tokens):
        caps.append(max_tokens)
        if len(caps) == 1:
            raise RuntimeError("transient")
        if len(caps) == 2:
            raise TruncatedResponseError("truncated")
        return "* Color Status: Green\nUpdate"

    async def no_wait(*args):
        return None

    monkeypatch.setattr(gather, "draft_ryg", fail_then_truncate)
    monkeypatch.setattr(gather.asyncio, "sleep", no_wait)
    drafts, _, failed, outcomes = asyncio.run(
        batch_draft(
            None,
            "model",
            "prompt",
            tmp_path,
            [{"key": "ABC-1"}],
            TokenUsage(),
            max_tokens=4096,
        )
    )
    assert caps == [4096, 4096, 8192]
    assert failed == []
    assert outcomes == {"ABC-1": "drafted"}


def test_batch_draft_forwards_max_tokens(tmp_path, monkeypatch):
    from herald import gather

    issue_dir = tmp_path / "issues"
    issue_dir.mkdir()
    (issue_dir / "ABC-1.json").write_text(json.dumps(_issue_payload()))
    seen = {}

    async def capture(client, model, prompt, summary, usage, *, max_tokens):
        seen["max_tokens"] = max_tokens
        return "* Color Status: Green\nUpdate"

    monkeypatch.setattr(gather, "draft_ryg", capture)
    drafts, _, _, outcomes = asyncio.run(
        batch_draft(
            None,
            "model",
            "prompt",
            tmp_path,
            [{"key": "ABC-1"}],
            TokenUsage(),
            max_tokens=4096,
        )
    )
    assert seen["max_tokens"] == 4096
    assert outcomes == {"ABC-1": "drafted"}


# ─── truncation retry in the review TUI ──────────────────────────────────────


def _review_shim(**overrides):
    values = dict(
        client=None,
        model="model",
        usage=TokenUsage(),
        max_tokens=4096,
        drafts={"ABC-1": "old draft"},
        summaries={},
        outcomes={},
        results={},
        date_dir=None,
        prefs=None,
        _save_drafts=MagicMock(),
        _update_draft_panel=MagicMock(), call_after_refresh=MagicMock(),
        _update_cell=MagicMock(),
        _load_jira_columns=MagicMock(),
        _update_issue_metadata=MagicMock(),
        run_worker=MagicMock(),
        query_one=lambda *args: MagicMock(),
        app=SimpleNamespace(notify=MagicMock()),
    )
    values.update(overrides)
    shim = SimpleNamespace(**values)
    # Real helper, so refresh tests exercise the warning toast path.
    shim._notify_gather_warnings = (
        lambda warnings, title: ReviewScreen._notify_gather_warnings(
            shim, warnings, title
        )
    )
    return shim


def test_request_changes_retries_truncation_with_doubled_cap(monkeypatch):
    from herald import app as app_module

    caps = []

    async def fake(client, model, draft, summary, instruction, usage, *, max_tokens, prefs=None):
        caps.append(max_tokens)
        if len(caps) == 1:
            raise TruncatedResponseError("truncated")
        return "* Color Status: Green\nUpdate"

    monkeypatch.setattr(app_module, "request_changes_api", fake)
    review = _review_shim()
    asyncio.run(
        ReviewScreen._do_request_changes(
            review, "ABC-1", "old draft", "summary", "change it"
        )
    )

    assert caps == [4096, 8192]
    assert review.outcomes == {"ABC-1": "drafted"}
    assert review.drafts["ABC-1"].startswith("* Color Status: Green")
    review.app.notify.assert_called_once()


def test_request_changes_reports_failure_after_second_truncation(monkeypatch):
    from herald import app as app_module

    async def always_truncated(
        client, model, draft, summary, instruction, usage, *, max_tokens, prefs=None
    ):
        raise TruncatedResponseError("truncated")

    monkeypatch.setattr(app_module, "request_changes_api", always_truncated)
    review = _review_shim()
    asyncio.run(
        ReviewScreen._do_request_changes(
            review, "ABC-1", "old draft", "summary", "change it"
        )
    )

    assert review.outcomes == {}
    assert review.drafts["ABC-1"] == "old draft"
    titles = [call.kwargs.get("title") for call in review.app.notify.call_args_list]
    assert "Revision failed" in titles


def test_refresh_retries_truncation_with_doubled_cap(tmp_path, monkeypatch):
    from herald import app as app_module

    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "ABC-1.json").write_text(
        json.dumps(_issue_payload())
    )
    caps = []

    async def fake_gather(*args, **kwargs):
        return tmp_path, {"issues": [{"key": "ABC-1"}]}

    async def fake_draft(client, model, prompt, summary, usage, *, max_tokens):
        caps.append(max_tokens)
        if len(caps) == 1:
            raise TruncatedResponseError("truncated")
        return "* Color Status: Green\nUpdate"

    monkeypatch.setattr(app_module, "run_gather", fake_gather)
    monkeypatch.setattr(app_module, "draft_ryg", fake_draft)
    monkeypatch.setattr(
        app_module, "_prune_issue", lambda data, manifest: {"key": "ABC-1"}
    )
    monkeypatch.setattr(app_module, "save_draft_input", lambda *args: None)

    review = _review_shim(
        args=SimpleNamespace(output_dir=str(tmp_path / "out")),
        system_prompt="system",
        drafts={},
    )
    asyncio.run(ReviewScreen._do_refresh(review, "ABC-1"))

    assert caps == [4096, 8192]
    assert review.outcomes == {"ABC-1": "drafted"}
    assert review.drafts["ABC-1"].startswith("* Color Status: Green")


def test_refresh_reports_failure_after_second_truncation(tmp_path, monkeypatch):
    from herald import app as app_module

    (tmp_path / "issues").mkdir()
    (tmp_path / "issues" / "ABC-1.json").write_text(
        json.dumps(_issue_payload())
    )

    async def fake_gather(*args, **kwargs):
        return tmp_path, {"issues": [{"key": "ABC-1"}]}

    async def always_truncated(client, model, prompt, summary, usage, *, max_tokens):
        raise TruncatedResponseError("truncated")

    monkeypatch.setattr(app_module, "run_gather", fake_gather)
    monkeypatch.setattr(app_module, "draft_ryg", always_truncated)
    monkeypatch.setattr(
        app_module, "_prune_issue", lambda data, manifest: {"key": "ABC-1"}
    )

    review = _review_shim(
        args=SimpleNamespace(output_dir=str(tmp_path / "out")),
        system_prompt="system",
        drafts={},
    )
    asyncio.run(ReviewScreen._do_refresh(review, "ABC-1"))

    assert review.outcomes == {"ABC-1": "draft_failed"}
    titles = [call.kwargs.get("title") for call in review.app.notify.call_args_list]
    assert "Refresh failed" in titles


# ─── bundled methodology ─────────────────────────────────────────────────────


def test_methodology_path_is_bundled():
    path = methodology_path()
    assert path.name == "methodology.md"
    assert path.is_file()
    assert (path.parent / "gatherer.py").is_file()
    assert (path.parent / "adf.py").is_file()


def test_bundled_gatherer_imports():
    """The absorbed gatherer is importable core code, not a script."""
    from herald.status_analysis import GatherConfig, StatusDataGatherer

    assert callable(StatusDataGatherer)
    assert callable(GatherConfig)


# ─── edit_in_editor ──────────────────────────────────────────────────────────


def test_edit_in_editor_returns_edited_text():
    expected = "This is the edited draft."

    def fake_run(*args, **kwargs):
        tmpfile = args[0][1]
        with open(tmpfile, "w") as f:
            f.write(expected + "\n")
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        with patch.dict(os.environ, {"EDITOR": "vi"}):
            result = edit_in_editor("original draft")

    assert result == expected


def test_edit_in_editor_strips_comment_lines():
    def fake_run(*args, **kwargs):
        tmpfile = args[0][1]
        with open(tmpfile, "w") as f:
            f.write("Actual content\n# This comment should be stripped\n")
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        with patch.dict(os.environ, {"EDITOR": "vi"}):
            result = edit_in_editor("original")

    assert result == "Actual content"
    assert "comment" not in result


def test_edit_in_editor_returns_none_on_empty_file():
    def fake_run(*args, **kwargs):
        tmpfile = args[0][1]
        with open(tmpfile, "w") as f:
            f.write("")
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=fake_run):
        with patch.dict(os.environ, {"EDITOR": "vi"}):
            result = edit_in_editor("original")

    assert result is None


# ─── _prune_issue / is_significant ───────────────────────────────────────────


def _issue_payload(key="ABC-1", **overrides):
    """Per-issue JSON in the shape the bundled gatherer writes."""
    data = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "issue": {"key": key},
        "prs": [],
        "missing_prs": [],
        "events_in_window": [],
        "events_in_window_complete": True,
    }
    data.update(overrides)
    return data


def _make_issue_data(**kwargs):
    """Minimal per-issue JSON dict for testing."""
    base = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "issue": {
            "key": "ISSUE-1",
            "summary": "Test issue",
            "status": "In Progress",
            "assignee": {"name": "Alice", "email": "alice@example.com"},
            "current_status_summary": None,
            "last_status_summary_update": None,
        },
        "descendants": {
            "total": 0,
            "completion_pct": 0.0,
            "by_status": {},
            "updated_in_range": [],
        },
        "changelog_in_range": [],
        "comments_in_range": [],
        "prs": [],
        "missing_prs": [],
        "events_in_window": [],
        "events_in_window_complete": True,
    }
    base.update(kwargs)
    return base


def test_prune_issue_includes_key_fields():
    data = _make_issue_data()
    pruned = _prune_issue(data)
    assert pruned["key"] == "ISSUE-1"
    assert pruned["summary"] == "Test issue"
    assert pruned["status"] == "In Progress"
    assert pruned["assignee"] == "Alice"
    assert pruned["reporting_window"]["status"] == "unknown"
    assert pruned["gather_freshness"] == "unknown"
    assert "descendants" in pruned["carry_forward_context"]
    assert "current_status_summary" in pruned["carry_forward_context"]
    assert pruned["events_in_window"] == []
    assert pruned["undated_activity"] == []
    assert "pull_requests" in pruned["carry_forward_context"]


def test_prune_issue_converts_adf_current_status():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Green - on track"}],
            }
        ],
    }
    data = _make_issue_data()
    data["issue"]["current_status_summary"] = adf
    pruned = _prune_issue(data)
    current_summary = pruned["carry_forward_context"]["current_status_summary"]
    assert "Green - on track" in current_summary
    assert isinstance(current_summary, str)


def test_prune_issue_classifies_comment_events():
    # Bot filtering happens in the gatherer; _prune_issue classifies the
    # events it is given.
    data = _make_issue_data(events_in_window=[{
        "type": "jira_comment",
        "occurred_at": "2026-08-01T00:00:00",
        "author": "human",
        "text": "real comment",
    }])
    pruned = _prune_issue(data)
    assert len(pruned["undated_activity"]) == 1
    assert pruned["undated_activity"][0]["author"] == "human"


def test_prune_issue_pr_drops_raw_arrays():
    data = _make_issue_data()
    data["prs"] = [
        {
            "number": 42,
            "title": "Fix bug",
            "state": "MERGED",
            "is_draft": False,
            "merged_at": "2026-08-01T12:00:00Z",
            "dates": {"merged_at": "2026-08-01T12:00:00Z"},
            "activity_summary": {
                "commits_in_range": 3,
                "reviews_in_range": 1,
                "review_comments_in_range": 2,
            },
            "commits_in_range": [{"sha": "abc123", "author_name": "Alice"}],
            "reviews_in_range": [{"author_name": "Bob"}],
        }
    ]
    pruned = _prune_issue(data)
    pr = pruned["carry_forward_context"]["pull_requests"][0]
    assert pr["number"] == 42
    assert pr["state"] == "MERGED"
    assert "commits_in_range" not in pr
    assert "reviews_in_range" not in pr
    assert pruned["events_in_window"] == []
    assert "sha" not in str(pruned)


def test_prune_issue_passes_through_coverage_gaps():
    data = _make_issue_data(
        events_in_window_complete=False,
        missing_prs=["https://github.com/o/r/pull/1"],
        prs=[
            {
                "number": 2,
                "url": "https://github.com/o/r/pull/2",
                "activity_complete": {"commits": True, "reviews": False},
            },
            {
                "number": 3,
                "url": "https://github.com/o/r/pull/3",
                "activity_complete": {"commits": True, "reviews": True},
            },
        ],
    )
    coverage = _prune_issue(data)["data_coverage"]
    assert coverage["events_in_window_complete"] is False
    assert coverage["missing_prs"] == ["https://github.com/o/r/pull/1"]
    assert coverage["prs_with_incomplete_activity"] == [
        "https://github.com/o/r/pull/2"
    ]


def test_prune_issue_coverage_complete():
    coverage = _prune_issue(_make_issue_data())["data_coverage"]
    assert coverage["events_in_window_complete"] is True
    assert coverage["missing_prs"] == []
    assert coverage["prs_with_incomplete_activity"] == []


# ─── Reporting window resolution ─────────────────────────────────────────────


def _gatherer_manifest(start="2026-08-01", end="2026-08-07"):
    """Manifest in the shape run_gather emits: window derived from date_range."""
    manifest = {
        "config": {"date_range": {"start": start, "end": end}},
        "issue_gathered_at": {"ISSUE-1": "2026-08-08T00:05:00Z"},
    }
    _ensure_reporting_window(manifest)
    return manifest


def test_ensure_reporting_window_derives_half_open_utc_bounds():
    manifest = {"config": {"date_range": {"start": "2026-10-21", "end": "2026-10-28"}}}
    window = _ensure_reporting_window(manifest)
    assert window == {
        "start": "2026-10-21T00:00:00+00:00",
        "end_exclusive": "2026-10-29T00:00:00+00:00",
        "timezone": "UTC",
    }
    assert manifest["reporting_window"] is window


def test_derived_window_round_trips_through_validation():
    # A window persisted by run_gather must be accepted as-is on the next
    # cached read, so the cached path does not re-derive every run.
    manifest = {"config": {"date_range": {"start": "2026-10-21", "end": "2026-10-28"}}}
    window = _ensure_reporting_window(manifest)
    assert _window_is_valid(window) is True
    assert _ensure_reporting_window(manifest) is window


_FIXTURES = Path(__file__).parent / "fixtures"


def test_window_resolution_gatherer_manifest_fixture():
    # Shape exactly as the gatherer writes it: date-only
    # config.date_range, no reporting_window key.
    manifest = json.loads((_FIXTURES / "gatherer_manifest.json").read_text())

    window = _ensure_reporting_window(manifest)

    assert _window_is_valid(window) is True
    assert window == {
        "start": "2026-10-21T00:00:00+00:00",
        "end_exclusive": "2026-10-29T00:00:00+00:00",
        "timezone": "UTC",
    }
    assert manifest["reporting_window"] is window


def test_window_resolution_prefers_persisted_window_fixture():
    # Shape as run_gather persists it after derivation: the recorded window
    # must win over re-derivation from date_range.
    manifest = json.loads(
        (_FIXTURES / "manifest_with_recorded_window.json").read_text()
    )
    recorded = manifest["reporting_window"]

    window = _ensure_reporting_window(manifest)

    assert window is recorded
    assert _window_is_valid(window) is True


def test_window_resolution_single_day_range_fixture():
    # A range where start == end covers exactly one calendar day; the
    # half-open bounds must still form a valid non-empty interval.
    manifest = json.loads((_FIXTURES / "manifest_single_day_range.json").read_text())

    window = _ensure_reporting_window(manifest)

    assert _window_is_valid(window) is True
    assert window["start"] == "2026-10-28T00:00:00+00:00"
    assert window["end_exclusive"] == "2026-10-29T00:00:00+00:00"


def test_ensure_reporting_window_prefers_recorded_window():
    recorded = {
        "start": "2026-10-01T00:00:00+02:00",
        "end_exclusive": "2026-10-08T00:00:00+02:00",
        "timezone": "Europe/Prague",
    }
    manifest = {
        "reporting_window": dict(recorded),
        "config": {"date_range": {"start": "2026-10-21", "end": "2026-10-28"}},
    }
    assert _ensure_reporting_window(manifest) == recorded


def test_ensure_reporting_window_unresolvable_manifests():
    for manifest in (
        {},
        {"config": {}},
        {"config": {"date_range": {}}},
        {"config": {"date_range": {"start": "not-a-date", "end": "2026-10-28"}}},
        {"config": {"date_range": {"start": "2026-10-28", "end": "2026-10-21"}}},
    ):
        assert _ensure_reporting_window(manifest) is None
        assert "reporting_window" not in manifest


def test_window_is_valid_rejects_malformed_windows():
    assert _window_is_valid(None) is False
    assert (
        _window_is_valid({"start": "2026-10-21", "end_exclusive": "2026-10-28"})
        is False
    )
    assert (
        _window_is_valid(
            {
                "start": "2026-10-21T00:00:00+00:00",
                "end_exclusive": "2026-10-20T00:00:00+00:00",
                "timezone": "UTC",
            }
        )
        is False
    )


def test_prune_issue_classifies_events_with_derived_window():
    manifest = _gatherer_manifest("2026-10-21", "2026-10-28")
    data = _make_issue_data(
        events_in_window=[
            {"type": "jira_comment", "occurred_at": "2026-10-26T19:11:43+00:00"},
            {"type": "jira_comment", "occurred_at": "2026-10-21T00:00:00Z"},
            {"type": "jira_comment", "occurred_at": "2026-10-20T23:59:59Z"},
            {"type": "jira_comment", "occurred_at": "2026-10-29T00:00:00Z"},
        ]
    )

    pruned = _prune_issue(data, manifest)

    assert pruned["reporting_window"]["status"] == "known"
    assert [e["occurred_at"] for e in pruned["events_in_window"]] == [
        "2026-10-26T19:11:43+00:00",
        "2026-10-21T00:00:00Z",
    ]
    assert [
        e["occurred_at"] for e in pruned["carry_forward_context"]["older_activity"]
    ] == [
        "2026-10-20T23:59:59Z",
        "2026-10-29T00:00:00Z",
    ]


def test_prune_issue_classifies_events_using_half_open_window():
    data = _make_issue_data(
        events_in_window=[
            {
                "type": "pr_review",
                "occurred_at": "2026-08-01T00:00:00Z",
                "text": "reviewed",
            },
            {
                "type": "pr_commit",
                "occurred_at": "2026-08-08T00:00:00Z",
                "text": "boundary",
            },
            {"type": "jira_comment", "text": "missing timestamp"},
        ]
    )
    manifest = _gatherer_manifest("2026-08-01", "2026-08-07")

    pruned = _prune_issue(data, manifest)

    assert pruned["reporting_window"]["status"] == "known"
    assert pruned["gathered_at"] == "2026-08-08T00:05:00Z"
    assert [event["type"] for event in pruned["events_in_window"]] == ["pr_review"]
    assert pruned["carry_forward_context"]["older_activity"][0]["type"] == "pr_commit"
    assert pruned["undated_activity"][0]["type"] == "jira_comment"


def test_prune_issue_keeps_recent_review_separate_from_old_merge():
    data = _make_issue_data(
        events_in_window=[
            {
                "type": "pr_review",
                "occurred_at": "2026-08-04T12:00:00Z",
                "pull_request": 42,
            }
        ],
    )
    data["prs"] = [
        {
            "number": 42,
            "title": "Fix bug",
            "state": "MERGED",
            "merged_at": "2026-07-15T12:00:00Z",
        }
    ]
    manifest = _gatherer_manifest("2026-08-01", "2026-08-07")

    pruned = _prune_issue(data, manifest)

    assert pruned["events_in_window"][0]["type"] == "pr_review"
    assert (
        pruned["carry_forward_context"]["pull_requests"][0]["merged_at"]
        == "2026-07-15T12:00:00Z"
    )
    assert len(pruned["events_in_window"]) == 1


def test_is_significant_active_pr():
    data = _make_issue_data()
    data["prs"] = [
        {
            "state": "OPEN",
            "activity_summary": {"commits_in_range": 2, "reviews_in_range": 0},
        }
    ]
    assert is_significant(data) is True


def test_is_significant_no_activity():
    data = _make_issue_data()
    assert is_significant(data) is False


def test_field_to_text_plain_string():
    assert _field_to_text("hello") == "hello"


def test_field_to_text_adf_dict():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "status text"}]}
        ],
    }
    result = _field_to_text(adf)
    assert "status text" in result


# ─── load_current_statuses ───────────────────────────────────────────────────


def test_load_current_statuses_reads_from_json(tmp_path):
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    (issues_dir / "ISSUE-1.json").write_text(
        json.dumps(
            {"issue": {"key": "ISSUE-1", "current_status_summary": "Green - on track"}}
        )
    )
    (issues_dir / "ISSUE-2.json").write_text(
        json.dumps({"issue": {"key": "ISSUE-2", "current_status_summary": ""}})
    )

    statuses = load_current_statuses(tmp_path, ["ISSUE-1", "ISSUE-2", "ISSUE-3"])

    assert statuses["ISSUE-1"] == "Green - on track"
    assert statuses["ISSUE-2"] == ""
    assert statuses["ISSUE-3"] == ""  # missing file → empty string


def test_load_current_statuses_handles_missing_field(tmp_path):
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    (issues_dir / "ISSUE-1.json").write_text(
        json.dumps(
            {
                "issue": {"key": "ISSUE-1"}  # no current_status_summary key
            }
        )
    )

    statuses = load_current_statuses(tmp_path, ["ISSUE-1"])
    assert statuses["ISSUE-1"] == ""


def test_load_current_statuses_converts_adf_to_markdown(tmp_path):
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {"type": "text", "text": "Green - on track"}
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }
    (issues_dir / "ISSUE-1.json").write_text(
        json.dumps({"issue": {"key": "ISSUE-1", "current_status_summary": adf}})
    )

    statuses = load_current_statuses(tmp_path, ["ISSUE-1"])
    assert "Green - on track" in statuses["ISSUE-1"]
    assert isinstance(statuses["ISSUE-1"], str)


# ─── Profile CLI override ────────────────────────────────────────────────────


def _resolve(argv, **profiles):
    from herald.cli import resolve_args

    args, _ = resolve_args(argv, prefs=UserPrefs(profiles=profiles))
    return args


def test_profile_values_fill_missing_cli_args():
    args = _resolve(
        [
            "--project",
            "TEST",
            "--component",
            "CLI Component",
            "--profile",
            "my-profile",
        ],
        **{"my-profile": {"component": "Profile Component", "label": "profile-label"}},
    )

    assert args.component == "CLI Component"  # CLI wins
    assert args.label == "profile-label"  # profile fills missing


def test_profile_does_not_override_explicitly_set_args():
    args = _resolve(
        [
            "--project",
            "TEST",
            "--component",
            "My Component",
            "--label",
            "my-label",
            "--profile",
            "p",
        ],
        p={"component": "Profile", "label": "plabel", "model": "claude-haiku-4-5"},
    )

    assert args.component == "My Component"
    assert args.label == "my-label"
    assert args.model == "claude-haiku-4-5"  # profile fills model (was unset)


def test_profile_supplies_project():
    args = _resolve(
        ["--profile", "p"],
        p={"project": "OCPSTRAT", "assignee": ["me@example.com"]},
    )

    assert args.project == "OCPSTRAT"
    assert args.assignee == ["me@example.com"]


def test_cli_project_wins_over_profile():
    args = _resolve(
        ["--project", "HPSTRAT", "--profile", "p"], p={"project": "OCPSTRAT"}
    )

    assert args.project == "HPSTRAT"


def test_profile_can_set_options_that_have_argparse_defaults():
    args = _resolve(
        ["--profile", "p"],
        p={"project": "X", "days": 3, "output_dir": "/tmp/out"},
    )

    assert args.days == 3
    assert args.output_dir == "/tmp/out"


def test_explicit_cli_value_equal_to_default_still_beats_profile():
    args = _resolve(["--profile", "p", "--days", "7"], p={"project": "X", "days": 3})

    assert args.days == 7


def test_profile_keys_accept_hyphens():
    args = _resolve(
        ["--profile", "p"],
        p={"project": "X", "start-date": "2026-10-01", "end_date": "2026-10-08"},
    )

    assert args.start_date == "2026-10-01"
    assert args.end_date == "2026-10-08"


def test_cli_list_option_replaces_profile_list():
    args = _resolve(
        ["--profile", "p", "--assignee", "cli@example.com"],
        p={"project": "X", "assignee": ["profile@example.com"]},
    )

    assert args.assignee == ["cli@example.com"]


def test_profile_with_unknown_key_is_an_error(capsys):
    with pytest.raises(SystemExit):
        _resolve(["--profile", "p"], p={"project": "X", "componnet": "Y"})

    err = capsys.readouterr().err
    assert "unknown option(s): componnet" in err
    assert "component" in err  # valid options are listed


def test_profile_errors_without_project(capsys):
    with pytest.raises(SystemExit):
        _resolve(["--profile", "p"], p={"label": "x"})

    assert "--project is required" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _resolve([])


def test_profile_supplies_jql_without_project(capsys):
    args = _resolve(
        ["--profile", "p"],
        p={"jql": 'project = X AND cf[10855] = "openshift-5.1"'},
    )

    assert args.project is None
    assert args.jql == 'project = X AND cf[10855] = "openshift-5.1"'
    assert capsys.readouterr().err == ""


def test_cli_jql_only_invocation_is_accepted():
    args = _resolve(["--jql", "project = X"])

    assert args.project is None
    assert args.jql == "project = X"


def test_cli_jql_satisfies_requirement_when_profile_has_no_project(capsys):
    args = _resolve(["--jql", "project = X", "--profile", "p"], p={"label": "x"})

    assert args.jql == "project = X"
    assert args.label == "x"
    assert capsys.readouterr().err == ""


def test_unknown_profile_name_is_an_error(capsys):
    with pytest.raises(SystemExit):
        _resolve(["--project", "X", "--profile", "typo"])

    assert "profile 'typo' not found" in capsys.readouterr().err


# ─── run_gather (in-process gatherer) ────────────────────────────────────────


def _gather_args(**overrides):
    values = dict(
        project="OCPSTRAT",
        component=None,
        label=None,
        assignee=[],
        exclude=[],
        days=None,
        start_date="2026-10-21",
        end_date="2026-10-28",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def gather_credentials(monkeypatch):
    monkeypatch.setenv("JIRA_USERNAME", "user@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "token")
    monkeypatch.setenv("GITHUB_TOKEN", "token")


def _manifest(issues=None, start="2026-10-21", end="2026-10-28"):
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "config": {"date_range": {"start": start, "end": end}},
        "issues": [{"key": "OCPSTRAT-1"}] if issues is None else issues,
    }


def test_run_gather_derives_and_persists_reporting_window(
    tmp_path, gather_credentials
):
    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(),
        ),
    ):
        date_dir, result = asyncio.run(
            run_gather(_gather_args(), output_dir=str(tmp_path))
        )

    assert result["reporting_window"] == {
        "start": "2026-10-21T00:00:00+00:00",
        "end_exclusive": "2026-10-29T00:00:00+00:00",
        "timezone": "UTC",
    }
    persisted = json.loads((date_dir / "manifest.json").read_text())
    assert persisted["reporting_window"] == result["reporting_window"]


def test_run_gather_builds_config_from_args_and_prefs(
    tmp_path, gather_credentials
):
    prefs = UserPrefs(
        jira_url="https://example.atlassian.net",
        github_batch_size=5,
        github_retry_attempts=4,
        github_retry_delay_seconds=2,
        github_max_concurrent_requests=3,
    )
    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(),
        ) as run,
    ):
        asyncio.run(
            run_gather(
                _gather_args(component="Hosted Control Planes", label="l"),
                output_dir=str(tmp_path),
                prefs=prefs,
            )
        )

    config = run.call_args.args[0]
    assert config.jira_url == "https://example.atlassian.net"
    assert config.component == "Hosted Control Planes"
    assert config.label == "l"
    assert config.date_range.start.isoformat() == "2026-10-21"
    assert config.date_range.end.isoformat() == "2026-10-28"
    assert config.github_batch_size == 5
    assert config.github_retry_attempts == 4
    assert config.github_retry_delay_seconds == 2
    assert config.github_max_concurrent_requests == 3


def test_run_gather_uses_gatherer_defaults_for_unset_tuning(
    tmp_path, gather_credentials
):
    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(),
        ) as run,
    ):
        asyncio.run(
            run_gather(_gather_args(), output_dir=str(tmp_path), prefs=UserPrefs())
        )

    config = run.call_args.args[0]
    assert config.github_batch_size == 10
    assert config.github_retry_attempts == 3
    assert config.github_retry_delay_seconds == 5
    assert config.github_max_concurrent_requests == 5


def test_run_gather_rejects_wrong_manifest_schema(tmp_path, gather_credentials):
    manifest = _manifest()
    manifest["schema_version"] = 999
    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=manifest,
        ),
    ):
        with pytest.raises(ValueError, match="schema"):
            asyncio.run(run_gather(_gather_args(), output_dir=str(tmp_path)))


def test_run_gather_cached_manifest_gets_derived_window(tmp_path):
    date_dir = tmp_path / "2026-10-28"
    date_dir.mkdir()
    manifest = _manifest()
    (date_dir / "manifest.json").write_text(json.dumps(manifest))
    args = SimpleNamespace(project="OCPSTRAT")

    with patch("herald.gather._find_cached_gather", return_value=(date_dir, manifest)):
        result_dir, result = asyncio.run(
            run_gather(args, output_dir=str(tmp_path))
        )

    assert result_dir == date_dir
    assert result["reporting_window"]["end_exclusive"] == "2026-10-29T00:00:00+00:00"
    persisted = json.loads((date_dir / "manifest.json").read_text())
    assert persisted["reporting_window"] == result["reporting_window"]


def test_run_gather_warns_when_window_unresolvable(tmp_path, gather_credentials):
    # A reversed range in the manifest derives no window; the warning fires.
    manifest = _manifest(start="2026-10-28", end="2026-10-21")
    warnings = []

    async def callback(line):
        warnings.append(line)

    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=manifest,
        ),
    ):
        _, result = asyncio.run(
            run_gather(
                _gather_args(), output_dir=str(tmp_path), line_callback=callback
            )
        )

    assert "reporting_window" not in result
    assert any("reporting window unresolved" in line for line in warnings)


def test_run_gather_does_not_cache_empty_result(tmp_path, gather_credentials):
    warnings = []

    async def callback(line):
        warnings.append(line)

    with (
        patch("herald.gather._find_cached_gather", return_value=None),
        patch("herald.gather._save_cache_meta") as save_cache,
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(issues=[]),
        ),
    ):
        date_dir, result = asyncio.run(
            run_gather(
                _gather_args(), output_dir=str(tmp_path), line_callback=callback
            )
        )

    assert result["issues"] == []
    save_cache.assert_not_called()
    assert any("no issues" in line for line in warnings)
    assert not (date_dir / "manifest.json").exists()


def test_run_gather_ignores_empty_cached_manifest(tmp_path, gather_credentials):
    date_dir = tmp_path / "2026-10-28"
    with (
        patch(
            "herald.gather._find_cached_gather",
            return_value=(date_dir, _manifest(issues=[])),
        ),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(),
        ) as run,
    ):
        _, result = asyncio.run(
            run_gather(_gather_args(), output_dir=str(tmp_path))
        )

    run.assert_awaited_once()
    assert [issue["key"] for issue in result["issues"]] == ["OCPSTRAT-1"]


def test_run_gather_ignores_stale_schema_cache(tmp_path, gather_credentials):
    stale = _manifest()
    del stale["schema_version"]
    with (
        patch(
            "herald.gather._find_cached_gather",
            return_value=(tmp_path / "2026-10-28", stale),
        ),
        patch("herald.gather._save_cache_meta"),
        patch(
            "herald.gather._run_gatherer",
            new_callable=AsyncMock,
            return_value=_manifest(),
        ) as run,
    ):
        asyncio.run(run_gather(_gather_args(), output_dir=str(tmp_path)))

    run.assert_awaited_once()


def test_run_gatherer_streams_log_lines():
    from herald import gather as gather_module

    config = GatherConfig(
        project="X",
        jira_url="https://x",
        jira_token="t",
        jira_username="u",
        github_token="g",
        output_dir=Path("/tmp"),
        date_range=DateRange(start=date(2026, 10, 21), end=date(2026, 10, 28)),
    )
    lines = []

    async def fake_gather(self):
        logging.getLogger("herald.status_analysis.gatherer").info("hello")
        return _manifest()

    async def callback(line):
        lines.append(line)

    with patch.object(
        gather_module.StatusDataGatherer, "gather", fake_gather
    ):
        result = asyncio.run(gather_module._run_gatherer(config, callback))

    assert result["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert any("hello" in line for line in lines)
