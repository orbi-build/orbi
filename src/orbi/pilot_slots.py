"""Cross-process concurrency slots for Orbi.

The configured ``max_concurrency`` is enforced with one slot file per allowed
task under ``<repo_dir>/.orbi/slots/``. Each slot file is a plain file whose
exclusive ``flock(2)`` lock is the ownership token:

- Take: open the slot file (created if missing), try
  ``flock(fd, LOCK_EX | LOCK_NB)``, and only once the lock is held write the
  holder PID as observational metadata. The kernel grants the lock to at most
  one process at a time, so at most one Runner ever owns a given slot. No
  in-process counter, no GitHub label, no distributed lock, no stale-PID or
  age heuristic.
- Holder: the lock belongs to the open descriptor, not the PID. A live holder
  can never lose its slot based on elapsed time or a missing write — even if
  it pauses arbitrarily long before or after taking the lock.
- Delivery identity: after selecting a delivery the holder rewrites its slot
  file to ``<pid>\\n<repo>#<issue>`` (line 1 PID, line 2 repo#issue). Like
  the PID it is observational metadata; the flock stays the only ownership
  token. It lets another runner's resume scan skip exactly the in-flight
  deliveries (the pre-#809 whole-slot-dir guard starved every review).
- Release: closing the descriptor releases the lock (the kernel also releases
  it on any process exit). No atexit hook, signal handler or unlink protocol:
  a dead holder can never keep a slot, so an abnormal exit never deadlocks.
- Above the limit: a slot locked by a live process above the configured
  ``max_concurrency`` (after a limit reduction) still occupies capacity and
  protects its delivery from resume until the holder exits. Only locked slots
  count; a leftover file never consumes capacity.

No database, queue, daemon, or fallback.
"""
from __future__ import annotations

import fcntl
import os
from dataclasses import dataclass
from pathlib import Path

SLOT_DIRNAME = ".orbi/slots"
CLAIM_LOCK_FILENAME = "claim.lock"

#: Sentinel for a slot whose flock is held while the holder PID is not
#: readable (a torn rewrite window, a corrupted PID line, or a slot file
#: that cannot even be opened for probing). The lock is the truth, so
#: such a slot is reported as held — never as free: every liveness
#: consumer (`pick_in_progress_issue`, `_another_live_runner`) reads any
#: non-``None`` foreign holder as a live co-runner, and folding a held
#: slot into ``None`` would let a second Pi start on a live run (#39).
HELD_PID_UNKNOWN = -1


class ClaimLock:
    """Exclusive flock lock that serializes the claim window.

    Held across ``pick_next_delivery`` -> ``mark_slot_delivery`` so
    two concurrent runners never claim the same Issue in the same tick.
    """

    def __init__(self, path: Path, fd: int):
        self.path = path
        self.fd = fd

    def release(self) -> None:
        """Release the claim lock; closing the descriptor releases the flock."""
        if self.fd >= 0:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def __enter__(self) -> ClaimLock:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()


def acquire_claim_lock(state_dir: Path, blocking: bool = True) -> ClaimLock | None:
    """Acquire the host-local claim serialization lock.

    Serializes the window from ``pick_next_delivery`` through
    ``mark_slot_delivery`` so that a second runner scans only after the
    first has written its identity, allowing ``slot_held_deliveries``
    to skip the claimed delivery.
    """
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / CLAIM_LOCK_FILENAME
    # Both calls fail fast: a claim lock that cannot be taken would silently
    # return the machine to the unserialized claim window this lock exists
    # to close, and the double claim would look like a fresh bug.
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fd, flags)
    except BlockingIOError:
        # The non-blocking probe found the lock held by another process.
        os.close(fd)
        return None
    return ClaimLock(path, fd)


def is_claim_lock_held(state_dir: Path) -> bool:
    """Return True if another process holds the claim lock."""
    probe = acquire_claim_lock(state_dir, blocking=False)
    if probe is None:
        return True
    probe.release()
    return False


class Slot:
    """One held slot: the open descriptor owns the exclusive flock lock."""

    def __init__(self, path: Path, fd: int):
        self.path = path
        self.fd = fd

    def release(self) -> None:
        """Release the slot; closing the descriptor releases the lock."""
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def slot_dir_for(repo_dir: Path) -> Path:
    """Return the slot state directory of one configured repo."""
    return repo_dir / SLOT_DIRNAME


def slot_path(state_dir: Path, index: int) -> Path:
    """Return the slot file path for one 1-based slot index."""
    return state_dir / f"slot-{index}"


def acquire_slot(state_dir: Path, capacity: int, pid: int) -> Slot | None:
    """Take one free slot, or return None when all are already held.

    ``capacity`` is the configured ``max_concurrency``. Each slot index is
    tried in order: the slot file is created if missing and the exclusive
    ``flock`` is attempted non-blocking. The kernel makes the take mutually
    exclusive across processes — a held slot is skipped, and no heuristic
    can ever grant the same slot to two live holders. A live holder in a
    slot above ``capacity`` (after a limit reduction) still counts.
    """
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    for index in range(1, capacity + 1):
        path = slot_path(state_dir, index)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return None  # slot dir unusable: fail closed, never exceed capacity
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The lock is held: record the holder PID as observational
            # metadata (the lock, not the PID, is the ownership token).
            os.ftruncate(fd, 0)
            os.write(fd, f"{pid}\n".encode("ascii"))
        except (BlockingIOError, PermissionError):
            os.close(fd)
            continue  # held by another live process: try the next index
        except OSError:
            os.close(fd)
            return None
        # A live holder in a slot above ``capacity`` (after a limit
        # reduction) takes one unit of the configured capacity. Admitting
        # only the lowest ``capacity - extras`` slot indices keeps
        # simultaneous starts from denying each other when one index is
        # free: a candidate that loses the race for index N never steals
        # capacity a lower index was admitted to.
        extras = sum(
            1 for r in slot_states(state_dir, capacity)
            if r.held and r.index > capacity
        )
        if index > capacity - extras:
            os.close(fd)
            return None
        return Slot(path, fd)
    return None


@dataclass(frozen=True)
class SlotState:
    """One slot row: lock, PID and delivery from ONE content snapshot."""

    index: int
    held: bool
    pid: int | None
    repo: str | None
    issue: int | None


def _parse_content(raw: str) -> tuple[int | None, tuple[str, int] | None]:
    """Parse the holder PID and optional ``<repo>#<issue>`` identity."""
    lines = raw.splitlines()
    first = lines[0].strip() if lines else ""
    pid = int(first) if first.isdigit() else None
    if len(lines) < 2:
        return pid, None
    repo, sep, number = lines[1].strip().rpartition("#")
    if not sep or not repo or not number.isdigit():
        return pid, None
    return pid, (repo, int(number))


def _read_content(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def slot_states(state_dir: Path, capacity: int) -> list[SlotState]:
    """Observe every slot: lock ownership plus its metadata snapshot.

    Configured indices 1..``capacity`` always appear; a slot above capacity
    appears only while live-held. The flock probe is the ownership truth: a
    free slot reports no pid/delivery even when a stale file is left behind;
    a held slot reports ``pid=None`` when the pid is unreadable (fail closed).
    """
    state_dir = Path(state_dir)
    indices = set(range(1, capacity + 1))
    if state_dir.is_dir():
        indices.update(
            int(p.name[5:]) for p in state_dir.iterdir()
            if p.name.startswith("slot-") and p.name[5:].isdigit())
    rows: list[SlotState] = []
    for index in sorted(indices):
        path = slot_path(state_dir, index)
        if not path.is_file():
            rows.append(SlotState(index, False, None, None, None))
            continue
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            rows.append(SlotState(index, True, None, None, None))
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                content = _read_content(path) or ""
                pid, delivery = _parse_content(content)
                repo, issue = delivery or (None, None)
                rows.append(SlotState(index, True, pid, repo, issue))
                continue
            rows.append(SlotState(index, False, None, None, None))
        finally:
            os.close(fd)
    return [row for row in rows if row.held or row.index <= capacity]


def slot_occupancy(state_dir: Path, capacity: int) -> list[tuple[int, int | None]]:
    """Return ``(index, holder_pid)`` per slot (projection of slot_states)."""
    return [
        (row.index,
         (HELD_PID_UNKNOWN if row.pid is None else row.pid) if row.held else None)
        for row in slot_states(state_dir, capacity)
    ]


def mark_slot_delivery(slot: Slot, repo: str, issue: int) -> None:
    """Record in the held slot file which delivery the holder is working.

    Called by the runner immediately after selecting a
    delivery — a fresh claim (the implement phase is in flight), a
    resume (the review is in flight) and the implement→opened-PR
    boundary are all covered by this one write. The identity is what
    another runner's resume scan matches on (`slot_held_deliveries`):
    skip exactly this (repo, issue), never the whole scan. The file is
    rewritten under the slot's own flock; a write failure propagates
    (fail fast — the delivery has not started, the next tick re-picks).
    """
    os.ftruncate(slot.fd, 0)
    os.lseek(slot.fd, 0, os.SEEK_SET)
    os.write(
        slot.fd, f"{os.getpid()}\n{repo}#{int(issue)}\n".encode("ascii"),
    )


def slot_held_deliveries(state_dir: Path, capacity: int) -> set[tuple[str, int]]:
    """Return the (repo, issue) deliveries held by LIVE other runners."""
    mine = os.getpid()
    return {
        (row.repo, row.issue)
        for row in slot_states(state_dir, capacity)
        if row.held and row.pid != mine and row.repo is not None
        and row.issue is not None
    }


def _read_delivery(path: Path) -> tuple[str, int] | None:
    return _parse_content(_read_content(path) or "")[1]


def _read_pid(path: Path) -> int | None:
    return _parse_content(_read_content(path) or "")[0]
