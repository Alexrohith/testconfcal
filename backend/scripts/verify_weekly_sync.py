import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any


MAX_SYNC_AGE = timedelta(hours=72)
RELEVANT_EVENTS = {"schedule", "workflow_dispatch"}


class WeeklySyncGateError(RuntimeError):
    pass


def verify_latest_sync_run(
    payload: Any,
    now: datetime | None = None,
) -> tuple[int, int]:
    if isinstance(payload, dict):
        pages = [payload]
    elif isinstance(payload, list):
        pages = payload
    else:
        raise WeeklySyncGateError("GitHub returned an invalid sync-run response.")

    relevant_runs = []
    for page in pages:
        if not isinstance(page, dict):
            raise WeeklySyncGateError("GitHub returned an invalid sync-run page.")
        runs = page.get("workflow_runs")
        if not isinstance(runs, list):
            raise WeeklySyncGateError("GitHub returned an invalid sync-run list.")
        for run in runs:
            if not isinstance(run, dict):
                raise WeeklySyncGateError(
                    "GitHub returned an invalid workflow-run record."
                )
            event = run.get("event")
            if not isinstance(event, str) or not event:
                raise WeeklySyncGateError(
                    "A workflow run has no usable event type."
                )
            if event in RELEVANT_EVENTS:
                relevant_runs.append(run)

    if not relevant_runs:
        raise WeeklySyncGateError("No relevant IEEE sync workflow run was found.")

    for run in relevant_runs:
        if not _is_positive_integer(run.get("id")):
            raise WeeklySyncGateError("A relevant IEEE sync run has an invalid ID.")
        if not _is_positive_integer(run.get("run_attempt")):
            raise WeeklySyncGateError(
                "A relevant IEEE sync run has an invalid attempt number."
            )

    latest_run = max(
        relevant_runs,
        key=lambda run: (
            _run_started_at(run),
            run["run_attempt"],
        ),
    )
    run_started_at = _run_started_at(latest_run)
    current_time = _aware_utc(now or datetime.now(timezone.utc))

    if latest_run.get("status") != "completed" or latest_run.get("conclusion") != "success":
        status = latest_run.get("status") or "unknown"
        conclusion = latest_run.get("conclusion") or "none"
        raise WeeklySyncGateError(
            "The latest relevant IEEE sync workflow run is not successful "
            f"(status={status}, conclusion={conclusion})."
        )
    if run_started_at > current_time or current_time - run_started_at > MAX_SYNC_AGE:
        raise WeeklySyncGateError(
            "The latest successful IEEE sync workflow run is older than 72 hours."
        )

    return latest_run["id"], latest_run["run_attempt"]


def _run_started_at(run: dict[str, Any]) -> datetime:
    value = run.get("run_started_at") or run.get("created_at")
    if not isinstance(value, str) or not value:
        raise WeeklySyncGateError(
            "A relevant IEEE sync run has no usable start timestamp."
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WeeklySyncGateError(
            "A relevant IEEE sync run has an invalid start timestamp."
        ) from exc
    return _aware_utc(parsed)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise WeeklySyncGateError("Sync timestamps must include a timezone.")
    return value.astimezone(timezone.utc)


def _is_positive_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _write_github_output(run_id: int, run_attempt: int) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    lines = (
        f"run_id={run_id}\n"
        f"run_attempt={run_attempt}\n"
    )
    if output_path:
        with open(output_path, "a", encoding="utf-8") as output_file:
            output_file.write(lines)
    else:
        sys.stdout.write(lines)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        run_id, run_attempt = verify_latest_sync_run(payload)
        _write_github_output(run_id, run_attempt)
    except (json.JSONDecodeError, WeeklySyncGateError, OSError) as exc:
        print(
            "Weekly IEEE sync gate failed: "
            f"error_category={type(exc).__name__}",
            file=sys.stderr,
        )
        return 1

    print(
        "Verified the latest relevant successful IEEE sync "
        f"(run_id={run_id}, attempt={run_attempt})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
