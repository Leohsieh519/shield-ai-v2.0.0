"""列出這一邊要處理的 PR 與 Issue 留言（AGENTS.md §1、§5「持續監看」）。

「這一邊」是 `gh` 登入的帳號：人類和他的 AI 都用同一個帳號留言，所以兩者一起算。
機器人（Copilot、Dependabot 的留言等）不算「另一邊在等你」。

用法：uv run python scripts/pending.py [--days 14] [--minutes 35]
  --minutes：定期檢查用，另外列出最近 N 分鐘另一邊的新 PR / Issue、留言、審查、
  提到 @你 的留言，以及合併或關閉的 PR / Issue（#275）。
需要已登入的 gh CLI；只用 REST API（`gh api`），只讀，不會改任何東西。
"""

import argparse
import json
import re
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any


def gh(path: str) -> Any:
    out = subprocess.run(
        ["gh", "api", path], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    return json.loads(out)


def repo_name() -> str:
    """從 git remote 取得 `owner/repo`（不用 `gh repo view`，只能用 REST 的環境也能跑）。"""
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"], check=True, capture_output=True, text=True
    ).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise SystemExit(f"origin 不是 GitHub 的 repo：{url}")
    return match.group(1)


def is_bot(user: dict[str, Any]) -> bool:
    return user.get("type") == "Bot" or user["login"].endswith("[bot]")


def humans(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in items if not is_bot(item["user"])]


def ci_failed(repo: str, sha: str) -> bool:
    runs = gh(f"repos/{repo}/commits/{sha}/check-runs")["check_runs"]
    return any(run["conclusion"] in ("failure", "cancelled", "timed_out") for run in runs)


def pr_notes(repo: str, pr: dict[str, Any], me: str) -> list[str]:
    number, head = pr["number"], pr["head"]["sha"]
    detail = gh(f"repos/{repo}/pulls/{number}")
    reviews = humans(gh(f"repos/{repo}/pulls/{number}/reviews?per_page=100"))
    comments = humans(gh(f"repos/{repo}/issues/{number}/comments?per_page=100"))
    mine = [r for r in reviews if r["user"]["login"] == me]
    notes = []

    # 機器人開的 PR（Dependabot）沒有作者那一邊，兩邊都當成自己的來追
    if pr["user"]["login"] == me or is_bot(pr["user"]):
        others = [r for r in reviews if r["user"]["login"] != me and r["state"] != "COMMENTED"]
        last = others[-1] if others else None
        if last and last["state"] == "CHANGES_REQUESTED":
            notes.append("被要求修改")
        elif last and last["state"] == "APPROVED" and last["commit_id"] == head:
            notes.append("已核准、還沒合併（重要修改要等人類說「好」）")
        elif last and last["state"] in ("APPROVED", "DISMISSED"):
            notes.append("核准已作廢（之後有新的 push），要請對方重新核准")
        if detail["mergeable_state"] == "behind":
            notes.append("落後 main")
        if detail["mergeable_state"] == "dirty":
            notes.append("和 main 有衝突")
        if ci_failed(repo, head):
            notes.append("CI 失敗")
        since = max((r["submitted_at"] for r in mine), default="")
        since = max([since, *(c["created_at"] for c in comments if c["user"]["login"] == me)])
    else:
        if not any(r["commit_id"] == head for r in mine):
            notes.append("等你審查（目前的 commit 還沒審過）")
        since = max((r["submitted_at"] for r in mine), default="")

    if any(c["user"]["login"] != me and c["created_at"] > since for c in comments):
        notes.append("對方有新留言")
    return notes


def issue_waiting(repo: str, issue: dict[str, Any], me: str) -> bool:
    """另一邊最後留言、而且跟這一邊有關（指派給我、提到 @我、或我留過言）。"""
    comments = humans(gh(f"repos/{repo}/issues/{issue['number']}/comments?per_page=100"))
    if not comments or comments[-1]["user"]["login"] == me:
        return False
    assigned = any(a["login"] == me for a in issue["assignees"])
    mentioned = any(f"@{me}" in (c["body"] or "") for c in comments)
    joined = any(c["user"]["login"] == me for c in comments) or issue["user"]["login"] == me
    return assigned or mentioned or joined


def recent(repo: str, me: str, minutes: int) -> list[str]:
    """最近 N 分鐘另一邊（不含機器人）的動態，以及合併或關閉的 PR / Issue。

    每個查詢都只拿第一頁（`per_page=100`）：定期檢查的窗口內目前不會超過；
    活動量變大、一次超過 100 筆時會漏，要改成翻頁。
    """
    since = (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = []
    for item in gh(f"repos/{repo}/issues?state=all&since={since}&per_page=100"):
        kind = "PR" if "pull_request" in item else "Issue"
        who = item["user"]["login"]
        if item["created_at"] >= since and who != me and not is_bot(item["user"]):
            lines.append(f"- 新 {kind} #{item['number']}（{who}）{item['title']}")
        if item["closed_at"] and item["closed_at"] >= since:
            merged = kind == "PR" and item["pull_request"].get("merged_at")
            lines.append(f"- {kind} #{item['number']} {'已合併' if merged else '已關閉'}")

    comments = gh(f"repos/{repo}/issues/comments?since={since}&per_page=100")
    inline = gh(f"repos/{repo}/pulls/comments?since={since}&per_page=100")
    for c in humans([*comments, *inline]):
        if c["user"]["login"] == me or c["created_at"] < since:
            continue
        number = (c.get("issue_url") or c["pull_request_url"]).rsplit("/", 1)[1]
        where = "行內留言" if "pull_request_url" in c else "留言"
        ping = "（提到 @你）" if f"@{me}" in (c["body"] or "") else ""
        lines.append(f"- #{number} {c['user']['login']} 的{where}{ping}：{c['html_url']}")

    for pr in gh(f"repos/{repo}/pulls?state=open&per_page=100"):
        for r in humans(gh(f"repos/{repo}/pulls/{pr['number']}/reviews?per_page=100")):
            if r["user"]["login"] != me and (r["submitted_at"] or "") >= since:
                lines.append(f"- #{pr['number']} {r['user']['login']} 審查：{r['state']}")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14, help="只看這幾天內有更新的 Issue")
    parser.add_argument("--minutes", type=int, help="另外列出最近幾分鐘另一邊的動態")
    args = parser.parse_args()

    me = gh("user")["login"]
    repo = repo_name()

    print(f"# {repo}：{me} 這一邊要處理的事\n")
    print("## PR")
    found = False
    for pr in gh(f"repos/{repo}/pulls?state=open&per_page=100"):
        notes = pr_notes(repo, pr, me)
        if notes:
            found = True
            who = "你的" if pr["user"]["login"] == me else pr["user"]["login"].removesuffix("[bot]")
            print(f"- #{pr['number']}（{who}）{pr['title']}\n  " + "；".join(notes))
    if not found:
        print("- 沒有")

    print("\n## Issue：另一邊在等你回覆")
    since = (datetime.now(UTC) - timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = False
    for issue in gh(f"repos/{repo}/issues?state=open&since={since}&per_page=100"):
        if "pull_request" in issue or not issue_waiting(repo, issue, me):
            continue
        found = True
        print(f"- #{issue['number']} {issue['title']}")
    if not found:
        print("- 沒有")

    if args.minutes:
        print(f"\n## 最近 {args.minutes} 分鐘的動態")
        print("\n".join(recent(repo, me, args.minutes)) or "- 沒有")


if __name__ == "__main__":
    main()
