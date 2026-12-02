#!/usr/bin/env python3
r"""The target repository's written contribution rules (Issue #2537).

A delivery followed only the target repository's `AGENTS.md`: the implementer
prompt never read `CONTRIBUTING`, an AI policy or the PR template, so the
rules the project states in writing were applied by hand afterwards — and
some were missed on upstream PRs (a commit that broke the repository's
commit-message format, a leaked fork `Fixes #1`, a PR body still carrying the
template's placeholder comments). This module is the ONE reader of those
files, and the one place that turns them into what the delivery applies:

- `read` — the files at the delivery's base commit: `CONTRIBUTING`
  (root, `.github/` or `docs/`), the AI policy (`AI_POLICY.md` or the AI
  section of `CONTRIBUTING`) and a PR template. Each is text, bounded by the
  existing context-file cap (`repo_config.MAX_REPO_CONTEXT_BYTES`), and a
  repository with none of them reads as an empty `Policy` — the pre-#2537
  behaviour, byte for byte.
- `session_section` — the block the implementer prompt carries: the commit
  format, whether the change must be a single commit, the sign-off rule (a
  PERSON signs off; Orbi never adds a `Signed-off-by` trailer), the AI
  disclosure the policy asks for (the trailer it names, or the AI-usage
  disclosure it requires), the `Co-authored-by` ban, and the repository
  every commit reference must point at. It also performs the one
  stop: an AI policy that forbids AI-generated contributions raises
  `Forbidden` BEFORE a Pi process starts, and the terminal blocked comment's
  Reason quotes the policy's own sentence.
- `pr_body` — the Runner-owned PR body addition: the DCO notice (the delivery
  says a person must add `Signed-off-by`), the AI-usage disclosure when the
  policy requires one, and the template's sections with its placeholder
  comments, empty checklist and unnumbered `Fixes #` removed.

The rules are read from the target repository's own files, so the text quotes
their English wording and is not localized (`orbi.language` is at its size
ceiling; a renderer of someone else's rules is the wrong place for a catalog).
Detection is deliberately narrow: a rule is applied only when the file states
it in the documented form, and a repository that words it differently keeps
today's behaviour instead of getting a guessed rule. A prohibition on
something other than the contribution — comments, discussions, attribution —
is never read as a ban on contributions, because the policies that state one
(brig, Ghostty, pip) welcome AI-assisted work.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from orbi.repo_config import MAX_REPO_CONTEXT_BYTES

# The documented locations, most specific first.
CONTRIBUTING_PATHS = (
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    ".github/CONTRIBUTING.rst",
    "docs/CONTRIBUTING.rst",
    "CONTRIBUTING",
)
AI_POLICY_PATHS = (
    "AI_POLICY.md",
    ".github/AI_POLICY.md",
    "docs/AI_POLICY.md",
)
PR_TEMPLATE_PATHS = (
    ".github/pull_request_template.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "PULL_REQUEST_TEMPLATE.md",
    "docs/pull_request_template.md",
)

# The commit-message rules a CONTRIBUTING file states in writing.
CONVENTIONAL_COMMITS = re.compile(r"conventional commits?", re.IGNORECASE)
SIGN_OFF = re.compile(
    r"signed-off-by|sign(?:ed)?[- ]off|\bDCO\b|developer certificate of origin",
    re.IGNORECASE,
)
SINGLE_COMMIT = re.compile(
    r"\bsingle commit\b|\bone commit\b|squash(?:ed)? into (?:a |one )",
    re.IGNORECASE,
)

# The AI-policy vocabulary. An AI sentence is a rule only when it also states
# a prohibition, so a policy that merely allows disclosure is not a ban.
AI_WORD = re.compile(
    r"\bAI\b|AI-assisted|\bLLMs?\b|artificial intelligence|"
    r"large language models?|generative",
    re.IGNORECASE,
)
# A ban on the CONTRIBUTION: the sentence names what is submitted AND its
# rejection. A rule about comments, discussions or attribution is not a ban
# on contributions — brig ("Do not use AI to generate high-volume or
# non-responsive discussion") and Ghostty ("don't use AI, and we'll help
# you") state several while welcoming AI-assisted work, and reading one as
# a ban stops every delivery to those repositories.
CONTRIBUTION = re.compile(
    r"contribut\w+|\bpull[- ]requests?\b|\bPRs?\b|\bpatches?\b|"
    r"\bpatch sets?\b|\bcommits?\b|\bcode\b",
    re.IGNORECASE,
)
REJECTED = re.compile(
    r"(?:\bnot|cannot|can't|won't|never|may not|must not|should not|"
    r"do not|don't)\s+(?:be\s+)?"
    r"(?:accept\w*|allow\w*|permit\w*|welcome|merg\w*)|"
    r"will be (?:rejected|closed|refused)|(?:are|is) rejected|"
    r"forbidden|prohibited|not welcome",
    re.IGNORECASE,
)
COAUTHORED_BY = re.compile(r"co-authored-by|co-author", re.IGNORECASE)
# The negative form of an attribution rule ("No LLM bots in
# `Co-authored-by:`s", "an LLM listed as co-author can't be merged"): pip
# states its ban this way, and an attribution rule is never a ban on the
# contribution itself.
NEGATIVE = re.compile(
    r"\bno\b|\bnot\b|\bnever\b|n't\b|\bforbidden\b|\bprohibited\b|"
    r"\bbanned\b|\bremove\b",
    re.IGNORECASE,
)
# A policy that requires the AI use to be DISCLOSED (Ghostty, pyinfra: "All
# AI usage in any form must be disclosed") — unless the same sentence says
# the disclosure is optional (brig: "You do not need to disclose ...").
DISCLOSURE = re.compile(
    r"\bdisclos\w+|\bstate\b|\bmention\b|\bdeclare\b",
    re.IGNORECASE,
)
OPTIONAL = re.compile(
    r"\bnot (?:need|required|necessary)\b|\bno need\b|\bneed not\b|"
    r"\bnot mandatory\b|\boptional\b",
    re.IGNORECASE,
)
# The AI-disclosure trailers a project can ask for, in precedence order.
AI_TRAILERS = ("Assisted-by", "Generated-by", "Co-developed-by")

HEADING = re.compile(r"^(?P<level>#{1,6})\s+(?P<title>.+?)\s*$")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
# A template's placeholder text: HTML comments, unchecked checklist items
# and a closing keyword with no number (the Runner writes the real one).
TEMPLATE_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
TEMPLATE_CHECKLIST = re.compile(r"^\s*[-*]\s*\[ \].*$", re.MULTILINE)
TEMPLATE_EMPTY_FIXES = re.compile(
    r"^\s*(?:fixes|closes|resolves)\s*#?\s*$", re.IGNORECASE | re.MULTILINE,
)


class Forbidden(RuntimeError):
    """The AI policy forbids AI-generated contributions: a person decides."""


@dataclass(frozen=True)
class Policy:
    """One repository's written rules, read by `read` only."""

    sources: tuple[str, ...] = ()
    conventional_commits: bool = False
    single_commit: bool = False
    requires_signoff: bool = False
    ai_policy_source: str | None = None
    ai_trailer: str | None = None
    requires_disclosure: bool = False
    forbids_ai_coauthor: bool = False
    forbidden: str | None = None
    pr_template: str = ""


def _read_first(directory: Path, names: tuple[str, ...]) -> tuple[str, str | None]:
    """The first existing file of `names`, bounded by the context-file cap."""
    for name in names:
        path = directory / name
        if not path.is_file():
            continue
        data = path.read_bytes()[:MAX_REPO_CONTEXT_BYTES]
        return data.decode("utf-8", errors="replace"), name
    return "", None


def _slug(heading: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")


def _ai_section(text: str, source: str | None) -> tuple[str, str | None]:
    """The AI section of `CONTRIBUTING`: a heading naming AI to the next
    heading of the same or a higher level.

    A policy written as sub-sections ("## AI tools" / "### Disclosure") keeps
    them: stopping at the first nested heading would silently drop a rule the
    project states.
    """
    if source is None:
        return "", None
    title: str | None = None
    level = 0
    body: list[str] = []
    for line in text.splitlines():
        heading = HEADING.match(line)
        if heading is not None:
            depth = len(heading.group("level"))
            if title is not None and depth <= level:
                break
            if title is None and AI_WORD.search(heading.group("title")):
                title, level = heading.group("title"), depth
            continue
        if title is not None:
            body.append(line)
    if title is None:
        return "", None
    return "\n".join(body).strip(), f"{source}#{_slug(title)}"


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in SENTENCE.split(text) if part.strip()]


def _ai_rules(text: str) -> tuple[str | None, bool, bool, str | None]:
    """`(trailer, requires disclosure, Co-authored-by ban, ban sentence)`."""
    trailer = next(
        (name for name in AI_TRAILERS
         if re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE)),
        None,
    )
    disclosure = False
    forbids_coauthor = False
    forbidden: str | None = None
    for sentence in _sentences(text):
        if not AI_WORD.search(sentence):
            continue
        if COAUTHORED_BY.search(sentence):
            # An attribution rule, never a ban on the contribution itself.
            if NEGATIVE.search(sentence):
                forbids_coauthor = True
            continue
        if CONTRIBUTION.search(sentence) and REJECTED.search(sentence):
            if forbidden is None:
                forbidden = sentence
            continue
        if DISCLOSURE.search(sentence) and trailer is None:
            if not OPTIONAL.search(sentence):
                disclosure = True
    return trailer, disclosure, forbids_coauthor, forbidden


def _without_placeholders(template: str) -> str:
    """A PR template with its placeholder text removed (Issue #2537)."""
    text = TEMPLATE_COMMENT.sub("", template)
    text = TEMPLATE_CHECKLIST.sub("", text)
    text = TEMPLATE_EMPTY_FIXES.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def read(directory: Path) -> Policy:
    """Read one repository's written contribution rules from `directory`."""
    root = Path(directory)
    contributing, contributing_path = _read_first(root, CONTRIBUTING_PATHS)
    ai_text, ai_source = _read_first(root, AI_POLICY_PATHS)
    if ai_source is None:
        ai_text, ai_source = _ai_section(contributing, contributing_path)
    template, template_path = _read_first(root, PR_TEMPLATE_PATHS)
    trailer, disclosure, forbids_coauthor, forbidden = _ai_rules(ai_text)
    sources = tuple(
        name for name in (contributing_path, ai_source, template_path)
        if name is not None
    )
    return Policy(
        sources=sources,
        conventional_commits=bool(CONVENTIONAL_COMMITS.search(contributing)),
        single_commit=bool(SINGLE_COMMIT.search(contributing)),
        requires_signoff=bool(SIGN_OFF.search(contributing)),
        ai_policy_source=ai_source,
        ai_trailer=trailer,
        requires_disclosure=disclosure,
        forbids_ai_coauthor=forbids_coauthor,
        forbidden=forbidden,
        pr_template=_without_placeholders(template),
    )


def session_section(directory: Path, *, source_repo: str) -> str:
    """The prompt block of `directory`'s rules; raises `Forbidden`.

    The stop happens here, before the caller builds the session, so a policy
    that forbids AI-generated contributions never starts a Pi process.
    """
    policy = read(directory)
    if policy.forbidden is not None:
        raise Forbidden(
            "The target repository's AI policy "
            f"({policy.ai_policy_source}) forbids AI-generated contributions: "
            f'"{policy.forbidden}". Should Orbi deliver this change anyway? '
            "A person must decide; the delivery stopped before any session ran."
        )
    if not policy.sources:
        return ""
    lines = [
        "## The target repository's written contribution rules (Issue #2537)",
        "",
        "Read from the delivery's base commit: "
        + ", ".join(f"`{name}`" for name in policy.sources) + ".",
        "",
    ]
    if policy.conventional_commits:
        lines.append(
            "- The CONTRIBUTING file requires Conventional Commits: every "
            "commit you create must read `<type>(<scope>): <summary>`."
        )
    if policy.single_commit:
        lines.append(
            "- The CONTRIBUTING file asks for a single commit per change: "
            "deliver exactly one commit."
        )
    if policy.requires_signoff:
        lines.append(
            "- The CONTRIBUTING file requires a Developer Certificate of "
            "Origin sign-off. Never add a `Signed-off-by` trailer yourself — "
            "only the person submitting can sign it; say in your final "
            "response that a person must add their own `Signed-off-by` "
            "(`git commit -s --amend`)."
        )
    if policy.ai_trailer is not None:
        lines.append(
            f"- The AI policy asks for an AI-disclosure trailer: end the "
            f"commit message with one `{policy.ai_trailer}: Orbi (AI agent)` "
            "line."
        )
    if policy.requires_disclosure:
        lines.append(
            "- The AI policy requires that AI usage be disclosed: the pull "
            "request body carries that disclosure; say in your final response "
            "that `Orbi` (an AI agent) produced the change."
        )
    if policy.forbids_ai_coauthor:
        lines.append(
            "- The AI policy forbids naming an AI tool in `Co-authored-by`: "
            "never add a `Co-authored-by` trailer."
        )
    lines.append(
        "- Every commit reference must point at the repository the PR is "
        f"opened in (`{source_repo}`); never copy a fork's own `Fixes #N`."
    )
    return "\n".join(lines)


def pr_body(directory: Path) -> str:
    """The Runner-owned PR-body addition of `directory`'s rules (`""` = none)."""
    policy = read(directory)
    parts: list[str] = []
    if policy.requires_signoff:
        parts.append(
            "The repository's CONTRIBUTING requires a Developer Certificate of "
            "Origin sign-off. Orbi adds none: a person must add their own "
            "`Signed-off-by` (`git commit -s --amend`)."
        )
    if policy.requires_disclosure:
        parts.append(
            "AI disclosure: this change was produced with AI assistance "
            "(`Orbi`, an autonomous delivery agent)."
        )
    if policy.pr_template:
        parts.append(policy.pr_template)
    return "" if not parts else "\n" + "\n\n".join(parts) + "\n"
