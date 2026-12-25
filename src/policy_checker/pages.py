"""Download a web page (or PDF) and split it into sections (a heading and its text) and links."""

import io
import ipaddress
import re
import socket
import struct
import unicodedata
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlsplit

import httpx
from bs4 import BeautifulSoup, NavigableString
from pypdf import PdfReader
from pypdf.errors import PyPdfError

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; privacy-policy-checker/0.1)",
    "Accept-Language": "en",
}
HEADINGS = ["h1", "h2", "h3", "h4"]
# Tags that start a new line of text. Tags inside a sentence, like <a> or <strong>, don't.
BLOCKS = ["p", "li", "dt", "dd", "td", "th", "div", "section", "article", "blockquote"]
MAX_REDIRECTS = 5
# Limits on what one website can make this program hold in memory.
MAX_PAGE_BYTES = 5_000_000
MAX_PDF_PAGES = 100
NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
NAT64_LOCAL_PREFIX = ipaddress.IPv6Network("64:ff9b:1::/48")
HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
    re.IGNORECASE,
)
# Corrupt or unsupported PDFs can raise stdlib parsing errors inside pypdf, not only PyPdfError.
PDF_PARSE_ERRORS = (
    PyPdfError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
    NotImplementedError,
    struct.error,
    zlib.error,
    RecursionError,
)


class PageError(Exception):
    """The page could not be downloaded or read. The message is passed on to the model."""


@dataclass
class Section:
    heading: str
    text: str


@dataclass
class Link:
    text: str
    url: str


@dataclass
class Page:
    url: str  # the address after any redirects
    title: str
    sections: list[Section] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(f"{s.heading}\n{s.text}" for s in self.sections)


def full_url(url: str) -> str:
    """Add https:// when the address was given without it, like "monzo.com"."""
    return url if url.lower().startswith(("http://", "https://")) else "https://" + url


def site_of(url: str) -> str:
    """The host name of an address, without "www.", like "monzo.com".

    A user name before "@" is ignored, and a port is kept only when it isn't the usual one,
    so "https://x@sub.acme.example:443" gives "sub.acme.example". A malformed address, like one
    with port 99999, gives "", which is never on any site.
    """
    try:
        parts = urlparse(full_url(url))
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").removeprefix("www.")
    return host if port in (None, 80, 443) else f"{host}:{port}"


def page_key(url: str) -> str:
    """One spelling per page, so "www.Monzo.com/privacy/#top" finds "https://monzo.com/privacy".

    http or https, "www.", the usual port, a trailing slash and capitals in the host make no
    difference. The path and query keep their capitals: /Privacy and /privacy can be different
    pages. This is only for finding a page already read, never for deciding what may be opened.
    """
    url = full_url(url.strip())
    site = site_of(url)
    if not site:
        return url  # malformed, so no page was ever read there
    parts = urlsplit(url)
    query = f"?{parts.query}" if parts.query else ""
    return f"https://{site}{parts.path.rstrip('/')}{query}"


def link_address(page_url: str, href: str) -> str | None:
    """The full address behind a link or redirect, or None if it isn't a valid web address.

    One broken link must not make the whole page unreadable, and urljoin and urlparse raise
    ValueError on an address like "http://[bad".
    """
    try:
        url = urljoin(page_url, href).split("#")[0]
        return url if urlparse(url).scheme in ("http", "https") else None
    except ValueError:
        return None


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        if address in NAT64_WELL_KNOWN_PREFIX:
            # Validate the embedded IPv4 destination (RFC 6052) so public NAT64 sites still
            # work on IPv6-only networks while loopback/private/metadata targets are blocked.
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
            return _is_public_address(embedded)
        if address in NAT64_LOCAL_PREFIX:
            return False
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_unspecified
    )


def is_public(url: str) -> bool:
    """False if the host is this computer or a private network, going by its real IP addresses."""
    try:
        # Resolve the exact ASCII punycode host that httpx sends (IDNA2008 / UTS-46),
        # avoiding any IDNA2003 vs IDNA2008 mismatch between socket and httpx.
        host = httpx.URL(url).raw_host.decode("ascii")
        if not host:
            return False
        found = socket.getaddrinfo(host, None)
    except (httpx.InvalidURL, socket.gaierror, ValueError, UnicodeError) as error:
        raise PageError("could not find this website") from error
    addresses = [ipaddress.ip_address(entry[4][0]) for entry in found]
    return bool(addresses) and all(_is_public_address(address) for address in addresses)


def fetch(url: str, check: Callable[[str, bool], None]) -> Page:
    """Download one page. Raises PageError with a plain message when that fails.

    Redirects are followed here, one at a time, so that check (which raises PageError for an
    address that must not be opened) runs before every request and not only the first.
    """
    url = full_url(url).split("#")[0]
    for hop in range(MAX_REDIRECTS + 1):
        check(url, hop > 0)  # hop > 0: the website chose this address with a redirect
        try:
            # stream() downloads the body only when it is read, so _read can stop at the limit.
            with httpx.stream(
                "GET",
                url,
                headers=HEADERS,
                follow_redirects=False,
                timeout=20,
                trust_env=False,
            ) as response:
                if not response.has_redirect_location:
                    return _read(response)
                # A redirect can be relative ("/privacy"), so join it to the address it came from.
                url = link_address(url, response.headers["location"])
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as error:
            raise PageError(f"could not download the page ({type(error).__name__})") from error
        if url is None:
            raise PageError("the page redirects to something that is not a valid web address")
    raise PageError(f"the page redirected more than {MAX_REDIRECTS} times")


def _read(response: httpx.Response) -> Page:
    """Download the body of the final response and parse it."""
    if response.status_code != 200:
        raise PageError(f"the site answered with status {response.status_code}")
    content_type = response.headers.get("content-type", "").lower()
    if "pdf" not in content_type and "html" not in content_type:
        raise PageError(f"the page is not HTML or PDF ({content_type or 'unknown type'})")

    body = bytearray()  # grows in place; adding to bytes would copy the whole page every time
    # iter_bytes unzips as it goes, so a small zipped file that unpacks to gigabytes stops too.
    # httpx unzips each piece it receives (up to 64 KB) in one go, so a hostile page can still use
    # about 100 MB for a moment. Parsing an ordinary page just under the limit can take more.
    for chunk in response.iter_bytes():
        if len(body) + len(chunk) > MAX_PAGE_BYTES:
            raise PageError(f"the page is larger than {MAX_PAGE_BYTES // 1_000_000} MB")
        body.extend(chunk)

    if "pdf" in content_type:
        return parse_pdf(bytes(body), str(response.url))
    return parse(body.decode(response.encoding or "utf-8", errors="replace"), str(response.url))


def parse_pdf(data: bytes, url: str) -> Page:
    """A PDF has no headings to find, so each page of the document becomes one section.

    PDF text comes out with a line break at the end of every printed line, which splits phrases
    like "Data Protection / Officer" in two. Joining each page into one paragraph keeps them
    whole for search and for the quote check.

    A PDF over the page limit is refused, not cut short: something on a page that was never read
    would otherwise be reported as missing.
    """
    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise PageError(f"the PDF has more than {MAX_PDF_PAGES} pages")
        sections = [
            Section(heading=f"PDF page {number}", text=_pdf_text(page))
            for number, page in enumerate(reader.pages, start=1)
        ]
        title = (reader.metadata.title if reader.metadata else None) or "PDF document"
    except PDF_PARSE_ERRORS as error:
        raise PageError("the PDF could not be read") from error
    return Page(url=url, title=title, sections=sections)


def _pdf_text(page) -> str:
    # NFKC turns ligature characters (a single character for "fi" or "ffi") back into plain
    # letters, so a search for "officer" finds "Officer" in the PDF.
    text = unicodedata.normalize("NFKC", page.extract_text() or "")
    return " ".join(text.split())


def _is_hidden(tag) -> bool:
    if tag.attrs is None:
        return False
    if tag.has_attr("hidden"):
        return True
    style = tag.get("style")
    return isinstance(style, str) and bool(HIDDEN_STYLE_RE.search(style))


def _is_in_hidden_subtree(tag) -> bool:
    current = tag
    while current is not None and getattr(current, "name", None) is not None:
        if _is_hidden(current):
            return True
        current = current.parent
    return False


def parse(html: str, url: str) -> Page:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""

    for tag in soup(["title", "script", "style", "noscript", "svg", "template"]):
        tag.decompose()

    links = _links(soup, url)
    return Page(url=url, title=title, sections=_sections(soup), links=links)


def _links(soup: BeautifulSoup, base_url: str) -> list[Link]:
    seen = set()
    links = []
    for a in soup.find_all("a", href=True):
        if _is_in_hidden_subtree(a):
            continue
        url = link_address(base_url, a["href"])
        if url is None or url in seen:
            continue
        seen.add(url)
        links.append(Link(text=a.get_text(" ", strip=True)[:80], url=url))
    return links


def _sections(soup: BeautifulSoup) -> list[Section]:
    """Walk the page in order. Each heading starts a new section, and all other text joins it.

    The walk visits pieces of text, not a list of allowed tags, so nothing is lost when a site
    keeps its policy in <div>s or a table header, and nested tags can't count text twice.
    """
    # Each section is a heading and its lines, and each line is a list of pieces of text.
    sections = [("(top of page)", [])]
    last_block = None
    for node in soup.descendants:
        if node.name in HEADINGS:
            heading = _join(node.strings)
            if heading:
                sections.append((heading, []))
        elif node.name == "br":
            last_block = None  # the text after a line break goes on a new line
        # The exact type check skips HTML comments, which are a subclass of NavigableString.
        elif type(node) is NavigableString and not node.find_parent(HEADINGS):
            block = node.find_parent(BLOCKS)
            lines = sections[-1][1]
            if lines and block is not None and block is last_block:
                lines[-1].append(node)  # a tag inside a sentence: the same line goes on
            elif node.strip():
                lines.append([node])
                last_block = block
    return [
        Section(heading, "\n".join(_join(line) for line in lines))
        for heading, lines in sections
        if lines or heading != "(top of page)"
    ]


def _join(pieces: Iterable[str]) -> str:
    """Join the pieces of one line, which are split wherever a tag like <a> starts or ends.

    The page's own spaces are kept and none are added next to punctuation, so <b>Monzo</b>'s stays
    "Monzo's" and (<a>ICO</a>) stays "(ICO)". Two words with only a tag between them, like
    <span>Retention</span><span>We keep</span>, still get a space so they don't run together.
    """
    line = ""
    for piece in pieces:
        if re.match(r"[\w.,;:!?]", line[-1:]) and re.match(r"\w", piece):
            line += " "
        line += piece
    return " ".join(line.split())
