"""The `gh` invocations that provably only read GitHub (Issue #2572).

One rule, one implementation, two callers:

- `github.run_gh_read_command` asks it whether a failed request may be
  retried — a retried write could duplicate its side effect;
- `journal.run_command` asks it whether a delivery session may run the
  command at all. A delivery session reads GitHub, pushes its task branch
  and never writes Issues, labels or PRs: only the Runner writes delivery
  state, so anything outside this read surface is refused before a process
  starts, however the call path reached the seam (an evidence script that
  calls the engine's own reporting code included).

`gh api` is a read only when it carries no non-GET `--method`/`-X`
override (in either the two-token or the attached `-XPUT` form gh's own
flag parser accepts) and no request parameter or body: per gh's own
semantics the default method is GET normally and POST if any `-f`/`-F`
parameter was added, and `--input` supplies the request body, so only an
explicit `--method GET` keeps parameters on the query string — the flags
are gh's read/write semantics, not a call-site list. Every other subcommand
is a read only when its verb is in the fixed read set.

This module is a runtime leaf (standard library only): `journal` imports
only pure leaves, and `github` keeps its retry through the same rule
instead of a second copy.
"""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

# The read-only gh subcommand surface (the maintainer comment's enumerated
# read table). A verb missing from the set simply gets no read retry, while
# a write verb can never classify as retryable — or run in a delivery
# session.
READ_ONLY_SUBCOMMANDS = {
    ("issue", "list"), ("issue", "view"),
    ("pr", "list"), ("pr", "view"),
    ("release", "view"),
    ("repo", "view"),
    ("label", "list"),
    ("auth", "status"), ("auth", "token"),
}

# Set in the environment of every child session the Runner spawns
# (`pi_process._stream_pi_once`): the session boundary, never inherited from
# the Runner's own shell.
SESSION_ENV = "ORBI_DELIVERY_SESSION"


class DeliverySessionWriteRefused(RuntimeError):
    """A delivery session reached a GitHub write; only the Runner writes."""


def is_gh_command(command: Sequence[str]) -> bool:
    """Whether a command runs `gh`, whatever path form it was given as."""
    return bool(command) and Path(str(command[0])).name == "gh"


def is_read_only(command: Sequence[str]) -> bool:
    """Return whether a gh command is provably read-only.

    See the module docstring: `gh api` is classified from its own
    method/parameter flags, every other subcommand from the fixed read set.
    """
    if not is_gh_command(command) or len(command) < 3:
        return False
    if command[1] == "api":
        args = command[2:]
        method_get = False
        has_parameter = False
        for index, argument in enumerate(args):
            if argument in {"-X", "--method"} and index + 1 < len(args):
                if args[index + 1].upper() != "GET":
                    return False
                method_get = True
            elif argument.startswith("--method="):
                if argument.split("=", 1)[1].upper() != "GET":
                    return False
                method_get = True
            elif argument.startswith("-X") and len(argument) > 2:
                # gh's flag parser binds the value attached to the
                # shorthand (`-XPUT`), so that form overrides the method
                # exactly like the two-token one — and a write must never
                # classify as a read.
                if argument[2:].upper() != "GET":
                    return False
                method_get = True
            elif (
                argument in {"-f", "-F", "--raw-field", "--field", "--input"}
                or argument.startswith(
                    ("--raw-field=", "--field=", "--input="))
                or (argument.startswith(("-f", "-F")) and len(argument) > 2)
            ):
                has_parameter = True
        return method_get or not has_parameter
    return (command[1], command[2]) in READ_ONLY_SUBCOMMANDS


def refuse_session_write(
    command: Sequence[str], *, environ: Mapping[str, str] | None = None,
) -> None:
    """Refuse a GitHub write from a delivery session before it starts.

    The session boundary: while the child carries `SESSION_ENV`, a `gh`
    command outside the read surface raises instead of running, so no
    request reaches GitHub (Issue #2572). Every other command — a Git push,
    a test command — and every read runs unchanged; the Runner's own
    process carries no marker and writes exactly as before.
    """
    environment = os.environ if environ is None else environ
    if (
        environment.get(SESSION_ENV) != "1"
        or not is_gh_command(command)
        or is_read_only(command)
    ):
        return
    raise DeliverySessionWriteRefused(
        "writes from a delivery session are not allowed: "
        f"{' '.join(str(part) for part in command)}\n"
        "The session reads GitHub and pushes its task branch; only the "
        "Runner writes Issues, labels and PRs (Issue #2572).",
    )
