'''Checkout-based installed-deployment selection for read-only commands (Issue #2721).'''
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.cli as cli
import orbi.deployment_inventory as inventory
import orbi.scheduler as scheduler
from conftest import git
from seam import seam


def _policy_contents() -> str:
    return json.dumps({
        "sha": "1a2b3c4", "size": 0, "type": "file",
        "encoding": "base64", "content": "",
    })


def _deployment(base: Path, name: str, *, repo: str | None = None,
                repo_dir: Path | None = None) -> tuple[Path, Path]:
    root = base / name
    root.mkdir()
    git(root, "init", "-q")
    prompts = root / "prompts"
    prompts.mkdir()
    for prompt_name in ("prompt.md", "prompt_review.md"):
        (prompts / prompt_name).write_text("prompt", encoding="utf-8")
    config = base / f"{name}.toml"
    target = root if repo_dir is None else repo_dir
    target_repo = repo or f"acme/{name}"
    config.write_text(
        f'source_repos = ["{target_repo}"]\n'
        f'repo_dir = "{target}"\n'
        f'deploy_home = "{root}"\n'
        "max_concurrency = 1\n",
        encoding="utf-8",
    )
    return root, config


def _install_units(base: Path, monkeypatch,
                   configs: dict[str, Path]) -> dict[Path, Path]:
    units = base / "units"
    units.mkdir(exist_ok=True)
    mapping: dict[Path, Path] = {}
    for unit_name, config in configs.items():
        unit = units / unit_name
        unit.write_text("unit", encoding="utf-8")
        mapping[unit] = config
    fake = SimpleNamespace(
        installed_unit_dir=lambda: units,
        unit_config=mapping.get,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    return mapping


def _two_deployments(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    shop_root, shop_config = _deployment(tmp_path, "shop")
    docs_root, docs_config = _deployment(tmp_path, "docs")
    _install_units(tmp_path, monkeypatch, {
        "orbi-shop@.service": shop_config,
        "orbi-docs@.service": docs_config,
    })
    return shop_root, shop_config, docs_root, docs_config


@pytest.mark.parametrize("argv", [
    ["status"],
    ["config"],
    ["explain", "42"],
    ["doctor"],
    ["session"],
    ["check"],
])
def test_shared_resolver_selects_the_checkout_for_read_only_commands(
    tmp_path, monkeypatch, caplog, argv,
):
    shop_root, shop_config, docs_root, docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )
    for root, expected in (
        (shop_root, shop_config),
        (docs_root, docs_config),
    ):
        nested = root / "src" / "nested"
        nested.mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(nested)
        args = cli.build_parser("demo").parse_args(argv)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="orbi.cli"):
            candidates = cli.resolve_config_path(args, argv)
        assert len(candidates) == 2
        assert args.config == expected.resolve()
        assert "config_resolved_from_unit" in caplog.text
        assert f"path={expected.resolve()}" in caplog.text


@pytest.mark.parametrize("argv, expected_candidates", [
    ([], 0),
    (["add", "Title"], 0),
    (["milestone", "set", "v1"], 0),
    (["setup"], 0),
    (["insights"], 2),
])
def test_non_inspection_commands_never_get_checkout_selection(
    tmp_path, monkeypatch, argv, expected_candidates,
):
    shop_root, _shop_config, _docs_root, _docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )
    monkeypatch.chdir(shop_root)
    args = cli.build_parser("demo").parse_args(argv)
    candidates = cli.resolve_config_path(args, argv)
    assert len(candidates) == expected_candidates
    assert args.config == Path("orbi.toml")


def test_insights_keeps_the_single_installed_config_behavior(
    tmp_path, monkeypatch,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    shop_root, shop_config = _deployment(tmp_path, "shop")
    _install_units(tmp_path, monkeypatch, {
        "orbi-shop@.service": shop_config,
    })
    monkeypatch.chdir(shop_root)
    args = cli.build_parser("demo").parse_args(["insights"])
    cli.resolve_config_path(args, ["insights"])
    assert args.config == shop_config.resolve()


def test_select_installed_config_handles_aliases_and_failure_modes(
    tmp_path, monkeypatch,
):
    shop_root, shop_config = _deployment(tmp_path, "shop")
    docs_root, docs_config = _deployment(tmp_path, "docs")
    alias = tmp_path / "shop-alias.toml"
    alias.symlink_to(shop_config)
    candidates = (
        (shop_config, "orbi-shop@.service"),
        (alias, "orbi-shop@2.service"),
        (docs_config, "orbi-docs@.service"),
        (tmp_path / "missing.toml", "orbi-missing.service"),
    )
    assert inventory.select_installed_config(
        candidates, cwd=shop_root,
    ) == (shop_config.resolve(),
          "orbi-shop@.service, orbi-shop@2.service")
    assert inventory.select_installed_config(
        candidates, cwd=docs_root,
    ) == (docs_config.resolve(), "orbi-docs@.service")
    # A nested repository and a different clone never match by prefix,
    # basename or remote slug.
    nested = shop_root / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    assert inventory.select_installed_config(candidates, cwd=nested) is None
    clone = tmp_path / "other" / "shop"
    clone.mkdir(parents=True)
    git(clone, "init", "-q")
    git(clone, "remote", "add", "origin", "https://github.com/acme/shop.git")
    assert inventory.select_installed_config(candidates, cwd=clone) is None
    # Outside a checkout, with checkout matching disabled, and with no
    # existing candidate, no deployment is chosen.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert inventory.select_installed_config(candidates, cwd=plain) is None
    assert inventory.select_installed_config(
        candidates, checkout_match=False, cwd=shop_root,
    ) is None
    assert inventory.select_installed_config((), cwd=shop_root) is None
    missing_only = ((tmp_path / "missing.toml", "orbi-missing.service"),)
    assert inventory.select_installed_config(missing_only, cwd=shop_root) is None
    # Two distinct configs targeting the same checkout are ambiguous.
    _same_root, second = _deployment(
        tmp_path, "shop-two", repo="acme/shop", repo_dir=shop_root,
    )
    assert inventory.select_installed_config(
        ((shop_config, "orbi-shop@.service"),
         (second, "orbi-shop-two@.service")),
        cwd=shop_root,
    ) is None
    # An unreadable/invalid candidate prevents proving uniqueness.
    broken = tmp_path / "broken.toml"
    broken.write_text("repo_dir = [\n", encoding="utf-8")
    assert inventory.select_installed_config(
        ((shop_config, "orbi-shop@.service"),
         (broken, "orbi-broken@.service")),
        cwd=shop_root,
    ) is None


def test_git_checkout_root_handles_missing_and_empty_git(
    tmp_path, monkeypatch,
):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert inventory.git_checkout_root(plain) is None
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    assert inventory.git_checkout_root(plain) is None
    monkeypatch.setenv("PATH", "")
    assert inventory.git_checkout_root(plain) is None


def test_public_config_cli_switches_checkouts_and_matches_explicit_config(
    tmp_path, monkeypatch, capsys, caplog,
):
    shop_root, shop_config, docs_root, docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: _policy_contents(),
    )
    for root, expected, repo in (
        (shop_root, shop_config, "acme/shop"),
        (docs_root, docs_config, "acme/docs"),
    ):
        monkeypatch.chdir(root)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="orbi.cli"):
            assert cli.main(["config", "--json"]) == 0
        resolved_out = capsys.readouterr().out
        document = json.loads(resolved_out)
        assert document["version"] == 1
        assert document["config"] == str(expected.resolve())
        assert document["repositories"][0]["repo"] == repo
        assert "config_resolved_from_unit" in caplog.text
        assert cli.main([
            "config", "--json", "--config", str(expected),
        ]) == 0
        assert capsys.readouterr().out == resolved_out


def test_failures_keep_config_not_found_and_explicit_config_repairs(
    tmp_path, monkeypatch, capsys, caplog,
):
    shop_root, shop_config, _docs_root, docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: _policy_contents(),
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert cli.main(["config", "--json"]) == 1
    assert "config_not_found" in caplog.text
    assert str(shop_config.resolve()) in caplog.text
    assert str(docs_config.resolve()) in caplog.text
    assert capsys.readouterr().out == ""
    assert cli.main([
        "config", "--json", "--config", str(shop_config),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["config"] == str(
        shop_config.resolve(),
    )


def test_ambiguous_and_unreadable_candidates_fail_and_repair(
    tmp_path, monkeypatch, capsys, caplog,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: _policy_contents(),
    )
    shop_root, shop_config = _deployment(tmp_path, "shop")
    _same, duplicate = _deployment(
        tmp_path, "shop-duplicate", repo="acme/shop", repo_dir=shop_root,
    )
    _install_units(tmp_path, monkeypatch, {
        "orbi-shop@.service": shop_config,
        "orbi-shop-duplicate@.service": duplicate,
    })
    monkeypatch.chdir(shop_root)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert cli.main(["config", "--json"]) == 1
    assert "config_not_found" in caplog.text
    assert str(shop_config.resolve()) in caplog.text
    assert str(duplicate.resolve()) in caplog.text
    assert capsys.readouterr().out == ""
    assert cli.main([
        "config", "--json", "--config", str(shop_config),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["config"] == str(
        shop_config.resolve(),
    )
    caplog.clear()
    broken = tmp_path / "broken.toml"
    broken.write_text("repo_dir = [\n", encoding="utf-8")
    _install_units(tmp_path, monkeypatch, {
        "orbi-shop@.service": shop_config,
        "orbi-broken@.service": broken,
    })
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert cli.main(["config", "--json"]) == 1
    assert "config_not_found" in caplog.text
    assert str(broken.resolve()) in caplog.text
    assert cli.main([
        "config", "--json", "--config", str(shop_config),
    ]) == 0
    assert json.loads(capsys.readouterr().out)["config"] == str(
        shop_config.resolve(),
    )


def test_explicit_missing_path_and_invalid_local_config_keep_their_error(
    tmp_path, monkeypatch, capsys, caplog,
):
    shop_root, shop_config, _docs_root, _docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )
    monkeypatch.chdir(shop_root)
    missing = tmp_path / "missing.toml"
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert cli.main([
            "config", "--json", "--config", str(missing),
        ]) == 1
    assert "config_not_found" in caplog.text
    assert f"path={missing.resolve()}" in caplog.text
    assert "config_resolved_from_unit" not in caplog.text
    caplog.clear()
    (shop_root / "orbi.toml").write_text("not toml", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert cli.main(["config", "--json"]) == 1
    assert "config_invalid" in caplog.text
    assert "config_resolved_from_unit" not in caplog.text
    assert capsys.readouterr().out == ""


def test_discovery_selection_has_no_side_effects(
    tmp_path, monkeypatch, caplog,
):
    shop_root, shop_config, _docs_root, _docs_config = _two_deployments(
        tmp_path, monkeypatch,
    )

    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: pytest.fail(
            f"external command during discovery: {command}",
        ),
    )
    monkeypatch.chdir(shop_root)
    before = sorted(
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if ".git" not in path.parts
    )
    unit_contents = {
        path.name: path.read_text(encoding="utf-8")
        for path in (tmp_path / "units").iterdir()
    }
    config_bytes = {
        path: path.read_bytes()
        for path in (shop_config, _docs_config)
    }
    args = cli.build_parser("demo").parse_args(["status"])
    with caplog.at_level(logging.INFO, logger="orbi.cli"):
        cli.resolve_config_path(args, ["status"])
    assert args.config == shop_config.resolve()
    after = sorted(
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if ".git" not in path.parts
    )
    assert after == before
    assert {
        path.name: path.read_text(encoding="utf-8")
        for path in (tmp_path / "units").iterdir()
    } == unit_contents
    assert all(path.read_bytes() == data for path, data in config_bytes.items())
    assert "run_command" not in caplog.text
