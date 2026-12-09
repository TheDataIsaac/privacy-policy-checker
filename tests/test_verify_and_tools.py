"""Offline tests for quote verification, fetch domain boundaries and HTML parsing."""

from policy_checker.pages import Page, Section, parse
from policy_checker.schema import Finding, Status
from policy_checker.tools import BLOCKED, Browser, site_of
from policy_checker.verify import check, normalise, quote_found


def test_normalise_handles_typography_ligatures_and_link_punctuation():
    raw = "Contact our Data Protection O\ufb03cer at\u00a0dpo@monzo.com .\u200b \u201cYour rights\u201d \u2014 UK"
    assert (
        normalise(raw) == 'contact our data protection officer at dpo@monzo.com. "your rights" - uk'
    )


def test_quote_found_requires_minimum_word_count_and_verbatim_match():
    page = Page(
        url="https://monzo.com/legal/privacy-notice",
        title="Privacy Notice",
        sections=[
            Section(
                heading="Contact",
                text="You can email our Data Protection Officer at dpo@monzo.com at any time.",
            )
        ],
    )

    assert quote_found("email our Data Protection Officer at dpo@monzo.com", [page]) is True
    assert quote_found("Data Protection Officer", [page]) is False  # under 4 words
    assert quote_found("you may write to our privacy team at monzo", [page]) is False


def test_verify_check_covers_other_fetched_pages_and_skips_missing():
    home = Page(url="https://monzo.com", title="Home", sections=[Section("Top", "Welcome.")])
    policy = Page(
        url="https://monzo.com/legal/privacy-notice",
        title="Privacy",
        sections=[
            Section(
                heading="Retention",
                text="We keep your personal data for six years after your account closes.",
            )
        ],
    )
    pages = {home.url: home, policy.url: policy}

    # Even if the model names the home URL, a real quote from another fetched page verifies.
    present = check(
        Finding(
            item="retention",
            status=Status.PRESENT,
            quote="We keep your personal data for six years after your account closes.",
            page_url=home.url,
            note="Six-year retention period stated.",
        ),
        pages,
    )
    fabricated = check(
        Finding(
            item="dpo_contact",
            status=Status.PRESENT,
            quote="Our DPO can be reached at privacy@madeup.example every weekday.",
            page_url=policy.url,
            note="Claimed DPO contact.",
        ),
        pages,
    )
    missing = check(
        Finding(
            item="international_transfers",
            status=Status.MISSING,
            quote="",
            page_url="",
            note="Not stated on the policy.",
        ),
        pages,
    )
    not_read = check(
        Finding(
            item="recipients",
            status=Status.NOT_READ,
            quote="",
            page_url="",
            note="Page failed to load.",
        ),
        pages,
    )

    assert present.quote_found is True
    assert fabricated.quote_found is False
    assert missing.quote_found is None
    assert not_read.quote_found is None


def test_browser_allowed_blocks_unlinked_external_and_lookalike_hosts():
    browser = Browser("https://www.monzo.com")
    browser.links_seen.add("https://cdn.example.org/docs/privacy.pdf")

    assert site_of("https://www.Monzo.com/privacy") == "monzo.com"
    assert browser.allowed("https://monzo.com/legal/privacy-notice") is True
    assert browser.allowed("https://legal.monzo.com/notice") is True
    assert browser.allowed("https://cdn.example.org/docs/privacy.pdf") is True

    # Lookalike domain and attacker URL with exfiltrated query string must both be blocked.
    assert browser.allowed("https://notmonzo.com/privacy") is False
    assert browser.allowed("https://evil.example/steal?findings=secret") is False

    blocked = browser.fetch_page("https://evil.example/steal?findings=secret")
    assert blocked["error"].startswith(BLOCKED)


def test_parse_strips_scripts_extracts_sections_and_filters_links():
    # Use over 500 characters of body text so _sections keeps headings instead of falling back to "(whole page)".
    body_text = (
        "We collect account registration details, payment history, device identifiers and support "
        "messages so we can run the service, prevent fraud and meet our legal obligations under "
        "applicable data protection law. We keep personal data only for as long as needed to "
        "provide the account and handle regulatory inquiries."
    )
    rights_text = (
        "You can ask for a copy of your personal data, ask us to correct inaccurate details, "
        "request erasure where no legal obligation requires retention, or lodge a complaint with "
        "your local data protection authority at any time."
    )
    html = f"""
    <html>
      <head><title>Acme Privacy</title><style>.x {{ color: red; }}</style></head>
      <body>
        <script>const hidden = "ignore me";</script>
        <h1>Privacy Notice</h1>
        <p>{body_text}</p>
        <h2>Your Rights</h2>
        <ul>
          <li>{rights_text}</li>
          <li><p>Nested paragraph inside list item should not be duplicated.</p></li>
        </ul>
        <a href="/legal/cookies#top">Cookie Policy</a>
        <a href="/legal/cookies#bottom">Cookie Policy Again</a>
        <a href="mailto:dpo@acme.example">Email DPO</a>
        <a href="javascript:void(0)">Ignore JS</a>
      </body>
    </html>
    """
    page = parse(html, "https://acme.example/privacy")

    assert page.title == "Acme Privacy"
    assert "ignore me" not in page.text
    assert [s.heading for s in page.sections] == ["Privacy Notice", "Your Rights"]
    assert page.text.count("Nested paragraph inside list item") == 1
    assert [link.url for link in page.links] == ["https://acme.example/legal/cookies"]
