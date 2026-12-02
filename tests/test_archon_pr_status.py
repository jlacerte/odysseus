"""Unit tests for src/archon_pr_status.py -- GitHub PR/CI status client.

All HTTP calls are mocked via monkeypatch on _github_get.  Cache is
cleared between tests to ensure isolation.
"""

import json
import time
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock

import pytest

from src import archon_pr_status


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

def _ts(minutes_ago=0):
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture(autouse=True)
def _clear_cache():
    """Clear module-level cache before each test."""
    archon_pr_status._CACHE.clear()
    yield
    archon_pr_status._CACHE.clear()


def _make_pr(number=42, state="open", merged_at=None, head_sha="abc123"):
    return {
        "number": number,
        "html_url": f"https://github.com/owner/repo/pull/{number}",
        "state": state,
        "merged_at": merged_at,
        "head": {"sha": head_sha},
    }


def _make_check_runs(runs):
    """runs: list of (name, conclusion) tuples. conclusion=None means pending."""
    return {
        "total_count": len(runs),
        "check_runs": [
            {"name": name, "conclusion": conclusion}
            for name, conclusion in runs
        ],
    }


def _make_combined_status(statuses):
    """statuses: list of (context, state) tuples."""
    return {
        "state": "success",
        "statuses": [
            {"context": ctx, "state": st}
            for ctx, st in statuses
        ],
    }


# ---------------------------------------------------------------------------
# Tests: PR resolution and check states
# ---------------------------------------------------------------------------

def test_pr_found_checks_running(monkeypatch):
    calls = []

    def mock_get(url, token=None):
        calls.append(url)
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([
                ("build", "success"),
                ("lint", None),
                ("test", None),
            ])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result is not None
    assert result["pr_number"] == 42
    assert result["checks_state"] == "running"
    assert result["checks_passed"] == 1
    assert result["checks_total"] == 3


def test_pr_found_checks_passed(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([
                ("build", "success"),
                ("lint", "success"),
            ])
        if "/status" in url:
            return _make_combined_status([("ci/deploy", "success")])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result["checks_state"] == "passed"
    assert result["checks_passed"] == 3
    assert result["checks_total"] == 3


def test_pr_found_checks_failed(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([
                ("build", "failure"),
                ("lint", "success"),
            ])
        if "/status" in url:
            return _make_combined_status([("ci/deploy", "error")])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result["checks_state"] == "failed"
    assert result["checks_passed"] == 1
    assert result["checks_total"] == 3


def test_pr_merged(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr(state="closed", merged_at="2026-11-30T12:00:00Z")]
        if "/check-runs?" in url:
            return _make_check_runs([("build", "success")])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result["pr_state"] == "merged"


def test_no_pr_for_branch(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return []
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "no-pr-branch")

    assert result is None


def test_rate_limited(monkeypatch):
    def mock_get(url, token=None):
        return None  # simulates 403/429 handling

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result is None


def test_network_error(monkeypatch):
    def mock_get(url, token=None):
        return None  # simulates URLError/timeout

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result is None


# ---------------------------------------------------------------------------
# Tests: Caching
# ---------------------------------------------------------------------------

def test_cache_hit(monkeypatch):
    call_count = [0]

    def mock_get(url, token=None):
        call_count[0] += 1
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([("build", "success")])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)

    r1 = archon_pr_status.get_pr_status("owner/repo", "feat-branch")
    first_calls = call_count[0]
    r2 = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert r1 == r2
    assert call_count[0] == first_calls  # no additional HTTP calls


def test_cache_expired(monkeypatch):
    call_count = [0]

    def mock_get(url, token=None):
        call_count[0] += 1
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([("build", "success")])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)

    archon_pr_status.get_pr_status("owner/repo", "feat-branch")
    first_calls = call_count[0]

    # Expire the cache manually
    key = "owner/repo:feat-branch"
    ts, data = archon_pr_status._CACHE[key]
    archon_pr_status._CACHE[key] = (ts - 120, data)

    archon_pr_status.get_pr_status("owner/repo", "feat-branch")
    assert call_count[0] > first_calls


# ---------------------------------------------------------------------------
# Tests: URL parsing
# ---------------------------------------------------------------------------

def test_parse_owner_repo_https():
    result = archon_pr_status._parse_owner_repo("https://github.com/owner/repo")
    assert result == ("owner", "repo")


def test_parse_owner_repo_ssh():
    result = archon_pr_status._parse_owner_repo("git@github.com:owner/repo.git")
    assert result == ("owner", "repo")


def test_parse_owner_repo_non_github():
    result = archon_pr_status._parse_owner_repo("https://gitlab.com/x/y")
    assert result is None


# ---------------------------------------------------------------------------
# Tests: Auth header
# ---------------------------------------------------------------------------

def test_no_token_no_auth_header(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_GITHUB_TOKEN", raising=False)
    import urllib.request
    captured = []

    original_urlopen = urllib.request.urlopen

    def mock_urlopen(req, **kwargs):
        captured.append(req)
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
    archon_pr_status._github_get("https://api.github.com/test")

    assert len(captured) == 1
    assert captured[0].get_header("Authorization") is None


def test_token_adds_auth_header(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_GITHUB_TOKEN", "ghp_test123")
    import urllib.request
    captured = []

    def mock_urlopen(req, **kwargs):
        captured.append(req)
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", mock_urlopen)
    archon_pr_status._github_get("https://api.github.com/test", token="ghp_test123")

    assert len(captured) == 1
    assert captured[0].get_header("Authorization") == "Bearer ghp_test123"


# ---------------------------------------------------------------------------
# Tests: Batch helper
# ---------------------------------------------------------------------------

def test_batch_only_recent_runs(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([("build", "success")])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)

    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")

    runs = [
        {"id": "old-run", "branch": "old-branch", "repository_url": "https://github.com/owner/repo",
         "completed_at": old_ts},
        {"id": "new-run", "branch": "new-branch", "repository_url": "https://github.com/owner/repo",
         "completed_at": recent_ts},
    ]

    result = archon_pr_status.get_pr_statuses(runs)
    assert "old-run" not in result
    assert "new-run" in result


def test_batch_skips_no_branch(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)

    runs = [
        {"id": "no-branch", "branch": None, "repository_url": "https://github.com/owner/repo"},
        {"id": "no-repo", "branch": "main", "repository_url": None},
    ]

    result = archon_pr_status.get_pr_statuses(runs)
    assert result == {}


def test_pr_closed_not_merged(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr(state="closed", merged_at=None)]
        if "/check-runs?" in url:
            return _make_check_runs([("build", "success")])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result["pr_state"] == "closed"


@pytest.mark.parametrize("url", [None, "", "   "])
def test_parse_owner_repo_empty_inputs(url):
    result = archon_pr_status._parse_owner_repo(url or "")
    assert result is None


def test_checks_unknown_when_no_checks(monkeypatch):
    def mock_get(url, token=None):
        if "/pulls?" in url:
            return [_make_pr()]
        if "/check-runs?" in url:
            return _make_check_runs([])
        if "/status" in url:
            return _make_combined_status([])
        return None

    monkeypatch.setattr(archon_pr_status, "_github_get", mock_get)
    result = archon_pr_status.get_pr_status("owner/repo", "feat-branch")

    assert result["checks_state"] == "unknown"
    assert result["checks_total"] == 0
