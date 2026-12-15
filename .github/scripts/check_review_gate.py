#!/usr/bin/env python3
"""Check that every review comment on a pull request has been answered.

Passes when all hold:

- Copilot has submitted a review, or an organisation member or collaborator
  other than the author currently approves: their latest approval, change
  request or dismissal is an approval.
- Every review thread started by Copilot or by a reviewer has a reply from a
  user other than the one who started it. Threads the author starts are exempt.
- The pull request does not carry the `needs-decision` label.

Thread resolution is not checked here; the ruleset's conversation-resolution
rule enforces it.

With WAIT_SECONDS above zero, it first polls every POLL_SECONDS (default 30)
while Copilot has a pending review request, or has reviewed neither the head
commit nor any other commit of the pull request, for at most WAIT_SECONDS,
then checks as above. When the first poll finds no review pending and the head
commit unreviewed it polls once more before checking.

Environment: GH_TOKEN (contents: read, pull-requests: read), GITHUB_REPOSITORY (owner/name),
PR_NUMBER, and optionally WAIT_SECONDS, POLL_SECONDS, GITHUB_GRAPHQL_URL and
GITHUB_STEP_SUMMARY.

Exit status: 0 pass, 1 fail, 2 bad environment or API error.

  check_review_gate.py --self-test   run the fixture-backed test suite
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

COPILOT_LOGINS = frozenset({"copilot-pull-request-reviewer", "copilot-pull-request-reviewer[bot]"})
APPROVER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
OPINION_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})
BLOCKING_LABEL = "needs-decision"

REVIEWS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      author { login }
      headRefOid
      labels(first: 100) { nodes { name } }
      reviewRequests(first: 100) {
        nodes { requestedReviewer { __typename ... on Bot { login } ... on User { login } } }
      }
      reviews(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { state authorAssociation author { __typename login } commit { oid } }
      }
    }
  }
}
"""

THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          path
          comments(first: 100) {
            nodes { url author { __typename login } }
          }
        }
      }
    }
  }
}
"""


def is_copilot(author: dict | None) -> bool:
    return bool(author) and author.get("login") in COPILOT_LOGINS


def is_user(author: dict | None) -> bool:
    return bool(author) and author.get("__typename") == "User" and not is_copilot(author)


def login(author: dict | None) -> str:
    return (author or {}).get("login", "")


def copilot_reviewed_head(head: str, reviews: list[dict]) -> bool:
    return any(is_copilot(r.get("author")) and (r.get("commit") or {}).get("oid") == head for r in reviews)


def copilot_requested(pr: dict) -> bool:
    nodes = ((pr.get("reviewRequests") or {}).get("nodes")) or []
    return any(is_copilot((n or {}).get("requestedReviewer")) for n in nodes)


def awaiting_copilot(head: str, reviews: list[dict], requested: bool) -> bool:
    """Return whether a Copilot review may still arrive.

    True when Copilot has a pending review request, or has reviewed neither
    `head` nor any other commit of the pull request.
    """
    if requested:
        return True
    if copilot_reviewed_head(head, reviews):
        return False
    return not any(is_copilot(r.get("author")) for r in reviews)


def current_approval(pr_author: str, reviews: list[dict]) -> bool:
    """Return whether a member or collaborator other than the author currently approves.

    `reviews` must be in submission order, as GraphQL returns them.
    """
    latest: dict[str, dict] = {}
    for review in reviews:
        if review.get("state") in OPINION_STATES and is_user(review.get("author")):
            latest[login(review.get("author"))] = review
    return any(
        review["state"] == "APPROVED"
        and review.get("authorAssociation") in APPROVER_ASSOCIATIONS
        and reviewer != pr_author
        for reviewer, review in latest.items()
    )


def evaluate(
    pr_author: str, reviews: list[dict], threads: list[dict], labels: list[str] | None = None
) -> tuple[bool, list[str]]:
    """Return (passed, problems) for a pull request's reviews, review threads and labels.

    `reviews` and `threads` are GraphQL `PullRequestReview` and
    `PullRequestReviewThread` nodes shaped as in the queries above; `labels` are
    label names.
    """
    problems: list[str] = []

    if BLOCKING_LABEL in (labels or []):
        problems.append(f"The pull request has the {BLOCKING_LABEL} label: a maintainer decides, then removes the label.")

    copilot_reviewed = any(is_copilot(r.get("author")) for r in reviews)
    if not (copilot_reviewed or current_approval(pr_author, reviews)):
        problems.append("Copilot has not reviewed this pull request yet, and no member or collaborator has approved it.")

    for thread in threads:
        comments = thread.get("comments", {}).get("nodes", [])
        if not comments:
            continue
        opener = comments[0].get("author")
        if is_user(opener) and login(opener) == pr_author:
            continue
        if any(is_user(c.get("author")) and login(c.get("author")) != login(opener) for c in comments[1:]):
            continue
        who = "Copilot" if is_copilot(opener) else login(opener) or "A reviewer"
        problems.append(f"{who}'s comment on {thread.get('path') or 'the pull request'} has no reply: {comments[0].get('url')}")

    return not problems, problems


def graphql(url: str, token: str, query: str, variables: dict) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"]))
    return payload["data"]["repository"]["pullRequest"]


def fetch_all(url: str, token: str, query: str, field: str, variables: dict) -> tuple[dict, list[dict]]:
    """Page through `field` and return (first page's pull request object, all nodes)."""
    nodes: list[dict] = []
    first: dict | None = None
    after = None
    while True:
        pr = graphql(url, token, query, {**variables, "after": after})
        first = first or pr
        connection = pr[field]
        nodes.extend(connection["nodes"])
        if not connection["pageInfo"]["hasNextPage"]:
            return first, nodes
        after = connection["pageInfo"]["endCursor"]


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    number = os.environ.get("PR_NUMBER", "")
    url = os.environ.get("GITHUB_GRAPHQL_URL", "https://api.github.com/graphql")
    if not token or "/" not in repository or not number.isdigit():
        print("::error::GH_TOKEN, GITHUB_REPOSITORY and PR_NUMBER must be set")
        return 2

    owner, name = repository.split("/", 1)
    variables = {"owner": owner, "name": name, "number": int(number)}
    wait = os.environ.get("WAIT_SECONDS", "0")
    poll = os.environ.get("POLL_SECONDS", "30")
    if not wait.isdigit() or not poll.isdigit() or int(poll) == 0:
        print("::error::WAIT_SECONDS and POLL_SECONDS must be whole numbers, POLL_SECONDS above zero")
        return 2

    deadline = time.monotonic() + int(wait)
    confirmed_idle = False
    try:
        while True:
            pr, reviews = fetch_all(url, token, REVIEWS_QUERY, "reviews", variables)
            head = pr.get("headRefOid", "")
            if time.monotonic() >= deadline:
                break
            if awaiting_copilot(head, reviews, copilot_requested(pr)):
                print(f"Waiting for Copilot to review {head[:7]}", flush=True)
            elif confirmed_idle or copilot_reviewed_head(head, reviews):
                break
            else:
                confirmed_idle = True
                print(f"No Copilot review pending for {head[:7]}; checking once more", flush=True)
            time.sleep(min(int(poll), max(1, deadline - time.monotonic())))
        _, threads = fetch_all(url, token, THREADS_QUERY, "reviewThreads", variables)
    except (urllib.error.URLError, RuntimeError, KeyError, TypeError) as exc:
        print(f"::error::GitHub API request failed: {exc}")
        return 2

    pr_author = (pr.get("author") or {}).get("login", "")
    labels = [n.get("name", "") for n in ((pr.get("labels") or {}).get("nodes") or [])]
    passed, problems = evaluate(pr_author, reviews, threads, labels)

    lines = ["## Review gate", ""]
    if passed:
        lines.append("Every review comment has been answered.")
        print("Every review comment has been answered.")
    else:
        for problem in problems:
            print(f"::error::{problem}")
            lines.append(f"- {problem}")
        lines += ["", "Reply to each comment saying how it was addressed or why it does not apply, then resolve it."]

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0 if passed else 1


def _self_test() -> int:
    failures: list[str] = []

    def check(label: str, got: object, want: object) -> None:
        if got != want:
            failures.append(f"{label}: got {got!r}, want {want!r}")

    cop = {"__typename": "Bot", "login": "copilot-pull-request-reviewer"}
    alice = {"__typename": "User", "login": "alice"}
    bob = {"__typename": "User", "login": "bob"}
    carol = {"__typename": "User", "login": "carol"}
    bot = {"__typename": "Bot", "login": "dependabot"}
    copilot_review = [{"state": "COMMENTED", "author": cop}]

    def review(author: dict | None, state: str, association: str = "MEMBER") -> dict:
        return {"state": state, "authorAssociation": association, "author": author}

    def thread(*authors: dict | None) -> dict:
        return {"path": "a.py", "comments": {"nodes": [{"author": a, "url": "u"} for a in authors]}}

    def passes(reviews: list[dict], threads: list[dict]) -> bool:
        return evaluate("alice", reviews, threads)[0]

    check("no review", passes([], []), False)
    check("copilot review, no threads", passes(copilot_review, []), True)
    check("copilot thread unanswered", passes(copilot_review, [thread(cop)]), False)
    check("copilot thread answered by a bot", passes(copilot_review, [thread(cop, bot)]), False)
    check("copilot thread answered by the author", passes(copilot_review, [thread(cop, alice)]), True)
    check("reviewer thread unanswered", passes(copilot_review, [thread(bob)]), False)
    check("reviewer thread with only the reviewer's follow-up", passes(copilot_review, [thread(bob, bob)]), False)
    check("reviewer thread answered by the author", passes(copilot_review, [thread(bob, alice)]), True)
    check("reviewer thread answered by someone else", passes(copilot_review, [thread(bob, carol)]), True)
    check("author's own thread exempt", passes(copilot_review, [thread(alice)]), True)
    check("reply from a deleted account", passes(copilot_review, [thread(cop, None)]), False)
    check("thread opened by a deleted account", passes(copilot_review, [thread(None)]), False)
    check("self-approval without copilot", passes([review(alice, "APPROVED")], []), False)
    check("member approval without copilot", passes([review(bob, "APPROVED")], []), True)
    check("outsider approval without copilot", passes([review(bob, "APPROVED", "NONE")], []), False)
    check("approval does not excuse an unanswered thread", passes([review(bob, "APPROVED")], [thread(cop)]), False)
    check(
        "approval superseded by a change request",
        passes([review(bob, "APPROVED"), review(bob, "CHANGES_REQUESTED")], []),
        False,
    )
    check(
        "change request superseded by an approval",
        passes([review(bob, "CHANGES_REQUESTED"), review(bob, "APPROVED")], []),
        True,
    )
    check("approval kept after a comment", passes([review(bob, "APPROVED"), review(bob, "COMMENTED")], []), True)
    check("dismissed approval", passes([review(bob, "DISMISSED")], []), False)
    check(
        "another reviewer's change request leaves an approval standing",
        passes([review(bob, "APPROVED"), review(carol, "CHANGES_REQUESTED")], []),
        True,
    )

    check("needs-decision label blocks", evaluate("alice", copilot_review, [], ["needs-decision"])[0], False)
    check("other labels pass", evaluate("alice", copilot_review, [], ["ci:full"])[0], True)
    check(
        "label blocks even with every thread answered",
        evaluate("alice", copilot_review, [thread(cop, alice)], ["needs-decision"])[0],
        False,
    )

    head = [{"author": cop, "commit": {"oid": "abc"}}]
    check("copilot reviewed the head", copilot_reviewed_head("abc", head), True)
    check("copilot reviewed an older commit", copilot_reviewed_head("def", head), False)
    check("a user reviewed the head", copilot_reviewed_head("abc", [{"author": bob, "commit": {"oid": "abc"}}]), False)
    check("review without a commit", copilot_reviewed_head("abc", [{"author": cop, "commit": None}]), False)

    check("never reviewed, nothing requested", awaiting_copilot("abc", [], False), True)
    check("older commit reviewed, review requested", awaiting_copilot("def", head, True), True)
    check("older commit reviewed, nothing requested", awaiting_copilot("def", head, False), False)
    check("head reviewed, review requested again", awaiting_copilot("abc", head, True), True)
    check("head reviewed, nothing requested", awaiting_copilot("abc", head, False), False)
    user_review = [{"author": bob, "commit": {"oid": "abc"}}]
    check("only a user reviewed, nothing requested", awaiting_copilot("abc", user_review, False), True)

    def requests(*reviewers: dict | None) -> dict:
        return {"reviewRequests": {"nodes": [{"requestedReviewer": r} for r in reviewers]}}

    check("copilot requested", copilot_requested(requests(bob, cop)), True)
    check("only a user requested", copilot_requested(requests(bob)), False)
    check("team request has no login", copilot_requested(requests({"__typename": "Team"})), False)
    check("no request field", copilot_requested({}), False)

    for failure in failures:
        print(f"  {failure}", file=sys.stderr)
    print(f"check_review_gate self-test: {len(failures)} failure(s)", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(_self_test())
    sys.exit(main())
