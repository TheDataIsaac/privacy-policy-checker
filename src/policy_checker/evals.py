"""Score the agent against reference labels for real privacy policies.

Each labelled company has the right status for all eight items. The agent runs on every
company, and its statuses are compared with the labels. Two numbers matter most:

- accuracy: how many statuses match the labels. A "present" or "unclear" answer only counts
  when its quote also passed the quote check, because a reader trusts the finding by its quote.
- quote check rate: how many quotes the agent gave are really on the page.

The status-only accuracy (quote ignored) is printed too, so older runs can be compared.

A baseline is printed next to the accuracy. "Present for everything" needs no AI at all, so the
agent is only useful if it beats that. The baseline has no quotes, so it is scored on status
only, which makes the comparison harder for the agent, not easier.
"""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from openai import OpenAI

from policy_checker.agent import Settings, check_policy
from policy_checker.checklist import ITEM_IDS
from policy_checker.schema import Report


def run(labels_path: Path, out_folder: Path, limit: int | None = None, workers: int = 4) -> dict:
    companies = json.loads(labels_path.read_text(encoding="utf-8"))[:limit]
    settings = Settings()
    client = OpenAI(api_key=settings.openai_api_key, timeout=120)
    rows = []
    runs = []

    def evaluate(company: dict) -> tuple[dict, Report]:
        print(f"Checking {company['company']} ...", flush=True)
        return company, check_policy(company["website"], settings, client=client)

    max_workers = max(1, min(workers, len(companies)))
    if max_workers == 1:
        completed = [evaluate(company) for company in companies]
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            completed = list(pool.map(evaluate, companies))

    for company, report in completed:
        got = {f.item: f for f in report.findings}
        runs.append(
            {
                "company": company["company"],
                "stopped": report.stopped,
                "found_policy": same_page(report.policy_url, company["policy_url"]),
                "steps": report.steps,
                "tokens": report.input_tokens + report.output_tokens,
                "trace_file": report.trace_file,
            }
        )
        for item in ITEM_IDS:
            expected = company["labels"][item]["status"]
            finding = got.get(item)
            rows.append(
                {
                    "company": company["company"],
                    "item": item,
                    "expected": expected,
                    "got": finding.status.value if finding else "no answer",
                    "quote_found": finding.quote_found if finding else None,
                }
            )

    summary = summarise(rows, runs)
    # Saved before printing, so a long paid run is never lost to a printing problem.
    out_folder.mkdir(parents=True, exist_ok=True)
    out_file = out_folder / f"eval-{datetime.now():%Y%m%d-%H%M}.json"
    out_file.write_text(
        json.dumps({"summary": summary, "runs": runs, "rows": rows}, indent=2), encoding="utf-8"
    )
    print_summary(summary)
    print(f"\nSaved {out_file}")
    return summary


def same_page(a: str, b: str) -> bool:
    """Compare two addresses, ignoring http/https, www and a trailing slash."""

    def simple(url: str) -> str:
        return url.lower().split("://")[-1].removeprefix("www.").rstrip("/")

    return simple(a) == simple(b)


def rescore(run_file: Path) -> dict:
    """Score a saved run again with the current rules. Costs nothing: no model is called."""
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    return summarise(saved["rows"], saved["runs"])


def is_correct(row: dict) -> bool:
    """The status matches the label and, when the answer claims a quote, the quote was found."""
    if row["expected"] != row["got"]:
        return False
    if row["got"] in ("present", "unclear"):
        return row["quote_found"] is True
    return True  # missing and not_read have no quote to check


def share(checks: list[bool]) -> float | None:
    """The part that is True, from 0 to 1. None when there is nothing to count."""
    return round(sum(checks) / len(checks), 3) if checks else None


def summarise(rows: list[dict], runs: list[dict]) -> dict:
    def accuracy(subset: list[dict]) -> float | None:
        return share([is_correct(r) for r in subset])

    def mistake(row: dict) -> str:
        if row["expected"] == row["got"]:
            return f"{row['expected']} -> {row['got']} (quote not found)"
        return f"{row['expected']} -> {row['got']}"

    companies = len(runs) or 1  # so that no runs gives averages of 0, not a division by zero
    return {
        "companies": len(runs),
        "labels": len(rows),
        "accuracy": accuracy(rows),
        "status_only_accuracy": share([r["expected"] == r["got"] for r in rows]),
        "baseline_all_present": share([r["expected"] == "present" for r in rows]),
        "accuracy_by_item": {
            item: accuracy([r for r in rows if r["item"] == item]) for item in ITEM_IDS
        },
        # (label, agent's answer) pairs that didn't count as correct, most common first
        "mistakes": Counter(mistake(r) for r in rows if not is_correct(r)).most_common(),
        "quote_check_rate": share([r["quote_found"] for r in rows if r["quote_found"] is not None]),
        "found_policy": sum(r["found_policy"] for r in runs),
        "runs_without_answer": sum(r["stopped"] != "submitted" for r in runs),
        "average_steps": round(sum(r["steps"] for r in runs) / companies, 1),
        "average_tokens": round(sum(r["tokens"] for r in runs) / companies),
    }


def percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def print_summary(summary: dict) -> None:
    print(f"\n{summary['companies']} companies, {summary['labels']} labels")
    print(f"Accuracy:            {percent(summary['accuracy'])}  (status right and quote checked)")
    print(f"Status only:         {percent(summary['status_only_accuracy'])}")
    print(f"Baseline (present):  {percent(summary['baseline_all_present'])}")
    print(f"Quotes found:        {percent(summary['quote_check_rate'])}")
    print(f"Found the policy:    {summary['found_policy']} of {summary['companies']}")
    print(f"Runs with no answer: {summary['runs_without_answer']}")
    print(
        f"Average per company: {summary['average_steps']} steps, "
        f"{summary['average_tokens']:,} tokens"
    )
    print("\nAccuracy by item:")
    for item, value in summary["accuracy_by_item"].items():
        print(f"  {item:<26} {percent(value)}")
    print("\nMistakes (label -> agent):")
    for pair, count in summary["mistakes"]:
        print(f"  {pair:<40} {count}")
