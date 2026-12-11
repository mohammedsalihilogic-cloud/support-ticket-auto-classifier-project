"""Offline business-rule checks and optional live golden-set evaluation."""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import app


DATA_PATH = Path(__file__).parent / "data" / "golden-tests.json"
PRIORITY_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}


def load_cases():
    cases = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("Golden test data must be a non-empty JSON list.")
    ids = set()
    for case in cases:
        if (
            not isinstance(case, dict)
            or not isinstance(case.get("id"), str)
            or case["id"] in ids
            or not isinstance(case.get("input"), dict)
            or not isinstance(case.get("expected"), dict)
            or not case["expected"]
        ):
            raise ValueError("Each golden case needs a unique id, input, and expected object.")
        ids.add(case["id"])
    return cases


def run_offline(cases):
    rule_cases = [case for case in cases if "offline_rule" in case]
    if not rule_cases:
        raise ValueError("No offline_rule cases are available in the golden data.")
    failures = []
    with patch.dict(
        os.environ,
        {
            "TZ_NAME": "Asia/Singapore",
            "MEAL_RUSH_WINDOWS": "11:30-14:00,17:30-21:30",
        },
    ):
        for case in rule_cases:
            rule = case["offline_rule"]
            triage = rule.get("triage")
            submitted_at = case.get("input", {}).get("submitted_at")
            if not isinstance(triage, dict) or not isinstance(submitted_at, str):
                failures.append(f"{case['id']}: missing offline triage input or timestamp")
                continue
            try:
                actual = app.compute_priority(triage, datetime.fromisoformat(submitted_at))
            except (KeyError, ValueError, RuntimeError) as exc:
                failures.append(f"{case['id']}: invalid rule input ({exc})")
                continue
            expected = rule.get("expected_priority")
            if actual != expected:
                failures.append(f"{case['id']}: expected {expected}, got {actual}")
    return len(rule_cases), failures


def check_prediction(case, triage):
    expected = case["expected"]
    actual_priority = app.compute_priority(
        triage, datetime.fromisoformat(case["input"]["submitted_at"])
    )
    rank = PRIORITY_RANK[actual_priority]
    if "priority" in expected and actual_priority != expected["priority"]:
        return f"priority expected {expected['priority']}, got {actual_priority}"
    if "priority_max" in expected and rank < PRIORITY_RANK[expected["priority_max"]]:
        return f"priority {actual_priority} is more urgent than maximum {expected['priority_max']}"
    if "priority_min" in expected and rank > PRIORITY_RANK[expected["priority_min"]]:
        return f"priority {actual_priority} is less urgent than minimum {expected['priority_min']}"

    for key, value in expected.items():
        if key in ("priority", "priority_min", "priority_max", "meal_rush_escalation",
                   "reply_language", "has_clarifying_question", "confidence_max"):
            continue
        if triage.get(key) != value:
            return f"{key} expected {value!r}, got {triage.get(key)!r}"
    if "meal_rush_escalation" in expected:
        is_rush = app.in_meal_rush(datetime.fromisoformat(case["input"]["submitted_at"]))
        if is_rush != expected["meal_rush_escalation"]:
            return f"meal-rush expected {expected['meal_rush_escalation']}, got {is_rush}"
    if "reply_language" in expected and triage.get("language") != expected["reply_language"]:
        return f"reply language expected {expected['reply_language']}, got {triage.get('language')}"
    if expected.get("has_clarifying_question"):
        reply = triage.get("suggested_reply", "")
        if "?" not in reply and "？" not in reply:
            return "expected a clarifying question in the suggested reply"
    if "confidence_max" in expected and triage.get("confidence", 1) > expected["confidence_max"]:
        return f"confidence exceeds maximum {expected['confidence_max']}"
    return None


def run_live(cases):
    failures = []
    for case in cases:
        try:
            triage = app.triage_ticket(case["input"]["message"])
            failure = check_prediction(case, triage)
            if failure:
                failures.append(f"{case['id']}: {failure}")
        except (OSError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            failures.append(f"{case['id']}: evaluation failed ({type(exc).__name__})")
    return len(cases), failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Run local rule and dataset checks only.")
    mode.add_argument("--live", action="store_true", help="Call the configured AI provider for every case.")
    args = parser.parse_args()
    try:
        cases = load_cases()
        count, failures = run_live(cases) if args.live else run_offline(cases)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Evaluation could not run: {exc}", file=sys.stderr)
        return 2
    print(f"{count - len(failures)}/{count} {'live' if args.live else 'offline'} checks passed.")
    for failure in failures:
        print(f"FAIL: {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
