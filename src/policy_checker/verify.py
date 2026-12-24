"""Check that each quote really appears on a page the agent read (string matching, no model)."""

import re
import unicodedata

from policy_checker.pages import Page, page_key
from policy_checker.schema import CheckedFinding, Finding, Findings, Status

MIN_QUOTE_WORDS = 4  # a quote like "your rights" would match almost any policy

# Web pages and models write the same punctuation in different ways: curly or straight quotes,
# long or short dashes, non-breaking spaces. These are made the same before comparing, so a
# correct quote isn't rejected over a typographic detail.
SAME_CHARACTER = str.maketrans(
    {
        "\u2018": "'",  # left single quote
        "\u2019": "'",  # right single quote (also the curly apostrophe)
        "\u201c": '"',  # left double quote
        "\u201d": '"',  # right double quote
        "\u2013": "-",  # en dash
        "\u2014": "-",  # em dash
        "\u00a0": " ",  # non-breaking space
    }
)


def normalise(text: str) -> str:
    # NFKC turns look-alike characters into plain ones. The one that matters here: PDFs often
    # store "fi" and "ffi" as single ligature characters, so "Officer" on the page wouldn't
    # match "Officer" typed by the model. N26's policy PDF does exactly that.
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(SAME_CHARACTER).replace("\u200b", "")
    text = re.sub(r"\s+", " ", text)
    # Some pages, and text taken out of PDFs, have a stray space before a full stop or comma
    # ("dpo@monzo.com ."), which a model copying the sentence leaves out.
    text = re.sub(r" ([.,;:])", r"\1", text)
    return text.lower().strip()


def quote_found(quote: str, pages: list[Page]) -> bool:
    quote = normalise(quote)
    if len(quote.split()) < MIN_QUOTE_WORDS:
        return False
    return any(quote in normalise(page.text) for page in pages)


def check(finding: Finding, pages: dict[str, Page]) -> CheckedFinding:
    """Look for the finding's quote on the pages the agent read (keyed by page_key)."""
    fields = finding.model_dump()
    if finding.status in (Status.MISSING, Status.NOT_READ):
        return CheckedFinding(**fields, quote_found=None)  # nothing was claimed, nothing to check
    # Look on the page the model named first. Models sometimes name the wrong page for a quote
    # that is real, so the other pages count too, and the address is corrected to match.
    cited = pages.get(page_key(finding.page_url))
    for page in ([cited] if cited else []) + list(pages.values()):
        if quote_found(finding.quote, [page]):
            return CheckedFinding(**fields | {"page_url": page.url}, quote_found=True)
    return CheckedFinding(**fields, quote_found=False)


def enforce_read_rules(findings: Findings, pages: dict[str, Page], min_words: int) -> Findings:
    """Rules the prompt asks for, kept in code because the model doesn't always follow them.
    pages is keyed by page_key.

    - Unknown is not missing. If the policy page itself wasn't read, or had almost no text (under
      min_words), the agent can't know something is left out, so "missing" becomes "not_read".
      Other pages don't count: a long home page says nothing about what the policy leaves out.
    - The policy address must be a page the agent actually opened, and is given as that page's
      real address (after any redirect). Otherwise it is left empty.
    """
    policy = pages.get(page_key(findings.policy_url))
    read_policy = policy is not None and len(policy.text.split()) >= min_words
    fixed = []
    for finding in findings.findings:
        if finding.status == Status.MISSING and not read_policy:
            note = (
                "No page with enough text was read at the policy address, so this is unknown. "
                f"{finding.note}"
            )
            finding = finding.model_copy(update={"status": Status.NOT_READ, "note": note})
        fixed.append(finding)
    return Findings(policy_url=policy.url if policy else "", findings=fixed)
