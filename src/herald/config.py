"""Configuration, preferences, path resolution, and gather cache."""

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import tomllib


_SKILL_DIR_REL = Path("plugins/jira/skills/status-analysis")
_AI_HELPERS_REPO = "https://github.com/openshift-eng/ai-helpers"

# Output ceiling per API call. Gateway models that emit reasoning tokens spend
# this same budget on thinking, so leave ample room above the ~100-200 token
# R/Y/G report. It must not exceed the selected model's or gateway's max output
# limit; a truncated response is retried at twice this value.
DEFAULT_MAX_TOKENS = 8192

# Sanity bound for configured values; real output limits are provider-specific.
# TODO: derive the effective ceiling from the selected model (e.g. model
# metadata/pricing data) instead of a fixed constant.
MAX_CONFIGURED_MAX_TOKENS = 1_000_000


def _coerce_max_tokens(value: object) -> int:
    """Return a positive integer max_tokens, or the default for bad input."""
    if value is None:
        return DEFAULT_MAX_TOKENS
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= MAX_CONFIGURED_MAX_TOKENS
    ):
        return value
    print(
        f"Warning: invalid [llm].max_tokens={value!r}; "
        f"falling back to {DEFAULT_MAX_TOKENS}",
        file=sys.stderr,
    )
    return DEFAULT_MAX_TOKENS


TABLE_COLUMNS = {
    "key": "Key",
    "summary": "Summary",
    "target_version": "Target version",
    "color": "Color",
    "action": "Action",
    "status": "Status",
    "assignee": "Assignee",
}
DEFAULT_COLUMNS = ("key", "summary", "target_version", "color", "action")

_FIELD_ID = r"[A-Za-z_][A-Za-z0-9_]*"
_FIELD_ID_RE = re.compile(_FIELD_ID)
_FIELD_REFERENCE_RE = re.compile(rf"{_FIELD_ID}(?:\.{_FIELD_ID})*")


@dataclass(frozen=True)
class ReviewColumn:
    key: str
    label: str
    field: Optional[str] = None


def resolve_columns(columns) -> list[ReviewColumn]:
    """Validate the ordered list of visible review columns."""
    if not isinstance(columns, list) or not columns:
        raise ValueError("[tui] columns must be a non-empty array")
    resolved = []
    for column in columns:
        if isinstance(column, str) and column in TABLE_COLUMNS:
            resolved.append(ReviewColumn(column, TABLE_COLUMNS[column]))
        elif isinstance(column, dict) and set(column) <= {"field", "label"}:
            reference = column.get("field")
            if not isinstance(reference, str) or not _FIELD_REFERENCE_RE.fullmatch(reference):
                raise ValueError("[tui] columns field must be a Jira field ID or dotted field path")
            label = column.get("label", reference)
            if not isinstance(label, str) or not label.strip():
                raise ValueError("[tui] columns label must be a non-empty string")
            resolved.append(ReviewColumn(f"jira:{reference}", label, reference))
        else:
            raise ValueError(
                "[tui] columns must contain built-in names (" + ", ".join(TABLE_COLUMNS)
                + ') or tables such as {field = "priority.name", label = "Priority"}'
            )
    if len({column.key for column in resolved}) != len(resolved):
        raise ValueError("[tui] columns must not contain duplicate names or field references")
    return resolved
def _coerce_optional_positive_int(value: object, key: str) -> Optional[int]:
    """Return a positive integer, or None to use the gatherer's default."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    print(
        f"Warning: invalid {key}={value!r}; using the gatherer's default",
        file=sys.stderr,
    )
    return None


@dataclass
class UserPrefs:
    model: str = "claude-sonnet-5"
    max_tokens: int = DEFAULT_MAX_TOKENS
    coding_agent: Optional[str] = None
    writing_rules: list = field(default_factory=list)
    jira_url: str = "https://redhat.atlassian.net"
    skills_dir: Optional[str] = None
    profiles: dict = field(default_factory=dict)
    columns: list[str | dict] = field(default_factory=lambda: list(DEFAULT_COLUMNS))
    resolved_columns: list[ReviewColumn] = field(init=False)
    target_version_field: str = "customfield_10855"

    def __post_init__(self) -> None:
        self.resolved_columns = resolve_columns(self.columns)
        # Read as a literal fields object key, so a plain field ID is required.
        field_id = self.target_version_field.strip() if isinstance(
            self.target_version_field, str
        ) else self.target_version_field
        if not isinstance(field_id, str) or not _FIELD_ID_RE.fullmatch(field_id):
            raise ValueError("[jira] target_version_field must be a Jira field ID")
        self.target_version_field = field_id
    # GitHub gather tuning. None means "use the gatherer's default"; values
    # are passed to gather_status_data.py as environment overrides.
    github_batch_size: Optional[int] = None
    github_retry_attempts: Optional[int] = None
    github_retry_delay_seconds: Optional[int] = None
    github_max_concurrent_requests: Optional[int] = None


def load_prefs(path: Optional[Path] = None) -> UserPrefs:
    """Load from ~/.config/herald/prefs.toml or the given path."""
    if path is None:
        xdg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        path = Path(xdg) / "herald" / "prefs.toml"
    if not path.exists():
        return UserPrefs()
    with open(path, "rb") as f:
        data = tomllib.load(f)
    llm = data.get("llm", {})
    jira = data.get("jira", {})
    tui = data.get("tui", {})
    if not isinstance(tui, dict):
        raise ValueError("[tui] must be a table")
    gather = data.get("gather", {})
    return UserPrefs(
        model=llm.get("model", "claude-sonnet-5"),
        max_tokens=_coerce_max_tokens(llm.get("max_tokens")),
        coding_agent=llm.get("coding_agent"),
        writing_rules=llm.get("writing_rules", []),
        jira_url=jira.get("url", "https://redhat.atlassian.net"),
        skills_dir=jira.get("skills_dir"),
        profiles=data.get("profiles", {}),
        columns=tui.get("columns", list(DEFAULT_COLUMNS)),
        target_version_field=jira.get("target_version_field", "customfield_10855"),
        github_batch_size=_coerce_optional_positive_int(
            gather.get("github_batch_size"), "[gather].github_batch_size"
        ),
        github_retry_attempts=_coerce_optional_positive_int(
            gather.get("github_retry_attempts"), "[gather].github_retry_attempts"
        ),
        github_retry_delay_seconds=_coerce_optional_positive_int(
            gather.get("github_retry_delay_seconds"),
            "[gather].github_retry_delay_seconds",
        ),
        github_max_concurrent_requests=_coerce_optional_positive_int(
            gather.get("github_max_concurrent_requests"),
            "[gather].github_max_concurrent_requests",
        ),
    )


# ─── Cache ───────────────────────────────────────────────────────────────────

def _get_cache_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.environ.get("APPDATA", os.path.expanduser("~")))
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache"))
    return Path(base) / "herald"


def _cache_key(args) -> str:
    """Deterministic cache key from the gather parameters."""
    parts = [
        args.project or "",
        getattr(args, "component", None) or "",
        getattr(args, "label", None) or "",
        getattr(args, "jql", None) or "",
        ",".join(sorted(getattr(args, "assignee", None) or [])),
        ",".join(sorted(getattr(args, "exclude", None) or [])),
        str(getattr(args, "days", 7)),
        getattr(args, "start_date", None) or "",
        getattr(args, "end_date", None) or "",
        getattr(args, "output_dir", ".work/weekly-status") or "",
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _legacy_cache_key(args) -> str:
    parts = [
        args.project or "",
        getattr(args, "component", None) or "",
        getattr(args, "label", None) or "",
        getattr(args, "jql", None) or "",
        ",".join(sorted(getattr(args, "assignee", None) or [])),
        ",".join(sorted(getattr(args, "exclude", None) or [])),
        str(getattr(args, "days", 7)),
        getattr(args, "start_date", None) or "",
        getattr(args, "end_date", None) or "",
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _find_cached_gather(args) -> Optional[tuple]:
    """Return (date_dir, manifest) from cache, or None if stale/missing.

    Cache expires when the meta file was written on a different calendar day
    (UTC) than today, since the default gather range ends "today".
    """
    debug = os.environ.get("HERALD_CACHE_DEBUG") or os.environ.get("HERALD_DEBUG")
    for key in (_cache_key(args), _legacy_cache_key(args)):
        cache_dir = _get_cache_dir() / key
        if not cache_dir.exists():
            if debug:
                print(f"[herald cache] miss: no cache dir for key {key}", file=sys.stderr)
            continue
        meta_path = cache_dir / "cache_meta.json"
        if not meta_path.exists():
            if debug:
                print(f"[herald cache] miss: no meta for key {key}", file=sys.stderr)
            continue
        mtime = datetime.fromtimestamp(meta_path.stat().st_mtime, tz=timezone.utc)
        today = datetime.now(tz=timezone.utc).date()
        if mtime.date() != today:
            if debug:
                print(f"[herald cache] miss: stale mtime {mtime.date()} != today {today} for key {key}", file=sys.stderr)
            continue
        try:
            with open(meta_path) as f:
                meta = json.load(f)
            raw_dir = meta["date_dir"]
            candidates = [Path(raw_dir)]
            if not candidates[0].is_absolute():
                candidates.append(Path.cwd() / raw_dir)
            date_dir = None
            manifest = None
            for cand in candidates:
                manifest_path = cand / "manifest.json"
                if manifest_path.exists():
                    try:
                        with open(manifest_path) as f:
                            manifest = json.load(f)
                        date_dir = cand
                        break
                    except (json.JSONDecodeError, OSError) as e:
                        if debug:
                            print(f"[herald cache] miss: bad manifest at {cand}: {e}", file=sys.stderr)
                        continue
                elif debug:
                    print(f"[herald cache] miss: manifest not found at {cand}", file=sys.stderr)
            if date_dir is None or manifest is None:
                if debug:
                    print(f"[herald cache] miss: no manifest candidate for key {key} (raw_dir={raw_dir!r})", file=sys.stderr)
                continue
            if debug:
                print(f"[herald cache] hit: key={key} date_dir={date_dir}", file=sys.stderr)
            if key == _legacy_cache_key(args) and key != _cache_key(args):
                _save_cache_meta(args, date_dir)
            return date_dir, manifest
        except (json.JSONDecodeError, KeyError, OSError) as e:
            if debug:
                print(f"[herald cache] miss: meta error for key {key}: {e}", file=sys.stderr)
            continue
    if debug:
        print(f"[herald cache] final miss for keys {[_cache_key(args), _legacy_cache_key(args)]} cwd={Path.cwd()}", file=sys.stderr)
    return None


def _save_cache_meta(args, date_dir: Path) -> None:
    cache_dir = _get_cache_dir() / _cache_key(args)
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Store an absolute path so later runs from a different cwd (worktree,
    # IDE, etc.) can still locate the manifest.
    stored = str(Path(date_dir).resolve()) if not Path(date_dir).is_absolute() else str(date_dir)
    with open(cache_dir / "cache_meta.json", "w") as f:
        json.dump({"date_dir": stored}, f)


# ─── Path Resolution ─────────────────────────────────────────────────────────

def _get_data_dir() -> Path:
    """Return the platform-appropriate user data directory for this app."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    return Path(base) / "herald"


def _get_state_dir() -> Path:
    """Return the per-user state directory for persistent Herald state."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.environ.get("APPDATA", os.path.expanduser("~")))
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    return Path(base) / "herald"


def _fetch_ai_helpers(data_dir: Path) -> Path:
    """Clone ai-helpers into data_dir and return the resolved skills dir."""
    import shutil
    if not shutil.which("git"):
        raise RuntimeError(
            "Skills directory not found and 'git' is unavailable to fetch it.\n"
            "Install git, or set [jira] skills_dir in prefs.toml, or set\n"
            "HERALD_SKILLS_DIR."
        )
    data_dir.mkdir(parents=True, exist_ok=True)
    repo_dir = data_dir / "ai-helpers"
    print(f"Fetching ai-helpers to {repo_dir} ...", file=sys.stderr)
    subprocess.run(
        ["git", "clone", "--depth=1", _AI_HELPERS_REPO, str(repo_dir)],
        check=True,
    )
    skills_dir = repo_dir / _SKILL_DIR_REL
    if not skills_dir.exists():
        raise FileNotFoundError(f"Expected skills dir not found after clone: {skills_dir}")
    return skills_dir


def _find_repo_skills_dir() -> Optional[Path]:
    """Walk up from this file to find the skills dir in a source tree."""
    d = Path(__file__).resolve().parent
    for _ in range(10):
        d = d.parent
        candidate = d / _SKILL_DIR_REL
        if candidate.exists():
            return candidate
    return None


def find_skills_dir(prefs: Optional[UserPrefs] = None) -> Path:
    """Resolve the status-analysis skills directory using a multi-step search.

    1. [jira] skills_dir in prefs.toml (explicit override)
    2. HERALD_SKILLS_DIR env var
    3. Platform data dir — previously auto-fetched copy
    4. Repo-relative path (when running directly from the source tree)
    5. Auto git-clone of openshift-eng/ai-helpers into the data directory
    """
    if prefs and prefs.skills_dir:
        p = Path(prefs.skills_dir).expanduser()
        if p.exists():
            return p
        raise FileNotFoundError(f"skills_dir from prefs not found: {p}")

    env = os.environ.get("HERALD_SKILLS_DIR")
    if env:
        p = Path(env)
        if p.exists():
            return p
        raise FileNotFoundError(f"HERALD_SKILLS_DIR not found: {p}")

    cached = _get_data_dir() / "ai-helpers" / _SKILL_DIR_REL
    if cached.exists():
        return cached

    dev = _find_repo_skills_dir()
    if dev:
        return dev

    return _fetch_ai_helpers(_get_data_dir())


def find_scripts_dir(prefs: Optional[UserPrefs] = None) -> Path:
    """Return the scripts/ subdirectory of the resolved skills dir."""
    return find_skills_dir(prefs) / "scripts"
