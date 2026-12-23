"""`orbi config`: every setting's effective value and source (Issue #2692).

Read-only. One block per configured repository; `--json` prints the same
values as a versioned document. The key order is the Key column of every
key table in `docs/configuration.mdx`, then the fields of the matching
`[[repositories]]` entry. Values and precedence come from the Runner's
own resolution: `repo_config.resolve_policy` / `effective_config` for
the policy keys, the loaded `RunnerConfig` for the host keys, and the
policy file's read state (file / absent / read_failed / invalid).
"""
from __future__ import annotations

import json

from orbi import json_output, repo_config, status_observe
from orbi import config as config_domain
from orbi.delivery_labels import queue_label

CONFIG_VERSION = 1  # bumped whenever this document's shape changes.

# The Key column of every key table in docs/configuration.mdx, in order.
DOCUMENTED_KEYS = (
    "release_confirmation",
    "source_repos",
    "repo_dir",
    "deploy_home",
    "workspace_root",
    "base_branch",
    "git_transport",
    "engine_source_track",
    "allow_stale_runner",
    "max_concurrency",
    "unit_name",
    "insights_timer",
    "active_milestone",
    "auto_next_milestone",
    "version_file",
    "worktree_retain_hours",
    "keep_failed_worktrees",
    "worktree_free_floor_mb",
    "pi_providers",
    "pi_provider",
    "pi_model",
    "pi_thinking",
    "pi_executable",
    "pi_extensions",
    "review_pi_provider",
    "review_pi_model",
    "review_pi_thinking",
    "model_wait_probe_url",
    "model_wait_probe_seconds",
    "model_wait_dead_seconds",
    "prompt",
    "prompt_review",
    "skills",
    "context_files",
    "attribution_footer",
    "attribution_link",
    "dispatch_label",
    "human_review_gate",
    "issue_comments_limit",
    "release_ci_wait_seconds",
    "release_deliveries_wait_seconds",
    "clarify_thin_tickets",
    "steering_enabled",
    "steering_poll_seconds",
    "steering_max_rounds",
    "health_alert_repo",
    "message_language",
    "installation_id",
    "status_url",
    "telegram_chat_id",
)

REPOSITORY_ONLY_KEYS = frozenset({"dispatch_label", "release_confirmation"})
POLICY_OVERRIDABLE_KEYS = frozenset({
    "base_branch", "active_milestone", "auto_next_milestone",
    "context_files", "clarify_thin_tickets", "steering_enabled",
    "steering_poll_seconds", "steering_max_rounds", "message_language",
})
REPOSITORY_ENTRY_FIELDS = (
    "name", "path", "github", "base_branch", "config_path",
)


def register_cli(subparsers, common) -> None:
    """Register `orbi config [--repo OWNER/REPO] [--json]`."""
    help_text = (
        "read-only; shows each key's effective value and source and "
        "changes nothing; --config selects which file to read"
    )
    parser = subparsers.add_parser(
        "config", parents=[common], help=help_text,
        description=help_text,
    )
    parser.add_argument(
        "--repo", default=None,
        help="show exactly this configured source repository",
    )
    json_output.register_json_argument(parser, effect="writes nothing")


def _json_value(value: object) -> object:
    """The JSON value of one RunnerConfig / policy field."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return str(value)


def _text_value(value: object) -> str:
    """The text view of one JSON value (`-` for an unset value)."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, list):
        return ",".join(_text_value(item) for item in value) if value else "-"
    return str(value)


def _text_list(values: list) -> str:
    return "[" + ",".join(_text_value(item) for item in values) + "]"


def _entry_for(config: config_domain.RunnerConfig,
               repo: str) -> dict | None:
    for entry in config.repositories:
        if entry.get("github") == repo:
            return entry
    return None


def _effective_keys(config: config_domain.RunnerConfig, repo: str,
                    read: repo_config.RepoConfigRead) -> dict:
    """Every documented key's effective value and source for one repo."""
    policy = read.policy if read.state == "file" else None
    entry = _entry_for(config, repo)
    host_keys = config.host_keys
    keys: dict = {}
    for key in DOCUMENTED_KEYS:
        if key == "release_confirmation":
            declared = (
                policy is not None
                and policy.release_confirmation is not None
            )
            keys[key] = (
                {"value": policy.release_confirmation, "source": "repository"}
                if declared else {"value": False, "source": "default"}
            )
            continue
        if key == "dispatch_label":
            declared = policy is not None and policy.dispatch_label is not None
            keys[key] = (
                {"value": policy.dispatch_label, "source": "repository"}
                if declared
                else {"value": queue_label(), "source": "default"}
            )
            continue
        if key == "context_files":
            repository_files = (
                list(policy.context_files)
                if policy is not None and policy.context_files is not None
                else []
            )
            keys[key] = {
                "host": [str(path) for path in config.context_files],
                "repository": repository_files,
            }
            continue
        if key == "base_branch":
            if policy is not None and policy.base_branch is not None:
                keys[key] = {
                    "value": policy.base_branch, "source": "repository",
                }
            elif entry is not None:
                keys[key] = {
                    "value": entry["base_branch"], "source": "host",
                }
            else:
                keys[key] = {
                    "value": config.base_branch,
                    "source": "host" if key in host_keys else "default",
                }
            continue
        if key in POLICY_OVERRIDABLE_KEYS:
            if policy is not None and getattr(policy, key) is not None:
                keys[key] = {
                    "value": _json_value(getattr(policy, key)),
                    "source": "repository",
                }
            else:
                keys[key] = {
                    "value": _json_value(getattr(config, key)),
                    "source": "host" if key in host_keys else "default",
                }
            continue
        keys[key] = {
            "value": _json_value(getattr(config, key)),
            "source": "host" if key in host_keys else "default",
        }
    if entry is not None:
        for field in REPOSITORY_ENTRY_FIELDS:
            keys[f"repositories.{field}"] = {
                "value": _json_value(entry[field]), "source": "host",
            }
    return keys


def build_document(config: config_domain.RunnerConfig,
                   repos: tuple[str, ...]) -> dict:
    """Build the `orbi config` document (the public JSON shape)."""
    repositories = []
    for repo in repos:
        read = repo_config.load_repo_policy_state(config, repo)
        repositories.append({
            "repo": repo,
            "policy": {
                "state": read.state,
                "sha": read.sha,
                "reason": read.reason,
            },
            "keys": _effective_keys(config, repo, read),
        })
    return {
        "config": str(config.config_path),
        "repositories": repositories,
    }


def _policy_line(policy: dict) -> str:
    if policy["state"] == "file":
        return f"policy: file sha={policy['sha']}"
    if policy["state"] == "absent":
        return "policy: absent"
    return f"policy: {policy['state']} reason={policy['reason']}"


def render_text(document: dict) -> str:
    """Render the text view from the same document `--json` prints."""
    lines = [f"config: {document['config']}"]
    for repo in document["repositories"]:
        lines.append(f"repository: {repo['repo']}")
        lines.append(f"  {_policy_line(repo['policy'])}")
        for key, entry in repo["keys"].items():
            if key == "context_files":
                lines.append(
                    f"  {key} = host:{_text_list(entry['host'])} "
                    f"repository:{_text_list(entry['repository'])}"
                )
            else:
                lines.append(
                    f"  {key} = {_text_value(entry['value'])} "
                    f"({entry['source']})"
                )
    return "\n".join(lines)


def exit_code(document: dict) -> int:
    """0 the answer is complete; 3 a policy is invalid; 1 a read failed."""
    states = {repo["policy"]["state"] for repo in document["repositories"]}
    if "invalid" in states:
        return 3
    if "read_failed" in states:
        return 1
    return 0


def command_config(config: config_domain.RunnerConfig, args, parser) -> int:
    """Run `orbi config` (read-only; the document is printed every time)."""
    try:
        scope = status_observe.parse_scope(config.source_repos, args.repo)
    except status_observe.StatusSelectorError as exc:
        parser.error(str(exc))
    document = build_document(config, scope.repos)
    if args.json:
        json_output.print_document(CONFIG_VERSION, document)
    else:
        print(render_text(document))
    return exit_code(document)
