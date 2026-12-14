"""run_gather against the real bundled gatherer, with only the network stubbed.

Unit tests elsewhere replace ``_run_gatherer`` wholesale; these keep the real
``StatusDataGatherer.gather`` and ``_build_manifest`` so that the division of
labor on disk (gatherer writes per-issue files, herald owns manifest.json and
the cache) is exercised end to end. A refactor that moves manifest writing
back into the gatherer, or reorders persistence in run_gather, fails here.
"""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from herald import config as config_module
from herald.gather import run_gather
from herald.status_analysis import MANIFEST_SCHEMA_VERSION, StatusDataGatherer

END = "2026-10-28"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Credentials plus an isolated cache directory."""
    monkeypatch.setenv("JIRA_USERNAME", "user@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "token")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr(config_module, "_get_cache_dir", lambda: cache_dir)
    return SimpleNamespace(output_dir=tmp_path / "out", cache_dir=cache_dir)


@pytest.fixture
def jira(monkeypatch):
    """Stub the network: roots come from ``jira.roots`` (or issue_keys).

    Each gathered root is passed through the real ``_build_manifest``, so
    per-issue files and the returned manifest are the genuine article.
    """
    state = SimpleNamespace(roots=["P-1", "P-2", "P-3"], calls=[])

    async def fake_internal(self, session):
        keys = list(self.config.issue_keys) or list(state.roots)
        state.calls.append(keys)
        roots = [
            {"key": key, "fields": {"summary": f"summary {key}"}}
            for key in keys
        ]
        return self._build_manifest(roots, {}, {}, {}, datetime.now())

    monkeypatch.setattr(StatusDataGatherer, "_gather_internal", fake_internal)
    return state


def _args(output_dir, **overrides):
    values = dict(
        project="P", component=None, label=None, jql=None,
        assignee=[], exclude=[], days=None,
        start_date="2026-10-21", end_date=END,
        output_dir=str(output_dir),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _gather(env, **kwargs):
    args = kwargs.pop("args", None) or _args(env.output_dir)
    return asyncio.run(run_gather(args, str(env.output_dir), **kwargs))


def _disk_manifest(env) -> dict:
    return json.loads((env.output_dir / END / "manifest.json").read_text())


def _keys(manifest) -> list[str]:
    return [issue["key"] for issue in manifest["issues"]]


# ─── Full gathers ────────────────────────────────────────────────────────────


def test_full_gather_persists_manifest_issue_files_and_cache(env, jira):
    date_dir, manifest = _gather(env, refresh=True)

    assert date_dir == env.output_dir / END
    assert _keys(manifest) == ["P-1", "P-2", "P-3"]
    on_disk = _disk_manifest(env)
    assert _keys(on_disk) == ["P-1", "P-2", "P-3"]
    assert on_disk["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert set(on_disk["issue_gathered_at"]) == {"P-1", "P-2", "P-3"}
    assert "reporting_window" in on_disk
    for key in ("P-1", "P-2", "P-3"):
        data = json.loads((date_dir / "issues" / f"{key}.json").read_text())
        assert data["schema_version"] == MANIFEST_SCHEMA_VERSION


def test_second_run_is_served_from_cache(env, jira):
    _gather(env, refresh=True)
    lines = []

    async def callback(line):
        lines.append(line)

    _, manifest = _gather(env, line_callback=callback)

    assert jira.calls == [["P-1", "P-2", "P-3"]]
    assert _keys(manifest) == ["P-1", "P-2", "P-3"]
    assert any("Using cached data" in line for line in lines)


# ─── Single-issue refresh ────────────────────────────────────────────────────


def test_single_issue_refresh_keeps_other_issues_on_disk(env, jira):
    """Regression: refreshing one row must not shrink the manifest to it."""
    _gather(env, refresh=True)
    before = _disk_manifest(env)

    _, returned = _gather(env, refresh=True, issue_keys=["P-2"])

    assert jira.calls[-1] == ["P-2"]
    assert _keys(returned) == ["P-1", "P-2", "P-3"]
    after = _disk_manifest(env)
    assert _keys(after) == ["P-1", "P-2", "P-3"]
    # Only the refreshed issue gets a new capture time.
    assert after["issue_gathered_at"]["P-1"] == before["issue_gathered_at"]["P-1"]
    assert after["issue_gathered_at"]["P-3"] == before["issue_gathered_at"]["P-3"]
    assert after["issue_gathered_at"]["P-2"] == after["gathered_at"]


def test_single_issue_refresh_then_cached_load_sees_all_issues(env, jira):
    _gather(env, refresh=True)
    _gather(env, refresh=True, issue_keys=["P-2"])

    _, cached = _gather(env)

    assert len(jira.calls) == 2  # full gather + refresh; third run cached
    assert _keys(cached) == ["P-1", "P-2", "P-3"]


def test_single_issue_refresh_of_new_key_is_appended(env, jira):
    _gather(env, refresh=True)

    _, returned = _gather(env, refresh=True, issue_keys=["P-9"])

    assert _keys(returned) == ["P-1", "P-2", "P-3", "P-9"]
    assert _keys(_disk_manifest(env)) == ["P-1", "P-2", "P-3", "P-9"]


def test_single_issue_refresh_without_prior_manifest(env, jira):
    _, returned = _gather(env, refresh=True, issue_keys=["P-2"])

    assert _keys(returned) == ["P-2"]
    assert _keys(_disk_manifest(env)) == ["P-2"]


def test_single_issue_refresh_does_not_touch_the_cache_entry(env, jira):
    """The cache entry stays pointed at the full gather's directory."""
    _gather(env, refresh=True)
    meta = next(env.cache_dir.glob("*/cache_meta.json"))
    before = meta.read_text()

    with patch("herald.gather._save_cache_meta") as save:
        _gather(env, refresh=True, issue_keys=["P-2"])

    save.assert_not_called()
    assert meta.read_text() == before


# ─── Empty gathers ───────────────────────────────────────────────────────────


def test_empty_gather_does_not_clobber_previous_manifest(env, jira):
    """Regression: a zero-issue result must leave the last good data intact."""
    _gather(env, refresh=True)
    before = _disk_manifest(env)

    jira.roots = []
    _, returned = _gather(env, refresh=True)

    assert returned["issues"] == []
    assert _disk_manifest(env) == before


def test_empty_gather_is_not_cached(env, jira):
    jira.roots = []
    _gather(env, refresh=True)

    assert not (env.output_dir / END / "manifest.json").exists()
    assert not list(env.cache_dir.glob("*/cache_meta.json"))

    jira.roots = ["P-1"]
    _, manifest = _gather(env)

    assert len(jira.calls) == 2
    assert _keys(manifest) == ["P-1"]


def test_empty_gather_warns_through_callback(env, jira):
    jira.roots = []
    lines = []

    async def callback(line):
        lines.append(line)

    _gather(env, refresh=True, line_callback=callback)

    assert any(line.startswith("Warning:") and "no issues" in line for line in lines)
