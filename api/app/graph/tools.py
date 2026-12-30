"""Shared LangChain tools available to all specialist agents.

Each tool is a plain function decorated with @tool.  The tools authenticate
to GitHub using the installation token cached in Redis — they extract
`installation_id` and `repo_full_name` from the run context passed in via
a thread-local / contextvars approach so each tool call uses the correct
credentials without requiring callers to thread them explicitly.

Context is set via `set_github_context()` before the graph is invoked and
read by `_get_headers()` inside each tool.
"""

from __future__ import annotations

import logging
import re
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlparse

import httpx
from langchain_core.tools import tool

from app.core.github import get_installation_token

logger = logging.getLogger(__name__)

# ── Run-level context ─────────────────────────────────────────────────────────
# Set once per review before graph invocation; read by every tool call.

_installation_id_var: ContextVar[int | None] = ContextVar("installation_id", default=None)
_repo_full_name_var: ContextVar[str] = ContextVar("repo_full_name", default="")
_pr_head_sha_var: ContextVar[str] = ContextVar("pr_head_sha", default="")
_pr_url_var: ContextVar[str] = ContextVar("pr_url", default="")

_MAX_FILE_CHARS = 6_000
_MAX_DIFF_CHARS = 4_000
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def set_github_context(
    *,
    installation_id: int | None,
    repo_full_name: str,
    pr_head_sha: str,
    pr_url: str,
) -> None:
    """Call this before invoking the graph so tools can authenticate."""
    _installation_id_var.set(installation_id)
    _repo_full_name_var.set(repo_full_name)
    _pr_head_sha_var.set(pr_head_sha)
    _pr_url_var.set(pr_url)


def _get_headers() -> dict[str, str]:
    installation_id = _installation_id_var.get()
    if not installation_id:
        return {}
    token = get_installation_token(installation_id)
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _repo() -> str:
    return _repo_full_name_var.get()


def _head_sha() -> str:
    return _pr_head_sha_var.get()


def _pr_number_from_url(pr_url: str) -> int | None:
    """Extract the PR number from a GitHub PR URL."""
    try:
        return int(urlparse(pr_url).path.rstrip("/").split("/")[-1])
    except (ValueError, IndexError):
        return None


class GitHubError(Exception):
    """A failed request, with a message the model can read."""


def _check(resp: httpx.Response) -> None:
    if not resp.is_success:
        raise GitHubError(f"GitHub API error {resp.status_code}: {resp.text[:200]}")


def _fetch_changed_files(pr_number: int) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    page = 1
    with httpx.Client(timeout=15.0) as client:
        while True:
            resp = client.get(
                f"https://api.github.com/repos/{_repo()}/pulls/{pr_number}/files",
                headers=_get_headers(),
                params={"per_page": 100, "page": page},
            )
            _check(resp)
            batch = resp.json()
            if not batch:
                return files
            files.extend(batch)
            page += 1


def _fetch_file(path: str) -> str:
    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            f"https://api.github.com/repos/{_repo()}/contents/{path}",
            headers={**_get_headers(), "Accept": "application/vnd.github.raw+json"},
            params={"ref": _head_sha()},
        )
    if resp.status_code == 404:
        raise GitHubError(f"File not found: {path}")
    _check(resp)
    return resp.text


def _number_lines(lines: list[str], first: int = 1) -> str:
    return "\n".join(f"{i:4d} | {line}" for i, line in enumerate(lines, start=first))


def _number_patch(patch: str) -> str:
    """Prefix each line of a patch with its number in the new version of the file."""
    numbered: list[str] = []
    current = 0
    for line in patch.split("\n"):
        if header := _HUNK_HEADER.match(line):
            current = int(header.group(1))
            numbered.append(line)
        elif line.startswith(("-", "\\")):  # not in the new file
            numbered.append(f"     | {line}")
        else:
            numbered.append(f"{current:4d} | {line}")
            current += 1
    return "\n".join(numbered)


# ── Tools ─────────────────────────────────────────────────────────────────────

@tool
def get_pr_metadata(pr_url: str) -> str:
    """Fetch pull request title, description, and base/head info from GitHub.

    Args:
        pr_url: Full GitHub PR URL, e.g. https://github.com/owner/repo/pull/42
    """
    pr_number = _pr_number_from_url(pr_url)
    if not pr_number:
        return f"Could not parse PR number from URL: {pr_url}"

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(
            f"https://api.github.com/repos/{_repo()}/pulls/{pr_number}",
            headers=_get_headers(),
        )
    if not resp.is_success:
        return f"GitHub API error {resp.status_code}: {resp.text[:200]}"

    data = resp.json()
    return (
        f"Title: {data['title']}\n"
        f"Author: {data['user']['login']}\n"
        f"Base: {data['base']['ref']} ({data['base']['sha'][:8]})\n"
        f"Head: {data['head']['ref']} ({data['head']['sha'][:8]})\n"
        f"Description:\n{data.get('body') or '(no description)'}"
    )


@tool
def get_changed_files(pr_url: str) -> str:
    """Return the list of files changed in a pull request.

    Args:
        pr_url: Full GitHub PR URL
    """
    pr_number = _pr_number_from_url(pr_url)
    if not pr_number:
        return f"Could not parse PR number from URL: {pr_url}"

    try:
        files = [f["filename"] for f in _fetch_changed_files(pr_number)]
    except GitHubError as exc:
        return str(exc)
    return "\n".join(files) if files else "(no changed files)"


@tool
def get_file_content(path: str) -> str:
    """Fetch a file at the PR head commit. Each line starts with its line number and " | ".

    Use these numbers for line_start and line_end. They are not part of the code.

    Args:
        path: File path relative to the repo root, e.g. src/auth/login.py
    """
    try:
        content = _fetch_file(path)
    except GitHubError as exc:
        return str(exc)

    numbered = _number_lines(content[:_MAX_FILE_CHARS].splitlines())
    if len(content) > _MAX_FILE_CHARS:
        numbered += f"\n\n... (truncated — file is {len(content)} chars)"
    return numbered


@tool
def get_diff(path: str) -> str:
    """Fetch what the pull request changes in one file, as a unified diff.

    Each line starts with its line number in the new version of the file and " | ".
    Removed lines have no number. Use these numbers for line_start and line_end.

    Args:
        path: File path relative to the repo root
    """
    pr_number = _pr_number_from_url(_pr_url_var.get())
    if not pr_number:
        return "No pull request in context — cannot fetch diff"

    try:
        files = _fetch_changed_files(pr_number)
    except GitHubError as exc:
        return str(exc)

    changed = next((f for f in files if f["filename"] == path), None)
    if changed is None:
        return f"File not changed in this pull request: {path}"
    patch: str = changed.get("patch") or ""
    if not patch:
        # GitHub leaves the patch out for binary files, pure renames and very large diffs.
        return f"No text diff available for {path} (status: {changed.get('status', 'unknown')})"

    numbered = _number_patch(patch[:_MAX_DIFF_CHARS])
    return numbered + "\n\n... (truncated)" if len(patch) > _MAX_DIFF_CHARS else numbered


@tool
def get_adjacent_code(path: str, line: int, context_lines: int = 10) -> str:
    """Fetch N lines of context around a specific line number in a file.

    Useful when a finding points to a line and you need to understand the
    surrounding code before deciding whether to report it.

    Args:
        path: File path relative to the repo root
        line: The 1-indexed line number to centre on
        context_lines: Number of lines to show before and after (default 10)
    """
    try:
        lines = _fetch_file(path).splitlines()
    except GitHubError as exc:
        return str(exc)

    start = max(0, line - context_lines - 1)
    return _number_lines(lines[start : line + context_lines], first=start + 1)


# Convenience list for binding to a ChatModel
ALL_TOOLS = [get_pr_metadata, get_changed_files, get_file_content, get_diff, get_adjacent_code]
