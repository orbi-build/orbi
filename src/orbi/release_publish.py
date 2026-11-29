"""The GitHub Release publication step (Issue #2334).

`orbi.release_closeout.publish_release` composes the release notes and
delegates the GitHub writes here: the existence probe that reuses an
already published release, the in-place note upgrade of a legacy release
without this changelog, the create, and the reconciliation of a create
whose acknowledgement was lost.

Two lifecycle properties live in this module: an existing release is never
created a second time, and an ambiguous create error is decided by a
tag-based read-back — an adopted publication, a confirmed absence, or an
unconfirmed outcome that names the tag to inspect.

The module imports neither `orbi.release_closeout` nor `orbi.runner`: it is
the write side of the publication, and the closeout remains its caller.
"""
from __future__ import annotations

import subprocess

from orbi.failure import failure_detail
from orbi.progress import run_marker
from orbi.release_git import (
    release_create,
    release_edit_notes,
    release_view,
)

# The fields the ambiguous-create read-back needs (Issue #2334): the
# published object, its tag target and the notes this run wrote.
RELEASE_EVIDENCE_FIELDS = "tagName,url,body"
# "gh release view" answers a missing release with this sentence; anything
# else (a refused or unreadable read) is NOT evidence of an absent release.
RELEASE_ABSENT_MARKER = "not found"


def publish_release_for_tag(*, repo: str, tag: str, version: str,
                            changelog: str, notes: str,
                            release_commit: str, run_id: str) -> str | None:
    """Publish `notes` as the GitHub Release for `tag` — idempotently.

    A Release that already carries this changelog is reused; a legacy
    Release without it is upgraded in place; otherwise the Release is
    created from the EXISTING tag and the URL the CLI printed is the
    result. A create that raises is reconciled by tag before it is
    reported as a failure (Issue #2334).
    """
    try:
        release = release_view(repo, tag, fields=RELEASE_EVIDENCE_FIELDS)
        if changelog not in release.get("body", ""):
            release_edit_notes(repo, tag, notes=notes)
        return release.get("url") or None
    except subprocess.CalledProcessError as exc:
        if RELEASE_ABSENT_MARKER not in (exc.stderr or ""):
            raise
    try:
        created_url = release_create(repo, tag=tag, version=version, notes=notes)
    except subprocess.CalledProcessError as exc:
        # The reply may have been lost after GitHub stored the release (an
        # ambiguous 504). The read-back decides between an adopted
        # publication and a failed or unconfirmed one — never a second
        # create, never a note edit.
        return reconcile_lost_release_create(
            repo=repo, tag=tag, release_commit=release_commit,
            run_id=run_id, create_error=exc,
        )
    if created_url is not None:
        return created_url
    try:
        return release_view(repo, tag, fields="tagName,url").get("url") or None
    except (subprocess.CalledProcessError, ValueError):
        return None


def reconcile_lost_release_create(
        *, repo: str, tag: str, release_commit: str, run_id: str,
        create_error: BaseException,
) -> str | None:
    """Reconcile a `gh release create` whose acknowledgement was lost.

    A create that raised may still have landed (a 504 answered after the
    write), so the error alone cannot say the publication failed. The
    expected release is read back ONCE by tag, under the bounded read
    policy of `release_view`, and adopted ONLY when the object GitHub
    returns is this run's own publication: the expected tag target
    (`tagName`), the release commit and the run marker in its notes.

    A confirmed absence re-raises the original create error — the
    publication really failed. An unreadable or conflicting answer raises
    a failure that reports the publication as unconfirmed and names the
    tag to inspect, because the outcome is unknown and never guessed. The
    release is never created a second time, and somebody else's notes are
    never edited to manufacture agreement.
    """
    detail = failure_detail(create_error)
    try:
        release = release_view(repo, tag, fields=RELEASE_EVIDENCE_FIELDS)
    except (subprocess.CalledProcessError, ValueError) as exc:
        if RELEASE_ABSENT_MARKER in (getattr(exc, "stderr", None) or ""):
            raise create_error
        raise RuntimeError(
            f"release {tag}: publication unconfirmed — `gh release create` "
            f"failed ({detail}) and the release could not be read back "
            f"({failure_detail(exc)}); inspect the release for tag {tag} in "
            f"{repo} before retrying"
        ) from exc
    notes = release.get("body") or ""
    if (release.get("tagName") != tag
            or run_marker(run_id) not in notes
            or f"- release commit: `{release_commit}`" not in notes):
        raise RuntimeError(
            f"release {tag}: publication unconfirmed — `gh release create` "
            f"failed ({detail}) and the release for tag {tag} in {repo} does "
            "not carry this run's notes (tag target, release commit or run "
            f"marker); inspect {release.get('url') or tag} in {repo} before "
            "retrying"
        )
    return release.get("url") or None
