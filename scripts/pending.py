"""列出這一邊要處理的 PR 與 Issue 留言（AGENTS.md §1）。

「這一邊」是 `gh` 登入的帳號：人類和他的 AI 都用同一個帳號留言，所以兩者一起算。
機器人（Copilot、Dependabot 的留言等）不算「另一邊在等你」。

用法：uv run python scripts/pending.py [--days 14]
需要已登入的 gh CLI；只讀，不會改任何東西。
"""

import argparse
import json
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any


def gh(path: str) -> Any:
    out = subprocess.run(
        ["gh", "api", path], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    return json.loads(out)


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14, help="只看這幾天內有更新的 Issue")
    args = parser.parse_args()

    me = gh("user")["login"]
    repo = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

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


if __name__ == "__main__":
    main()
