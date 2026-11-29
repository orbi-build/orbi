"""The GitHub CLI floor (Issue #2497): `orbi.gh_version`.

One probe and one minimum constant. `orbi setup` and `orbi check` must
refuse a `gh` older than the documented minimum (2.99.0) with a message
naming the installed version and the minimum, instead of passing and then
failing every tick with `unknown flag: --slurp` / `Unknown JSON field:
"blockedBy"`. The probe raises the caller's error type, so both gates
report the same finding through their own channel.
"""
import subprocess
from pathlib import Path

import pytest

from orbi import gh_version, setup_checks

REPO_ROOT = Path(__file__).resolve().parent.parent

ERROR = setup_checks.CheckError
DOCS = setup_checks.DOCS_LINKS

# The real shape of `gh --version` (verified against the real CLI): the
# first line carries the version, the second the release URL.
GH_245 = (
    "gh version 2.45.0 (2024-05-01)\n"
    "https://github.com/cli/cli/releases/tag/v2.45.0\n"
)


def _probe(output=str(GH_245), *, calls=None):
    def run(command, **kwargs):
        if calls is not None:
            calls.append(list(command))
        return output

    return gh_version.check_gh_version(run, ERROR, DOCS)


def test_too_old_gh_names_the_installed_version_and_the_minimum():
    """Acceptance 1: `gh version 2.45.0` (Ubuntu 24.04's package) fails
    with one finding naming both 2.45.0 and 2.99.0."""
    with pytest.raises(ERROR) as excinfo:
        _probe()
    failure = excinfo.value
    assert failure.check == "gh"
    assert "2.45.0" in failure.reason
    assert "2.99.0" in failure.reason
    assert failure.fix and "2.99.0" in failure.fix
    assert failure.docs == DOCS["gh"]


@pytest.mark.parametrize(
    "output",
    [
        "gh version 2.99.0 (2025-01-01)\n",
        "gh version 2.104.0 (2025-05-01)\n",
        "gh version 3.0.0 (2026-01-01)\n",
    ],
)
def test_the_minimum_and_newer_versions_pass(output):
    """Acceptance 2: the documented minimum and anything newer pass."""
    calls: list[list[str]] = []
    version = _probe(output, calls=calls)
    assert calls == [["gh", "--version"]]
    assert ".".join(str(part) for part in version) == output.split()[2]


def test_an_unparsable_version_line_is_shown_in_the_finding():
    """Acceptance 3: a line the probe cannot read is reported verbatim."""
    with pytest.raises(ERROR) as excinfo:
        _probe("gh version two-point-oh\n")
    failure = excinfo.value
    assert failure.check == "gh"
    assert "gh version two-point-oh" in failure.reason


def test_an_empty_version_report_is_reported_as_seen():
    with pytest.raises(ERROR) as excinfo:
        _probe("   \n")
    assert "gh --version" in excinfo.value.reason


def test_a_failing_version_probe_carries_the_stderr_detail():
    def broken(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, stderr="gh: command not found\n",
        )

    with pytest.raises(ERROR) as excinfo:
        gh_version.check_gh_version(broken, ERROR, DOCS)
    failure = excinfo.value
    assert failure.check == "gh"
    assert failure.reason == "gh --version failed: gh: command not found"


def test_a_probe_error_without_stderr_still_names_the_failure():
    def broken(command, **kwargs):
        raise OSError("no such file or directory")

    with pytest.raises(ERROR) as excinfo:
        gh_version.check_gh_version(broken, ERROR, DOCS)
    assert excinfo.value.reason == (
        "gh --version failed: no such file or directory"
    )


def test_the_minimum_constant_is_the_version_the_docs_state():
    """The Issue's requirement: ONE constant, the value the docs state."""
    documented = ".".join(str(part) for part in gh_version.GH_MINIMUM_VERSION)
    assert documented == "2.99.0"
    for page in ("getting-started.mdx", "setup.mdx"):
        text = (REPO_ROOT / "docs" / page).read_text(encoding="utf-8")
        assert documented in text, f"docs/{page} must state {documented}"
