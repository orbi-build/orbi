"""The target repository's written contribution rules (Issue #2537).

A delivery applies the rules the target repository states in writing, not only
its `AGENTS.md`: its `CONTRIBUTING` file (root, `.github/` or `docs/`), its AI
policy (`AI_POLICY.md` or the AI section of `CONTRIBUTING`) and its PR
template. Each test is one fixture repository and one acceptance criterion of
the Issue:

- Conventional Commits + DCO: the commit format reaches the session and the
  delivery says a person must add `Signed-off-by` — Orbi never adds it;
- `Assisted-by:` asked for: the trailer is named; a `Co-authored-by` ban gets
  no such trailer;
- an AI policy that forbids AI-generated contributions stops the session with
  the policy sentence quoted;
- a PR template's placeholder comments do not reach the PR body;
- a repository without these files is unchanged.
"""

from pathlib import Path

import pytest

from orbi import config as config_domain
from orbi import contribution_policy, pi_session
from orbi.delivery_scene import RunContext


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- unchanged: no written rules --------------------------------------------


def test_repository_without_written_rules_is_unchanged(tmp_path):
    """A repository with none of these files behaves exactly as before:
    no prompt block and no PR-body addition."""
    policy = contribution_policy.read(tmp_path)

    assert policy.sources == ()
    assert contribution_policy.session_section(
        tmp_path, source_repo="owner/repo") == ""
    assert contribution_policy.pr_body(tmp_path) == ""


# --- CONTRIBUTING: Conventional Commits + DCO --------------------------------


def test_conventional_commits_and_dco_reach_the_session(tmp_path):
    """A CONTRIBUTING that requires Conventional Commits and DCO gives a
    session block naming the commit format, and it tells the person — never
    Orbi — to add the sign-off."""
    _write(tmp_path, "CONTRIBUTING.md", (
        "# Contributing\n\n"
        "Use Conventional Commits for every commit.\n\n"
        "Every commit must be signed off: run `git commit -s`.\n"
    ))

    policy = contribution_policy.read(tmp_path)
    section = contribution_policy.session_section(
        tmp_path, source_repo="owner/repo")

    assert policy.sources == ("CONTRIBUTING.md",)
    assert policy.conventional_commits is True
    assert policy.requires_signoff is True
    assert "CONTRIBUTING.md" in section
    assert "Conventional Commits" in section
    assert "<type>(<scope>): <summary>" in section
    assert "Signed-off-by" in section
    assert "a person must add their own `Signed-off-by`" in section
    # Orbi never adds the trailer itself: no trailer-shaped line anywhere.
    assert "Signed-off-by:" not in section


def test_dco_notice_is_the_delivery_text_and_carries_no_trailer(tmp_path):
    """`pr_body` is the delivery's own text (the Runner writes the PR body
    once): it says a person must add the sign-off and adds no trailer."""
    _write(tmp_path, "CONTRIBUTING.md",
           "Every commit must be signed off (`-s`).\n")

    body = contribution_policy.pr_body(tmp_path)

    assert "Developer Certificate of Origin" in body
    assert "a person must add their own `Signed-off-by`" in body
    assert "Signed-off-by:" not in body


def test_single_commit_rule_reaches_the_session(tmp_path):
    _write(tmp_path, "CONTRIBUTING.md",
           "Please squash each change into a single commit.\n")

    assert contribution_policy.read(tmp_path).single_commit is True
    assert "single commit" in contribution_policy.session_section(
        tmp_path, source_repo="owner/repo")


def test_contributing_is_found_under_github_and_docs(tmp_path):
    _write(tmp_path, "docs/CONTRIBUTING.md",
           "Use Conventional Commits.\n")

    policy = contribution_policy.read(tmp_path)

    assert policy.sources == ("docs/CONTRIBUTING.md",)
    assert policy.conventional_commits is True


def test_contributing_rst_is_read(tmp_path):
    """`CONTRIBUTING.rst` is a CONTRIBUTING file too (Django and other
    Python projects): its DCO rule reaches the delivery."""
    _write(tmp_path, "CONTRIBUTING.rst",
           "Sign off every commit (git commit -s).\n")

    policy = contribution_policy.read(tmp_path)

    assert policy.sources == ("CONTRIBUTING.rst",)
    assert policy.requires_signoff is True


# --- AI disclosure ----------------------------------------------------------


def test_ai_policy_assisted_by_trailer_reaches_the_commit(tmp_path):
    """An AI policy that asks for `Assisted-by:` gets that trailer named for
    the commit, and the same policy's `Co-authored-by` ban is honoured."""
    _write(tmp_path, "AI_POLICY.md", (
        "Disclose AI assistance with an `Assisted-by:` trailer.\n\n"
        "Do not add a Co-authored-by trailer for AI tools.\n"
    ))

    policy = contribution_policy.read(tmp_path)
    section = contribution_policy.session_section(
        tmp_path, source_repo="owner/repo")

    assert policy.ai_trailer == "Assisted-by"
    assert policy.forbids_ai_coauthor is True
    assert policy.forbidden is None
    assert "Assisted-by: Orbi (AI agent)" in section
    assert "never add a `Co-authored-by` trailer" in section


def test_coauthored_by_ban_alone_adds_no_trailer(tmp_path):
    """A repository that only forbids AI in `Co-authored-by` gets no AI
    trailer at all — and is not read as forbidding AI contributions."""
    _write(tmp_path, "AI_POLICY.md",
           "AI tools may not be named in a Co-authored-by trailer.\n")

    policy = contribution_policy.read(tmp_path)
    section = contribution_policy.session_section(
        tmp_path, source_repo="owner/repo")

    assert policy.forbids_ai_coauthor is True
    assert policy.ai_trailer is None
    assert policy.forbidden is None
    assert "Co-authored-by:" not in section


def test_real_policy_coauthor_ban_is_detected(tmp_path):
    """pip's own wording ("No LLM bots in `Co-authored-by:`s", "Pull
    requests that have an LLM product listed as co-author can't be merged")
    is a `Co-authored-by` ban — and is NOT a ban on AI contributions, which
    the same policy allows ("you may still submit")."""
    _write(tmp_path, "AI_POLICY.md", (
        "# Generative AI / LLM Policy\n\n"
        "- Every contribution has to be backed by a human who unequivocally "
        "owns the copyright for all changes.\n"
        "  No LLM bots in `Co-authored-by:`s.\n\n"
        "- Pull requests that have an LLM product listed as co-author can't "
        "be merged and will be closed without further discussion.\n\n"
        "  If you used LLM tools during development, you may still submit – "
        "but you must remove any LLM co-author tags.\n"
    ))

    policy = contribution_policy.read(tmp_path)

    assert policy.forbids_ai_coauthor is True
    assert policy.forbidden is None
    section = contribution_policy.session_section(
        tmp_path, source_repo="pypa/pip")
    assert "never add a `Co-authored-by` trailer" in section


def test_an_attribution_rule_that_asks_for_credit_is_no_ban(tmp_path):
    """A policy that ASKS for the AI to be credited in `Co-authored-by` must
    not be read as forbidding it."""
    _write(tmp_path, "AI_POLICY.md",
           "Credit AI tools with a `Co-authored-by:` trailer.\n")

    policy = contribution_policy.read(tmp_path)

    assert policy.forbids_ai_coauthor is False
    assert "Co-authored-by" not in contribution_policy.session_section(
        tmp_path, source_repo="o/r")


def test_a_welcoming_policy_is_never_read_as_forbidding_ai(tmp_path):
    """brig and Ghostty welcome AI-assisted work and state rules about
    discussions and mentoring ("Do not use AI to generate high-volume or
    non-responsive discussion", "then don't use AI, and we'll help you").
    Neither sentence forbids the CONTRIBUTION, so neither stops a
    delivery (the Issue's own upstreams)."""
    _write(tmp_path, "AI_POLICY.md", (
        "# AI policy\n\n"
        "AI-assisted development is welcome in Brig.\n\n"
        "Do not use AI to generate high-volume or non-responsive discussion.\n\n"
        "## Disclosure is not required\n\n"
        "You do not need to disclose that AI helped create a contribution.\n\n"
        "We love to help junior developers learn and grow, but if you're "
        "interested in that then don't use AI, and we'll help you.\n"
    ))

    policy = contribution_policy.read(tmp_path)

    assert policy.forbidden is None
    assert policy.requires_disclosure is False
    section = contribution_policy.session_section(
        tmp_path, source_repo="brig-sh/brig")
    assert section.startswith(
        "## The target repository's written contribution rules")


def test_required_disclosure_reaches_the_session_and_the_pr_body(tmp_path):
    """Ghostty's and pyinfra's policy form — "All AI usage in any form must
    be disclosed" with no trailer named — is applied as the PR-body
    disclosure the Issue names (Issue #2537 acceptance)."""
    _write(tmp_path, "AI_POLICY.md", (
        "# AI Usage Policy\n\n"
        "- **All AI usage in any form must be disclosed.** You must state\n"
        "  the tool you used (e.g. Claude Code, Cursor, Amp) along with\n"
        "  the extent that the work was AI-assisted.\n"
    ))

    policy = contribution_policy.read(tmp_path)
    section = contribution_policy.session_section(
        tmp_path, source_repo="ghostty-org/ghostty")

    assert policy.requires_disclosure is True
    assert policy.forbidden is None
    assert policy.ai_trailer is None
    assert "requires that AI usage be disclosed" in section
    body = contribution_policy.pr_body(tmp_path)
    assert "AI disclosure: this change was produced with AI assistance" in body


def test_a_ban_on_ai_generated_code_is_a_contribution_ban(tmp_path):
    """A project that words the ban as "AI-generated code" forbids the
    contribution just the same."""
    _write(tmp_path, "AI_POLICY.md",
           "AI-generated code is not accepted in this repository.\n")

    assert contribution_policy.read(tmp_path).forbidden == (
        "AI-generated code is not accepted in this repository.")


def test_the_first_forbidding_sentence_is_the_one_quoted(tmp_path):
    """A policy with several bans stops once, quoting the first rule."""
    _write(tmp_path, "AI_POLICY.md", (
        "AI-generated contributions are not accepted.\n"
        "AI-written patches are not allowed.\n"
    ))

    policy = contribution_policy.read(tmp_path)

    assert policy.forbidden == "AI-generated contributions are not accepted."


def test_ai_section_of_contributing_is_the_ai_policy(tmp_path):
    """Without `AI_POLICY.md` the AI section of `CONTRIBUTING` is the policy:
    the rest of the file is not read as AI rules."""
    _write(tmp_path, "CONTRIBUTING.md", (
        "# Contributing\n\n"
        "We welcome AI-assisted contributions; disclose the tool with an "
        "`Assisted-by:` trailer.\n\n"
        "## Use of AI tools\n\n"
        "AI-generated contributions are not accepted.\n\n"
        "## Licence\n\n"
        "AGPL-3.0.\n"
    ))

    policy = contribution_policy.read(tmp_path)

    assert policy.ai_policy_source == "CONTRIBUTING.md#use-of-ai-tools"
    assert policy.forbidden == "AI-generated contributions are not accepted."


# --- forbidden AI contributions: the stop -----------------------------------


def test_ai_section_keeps_its_nested_subsections(tmp_path):
    """A CONTRIBUTING that writes its AI policy as sub-sections
    ("## AI tools" / "### Disclosure") keeps them: a rule under a nested
    heading is not dropped."""
    _write(tmp_path, "CONTRIBUTING.md", (
        "# Contributing\n\n"
        "## AI tools\n\n"
        "### Disclosure\n\n"
        "All AI usage must be disclosed.\n\n"
        "## Licence\n\n"
        "AGPL-3.0.\n"
    ))

    policy = contribution_policy.read(tmp_path)

    assert policy.ai_policy_source == "CONTRIBUTING.md#ai-tools"
    assert policy.requires_disclosure is True


def test_forbidding_policy_quotes_the_sentence_and_stops_the_session(
    tmp_path,
):
    """The one stop: the delivery stops BEFORE a Pi process starts and the
    quote is the policy's own sentence (the terminal comment's Reason)."""
    sentence = "We do not accept AI-generated contributions."
    _write(tmp_path, "AI_POLICY.md", f"# AI policy\n\n{sentence}\n")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("SYSTEM", encoding="utf-8")
    config = config_domain.RunnerConfig(
        prompt=prompt, repo_dir=tmp_path, source_repos=("owner/repo",),
        workspace_root=tmp_path, context_files=(), skills=(), base_branch="main",
        base_sha="abc123def456", run_id="run1",
    )
    issue = {"number": 7, "title": "t", "body": "b"}

    assert contribution_policy.read(tmp_path).forbidden == sentence
    with pytest.raises(contribution_policy.Forbidden) as stopped:
        pi_session.run_pi(
            issue,
            RunContext(run_id="run1", issue=7, branch="orbi/owner-repo-issue-7",
                       worktree=tmp_path, source_repo="owner/repo"),
            config,
        )

    message = str(stopped.value)
    assert sentence in message
    assert "must decide" in message


# --- PR template ------------------------------------------------------------


def test_pr_template_placeholders_do_not_reach_the_pr_body(tmp_path):
    """The template's sections reach the PR body; its placeholder comments,
    empty checklist and unnumbered `Fixes #` do not."""
    _write(tmp_path, ".github/pull_request_template.md", (
        "## Summary\n\n"
        "<!-- Describe your change and link the Issue. -->\n\n"
        "- [ ] I ran the tests\n\n"
        "Fixes #\n"
    ))

    body = contribution_policy.pr_body(tmp_path)

    assert "## Summary" in body
    assert "<!--" not in body
    assert "Describe your change" not in body
    assert "- [ ]" not in body
    assert not body.rstrip().endswith("Fixes #")


# --- prompt wiring ----------------------------------------------------------


def test_implementer_prompt_carries_the_contribution_rules_placeholder():
    """The block reaches every implementer session through the one
    placeholder `run_pi` renders."""
    template = (
        Path(__file__).resolve().parent.parent / "prompts" / "prompt.md"
    ).read_text(encoding="utf-8")

    assert "{{CONTRIBUTION_POLICY}}" in template
    assert "CONTRIBUTING" in template
