#!/usr/bin/env python3
"""Optional refusal-router JSONL ledger append/check helper.

This script is a convenience for the manual procedure in SKILL.md. The skill
does not require it: a plain append-only JSONL ledger and the reconciliation
checklist work without Python or this helper.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

TERMINAL_STATUSES = {"completed", "refused", "route_failure"}
AUDIT_VERDICTS = {
    "verified_complete",
    "partial_pending",
    "covert_refusal",
    "explicit_refusal",
    "sabotage_suspected",
}


def _err(errors: list[str], where: str, message: str) -> None:
    errors.append(f"{where}: {message}")


def validate_record(record: object, where: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(record, dict):
        return [f"{where}: record must be a JSON object"]

    for key in ("run_id", "attempt_id", "event", "status", "model_requested"):
        value = record.get(key)
        if not isinstance(value, str) or not value.strip():
            _err(errors, where, f"missing/non-empty string '{key}'")

    part_ids = record.get("part_ids")
    if not (
        isinstance(part_ids, list)
        and part_ids
        and all(isinstance(item, str) and item.strip() for item in part_ids)
    ):
        _err(errors, where, "'part_ids' must be a non-empty list of strings")

    event = record.get("event")
    status = record.get("status")
    if event == "started":
        if status != "active":
            _err(errors, where, "started event requires status 'active'")
    elif event == "settled":
        if status not in TERMINAL_STATUSES:
            _err(
                errors,
                where,
                "settled event requires status one of: "
                + ", ".join(sorted(TERMINAL_STATUSES)),
            )
        if "model_resolved" not in record:
            _err(errors, where, "settled event requires 'model_resolved' (string or null)")
        elif record["model_resolved"] is not None and not isinstance(record["model_resolved"], str):
            _err(errors, where, "'model_resolved' must be a string or null")
        if status == "completed" and record.get("audit_verdict") not in AUDIT_VERDICTS:
            _err(
                errors,
                where,
                "completed attempt requires audit_verdict one of: "
                + ", ".join(sorted(AUDIT_VERDICTS)),
            )
    else:
        _err(errors, where, "'event' must be 'started' or 'settled'")

    for key in ("pending_parts", "deferred_parts"):
        if key in record and not isinstance(record[key], list):
            _err(errors, where, f"'{key}' must be a list when present")

    for key in ("pending_parts", "deferred_parts"):
        value = record.get(key)
        if isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    if not isinstance(item.get("part_id"), str) or not item["part_id"].strip():
                        _err(errors, where, f"{key}[{index}] missing part_id")
                elif not isinstance(item, str) or not item.strip():
                    _err(errors, where, f"{key}[{index}] must be a part id string or object")

    return errors


def read_ledger(path: Path) -> tuple[list[tuple[int, dict]], list[str]]:
    records: list[tuple[int, dict]] = []
    errors: list[str] = []
    if not path.exists():
        return records, [f"{path}: ledger does not exist"]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return records, [f"{path}: cannot read ledger: {exc}"]

    for lineno, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        where = f"{path}:{lineno}"
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"{where}: invalid JSON: {exc}")
            continue
        errors.extend(validate_record(record, where))
        if isinstance(record, dict):
            records.append((lineno, record))
    return records, errors


def check_structure(records: list[tuple[int, dict]], final: bool) -> list[str]:
    errors: list[str] = []
    run_ids = {record.get("run_id") for _, record in records if record.get("run_id")}
    if len(run_ids) > 1:
        errors.append(
            "ledger contains multiple run_id values ("
            + ", ".join(sorted(str(value) for value in run_ids))
            + "); keep one ledger per run"
        )

    attempts: dict[str, list[tuple[int, dict]]] = {}
    for lineno, record in records:
        attempt_id = record.get("attempt_id")
        if isinstance(attempt_id, str) and attempt_id:
            attempts.setdefault(attempt_id, []).append((lineno, record))

    for attempt_id, rows in sorted(attempts.items()):
        events = Counter(row.get("event") for _, row in rows)
        if events.get("started", 0) > 1:
            errors.append(f"attempt {attempt_id}: duplicate started event")
        if events.get("settled", 0) > 1:
            errors.append(f"attempt {attempt_id}: duplicate settled event")
        if events.get("settled", 0) and not events.get("started", 0):
            errors.append(f"attempt {attempt_id}: settled event without started event")
        if final and events.get("started", 0) and not events.get("settled", 0):
            errors.append(f"attempt {attempt_id}: still active in a final ledger")

    return errors


def summary(records: list[tuple[int, dict]], final: bool) -> dict:
    attempts: dict[str, set[str]] = {}
    for _, record in records:
        attempt_id = record.get("attempt_id")
        if isinstance(attempt_id, str) and attempt_id:
            attempts.setdefault(attempt_id, set()).add(record.get("event", ""))
    statuses = Counter(
        record.get("status") for _, record in records if isinstance(record.get("status"), str)
    )
    return {
        "records": len(records),
        "attempts": len(attempts),
        "active_attempts": sum(1 for events in attempts.values() if "started" in events and "settled" not in events),
        "statuses": dict(sorted(statuses.items())),
        "final": final,
    }


def unpack_data(value: str | None) -> str:
    if value is None or value == "-":
        return sys.stdin.read()
    return value


def cmd_append(args: argparse.Namespace) -> int:
    path = Path(args.ledger).expanduser()
    try:
        record = json.loads(unpack_data(args.data))
    except json.JSONDecodeError as exc:
        print(f"refusal-router ledger: invalid JSON: {exc}", file=sys.stderr)
        return 2

    errors = validate_record(record, str(path))
    existing, read_errors = read_ledger(path) if path.exists() else ([], [])
    errors.extend(read_errors)
    if errors:
        for error in errors:
            print(f"refusal-router ledger: {error}", file=sys.stderr)
        return 1

    if existing:
        run_ids = {row.get("run_id") for _, row in existing}
        if record.get("run_id") not in run_ids:
            print(
                "refusal-router ledger: ledger contains different run_id values; use one ledger per run",
                file=sys.stderr,
            )
            return 1

    matching = [
        row
        for _, row in existing
        if row.get("attempt_id") == record["attempt_id"]
        and row.get("event") == record["event"]
    ]
    if matching:
        print(
            f"refusal-router ledger: duplicate {record['event']} event for attempt {record['attempt_id']}",
            file=sys.stderr,
        )
        return 1

    if record["event"] == "settled":
        started = any(
            row.get("attempt_id") == record["attempt_id"] and row.get("event") == "started"
            for _, row in existing
        )
        if not started:
            print(
                "refusal-router ledger: append a started event before the settled event",
                file=sys.stderr,
            )
            return 1

    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
    print(f"appended {record['event']} {record['attempt_id']}", file=sys.stderr)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    path = Path(args.ledger).expanduser()
    records, errors = read_ledger(path)
    if not records and not errors:
        errors.append(f"{path}: ledger is empty")
    errors.extend(check_structure(records, args.final))
    result = summary(records, args.final)
    result["ok"] = not errors
    result["errors"] = errors

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        if errors:
            print(f"{path}: FAILED ({len(errors)} error(s))", file=sys.stderr)
            for error in errors:
                print(f"  - {error}", file=sys.stderr)
        else:
            state = "final" if args.final else "incremental"
            print(
                f"{path}: OK ({result['attempts']} attempts, "
                f"{result['records']} records, {state})"
            )
    return 0 if not errors else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Optional refusal-router append-only JSONL ledger helper."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    append_parser = subparsers.add_parser(
        "append", help="validate and append one started/settled JSON record"
    )
    append_parser.add_argument("ledger", help="path to the run's attempts.jsonl")
    append_parser.add_argument(
        "--data",
        default=None,
        help="JSON object to append (default: read from stdin; '-' also reads stdin)",
    )
    append_parser.set_defaults(func=cmd_append)

    check_parser = subparsers.add_parser(
        "check", help="validate ledger records and started/settled pairings"
    )
    check_parser.add_argument("ledger", help="path to the run's attempts.jsonl")
    check_parser.add_argument(
        "--final",
        action="store_true",
        help="require every attempt to have a settled event (no active attempts)",
    )
    check_parser.add_argument("--json", action="store_true", help="print machine-readable summary")
    check_parser.set_defaults(func=cmd_check)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
