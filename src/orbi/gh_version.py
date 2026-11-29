"""The GitHub CLI floor: ONE `gh --version` probe (Issue #2497).

The docs state the minimum `gh` — 2.99.0, because the queue scans need
`gh api --paginate --slurp` (2.48.0) and the native `blockedBy` field
(2.94.0), and `orbi draft --create` uploads a draft's images with
`gh issue create --attach` (2.99.0) — but nothing used to read it. A
distribution package (Ubuntu 24.04 ships 2.45.0) passed `orbi setup`
and then every tick failed with `unknown flag: --slurp` / `Unknown JSON
field: "blockedBy"`, with no Issue ever claimed.

This module owns the ONE probe and its finding. Both gates use it —
`orbi setup` (`setup_checks.check_commands`) and `orbi check`
(`setup_checks.run_machine_checks`) — and each passes its own error
factory and documentation links in, so the module imports neither gate.
"""
from __future__ import annotations

import re

# The minimum gh `orbi setup` and `orbi check` accept — the value
# docs/getting-started.mdx and docs/setup.mdx state (a test pins the two
# together, so a raised floor cannot leave the docs behind).
GH_MINIMUM_VERSION = (2, 99, 0)

# gh prints `gh version 2.45.0 (2024-05-01)` as its first line (verified
# against the real CLI). A trailing pre-release/suffix bump is refused as
# unparsable rather than read as the release it decorates.
_VERSION_LINE = re.compile(r"^gh version (\d+)\.(\d+)\.(\d+)(?:\s|$)")


def version_text(version: tuple[int, ...]) -> str:
    """`(2, 99, 0)` rendered as `2.99.0` — the form the docs state."""
    return ".".join(str(part) for part in version)


def parse_version(output: str) -> tuple[int, int, int] | None:
    """The (major, minor, patch) of a `gh --version` report, else None.

    Only the first non-empty line is read: that is where gh puts the
    version. Any other shape yields None so the caller reports the line
    it actually saw instead of guessing a version.
    """
    lines = [line.strip() for line in str(output or "").splitlines()
             if line.strip()]
    if not lines:
        return None
    match = _VERSION_LINE.match(lines[0])
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def seen_output(output: str) -> str:
    """The line the probe could not read, verbatim (or `<empty>`)."""
    lines = [line.strip() for line in str(output or "").splitlines()
             if line.strip()]
    return lines[0] if lines else "<empty>"


def check_gh_version(run_command, error, docs) -> tuple[int, int, int]:
    """The installed `gh` meets :data:`GH_MINIMUM_VERSION`.

    Executes `gh --version` (the docs' own verification command) and
    raises `error(check, reason, fix, docs)` when the probe fails, the
    report cannot be parsed, or the version is older than the minimum —
    the reason always names the installed version (or the unreadable
    line) and the minimum. Returns the parsed version on success.
    """
    minimum = version_text(GH_MINIMUM_VERSION)

    def finding(reason: str):
        return error(
            "gh",
            reason,
            f"upgrade gh to >= {minimum} from the official GitHub CLI "
            "packages (a distribution package can be older: Ubuntu 24.04 "
            "ships 2.45.0; https://cli.github.com/)",
            docs["gh"],
        )

    try:
        output = run_command(["gh", "--version"], timeout=30)
    except Exception as exc:
        stderr = (getattr(exc, "stderr", None) or "").strip()
        detail = " ".join(stderr.split()) or str(exc)
        raise finding(f"gh --version failed: {detail}") from exc
    version = parse_version(output)
    if version is None:
        raise finding(
            f"cannot parse gh --version output: {seen_output(output)}"
        )
    if version < GH_MINIMUM_VERSION:
        raise finding(
            f"gh {version_text(version)} is too old "
            f"(orbi requires >= {minimum})"
        )
    return version
