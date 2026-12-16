"""The one repository-aware decision for a PR's closing-Issue references.

GitHub lets a pull request close an Issue in another repository. Only a
closing reference whose repository is the repository under work is a local
Issue: a matching number in another repository is never inferred to be
local. Release notes and delivery insights both read this decision.
"""
from __future__ import annotations


def _reference_repository(reference: dict) -> str:
    repository = reference.get("repository")
    if not isinstance(repository, dict):
        raise ValueError("closing-Issue reference has no repository identity")
    name_with_owner = repository.get("nameWithOwner")
    if isinstance(name_with_owner, str) and name_with_owner:
        return name_with_owner
    owner = repository.get("owner")
    name = repository.get("name")
    login = owner.get("login") if isinstance(owner, dict) else None
    if isinstance(login, str) and login and isinstance(name, str) and name:
        return f"{login}/{name}"
    raise ValueError(
        "closing-Issue reference has malformed repository identity"
    )


def local_closing_issue(repo: str, reference: object) -> int | None:
    """Return the local Issue number for a closing reference, else None.

    A valid reference to another repository returns None. A reference
    without a usable number or repository identity is malformed evidence
    and raises ValueError; locality is never guessed from a matching
    number.
    """
    if not isinstance(reference, dict):
        raise ValueError("closing-Issue reference is malformed")
    number = reference.get("number")
    if not isinstance(number, int):
        raise ValueError("closing-Issue reference has malformed number")
    if _reference_repository(reference).lower() != repo.lower():
        return None
    return number
