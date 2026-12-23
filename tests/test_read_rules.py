"""Offline tests for the rules code enforces on the final answer (no model call)."""

from policy_checker.checklist import ITEM_IDS
from policy_checker.pages import Page, Section
from policy_checker.schema import Finding, Findings, Status
from policy_checker.tools import LOW_TEXT_WORDS
from policy_checker.verify import enforce_read_rules

POLICY_URL = "https://monzo.com/legal/privacy-notice"


def answer(status: Status, policy_url: str = POLICY_URL) -> Findings:
    """The same status for all eight items, as a scripted model might submit."""
    findings = [
        Finding(item=item, status=status, quote="", page_url="", note="Not in the policy.")
        for item in ITEM_IDS
    ]
    return Findings(policy_url=policy_url, findings=findings)


def page(url: str, words: int) -> Page:
    return Page(url=url, title="Privacy", sections=[Section("Policy", "word " * words)])


def test_missing_becomes_not_read_when_nothing_was_read():
    fixed = enforce_read_rules(answer(Status.MISSING), {}, LOW_TEXT_WORDS)
    assert {f.status for f in fixed.findings} == {Status.NOT_READ}
    assert fixed.findings[0].note.startswith("No page with enough text was read")


def test_missing_becomes_not_read_when_only_near_empty_pages_were_read():
    pages = {POLICY_URL: page(POLICY_URL, 40)}  # a JavaScript shell with almost no text
    fixed = enforce_read_rules(answer(Status.MISSING), pages, LOW_TEXT_WORDS)
    assert {f.status for f in fixed.findings} == {Status.NOT_READ}


def test_missing_stays_missing_after_reading_a_real_policy():
    pages = {POLICY_URL: page(POLICY_URL, 1200)}
    fixed = enforce_read_rules(answer(Status.MISSING), pages, LOW_TEXT_WORDS)
    assert {f.status for f in fixed.findings} == {Status.MISSING}
    assert fixed.policy_url == POLICY_URL


def test_policy_url_the_agent_never_opened_is_left_empty():
    pages = {POLICY_URL: page(POLICY_URL, 1200)}
    fixed = enforce_read_rules(
        answer(Status.MISSING, "https://phish.example/not-read"), pages, LOW_TEXT_WORDS
    )
    assert fixed.policy_url == ""
    # A trailing slash is the same page.
    assert enforce_read_rules(
        answer(Status.MISSING, POLICY_URL + "/"), pages, LOW_TEXT_WORDS
    ).policy_url


def test_finish_applies_the_rules_to_the_report(tmp_path):
    """The audit's case: eight "missing" findings, no page fetched, an address never opened."""
    from policy_checker.agent import finish
    from policy_checker.tools import Browser
    from policy_checker.trace import Tracer

    website = "https://monzo.com"
    findings = answer(Status.MISSING, "https://phish.example/not-read")
    report = finish(website, findings, Browser(website), 3, Tracer(tmp_path, website), 0, 0)
    assert {f.status for f in report.findings} == {Status.NOT_READ}
    assert report.policy_url == ""
    assert report.pages_read == []
