"""Offline tests for the eval scorer. No model is called."""

import json

from policy_checker.checklist import ITEM_IDS
from policy_checker.evals import rescore, summarise


def company_rows(**answers: tuple[str, str, bool | None]) -> list[dict]:
    """One company's eight rows. Items not given are a correct "missing" with no quote."""
    rows = []
    for item in ITEM_IDS:
        expected, got, quote_found = answers.get(item, ("missing", "missing", None))
        rows.append(
            {
                "company": "Example",
                "item": item,
                "expected": expected,
                "got": got,
                "quote_found": quote_found,
            }
        )
    return rows


RUNS = [
    {
        "company": "Example",
        "stopped": "submitted",
        "found_policy": True,
        "steps": 4,
        "tokens": 1000,
        "trace_file": "",
    }
]


def test_present_with_a_failed_quote_is_not_counted_as_correct():
    rows = company_rows(
        controller_identity=("present", "present", True),
        # Right status, but the quote isn't on any page the agent read.
        dpo_contact=("present", "present", False),
        retention=("unclear", "unclear", True),
    )
    summary = summarise(rows, RUNS)

    assert summary["status_only_accuracy"] == 1.0
    assert summary["accuracy"] == 0.875  # 7 of 8
    assert summary["accuracy_by_item"]["dpo_contact"] == 0.0
    assert summary["mistakes"] == [("present -> present (quote not found)", 1)]


def test_unclear_needs_a_checked_quote_but_missing_needs_none():
    rows = company_rows(
        retention=("unclear", "unclear", False),
        recipients=("present", "missing", None),  # a wrong status stays wrong
    )
    summary = summarise(rows, RUNS)

    assert summary["status_only_accuracy"] == 0.875  # 7 of 8
    assert summary["accuracy"] == 0.75  # 6 of 8


def test_rescore_reads_a_saved_run_file(tmp_path):
    rows = company_rows(dpo_contact=("present", "present", False))
    saved = tmp_path / "eval-old.json"
    # Older run files were scored on status only and have no status_only_accuracy.
    saved.write_text(json.dumps({"summary": {"accuracy": 1.0}, "runs": RUNS, "rows": rows}))

    summary = rescore(saved)

    assert summary["accuracy"] == 0.875
    assert summary["status_only_accuracy"] == 1.0
