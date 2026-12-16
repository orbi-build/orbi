"""The `orbi status` reads and the one scoped text/JSON render (Issue #1862).

The label IS the query, and "which Issue is ready" stays the claim's decision
(#1773), read under the status bound (#1668). The slot snapshot and the ready
read share one observation, so a held Issue is never reported as ready (#2669).
"""
from __future__ import annotations

import json
from pathlib import Path

from orbi import claim, delivery_labels, status_observe
from orbi import config as config_domain
from orbi.pilot_slots import SlotState, slot_states
from orbi.runner import list_issues

STATUS_VERSION = 1  # bumped whenever this document's shape changes.
SLOT_FIELDS = ("held", "pid", "repo", "issue")
OBSERVATION_FIELDS = ("run_id", "session_id", "at", "kind", "target")


def result_labels() -> tuple[str, ...]:
    return (delivery_labels.PR_OPENED_LABEL, delivery_labels.FIX_NEEDED_LABEL, delivery_labels.MERGED_LABEL, delivery_labels.BLOCKED_LABEL)


def list_labeled_issues(repo: str, label: str, state: str = "open", *,
                        timeout: int | None = None) -> list[dict]:
    return list_issues(
        repo, state=state, search=f"label:{label}",
        json_fields="number,title,url,state", limit=1, timeout=timeout)


def current_issue(repo: str) -> dict | None:
    issues = list_labeled_issues(repo, delivery_labels.IN_PROGRESS_LABEL)
    return issues[0] if issues else None


def ready_issue(repo: str, config: config_domain.RunnerConfig,
                held: frozenset | None = None) -> dict | None:
    """The Issue the claim would pick, read under the status bound (#1668)."""
    return claim.observe_ready_issue(
        repo, config.active_milestone, config, held=held,
        timeout=status_observe.STATUS_READ_TIMEOUT_SECONDS,
        raise_on_read_failure=True)


def recent_result(repo: str) -> dict | None:
    newest = None
    for label in result_labels():
        for issue in list_labeled_issues(
                repo, label, state="all",
                timeout=status_observe.STATUS_READ_TIMEOUT_SECONDS):
            if newest is None or int(issue["number"]) > int(newest["number"]):
                newest = issue
    return newest


def format_issue(issue: dict) -> str:
    url = issue.get("url")
    return f"#{issue['number']} {issue['title']}" + (f" {url}" if url else "")


def format_slot_lines(slots: list[SlotState]) -> list[str]:
    lines = [f"slots: {sum(1 for slot in slots if slot.held)}/{len(slots)}"]
    for slot in slots:
        if not slot.held:
            continue
        pid = "unknown (held)" if slot.pid is None else str(slot.pid)
        issue = f"{slot.repo}#{slot.issue}" if slot.repo is not None else "-"
        lines.append(f"  slot-{slot.index}: pid={pid} issue={issue}")
    return lines


def slot_lines(state_dir: Path, capacity: int) -> list[str]:
    return format_slot_lines(slot_states(state_dir, capacity))


def status_report(config: config_domain.RunnerConfig,
                  scope: status_observe.StatusScope,
                  observer: status_observe.StatusObserver) -> str:
    """Render one scoped text view from the observer's last complete cycle."""
    view = observer.cycle
    lines = [f"capacity: {config.max_concurrency}",
             *format_slot_lines(view.slots)]
    for repo in scope.repos:
        lines.append(f"source: {repo}")
        lines.append(f"  base: {config.base_branch} {view.base.get(repo) or '-'}")
        if scope.issue is not None:
            delivery = view.confirmed.get(repo)
            if delivery is not None:
                lines.append(
                    f"  issue: {status_observe.format_delivery(delivery)}")
            lines.extend(status_observe.observation_lines(
                observer.observations(repo, {scope.issue}).get(
                    scope.issue, [])))
        else:
            deliveries = view.deliveries.get(repo, [])
            if not deliveries:
                lines.append("  active: -")
            for delivery in deliveries:
                lines.append(
                    f"  active: {status_observe.format_delivery(delivery)}")
                lines.extend(status_observe.observation_lines(
                    observer.observations(repo, {delivery.number}).get(
                        delivery.number, [])))
        ready, result = view.ready.get(repo), view.result.get(repo)
        lines.append(f"  ready: {format_issue(ready) if ready else '-'}")
        lines.append(f"  result: {format_issue(result) if result else '-'}")
    lines.extend(view.ended)
    return "\n".join(lines)


def _fields(obj, names: tuple[str, ...]) -> dict:
    return {name: getattr(obj, name) for name in names}


def _issue_document(issue: dict | None, keys: tuple[str, ...]) -> dict | None:
    return None if issue is None else {key: issue.get(key) for key in keys}


def _delivery_document(delivery, observations) -> dict:
    return {**_fields(delivery, ("number", "title", "url", "state")),
            "labels": list(delivery.labels),
            "observations": [_fields(e, OBSERVATION_FIELDS) for e in observations]}


def status_document(config: config_domain.RunnerConfig,
                    scope: status_observe.StatusScope,
                    observer: status_observe.StatusObserver) -> dict:
    view = observer.cycle
    repositories = []
    for repo in scope.repos:
        if scope.issue is not None:
            delivery = view.confirmed.get(repo)
            entries = observer.observations(repo, {scope.issue})
            active = []
            confirmed = None if delivery is None else _delivery_document(
                delivery, entries.get(scope.issue, []))
        else:
            active = [_delivery_document(
                d, observer.observations(repo, {d.number}).get(d.number, []))
                for d in view.deliveries.get(repo, [])]
            confirmed = None
        repositories.append({
            "repo": repo,
            "base": {"branch": config.base_branch, "sha": view.base.get(repo)},
            "active": active, "confirmed": confirmed,
            "ready": _issue_document(view.ready.get(repo), ("number", "title")),
            "result": _issue_document(view.result.get(repo),
                                      ("number", "title", "url")),
        })
    return {
        "version": STATUS_VERSION, "capacity": config.max_concurrency,
        "slots": [{"slot": s.index, **_fields(s, SLOT_FIELDS)} for s in view.slots],
        "repositories": repositories,
    }


def status_json(config: config_domain.RunnerConfig,
                scope: status_observe.StatusScope,
                observer: status_observe.StatusObserver) -> str:
    return json.dumps(status_document(config, scope, observer))
