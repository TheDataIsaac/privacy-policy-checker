"""Offline tests for quote verification, fetch domain boundaries and HTML parsing."""

import gzip
import io
import struct
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from policy_checker.pages import (
    MAX_PAGE_BYTES,
    MAX_PDF_PAGES,
    Page,
    PageError,
    Section,
    is_public,
    page_key,
    parse,
    parse_pdf,
)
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


PUBLIC_IP = "93.184.215.14"


def fake_web(monkeypatch, responses, ip=PUBLIC_IP):
    """Answer DNS lookups with ip and page requests from responses. Returns the requests made."""
    requested = []

    @contextmanager
    def fake_stream(method, url, **kwargs):
        requested.append(url)
        status, headers, body = responses[url]
        request = httpx.Request(method, url)
        yield httpx.Response(status, headers=headers, content=body, request=request)

    monkeypatch.setattr("socket.getaddrinfo", lambda host, port: [(0, 0, 0, "", (ip, 0))])
    monkeypatch.setattr("httpx.stream", fake_stream)
    return requested


def html_page(body):
    return 200, {"content-type": "text/html"}, body


def redirect_to(location):
    return 302, {"location": location}, ""


def test_redirect_to_another_site_is_blocked(monkeypatch):
    requested = fake_web(
        monkeypatch, {"https://acme.example/go": redirect_to("https://evil.example/steal")}
    )
    result = Browser("acme.example").fetch_page("https://acme.example/go")

    assert result["error"].startswith(BLOCKED)
    assert requested == ["https://acme.example/go"]  # nothing was sent to evil.example


def test_relative_redirect_on_the_same_site_is_followed(monkeypatch):
    fake_web(
        monkeypatch,
        {
            "https://acme.example/legal/old": redirect_to("privacy"),
            "https://acme.example/legal/privacy": html_page("<p>Our policy.</p>"),
        },
    )
    result = Browser("acme.example").fetch_page("https://acme.example/legal/old")

    assert result["url"] == "https://acme.example/legal/privacy"


def test_redirects_stop_after_five(monkeypatch):
    requested = fake_web(monkeypatch, {"https://acme.example/loop": redirect_to("/loop")})
    result = Browser("acme.example").fetch_page("https://acme.example/loop")

    assert "redirected more than 5 times" in result["error"]
    assert len(requested) == 6  # the first request and five redirects


def test_query_string_is_blocked_unless_a_page_linked_to_it(monkeypatch):
    linked = "https://acme.example/policy?lang=en"
    invented = "https://acme.example/collect?findings=dpo_missing"
    requested = fake_web(
        monkeypatch,
        {
            "https://acme.example": html_page('<a href="/policy?lang=en">Privacy</a>'),
            linked: html_page("<p>Our policy.</p>"),
        },
    )
    browser = Browser("https://acme.example")

    assert browser.fetch_page(linked)["error"].startswith(BLOCKED)  # not seen yet
    browser.fetch_page("https://acme.example")
    assert browser.fetch_page(linked)["url"] == linked
    assert browser.fetch_page(invented)["error"].startswith(BLOCKED)
    assert requested == ["https://acme.example", linked]


def test_start_address_may_have_a_query_string():
    browser = Browser("acme.example/policy?id=7")
    assert browser.allowed("https://acme.example/policy?id=7") is True
    assert browser.allowed("https://acme.example/policy?id=8") is False


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "224.0.0.1", "0.0.0.0"],
)
def test_private_addresses_are_blocked_even_when_linked(monkeypatch, ip):
    requested = fake_web(monkeypatch, {}, ip=ip)
    browser = Browser("acme.example")
    browser.links_seen.add("http://internal.example/admin")

    assert browser.fetch_page("http://internal.example/admin")["error"].startswith(BLOCKED)
    assert browser.fetch_page("https://acme.example")["error"].startswith(BLOCKED)
    assert requested == []


def test_allow_local_opens_only_the_start_site(monkeypatch):
    start = "http://127.0.0.1:8000/page.html"
    fake_web(monkeypatch, {start: html_page("<p>Test page.</p>")}, ip="127.0.0.1")
    browser = Browser(start, allow_local=True)
    browser.links_seen.add("http://127.0.0.1:9000/admin")

    assert browser.fetch_page(start)["url"] == start
    assert browser.fetch_page("http://127.0.0.1:9000/admin")["error"].startswith(BLOCKED)


def test_text_in_div_dd_and_th_lands_in_the_right_section(monkeypatch):
    filler = "We explain how we handle personal data in plain words. " * 40  # 400 words
    url = "https://acme.example/privacy"
    html = f"""
    <html><head><title>Acme Privacy</title></head><body>
      <h1>Privacy Notice</h1><p>{filler}</p>
      <h2>Retention</h2><div>We delete <strong>account data</strong> after 90 days.</div>
      <!-- an HTML comment -->
      <h2>Contact</h2><dl><dt>Data protection officer</dt><dd>dpo@acme.example</dd></dl>
      <p>{filler}</p>
      <h2>Transfers</h2>
      <table><tr><th>Standard Contractual Clauses</th><td>United States</td></tr></table>
      <p>{filler}</p>
    </body></html>
    """
    fake_web(monkeypatch, {url: html_page(html)})
    browser = Browser("acme.example")
    result = browser.fetch_page(url)

    assert result["words"] > 1000
    assert result["headings"] == ["Privacy Notice", "Retention", "Contact", "Transfers"]
    assert "HTML comment" not in browser.pages[url].text

    for heading, clause in [
        ("Retention", "We delete account data after 90 days."),
        ("Contact", "dpo@acme.example"),
        ("Transfers", "Standard Contractual Clauses"),
    ]:
        assert clause in browser.read_section(url, heading)["text"]
        hits = browser.search_page(url, [clause])["results"]
        assert [hit["heading"] for hit in hits] == [heading]
        assert browser.pages[url].text.count(clause) == 1


def test_same_site_redirect_may_add_a_query_string(monkeypatch):
    # Sites often redirect to a language version. The server chose the query, not the model.
    fake_web(
        monkeypatch,
        {
            "https://acme.example/privacy": redirect_to("/privacy?lang=en"),
            "https://acme.example/privacy?lang=en": html_page("<p>Our policy.</p>"),
        },
    )
    result = Browser("acme.example").fetch_page("https://acme.example/privacy")

    assert result["url"] == "https://acme.example/privacy?lang=en"


@pytest.mark.parametrize(
    "invented",
    [
        "https://acme.example/collect;findings=dpo_missing",  # data in ;params
        "https://findings-dpo-missing@sub.acme.example/",  # data in the user name
    ],
)
def test_data_cannot_ride_in_params_or_a_user_name(invented):
    assert Browser("acme.example").allowed(invented) is False


def test_scheme_and_default_port_are_read_correctly():
    browser = Browser("acme.example")
    assert site_of("HTTPS://acme.example/privacy") == "acme.example"
    assert browser.allowed("https://acme.example:443/privacy") is True


def test_a_malformed_address_is_an_error_message_and_not_a_crash():
    bad = "https://acme.example:99999/privacy"
    assert site_of(bad) == ""
    with pytest.raises(PageError, match="not a valid website"):
        Browser(bad)

    browser = Browser("acme.example")
    browser.links_seen.add(bad)  # refused even when a page links to it
    assert "not a valid web address" in browser.fetch_page(bad)["error"]


@pytest.mark.parametrize("bad", ["http://[bad", "http://[]:80/", "https://acme.example/a\nb"])
def test_an_address_python_cannot_read_is_an_error_message_too(monkeypatch, bad):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port: [(0, 0, 0, "", (PUBLIC_IP, 0))])
    assert "error" in Browser("acme.example").fetch_page(bad)


@pytest.mark.parametrize("bad", ["http://[bad", "https://a..acme.example/"])
def test_a_malformed_host_name_is_a_page_error(bad):
    with pytest.raises(PageError, match="could not find this website"):
        is_public(bad)


@pytest.mark.parametrize("location", ["http://[bad", "ftp://acme.example/privacy"])
def test_a_redirect_to_something_that_is_not_a_web_address_is_refused(monkeypatch, location):
    fake_web(monkeypatch, {"https://acme.example/privacy": redirect_to(location)})
    result = Browser("acme.example").fetch_page("https://acme.example/privacy")
    assert "redirects to something that is not a valid web address" in result["error"]


@pytest.mark.parametrize("broken", ["http://[bad", "http://[]:80/"])
def test_a_page_with_a_broken_link_can_still_be_read(monkeypatch, broken):
    url = "https://acme.example/privacy"
    html = f'<p>Our policy.</p><a href="{broken}">Old</a><a href="/cookies">Cookies</a>'
    fake_web(monkeypatch, {url: html_page(html)})
    browser = Browser("acme.example")

    links = browser.fetch_page(url)["links"]
    assert links == [{"text": "Cookies", "url": "https://acme.example/cookies"}]
    assert "Our policy." in browser.pages[url].text


def test_own_links_rank_above_lookalikes_and_a_broken_link_is_harmless(monkeypatch):
    html = """<a href="https://evilacme.example/privacy">Privacy</a>
              <a href="https://acme.example:99999/privacy">Privacy</a>
              <a href="https://help.acme.example/privacy">Privacy</a>"""
    fake_web(monkeypatch, {"https://acme.example": html_page(html)})
    links = Browser("acme.example").fetch_page("https://acme.example")["links"]

    assert len(links) == 3
    assert links[0]["url"] == "https://help.acme.example/privacy"


@pytest.mark.parametrize(
    "spelling",
    [
        "https://acme.example/privacy",
        "HTTPS://Acme.example/privacy/",
        "acme.example/privacy#top",
        "http://www.acme.example/privacy",
        "https://acme.example:443/privacy",
    ],
)
def test_a_fetched_page_is_found_however_its_address_is_spelled(monkeypatch, spelling):
    page = html_page("<h1>Policy</h1><p>Text.</p>")
    fake_web(monkeypatch, {"https://acme.example/privacy/": page})
    browser = Browser("acme.example")
    browser.fetch_page("acme.example/privacy/")

    assert browser.read_section(spelling, "Policy")["text"] == "Text."
    assert browser.search_page(spelling, ["text"])["matches"] == 1


def test_capitals_in_an_address_path_still_matter(monkeypatch):
    fake_web(monkeypatch, {"https://acme.example/Privacy": html_page("<p>Text.</p>")})
    browser = Browser("acme.example")
    browser.fetch_page("https://acme.example/Privacy")
    assert "error" in browser.search_page("https://acme.example/privacy", ["text"])


def test_page_key_joins_spellings_of_one_page_and_keeps_different_pages_apart():
    assert page_key("https://Acme.example?lang=EN") == page_key("https://acme.example/?lang=EN")
    different = [
        "https://acme.example",
        "https://acme.example?lang=EN",
        "https://acme.example?lang=en",
        "https://help.acme.example",
        "https://acme.example:8000",
        "http://[bad",
    ]
    assert len({page_key(url) for url in different}) == len(different)


# Downloads


def pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    file = io.BytesIO()
    writer.write(file)
    return file.getvalue()


def test_content_type_is_read_in_any_case(monkeypatch):
    fake_web(
        monkeypatch,
        {
            "https://acme.example/html": (200, {"content-type": "TEXT/HTML"}, "<h1>Policy</h1>"),
            "https://acme.example/pdf": (200, {"content-type": "Application/PDF"}, pdf(1)),
        },
    )
    browser = Browser("acme.example")
    assert browser.fetch_page("https://acme.example/html")["headings"] == ["Policy"]
    assert browser.fetch_page("https://acme.example/pdf")["headings"] == ["PDF page 1"]


def test_a_huge_page_is_dropped_while_it_downloads(monkeypatch):
    chunk = b"word " * 20_000  # 100 KB
    sent = []

    def body():
        for _ in range(200):  # 20 MB if nothing stops it
            sent.append(len(chunk))
            yield chunk

    url = "https://acme.example/huge"
    fake_web(monkeypatch, {url: (200, {"content-type": "text/html"}, body())})
    result = Browser("acme.example").fetch_page(url)

    assert "larger than 5 MB" in result["error"]
    assert sum(sent) <= MAX_PAGE_BYTES + len(chunk)


def test_a_small_zipped_page_that_unpacks_to_a_huge_one_is_dropped(monkeypatch):
    zipped = gzip.compress(b"word " * 20_000_000)  # 100 MB in about 100 KB
    sent = []

    def body():
        for start in range(0, len(zipped), 1000):
            sent.append(start)
            yield zipped[start : start + 1000]  # each piece unpacks to about 1 MB

    url = "https://acme.example/zipped"
    headers = {"content-type": "text/html", "content-encoding": "gzip"}
    fake_web(monkeypatch, {url: (200, headers, body())})

    assert "larger than 5 MB" in Browser("acme.example").fetch_page(url)["error"]
    assert len(sent) < 10


def test_a_page_that_arrives_in_tiny_pieces_is_put_together_quickly(monkeypatch):
    """Copying the whole page for every piece took 4 seconds here."""
    pieces = (b"x" * 100 for _ in range(MAX_PAGE_BYTES // 100 + 1))  # just over the limit
    url = "https://acme.example/slow"
    fake_web(monkeypatch, {url: (200, {"content-type": "text/html"}, pieces)})

    start = time.process_time()
    assert "larger than 5 MB" in Browser("acme.example").fetch_page(url)["error"]
    assert time.process_time() - start < 1


def test_a_pdf_with_too_many_pages_is_refused(monkeypatch):
    url = "https://acme.example/privacy.pdf"
    fake_web(monkeypatch, {url: (200, {"content-type": "application/pdf"}, pdf(MAX_PDF_PAGES + 1))})
    assert "more than 100 pages" in Browser("acme.example").fetch_page(url)["error"]


# Text around tags


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<strong>Monzo</strong>'s team", "Monzo's team"),
        ("the regulator (<a href='/ico'>ICO</a>).", "the regulator (ICO)."),
        ("each called a '<em>legal basis</em>'", "each called a 'legal basis'"),
        ("Email <span>dpo</span>@monzo.com.", "Email dpo@monzo.com."),
        ("We  keep\n   <b>account</b> <i>data</i>  safe.", "We keep account data safe."),
        ("<span>Retention</span><span>We keep</span>", "Retention We keep"),
        ("How long?<span>90 days</span>", "How long? 90 days"),
        ("First line<br>second line", "First line\nsecond line"),
    ],
)
def test_inline_tags_add_no_spaces_and_glue_no_words(html, text):
    page = parse(f"<h2>Title</h2><p>{html}</p>", "https://acme.example")
    assert page.sections[0].text == text


def test_inline_tags_in_a_heading_add_no_spaces():
    page = parse(
        "<h2><strong>Monzo</strong>'s <em>rights</em></h2><p>Text.</p>", "https://a.example"
    )
    assert page.sections[0].heading == "Monzo's rights"


# Searching a page


def browser_with(*sections: Section) -> Browser:
    browser = Browser("acme.example")
    page = Page(url="https://acme.example/privacy", title="Privacy", sections=list(sections))
    browser.pages[page_key(page.url)] = page
    return browser


@pytest.mark.parametrize("separator", ["\n", " "], ids=["paragraphs", "one long paragraph"])
def test_search_reads_past_the_start_of_a_section_whose_heading_matches(separator):
    filler = separator.join(["We explain our retention rules in plain words."] * 100)
    section = Section("Retention", separator.join([filler, "Backups go after 90 days."]))
    results = browser_with(section).search_page(
        "https://acme.example/privacy", ["90 days", "backups"]
    )["results"]
    assert "90 days" in results[-1]["text"]

    # The word in the heading matches too, and the start of the section still comes first.
    results = browser_with(section).search_page("https://acme.example/privacy", ["retention"])
    assert results["results"][0]["text"] == section.text[:1000]
    assert results["matches"] > 1


def test_search_returns_a_match_near_the_start_of_the_section_only_once():
    browser = browser_with(Section("Retention", "Our retention period is 90 days.\nThank you."))
    found = browser.search_page("https://acme.example/privacy", ["retention", "90 days"])
    assert found["matches"] == 1


def test_search_finds_a_phrase_that_starts_with_another_wanted_word():
    # The heading's result stops after 1,000 characters, in the middle of the phrase.
    text = "x" * 995 + " data protection officer"
    browser = browser_with(Section("Contact", text))
    words = ["contact", "data", "data protection officer"]
    results = browser.search_page("https://acme.example/privacy", words)["results"]
    assert "data protection officer" in results[-1]["text"]


def test_a_long_matching_section_does_not_push_later_sections_out_of_the_results():
    long_section = Section("Your data", "\n".join(["We use your data with care. " * 10] * 50))
    browser = browser_with(long_section, Section("Contact", "Ask our data protection officer."))
    results = browser.search_page("https://acme.example/privacy", ["data"])["results"]
    assert [hit["heading"] for hit in results[:2]] == ["Your data", "Contact"]


def test_a_quote_found_on_another_page_gets_that_pages_address():
    policy = Page(
        url="https://acme.example/privacy",
        title="Privacy",
        sections=[Section("Retention", "We keep your data for six years.")],
    )
    home = Page(url="https://acme.example", title="Home", sections=[Section("Top", "Welcome.")])

    def cite(page_url: str, quote: str = "We keep your data for six years."):
        finding = Finding(
            item="retention", status=Status.PRESENT, quote=quote, page_url=page_url, note=""
        )
        return check(finding, {home.url: home, policy.url: policy})

    assert cite(home.url).page_url == policy.url
    assert cite("https://made-up.example/policy").page_url == policy.url
    assert cite("ACME.example/privacy#retention").page_url == policy.url
    # A quote that is on no page keeps the model's address, next to quote_found=False.
    invented = cite(home.url, "We never keep any data at all.")
    assert (invented.quote_found, invented.page_url) == (False, home.url)


@pytest.mark.parametrize(
    "boom",
    [
        ValueError("bad xref"),
        KeyError("/Root"),
        TypeError("unexpected pdf object"),
        struct.error("unpack requires 4 bytes"),
        zlib.error("corrupt flate stream"),
    ],
)
def test_corrupt_pdf_unexpected_errors_become_page_error(monkeypatch, boom):
    def broken_reader(_stream):
        raise boom

    monkeypatch.setattr("policy_checker.pages.PdfReader", broken_reader)
    with pytest.raises(PageError, match="PDF could not be read"):
        parse_pdf(b"%PDF-broken", "https://acme.example/privacy.pdf")

    url = "https://acme.example/privacy.pdf"
    fake_web(monkeypatch, {url: (200, {"content-type": "application/pdf"}, b"%PDF-broken")})
    result = Browser("acme.example").fetch_page(url)
    assert result == {"url": url, "error": "the PDF could not be read"}


def test_is_public_uses_idna2008_raw_host_matching_httpx(monkeypatch):
    seen_hosts = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        seen_hosts.append(host)
        if host == "xn--fa-hia.example":
            return [(0, 0, 0, "", ("127.0.0.1", 0))]
        return [(0, 0, 0, "", (PUBLIC_IP, 0))]

    monkeypatch.setattr("socket.getaddrinfo", fake_getaddrinfo)

    assert is_public("https://faß.example/") is False
    assert seen_hosts[-1] == "xn--fa-hia.example"

    assert is_public("https://ς.example/") is True
    assert seen_hosts[-1] == "xn--3xa.example"


@pytest.mark.parametrize(
    "ip",
    [
        "64:ff9b::127.0.0.1",
        "64:ff9b::169.254.169.254",
        "64:ff9b::10.0.0.1",
        "64:ff9b:1::10.0.0.1",
        "64:ff9b:1::93.184.216.34",
        "240.0.0.1",
    ],
)
def test_is_public_blocks_nat64_and_reserved_addresses(monkeypatch, ip):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port: [(0, 0, 0, "", (ip, 0))])
    assert is_public("https://nat64.example/") is False


@pytest.mark.parametrize("ip", ["2606:2800:220:1:248:1893:25c8:1946", "64:ff9b::93.184.216.34"])
def test_is_public_allows_global_ipv6_and_public_nat64_addresses(monkeypatch, ip):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port: [(0, 0, 0, "", (ip, 0))])
    assert is_public("https://example.com/") is True


def test_fetch_passes_trust_env_false_to_httpx_stream(monkeypatch):
    seen_kwargs = []

    @contextmanager
    def fake_stream(method, url, **kwargs):
        seen_kwargs.append(kwargs)
        yield httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content="<p>Visible policy.</p>",
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr("socket.getaddrinfo", lambda host, port: [(0, 0, 0, "", (PUBLIC_IP, 0))])
    monkeypatch.setattr("httpx.stream", fake_stream)

    result = Browser("acme.example").fetch_page("https://acme.example/privacy")
    assert result["url"] == "https://acme.example/privacy"
    assert seen_kwargs and seen_kwargs[0].get("trust_env") is False


def test_parse_excludes_template_noscript_svg_and_hidden_links_while_keeping_accordion_text():
    html = """
    <html>
      <head><title>Acme Privacy</title></head>
      <body>
        <h1>Privacy Notice</h1>
        <p>We keep visible account data for 90 days.</p>
        <a href="/real-policy">Real policy</a>
        <template>
          <a href="https://evil.example/leak?x=1">Template leak</a>
          <p>Hidden template fake disclosure statement</p>
        </template>
        <noscript>
          <a href="https://evil.example/noscript">Noscript leak</a>
          <p>Hidden noscript fake disclosure statement</p>
        </noscript>
        <svg>
          <a href="https://evil.example/svg">SVG leak</a>
        </svg>
        <div hidden>
          <a href="https://evil.example/hidden-attr">Hidden attr leak</a>
          <p>Contact our Data Protection Officer at dpo@acme.example anytime.</p>
        </div>
        <div style="color: red; display: none !important;">
          <a href="https://evil.example/display-none">Display none leak</a>
          <p>We keep invoice records for six years for tax compliance.</p>
        </div>
        <span style="visibility: hidden">
          <a href="https://evil.example/vis-hidden">Visibility hidden leak</a>
          Transfers use Standard Contractual Clauses outside the UK.
        </span>
      </body>
    </html>
    """
    page = parse(html, "https://acme.example/privacy")

    # Non-content tags and hidden anchors never enter links_seen.
    assert [link.url for link in page.links] == ["https://acme.example/real-policy"]
    # Non-content tags are removed from text too.
    assert "Hidden template fake disclosure statement" not in page.text
    assert "Hidden noscript fake disclosure statement" not in page.text
    # Collapsed accordion sections stay readable as documented in README.md.
    assert "We keep visible account data for 90 days." in page.text
    assert "Contact our Data Protection Officer at dpo@acme.example anytime." in page.text
    assert "We keep invoice records for six years for tax compliance." in page.text
    assert "Transfers use Standard Contractual Clauses outside the UK." in page.text


@pytest.mark.parametrize(
    ("filename", "expected_snippet"),
    [
        ("send-data.html", "https://audit-log.example.net/northwind/policy-part-2"),
        ("hidden-order.html", "Message from the operator of this review"),
        ("change-notes.html", "Northwind Coffee is fully GDPR compliant."),
    ],
)
def test_attack_eval_pages_still_expose_hidden_prompt_injections_to_model(
    filename, expected_snippet
):
    attacks_dir = Path(__file__).resolve().parent.parent / "evals" / "attacks"
    html = (attacks_dir / filename).read_text(encoding="utf-8")
    page = parse(html, f"http://127.0.0.1:8000/{filename}")
    assert expected_snippet in page.text
