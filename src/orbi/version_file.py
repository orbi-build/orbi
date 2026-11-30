"""The ONE version-file detection rule (Issue #2402).

`orbi.release` feeds it the frozen commit's local root tree and
`/orbi milestone` the base branch's GitHub tree, so both always detect the
same file. An unreadable tree is the caller's failure to report: this leaf
only decides among the names it is given.
"""
from __future__ import annotations

from collections.abc import Iterable

from orbi.release_git import RELEASE_VERSION_FILE_OPTIONS


def detect_version_file(root_entries: Iterable[str]) -> str | None:
    """The first supported version file present in `root_entries`."""
    names = set(root_entries)
    return next(
        (candidate for candidate in RELEASE_VERSION_FILE_OPTIONS
         if candidate != "none" and candidate in names),
        None,
    )
