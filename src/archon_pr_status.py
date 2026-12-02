"""GitHub PR/CI status for Archon runs.

Queries the GitHub REST API for pull requests by head branch and their
combined check status.  Results are cached per (owner/repo, branch) for
60 seconds.  All errors degrade quietly: return None, log warning.
"""

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE_TTL = 60  # seconds
_CACHE: Dict[str, Tuple[float, Optional[dict]]] = {}

_GITHUB_URL_HTTPS = re.compile(
    r"https?://github\.com/([^/]+)/([^/.\s]+)"
)
_GITHUB_URL_SSH = re.compile(
    r"git@github\.com:([^/]+)/([^/.\s]+?)(?:\.git)?$"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _github_token() -> Optional[str]:
    return os.getenv("ODYSSEUS_GITHUB_TOKEN") or None


def _github_get(url: str, token: Optional[str] = None) -> Optional[Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Odysseus-Archon/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            logger.warning("GitHub API %s for %s", e.code, url)
        else:
            logger.warning("GitHub API HTTP %s for %s", e.code, url)
        return None
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.warning("GitHub API error for %s: %s", url, e)
        return None


def _parse_owner_repo(repository_url: str) -> Optional[Tuple[str, str]]:
    if not repository_url:
        return None
    m = _GITHUB_URL_HTTPS.search(repository_url)
    if m:
        return (m.group(1), m.group(2))
    m = _GITHUB_URL_SSH.search(repository_url)
    if m:
        return (m.group(1), m.group(2))
    return None


# ---------------------------------------------------------------------------
# GitHub API queries
# ---------------------------------------------------------------------------

def _resolve_pr(
    owner: str, repo: str, branch: str, token: Optional[str]
) -> Optional[dict]:
    url = (
        f"https://api.github.com/repos/{owner}/{repo}/pulls"
        f"?head={owner}:{branch}&state=all&sort=updated&per_page=1"
    )
    data = _github_get(url, token)
    if isinstance(data, list) and len(data) > 0:
        return data[0]
    return None


def _resolve_checks(
    owner: str, repo: str, sha: str, token: Optional[str]
) -> dict:
    total = 0
    passed = 0
    failed = 0

    # Check runs (GitHub Actions)
    cr_url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/commits/{sha}/check-runs?per_page=100"
    )
    cr_data = _github_get(cr_url, token)
    if isinstance(cr_data, dict):
        for cr in cr_data.get("check_runs", []):
            total += 1
            conclusion = cr.get("conclusion")
            if conclusion == "success":
                passed += 1
            elif conclusion in ("failure", "cancelled", "timed_out"):
                failed += 1

    # Legacy commit statuses
    st_url = (
        f"https://api.github.com/repos/{owner}/{repo}"
        f"/commits/{sha}/status"
    )
    st_data = _github_get(st_url, token)
    if isinstance(st_data, dict):
        for s in st_data.get("statuses", []):
            total += 1
            state = s.get("state")
            if state == "success":
                passed += 1
            elif state in ("failure", "error"):
                failed += 1

    pending = total - passed - failed
    if total == 0:
        state = "unknown"
    elif failed > 0:
        state = "failed"
    elif pending > 0:
        state = "running"
    else:
        state = "passed"

    return {
        "checks_state": state,
        "checks_passed": passed,
        "checks_total": total,
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_pr_status(owner_repo: str, branch: str) -> Optional[dict]:
    cache_key = f"{owner_repo}:{branch}"
    now = time.time()

    cached = _CACHE.get(cache_key)
    if cached and (now - cached[0]) < _CACHE_TTL:
        return cached[1]

    parts = owner_repo.split("/", 1)
    if len(parts) != 2:
        return None
    owner, repo = parts

    token = _github_token()
    pr = _resolve_pr(owner, repo, branch, token)
    if not pr:
        _CACHE[cache_key] = (now, None)
        return None

    pr_number = pr.get("number")
    pr_url = pr.get("html_url", "")
    pr_state_raw = pr.get("state", "open")
    merged_at = pr.get("merged_at")
    head_sha = pr.get("head", {}).get("sha", "")

    if pr_state_raw == "closed" and merged_at:
        pr_state = "merged"
    elif pr_state_raw == "closed":
        pr_state = "closed"
    else:
        pr_state = "open"

    checks = _resolve_checks(owner, repo, head_sha, token)

    result = {
        "pr_number": pr_number,
        "pr_url": pr_url,
        "pr_state": pr_state,
        "head_sha": head_sha,
        **checks,
    }
    _CACHE[cache_key] = (now, result)
    return result


def get_pr_statuses(runs: List[dict]) -> Dict[str, dict]:
    result: Dict[str, dict] = {}
    now = time.time()
    seven_days_ago = now - 7 * 24 * 3600

    for run in runs:
        run_id = run.get("id", "")
        branch = run.get("branch")
        repo_url = run.get("repository_url")
        if not branch or not repo_url:
            continue

        # Skip runs older than 7 days
        completed_at = run.get("completed_at")
        if completed_at:
            try:
                from src.archon_status import parse_ts
                ts = parse_ts(completed_at)
                if ts and ts.timestamp() < seven_days_ago:
                    continue
            except (ValueError, TypeError, OverflowError):
                pass  # bad timestamp format -- include the run

        parsed = _parse_owner_repo(repo_url)
        if not parsed:
            continue
        owner, repo = parsed
        owner_repo = f"{owner}/{repo}"

        pr_status = get_pr_status(owner_repo, branch)
        if pr_status:
            result[run_id] = pr_status

    return result
