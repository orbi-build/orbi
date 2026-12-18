"""Guard the repository development contract.

`AGENTS.md` is the stable contract every local Pi bootstrap run reads before
changing code (see `prompt.md`). These tests fail when the file is missing or
when a required contract item is removed, so the contract cannot silently
drift away from the rules this repo actually runs under.
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT = REPO_ROOT / "AGENTS.md"

REQUIRED_ITEMS = (
    # 1. Read first: the Issue, then the task-relevant files in priority
    #    order (Issue #180: narrowed reads — the old blanket read of
    #    every context file, README, build files and history drove the
    #    pointless compactions of long sessions); README, context files
    #    and history only when the task is actually about them.
    ("read-first", "read the github issue"),
    ("read-first-agents", "agents.md"),
    ("read-first-changed", "plus their callers"),
    ("read-first-tests", "related tests"),
    # The rest is read only when the task is actually about them — the
    # needles must not span the file's line wraps (this test matches the
    # raw text, unlike the whitespace-collapsed prompt contract tests).
    ("read-first-only-when-relevant", "read only when"),
    ("read-first-no-full-scan", "never requires a full"),
    ("read-first-context", "context files"),
    ("read-first-readme", "readme.md"),
    # 2. TDD: test before implementation; assert externals against docs.
    ("tdd", "write a failing test first"),
    ("tdd-docs", "official docs"),
    # 2b. Issue granularity: one runtime outcome per Issue.
    ("issue-granularity", "issue granularity"),
    ("issue-one-outcome", "one runtime outcome"),
    ("issue-pin-root-cause", "root cause is pinned"),
    # 2c. Implement vs review: new review session after the PR.
    ("implement-then-pr", "plan, tdd, tests, commit the delivery"),
    ("review-after-pr", "after the pr exists"),
    ("review-new-jsonl", "new jsonl"),
    ("review-prompt-review", "prompts/prompt_review.md"),
    # 2d. Minimal implementation (KISS/LEAN, Issue #118): the smallest
    #     complete change for the acceptance criteria; no speculative
    #     features, no-benefit abstractions, extra framework layers,
    #     fallback, future-proofing or scope expansion; 如无必要勿增实体
    #     (every new entity maps to an acceptance criterion); the simpler
    #     design (fewer concepts, fewer files) wins.
    ("kiss-section", "minimal implementation (kiss/lean)"),
    ("kiss-smallest", "smallest complete change"),
    ("kiss-acceptance", "acceptance criteria"),
    ("kiss-no-speculative", "speculative feature"),
    ("kiss-no-abstraction", "no-benefit abstraction"),
    ("kiss-no-framework", "extra framework layer"),
    ("kiss-no-fallback", "fallback"),
    ("kiss-no-future", "future-proofing"),
    ("kiss-no-scope", "scope expansion"),
    ("kiss-occam", "如无必要勿增实体"),
    ("kiss-entity-mapping", "to an acceptance criterion"),
    ("kiss-simpler", "fewer concepts, fewer files"),
    # 3. Tiered coverage gate (Issue #234): whole repository line >=
    #    95% and branch >= 95% checked separately (never a merged
    #    single percentage); changed Python code 100% line/branch; core
    #    state machines and critical failure paths 100%; exceptions
    #    stay locatable, no unjustified pragma; pointer to the docs.
    ("coverage", "coverage gate (issue #234)"),
    ("coverage-line", "line >= 95%"),
    ("coverage-branch", "branch >= 95%"),
    ("coverage-separated", "never a merged single percentage"),
    ("coverage-changed-100", "changed in the current pr keep 100%"),
    ("coverage-core", "core state machines"),
    ("coverage-core-100", "keep 100% line/branch"),
    ("coverage-pragma-rule", "# pragma: no cover"),
    ("coverage-docs-pointer", "docs/testing.mdx"),
    # 4. UI work: real Playwright interaction, assertions, console/network
    #    checks, screenshots.
    ("playwright", "Playwright"),
    ("playwright-assert", "assert"),
    ("playwright-console", "console"),
    ("playwright-screenshot", "screenshot"),
    # 5. Fail fast on command errors and keep the log scene.
    ("fail-fast", "fail fast"),
    ("log-scene", "log"),
    # 6. Implementer delivers through one PR; Runner merges main/master.
    ("merge-actor", "the runner is the only merge actor"),
    ("protected-main", "main"),
    ("protected-master", "master"),
    ("pr-only", "PR"),
    # 6a. PR body: must carry `Fixes #<issue-number>` pointing at the
    #     source Issue so GitHub natively closes the Issue when the PR
    #     merges into the default branch (GitHub reads body, not PR title).
    ("pr-fixes-keyword", "fixes #<issue-number>"),
    ("pr-fixes-auto-close", "closes the issue"),
    ("pr-fixes-default-branch", "default branch"),
    ("pr-fixes-title", "pr title"),
    # 6b. Base freshness: worktrees start from the frozen origin/<base> SHA,
    #     runs carry a unique run id, the base is re-fetched before the PR,
    #     delivery HEAD contains the latest remote base.
    ("base-freshness", "base freshness"),
    ("base-frozen-sha", "frozen"),
    ("base-run-id", "run id"),
    ("base-refetch", "re-fetch"),
    ("base-contains-latest", "contains the latest remote base"),
    ("base-plain-merge", "plain `git merge`"),
    # 6b2. Git transport (Issue #114): git data operations go over SSH,
    #      GitHub API operations stay on the gh token; the pre-start
    #      check fails fast without an HTTPS fallback; only the
    #      human-run setup entry migrates an HTTPS remote.
    ("git-transport", "git transport"),
    ("git-transport-ssh-url", "git@github.com:owner/repo.git"),
    ("git-transport-workflow", ".github/workflows/*.yml"),
    ("git-transport-gh-token", "`gh` token"),
    ("git-transport-no-mix", "ssh is never used as api authentication"),
    ("git-transport-preflight", "transport_check_failed"),
    ("git-transport-no-fallback", "no https fallback"),
    ("git-transport-probe", "git ls-remote"),
    ("git-transport-migration-entry", "orbi setup"),
    ("git-transport-migration-command", "git remote set-url origin"),
    # 6c. Run correlation: one run_id per attempt is the single
    #     end-to-end correlation id; every journal line and GitHub text of
    #     the run carries it; a run-scoped event includes a valid run id.
    ("run-single-id", "one run_id"),
    ("run-journal-prefix", "[run_id]"),
    ("run-github-marker", "orbi:run="),
    ("run-no-new-id", "no new id"),
    ("run-fail-fast", "fails fast"),
    # 7. Keep the MVP scope explicit: no extra stateful infrastructure.
    ("no-database", "database"),
    ("no-queue", "queue"),
    ("no-daemon", "daemon"),
    ("no-risk-engine", "risk engine"),
    ("no-fallback", "fallback"),
    ("no-timeout", "no business task timeout"),
    # 8. State is GitHub Issues and labels.
    ("state-issues", "github issues"),
    ("state-labels", "labels"),
    # 9. systemd schedules the tick and owns the run lifecycle.
    ("systemd-scope", "systemd"),
)


def test_agents_md_exists_at_repository_root():
    assert CONTRACT.is_file(), f"missing development contract: {CONTRACT}"


def test_agents_md_keeps_every_required_contract_item():
    text = CONTRACT.read_text(encoding="utf-8").lower()
    missing = [
        name for name, needle in REQUIRED_ITEMS if needle.lower() not in text
    ]
    assert not missing, f"AGENTS.md is missing contract items: {missing}"


def test_agents_md_has_writing_requirements_class_rule():
    """Issue #2666: tickets changing a delivery-label set must state their one
    whole-set write through the transition table and the exact state they end
    on; the rule stays class-level so any label, event, file or command works."""
    lines = CONTRACT.read_text(encoding="utf-8").splitlines()
    assert "## Writing requirements" in lines

    start = lines.index("## Writing requirements")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
        len(lines),
    )
    section = " ".join("\n".join(lines[start:end]).split()).lower()

    for needle in (
        "whole-set write",
        "transition table",
        "explicit event",
        "single target stage label",
        "stale stage label",
        "ends on the new state label",
        "add-then-remove",
        "resume backfills",
        "explicitly allowed exception",
        "reason",
    ):
        assert needle in section, f"Writing requirements section is missing {needle!r}"


def test_agents_md_states_the_repeated_key_write_rule():
    """Issue #2667: a requirement that can write the same keyed item more
    than once must say which write wins, at the level of the class.

    The rule sits under `## Writing requirements` and names no concrete
    option label, file name or command from the motivating evidence.
    """
    text = CONTRACT.read_text(encoding="utf-8")
    heading = "## Writing requirements"
    assert heading in text, "AGENTS.md is missing the Writing requirements section"
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    assert end != -1, "Writing requirements section has no following section"
    rule = " ".join(text[start:end].split()).lower()
    for item in (
        "same keyed item",
        "answered or written more than once",
        "which write wins",
        "newest",
        "replaces",
        "second contradictory line",
        "every stage",
        "items written for other keys are kept",
    ):
        assert item in rule, f"AGENTS.md Writing requirements rule misses {item!r}"
    for forbidden in ("amend_requeue", "/orbi amend", "question id", "criterion"):
        assert forbidden not in rule, f"rule names a concrete occurrence {forbidden!r}"


def test_agents_md_does_not_require_implementer_review_fix_loop():
    """Issue #78: the implementer only does plan -> TDD -> tests -> commit
    the delivery (the Runner pushes and opens the PR, Issue #186); the
    independent review runs AFTER the PR is opened (the Runner's review
    session). The implement-phase wording must not demand a complete
    review — the old base-freshness bullet ("rerun the full tests and the
    complete review-fix loop, then push the task branch") made the local
    Pi self-review for hours (#18/#34)."""
    text = CONTRACT.read_text(encoding="utf-8").lower()
    assert "complete review" not in text
    # The implementer session is pinned to the delivery-only flow, and the
    # review is explicitly positioned after the PR exists.
    assert "plan, tdd, tests, commit the delivery" in text
    assert "after the pr exists" in text
