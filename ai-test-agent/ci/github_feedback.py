"""GitHub-compatible PR 评论：固定 marker 查找并更新，避免每次执行追加。"""
from __future__ import annotations

import os
from typing import Any

import requests

MARKER = "<!-- ai-test-agent:pr-regression:v1 -->"


class GithubFeedbackError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502, reason_code: str = "github_feedback_failed"):
        super().__init__(message)
        self.status_code = status_code
        self.reason_code = reason_code


def comment_body(markdown: str, *, repo: str, pr_number: int, task_id: int,
                 report_url: str = "", target_commit: str = "") -> str:
    lines = [MARKER, markdown.rstrip(), ""]
    meta = f"task={task_id}"
    if target_commit:
        meta += f" · commit=`{target_commit[:40]}`"
    if report_url:
        lines.append(f"[查看完整报告]({report_url})")
    lines.append(f"<sub>{meta} · repo={repo} · PR #{pr_number}</sub>")
    return "\n".join(lines)


def _headers(token: str) -> dict[str, str]:
    if not token:
        raise GithubFeedbackError("缺少 GitHub token（AI_TEST_GITHUB_TOKEN/GITHUB_TOKEN）",
                                  500, "github_token_missing")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}


def upsert_pr_comment(repo: str, pr_number: int, body: str, *, token: str = "",
                      api_base: str = "", timeout: float = 15,
                      session: Any = None) -> dict[str, Any]:
    """repo=owner/name；先 GET 评论，再 PATCH 同 marker，最后才 POST。

    api_base 可指向本地 GitHub-compatible mock；不得把 token 放进 URL。
    """
    token = token or os.environ.get("AI_TEST_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    api_base = (api_base or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    if "/" not in repo:
        raise GithubFeedbackError("repo 必须为 owner/name", 400, "invalid_repo")
    if int(pr_number) <= 0:
        raise GithubFeedbackError("pr_number 必须为正整数", 400, "invalid_pr_number")
    http = session or requests
    headers = _headers(token)
    list_url = f"{api_base}/repos/{repo}/issues/{pr_number}/comments"
    try:
        response = http.get(list_url, headers=headers, params={"per_page": 100}, timeout=timeout)
    except requests.RequestException as exc:
        raise GithubFeedbackError(f"查询 PR 评论失败: {type(exc).__name__}", 502,
                                  "github_query_failed") from None
    if response.status_code != 200:
        raise GithubFeedbackError(f"查询 PR 评论返回 HTTP {response.status_code}", 502,
                                  "github_query_failed")
    try:
        comments = response.json()
    except ValueError:
        raise GithubFeedbackError("GitHub 评论列表不是合法 JSON", 502, "github_bad_response")
    if not isinstance(comments, list):
        raise GithubFeedbackError("GitHub 评论列表格式异常", 502, "github_bad_response")
    existing_id = None
    for comment in comments:
        if isinstance(comment, dict) and MARKER in str(comment.get("body") or ""):
            existing_id = comment.get("id")
            break
    try:
        if existing_id:
            url = f"{api_base}/repos/{repo}/issues/comments/{existing_id}"
            response = http.patch(url, headers=headers, json={"body": body}, timeout=timeout)
            action = "updated"
        else:
            response = http.post(list_url, headers=headers, json={"body": body}, timeout=timeout)
            action = "created"
    except requests.RequestException as exc:
        raise GithubFeedbackError(f"写入 PR 评论失败: {type(exc).__name__}", 502,
                                  "github_write_failed") from None
    if response.status_code not in (200, 201):
        raise GithubFeedbackError(f"写入 PR 评论返回 HTTP {response.status_code}", 502,
                                  "github_write_failed")
    data = response.json() if response.content else {}
    return {"action": action, "comment_id": data.get("id") or existing_id,
            "comment_url": data.get("html_url") or "", "marker": MARKER,
            "repo": repo, "pr_number": pr_number}
