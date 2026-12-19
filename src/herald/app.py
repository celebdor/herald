"""Textual TUI: ReviewScreen for interactive review and StatusUpdateApp for the full pipeline."""

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import aiohttp
from rich.markdown import Markdown, MarkdownElement
from rich.style import Style
from rich.text import Text

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.message import Message
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Input, ProgressBar, RichLog, Static
from rich.markup import escape

from .agent import _resolve_coding_agent, _run_agent_interactive
from .config import DEFAULT_MAX_TOKENS, UserPrefs, default_output_dir
from .gather import (
    _drafts_path,
    _prune_issue,
    batch_draft,
    is_gather_warning,
    load_current_statuses,
    run_gather,
    save_drafts,
    save_draft_input,
)
from .jira import (
    format_jira_field, get_issue_fields, get_jira_auth, issue_browse_url,
    jira_field_value, update_jira_status,
)
from .llm import (
    TokenUsage,
    build_system_prompt,
    call_with_truncation_retry,
    create_client,
    draft_ryg,
    fetch_model_pricing,
    request_changes_api,
)
from .validation import validate_draft

logger = logging.getLogger(__name__)


def extract_color(draft: str) -> str:
    """Extract an unambiguous R/Y/G color, otherwise report Unknown."""
    color, _ = validate_draft(draft)
    return color or "Unknown"


def _manifest_text(value, default: str = "-") -> str:
    """Render a manifest display field; strings pass through, other shapes render safely."""
    if value is None or value == "":
        return default
    return value if isinstance(value, str) else format_jira_field(value)


def _cell_text(value: str | Text) -> str | Text:
    # Preserve Text objects (e.g. key with link) but ensure overflow ellipsis.
    if isinstance(value, Text):
        value.overflow = "ellipsis"
        value.no_wrap = True
        return value
    s = str(value)
    # Truncation is enforced via column max widths in IssueTable; keep
    # stored value as plain string so get_cell() stays string-typed for tests.
    # Overflow ellipsis is handled by the column's fixed width + Text wrapping
    # on render, but we also add a visible ellipsis for very long strings
    # when the column is capped.
    return s


async def publish_validated_draft(update, session, jira_url, auth_headers, key, draft):
    """Call the Jira writer only when the complete draft passes validation."""
    _, error = validate_draft(draft)
    if error:
        return None, error
    return await update(session, jira_url, auth_headers, key, draft), None


@dataclass
class ReviewResult:
    key: str
    action: str   # "approved", "skipped", "edited", "revised"
    color: str    # "Green", "Yellow", "Red", or "Unknown"
    text: str
    publication_state: str = "pending"  # "pending", "published", "failed", "unconfirmed"
    publication_error: Optional[str] = None


_MAX_GATHER_WARNINGS_SHOWN = 3


def _gather_warning_sink():
    """Return (warnings, line_callback) collecting gather warnings."""
    warnings: list[str] = []

    async def collect(line: str) -> None:
        if is_gather_warning(line):
            warnings.append(line)

    return warnings, collect


def _summarize_gather_warnings(warnings: list[str]) -> str:
    """Render the first few gather warnings plus a count of the rest."""
    shown = warnings[:_MAX_GATHER_WARNINGS_SHOWN]
    text = "\n".join(shown)
    hidden = len(warnings) - len(shown)
    if hidden:
        text += f"\n(+{hidden} more)"
    return text


def edit_in_editor(draft_text: str) -> Optional[str]:
    """Open $EDITOR with draft text. Returns edited text or None if cancelled."""
    with tempfile.NamedTemporaryFile(suffix=".md", mode="w", delete=False) as f:
        f.write(draft_text)
        f.write(
            "\n\n# ---- Edit above this line. Lines starting with # are ignored. ----\n"
            "# Save and quit to apply. Delete all content and quit to cancel.\n"
        )
        tmppath = f.name

    editor = os.environ.get("EDITOR", os.environ.get("VISUAL", "vi"))
    try:
        subprocess.run([editor, tmppath], check=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"Editor failed: {e}", file=__import__("sys").stderr)
        os.unlink(tmppath)
        return None

    with open(tmppath) as f:
        lines = [line for line in f.readlines() if not line.startswith("#")]
    os.unlink(tmppath)
    result = "".join(lines).strip()
    return result if result else None


class _LiteralHtmlBlock(MarkdownElement):
    """Render a block of HTML literally instead of dropping it.

    rich.markdown has no renderer for html_block tokens, so a placeholder line
    like a lone <repo> disappears entirely.
    """

    @classmethod
    def create(cls, markdown, token):
        element = cls()
        element.content = (token.content or "").rstrip("\n")
        return element

    def __rich_console__(self, console, options):
        yield Text(self.content)


class _DraftMarkdown(Markdown):
    elements = {**Markdown.elements, "html_block": _LiteralHtmlBlock}


def _markdown_body(text: str) -> Markdown:
    """Render Markdown without silently dropping inline HTML it doesn't know.

    rich.markdown only understands <kbd>; every other html_inline token hits a
    bare `continue` and vanishes, so placeholders like <repo> or generics like
    <T> disappear from status text. Rewriting those tokens as literal text
    keeps them visible while leaving code spans and <kbd> untouched.
    """
    markdown = _DraftMarkdown(text)
    _literalize_html_tokens(markdown.parsed)
    return markdown


def _literalize_html_tokens(tokens) -> None:
    for token in tokens:
        if getattr(token, "children", None):
            _literalize_html_tokens(token.children)
        if token.type == "html_inline" and token.content not in ("<kbd>", "</kbd>"):
            token.type = "text"


class ScrollPane(RichLog):
    """A focusable RichLog split: j/k scroll a line, ctrl-f/b page, g/G jump.

    Move focus between splits with Ctrl-w j/k (see ReviewScreen.on_key).
    """

    BINDINGS = [
        Binding("j", "scroll_down", "Scroll down", show=False),
        Binding("k", "scroll_up", "Scroll up", show=False),
        Binding("ctrl+f", "page_down", "Page down", show=False),
        Binding("ctrl+b", "page_up", "Page up", show=False),
        Binding("g", "scroll_home", "Top", show=False),
        Binding("G", "scroll_end", "Bottom", show=False),
    ]


class IssueKeyClicked(Message):
    """Posted by IssueTable when the Jira key cell of a row is clicked."""

    def __init__(self, issue_key: str) -> None:
        self.issue_key = issue_key
        super().__init__()


class IssueTable(DataTable):
    """DataTable whose key column opens the issue in a browser when clicked.

    DataTable overrides Widget._on_click, so `@click` span meta never reaches
    the action system; the click is intercepted here instead.

    Adds mouse-draggable column dividers in the header row: drag the right
    edge of a header cell to resize that column, double-click the edge to
    auto-fit.
    """

    key_column = None  # ColumnKey of the clickable key column, if any.

    MIN_COL_WIDTH = 6
    DRAG_THRESHOLD = 1
    DEFAULT_MAX_WIDTH = 40
    MAX_WIDTHS = {
        "key": 14,
        "summary": 60,
        "priority": 12,
        "target_version": 22,
        "color": 10,
        "action": 14,
        "status": 16,
        "assignee": 22,
    }

    SORT_PLACEHOLDERS = {"…", "Unavailable", "-", ""}

    # Split into alternating text/digit parts for natural-order sorting.
    _NATURAL_SPLIT = re.compile(r"([0-9]+)")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._drag_key = None
        self._drag_start_x = 0
        self._drag_start_width = 0
        self._last_divider_click = (None, 0.0)
        self._manually_sized: set = set()
        self._full_cells: dict = {}
        self._original_header_labels: dict = {}
        self._sort_column = None
        self._sort_reverse = False
        self._original_order: list = []

    # ── Sorting ─────────────────────────────────────────────────────

    def snapshot_original_order(self) -> None:
        """Remember the current row order as the unsorted baseline."""
        try:
            self._original_order = [row.key for row in self.ordered_rows]
        except Exception:
            self._original_order = []

    def _header_sort_target(self, event) -> object | None:
        """Return the header column key under the click, excluding divider hits."""
        if self._header_divider_at(event) is not None:
            return None
        style = getattr(event, "style", None)
        meta = style.meta if style is not None else {}
        if meta.get("row") != -1:
            return None
        if getattr(event, "button", 1) != 1:
            return None
        column_index = meta.get("column")
        if column_index is None:
            return None
        try:
            return self.ordered_columns[column_index].key
        except IndexError:
            return None

    def sort_by_column(self, column_key) -> None:
        """Cycle sort on column: asc → desc → original order."""
        if self.row_count == 0:
            return
        if self._sort_column == column_key and not self._sort_reverse:
            self._sort_reverse = True
        elif self._sort_column == column_key and self._sort_reverse:
            self._sort_column = None
            self._sort_reverse = False
            self._restore_original_order()
            return
        else:
            self._sort_column = column_key
            self._sort_reverse = False
        self._apply_sort()

    def reapply_sort(self) -> None:
        """Re-run the active sort after cell values changed.

        Async Jira column loads can fill in a column that was sorted while
        it still showed `…` placeholders; without this the sort indicator
        stays up over a visibly unsorted table.
        """
        self._apply_sort()

    def _restore_original_order(self) -> None:
        if not self._original_order:
            return
        order_index = {key.value: idx for idx, key in enumerate(self._original_order)}

        def original_key(cell) -> int:
            issue_key = cell.plain if isinstance(cell, Text) else str(cell)
            return order_index.get(issue_key, len(order_index))

        anchor = self._anchor_row_key()
        self._reorder_rows(original_key)
        self._reanchor_cursor(anchor)
        self._refresh_header_dividers()

    def _is_sort_placeholder(self, value: str) -> bool:
        return value.strip() in self.SORT_PLACEHOLDERS

    def _column_sort_key(self, column_key, reverse: bool):
        """Build the sort key function for one column.

        Textual's sort() hands the key function the cells of the columns
        being sorted, not row identity, and displayed cells are truncated
        to the column width. We therefore sort by the key column — whose
        cell text is the issue key — and look up the untruncated value in
        _full_cells.

        Placeholders (`…`, `Unavailable`, `-`) must sink to the bottom in
        both directions. A plain flag flips together with reverse=True and
        would promote them to the top, so pin them with a flag ordered on
        the bottom side for the current direction; equal placeholder keys
        keep their stable gather order.
        """

        def key(cell) -> tuple:
            issue_key = cell.plain if isinstance(cell, Text) else str(cell)
            value = self._sort_value_for(issue_key, column_key)
            if self._is_sort_placeholder(value):
                return (1, ()) if not reverse else (-1, ())
            return (0, self._natural_key(value))

        return key

    def _reorder_rows(self, key_function, reverse: bool = False) -> bool:
        """Reorder rows through the public DataTable.sort().

        Returns True when applied, False when there is no key column to
        route row identity through (sorting is then unavailable).
        """
        if self.key_column is None:
            return False
        self.sort(self.key_column, key=key_function, reverse=reverse)
        return True

    def _apply_sort(self) -> None:
        if self._sort_column is None:
            return
        anchor = self._anchor_row_key()
        if not self._reorder_rows(
            self._column_sort_key(self._sort_column, self._sort_reverse),
            self._sort_reverse,
        ):
            # No key column: cells cannot be mapped back to their rows,
            # so sorting is unavailable — clear the state and indicator.
            self._sort_column = None
            self._sort_reverse = False
        self._reanchor_cursor(anchor)
        self._refresh_header_dividers()

    def _anchor_row_key(self):
        """The row key currently under the cursor, if any."""
        if not self.row_count or self.cursor_row is None:
            return None
        try:
            return self.ordered_rows[self.cursor_row].key
        except IndexError:
            return None

    def _reanchor_cursor(self, anchor) -> None:
        """Keep the cursor on the same row after a reorder.

        Without this the cursor keeps its index, so the highlighted row
        becomes a different issue while the draft/status panes still show
        the old one — and every row-keyed action (a/s/e, publish) would
        target the newly highlighted issue. move_cursor posts
        RowHighlighted, so the panes follow the same row.
        """
        if anchor is None:
            return
        try:
            new_index = self.get_row_index(anchor)
        except Exception:
            return
        if new_index == self.cursor_row:
            return
        self.move_cursor(row=new_index)

    def _sort_value_for(self, issue_key: str, column_key) -> str:
        raw = self._full_cells.get((issue_key, column_key))
        return "" if raw is None else str(raw).strip()

    @classmethod
    def _natural_key(cls, value: str) -> tuple:
        """Case-insensitive sort key with embedded numbers ordered
        numerically, so P2 sorts before P10 and 2.9.0 before 2.10.0.

        Parts are tagged (digit/text) so digits only ever compare with
        digits and text with text, whichever strings they line up
        against — an untagged mix would raise on e.g. "2.9.0" vs "p1".
        """
        return tuple(
            (0, int(part)) if part.isdigit() else (1, part)
            for part in cls._NATURAL_SPLIT.split(value.casefold())
        )

    # ── Width helpers ──────────────────────────────────────────────

    def _max_width_for(self, column_key) -> int:
        try:
            key_str = column_key.value if hasattr(column_key, "value") else str(column_key)
        except Exception:
            key_str = str(column_key)
        return self.MAX_WIDTHS.get(key_str, self.DEFAULT_MAX_WIDTH)

    def _refresh_header_dividers(self) -> None:
        for idx, col in enumerate(self.ordered_columns):
            base = self._original_header_labels.get(col.key)
            if base is None:
                base = col.label.plain.split(" │")[0].split(" ▲")[0].split(" ▼")[0].strip()
            is_sorted = col.key == self._sort_column
            indicator = (" ▲" if not self._sort_reverse else " ▼") if is_sorted else ""
            display = base + indicator
            if idx >= len(self.ordered_columns) - 1:
                col.label = Text(display)
                continue
            content_w = col.width if not col.auto_width else col.content_width
            pad = content_w - len(display) - 1
            if pad < 1:
                if len(display) > content_w - 1:
                    display = display[: max(1, content_w - 2)] + "…"
                    pad = 0
                else:
                    pad = 1
            label = Text(display)
            label.append(" " * pad + "│", style="dim")
            col.label = label
        self._require_update_dimensions = True
        self.refresh(layout=True)

    def _enforce_max_widths(self) -> None:
        for col in self.columns.values():
            if col.key in self._manually_sized:
                continue
            if not col.auto_width:
                continue
            max_w = self._max_width_for(col.key)
            if col.content_width > max_w:
                col.width = max_w
                col.auto_width = False
                self._require_update_dimensions = True
        self.refresh(layout=True)
        self._refresh_header_dividers()

    def store_full_cell(self, row_key, column_key, full_value) -> None:
        plain = full_value.plain if isinstance(full_value, Text) else str(full_value)
        self._full_cells[(row_key, column_key)] = plain

    def _truncated_for_width(self, full: str, width: int) -> str:
        cap = max(6, width - 2)
        if len(full) > cap + 1:
            return full[: cap - 1] + "…"
        return full

    def _retruncate_column(self, column_key) -> None:
        col = self.columns.get(column_key)
        if col is None:
            return
        width = col.width if not col.auto_width else col.content_width
        for (rk, ck), full in list(self._full_cells.items()):
            if ck != column_key:
                continue
            try:
                self.update_cell(rk, ck, self._truncated_for_width(full, width), update_width=False)
            except Exception:
                pass

    def _set_col_width(self, column_key, width: int) -> None:
        col = self.columns.get(column_key)
        if col is None:
            return
        col.width = max(self.MIN_COL_WIDTH, int(width))
        col.auto_width = False
        self._manually_sized.add(col.key)
        self._require_update_dimensions = True
        self.refresh(layout=True)
        self._refresh_header_dividers()
        self._retruncate_column(col.key)

    def _fit_col(self, column_key) -> None:
        col = self.columns.get(column_key)
        if col is None:
            return
        self._manually_sized.discard(col.key)
        col.auto_width = True
        self._require_update_dimensions = True
        self.refresh(layout=True)
        self._enforce_max_widths()
        # After re-capping, re-truncate from full values to the capped width.
        try:
            width = col.width if not col.auto_width else col.content_width
            # Enforce may have just fixed it; use the fixed width.
            if not col.auto_width:
                width = col.width
            else:
                width = self._max_width_for(col.key)
            self._retruncate_column(col.key)
        except Exception:
            pass
        self._refresh_header_dividers()

    def _header_divider_at(self, event) -> object | None:
        """Return the column key whose right divider was hit in the header, or None."""
        style = getattr(event, "style", None)
        meta = style.meta if style is not None else {}
        if meta.get("row") != -1:
            return None
        if event.button != 1:
            return None
        # Map virtual x to visible via scroll offset; header is not offset vertically.
        try:
            scroll_x = int(self.scroll_x)
        except Exception:
            scroll_x = 0
        # Include row-label gutter in the accumulated width.
        try:
            label_w = int(self._row_label_column_width)
        except Exception:
            label_w = 0
        # Cumulative right edge of each column in virtual coords.
        accum = label_w
        for col in self.ordered_columns:
            accum += col.get_render_width(self)
            visible_edge = accum - scroll_x
            if abs(event.x - visible_edge) <= self.DRAG_THRESHOLD:
                return col.key
            # Also handle click slightly inside the divider's left column:
            # if x is just left of edge, still counts as that column.
            if visible_edge - self.DRAG_THRESHOLD < event.x < visible_edge + self.DRAG_THRESHOLD:
                return col.key
        return None

    # ── Mouse drag lifecycle ───────────────────────────────────────

    def on_mouse_down(self, event: events.MouseDown) -> None:
        divider_key = self._header_divider_at(event)
        if divider_key is not None:
            col = self.columns.get(divider_key)
            if col is not None:
                self._drag_key = divider_key
                self._drag_start_x = event.x
                # Use effective width: locked width or current content_width
                self._drag_start_width = col.width if not col.auto_width else col.content_width
                self.capture_mouse(True)
                event.stop()
                event.prevent_default()
                # Double-click on divider → auto-fit
                import time as _time
                last_key, last_t = self._last_divider_click
                now = _time.monotonic()
                if last_key == divider_key and (now - last_t) < 0.35:
                    self._fit_col(divider_key)
                    self.capture_mouse(False)
                    self._drag_key = None
                    self._last_divider_click = (None, 0.0)
                    return
                self._last_divider_click = (divider_key, now)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag_key is None:
            return
        delta = event.x - self._drag_start_x
        new_width = self._drag_start_width + delta
        self._set_col_width(self._drag_key, new_width)
        event.stop()
        event.prevent_default()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag_key is not None:
            self.capture_mouse(False)
            self._drag_key = None
            event.stop()
            event.prevent_default()

    async def _on_click(self, event: events.Click) -> None:
        # Header click outside divider → sort. Divider clicks already handled in on_mouse_down.
        sort_target = self._header_sort_target(event)
        if sort_target is not None:
            self.sort_by_column(sort_target)
            event.stop()
            event.prevent_default()
            return
        if self._header_divider_at(event) is not None:
            event.stop()
            event.prevent_default()
            return
        meta = event.style.meta if event.style is not None else {}
        await super()._on_click(event)
        if self.key_column is None:
            return
        row_index, column_index = meta.get("row"), meta.get("column")
        if row_index is None or row_index < 0 or column_index is None or column_index < 0:
            return
        try:
            column = self.ordered_columns[column_index]
            row = self.ordered_rows[row_index]
        except IndexError:
            return
        if column.key == self.key_column:
            self.post_message(IssueKeyClicked(row.key.value))


class ReviewScreen(Screen):
    """Interactive review: DataTable + new draft pane + previous status pane.

    The three panes behave like vim splits: Ctrl-w j/k moves focus between
    them, and within the focused split j/k move the row cursor (table) or
    scroll the content (draft / previous-status).
    """

    # Splits top-to-bottom, for Ctrl-w j/k navigation.
    SPLITS = ("#issue-table", "#draft-panel", "#current-panel")

    CSS = """
    DataTable {
        height: 1fr;
        min-height: 5;
    }
    DataTable:focus {
        border: tall $success;
    }
    #draft-panel {
        height: 1fr;
        border: tall $accent;
        padding: 1;
    }
    #draft-panel:focus {
        border: tall $success;
    }
    #current-panel {
        height: 1fr;
        border: tall $surface;
        padding: 1;
        color: $text-muted;
    }
    #current-panel:focus {
        border: tall $success;
    }
    #request-input {
        display: none;
        height: 3;
        border: tall $warning;
    }
    #search-input {
        display: none;
        height: 3;
        border: tall $accent;
    }
    #status-bar {
        dock: bottom;
        height: 1;
        background: $accent;
        color: $text;
        padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("a", "approve", "Publish to Jira", show=True),
        Binding("p", "retry_publish", "Retry publish", show=True),
        Binding("s", "skip", "Skip", show=True),
        Binding("e", "edit", "Edit in $EDITOR", show=True),
        Binding("o", "open_issue", "Open in browser", show=True),
        Binding("i", "interactive_changes", "Interactive changes", show=True),
        Binding("r", "refresh", "Refresh issue & re-draft", show=True),
        Binding("R", "refresh_all", "Refresh all & re-draft", show=True),
        Binding("q", "quit_review", "Quit", show=True),
        # Vim-style navigation between issues (active while the table is focused).
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("g", "cursor_top", "Top", show=False),
        Binding("G", "cursor_bottom", "Bottom", show=False),
        # Vim-style search: / to search, n/N to cycle matches.
        Binding("slash", "search", "Search", show=False),
        Binding("n", "search_next", "Next match", show=False),
        Binding("N", "search_prev", "Prev match", show=False),
    ]

    def __init__(
        self, issues, drafts, summaries, current_statuses,
        client, model, usage, jira_url, auth_headers,
        date_dir: Optional[Path] = None,
        prefs: Optional[UserPrefs] = None,
        args=None,
        system_prompt: str = "",
        outcomes: Optional[dict[str, str]] = None,
    ):
        super().__init__()
        self.issues = issues
        self.drafts: dict[str, str] = dict(drafts)
        self.summaries = summaries
        self.current_statuses = current_statuses
        self.client = client
        self.model = model
        self.usage = usage
        self.jira_url = jira_url
        self.auth_headers = auth_headers
        self.date_dir = date_dir
        self.prefs = prefs or UserPrefs()
        self.max_tokens = getattr(prefs, "max_tokens", DEFAULT_MAX_TOKENS)
        self.args = args
        self.system_prompt = system_prompt
        self.outcomes = outcomes or {}
        self.results: dict[str, ReviewResult] = {}
        self._publication_tasks: dict[str, object] = {}
        self._aiohttp_session: Optional[aiohttp.ClientSession] = None
        self._col_keys = {}
        self._field_generation: dict[str, int] = {}
        # Vim-style search state: matches are issue keys (row keys), not
        # row indices — sorting reorders the table, so positions must be
        # resolved against the table at jump time.
        self._search_matches: list[str] = []
        self._search_idx = 0
        # Pending Ctrl-w window command (vim split navigation).
        self._pending_window = False

    def _save_drafts(self) -> None:
        if self.date_dir:
            save_drafts(self.date_dir, self.drafts)

    def compose(self) -> ComposeResult:
        yield Header()
        yield IssueTable(id="issue-table")
        yield ScrollPane(
            id="draft-panel", highlight=True, markup=True, auto_scroll=False,
            wrap=True, min_width=0,
        )
        yield ScrollPane(
            id="current-panel", highlight=True, markup=True, auto_scroll=False,
            wrap=True, min_width=0,
        )
        yield Input(placeholder="Describe the changes you want...", id="request-input")
        yield Input(placeholder="Search issues by key or summary...", id="search-input")
        yield Static("", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#issue-table", IssueTable)
        table.cursor_type = "row"
        self._col_keys = {}
        for column in self.prefs.resolved_columns:
            label = Text(column.label)
            col_key = table.add_column(label, key=column.key)
            self._col_keys[column.key] = col_key
            table._original_header_labels[col_key] = column.label
        table.key_column = self._col_keys.get("key")
        for issue in self.issues:
            key = issue["key"]
            draft = self.drafts.get(key, "")
            color = extract_color(draft)
            values = {
                "key": self._key_cell(key),
                "summary": _manifest_text(issue.get("summary"), ""),
                "color": color,
                "status": _manifest_text(issue.get("status")),
                "assignee": _manifest_text(issue.get("assignee")),
                "target_version": "…",
                "action": {
                    "quiet_skip": "Quiet skip",
                    "missing_data": "No data",
                    "draft_failed": "Draft failed",
                    "invalid_draft": "Invalid draft",
                }.get(self.outcomes.get(key), "-"),
            }
            def _cap_for(col_key: str) -> int:
                ck = self._col_keys.get(col_key)
                if ck is None:
                    return 40
                col = table.columns.get(ck)
                if col is None or col.key in table._manually_sized:
                    return 1000
                return max(6, table._max_width_for(col.key) - 2)

            row_cells = []
            for column in self.prefs.resolved_columns:
                raw = values.get(column.key, "…")
                if isinstance(raw, Text):
                    raw.overflow = "ellipsis"
                    raw.no_wrap = True
                    row_cells.append(raw)
                else:
                    s = str(raw)
                    cap = _cap_for(column.key)
                    if len(s) > cap + 1:
                        s = s[: cap - 1] + "…"
                    row_cells.append(s)
            table.add_row(*row_cells, key=key)
            for column in self.prefs.resolved_columns:
                table.store_full_cell(key, self._col_keys[column.key], values.get(column.key, "…"))
        table._enforce_max_widths()
        table.snapshot_original_order()
        if self.issues:
            table.move_cursor(row=0)
            self._update_panels()
        self._update_status_bar()
        self.run_worker(self._load_jira_columns([issue["key"] for issue in self.issues]))

    async def _load_jira_columns(self, keys: list[str]) -> None:
        """Load display metadata without delaying review or LLM drafting."""
        columns = [
            column for column in self.prefs.resolved_columns
            if column.field or column.key == "target_version"
        ]
        if not columns or not keys:
            return
        field_ids = []
        for column in columns:
            if column.field:
                field_ids.append(column.field.split(".")[0])
            else:
                field_ids.extend((self.prefs.target_version_field, "fixVersions"))
        field_ids = list(dict.fromkeys(field_ids))
        generations = {}
        for key in keys:
            generations[key] = self._field_generation.get(key, 0) + 1
            self._field_generation[key] = generations[key]
            for column in columns:
                # Placeholder writes never change width; only final values do.
                self._update_cell(key, column.key, "…", update_width=False)
        sem = asyncio.Semaphore(10)
        failed = []
        async with aiohttp.ClientSession() as session:
            async def load(key):
                async with sem:
                    try:
                        fields = await get_issue_fields(
                            session, self.jira_url, self.auth_headers, key,
                            field_ids,
                        )
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        fields = None
                    except Exception:
                        # Unexpected shape errors are bugs, not outages: keep the
                        # table usable but make them diagnosable in the log.
                        logger.exception("Unexpected error loading Jira fields for %s", key)
                        fields = None
                    # A refresh may have started while this request was in flight;
                    # its result, including a failure, must not overwrite or warn.
                    if self._field_generation[key] != generations[key]:
                        return
                    if fields is None:
                        failed.append(key)
                    for column in columns:
                        if fields is None:
                            value = "Unavailable"
                        else:
                            raw = (
                                jira_field_value(fields, column.field) if column.field else
                                fields.get(self.prefs.target_version_field) or fields.get("fixVersions")
                            )
                            value = format_jira_field(raw)
                        self._update_cell(key, column.key, Text(value))
            await asyncio.gather(*(load(key) for key in keys))
            try:
                table = self.query_one(IssueTable)
                # A sort on a column that still showed placeholders was a
                # no-op; re-apply it now that the real values are in.
                table.reapply_sort()
                table._enforce_max_widths()
            except Exception:
                pass
        if failed:
            self.app.notify(
                f"Could not load Jira columns for {len(failed)} issue(s). "
                "Check Jira access and configured field references; r/R retries.",
                severity="warning",
            )

    def _key_cell(self, key: str) -> Text:
        """Render the key as an underlined hyperlink to the Jira issue page."""
        return Text(
            key,
            style=Style(underline=True, link=issue_browse_url(self.jira_url, key)),
        )

    def on_issue_key_clicked(self, event: IssueKeyClicked) -> None:
        self.action_open_issue(event.issue_key)

    def action_open_issue(self, key: Optional[str] = None) -> None:
        key = key or self._current_key()
        if not key:
            return
        url = issue_browse_url(self.jira_url, key)
        self.app.open_url(url)
        self.app.notify(f"Opening {key} in browser", timeout=2)

    def on_data_table_row_highlighted(self) -> None:
        self._update_panels()

    def on_key(self, event: events.Key) -> None:
        """Handle the Ctrl-w window prefix for vim-style split navigation."""
        # Never intercept while typing in a text input.
        if isinstance(self.focused, Input):
            return
        if self._pending_window:
            self._pending_window = False
            if event.key in ("j", "k", "w"):
                event.stop()
                event.prevent_default()
                self._move_split(event.key)
            return
        if event.key == "ctrl+w":
            self._pending_window = True
            event.stop()
            event.prevent_default()

    def _move_split(self, key: str) -> None:
        """Move focus between the stacked splits. j=down, k=up (no wrap), w=cycle."""
        panes = [self.query_one(sel) for sel in self.SPLITS]
        current = self.focused
        idx = panes.index(current) if current in panes else 0
        if key == "j":
            idx = min(idx + 1, len(panes) - 1)
        elif key == "k":
            idx = max(idx - 1, 0)
        else:  # "w": cycle forward with wrap
            idx = (idx + 1) % len(panes)
        panes[idx].focus()

    def _current_key(self) -> Optional[str]:
        table = self.query_one("#issue-table", DataTable)
        if table.cursor_row is None:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            return row_key.value
        except Exception:
            return None

    def _update_panels(self) -> None:
        key = self._current_key()
        if not key:
            return

        draft = self.drafts.get(key, "(no draft)")
        draft_panel = self.query_one("#draft-panel", RichLog)
        draft_panel.clear()
        # Drafts are Markdown: render them via rich.markdown so [label](url)
        # PR references become OSC 8 hyperlinks instead of having their labels
        # eaten by the console markup parser.
        draft_panel.write(f"[bold]New draft — {key}[/bold]\n")
        draft_panel.write(_markdown_body(draft))
        result = self.results.get(key)
        if result and result.publication_error:
            draft_panel.write(
                f"\n[bold red]Publication {result.publication_state}[/bold red]\n"
            )
            # Raw Jira responses can contain [bracketed] field names; keep them
            # out of the markup parser so they aren't swallowed.
            draft_panel.write(Text(f"{result.publication_error}\nPress p to retry."))
        draft_panel.scroll_home(animate=False)

        previous = self.current_statuses.get(key, "")
        current_panel = self.query_one("#current-panel", RichLog)
        current_panel.clear()
        if previous:
            current_panel.write(f"[bold]Previous status — {key}[/bold]\n")
            current_panel.write(_markdown_body(previous))
        else:
            current_panel.write(f"[bold]Previous status — {key}[/bold]\n\n[dim](none filed)[/dim]")
        current_panel.scroll_home(animate=False)

    def _update_draft_panel(self) -> None:
        self._update_panels()

    def _update_status_bar(self) -> None:
        approved = sum(
            1 for r in self.results.values()
            if r.action in ("approved", "edited", "revised")
        )
        skipped = sum(1 for r in self.results.values() if r.action == "skipped")
        total = len(self.issues)
        self.query_one("#status-bar", Static).update(
            f"  {approved + skipped}/{total} reviewed  |  "
            f"{approved} approved  {skipped} skipped  |  "
            f"j/k=nav  /=search  n/N=match  ^w j/k=panes  "
            f"a=publish  p=retry  s=skip  e=edit  i=revise  r=refresh  R=refresh all  "
            f"o=open  drag header to resize  dbl-click to auto-fit  click header to sort  q=quit"
        )

    def _mark_action(self, key: str, label: str) -> None:
        self._update_cell(key, "action", label)
        self._update_status_bar()

    def _update_cell(self, key: str, column: str, value: str | Text, update_width: bool = True) -> None:
        """Update a visible column; hidden columns do not affect review actions."""
        if column in self._col_keys:
            table = self.query_one("#issue-table", IssueTable)
            col_key = self._col_keys[column]
            table.store_full_cell(key, col_key, value)
            # Keep Text (key link) as-is with overflow, otherwise cap long
            # strings to the column's max so the table never expands
            # unboundedly (e.g. Labels with 150 chars). Manual resize
            # removes the cap for that column.
            if not isinstance(value, Text):
                s = str(value)
                col = table.columns.get(col_key)
                if col is not None and col.key not in table._manually_sized:
                    max_w = table._max_width_for(col.key)
                    # Reserve 2 cells for DataTable's cell_padding.
                    cap = max(6, max_w - 2)
                    if len(s) > cap + 1:
                        s = s[: cap - 1] + "…"
                value = s
            else:
                value.overflow = "ellipsis"
                value.no_wrap = True
            table.update_cell(key, col_key, value, update_width=update_width)

    def _update_issue_metadata(self, issues: list[dict]) -> None:
        refreshed = {issue["key"]: issue for issue in issues}
        for issue in self.issues:
            key = issue["key"]
            if key in refreshed:
                issue.update(refreshed[key])
                for column in ("summary", "status", "assignee"):
                    value = _manifest_text(issue.get(column))
                    self._update_cell(key, column, value)
        # Re-apply an active sort: refreshed values may change the order.
        self.query_one(IssueTable).reapply_sort()

    def _advance(self) -> None:
        table = self.query_one("#issue-table", DataTable)
        if table.cursor_row is not None and table.cursor_row < table.row_count - 1:
            table.move_cursor(row=table.cursor_row + 1)
        self._update_draft_panel()

    def action_cursor_down(self) -> None:
        table = self.query_one("#issue-table", DataTable)
        if table.cursor_row is not None and table.cursor_row < table.row_count - 1:
            table.move_cursor(row=table.cursor_row + 1)

    def action_cursor_up(self) -> None:
        table = self.query_one("#issue-table", DataTable)
        if table.cursor_row is not None and table.cursor_row > 0:
            table.move_cursor(row=table.cursor_row - 1)

    def action_cursor_top(self) -> None:
        table = self.query_one("#issue-table", DataTable)
        if table.row_count:
            table.move_cursor(row=0)

    def action_cursor_bottom(self) -> None:
        table = self.query_one("#issue-table", DataTable)
        if table.row_count:
            table.move_cursor(row=table.row_count - 1)

    def action_search(self) -> None:
        inp = self.query_one("#search-input", Input)
        inp.display = True
        inp.focus()

    def _do_search(self, query: str) -> None:
        inp = self.query_one("#search-input", Input)
        inp.display = False
        inp.clear()
        table = self.query_one("#issue-table", DataTable)
        table.focus()
        query = query.strip().lower()
        if not query:
            return
        self._search_matches = [
            issue["key"] for issue in self.issues
            if query in issue["key"].lower()
            or query in (issue.get("summary") or "").lower()
        ]
        if not self._search_matches:
            self.app.notify(f"No match for '{query}'", severity="warning")
            return
        self._search_idx = 0
        self._move_to_issue(self._search_matches[0])

    def _jump_match(self, delta: int) -> None:
        if not self._search_matches:
            self.app.notify("No active search", severity="warning")
            return
        self._search_idx = (self._search_idx + delta) % len(self._search_matches)
        self._move_to_issue(self._search_matches[self._search_idx])

    def _move_to_issue(self, issue_key: str) -> None:
        """Move the row cursor to an issue, wherever sorting put its row."""
        table = self.query_one("#issue-table", DataTable)
        try:
            row = table.get_row_index(issue_key)
        except Exception:
            return
        table.move_cursor(row=row)

    def action_search_next(self) -> None:
        self._jump_match(1)

    def action_search_prev(self) -> None:
        self._jump_match(-1)

    def action_approve(self) -> None:
        key = self._current_key()
        if not key:
            return
        draft = self.drafts.get(key, "")
        if key in self._publication_tasks:
            return
        result = self.results.get(key)
        if result and result.publication_state in ("pending", "published"):
            return
        color, error = validate_draft(draft)
        if error:
            self._update_cell(key, "color", "Unknown")
            self._update_cell(key, "action", "Invalid draft")
            self.app.notify(error, title="Cannot publish", severity="error")
            return
        if result is None or result.action == "skipped":
            result = ReviewResult(key=key, action="approved", color=color, text=draft)
            self.results[key] = result
        else:
            result.text = draft
            result.color = color
        result.publication_state = "pending"
        result.publication_error = None
        self._mark_action(key, "Publishing…")
        self._start_jira_update(key, draft)
        self._advance()

    def action_retry_publish(self) -> None:
        key = self._current_key()
        if not key:
            return
        result = self.results.get(key)
        if result is None or result.publication_state not in ("failed", "unconfirmed"):
            self.app.notify(f"{key} has no failed publication to retry", severity="warning")
            return
        self.action_approve()

    def _start_jira_update(self, key: str, draft: str) -> None:
        self._publication_tasks[key] = self.run_worker(
            self._do_jira_update(key, draft), name=f"publish-{key}", exclusive=False
        )

    def action_skip(self) -> None:
        key = self._current_key()
        if not key:
            return
        if key in self._publication_tasks:
            self.app.notify(f"{key} is currently publishing", severity="warning")
            return
        draft = self.drafts.get(key, "")
        color = extract_color(draft)
        self.results[key] = ReviewResult(key=key, action="skipped", color=color, text=draft)
        self._mark_action(key, "Skipped")
        self._advance()

    def action_edit(self) -> None:
        key = self._current_key()
        if not key:
            return
        draft = self.drafts.get(key, "")
        with self.app.suspend():
            edited = edit_in_editor(draft)
        if edited:
            self.drafts[key] = edited
            _, validation_error = validate_draft(edited)
            self.outcomes[key] = "invalid_draft" if validation_error else "drafted"
            self._save_drafts()
            self._update_cell(key, "color", extract_color(edited))
            self._update_cell(key, "action", "Invalid draft" if validation_error else "-")
            self._update_draft_panel()

    def action_interactive_changes(self) -> None:
        inp = self.query_one("#request-input", Input)
        inp.display = True
        inp.focus()

    def _notify_gather_warnings(self, warnings: list[str], title: str) -> None:
        """Show gatherer warnings from a refresh in a single toast."""
        if not warnings:
            return
        self.app.notify(
            _summarize_gather_warnings(warnings),
            title=title, severity="warning", markup=False,
        )

    def action_refresh(self) -> None:
        key = self._current_key()
        if not key or not self.args:
            self.app.notify("Refresh not available", severity="error")
            return
        if key in self._publication_tasks:
            self.app.notify(f"{key} is currently publishing", severity="warning")
            return
        self.run_worker(self._do_refresh(key), exclusive=False)

    async def _do_refresh(self, key: str) -> None:
        self.run_worker(self._load_jira_columns([key]))
        draft_panel = self.query_one("#draft-panel", RichLog)
        draft_panel.loading = True
        self._update_cell(key, "action", "Refreshing…")
        warnings, collect_warnings = _gather_warning_sink()
        try:
            try:
                date_dir, manifest = await run_gather(
                    self.args,
                    getattr(self.args, "output_dir", default_output_dir()),
                    line_callback=collect_warnings,
                    refresh=True, issue_keys=[key], prefs=self.prefs,
                )
            finally:
                self._notify_gather_warnings(warnings, f"Gather warnings for {key}")

            self.date_dir = date_dir
            self._update_issue_metadata(manifest["issues"])
            issue_file = self.date_dir / "issues" / f"{key}.json"
            if not issue_file.exists():
                self.outcomes[key] = "missing_data"
                self._update_cell(key, "action", "No data")
                self.app.notify(f"No data file for {key} after refresh", severity="error")
                return

            issue_data = json.loads(issue_file.read_text())
            pruned = _prune_issue(issue_data, manifest)
            summary = json.dumps(pruned, indent=2)
            self.summaries[key] = summary

            self._update_cell(key, "action", "Drafting…")
            draft = await call_with_truncation_retry(
                lambda cap: draft_ryg(
                    self.client, self.model, self.system_prompt, summary, self.usage,
                    max_tokens=cap,
                ),
                self.max_tokens,
                on_retry=lambda cap: self.app.notify(
                    f"{key} draft truncated; retrying with max_tokens={cap}"
                ),
            )
            self.drafts[key] = draft
            _, validation_error = validate_draft(draft)
            self.outcomes[key] = "invalid_draft" if validation_error else "drafted"
            self._save_drafts()
            save_draft_input(self.date_dir, key, summary)
            self._update_cell(key, "color", extract_color(draft))
            self._update_cell(key, "action", "Invalid draft" if validation_error else "-")
            self.results.pop(key, None)
            self._update_draft_panel()
            self.app.notify(f"{key} refreshed")
        except Exception as e:
            self.outcomes[key] = "draft_failed"
            self._update_cell(key, "action", "Draft failed")
            self.app.notify(str(e), title="Refresh failed", severity="error")
        finally:
            draft_panel.loading = False
            # While loading, the indicator covers the panel and the RichLog is
            # laid out at 0x0, so anything written meanwhile renders blank.
            # Re-render once the panel has its real size again.
            self.call_after_refresh(self._update_draft_panel)

    def action_refresh_all(self) -> None:
        if not self.args:
            self.app.notify("Refresh not available", severity="error")
            return
        if self._publication_tasks:
            self.app.notify("Wait for Jira publications before refreshing", severity="warning")
            return
        self.run_worker(self._do_refresh_all(), exclusive=False)

    async def _do_refresh_all(self) -> None:
        self.run_worker(self._load_jira_columns([issue["key"] for issue in self.issues]))
        draft_panel = self.query_one("#draft-panel", RichLog)
        draft_panel.loading = True
        for issue in self.issues:
            self._update_cell(issue["key"], "action", "Refreshing…")
        try:
            output_dir = getattr(self.args, "output_dir", default_output_dir())
            warnings, collect_warnings = _gather_warning_sink()
            try:
                date_dir, manifest = await run_gather(
                    self.args, output_dir,
                    line_callback=collect_warnings,
                    refresh=True, prefs=self.prefs,
                )
            finally:
                self._notify_gather_warnings(warnings, "Gather warnings")
            self.date_dir = date_dir
            self._update_issue_metadata(manifest["issues"])
            for issue in self.issues:
                self._update_cell(issue["key"], "action", "Drafting…")

            if self.date_dir:
                drafts_path = _drafts_path(self.date_dir)
                if drafts_path.exists():
                    drafts_path.unlink()

            drafts, summaries, failed, outcomes = await batch_draft(
                self.client, self.model, self.system_prompt, date_dir,
                manifest["issues"], self.usage, manifest=manifest,
                force_redraft=True, max_tokens=self.max_tokens,
            )
            for key in outcomes:
                self.drafts.pop(key, None)
            self.drafts.update(drafts)
            self.outcomes.update(outcomes)
            if failed:
                categories = ", ".join(
                    f"{name}: {sum(outcomes.get(key) == state for key in failed)}"
                    for name, state in (
                        ("no data", "missing_data"),
                        ("draft failures", "draft_failed"),
                        ("invalid output", "invalid_draft"),
                    )
                )
                self.app.notify(
                    f"{categories}. Use r to retry or e/i to recover drafts.",
                    title="Drafts need attention",
                    severity="warning",
                )
            self.summaries.update(summaries)
            self._save_drafts()
            for issue in self.issues:
                key = issue["key"]
                draft = self.drafts.get(key, "")
                self._update_cell(key, "color", extract_color(draft))
                self._update_cell(key, "action", {
                    "quiet_skip": "Quiet skip",
                    "missing_data": "No data",
                    "draft_failed": "Draft failed",
                    "invalid_draft": "Invalid draft",
                }.get(self.outcomes.get(key), "-"))
                self.results.pop(key, None)
            self._update_panels()
            self.app.notify(f"All {len(manifest['issues'])} issues refreshed")
        except Exception as e:
            self.app.notify(str(e), title="Refresh all failed", severity="error")
        finally:
            draft_panel.loading = False
            # While loading, the indicator covers the panel and the RichLog is
            # laid out at 0x0, so anything written meanwhile renders blank.
            # Re-render once the panel has its real size again.
            self.call_after_refresh(self._update_draft_panel)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self._do_search(event.value)
            return
        instruction = event.value.strip()
        inp = self.query_one("#request-input", Input)
        inp.display = False
        inp.clear()
        if not instruction:
            return
        key = self._current_key()
        if not key:
            return

        draft = self.drafts.get(key, "")
        summary = self.summaries.get(key, "")

        agent = _resolve_coding_agent(self.prefs or UserPrefs())
        if agent:
            try:
                with self.app.suspend():
                    revised = _run_agent_interactive(
                        agent, self.model, draft, summary, instruction,
                        issue_key=key, date_dir=self.date_dir,
                    )
                self.drafts[key] = revised
                _, validation_error = validate_draft(revised)
                self.outcomes[key] = "invalid_draft" if validation_error else "drafted"
                self._save_drafts()
                self._update_cell(key, "color", extract_color(revised))
                self._update_cell(key, "action", "Invalid draft" if validation_error else "-")
                self._update_draft_panel()
            except Exception as e:
                self.app.notify(str(e), title="Revision failed", severity="error")
        else:
            self.run_worker(
                self._do_request_changes(key, draft, summary, instruction),
                exclusive=False,
            )

    async def _do_request_changes(self, key, draft, summary, instruction):
        try:
            revised = await call_with_truncation_retry(
                lambda cap: request_changes_api(
                    self.client, self.model, draft, summary, instruction, self.usage,
                    max_tokens=cap, prefs=self.prefs,
                ),
                self.max_tokens,
                on_retry=lambda cap: self.app.notify(
                    f"{key} revision truncated; retrying with max_tokens={cap}"
                ),
            )
            self.drafts[key] = revised
            _, validation_error = validate_draft(revised)
            self.outcomes[key] = "invalid_draft" if validation_error else "drafted"
            self._save_drafts()
            self._update_cell(key, "color", extract_color(revised))
            self._update_cell(key, "action", "Invalid draft" if validation_error else "-")
            self._update_draft_panel()
        except Exception as e:
            self.app.notify(str(e), title="Revision failed", severity="error")

    async def _do_jira_update(self, key: str, draft: str) -> None:
        result = self.results[key]
        try:
            if self._aiohttp_session is None or self._aiohttp_session.closed:
                self._aiohttp_session = aiohttp.ClientSession()
            update, error = await publish_validated_draft(
                update_jira_status, self._aiohttp_session,
                self.jira_url, self.auth_headers, key, draft,
            )
            if error:
                result.publication_state = "failed"
                result.publication_error = error
                self._mark_action(key, "Invalid draft")
                self.app.notify(error, title="Cannot publish", severity="error")
                return
            result.publication_state = (
                "published" if update.ok else
                "unconfirmed" if update.state == "unconfirmed" else "failed"
            )
            result.publication_error = update.error
            if update.ok:
                self._mark_action(key, "✓ Published")
            else:
                self._mark_action(key, "✗ FAILED" if update.state == "rejected" else "? UNCONFIRMED")
                self.app.notify(
                    f"{key}: {update.error} (press p to retry)",
                    title="Jira publication failed", severity="error",
                )
        except Exception as exc:
            result.publication_state = "failed"
            result.publication_error = f"Jira request failed: {exc}"
            self._mark_action(key, "✗ FAILED")
            self.app.notify(
                f"{key}: {result.publication_error} (press p to retry)",
                title="Jira publication failed", severity="error",
            )
        finally:
            self._publication_tasks.pop(key, None)

    async def action_quit_review(self) -> None:
        pending = list(self._publication_tasks.values())
        if pending:
            self.app.notify(
                f"Waiting for {len(pending)} Jira publication(s); results will be included before closing.",
                title="Publication pending", severity="warning",
            )
            # Workers own these awaits; wait until each task reaches a final state.
            while self._publication_tasks:
                await asyncio.sleep(0.05)
        if self._aiohttp_session and not self._aiohttp_session.closed:
            await self._aiohttp_session.close()
        self.dismiss(list(self.results.values()))


class StatusUpdateApp(App):
    """Full-pipeline TUI: gather → draft → interactive review → summary."""

    CSS = """
    #phase-label {
        height: 1;
        padding: 0 1;
        background: $accent;
        color: $text;
    }
    #progress {
        height: 1;
        margin: 0 1;
    }
    #log {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit", show=True),
        Binding("ctrl+c", "quit", "Quit", show=False),
    ]

    def __init__(self, args, prefs: UserPrefs):
        super().__init__()
        self.args = args
        self.prefs = prefs

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Initializing...", id="phase-label")
        yield ProgressBar(id="progress", total=100)
        yield RichLog(id="log", highlight=True, markup=True)
        yield Footer()

    def on_mount(self) -> None:
        self.run_worker(self._run_pipeline(), exclusive=True)

    def _set_phase(self, phase: str, total: int = 100) -> None:
        self.query_one("#phase-label", Static).update(f"[bold]{phase}[/bold]")
        pb = self.query_one("#progress", ProgressBar)
        pb.total = total
        pb.progress = 0

    def _log(self, message: str) -> None:
        self.query_one(RichLog).write(message)

    async def _log_gather_line(self, line: str) -> None:
        # Gatherer lines can quote Jira/GitHub text; never let it be
        # parsed as Rich markup (a stray "[/x]" would raise MarkupError).
        self._log(escape(line))

    def _make_callback(self):
        async def callback(current: int, total: int, message: str) -> None:
            pb = self.query_one("#progress", ProgressBar)
            pb.total = total
            pb.progress = current
            self.query_one(RichLog).write(message)
        return callback

    async def _run_pipeline(self) -> None:
        args = self.args
        prefs = self.prefs

        try:
            self._set_phase("Gathering data...")
            self._log("Starting data gather...")

            refresh = getattr(args, "refresh", False)
            date_dir, manifest = await run_gather(
                args, args.output_dir,
                line_callback=self._log_gather_line,
                refresh=refresh,
                prefs=prefs,
            )
            issue_count = len(manifest["issues"])
            self._log(f"[green]✓[/green] Gathered {issue_count} issues")

            self._set_phase("Drafting status updates...", total=issue_count)
            self._log("Starting batch LLM drafting...")
            client = create_client()
            model = args.model or prefs.model
            usage = TokenUsage()
            system_prompt = build_system_prompt(prefs)
            only_significant = getattr(args, "skip_quiet", False)

            drafts, summaries, failed, outcomes = await batch_draft(
                client, model, system_prompt, date_dir,
                manifest["issues"], usage,
                callback=self._make_callback(),
                only_significant=only_significant,
                manifest=manifest,
                force_redraft=getattr(args, "redraft", False),
                max_tokens=prefs.max_tokens,
            )
            quiet = sum(state == "quiet_skip" for state in outcomes.values())
            missing = sum(state == "missing_data" for state in outcomes.values())
            invalid = sum(state == "invalid_draft" for state in outcomes.values())
            self._log(f"  Quiet skips: {quiet}; missing data: {missing}; invalid drafts: {invalid}")
            self._log(
                f"[green]✓[/green] Drafted {len(drafts)} issues ({usage.calls} API calls)"
            )
            if failed:
                drafting = sum(state == "draft_failed" for state in outcomes.values())
                self._log(
                    f"[yellow]⚠[/yellow] Needs attention — missing data: {missing}; "
                    f"drafting failures: {drafting}; invalid drafts: {invalid}"
                )

            current_statuses = load_current_statuses(date_dir, [i["key"] for i in manifest["issues"]])

            self._set_phase("Review")
            try:
                auth_headers = get_jira_auth()
            except ValueError as e:
                self._log(f"[red]Error: {e}[/red]")
                return

            results = await self.push_screen_wait(
                ReviewScreen(
                    manifest["issues"], drafts, summaries, current_statuses,
                    client, model, usage, prefs.jira_url, auth_headers,
                    date_dir=date_dir,
                    prefs=prefs,
                    args=self.args,
                    system_prompt=system_prompt,
                    outcomes=outcomes,
                )
            ) or []

            self._set_phase("Done")
            approved = [r for r in results if r.action in ("approved", "edited", "revised")]
            published = [r for r in approved if r.publication_state == "published"]
            failed_publications = [r for r in approved if r.publication_state in ("failed", "unconfirmed")]
            pending_publications = [r for r in approved if r.publication_state == "pending"]
            skipped = [r for r in results if r.action == "skipped"]
            green = sum(1 for r in published if r.color == "Green")
            yellow = sum(1 for r in published if r.color == "Yellow")
            red = sum(1 for r in published if r.color == "Red")
            pricing = fetch_model_pricing(model)
            cost_str = f"${usage.cost(pricing):.4f}" if pricing else "unknown"

            self._log(f"\n[bold]Summary[/bold]")
            self._log(
                f"  Updated: {len(published)} "
                f"(Green: {green}, Yellow: {yellow}, Red: {red})"
            )
            self._log(f"  Failed: {len(failed_publications)}")
            self._log(f"  Pending: {len(pending_publications)}")
            self._log(f"  Skipped: {len(skipped)}")
            self._log(
                f"  LLM: {usage.calls} calls, "
                f"{usage.input_tokens + usage.output_tokens} tokens, "
                f"{cost_str} ({model})"
            )
            if published:
                self._log("\n[bold]Updated issues:[/bold]")
                tags = {"Green": "green", "Yellow": "yellow", "Red": "red"}
                for r in published:
                    tag = tags.get(r.color, "white")
                    self._log(f"  [{tag}]{r.color}[/{tag}] {r.key}")
            if failed_publications:
                self._log("\n[bold red]Publication failures:[/bold red]")
                for r in failed_publications:
                    self._log(f"  {r.key}: {r.publication_error or r.publication_state}")

            self._log("\n[dim]Press q to exit.[/dim]")

        except Exception as e:
            import traceback
            self._log(f"[red]Pipeline failed: {e}[/red]")
            self._log(traceback.format_exc())
            self._log("\n[dim]Press q to exit.[/dim]")
