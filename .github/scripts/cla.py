"""Match opt-in declarations from GitHub. Only the owner approves a PR revision."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


REPO = "nachifur/MulimgViewer"
OWNER_ID = 23144348
MARKER = "<!-- mulimgviewer-cla-guide-v1 -->"
SAMPLE_SHA = "0123456789abcdef0123456789abcdef01234567"
GITHUB = Path(__file__).resolve().parents[1]
DIGEST = hashlib.sha256((GITHUB / "CLA.md").read_bytes()).hexdigest()


def api(path, *args):
    result = subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}", *args])
    return json.loads(result)


def comments(path):
    pages = api(path, "--paginate", "--slurp")
    return [comment for page in pages for comment in page]


def examples(section):
    guide = (GITHUB / "CONTRIBUTING.md").read_text(encoding="utf-8")
    block = guide.split(f"<!-- cla-{section}:start -->")[1]
    block, end, _ = block.partition(f"<!-- cla-{section}:end -->")
    texts = re.findall(r"```text\n([^\n]+)\n```", block)
    if not end or len(texts) != 2 or any(text.count(DIGEST) != 1 for text in texts):
        raise ValueError("Signing examples must identify the exact agreement")
    return texts


def pr_statements(number, sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid commit SHA")
    return [
        text.replace("PR #12345", f"PR #{number}").replace(SAMPLE_SHA, sha)
        for text in examples("examples")
    ]


def is_preview(pr):
    head = pr["head"]
    return ((head["repo"] or {}).get("full_name") == REPO
            and head["ref"] == "cla-preview/autofill")


def unedited_by(comment, account_id):
    user = comment.get("user") or {}
    return (user.get("type") == "User" and user.get("id") == account_id
            and comment["updated_at"] == comment["created_at"])


def find_declaration(account_id):
    # GitHub includes PR comments here. Only look at declarations since the
    # agreement was introduced. Match numeric IDs even after account renames.
    history = examples("history")
    for comment in comments("issues/comments?per_page=100&since=2026-12-01T00:00:00Z"):
        text = (comment.get("body") or "").strip()
        if DIGEST not in text or not unedited_by(comment, account_id):
            continue
        number = int(comment["issue_url"].rsplit("/", 1)[1])
        if number == 238:
            if text in history:
                return comment
            continue
        revision = re.search(r"\b[0-9a-f]{40}\b", text)
        if not revision or text not in pr_statements(number, revision.group()):
            continue
        # A declaration copied into a discussion or another person's PR
        # must not suppress the guide. Never read code from the PR.
        if "pull_request" not in api(f"issues/{number}"):
            continue
        source = api(f"pulls/{number}")
        if (source["user"]["id"] == account_id and source["base"]["ref"] == "master"
                and not is_preview(source)):
            return comment
    return None


def guide_text(pr, declaration, ref):
    number = pr["number"]
    sha = pr["head"]["sha"]
    zh, en = pr_statements(number, sha)
    url = f"https://github.com/{REPO}/blob/{ref}/.github/CLA.md"
    link = f"[MulimgViewer CLA]({url})"
    if is_preview(pr):
        title = "仅供演练 / Preview only"
        zh = f"【演练，不构成签署或授权】示例原文：“{zh}”"
        en = f"[TEST ONLY — no acceptance or grant] Sample: “{en}”"
        intro = "请勿在此签署。Do not sign here."
    elif declaration:
        return (
            f"{MARKER}\n{link} · [持续授权记录 / Declaration]({declaration['html_url']})\n\n"
            "已找到本人持续授权声明。已涵盖的贡献无需重复签署。请注明例外及其他权利人。\n\n"
            "Continuing declaration found. No repeat signature is needed for covered work. "
            "Identify exceptions and other rights holders."
        )
    else:
        title = "一次签署，持续授权 / Sign once for future contributions"
        intro = (
            "请先阅读协议并核对提交、权属和排除项。如同意授权本 PR 及后续贡献，"
            "请用本人账号复制下方任一段，另发一条评论。已有有效持续授权无需重复签署。"
            "如需限制范围、私下签署或仅按 GPLv3 贡献，请联系 nachifur@qq.com。\n\n"
            "Read the terms and check the revision, rights and exclusions. "
            "To cover this PR and future work, post either statement in a new comment "
            "from your own account. No repeat signature is needed for an existing "
            "continuing grant. For exceptions, private or GPLv3-only review, "
            "email nachifur@qq.com."
        )
    return (
        f"{MARKER}\n## {title}\n\n{link} · "
        f"[PR #{number} · `{sha[:7]}`](https://github.com/{REPO}/pull/{number}/commits/{sha})"
        f"\n\n{intro}\n\n```text\n{zh}\n```\n\n```text\n{en}\n```"
    )


def sync_guide(pr, discussion, declaration, ref):
    for comment in discussion:
        user = comment.get("user") or {}
        if (user.get("login") == "github-actions[bot]" and user.get("type") == "Bot"
                and (comment.get("body") or "").startswith(MARKER)):
            body = guide_text(pr, declaration, ref)
            if comment["body"] != body:
                api(f"issues/comments/{comment['id']}", "-X", "PATCH", "-f", f"body={body}")
            return
    if not declaration:
        body = guide_text(pr, None, ref)
        api(f"issues/{pr['number']}/comments", "-X", "POST", "-f", f"body={body}")


def report(account_id, declaration):
    evidence = declaration["html_url"] if declaration else "No matching public declaration"
    line = f"GitHub ID {account_id} · {evidence}"
    print(line)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        output.write(line + "\n\nCheck submission dates, authors and exclusions separately.\n")


def review(number, ref):
    pr = api(f"pulls/{number}")
    if pr["state"] != "open" or pr["base"]["ref"] != "master":
        return
    sha = pr["head"]["sha"]
    discussion = comments(f"issues/{number}/comments?per_page=100")
    owner_review = next((
        comment for comment in discussion
        if unedited_by(comment, OWNER_ID)
        and comment["body"].strip() in {f"CLA-reviewed {sha}", f"CLA-reviewed-v1 {sha}"}
    ), None)
    # Signing is independent of revision review, including on multi-author PRs.
    link = (owner_review["html_url"] if owner_review else
            f"https://github.com/{REPO}/blob/{ref}/.github/CONTRIBUTING.md")
    state = "success" if owner_review else "pending"
    summary = ("Review recorded, see PR for scope" if owner_review
               else "Waiting for maintainer review of this revision")
    api(f"statuses/{sha}", "-f", "context=CLA / review", "-f", f"state={state}",
        "-f", f"target_url={link}", "-f", f"description={summary}")
    if pr["user"]["type"] != "User":
        return
    account_id = pr["user"]["id"]
    declaration = None if is_preview(pr) else find_declaration(account_id)
    report(account_id, declaration)
    if not owner_review or declaration:
        sync_guide(pr, discussion, declaration, ref)


if __name__ == "__main__":
    if os.environ["GITHUB_EVENT_NAME"] == "push":
        sender = int(os.environ["GITHUB_ACTOR_ID"])
        report(sender, find_declaration(sender))
    else:
        review(int(os.environ["PR_NUMBER"]), os.environ["GITHUB_SHA"])
