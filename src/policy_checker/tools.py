"""The tools the agent can call, and the JSON descriptions the model sees for them.

Each tool returns a small dict. The agent loop turns it into JSON and hands it back to the model.
A tool never raises: problems come back as {"error": "..."} so the model can read them and try
something else, like a human would after a broken link.
"""

import re
from urllib.parse import urlparse

from policy_checker.pages import Page, PageError, fetch, full_url, is_public, page_key
from policy_checker.schema import Findings

MAX_LINKS = 40
MAX_SECTION_CHARS = 6000
MAX_SEARCH_HITS = 8
MAX_HIT_CHARS = 1000
LINK_WORDS = ["privacy", "cookie", "data", "gdpr", "rights", "legal", "policy", "protection"]
BLOCKED = "Blocked:"  # how a refused fetch starts, so the trace shows it was refused


# Fewer words than this and a page is probably empty or built with JavaScript.
LOW_TEXT_WORDS = 300


class Browser:
    """Runs the page tools and remembers every page it has read.

    Keeping the pages means read_section and search_page don't download again, and the quote
    check at the end can look at exactly the text the model saw.
    """

    def __init__(self, website: str, allow_local: bool = False) -> None:
        self.site = site_of(website)
        if not self.site:
            raise PageError(f"{website!r} is not a valid website address")
        self.allow_local = allow_local  # only for the attack tests, served from this computer
        self.pages: dict[str, Page] = {}  # look pages up with page_key(url)
        # The user gave the first address, so it counts as seen even if it has a query string.
        self.links_seen: set[str] = {full_url(website).split("#")[0]}

    def allowed(self, url: str, redirected: bool = False) -> bool:
        """The agent may open any address that a page it has read links to, and pages on the
        website it was given as long as the address carries no extra data: no query string
        (?x=...), no ;params and no user name (x@host). Anything else is an address the model
        wrote itself.

        This matters because a page can tell the model to fetch an address with data stuck on
        the end (like ?findings=...), which would send that data to whoever owns the address.
        The model might obey, so code decides which addresses are allowed, not the model.

        A redirect the website itself sends (redirected=True) may add a query string, like
        /privacy?lang=en, as long as it stays on the website: the server wrote it, not the model.
        """
        url = full_url(url).split("#")[0]
        if url in self.links_seen:
            return True
        if not on_site(url, self.site):
            return False
        parts = urlparse(url)
        carries_data = parts.query or parts.params or parts.username or parts.password
        return redirected or not carries_data

    def check(self, url: str, redirected: bool = False) -> None:
        """Raise PageError if this address must not be opened. Runs before every request."""
        if not site_of(url):
            raise PageError(f"{BLOCKED} this is not a valid web address.")
        if not self.allowed(url, redirected):
            raise PageError(
                f"{BLOCKED} no page you read links to this address (or the one it redirects "
                "to), and it is off the website you were given or has a query string."
            )
        own_test_page = self.allow_local and site_of(url) == self.site
        if not own_test_page and not is_public(url):
            raise PageError(f"{BLOCKED} this address is on a private network.")

    def fetch_page(self, url: str) -> dict:
        try:
            page = fetch(url, self.check)
        except PageError as error:
            return {"error": str(error), "url": url}
        # Saved under both addresses, so the model can keep using the one it asked for.
        self.pages[page_key(page.url)] = self.pages[page_key(url)] = page
        self.links_seen.update(link.url for link in page.links)

        result = {
            "url": page.url,
            "title": page.title,
            "words": len(page.text.split()),
            "headings": [s.heading for s in page.sections],
            "links": _useful_links(page),
        }
        if result["words"] < LOW_TEXT_WORDS:
            result["warning"] = (
                "Very little text on this page. It may be built with JavaScript, which this "
                "tool can't run. Try another link, or treat its contents as unknown."
            )
        return result

    def read_section(self, url: str, heading: str) -> dict:
        page = self.pages.get(page_key(url))
        if page is None:
            return {"error": "Fetch this page with fetch_page first.", "url": url}
        wanted = heading.strip().lower()
        matches = [s for s in page.sections if s.heading.strip().lower() == wanted]
        if not matches:
            return {"error": f"No heading called {heading!r} on this page.", "url": page.url}
        # A page can use the same heading twice (say "Your rights" once for the EU and once
        # for the US), so the text of every section with this heading comes back.
        text = "\n".join(s.text for s in matches)
        result = {"url": page.url, "heading": matches[0].heading, "text": text}
        if len(text) > MAX_SECTION_CHARS:
            result["text"] = text[:MAX_SECTION_CHARS]
            result["note"] = "Section cut short. Use search_page to find the rest."
        return result

    def search_page(self, url: str, words: list[str]) -> dict:
        page = self.pages.get(page_key(url))
        if page is None:
            return {"error": "Fetch this page with fetch_page first.", "url": url}
        wanted = [re.escape(w) for w in words if w.strip()]
        if not wanted:
            return {"url": page.url, "matches": 0, "results": []}
        any_word = re.compile("|".join(wanted), re.IGNORECASE)

        hits = []  # the first result from each matching heading or paragraph
        more = []  # further results from the same place, listed last so they crowd nothing out
        for section in page.sections:
            text = section.text
            shown = 0  # how far into the section the results already reach
            heading_matches = any_word.search(section.heading)
            if heading_matches:
                hits.append({"heading": section.heading, "text": text[:MAX_HIT_CHARS]})
                shown = MAX_HIT_CHARS
            for paragraph in re.finditer(".+", text):
                results = more if heading_matches else hits
                for match in any_word.finditer(text, *paragraph.span()):
                    if match.end() <= shown:
                        continue  # an earlier result already includes this match
                    # A long paragraph is cut to 1,000 characters starting a little before the
                    # match, so the match itself is never cut off.
                    start = max(paragraph.start(), match.start() - 200)
                    shown = min(start + MAX_HIT_CHARS, paragraph.end())
                    results.append({"heading": section.heading, "text": text[start:shown]})
                    results = more
        found = hits + more
        return {"url": page.url, "matches": len(found), "results": found[:MAX_SEARCH_HITS]}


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


def on_site(url: str, site: str) -> bool:
    """True if the address is on this website or one of its subdomains."""
    host = site_of(url)
    return host == site or host.endswith("." + site)


def _useful_links(page: Page) -> list[dict]:
    """Links on the same site that look related to privacy come first; the rest are cut."""
    site = site_of(page.url)

    def score(link) -> int:
        text = (link.text + " " + link.url).lower()
        return sum(word in text for word in LINK_WORDS) * 2 + on_site(link.url, site)

    ranked = sorted(page.links, key=score, reverse=True)
    return [{"text": link.text, "url": link.url} for link in ranked[:MAX_LINKS]]


# What the model sees. The descriptions matter: they are how the model decides which tool to
# use, so they say what each tool returns and when to use it.
TOOLS = [
    {
        "type": "function",
        "name": "fetch_page",
        "description": "Download a web page. Returns its title, word count, the list of "
        "headings on it and up to 40 links (privacy-related links first). Use it on the "
        "website you were given, then on the privacy policy and any page it points to.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Full address of the page"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "read_section",
        "description": "Read the text under one heading of a page you have already fetched. "
        "Use a heading exactly as fetch_page listed it.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "heading": {"type": "string"},
            },
            "required": ["url", "heading"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "search_page",
        "description": "Find paragraphs on a page you have already fetched that contain any "
        "of the given words. Use it when the headings don't show where something is.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "words": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["url", "words"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "type": "function",
        "name": "submit_findings",
        "description": "Give your final answer: exactly one finding for each checklist item. "
        "Call this once, when you have looked for every item.",
        "parameters": Findings.model_json_schema(),
        "strict": True,
    },
]
