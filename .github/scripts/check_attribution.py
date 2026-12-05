#!/usr/bin/env python3
"""Check commits, pull request text and added lines for attribution.

Findings, by kind:

- ai-trailer: a trailer crediting an AI tool (Co-authored-by, Signed-off-by,
  Assisted-by, Generated-by, Made-with).
- ai-author: an AI tool as commit author or committer.
- ai-footer: a line crediting an AI tool ("Generated with ..."), in a message,
  pull request text or an added line of a file.
- session-link: a link to an AI agent session.
- non-au-zone-identity: an author, committer, sign-off or co-author address
  outside au-zone.com that is not a known automation identity.
- signoff-mismatch: a Signed-off-by that names neither the commit's author nor
  its committer.
- third-party-credit: an added copyright line that does not name Au-Zone.

Installed as .git/hooks/commit-msg, it deletes lines that certainly come from
an AI tool from the message and warns when the author's address is outside
au-zone.com.

Each finding is printed as KIND<TAB>WHERE<TAB>TEXT.

  check_attribution.py local [--base REF]   commits in REF..HEAD and lines added
                                            in REF...HEAD; REF defaults to the
                                            pull request's base, else origin/main
  check_attribution.py history [REV]        every commit reachable from REV
                                            (default HEAD); always exits 0
  check_attribution.py text WHERE < TEXT    pull request title or body
  check_attribution.py pr                   the pull request named by the
                                            environment below; fails unless
                                            every finding is accepted
  check_attribution.py --self-test          run the test suite

pr reads GH_TOKEN (contents: read, pull-requests: write, issues: read),
GITHUB_REPOSITORY, PR_NUMBER, BASE_SHA, BASE_REF, HEAD_SHA, PR_AUTHOR,
PR_TITLE, PR_BODY, EVENT_ACTION, EVENT_LABEL, and optionally GITHUB_API_URL,
GITHUB_STEP_SUMMARY and DOCS_URL. It keeps one comment on the pull request,
written by github-actions[bot] and marked with <!-- sps-attribution -->,
listing the findings. The attribution:accepted label accepts the findings
present on the run the label's addition triggers (EVENT_ACTION=labeled,
EVENT_LABEL=attribution:accepted); their fingerprints are stored in the marker,
and a later finding fails the check again until the label is removed and added
again. When the comment can't be written, as on a fork, nothing is stored and
the next run on any other event fails until the label is added again. The
commit range starts at origin/BASE_REF when that ref exists, else at BASE_SHA.
The title and body of a pull request opened by dependabot[bot], renovate[bot]
or github-actions[bot] are not checked. Stored fingerprints count only in
comments updated after the label was last added, and duplicate comments are
merged into the oldest.

Exit status: 0 clean or accepted, 1 findings, 2 bad usage, a git error or an
API error.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

ALLOWED_DOMAIN = "au-zone.com"
AGENT_WORDS = (
    "claude",
    "anthropic",
    "copilot",
    "cursor",
    "codex",
    "openai",
    "chatgpt",
    "gemini",
    "aider",
    "windsurf",
    "codeium",
    "devin",
    "jules",
    "opencode",
    "zcode",
    "amazon[-\\s]q",
    "openhands",
    "junie",
    "kiro",
    "cline",
)


@dataclass(frozen=True)
class Finding:
    kind: str
    where: str
    text: str


@dataclass(frozen=True)
class Commit:
    sha: str
    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    message: str


_AGENT = "|".join(AGENT_WORDS)
_AGENT_WORD_RE = re.compile(rf"\b(?:{_AGENT})\b", re.IGNORECASE)
_AGENT_VALUE_RE = re.compile(rf"^(?:github\s+)?(?:{_AGENT})\b", re.IGNORECASE)
_AGENT_NAME_RE = re.compile(
    r"^(?:github\s+)?(?:copilot(?:\s+autofix)?|cursor(?:\s+agent)?|claude(?:\s+code)?|codex|chatgpt|devin(?:\s+ai)?|jules"
    r"|windsurf|gemini|amazon\s+q(?:\s+developer)?|openhands|junie|kiro|cline|aider|opencode|zcode)$"
    rf"|^[\w.-]*(?:{_AGENT})[\w.-]*\[bot\]$"
    r"|\(aider\)$",
    re.IGNORECASE,
)
_AIDER_NAME_RE = re.compile(r"\(aider\)$", re.IGNORECASE)
_TRAILER_RE = re.compile(
    r"^\s*(co-authored-by|signed-off-by|assisted-by|generated-by|made-with)\s*:\s*(.*?)\s*$",
    re.IGNORECASE,
)
_IDENTITY_RE = re.compile(r"^(.*?)\s*<([^<>]*)>$")
_BOT_ADDRESS_RE = re.compile(
    r"^(?:noreply@anthropic\.com|noreply@openai\.com|cursoragent@cursor\.com"
    rf"|\d+\+copilot@users\.noreply\.github\.com"
    rf"|\d+\+[\w.-]*(?:{_AGENT})[\w.-]*\[bot\]@users\.noreply\.github\.com)$",
    re.IGNORECASE,
)
_VENDOR_DOMAINS = frozenset(
    {
        "anthropic.com",
        "openai.com",
        "cursor.com",
        "cursor.sh",
        "codeium.com",
        "windsurf.com",
        "cognition.ai",
        "devin.ai",
        "all-hands.dev",
    }
)
_AUTOMATION_RE = re.compile(
    r"^(?:noreply@github\.com|\d+\+(?:dependabot|renovate|github-actions)\[bot\]@users\.noreply\.github\.com)$",
    re.IGNORECASE,
)
_DEPENDABOT_RE = re.compile(r"^\d+\+dependabot\[bot\]@users\.noreply\.github\.com$", re.IGNORECASE)
_FOOTER_RE = re.compile(
    r"^[\W_]*(?:generated|created|made|written|built|authored|produced)\s+(?:with|by|using)\s+"
    rf"(?:\[[^\]]*\b(?:{_AGENT})\b[^\]]*\]\([^)]*\)|(?:github\s+)?(?:{_AGENT})(?![^\W_])(?:\s+[^\W_]+)?)"
    r"[\W_]*$",
    re.IGNORECASE,
)
_ADDED_AI_RE = re.compile(
    rf"\b(?:generated|written|created|authored|produced|made|built)\s+(?:with|by|using)\s+"
    rf"(?:the\s+help\s+of\s+|an?\s+)?\[?(?:github\s+)?(?:{_AGENT})\b",
    re.IGNORECASE,
)
_SESSION_RE = re.compile(r"claude\.ai/code/session|chatgpt\.com/codex/tasks/|cursor\.com/agents", re.IGNORECASE)
_COPYRIGHT_RE = re.compile(
    r"^\s*(?:#+|//+|/\*+|\*+|--|;+|<!--|%+)?\s*"
    r"(?:SPDX-FileCopyrightText:|copyright\s*(?:\(c\)|\u00a9)|copyright\s+\d{4}|(?:\(c\)|\u00a9)\s*\d{4})",
    re.IGNORECASE,
)


_AI_KINDS = ("ai-trailer", "ai-author", "ai-footer", "session-link")


def fingerprint(finding: Finding) -> str:
    key = f"{finding.kind}\0{finding.where}\0{finding.text}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _au_zone(email: str) -> bool:
    return email.lower().endswith("@" + ALLOWED_DOMAIN)


def _automation(email: str) -> bool:
    return bool(_AUTOMATION_RE.match(email))


def _identity(value: str) -> tuple[str, str]:
    match = _IDENTITY_RE.match(value)
    return (match.group(1), match.group(2)) if match else (value, "")


def _ai_identity(name: str, email: str) -> bool:
    if _BOT_ADDRESS_RE.match(email) or _AIDER_NAME_RE.search(name):
        return True
    if email.rpartition("@")[2].lower() in _VENDOR_DOMAINS:
        return True
    return bool(_AGENT_NAME_RE.search(name.strip())) and not _au_zone(email)


def _ai_tool_value(value: str) -> bool:
    return bool(_AGENT_VALUE_RE.match(value)) and "@" + ALLOWED_DOMAIN not in value.lower()


def _ai_trailer(key: str, value: str) -> bool:
    if key in ("co-authored-by", "signed-off-by"):
        return _ai_identity(*_identity(value))
    return _ai_tool_value(value)


def _certain(line: str) -> bool:
    trailer = _TRAILER_RE.match(line)
    if trailer:
        key, value = trailer.group(1).lower(), trailer.group(2)
        if key in ("co-authored-by", "signed-off-by"):
            name, email = _identity(value)
            return bool(_BOT_ADDRESS_RE.match(email) or _AIDER_NAME_RE.search(name))
        return _ai_tool_value(value)
    return bool(_FOOTER_RE.match(line) or _SESSION_RE.search(line))


def _body_finding(line: str, where: str) -> Finding | None:
    if _FOOTER_RE.match(line):
        return Finding("ai-footer", where, line.strip())
    if _SESSION_RE.search(line):
        return Finding("session-link", where, line.strip())
    return None


def _lines(text: str) -> list[str]:
    return [line.removesuffix("\r") for line in text.split("\n")]


def _each_line(text: str, check: Callable[[str], list[Finding]]) -> list[Finding]:
    findings = []
    for line in _lines(text):
        found = check(line)
        parts = line.splitlines()
        if len(parts) > 1:
            pieces = [f for part in parts for f in check(part)]
            seen = {f.kind for f in found}
            found += [f for f in pieces if f.kind not in seen and (not seen or f.kind in _AI_KINDS)]
        findings += found
    return findings


def _text_line(line: str, where: str) -> list[Finding]:
    trailer = _TRAILER_RE.match(line)
    if trailer:
        key, value = trailer.group(1).lower(), trailer.group(2)
        if _ai_trailer(key, value):
            return [Finding("ai-trailer", where, line.strip())]
        if key in ("co-authored-by", "signed-off-by"):
            email = _identity(value)[1]
            if not (_au_zone(email) or _automation(email)):
                return [Finding("non-au-zone-identity", where, line.strip())]
        return []
    finding = _body_finding(line, where)
    return [finding] if finding else []


def check_text(text: str, where: str) -> list[Finding]:
    return _each_line(text, lambda line: _text_line(line, where))


def check_commit(commit: Commit) -> list[Finding]:
    where = commit.sha[:7]
    findings = []
    people = [("author", commit.author_name, commit.author_email)]
    if commit.committer_email.lower() != commit.author_email.lower() or commit.committer_name != commit.author_name:
        people.append(("committer", commit.committer_name, commit.committer_email))
    for role, name, email in people:
        text = f"{role} {name} <{email}>"
        if _ai_identity(name, email):
            findings.append(Finding("ai-author", where, text))
        elif not (_au_zone(email) or _automation(email)):
            findings.append(Finding("non-au-zone-identity", where, text))
    signers = {commit.author_email.lower(), commit.committer_email.lower()}

    def message_line(line: str) -> list[Finding]:
        trailer = _TRAILER_RE.match(line)
        if not trailer:
            finding = _body_finding(line, where)
            return [finding] if finding else []
        key, value = trailer.group(1).lower(), trailer.group(2)
        if _ai_trailer(key, value):
            return [Finding("ai-trailer", where, line.strip())]
        if key not in ("co-authored-by", "signed-off-by"):
            return []
        email = _identity(value)[1].lower()
        found = []
        if key == "signed-off-by":
            if _DEPENDABOT_RE.match(commit.author_email) and email == "support@github.com":
                return []
            if email in signers:
                return []
            found.append(Finding("signoff-mismatch", where, line.strip()))
        if not (_au_zone(email) or _automation(email)):
            found.append(Finding("non-au-zone-identity", where, line.strip()))
        return found

    return findings + _each_line(commit.message, message_line)


_COMMENT_PREFIX_RE = re.compile(r"^\s*(?:#+|//+|/?\*+|--|;+|<!--|%+|>+)?\s*")
_COMMENT_SUFFIX_RE = re.compile(r"\s*(?:\*/|-->)\s*$")


def check_added_line(path: str, lineno: int, line: str) -> list[Finding]:
    return _each_line(line, lambda part: _added_line(f"{path}:{lineno}", part))


def _added_line(where: str, line: str) -> list[Finding]:
    trailer = _TRAILER_RE.match(_COMMENT_SUFFIX_RE.sub("", _COMMENT_PREFIX_RE.sub("", line, count=1)))
    if trailer and _ai_trailer(trailer.group(1).lower(), trailer.group(2)):
        return [Finding("ai-trailer", where, line.strip())]
    if _ADDED_AI_RE.search(line):
        return [Finding("ai-footer", where, line.strip())]
    if _SESSION_RE.search(line):
        return [Finding("session-link", where, line.strip())]
    if _COPYRIGHT_RE.match(line) and "au-zone" not in line.lower():
        return [Finding("third-party-credit", where, line.strip())]
    return []


def strip_message(text: str) -> str:
    lines = text.split("\n")
    kept = [line + "\n" for line in lines[:-1] if not _certain(line.removesuffix("\r"))]
    if not _certain(lines[-1].removesuffix("\r")):
        kept.append(lines[-1])
    return "".join(kept)


def _git(args: list[str], cwd: str | None = None) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args],
        cwd=cwd,
        capture_output=True,
    )
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr.decode("utf-8", errors="replace"))
    return result.stdout.decode("utf-8", errors="replace")


def git_commits(rev_range: str, cwd: str | None = None) -> list[Commit]:
    out = _git(["log", "-z", "--no-show-signature", "--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B", rev_range], cwd)
    if not out:
        return []
    fields = out[:-1].split("\0") if out.endswith("\0") else out.split("\0")
    if len(fields) % 6:
        raise RuntimeError(f"unexpected git log output for {rev_range}")
    return [Commit(*fields[i : i + 6]) for i in range(0, len(fields), 6)]


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(path: str) -> str:
    if not (len(path) >= 2 and path[0] == '"' and path[-1] == '"'):
        return path
    body, out, i = path[1:-1], bytearray(), 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 == len(body):
            out += char.encode("utf-8")
            i += 1
        elif body[i + 1] in _C_ESCAPES:
            out.append(_C_ESCAPES[body[i + 1]])
            i += 2
        elif body[i + 1 : i + 4].isdigit():
            out.append(int(body[i + 1 : i + 4], 8))
            i += 4
        else:
            out += body[i + 1].encode("utf-8")
            i += 2
    return out.decode("utf-8", errors="replace")


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def git_added_lines(base: str, head: str, cwd: str | None = None) -> list[tuple[str, int, str]]:
    out = _git(
        [
            "diff",
            "--unified=0",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            f"{base}...{head}",
        ],
        cwd,
    )
    added = []
    path = None
    in_header = False
    lineno = 0
    for line in _lines(out):
        if line.startswith("diff --git "):
            path, in_header = None, True
        elif in_header and line.startswith("+++ "):
            name = _unquote(line[4:])
            path = name[2:] if name.startswith("b/") else None
        elif line.startswith("@@"):
            in_header = False
            match = _HUNK_RE.match(line)
            lineno = int(match.group(1)) if match else 0
        elif not in_header and line.startswith("+") and path is not None:
            added.append((path, lineno, line[1:]))
            lineno += 1
    return added


def run_hook(path: str) -> int:
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as handle:
        message = handle.read()
    stripped = strip_message(message)
    if stripped != message:
        with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            handle.write(stripped)
    try:
        ident = _git(["var", "GIT_AUTHOR_IDENT"]).strip()
    except (OSError, subprocess.CalledProcessError):
        return 0
    email = _identity(ident.rsplit(">", 1)[0] + ">")[1]
    if email and not _au_zone(email):
        print(f"attribution: commit author {email} is not an @{ALLOWED_DOMAIN} address", file=sys.stderr)
    return 0


def resolve_base(base_ref: str, base_sha: str, cwd: str | None = None) -> str:
    if base_ref:
        try:
            _git(["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{base_ref}"], cwd)
            return f"origin/{base_ref}"
        except subprocess.CalledProcessError:
            pass
    return base_sha


def _default_base() -> str:
    try:
        result = subprocess.run(
            ["gh", "pr", "view", "--json", "baseRefName", "-q", ".baseRefName"],
            check=True,
            capture_output=True,
            text=True,
        )
        if result.stdout.strip():
            return "origin/" + result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    return "origin/main"


def _print(findings: list[Finding]) -> None:
    for finding in findings:
        print(f"{finding.kind}\t{finding.where}\t{finding.text}")


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else ""
    try:
        if mode == "history" and len(argv) <= 2:
            for commit in git_commits(argv[1] if len(argv) == 2 else "HEAD"):
                _print(check_commit(commit))
            return 0
        if mode == "local" and len(argv) in (1, 3) and (len(argv) == 1 or argv[1] == "--base"):
            base = argv[2] if len(argv) == 3 else _default_base()
            findings = [f for commit in git_commits(f"{base}..HEAD") for f in check_commit(commit)]
            findings += [f for path, lineno, line in git_added_lines(base, "HEAD") for f in check_added_line(path, lineno, line)]
            _print(findings)
            return 1 if findings else 0
        if mode == "pr" and len(argv) == 1:
            return run_pr()
        if mode == "text" and len(argv) == 2:
            findings = check_text(sys.stdin.read(), argv[1])
            _print(findings)
            return 1 if findings else 0
    except subprocess.CalledProcessError as exc:
        print(f"attribution: {' '.join(exc.cmd)} failed: {exc.stderr.strip()}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"attribution: {exc}", file=sys.stderr)
        return 2
    print("usage: check_attribution.py history [REV] | local [--base REF] | text WHERE < TEXT | pr", file=sys.stderr)
    return 2


ACCEPT_LABEL = "attribution:accepted"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status = status


MARKER = "<!-- sps-attribution"
COMMENT_AUTHOR = "github-actions[bot]"
DOCS_URL = "https://github.com/EdgeFirstAI/.github/blob/main/CONTRIBUTING.md#attribution"
_MARKER_RE = re.compile(r"<!-- sps-attribution(?: accepted=([0-9a-f,]*))? -->")
_SECTIONS = (
    ("AI attribution", _AI_KINDS),
    ("Au-Zone identity", ("non-au-zone-identity", "signoff-mismatch")),
    ("Third-party attribution", ("third-party-credit",)),
)
_ADVICE = {
    "ai-trailer": "remove the trailer (amend, or squash, and force-push)",
    "ai-author": "re-author the commit under your own name",
    "ai-footer": "remove the AI credit",
    "session-link": "remove the link",
    "non-au-zone-identity": f"use your `@{ALLOWED_DOMAIN}` address, or accept it on purpose and record the contributor in NOTICE",
    "signoff-mismatch": "sign off only as the commit's author or committer",
    "third-party-credit": "confirm it is intentional and recorded in NOTICE",
}


def parse_marker(body: str) -> set[str] | None:
    match = _MARKER_RE.search(body)
    if not match or match.group(1) is None:
        return None
    return {fp for fp in match.group(1).split(",") if fp}


def evaluate(
    findings: list[Finding], label: bool, accepted: set[str] | None, labeled_now: bool
) -> tuple[int, set[str] | None, list[Finding]]:
    if not findings:
        return 0, None, []
    if label and labeled_now:
        return 0, {fingerprint(f) for f in findings}, []
    if not label or accepted is None:
        return 1, None, list(findings)
    if accepted is None:
        return 0, {fingerprint(f) for f in findings}, []
    new = [f for f in findings if fingerprint(f) not in accepted]
    return (1 if new else 0), accepted, new


_MARKDOWN_ESCAPES = str.maketrans({c: f"&#{ord(c)};" for c in "@`*_~[]|\\#!"})


_TEXT_LIMIT = 300


def _code(text: str) -> str:
    if len(text) > _TEXT_LIMIT:
        text = text[:_TEXT_LIMIT] + "\u2026"
    return "<code>" + html.escape(text, quote=False).translate(_MARKDOWN_ESCAPES) + "</code>"


COMMENT_LIMIT = 60000
MAX_ACCEPTED = 3000


def render_comment(
    findings: list[Finding],
    new: list[Finding],
    accepted_by: tuple[str, str] | None,
    accepted: set[str] | None,
    docs_url: str,
    label: bool,
    limit: int | None = 50,
) -> str:
    stored = accepted if accepted is not None and len(accepted) <= MAX_ACCEPTED else None
    marker = f"{MARKER} -->" if stored is None else f"{MARKER} accepted={','.join(sorted(stored))} -->"
    lines = [marker, "### Attribution check", ""]
    budget = None if limit is None else COMMENT_LIMIT - 2000
    if not findings:
        lines.append("Clean.")
    elif accepted is None:
        lines.append(f"{len(findings)} finding(s), not accepted.")
    else:
        status = f"{len(findings)} finding(s), accepted"
        if accepted_by:
            status += f" by {_code(accepted_by[0])} on {accepted_by[1]}"
        status += "."
        if new:
            status += f" {len(new)} new since acceptance."
        lines.append(status)
    new_prints = {fingerprint(f) for f in new}
    for title, section_kinds in _SECTIONS:
        section = [f for f in findings if f.kind in section_kinds]
        if not section:
            continue
        lines += ["", f"#### {title}", ""]
        shown = 0
        for finding in section if limit is None else section[:limit]:
            suffix = " (new)" if fingerprint(finding) in new_prints else ""
            bullet = f"- {_code(finding.where)}: {_code(finding.text)} \u2192 {_ADVICE[finding.kind]}{suffix}"
            if budget is not None and sum(len(line) + 1 for line in lines) + len(bullet) > budget:
                break
            lines.append(bullet)
            shown += 1
        if shown < len(section):
            lines += ["", f"\u2026and {len(section) - shown} more; see the job summary."]
    if findings:
        lines.append("")
        if accepted is None and label:
            lines.append(f"Fix these, or remove and add the `{ACCEPT_LABEL}` label again to accept them on purpose.")
        elif accepted is None:
            lines.append(f"Fix these, or add the `{ACCEPT_LABEL}` label to accept them on purpose.")
        elif new:
            lines.append(f"Fix the new findings, or remove and add the `{ACCEPT_LABEL}` label again to accept them on purpose.")
        if accepted is not None and stored is None:
            lines.append("Too many findings to remember the acceptance here; add the label again after each push.")
        lines.append(f"How to fix or accept: [attribution policy]({docs_url})")
    return "\n".join(lines) + "\n"


def _github_api(method: str, path: str, body: dict | None = None) -> object:
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    url = base + path
    results: list = []
    while url:
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {os.environ.get('GH_TOKEN', '')}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read() or b"null")
                link = response.headers.get("Link", "")
        except urllib.error.HTTPError as exc:
            raise ApiError(exc.code, exc.reason) from exc
        if method != "GET" or not isinstance(data, list):
            return data
        results += data
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = match.group(1) if match else ""
    return results


_AUTOMATION_LOGINS = frozenset({"dependabot[bot]", "renovate[bot]", "github-actions[bot]"})


def _collect(base: str, head: str, title: str, body: str, author: str) -> list[Finding]:
    findings = [f for commit in git_commits(f"{base}..{head}") for f in check_commit(commit)]
    findings += [f for path, lineno, line in git_added_lines(base, head) for f in check_added_line(path, lineno, line)]
    if author not in _AUTOMATION_LOGINS:
        findings += check_text(title, "PR title") + check_text(body, "PR body")
    unique: dict[str, Finding] = {}
    for finding in findings:
        unique.setdefault(fingerprint(finding), finding)
    return list(unique.values())


def _bot_comments(api, issue: str) -> list[dict]:
    comments = [
        c
        for c in api("GET", f"{issue}/comments?per_page=100")
        if (c.get("user") or {}).get("login") == COMMENT_AUTHOR and MARKER in (c.get("body") or "")
    ]
    return sorted(comments, key=lambda c: c.get("id", 0))


def _stored(comments: list[dict], since: str) -> set[str] | None:
    sets = [
        parsed
        for parsed in (parse_marker(c.get("body") or "") for c in comments if (c.get("updated_at") or "") >= since)
        if parsed is not None
    ]
    return set().union(*sets) if sets else None


def run_pr(api=None) -> int:
    api = api or _github_api
    env = os.environ
    repository, number = env.get("GITHUB_REPOSITORY", ""), env.get("PR_NUMBER", "")
    base, head = env.get("BASE_SHA", ""), env.get("HEAD_SHA", "")
    if not (repository and number and base and head):
        print("::error::GITHUB_REPOSITORY, PR_NUMBER, BASE_SHA and HEAD_SHA must be set")
        return 2
    issue = f"/repos/{repository}/issues/{number}"
    try:
        base = resolve_base(env.get("BASE_REF", ""), base)
        findings = _collect(base, head, env.get("PR_TITLE", ""), env.get("PR_BODY", ""), env.get("PR_AUTHOR", ""))
        labels = {item["name"] for item in api("GET", f"{issue}/labels?per_page=100")}
        comments = _bot_comments(api, issue)
        label = ACCEPT_LABEL in labels
        accepted_by = None
        labeled_at = ""
        if label:
            events = [
                e
                for e in api("GET", f"{issue}/events?per_page=100")
                if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == ACCEPT_LABEL
            ]
            if events:
                labeled_at = events[-1].get("created_at") or ""
                accepted_by = ((events[-1].get("actor") or {}).get("login", "unknown"), labeled_at[:10])
    except (ApiError, subprocess.CalledProcessError, RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"::error::attribution check could not read the pull request: {exc}")
        return 2

    labeled_now = env.get("EVENT_ACTION") == "labeled" and env.get("EVENT_LABEL") == ACCEPT_LABEL
    status, accepted, new = evaluate(findings, label, _stored(comments, labeled_at), labeled_now)
    try:
        comments = _bot_comments(api, issue)
    except (ApiError, OSError, ValueError, KeyError, TypeError):
        pass
    fresh = _stored(comments, labeled_at)
    if label and fresh is not None:
        status, accepted, new = evaluate(findings, label, fresh | (accepted or set()), False)
    docs_url = env.get("DOCS_URL", DOCS_URL)
    body = render_comment(findings, new, accepted_by, accepted, docs_url, label)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(render_comment(findings, new, accepted_by, accepted, docs_url, label, limit=None))
    try:
        if comments:
            api("PATCH", f"/repos/{repository}/issues/comments/{comments[0]['id']}", {"body": body})
            for duplicate in comments[1:]:
                api("DELETE", f"/repos/{repository}/issues/comments/{duplicate['id']}")
        elif findings:
            api("POST", f"{issue}/comments", {"body": body})
    except (ApiError, OSError, ValueError) as exc:
        print(f"::warning::attribution comment not written ({exc}); see the job summary")
    if status:
        print(f"::error::{len(new) if label else len(findings)} attribution finding(s) not accepted")
    elif findings:
        print(f"::notice::{len(findings)} attribution finding(s) accepted with {ACCEPT_LABEL}")
    return status


def _self_test() -> int:
    failures: list[str] = []

    def check(label: str, got: object, want: object) -> None:
        if got != want:
            failures.append(f"{label}: got {got!r}, want {want!r}")

    def j(*parts: str) -> str:
        return "".join(parts)

    def kinds(findings: list[Finding]) -> list[str]:
        return sorted(f.kind for f in findings)

    me = "Sébastien Taylor <sebastien@au-zone.com>"
    signoff = j("Signed-off-by: ", me)

    trailer_cases = [
        (j("Co-authored-by: Cla", "ude <noreply@anthr", "opic.com>"), True, ["ai-trailer"]),
        (j("Co-authored-by: Cop", "ilot <223556219+Cop", "ilot@users.noreply.github.com>"), True, ["ai-trailer"]),
        (
            j("Co-authored-by: Cop", "ilot Autofix powered by AI <175728472+Cop", "ilot@users.noreply.github.com>"),
            True,
            ["ai-trailer"],
        ),
        (j("Co-authored-by: Co", "dex <noreply@open", "ai.com>"), True, ["ai-trailer"]),
        (j("Co-authored-by: Cur", "sor Agent <cur", "soragent@cur", "sor.com>"), True, ["ai-trailer"]),
        (j("Co-authored-by: Jane (ai", "der) <jane@au-zone.com>"), True, ["ai-trailer"]),
        (
            j("Co-authored-by: google-labs-ju", "les[bot] <1+google-labs-ju", "les[bot]@users.noreply.github.com>"),
            True,
            ["ai-trailer"],
        ),
        (j("Assisted-by: Cla", "ude:cla", "ude-opus-4"), True, ["ai-trailer"]),
        (j("Generated-by: GitHub Cop", "ilot"), True, ["ai-trailer"]),
        (j("Made-with: Cur", "sor"), True, ["ai-trailer"]),
        (j("Signed-off-by: Cla", "ude <noreply@anthr", "opic.com>"), True, ["ai-trailer"]),
        (j("Co-authored-by: Wind", "surf <x@code", "ium.com>"), False, ["ai-trailer"]),
        (j("\U0001f916 Gene", "rated with [Cla", "ude Code](https://cla", "ude.com/cla", "ude-code)"), True, ["ai-footer"]),
        (j("https://cla", "ude.ai/code/session_abc"), True, ["session-link"]),
        (j("https://chatgpt.com/co", "dex/tasks/task_e_1"), True, ["session-link"]),
        (j("https://cur", "sor.com/agents?id=bc-1"), True, ["session-link"]),
        ("Co-authored-by: Bob Smith <bob@nvidia.com>", False, ["non-au-zone-identity"]),
        (j("Co-authored-by: Cla", "ude Martin <cla", "ude.martin@au-zone.com>"), False, []),
        (j("Co-authored-by: Jean-Cla", "ude Martin <jean@example.org>"), False, ["non-au-zone-identity"]),
        (j("Made-with: Cur", "sorless"), False, []),
        (j("Body text mentioning a Gene", "rated with footer"), False, []),
        (j("made by Cop", "ilot in the previous commit."), False, []),
        (j("Assisted-by: Jean-Cla", "ude Martin <jean@au-zone.com>"), False, []),
        (j("Assisted-by: Cla", "ude Martin <cla", "ude.martin@au-zone.com>"), False, []),
        (j("Gene", "rated with Cla", "ude Code"), True, ["ai-footer"]),
        (j("Made with Cur", "sor"), True, ["ai-footer"]),
        (j("Generated-by: Ama", "zon Q Developer"), True, ["ai-trailer"]),
        (j("**Gene", "rated with Cla", "ude Code**"), True, ["ai-footer"]),
        (j("_Made with Cur", "sor_"), True, ["ai-footer"]),
        (j("*Gene", "rated by [Cop", "ilot](https://github.com/features/cop", "ilot)*"), True, ["ai-footer"]),
        (
            j("Co-authored-by: amazon-q-", "developer[bot] <208079219+amazon-q-", "developer[bot]@users.noreply.github.com>"),
            True,
            ["ai-trailer"],
        ),
        (j("Co-authored-by: Open", "Hands <openhands@all-hands.dev>"), False, ["ai-trailer"]),
    ]
    for line, stripped, want in trailer_cases:
        message = j("PROJ-1: Change\n\n", line, "\n", signoff, "\n")
        check(f"strip {line!r}", strip_message(message) != message, stripped)
        check(f"text {line!r}", kinds(check_text(line, "body")), want)

    check(
        "strip keeps the rest",
        strip_message(j("PROJ-1: Change\n\nBody\n\n", trailer_cases[0][0], "\n", signoff, "\n")),
        j("PROJ-1: Change\n\nBody\n\n", signoff, "\n"),
    )

    vendor_trailer = j("Co-authored-by: Pat\x0bLee <noreply@anthr", "opic.com>")
    check("vertical tab stays in the line", kinds(check_text(vendor_trailer, "body")), ["ai-trailer"])
    footer_line = j("Gene", "rated with Cla", "ude Code")
    for brk in ("\x0b", "\x0c", "\r", "\u2028"):
        check(f"footer after {brk!r}", kinds(check_text(j("Done", brk, footer_line), "body")), ["ai-footer"])
    check("copyright after a form feed", kinds(check_added_line("a.c", 1, j("x\x0cCopy", "right (c) 2019 Example Corp"))), ["third-party-credit"])
    check("copyright after a carriage return", kinds(check_added_line("a.c", 1, j("x\rCopy", "right (c) 2019 Example Corp"))), ["third-party-credit"])
    masked = j("Co-authored-by: Bob <bob@nvidia.com>\x0b", footer_line)
    check("a piece's finding is not hidden by the line's", kinds(check_text(masked, "body")), ["ai-footer", "non-au-zone-identity"])
    masked_added = j("// Copy", "right (c) 2019 Example Corp\x0c", trailer_cases[0][0])
    check("a piece's finding is not hidden in an added line", kinds(check_added_line("a.c", 1, masked_added)), ["ai-trailer", "third-party-credit"])
    tabbed = j("PROJ-1: Change\n\nFine\x0b", trailer_cases[0][0], "\n", signoff, "\n")
    check("strip splits only on newlines", strip_message(tabbed), tabbed)

    def commit(
        message: str,
        author: tuple[str, str] = ("Sébastien Taylor", "sebastien@au-zone.com"),
        committer: tuple[str, str] | None = None,
    ) -> Commit:
        committer = committer or author
        return Commit("abc1234def", author[0], author[1], committer[0], committer[1], message)

    clean = j("PROJ-1: Change\n\n", signoff, "\n")
    check("clean commit", check_commit(commit(clean)), [])
    copilot_address = j("198982749+Cop", "ilot@users.noreply.github.com")
    for name, address in (
        (j("Cop", "ilot"), copilot_address),
        (j("cop", "ilot-swe-agent[bot]"), copilot_address),
        (j("Cur", "sor Agent"), j("cur", "soragent@cur", "sor.com")),
        (j("Jane (ai", "der)"), "jane@au-zone.com"),
    ):
        check(f"ai author {name}", kinds(check_commit(commit(clean, author=(name, address)))), ["ai-author", "signoff-mismatch"])
        check(f"ai committer {name}", kinds(check_commit(commit(clean, committer=(name, address)))), ["ai-author"])
    for name in (j("Cla", "ude"), j("Dev", "in"), j("Ju", "les")):
        colleague = (name, name.lower() + "@au-zone.com")
        signed = j("PROJ-1: Change\n\nSigned-off-by: ", name, " <", colleague[1], ">\n")
        check(f"colleague named {name}", check_commit(commit(signed, author=colleague)), [])
        check(
            f"outside co-author named {name}",
            kinds(check_text(j("Co-authored-by: ", name, " Martin <x@example.org>"), "body")),
            ["non-au-zone-identity"],
        )
    check(
        "personal address",
        kinds(check_commit(commit(j("PROJ-1: Change\n\nSigned-off-by: S <me@staylor.ca>\n"), author=("S", "me@staylor.ca")))),
        ["non-au-zone-identity"],
    )
    check(
        "github squash committer",
        check_commit(commit(clean, committer=("GitHub", "noreply@github.com"))),
        [],
    )
    dependabot = ("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com")
    check(
        "dependabot",
        check_commit(
            commit(
                "Bump x\n\nSigned-off-by: dependabot[bot] <support@github.com>\n",
                author=dependabot,
                committer=("GitHub", "noreply@github.com"),
            )
        ),
        [],
    )
    check(
        "invented au-zone sign-off",
        kinds(check_commit(commit(j(clean, "Signed-off-by: Sebastien Lorquet <slorquet@au-zone.com>\n")))),
        ["signoff-mismatch"],
    )
    check(
        "invented outside sign-off",
        kinds(check_commit(commit(j(clean, "Signed-off-by: Sebastien Mirolo <smirolo@djaodjin.com>\n")))),
        ["non-au-zone-identity", "signoff-mismatch"],
    )
    check(
        "accent and case differences",
        check_commit(
            commit(
                "PROJ-1: Change\n\nSigned-off-by: Sebastien Taylor <sebastien@au-zone.com>\n",
                author=("Sébastien Taylor", "Sebastien@au-zone.com"),
            )
        ),
        [],
    )
    check(
        "ai trailer in a commit",
        kinds(check_commit(commit(j(clean, trailer_cases[0][0], "\n")))),
        ["ai-trailer"],
    )
    check("commit finding names the short sha", [f.where for f in check_commit(commit(j(clean, trailer_cases[0][0], "\n")))], ["abc1234"])

    added_cases = [
        (j("// Gene", "rated by Chat", "GPT"), ["ai-footer"]),
        (j("# Writ", "ten with the help of Cla", "ude"), ["ai-footer"]),
        (j("<!-- crea", "ted using Cop", "ilot -->"), ["ai-footer"]),
        (j("# Copy", "right (c) 2019 Example Corp"), ["third-party-credit"]),
        (j(" * SPDX-FileCopy", "rightText: 2020 Jane Doe"), ["third-party-credit"]),
        (j("// © 2021 Foo Ltd"), ["third-party-credit"]),
        (j("# Copy", "right (c) 2026 Au-Zone Technologies Inc."), []),
        (j("Copy", "right © 2025 Au-Zone Technologies. All Rights Reserved."), []),
        ("The copyright holder must be recorded in NOTICE.", []),
        ("generated by protoc", []),
        (j("// Gene", "rated by GitHub Cop", "ilot"), ["ai-footer"]),
        (j("See https://chatgpt.com/co", "dex/tasks/task_e_1 for the run."), ["session-link"]),
        (j("Co-authored-by: Cop", "ilot <223556219+Cop", "ilot@users.noreply.github.com>"), ["ai-trailer"]),
        (j("# Co-authored-by: Cla", "ude <noreply@anthr", "opic.com>"), ["ai-trailer"]),
        ("Co-authored-by: Ana Lee <ana@au-zone.com>", []),
        (j("/* Co-authored-by: Cla", "ude <noreply@anthr", "opic.com> */"), ["ai-trailer"]),
        (j("// Bui", "lt with Cur", "sor"), ["ai-footer"]),
        (j("# Gene", "rated by Ama", "zon Q Developer"), ["ai-footer"]),
        (j("<!-- Co-authored-by: Cop", "ilot <223556219+Cop", "ilot@users.noreply.github.com> -->"), ["ai-trailer"]),
        (j("copy", "right notice that is included in or attached to the work"), []),
        (j("## Copy", "right"), []),
        (j("Copy", "right and licensing are covered in LICENSE."), []),
        (j("copy", 'right = f"{year} Au-Zone"'), []),
        (j("Copy", "right 2015 Google LLC"), ["third-party-credit"]),
        (j("Copy", "right (C) Example Inc."), ["third-party-credit"]),
    ]
    for line, want in added_cases:
        check(f"added {line!r}", kinds(check_added_line("src/a.c", 3, line)), want)
    check("added line location", [f.where for f in check_added_line("src/a.c", 3, added_cases[0][0])], ["src/a.c:3"])

    first = Finding("ai-trailer", "abc1234", "x")
    check("fingerprint length", len(fingerprint(first)), 12)
    check("fingerprint stable", fingerprint(first), fingerprint(Finding("ai-trailer", "abc1234", "x")))
    check("fingerprint differs", fingerprint(first) == fingerprint(Finding("ai-trailer", "abc1235", "x")), False)

    accepted_fp = {fingerprint(first)}
    second = Finding("non-au-zone-identity", "abc1234", "author x <x@example.org>")
    check("evaluate clean", evaluate([], False, None, False), (0, None, []))
    check("evaluate clean with label", evaluate([], True, {"x"}, False), (0, None, []))
    check("evaluate unaccepted", evaluate([first], False, accepted_fp, False), (1, None, [first]))
    check("evaluate label accepts", evaluate([first], True, None, True), (0, accepted_fp, []))
    check("evaluate stale label", evaluate([first], True, None, False), (1, None, [first]))
    check("evaluate accepted", evaluate([first], True, accepted_fp, False), (0, accepted_fp, []))
    check("evaluate new after acceptance", evaluate([first, second], True, accepted_fp, False), (1, accepted_fp, [second]))
    both = {fingerprint(first), fingerprint(second)}
    check("evaluate re-label with stored set", evaluate([first, second], True, accepted_fp, True), (0, both, []))
    check("parse marker absent", parse_marker("hello"), None)
    check("parse marker no acceptance", parse_marker(render_comment([first], [], None, None, "u", False)), None)
    check("parse marker round trip", parse_marker(render_comment([first], [], ("a", "2026-12-04"), accepted_fp, "u", True)), accepted_fp)
    check("parse marker empty", parse_marker("<!-- sps-attribution accepted= -->"), set())
    third = Finding("third-party-credit", "a.c:1", "x")
    body = render_comment([third, second, first], [], None, None, "https://docs", False)
    check(
        "sections in order",
        [line for line in body.splitlines() if line.startswith("#### ")],
        ["#### AI attribution", "#### Au-Zone identity", "#### Third-party attribution"],
    )
    check("empty sections omitted", "#### Third-party" in render_comment([first], [], None, None, "u", False), False)
    check("stale label advice", "remove and add the" in render_comment([first], [], None, None, "u", True), True)
    check("status not accepted", "3 finding(s), not accepted." in body, True)
    check("clean status", "Clean." in render_comment([], [], None, None, "u", False), True)
    check("docs link", "https://docs" in body, True)
    many = [Finding("third-party-credit", f"v/{n}.c:1", f"x{n}") for n in range(120)]
    capped = render_comment(many, [], None, {fingerprint(f) for f in many}, "u", True)
    check("comment capped", capped.count("\n- "), 50)
    check("comment notes the rest", "and 70 more" in capped, True)
    check("marker keeps every fingerprint", len(parse_marker(capped) or set()), 120)
    huge = [Finding("third-party-credit", f"v/{n}.c:1", j("// Copy", "right 2019 ", "x" * 3000, str(n))) for n in range(60)]
    big = render_comment(huge, [], None, {fingerprint(f) for f in huge}, "u", True)
    check("comment within the size limit", len(big) <= COMMENT_LIMIT, True)
    check("long finding text shortened", "x" * 3000 in big, False)
    flood = [Finding("third-party-credit", f"v/{n}.c:1", f"x{n}") for n in range(MAX_ACCEPTED + 1)]
    flooded = render_comment(flood, [], None, {fingerprint(f) for f in flood}, "u", True)
    check("oversized acceptance not stored", parse_marker(flooded), None)
    check("oversized acceptance explained", "add the label again after each push" in flooded, True)
    check("oversized comment within the limit", len(flooded) <= COMMENT_LIMIT, True)
    check("summary uncapped", render_comment(many, [], None, None, "u", False, limit=None).count("\n- "), 120)
    hostile = render_comment([Finding("ai-footer", "PR body", "a `` **bold** @someone ``")], [], None, None, "u", False)
    check("no mention in comment", "@someone" in hostile, False)
    check("no bold in comment", "**bold**" in hostile, False)
    check("apostrophe escaped once", _code("it's"), "<code>it's</code>")
    check("no mention of the labeller", "@" in render_comment([first], [], ("sebastien", "2026-12-04"), accepted_fp, "u", True), False)

    with tempfile.TemporaryDirectory() as repo:

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Sébastien Taylor")
        git("config", "user.email", "sebastien@au-zone.com")
        git("config", "commit.gpgsign", "false")
        git("config", "diff.noprefix", "true")
        git("config", "log.showSignature", "true")
        with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as handle:
            handle.write("readme\n")
        git("add", "README.md")
        git("commit", "-q", "-m", "PROJ-1: Start")
        base = git("rev-parse", "HEAD").strip()
        git("update-ref", "refs/remotes/origin/main", base)
        with open(os.path.join(repo, "vendor.c"), "w", encoding="utf-8") as handle:
            handle.write(j("/* Copy", "right (c) 2019 Example Corp */\nint x;\n++ y\n"))
        git("add", "vendor.c")
        ai = trailer_cases[0][0]
        git(
            "commit",
            "-q",
            "-m",
            j("PROJ-1: Add vendor code\n\n", ai, "\nCo-authored-by: Ana Lee <ana@au-zone.com>\n", signoff),
        )

        commits = git_commits(f"{base}..HEAD", cwd=repo)
        check("git_commits count", len(commits), 1)
        commits = commits or [Commit("", "", "", "", "", "")]
        check("git_commits author", (commits[0].author_name, commits[0].author_email), ("Sébastien Taylor", "sebastien@au-zone.com"))
        check("git_commits finding", kinds(check_commit(commits[0])), ["ai-trailer"])

        added = git_added_lines(base, "HEAD", cwd=repo)
        check(
            "git_added_lines",
            added,
            [("vendor.c", 1, j("/* Copy", "right (c) 2019 Example Corp */")), ("vendor.c", 2, "int x;"), ("vendor.c", 3, "++ y")],
        )
        check("resolve_base prefers the base branch", resolve_base("main", "0" * 40, cwd=repo), "origin/main")
        check("resolve_base falls back to the sha", resolve_base("missing", "0" * 40, cwd=repo), "0" * 40)
        found = [f for path, lineno, line in added for f in check_added_line(path, lineno, line)]
        for odd in ('vendor"q.c', "tab\tname.c"):
            with open(os.path.join(repo, odd), "w", encoding="utf-8") as handle:
                handle.write(j("// Copy", "right 2019 Example Corp\n"))
        git("add", "-A", ".")
        git("commit", "-q", "-m", j("PROJ-1: Odd names\n\nControl \x1f and \x1e characters\n\n", ai, "\n", signoff))
        odd_added = git_added_lines(base, "HEAD", cwd=repo)
        check("quoted file names kept", sorted(p for p, _, _ in odd_added if p != "vendor.c"), ["tab\tname.c", 'vendor"q.c'])
        odd_commits = git_commits("HEAD~1..HEAD", cwd=repo)
        check("control characters keep the commit", len(odd_commits), 1)
        check("control characters keep later trailers", kinds(check_commit(odd_commits[0])) if odd_commits else [], ["ai-trailer"])
        git("reset", "-q", "--hard", "HEAD~1")
        with open(os.path.join(repo, "page.c"), "w", encoding="utf-8", newline="") as handle:
            handle.write("a\x0cb\r\nc\rd\ne\n")
        git("add", "page.c")
        git("commit", "-q", "-m", j("PROJ-1: Page break\n\nLine\rmore\n\n", signoff))
        check(
            "added lines split only on newlines",
            git_added_lines("HEAD~1", "HEAD", cwd=repo),
            [("page.c", 1, "a\x0cb"), ("page.c", 2, "c\rd"), ("page.c", 3, "e")],
        )
        page_commits = git_commits("HEAD~1..HEAD", cwd=repo)
        check("commit keeps a carriage return", "Line\rmore" in (page_commits[0].message if page_commits else ""), True)
        git("reset", "-q", "--hard", "HEAD~1")
        check("added finding", [(f.kind, f.where) for f in found], [("third-party-credit", "vendor.c:1")])

        message_path = os.path.join(repo, "MSG")
        footer = j("\U0001f916 Gene", "rated with [Cla", "ude Code](https://cla", "ude.com/cla", "ude-code)")
        with open(message_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(j("PROJ-1: Change\r\n\r\nBody\r\n\r\n", footer, "\r\n", signoff, "\r\n"))
        cwd = os.getcwd()
        os.chdir(repo)
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                status = run_hook(message_path)
            check("hook status", status, 0)
            check("hook quiet for au-zone author", err.getvalue(), "")
            with open(message_path, encoding="utf-8", newline="") as handle:
                check("hook strips and keeps CRLF", handle.read(), j("PROJ-1: Change\r\n\r\nBody\r\n\r\n", signoff, "\r\n"))
            git("config", "user.email", "me@example.org")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                run_hook(message_path)
            check("hook warns for outside author", "me@example.org" in err.getvalue(), True)
            git("config", "user.email", "sebastien@au-zone.com")

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main(["history", "HEAD"])
            check("history status", status, 0)
            check("history output", out.getvalue().splitlines(), [f"ai-trailer\t{commits[0].sha[:7]}\t{ai}"])

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = main(["local", "--base", base])
            check("local status", status, 1)
            check("local finding kinds", sorted(line.split("\t")[0] for line in out.getvalue().splitlines()), ["ai-trailer", "third-party-credit"])

            out = io.StringIO()
            stdin = sys.stdin
            sys.stdin = io.StringIO(j("Summary\n\n", footer, "\n"))
            try:
                with contextlib.redirect_stdout(out):
                    status = main(["text", "pr-body"])
            finally:
                sys.stdin = stdin
            check("text status", status, 1)
            check("text output", out.getvalue(), f"ai-footer\tpr-body\t{footer}\n")
            with contextlib.redirect_stderr(io.StringIO()):
                check("usage error", main(["nonsense"]), 2)

            summary_path = os.path.join(repo, "SUMMARY")
            head = git("rev-parse", "HEAD").strip()

            def pr_run(
                api_responses: dict,
                pr_body: str = "Summary",
                event: str = "synchronize",
                event_label: str = "",
                pr_author: str = "sebastien",
                base_sha: str = "",
            ) -> tuple[int, list]:
                calls: list = []

                def api(method: str, path: str, body: dict | None = None) -> object:
                    calls.append((method, path, body))
                    key = (method, path.split("?")[0])
                    response = api_responses.get(key, [])
                    if callable(response):
                        response = response()
                    if isinstance(response, Exception):
                        raise response
                    return response

                env = {
                    "GITHUB_REPOSITORY": "o/r",
                    "PR_NUMBER": "7",
                    "BASE_SHA": base_sha or base,
                    "BASE_REF": "main",
                    "PR_AUTHOR": pr_author,
                    "HEAD_SHA": head,
                    "PR_TITLE": "PROJ-1: Add vendor code",
                    "PR_BODY": pr_body,
                    "GITHUB_STEP_SUMMARY": summary_path,
                    "EVENT_ACTION": event,
                    "EVENT_LABEL": event_label,
                }
                saved = {k: os.environ.get(k) for k in env}
                os.environ.update(env)
                try:
                    with contextlib.redirect_stdout(io.StringIO()):
                        status = run_pr(api)
                finally:
                    for k, v in saved.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
                return status, calls

            post = ("POST", "/repos/o/r/issues/7/comments")
            status, calls = pr_run({post: ApiError(403, "forbidden")})
            check("fork pr status", status, 1)
            stale = "0" * 40
            status, calls = pr_run({post: ApiError(403, "forbidden")}, base_sha=stale)
            check("stale base sha uses the base branch", status, 1)
            status, calls = pr_run({}, pr_body=j("Summary\n\n", footer), pr_author="dependabot[bot]")
            bodies = [c[2]["body"] for c in calls if c[0] == "POST"]
            check("bot pr body not checked", any("PR body" in b for b in bodies), False)
            status, calls = pr_run({("GET", "/repos/o/r/issues/7/labels"): OSError("unreachable")})
            check("network error on read", status, 2)
            if os.path.exists(summary_path):
                os.remove(summary_path)
            status, calls = pr_run({post: TimeoutError("timed out")})
            check("network error on write keeps the status", status, 1)
            check("summary written before the comment", os.path.exists(summary_path), True)
            summary = open(summary_path, encoding="utf-8").read() if os.path.exists(summary_path) else ""
            check("fork pr summary", "### Attribution check" in summary, True)

            labelled = {
                ("GET", "/repos/o/r/issues/7/labels"): [{"name": ACCEPT_LABEL}],
                ("GET", "/repos/o/r/issues/7/events"): [
                    {"event": "labeled", "label": {"name": ACCEPT_LABEL}, "actor": {"login": "sebastien"}, "created_at": "2026-12-04T10:00:00Z"}
                ],
            }
            status, calls = pr_run(labelled)
            check("label on a push without stored acceptance fails", status, 1)
            status, calls = pr_run(labelled, event="labeled", event_label="ci:full")
            check("another label's event does not accept", status, 1)
            status, calls = pr_run(labelled, event="labeled", event_label=ACCEPT_LABEL)
            check("label accepts current findings", status, 0)
            posted = [c[2]["body"] for c in calls if c[0] == "POST"]
            check("accepted comment posted", len(posted), 1)
            posted = posted or [""]
            check("accepted by", "accepted by <code>sebastien</code> on 2026-12-04" in posted[0], True)
            stored = parse_marker(posted[0]) or set()
            check("accepted set stored", len(stored), 2)

            again = dict(labelled)
            again[("GET", "/repos/o/r/issues/7/comments")] = [
                {"id": 11, "body": posted[0], "user": {"login": "github-actions[bot]"}, "updated_at": "2026-12-04T10:05:00Z"}
            ]
            status, calls = pr_run(again, pr_body=j("Summary\n\n", footer))
            check("new finding after acceptance fails", status, 1)
            patched = [c for c in calls if c[0] == "PATCH"]
            check("comment patched in place", [c[1] for c in patched], ["/repos/o/r/issues/comments/11"])
            check("new finding marked", "(new)" in (patched[0][2]["body"] if patched else ""), True)
            check("re-accept advice", "remove and add the" in (patched[0][2]["body"] if patched else ""), True)
            forged = dict(labelled)
            forged[("GET", "/repos/o/r/issues/7/comments")] = [
                {"id": 12, "body": posted[0], "user": {"login": "mallory"}, "updated_at": "2026-12-04T10:05:00Z"}
            ]
            status, calls = pr_run(forged)
            check("marker from another user ignored", status, 1)
            unsaved = dict(labelled)
            unsaved[post] = ApiError(403, "forbidden")
            status, calls = pr_run(unsaved, event="labeled", event_label=ACCEPT_LABEL)
            check("fork label accepts on the label event", status, 0)
            status, calls = pr_run(unsaved)
            check("fork push after acceptance fails", status, 1)
            bot = {"login": "github-actions[bot]"}
            unaccepted = render_comment([], [], None, None, "u", True)
            dupes = dict(labelled)
            after = "2026-12-04T10:05:00Z"
            dupes[("GET", "/repos/o/r/issues/7/comments")] = [
                {"id": 21, "body": unaccepted, "user": bot, "updated_at": after},
                {"id": 22, "body": posted[0], "user": bot, "updated_at": after},
            ]
            status, calls = pr_run(dupes)
            check("duplicate comments merge acceptance", status, 0)
            check("duplicate comment deleted", [c[1] for c in calls if c[0] == "DELETE"], ["/repos/o/r/issues/comments/22"])
            check("oldest comment kept", [c[1] for c in calls if c[0] == "PATCH"], ["/repos/o/r/issues/comments/21"])
            reads = iter(
                [
                    [{"id": 31, "body": unaccepted, "user": bot, "updated_at": after}],
                    [{"id": 31, "body": posted[0], "user": bot, "updated_at": after}],
                ]
            )
            racing = dict(labelled)
            racing[("GET", "/repos/o/r/issues/7/comments")] = lambda: next(reads)
            status, calls = pr_run(racing)
            check("acceptance written by a parallel run kept", status, 0)
            kept = [c[2]["body"] for c in calls if c[0] == "PATCH"]
            check("parallel acceptance not overwritten", parse_marker(kept[0] if kept else "") == stored, True)
            stale = dict(labelled)
            stale[("GET", "/repos/o/r/issues/7/comments")] = [
                {"id": 41, "body": posted[0], "user": bot, "updated_at": "2026-12-04T09:00:00Z"}
            ]
            status, calls = pr_run(stale)
            check("acceptance stored before the latest label ignored", status, 1)
            check("acceptance kept", parse_marker(patched[0][2]["body"] if patched else "") == stored, True)

        finally:
            os.chdir(cwd)

    for failure in failures:
        print(f"  {failure}", file=sys.stderr)
    print(f"check_attribution self-test: {len(failures)} failure(s)", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    if os.path.basename(sys.argv[0]) == "commit-msg":
        sys.exit(run_hook(sys.argv[1]) if len(sys.argv) == 2 else 2)
    if "--self-test" in sys.argv:
        sys.exit(_self_test())
    sys.exit(main(sys.argv[1:]))
