"""Behavioral tests for `orbi config` (Issue #2692).

The command is the public read-only view of the Runner's effective
configuration: host values, repository policy precedence, the policy
read state and the exit codes, plus the effective base branch on
`orbi status`.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.cli as cli
import orbi.cli_config as cli_config
import orbi.cli_status as cli_status
import orbi.effective_config as effective_config
import orbi.repo_config as repo_config
import orbi.scheduler as scheduler
import orbi.status_observe as status_observe
from orbi.config import RunnerConfig, load_config
from seam import seam

REPO = "acme/shop"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _contents(policy_text: str, *, sha: str = "1a2b3c4") -> str:
    return json.dumps({
        "sha": sha,
        "size": len(policy_text.encode("utf-8")),
        "type": "file",
        "encoding": "base64",
        "content": _b64(policy_text),
    })


def _write_config(tmp_path: Path, *, extra: str = "",
                  repos_entries: str = "") -> Path:
    checkout = tmp_path / "checkout"
    (checkout / "prompts").mkdir(parents=True)
    for name in ("prompt.md", "prompt_review.md"):
        (checkout / "prompts" / name).write_text("prompt", encoding="utf-8")
    (tmp_path / "HOST.md").write_text("host context", encoding="utf-8")
    (checkout / ".git").mkdir()
    lines = [
        f'source_repos = ["{REPO}"]',
        f'repo_dir = "{checkout}"',
        f'deploy_home = "{checkout}"',
        "context_files = [\"HOST.md\"]",
        "max_concurrency = 2",
        "pi_extensions = [{source = \"npm:demo@1.2.3\"}]",
    ]
    if extra:
        lines.append(extra)
    if repos_entries:
        lines.append(repos_entries)
    config = tmp_path / "orbi.toml"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config


def _policy_fake(answer, calls: list):
    def fake(command, **kwargs):
        calls.append(command)
        return answer(command, **kwargs)
    return fake


def _docs_keys() -> list[str]:
    text = (
        Path(__file__).resolve().parent.parent / "docs" / "configuration.mdx"
    ).read_text(encoding="utf-8")
    keys: list[str] = []
    mode = None
    for line in text.splitlines():
        if not line.startswith("|"):
            mode = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 5 and cells[0] == "Key":
            mode = "first"
            continue
        if len(cells) >= 5 and cells[0] == "Where":
            mode = "second"
            continue
        cell = cells[0] if mode == "first" else cells[1]
        match = re.fullmatch(r"`([^`]+)`", cell)
        if match:
            keys.append(match.group(1))
    return keys


def test_documented_keys_match_every_configuration_key_table(monkeypatch):
    config = load_config(
        Path(__file__).resolve().parent.parent
        / "src" / "orbi" / "example_config.toml",
        check_provider_api_keys=False,
    )
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(""))
    document = cli_config.build_document(config, config.source_repos)
    assert list(document["repositories"][0]["keys"]) == _docs_keys()


def test_config_text_and_json_show_effective_values_and_sources(
    tmp_path, monkeypatch, capsys,
):
    policy = (
        'base_branch = "release-policy"\n'
        'active_milestone = "v0.7.91"\n'
        'dispatch_label = "queued-label"\n'
        'context_files = ["docs/agents.md"]\n'
        "release_confirmation = true\n"
    )
    config = _write_config(
        tmp_path,
        extra='active_milestone = "v0.1"\nbase_branch = "host-base"',
        repos_entries=(
            f'[[repositories]]\nname = "shop"\n'
            f'path = "{tmp_path / "checkout"}"\n'
            f'github = "{REPO}"\nbase_branch = "release-entry"\n'
        ),
    )
    calls: list = []
    monkeypatch.setattr(seam, "run_command", _policy_fake(
        lambda command, **kwargs: _contents(policy), calls,
    ))
    code = cli.main(["config", "--config", str(config)])
    out = capsys.readouterr().out
    assert code == 0
    assert f"config: {config.resolve()}" in out
    assert f"repository: {REPO}" in out
    assert "  policy: file sha=1a2b3c4" in out
    assert "  base_branch = release-policy (repository)" in out
    assert "  active_milestone = v0.7.91 (repository)" in out
    assert "  dispatch_label = queued-label (repository)" in out
    assert "  release_confirmation = true (repository)" in out
    assert "  max_concurrency = 2 (host)" in out
    assert "  pi_model = - (default)" in out
    host_context = str((tmp_path / "HOST.md").resolve())
    assert (
        f"  context_files = host:[{host_context}] "
        "repository:[docs/agents.md]"
    ) in out
    assert "  deploy_home = " in out and "(host)" in out
    assert "  repositories.github = acme/shop (host)" in out

    code = cli.main(["config", "--config", str(config), "--json"])
    document = json.loads(capsys.readouterr().out)
    assert code == 0
    assert document["version"] == 1
    assert document["config"] == str(config.resolve())
    assert len(calls) == 2  # one policy read per invocation
    entry = document["repositories"][0]
    assert entry["repo"] == REPO
    assert entry["policy"] == {
        "state": "file", "sha": "1a2b3c4", "reason": None,
    }
    keys = entry["keys"]
    assert keys["base_branch"] == {
        "value": "release-policy", "source": "repository",
    }
    assert keys["dispatch_label"] == {
        "value": "queued-label", "source": "repository",
    }
    assert keys["release_confirmation"] == {
        "value": True, "source": "repository",
    }
    assert keys["context_files"] == {
        "host": [host_context],
        "repository": ["docs/agents.md"],
    }
    assert keys["max_concurrency"] == {"value": 2, "source": "host"}
    assert keys["pi_model"] == {"value": None, "source": "default"}
    assert keys["deploy_home"] == {
        "value": str((tmp_path / "checkout").resolve()),
        "source": "host",
    }
    host = load_config(config, check_provider_api_keys=False)
    assert keys["prompt"] == {
        "value": str(host.prompt), "source": "default",
    }
    assert keys["source_repos"] == {
        "value": [REPO], "source": "host",
    }
    assert keys["pi_extensions"] == {
        "value": [{"source": "npm:demo@1.2.3", "enabled": True, "env": {}}],
        "source": "host",
    }
    assert keys["repositories.path"] == {
        "value": str((tmp_path / "checkout").resolve()), "source": "host",
    }


def test_base_branch_host_source_comes_from_the_matching_repository_entry(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(
        tmp_path,
        repos_entries=(
            f'[[repositories]]\nname = "shop"\n'
            f'path = "{tmp_path / "checkout"}"\n'
            f'github = "{REPO}"\nbase_branch = "release"\n'
        ),
    )
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(
        'active_milestone = "v1"\n',
    ))
    code = cli.main(["config", "--config", str(config), "--json"])
    assert code == 0
    keys = json.loads(capsys.readouterr().out)["repositories"][0]["keys"]
    assert keys["base_branch"] == {"value": "release", "source": "host"}


def test_policy_absent_is_state_absent_and_exit_zero(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(tmp_path, extra='active_milestone = "v1"')

    def not_found(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command,
            output='{"message":"Not Found","status":"404"}',
            stderr="gh: Not Found (HTTP 404)",
        )

    monkeypatch.setattr(seam, "run_command", not_found)
    code = cli.main(["config", "--config", str(config)])
    out = capsys.readouterr().out
    assert code == 0
    assert "  policy: absent" in out
    assert "  active_milestone = v1 (host)" in out
    assert "  dispatch_label = ai-ready (default)" in out
    assert "  release_confirmation = false (default)" in out


@pytest.mark.parametrize(
    "fake, expected_reason",
    [
        (
            lambda command, **kwargs: (_ for _ in ()).throw(
                subprocess.CalledProcessError(
                    1, command, stderr="gh: HTTP 403 Forbidden",
                )
            ),
            "403",
        ),
        (
            lambda command, **kwargs: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(command, 30)
            ),
            "timed out",
        ),
        (
            lambda command, **kwargs: json.dumps([
                {"name": "orbi.toml", "type": "file"},
            ]),
            "not a file",
        ),
        (
            lambda command, **kwargs: json.dumps({
                "sha": "x", "content": "!!!not-base64!!!", "size": 4,
            }),
            "undecodable",
        ),
        (
            lambda command, **kwargs: json.dumps({
                "sha": "x", "content": _b64("x"), "type": "dir",
            }),
            "not a file",
        ),
        (
            lambda command, **kwargs: "not json",
            "invalid JSON",
        ),
    ],
)
def test_policy_read_failed_is_never_absent_and_exits_one(
    tmp_path, monkeypatch, capsys, fake, expected_reason,
):
    config = _write_config(tmp_path, extra='active_milestone = "v1"')
    monkeypatch.setattr(seam, "run_command", fake)
    code = cli.main(["config", "--config", str(config), "--json"])
    out = capsys.readouterr().out
    assert code == 1
    document = json.loads(out)
    policy = document["repositories"][0]["policy"]
    assert policy["state"] == "read_failed"
    assert expected_reason in policy["reason"]
    assert policy["sha"] is None
    keys = document["repositories"][0]["keys"]
    assert keys["active_milestone"] == {"value": "v1", "source": "host"}
    assert keys["dispatch_label"] == {"value": "ai-ready", "source": "default"}


def test_policy_invalid_shows_scan_values_and_exits_three(
    tmp_path, monkeypatch, capsys, caplog,
):
    config = _write_config(tmp_path, extra='active_milestone = "v1"')
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(
        'pi_model = "forbidden"\n',
    ))
    with caplog.at_level(logging.ERROR):
        code = cli.main(["config", "--config", str(config)])
    out = capsys.readouterr().out
    assert code == 3
    assert "  policy: invalid reason=" in out
    assert "host-only key" in out
    assert "  active_milestone = v1 (host)" in out
    assert "  dispatch_label = ai-ready (default)" in out
    assert "  release_confirmation = false (default)" in out


def test_config_repo_selector_and_unknown_repo(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(tmp_path)
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(""))
    code = cli.main(["config", "--config", str(config), "--repo", REPO])
    assert code == 0
    assert f"repository: {REPO}" in capsys.readouterr().out
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["config", "--config", str(config), "--repo", "other/repo"])
    assert excinfo.value.code == 2
    assert capsys.readouterr().out == ""


def test_config_without_config_resolves_the_installed_unit_config(
    tmp_path, monkeypatch, capsys, caplog,
):
    config = _write_config(tmp_path)
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    empty = tmp_path / "cwd"
    empty.mkdir()
    monkeypatch.chdir(empty)
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: config if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(""))
    with caplog.at_level(logging.INFO, logger="orbi.cli"):
        assert cli.main(["config", "--json"]) == 0
    assert "config_resolved_from_unit" in caplog.text
    assert json.loads(capsys.readouterr().out)["config"] == str(config.resolve())


def test_strict_policy_reader_raises_on_a_transport_failure():
    def broken(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr="gh: HTTP 403")

    with pytest.raises(repo_config.RepoConfigError, match="read failed"):
        repo_config.read_repo_config(
            REPO, path=".github/orbi.toml", strict=True,
            run_command=broken,
        )


def test_non_file_policy_read_still_returns_none_for_the_strict_reader():
    assert repo_config.read_repo_config(
        REPO, path=".github/orbi.toml", strict=True,
        run_command=lambda command, **kwargs: json.dumps([]),
    ) is None


def test_policy_state_helper_undecodable_utf8_and_repo_config_at_branches():
    raw = json.dumps({
        "sha": "x", "content": base64.b64encode(b"\xff\xfe").decode(),
    })
    read = repo_config.read_repo_config_state(
        REPO, path=".github/orbi.toml",
        run_command=lambda command, **kwargs: raw,
    )
    assert read.state == "read_failed"
    assert "undecodable" in read.reason


def test_config_value_render_helpers_cover_all_shapes():
    config = RunnerConfig(repositories=(
        {"name": "other", "path": Path("/x"), "github": "other/repo",
         "base_branch": "main", "config_path": ".github/orbi.toml"},
        {"name": "shop", "path": Path("/y"), "github": REPO,
         "base_branch": "release", "config_path": ".github/orbi.toml"},
    ))
    assert cli_config._entry_for(config, REPO)["name"] == "shop"
    assert cli_config._entry_for(config, "none/repo") is None
    assert cli_config._json_value({"a": Path("/x"), "b": (1, 2)}) == {
        "a": "/x", "b": [1, 2],
    }
    assert cli_config._text_value(None) == "-"
    assert cli_config._text_value(True) == "true"
    assert cli_config._text_value(False) == "false"
    assert cli_config._text_value([]) == "-"
    assert cli_config._text_value(["a", "b"]) == "a,b"
    assert cli_config._text_value({"b": 1, "a": 2}) == '{"a": 2, "b": 1}'
    assert cli_config._text_value(3) == "3"
    assert cli_config._text_list([]) == "[]"
    assert cli_config._text_list(["a"]) == "[a]"
    assert cli_config.exit_code({
        "repositories": [
            {"policy": {"state": "read_failed"}},
            {"policy": {"state": "invalid"}},
        ],
    }) == 3
    assert cli_config.exit_code({
        "repositories": [{"policy": {"state": "invalid"}}],
    }) == 3
    assert cli_config.exit_code({
        "repositories": [{"policy": {"state": "absent"}}],
    }) == 0


def test_status_shows_effective_base_branch_with_one_policy_read(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(
        tmp_path,
        repos_entries=(
            f'[[repositories]]\nname = "shop"\n'
            f'path = "{tmp_path / "checkout"}"\n'
            f'github = "{REPO}"\nbase_branch = "release-entry"\n'
        ),
    )
    loaded = load_config(config, check_provider_api_keys=False)
    calls: list = []
    monkeypatch.setattr(seam, "run_command", _policy_fake(
        lambda command, **kwargs: _contents('base_branch = "release"\n'),
        calls,
    ))

    def read_ready(repo):
        milestone, label, _ = effective_config.resolve_repo_context(
            loaded, repo, loaded.active_milestone,
        )
        return {"number": 1, "title": f"{milestone}:{label}"}

    scope = status_observe.parse_scope(loaded.source_repos)
    observer = status_observe.StatusObserver(
        loaded, scope,
        read_issues=lambda repo: [],
        read_ready=read_ready,
        read_result=lambda repo: None,
        read_base=lambda repo_dir, branch: f"sha-{branch}",
        base_branch_for=lambda repo: effective_config.effective_base_branch(
            loaded, repo),
    )
    observer.refresh()
    assert len(calls) == 1
    report = cli_status.status_report(loaded, scope, observer)
    assert f"  base: release sha-release" in report
    document = cli_status.status_document(loaded, scope, observer)
    assert document["repositories"][0]["base"] == {
        "branch": "release", "sha": "sha-release",
    }


def test_status_base_branch_falls_back_to_repository_entry_and_host(
    tmp_path, monkeypatch,
):
    config = _write_config(
        tmp_path,
        repos_entries=(
            f'[[repositories]]\nname = "shop"\n'
            f'path = "{tmp_path / "checkout"}"\n'
            f'github = "{REPO}"\nbase_branch = "release-entry"\n'
        ),
    )
    loaded = load_config(config, check_provider_api_keys=False)

    def not_found(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, output='{"message":"Not Found","status":"404"}',
        )

    monkeypatch.setattr(seam, "run_command", not_found)
    assert effective_config.effective_base_branch(loaded, REPO) == (
        "release-entry"
    )


def test_status_base_branch_falls_back_when_policy_is_invalid(
    tmp_path, monkeypatch,
):
    config = _write_config(tmp_path)
    loaded = load_config(config, check_provider_api_keys=False)
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _contents(
        'pi_model = "forbidden"\n',
    ))
    assert effective_config.effective_base_branch(loaded, REPO) == "main"


def test_config_writes_nothing(tmp_path, monkeypatch, capsys):
    config = _write_config(tmp_path)
    calls: list = []
    monkeypatch.setattr(seam, "run_command", _policy_fake(
        lambda command, **kwargs: _contents(""), calls,
    ))
    assert cli.main(["config", "--config", str(config), "--json"]) == 0
    assert calls == [["gh", "api", f"repos/{REPO}/contents/.github/orbi.toml"]]
    capsys.readouterr()
