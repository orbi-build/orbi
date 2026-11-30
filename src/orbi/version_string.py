"""The ONE version-string parser (Issue #2404).

A Milestone title (`v0.7.78`), an installed distribution version
(`0.7.76`), an engine source tag (`v1.2.3-rc1`) and a release tag are all
version strings, and four places used to decide on their own what a version
string is. Here every one of them parses into the same structured parts;
each caller then applies its OWN accept policy to those parts
(`orbi.runner._parse_version_title`, `orbi.runner_source`,
`orbi.engine_source.parse_semver_tag`, and the release tag shape below), so
two callers can only disagree about what they ACCEPT, never about what the
string says.

The release tag shape (a lowercase `v` plus two or more numeric parts) is
the one policy with two call sites — `orbi.release` validates it at claim
time, `orbi.release_git` at execution time — so it stays one
implementation, `release_tag_version`, used by both.

No database, queue, daemon or fallback: one pure function over a string.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# prefix | dot-separated numeric parts | optional pre-release | optional
# build. Deliberately permissive: every accept decision belongs to a caller.
_VERSION_STRING_PATTERN = re.compile(
    r"(?P<prefix>[vV]?)"
    r"(?P<numbers>[0-9]+(?:\.[0-9]+)*)"
    r"(?:-(?P<pre_release>[0-9A-Za-z.-]+))?"
    r"(?:\+(?P<build>[0-9A-Za-z.-]+))?"
)


@dataclass(frozen=True)
class VersionString:
    """The parts of one parsed version string, before any accept policy."""

    prefix: str
    numbers: tuple[str, ...]
    pre_release: str | None
    build: str | None

    @property
    def parts(self) -> tuple[int, ...]:
        """The numeric parts as integers, in order."""
        return tuple(int(number) for number in self.numbers)

    @property
    def text(self) -> str:
        """The numeric version without prefix or suffix (`1.2.3`)."""
        return ".".join(self.numbers)

    @property
    def has_leading_zero(self) -> bool:
        """Whether a numeric part is written with a leading zero (`01`)."""
        return any(
            len(number) > 1 and number.startswith("0")
            for number in self.numbers
        )


def parse(value: object) -> VersionString | None:
    """Parse one version string; None when the value is not one."""
    if not isinstance(value, str):
        return None
    match = _VERSION_STRING_PATTERN.fullmatch(value)
    if match is None:
        return None
    return VersionString(
        prefix=match["prefix"],
        numbers=tuple(match["numbers"].split(".")),
        pre_release=match["pre_release"],
        build=match["build"],
    )


def release_tag_version(tag: str) -> str | None:
    """The metadata version (`X.Y.Z`) one release tag names, or None.

    The accept policy `orbi.release` (claim time) and `orbi.release_git`
    (execution time) share: a lowercase `v`, two or more numeric parts, no
    pre-release and no build metadata.
    """
    parsed = parse(tag)
    if (
        parsed is None or parsed.prefix != "v" or len(parsed.numbers) < 2
        or parsed.pre_release is not None or parsed.build is not None
    ):
        return None
    return parsed.text
