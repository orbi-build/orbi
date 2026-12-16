"""Runner config domain: `load_config` / `validate_config` (Issue #789).

The first domain split out of `test_bootstrap_runner.py` (moved
verbatim, no behavior change): the tests arrange config files and call
the public `load_config` / `validate_config` entry points directly —
the config surface is pure file-driven behavior. Follow-up domains
move to their own modules under sub-issues.
"""
import dataclasses
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from orbi import config as config_domain
from orbi import source_pool
from orbi.pilot_slots import slot_dir_for
from orbi.scheduler_units import MAX_RUNNER_INSTANCES
import orbi.runner as runner


def test_load_config_resolves_relative_paths_and_values(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        """source_repos = [\"owner/repo\"]\nrepo_dir = \"repo\"\nworkspace_root = \"..\"\nprompt = \"prompt.md\"\nskills = [\"skill.md\"]\ncontext_files = [\"context.md\"]\n""",
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.source_repos == ("owner/repo",)
    assert config.repo_dir == (tmp_path / "repo").resolve()
    assert config.workspace_root == tmp_path.parent.resolve()
    assert config.prompt == (tmp_path / "prompt.md").resolve()
    assert config.skills == ((tmp_path / "skill.md").resolve(),)
    assert config.context_files == ((tmp_path / "context.md").resolve(),)


def test_load_config_matches_the_pre_extraction_runner_config_field_for_field(
    tmp_path,
):
    """The module move preserves the complete parsed config value."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n',
        encoding="utf-8",
    )
    repo_dir = (tmp_path / "repo").resolve()

    assert config_domain.load_config(config_path) == config_domain.RunnerConfig(
        config_path=config_path.resolve(),
        source_repos=("owner/repo",),
        repo_dir=repo_dir,
        deploy_home=repo_dir,
        workspace_root=tmp_path.parent.resolve(),
        prompt=(tmp_path / "prompts" / "prompt.md").resolve(),
        prompt_review=(tmp_path / "prompts" / "prompt_review.md").resolve(),
        engine_source_track="main",
        slot_dir=slot_dir_for(repo_dir),
    )


def test_validate_execution_source_repos_rejects_multiple_checkouts():
    with pytest.raises(
        ValueError,
        match="multiple source_repos are not supported with one checkout",
    ):
        runner.validate_execution_source_repos(
            ["owner/first", "owner/second"],
        )


def test_runner_config_keys_are_documented_and_shipped():
    """The reference and setup example must cover every user-facing field.

    The one exception is `dispatch_label`: it is documented as
    repository-only (`docs/configuration.mdx`), so the host example never
    offers it (Issue #2396).
    """
    derived = {
        "base_sha", "config_path", "pi_provider_key_finding",
        "pi_providers_data", "repositories", "repo_context_files",
        "review_pi_provider_key_finding", "run_id", "slot_dir",
    }
    runner_keys = {
        field.name for field in dataclasses.fields(config_domain.RunnerConfig)
    } - derived
    assert runner_keys

    docs = (
        Path(__file__).resolve().parent.parent / "docs" / "configuration.mdx"
    ).read_text(encoding="utf-8")
    documented = set(re.findall(r"^\| `([^`]+)` \|", docs, re.MULTILINE))
    assert documented == runner_keys

    example = (
        Path(__file__).resolve().parent.parent
        / "src" / "orbi" / "example_config.toml"
    ).read_text(encoding="utf-8")
    shipped = set(re.findall(r"^\s*#?\s*([a-z_]+)\s*=", example, re.MULTILINE))
    # Issue #2396: `dispatch_label` is repository-only (docs/configuration.mdx),
    # so the host example must NOT offer it — it is documented, never shipped.
    assert shipped == runner_keys - {"dispatch_label"}
    assert "dispatch_label" in documented


REPO_ROOT = Path(__file__).resolve().parent.parent


# --- `pi_executable` docs contract (Issue #2189, #2194) ----------------
#
# The accepted scope of `pi_executable` is generic (Issue #2182): same Pi
# flags, same session JSONL, same `PI_CODING_AGENT_DIR` isolation — only the
# executable name changes. Issue #2189 kept the row from recommending a
# third-party build; Issue #2194 records the one reported result instead:
# Pi-Bolt, an ahead-of-time compiled Pi, has completed real deliveries with
# the key, stated as a user report and not as a compatibility guarantee.
# The example config still shows a pinned `pi` by absolute path (#2189).

PI_EXECUTABLE_CONFIG_PAGES = (
    REPO_ROOT / "docs" / "configuration.mdx",
    REPO_ROOT / "docs" / "zh" / "configuration.mdx",
)
# The third-party build whose reported deliveries the row records (#2194).
THIRD_PARTY_BUILD = "pi-bolt"
PI_BOLT_REPOSITORY = "https://github.com/opensec-git/Pi-Bolt"
PI_BOLT_DELIVERY_REPORT = (
    "https://github.com/orbi-build/orbi/issues/2182#issuecomment-6889057653"
)


@pytest.mark.parametrize(
    "page", PI_EXECUTABLE_CONFIG_PAGES, ids=lambda p: p.parent.name
)
def test_pi_executable_row_states_the_generic_executable_contract(page):
    """Issue #2189/#2194: the contract, plus the reported Pi-Bolt result."""
    text = page.read_text(encoding="utf-8")
    match = re.search(r"^\| `pi_executable` \|.*$", text, re.MULTILINE)
    assert match, f"{page}: no pi_executable row"
    row = match.group(0)
    assert "| `pi` |" in row, row  # the documented default
    required = (
        ("仅主机/部署级", "所有 Pi 参数照常传递", "不会回退到 `pi`", "删除该键即恢复默认")
        if page.parent.name == "zh"
        else (
            "host/deploy-only",
            "every Pi flag is passed unchanged",
            "There is no fallback to `pi`",
            "remove the key to return to the default",
        )
    )
    for phrase in required:
        assert phrase in row, (phrase, row)
    # Issue #2194: the named alternative executable, its links, and the
    # wording that keeps it a reported result rather than a guarantee.
    assert f'`pi_executable = "{THIRD_PARTY_BUILD}"`' in row, row
    assert f"]({PI_BOLT_REPOSITORY})" in row, row
    assert f"]({PI_BOLT_DELIVERY_REPORT})" in row, row
    reported = (
        ("报告的结果", "不构成兼容性保证")
        if page.parent.name == "zh"
        else ("reported result", "not a compatibility guarantee")
    )
    for phrase in reported:
        assert phrase in row, (phrase, row)


def test_pi_executable_example_is_an_absolute_path_to_a_pinned_pi():
    """Issue #2189: the example config shows a pinned `pi` by absolute path."""
    example = (
        REPO_ROOT / "src" / "orbi" / "example_config.toml"
    ).read_text(encoding="utf-8")
    match = re.search(r'^#\s*pi_executable = "([^"]*)"$', example, re.MULTILINE)
    assert match, "no commented pi_executable example"
    assert match.group(1).startswith("/"), match.group(1)
    assert THIRD_PARTY_BUILD not in example


# --- Notifications docs contract (Issue #1697) -------------------------
#
# The Notifications section of the configuration page is the one place a
# person setting notifications up reads what the chat id receives and what
# protects the bot token. The wording must not promise more than the code:
# `pi_process.stream_pi` strips the token from the CHILD ENVIRONMENT only
# (`tests/test_bootstrap_runner_prompt.py::
# test_stream_pi_strips_the_telegram_token_from_the_child_env`) while the Pi
# process runs as the Runner's user, and every "code merged" announcement goes
# to the same `telegram_chat_id` (`notify._announce_merged_prs` ->
# `notify.send`, `tests/test_notify.py`). Both pages carry both claims.

NOTIFICATION_DOC_PAGES = (
    REPO_ROOT / "docs" / "configuration.mdx",
    REPO_ROOT / "docs" / "zh" / "configuration.mdx",
)


def _notification_section(page: Path) -> str:
    """One configuration page's Notifications section (raw text)."""
    text = page.read_text(encoding="utf-8")
    match = re.search(
        r"^## (?:Notifications|通知)$(.*?)(?=^## |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"{page}: no Notifications section"
    return match.group(1)


def _norm(text: str) -> str:
    """Collapse whitespace runs so a wrapped sentence still matches."""
    return re.sub(r"\s+", " ", text)


def _telegram_chat_id_row(section: str) -> str:
    """The `telegram_chat_id` table row: exactly one Markdown line."""
    match = re.search(r"^\| `telegram_chat_id` \|.*$", section, re.MULTILINE)
    assert match, "no telegram_chat_id row"
    return match.group(0)


@pytest.mark.parametrize("page", NOTIFICATION_DOC_PAGES, ids=lambda p: p.parent.name)
def test_notification_docs_scope_the_token_to_the_pi_session_environment(page):
    """Issue #1697: the token is kept out of the Pi session's ENVIRONMENT.

    The filter is the child `env=` in `pi_process.stream_pi`; the Pi process
    runs as the Runner's user and could read `<deploy_home>/.orbi/env` itself,
    so "never reaches a Pi session" promises more than the code does."""
    section = _norm(_notification_section(page))
    if page.parent.name == "zh":
        assert "不会传入 Pi session 的环境变量" in section, section
        assert "以 Runner 的用户身份运行" in section, section
        assert "进入 journal（值会被脱敏）或 Pi session" not in section, section
    else:
        assert "not passed in the Pi session's environment" in section, section
        assert "runs as the Runner's user" in section, section
        assert "never reaches" not in section, section


@pytest.mark.parametrize("page", NOTIFICATION_DOC_PAGES, ids=lambda p: p.parent.name)
def test_notification_docs_name_both_message_classes_for_the_chat_id(page):
    """Issue #1697: `telegram_chat_id` receives the "needs you" messages AND
    the "code merged" announcement (`notify._announce_merged_prs`)."""
    row = _telegram_chat_id_row(_notification_section(page))
    if page.parent.name == "zh":
        assert "需要您处理" in row, row
        assert "代码已合并" in row, row
    else:
        assert '"needs you" messages' in row, row
        assert '"code merged" announcements' in row, row


def test_notifications_default_to_off(tmp_path):
    """Issue #1673: an absent `telegram_chat_id` means notifications off."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).telegram_chat_id is None


@pytest.mark.parametrize("value", ["123", '""', "true", "[]"])
def test_load_config_rejects_an_invalid_telegram_chat_id(tmp_path, value):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n'
        f"telegram_chat_id = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="telegram_chat_id"):
        config_domain.load_config(config_path)


def test_example_config_passes_execution_source_repos_validation():
    """Issue #697: the committed example must be a config the Runner
    accepts — exactly one source repository until multi-repo workspaces
    are available (Issue #133). Issue #163: the example lives INSIDE
    the package (`src/orbi/example_config.toml`) so a PyPI install can
    create a config without a checkout-adjacent file."""
    example = (
        Path(__file__).resolve().parent.parent
        / "src" / "orbi" / "example_config.toml"
    )
    config = config_domain.load_config(example)
    assert len(config.source_repos) == 1
    runner.validate_execution_source_repos(config.source_repos)


def test_example_config_max_concurrency_comment_states_the_real_range():
    """Issue #2088 (finding R3): the example config is copied verbatim into
    the user's orbi.toml, so its comment must state the range `load_config`
    accepts — 1..MAX_RUNNER_INSTANCES (config.py) — instead of the stale
    "1 or 2" claim."""
    example = (
        Path(__file__).resolve().parent.parent
        / "src" / "orbi" / "example_config.toml"
    ).read_text(encoding="utf-8")
    comment = example.split("max_concurrency = 1", 1)[0]
    comment = comment[comment.rindex("# Maximum concurrent"):]
    match = re.search(
        r"Must be 1[–-](\d+) \(MAX_RUNNER_INSTANCES\); missing means 1\.",
        comment,
    )
    assert match, (
        "the example config's max_concurrency comment must state the real "
        f"allowed range, got:\n{comment}"
    )
    assert int(match.group(1)) == MAX_RUNNER_INSTANCES


def test_load_config_requires_source_repos(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text("prompt = \"prompt.md\"\n", encoding="utf-8")
    with pytest.raises(ValueError, match="source_repos must be a non-empty list"):
        config_domain.load_config(config_path)


def test_load_config_rejects_empty_source_repo_name(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo", ""]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="source_repos must contain non-empty strings"):
        config_domain.load_config(config_path)


@pytest.mark.parametrize(
    ("body", "message"),
    (
        ('prompt = "prompt.md"\n', "source_repos must be a non-empty list"),
        ("source_repos = []\n", "source_repos must be a non-empty list"),
        ('source_repos = "owner/repo"\n', "source_repos must be a non-empty list"),
        (
            'source_repos = ["owner/repo", ""]\n',
            "source_repos must contain non-empty strings",
        ),
        (
            'source_repos = ["owner/repo", 3]\n',
            "source_repos must contain non-empty strings",
        ),
    ),
)
def test_source_pool_rejects_source_repos_with_the_load_config_message(
    tmp_path, body, message,
):
    """Issue #2002: the source pool reads only the sibling deployment's
    TOML, but it judges ``source_repos`` with the ONE parser from
    ``config.py`` — the same invalid shapes fail with the exact same
    message as ``load_config`` (no second copy of the rule)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError) as load_error:
        config_domain.load_config(config_path)
    assert str(load_error.value) == message
    with pytest.raises(ValueError) as pool_error:
        source_pool._discovered_source_repos(config_path)
    assert str(pool_error.value) == message
    assert str(pool_error.value) == str(load_error.value)


def test_source_pool_accepts_the_source_repos_load_config_accepts(tmp_path):
    """Issue #2002: the shared parser returns the same tuple the config
    carries, so the pool comparison still sees the identical repositories."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["Owner/Repo", "other/repo"]\n', encoding="utf-8",
    )
    assert source_pool._discovered_source_repos(config_path) == (
        config_domain.load_config(config_path).source_repos
    )


def test_source_repos_validation_message_lives_in_one_place():
    """Issue #2002 acceptance 3: the ``source_repos`` rule exists once.

    ``grep -n "source_repos must" src/orbi/`` matches only ``config.py``:
    the source pool calls the shared parser instead of re-stating the
    rule (and its message) in a second copy."""
    src = Path(__file__).resolve().parent.parent / "src" / "orbi"
    files = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "source_repos must" in path.read_text(encoding="utf-8")
    }
    assert files == {"config.py"}


def test_load_config_returns_the_frozen_runner_config(tmp_path):
    """Issue #790: `load_config` is the single constructor of the frozen
    `RunnerConfig` — every module consumes typed attribute access, and a
    frozen instance refuses field assignment."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert isinstance(config, config_domain.RunnerConfig)
    assert config.source_repos == ("owner/repo",)
    assert config.repo_dir == (tmp_path / "repo").resolve()
    assert config.base_branch == "main"
    assert config.git_transport == "ssh"
    assert config.max_concurrency == 1
    assert config.auto_next_milestone is True
    assert config.allow_stale_runner is False
    assert config.human_review_gate is False
    # Issue #2609: a self-hosted deployment runs insights weekly by default.
    assert config.insights_timer is True
    assert config.clarify_thin_tickets is False
    assert config.attribution_footer is True
    assert config.attribution_link == "https://github.com/orbi-build/orbi"
    assert config.model_wait_dead_seconds == 1800.0
    assert config.issue_comments_limit == 200
    assert config.repositories == ()
    assert config.repo_context_files == ()
    assert config.run_id == ""
    assert config.base_sha == ""
    with pytest.raises(dataclasses.FrozenInstanceError):
        config.base_branch = "beta"


@pytest.mark.parametrize("value", ["1", '"yes"'])
def test_load_config_rejects_invalid_attribution_footer(tmp_path, value):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner/repo"]\nattribution_footer = {value}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="attribution_footer must be a boolean"):
        config_domain.load_config(config_path)


def test_load_config_reads_a_custom_attribution_link(tmp_path):
    """Issue #1537: the footer link is configurable, so a self-hosted
    Orbi points it wherever the operator wants."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        'attribution_link = "https://example.com/x"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.attribution_link == "https://example.com/x"


@pytest.mark.parametrize("value", ["1", "true"])
def test_load_config_rejects_a_non_string_attribution_link(tmp_path, value):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner/repo"]\nattribution_link = {value}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="attribution_link must be a string"):
        config_domain.load_config(config_path)


@pytest.mark.parametrize("value", ["1", '"yes"'])
def test_load_config_rejects_a_non_boolean_clarify_thin_tickets(tmp_path, value):
    """Issue #1088: a mistyped gate flag fails the start, never guesses."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner/repo"]\nclarify_thin_tickets = {value}\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="clarify_thin_tickets must be a boolean",
    ):
        config_domain.load_config(config_path)


def test_load_config_defaults_base_branch_to_main(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.base_branch == "main"


def test_load_config_defaults_git_transport_to_ssh(tmp_path):
    """Issue #580: the delivery transport key is optional — absent keeps
    the exact pre-#580 SSH contract."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).git_transport == "ssh"


def test_load_config_accepts_the_https_git_transport(tmp_path):
    """Issue #580: `git_transport = "https"` selects the token-only
    sandbox path (origin stays HTTPS, gh credential helper)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ngit_transport = "https"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).git_transport == "https"


def test_load_config_rejects_an_unknown_git_transport(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ngit_transport = "gopher"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="git_transport must be"):
        config_domain.load_config(config_path)


def test_load_config_rejects_a_non_string_git_transport(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ngit_transport = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="git_transport must be"):
        config_domain.load_config(config_path)


def test_load_config_defaults_engine_source_track_to_main(tmp_path):
    """Issue #535: absent engine_source_track keeps the exact pre-#535
    dogfood behavior — the deploy home tracks origin/main."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).engine_source_track == "main"


@pytest.mark.parametrize(
    "track",
    ["main", "release", "branch:release-candidate", "tag:v0.4.2",
     "sha:" + "a" * 40],
)
def test_load_config_accepts_the_engine_source_track_forms(tmp_path, track):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner/repo"]\nengine_source_track = "{track}"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).engine_source_track == track


def test_load_config_normalizes_stable_to_release(tmp_path):
    """Issue #756: `stable` loads as the plain `release` track — the
    stored config carries the canonical value only."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nengine_source_track = "stable"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).engine_source_track == "release"


def test_load_config_rejects_an_invalid_engine_source_track(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nengine_source_track = "latest"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="engine_source_track"):
        config_domain.load_config(config_path)


def test_load_config_defaults_prompts_to_prompts_directory(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.prompt == (tmp_path / "prompts" / "prompt.md").resolve()
    assert config.prompt_review == (
        tmp_path / "prompts" / "prompt_review.md"
    ).resolve()


def test_load_config_maps_missing_explicit_legacy_prompt_to_new_asset(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nprompt = "prompt.md"\n'
        'prompt_review = "prompt_review.md"\n',
        encoding="utf-8",
    )
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "prompt.md").write_text("prompt", encoding="utf-8")
    (prompts / "prompt_review.md").write_text("review", encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.prompt == (prompts / "prompt.md").resolve()
    assert config.prompt_review == (prompts / "prompt_review.md").resolve()


def test_load_config_health_alert_repo_default_and_override(tmp_path):
    # Issue #345: absent -> None (derived from the deploy-home origin);
    # present -> the verbatim `owner/repo` override.
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).health_alert_repo is None
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        'health_alert_repo = "fork-owner/orbi-fork"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).health_alert_repo == \
        "fork-owner/orbi-fork"


def test_load_config_keeps_empty_health_alert_repo_as_off(tmp_path):
    """Issue #1985: an explicit empty string turns health-alert FILING off
    while the detection stays; it loads instead of failing the whole
    config."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nhealth_alert_repo = ""\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).health_alert_repo == ""


def test_load_config_rejects_non_string_health_alert_repo(tmp_path):
    """Issue #1985: the two documented values are "" (off) and
    "owner/repo" (route it there) — anything that is not a string is a
    misconfiguration and fails the load fast."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nhealth_alert_repo = 42\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="health_alert_repo must be a string",
    ):
        config_domain.load_config(config_path)


def test_load_config_defaults_deploy_home_to_repo_dir(tmp_path):
    """Issue #330: without deploy_home the deployment home IS the delivery
    checkout — the orbi-bootstrap layout keeps its exact behavior."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.deploy_home == (tmp_path / "repo").resolve()


def test_load_config_reads_explicit_deploy_home(tmp_path):
    """Issue #330: an explicit deploy_home resolves like every other
    config path (relative to the config file dir)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n'
        'deploy_home = "home"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.repo_dir == (tmp_path / "repo").resolve()
    assert config.deploy_home == (tmp_path / "home").resolve()


def test_load_config_rejects_an_empty_deploy_home(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ndeploy_home = ""\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="deploy_home must be a non-empty string",
    ):
        config_domain.load_config(config_path)


def test_load_config_rejects_a_non_string_deploy_home(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ndeploy_home = 7\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="deploy_home must be a non-empty string",
    ):
        config_domain.load_config(config_path)


def test_load_config_prompt_defaults_resolve_from_deploy_home(tmp_path):
    """Issue #330: with deploy_home set and no explicit prompt, the prompt
    defaults live in the deployment home — never in the delivery checkout."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n'
        'deploy_home = "home"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.prompt == (
        tmp_path / "home" / "prompts" / "prompt.md"
    ).resolve()
    assert config.prompt_review == (
        tmp_path / "home" / "prompts" / "prompt_review.md"
    ).resolve()


def test_load_config_explicit_prompt_resolves_from_config_dir(tmp_path):
    """Issue #330: an explicit prompt path keeps resolving against the
    config file dir even when deploy_home is set."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n'
        'deploy_home = "home"\nprompt = "my-prompt.md"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.prompt == (tmp_path / "my-prompt.md").resolve()


def test_validate_config_requires_the_deploy_home_dir(tmp_path):
    """Issue #330: a missing deployment home fails the start fast, like a
    missing delivery checkout."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "repo"\n'
        'deploy_home = "missing-home"\n',
        encoding="utf-8",
    )
    (tmp_path / "repo").mkdir()
    config = config_domain.load_config(config_path)
    with pytest.raises(FileNotFoundError):
        runner.validate_config(config)


def test_load_config_has_no_auto_repair_issues_field(tmp_path):
    """Issue #569: the repair-issue config field dispatched a failed
    local release test command; with the local test execution removed
    the field and its consumer are gone."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert getattr(config_domain.load_config(config_path), "auto_repair_issues",
                   "absent") == "absent"


def test_load_config_reads_explicit_base_branch(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nbase_branch = "develop"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.base_branch == "develop"


def test_load_config_rejects_empty_base_branch(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nbase_branch = ""\n', encoding="utf-8",
    )
    with pytest.raises(ValueError, match="base_branch must be a non-empty string"):
        config_domain.load_config(config_path)


def test_load_config_defaults_auto_next_milestone_to_true(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).auto_next_milestone is True


def test_load_config_reads_and_validates_auto_next_milestone(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nauto_next_milestone = false\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).auto_next_milestone is False
    config_path.write_text(
        'source_repos = ["owner/repo"]\nauto_next_milestone = "no"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="auto_next_milestone must be a boolean"):
        config_domain.load_config(config_path)


def test_load_config_reads_and_validates_version_file(tmp_path):
    """Issue #1290: the release ticket the in-ticket `/milestone` command
    opens carries a definite `version_file`; the deployment may declare it
    once here, and an unknown value is a misconfiguration — fail fast."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).version_file is None
    config_path.write_text(
        'source_repos = ["owner/repo"]\nversion_file = "Cargo.toml"\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).version_file == "Cargo.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nversion_file = "setup.py"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="version_file must be one of"):
        config_domain.load_config(config_path)


def test_load_config_defaults_active_milestone_to_none(tmp_path):
    """Issue #139: without an active_milestone the config keeps the
    current compat behavior (no milestone filter on the ready scans)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.active_milestone is None


def test_load_config_reads_explicit_active_milestone(tmp_path):
    """Issue #139: the active Milestone is an explicit claim scope —
    it is never guessed from the repo's Milestone list."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nactive_milestone = "v0.2.0"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.active_milestone == "v0.2.0"


def test_load_config_rejects_empty_active_milestone(tmp_path):
    """Issue #139: an empty active_milestone is a misconfiguration —
    fail fast instead of silently disabling the scope."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nactive_milestone = ""\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="active_milestone must be a non-empty string",
    ):
        config_domain.load_config(config_path)


def test_load_config_rejects_non_string_active_milestone(tmp_path):
    """Issue #139: a non-string active_milestone is a misconfiguration —
    fail fast."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nactive_milestone = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="active_milestone must be a non-empty string",
    ):
        config_domain.load_config(config_path)


# --- Issue #228: model_wait_dead_seconds is configurable ---------------------

def test_load_config_defaults_model_wait_dead_seconds_to_thirty_minutes(
    tmp_path,
):
    """Issue #228: omitted -> 1800 seconds (30 minutes): a slow local
    model (27B Q4 GGUF, llama-server request timeout 1200 s — ~57
    tokens/s at 12K context on an RX 7900 XTX with all layers on GPU,
    well under 20 tokens/s on partial GPU offload or CPU-only) must
    not be killed merely because one complete assistant message takes
    more than 10 minutes."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.model_wait_dead_seconds == 1800.0


def test_load_config_reads_explicit_model_wait_dead_seconds_int(tmp_path):
    """Issue #228: an explicit integer override is accepted as-is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nmodel_wait_dead_seconds = 900\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.model_wait_dead_seconds == 900.0


def test_load_config_reads_explicit_model_wait_dead_seconds_float(tmp_path):
    """Issue #228: an explicit float override is accepted as-is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nmodel_wait_dead_seconds = 1234.5\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.model_wait_dead_seconds == 1234.5


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "not a boolean"),
        ("false", "not a boolean"),
        ("0", "positive"),
        ("-5", "positive"),
        ("nan", "finite"),
        ("inf", "finite"),
        ("-inf", "finite"),
        ('"300"', "number"),
    ],
)
def test_load_config_rejects_invalid_model_wait_dead_seconds(
    tmp_path, value, reason,
):
    """Issue #228: booleans, zero, negative, NaN/infinity and
    non-numeric values are rejected at config load with the field name
    and the concrete reason."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"model_wait_dead_seconds = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "model_wait_dead_seconds" in str(excinfo.value)
    assert reason in str(excinfo.value)


# --- Issue #745: the trusted-comment injection cap is configurable -----------

def test_load_config_defaults_issue_comments_limit_to_two_hundred(tmp_path):
    """Omitted -> 200. The cap bounds the prompt, it does not curate it:
    dropping a maintainer's decision is the expensive failure. The
    busiest Issues in this repo reach 18 comments, and the review path
    shares this one bound between the Issue timeline and the delivery
    PR's trusted feedback."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.issue_comments_limit == 200


def test_load_config_reads_explicit_issue_comments_limit(tmp_path):
    """Issue #745: an explicit integer override is accepted as-is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nissue_comments_limit = 5\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.issue_comments_limit == 5


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "boolean"),
        ("false", "boolean"),
        ("0", "positive"),
        ("-3", "positive"),
        ("2.5", "integer"),
        ('"20"', "integer"),
    ],
)
def test_load_config_rejects_invalid_issue_comments_limit(
    tmp_path, value, reason,
):
    """Issue #745: booleans, zero, negative, fractional and non-numeric
    values are rejected at config load with the field name and the
    concrete reason."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"issue_comments_limit = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "issue_comments_limit" in str(excinfo.value)
    assert reason in str(excinfo.value)


# --- Issue #233: the /slots swallow probe is configurable --------------------

def test_load_config_defaults_swallow_probe_disabled(tmp_path):
    """Issue #233: omitted -> the probe is disabled (None) and the grace
    defaults to 60 s: the run is bounded by model_wait_dead_seconds only
    (the exact pre-#233 behavior)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.model_wait_probe_url is None
    assert config.model_wait_probe_seconds == 60.0


def test_load_config_reads_explicit_swallow_probe(tmp_path):
    """Issue #233: an explicit /slots URL and grace are accepted as-is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        'model_wait_probe_url = "http://127.0.0.1:18082/slots"\n'
        "model_wait_probe_seconds = 90\n",
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.model_wait_probe_url == "http://127.0.0.1:18082/slots"
    assert config.model_wait_probe_seconds == 90.0


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ('""', "non-empty"),
        ("123", "non-empty"),
        ("true", "non-empty"),
        ('"ftp://x/slots"', "http:// or https://"),
        ('"file:///tmp"', "http:// or https://"),
        ('"x://y"', "http:// or https://"),
    ],
)
def test_load_config_rejects_invalid_swallow_probe_url(
    tmp_path, value, reason,
):
    """Issue #233: a present probe URL must be a non-empty http(s) URL;
    anything else fails fast at config load with the field name and the
    concrete reason."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"model_wait_probe_url = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "model_wait_probe_url" in str(excinfo.value)
    assert reason in str(excinfo.value)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "not a boolean"),
        ("false", "not a boolean"),
        ("0", "positive"),
        ("-5", "positive"),
        ("nan", "finite"),
        ("inf", "finite"),
        ("-inf", "finite"),
        ('"300"', "number"),
    ],
)
def test_load_config_rejects_invalid_swallow_probe_seconds(
    tmp_path, value, reason,
):
    """Issue #233: booleans, zero, negative, NaN/infinity and non-numeric
    values are rejected at config load with the field name and the
    concrete reason."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"model_wait_probe_seconds = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "model_wait_probe_seconds" in str(excinfo.value)
    assert reason in str(excinfo.value)


# --- Issue #381: release delivery wait is configurable ------------------------

def test_load_config_defaults_release_deliveries_wait_seconds(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.release_deliveries_wait_seconds == 1800.0


def test_load_config_reads_explicit_release_deliveries_wait_seconds(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrelease_deliveries_wait_seconds = 42\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).release_deliveries_wait_seconds == 42.0


@pytest.mark.parametrize("value", ["true", "0", "-1", '"42"'])
def test_load_config_rejects_invalid_release_deliveries_wait_seconds(tmp_path, value):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"release_deliveries_wait_seconds = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="release_deliveries_wait_seconds"):
        config_domain.load_config(config_path)


# --- Issue #268: release_ci_wait_seconds is configurable ---------------------

def test_load_config_defaults_release_ci_wait_seconds(tmp_path):
    """Issue #268: omitted -> RELEASE_CI_WAIT_SECONDS (1800 s): the
    release gate waits for pending CI checks on the release commit
    instead of failing on the intermediate state."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.release_ci_wait_seconds == 1800.0


def test_load_config_reads_explicit_release_ci_wait_seconds(tmp_path):
    """Issue #268: an explicit override is accepted as-is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrelease_ci_wait_seconds = 900\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.release_ci_wait_seconds == 900.0


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "not a boolean"),
        ("false", "not a boolean"),
        ("0", "positive"),
        ("-5", "positive"),
        ("nan", "finite"),
        ("inf", "finite"),
        ("-inf", "finite"),
        ('"300"', "number"),
    ],
)
def test_load_config_rejects_invalid_release_ci_wait_seconds(
    tmp_path, value, reason,
):
    """Issue #268: booleans, zero, negative, NaN/infinity and non-numeric
    values are rejected at config load with the field name and the
    concrete reason."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"release_ci_wait_seconds = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "release_ci_wait_seconds" in str(excinfo.value)
    assert reason in str(excinfo.value)


# --- Issue #610: one validator for every "seconds" host setting -------------

# (key, omitted default). The five settings share `_positive_seconds`.
_SECONDS_KEYS = [
    ("model_wait_probe_seconds", 60.0),
    ("release_ci_wait_seconds", 1800.0),
    ("release_deliveries_wait_seconds", 1800.0),
    ("model_wait_dead_seconds", 1800.0),
    ("steering_poll_seconds", 60.0),
]

_OMITTED = "<omitted>"

# (TOML literal, expected value or exact error text after "<key> ").
_SECONDS_VALUES = [
    (_OMITTED, None),
    ("7", 7.0),
    ("2.5", 2.5),
    ("true", "must be a number, not a boolean (got True)"),
    ("false", "must be a number, not a boolean (got False)"),
    ('"300"', "must be a number (got str '300')"),
    ("nan", "must be a finite number of seconds (got nan)"),
    ("inf", "must be a finite number of seconds (got inf)"),
    ("-inf", "must be a finite number of seconds (got -inf)"),
    ("0", "must be a positive number of seconds (got 0)"),
    ("-5", "must be a positive number of seconds (got -5)"),
]


@pytest.mark.parametrize(("key", "default"), _SECONDS_KEYS)
@pytest.mark.parametrize(("toml_value", "expected"), _SECONDS_VALUES)
def test_seconds_settings_share_one_validator(
    tmp_path, key, default, toml_value, expected,
):
    """Issue #610: all five "seconds" settings go through the single
    `_positive_seconds` validator. Every previously rejected value is
    still rejected, with the offending field name in the message; each
    accepted value and each omitted default is unchanged."""
    line = "" if toml_value == _OMITTED else f"{key} = {toml_value}\n"
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n' + line, encoding="utf-8",
    )
    if isinstance(expected, str):
        with pytest.raises(ValueError) as excinfo:
            config_domain.load_config(config_path)
        assert str(excinfo.value) == f"{key} {expected}"
    else:
        config = config_domain.load_config(config_path)
        assert getattr(config, key) == (
            default if expected is None else expected
        )


def test_load_config_no_longer_has_a_mergeable_wait(tmp_path):
    """Issue #788: the delivery path never waits for mergeability in
    tick — `mergeable_wait_seconds` was removed with the wait loop. The
    key is no longer a config field and no longer a known host-only key."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert not hasattr(config, "mergeable_wait_seconds")
    from orbi.repo_config import HOST_ONLY_KEYS
    assert "mergeable_wait_seconds" not in HOST_ONLY_KEYS


def test_load_config_parses_repositories_registry(tmp_path):
    """Issue #134: an explicit [[repositories]] section parses into a
    registry of name/path/github/base_branch, with each path resolved
    relative to the config file."""
    (tmp_path / "checkouts" / "pilot").mkdir(parents=True)
    (tmp_path / "checkouts" / "ceo").mkdir(parents=True)
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n'
        "[[repositories]]\n"
        'name = "pilot"\n'
        'path = "checkouts/pilot"\n'
        'github = "owner/pilot"\n'
        'base_branch = "main"\n'
        "[[repositories]]\n"
        'name = "ceo"\n'
        'path = "checkouts/ceo"\n'
        'github = "owner/ceo"\n'
        'base_branch = "develop"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.repositories == (
        {
            "name": "pilot",
            "path": (tmp_path / "checkouts" / "pilot").resolve(),
            "github": "owner/pilot",
            "base_branch": "main",
            # Issue #527: the optional repository config path defaults to
            # the single `.github/orbi.toml` location.
            "config_path": ".github/orbi.toml",
        },
        {
            "name": "ceo",
            "path": (tmp_path / "checkouts" / "ceo").resolve(),
            "github": "owner/ceo",
            "base_branch": "develop",
            "config_path": ".github/orbi.toml",
        },
    )


def test_load_config_defaults_repositories_to_empty_list(tmp_path):
    """Issue #134: without a repositories section the config keeps the
    exact single-repo shape (empty registry, all existing keys intact)."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\nrepo_dir = "repo"\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.repositories == ()
    assert config.source_repos == ("owner/pilot",)
    assert config.repo_dir == (tmp_path / "repo").resolve()
    assert config.base_branch == "main"


@pytest.mark.parametrize("field", ["name", "path", "github", "base_branch"])
def test_load_config_rejects_repository_missing_field(tmp_path, field):
    """Issue #134: a repository entry missing one required field is
    rejected, naming the field."""
    entry = {
        "name": "pilot",
        "path": "checkouts/pilot",
        "github": "owner/pilot",
        "base_branch": "main",
    }
    del entry[field]
    lines = ["source_repos = [\"owner/pilot\"]\n", "[[repositories]]\n"]
    lines += [f'{key} = "{value}"\n' for key, value in entry.items()]
    config_path = tmp_path / "orbi.toml"
    config_path.write_text("".join(lines), encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        config_domain.load_config(config_path)


def test_load_config_rejects_repository_empty_field(tmp_path):
    """Issue #134: an empty required field counts as missing."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n'
        "[[repositories]]\n"
        'name = "pilot"\n'
        'path = ""\n'
        'github = "owner/pilot"\n'
        'base_branch = "main"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="path"):
        config_domain.load_config(config_path)


def test_load_config_rejects_repository_non_string_field(tmp_path):
    """Issue #134: a required field with a non-string type is rejected."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n'
        "[[repositories]]\n"
        'name = "pilot"\n'
        'path = "checkouts/pilot"\n'
        'github = "owner/pilot"\n'
        "base_branch = 1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="base_branch"):
        config_domain.load_config(config_path)


def test_load_config_rejects_repository_non_table_entry(tmp_path):
    """Issue #134: a repositories entry that is not a table is rejected."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n'
        'repositories = ["pilot"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"repositories\[0\]"):
        config_domain.load_config(config_path)


def test_load_config_rejects_repositories_not_a_list(tmp_path):
    """Issue #134: a repositories section that is not a list is rejected."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n'
        'repositories = "pilot"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="repositories must be a list"):
        config_domain.load_config(config_path)


def test_load_config_rejects_duplicate_repository_name(tmp_path):
    """Issue #134: two entries with the same name are rejected, naming
    the duplicate."""
    entry = (
        "[[repositories]]\n"
        'name = "pilot"\n'
        'path = "checkouts/pilot"\n'
        'github = "owner/pilot"\n'
        'base_branch = "main"\n'
    )
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/pilot"]\n' + entry + entry,
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate.*pilot"):
        config_domain.load_config(config_path)


def test_validate_config_accepts_existing_files(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt_review = tmp_path / "prompt_review.md"
    skill = tmp_path / "skill.md"
    context = tmp_path / "context.md"
    for path in (prompt, prompt_review, skill, context):
        path.write_text("ok", encoding="utf-8")
    runner.validate_config(config_domain.RunnerConfig(repo_dir=tmp_path, deploy_home=tmp_path, prompt=prompt, prompt_review=prompt_review, skills=(skill,), context_files=(context,)))


def test_validate_config_requires_review_prompt(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("ok", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="prompt_review.md"):
        runner.validate_config(config_domain.RunnerConfig(repo_dir=tmp_path, deploy_home=tmp_path, prompt=prompt, prompt_review=tmp_path / "prompt_review.md", skills=(), context_files=()))


def test_validate_config_fails_before_issue_claim_when_path_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="missing.md"):
        runner.validate_config(config_domain.RunnerConfig(repo_dir=tmp_path, deploy_home=tmp_path, prompt=tmp_path / "missing.md", prompt_review=tmp_path / "prompt_review.md", skills=(), context_files=()))


def test_validate_config_rejects_missing_repo_dir(tmp_path):
    with pytest.raises(FileNotFoundError, match="missing-repo"):
        runner.validate_config(config_domain.RunnerConfig(repo_dir=tmp_path / "missing-repo", deploy_home=tmp_path, prompt=tmp_path / "prompt.md", skills=(), context_files=(), source_repos=("owner.invalid/repo",)))


def test_validate_config_missing_repo_dir_names_the_clone_to_run(tmp_path):
    """Issue #2012: the delivery checkout is the clone of the first
    source repo — the failure names that repo, the path and the clone
    command for the configured transport."""
    repo_dir = tmp_path / "missing-repo"
    with pytest.raises(FileNotFoundError) as error:
        runner.validate_config(config_domain.RunnerConfig(
            repo_dir=repo_dir, deploy_home=tmp_path,
            prompt=tmp_path / "prompt.md", skills=(),
            context_files=(), source_repos=("owner.invalid/repo",),
        ))
    message = str(error.value)
    assert "source_repos[0]=owner.invalid/repo" in message
    assert str(repo_dir) in message
    assert f"git clone git@github.com:owner.invalid/repo.git {repo_dir}" in message


def test_validate_config_missing_repo_dir_quotes_a_spaced_path(tmp_path):
    """Issue #2034: the printed repair is runnable as written —
    `shlex.split` yields the spaced repo_dir as one argument."""
    repo_dir = tmp_path / "Orbi Work" / "missing-repo"
    with pytest.raises(FileNotFoundError) as error:
        runner.validate_config(config_domain.RunnerConfig(
            repo_dir=repo_dir, deploy_home=tmp_path,
            prompt=tmp_path / "prompt.md", skills=(),
            context_files=(), source_repos=("owner.invalid/repo",),
        ))
    command = str(error.value).split("clone it there: ", 1)[1]
    assert shlex.split(command) == [
        "git", "clone", "git@github.com:owner.invalid/repo.git", str(repo_dir),
    ]


def _git_checkout(path: Path) -> Path:
    """A real Git checkout with one commit (verified against the real
    CLI; the commit lets `git worktree add` check a branch out)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("repo", encoding="utf-8")
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(
        ["git", *identity, "add", "README.md"],
        cwd=path, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", *identity, "commit", "-q", "-m", "init"],
        cwd=path, check=True, capture_output=True,
    )
    return path


def _base_config(tmp_path: Path) -> config_domain.RunnerConfig:
    """The minimal valid single-repo config (no repositories key)."""
    prompt = tmp_path / "prompt.md"
    prompt_review = tmp_path / "prompt_review.md"
    for path in (prompt, prompt_review):
        path.write_text("ok", encoding="utf-8")
    return config_domain.RunnerConfig(
        repo_dir=tmp_path,
        # Issue #330: the bootstrap deployment — home == delivery checkout.
        deploy_home=tmp_path,
        prompt=prompt,
        prompt_review=prompt_review,
        skills=(),
        context_files=(),
    )


def test_validate_config_accepts_repository_git_checkout(tmp_path):
    """Issue #134: a registered path that is a real Git checkout passes."""
    checkout = _git_checkout(tmp_path / "pilot")
    config = _base_config(tmp_path)
    config = dataclasses.replace(config, repositories=[{
        "name": "pilot",
        "path": checkout,
        "github": "owner/pilot",
        "base_branch": "main",
    }])
    runner.validate_config(config)


def test_validate_config_accepts_repository_linked_worktree(tmp_path):
    """Issue #134: a linked worktree (a .git FILE, not a directory) is a
    Git checkout too."""
    main_repo = _git_checkout(tmp_path / "main")
    worktree = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(worktree)],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    assert (worktree / ".git").is_file()
    config = _base_config(tmp_path)
    config = dataclasses.replace(config, repositories=[{
        "name": "wt",
        "path": worktree,
        "github": "owner/pilot",
        "base_branch": "main",
    }])
    runner.validate_config(config)


def test_validate_config_rejects_missing_repository_path(tmp_path):
    """Issue #134: a registered path that does not exist is rejected."""
    config = _base_config(tmp_path)
    config = dataclasses.replace(config, repositories=[{
        "name": "pilot",
        "path": tmp_path / "no-such-checkout",
        "github": "owner/pilot",
        "base_branch": "main",
    }])
    with pytest.raises(FileNotFoundError, match="no-such-checkout"):
        runner.validate_config(config)


def test_validate_config_rejects_repository_path_not_a_git_checkout(
    tmp_path,
):
    """Issue #134: an existing path without a .git (file or directory)
    is not a Git checkout and is rejected."""
    plain = tmp_path / "plain"
    plain.mkdir()
    config = _base_config(tmp_path)
    config = dataclasses.replace(config, repositories=[{
        "name": "plain",
        "path": plain,
        "github": "owner/plain",
        "base_branch": "main",
    }])
    with pytest.raises(ValueError, match="not a git checkout"):
        runner.validate_config(config)


# --- Issue #1918: the App installation id of this deployment ----------------

def test_load_config_defaults_the_installation_id_to_none(tmp_path):
    """Omitted -> None: the missing-permission comment links the account's
    installation list instead of a guessed id."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).installation_id is None


def test_load_config_reads_the_installation_id(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ninstallation_id = 4242\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).installation_id == 4242


@pytest.mark.parametrize("value", ['"4242"', "true", "0", "-1", "4.5"])
def test_load_config_rejects_an_invalid_installation_id(tmp_path, value):
    """A guessed id would send the reader to another installation's page."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"installation_id = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="installation_id must be a positive"):
        config_domain.load_config(config_path)

def test_load_config_reads_the_insights_timer_switch(tmp_path):
    """Issue #2609: ``insights_timer`` is a host boolean; absent means the
    weekly timer is installed, false means none is."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\ninsights_timer = false\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).insights_timer is False


@pytest.mark.parametrize("value", ['"false"', "0", "[]"])
def test_load_config_rejects_a_non_boolean_insights_timer(tmp_path, value):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner/repo"]\ninsights_timer = {value}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="insights_timer must be a boolean"):
        config_domain.load_config(config_path)
