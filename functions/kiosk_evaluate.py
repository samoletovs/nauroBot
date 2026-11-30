"""Turn a Telegram ``/evaluate`` message into a request for the kiosk evaluation queue.

kiosk evaluates business ideas and businesses for sale. Its queue is GitHub issues in the
kiosk repo labelled ``kiosk:evaluate`` plus a depth label, normally opened through the
``evaluate.yml`` issue form. ``/evaluate`` adds to that queue from a phone.

Everything here is pure: parse the free text, refuse text that holds seller contacts, and
build the issue title, labels and body. ``handlers`` does the I/O. The body is exactly what
GitHub renders for a submission of that form, so the kiosk-evaluate skill reads a request
sent from Telegram the same way as one made on GitHub.
"""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urlsplit

DEPTHS = ("screen", "deep", "plan")
KINDS = ("build", "acquire")
DEFAULT_DEPTH = "screen"

# The kiosk queue labels. Both kinds of label already exist in the kiosk repo.
LABEL_EVALUATE = "kiosk:evaluate"
LABEL_DEPTH_PREFIX = "kiosk:"

TITLE_PREFIX = "Evaluate: "
TITLE_MAX = 80
# What a GitHub issue form writes for a field that was left empty.
NO_RESPONSE = "_No response_"
NOTES = "Sent from Telegram via nauroBot."

USAGE = "Usage: /evaluate <idea or https link> [screen|deep|plan] [build|acquire]"
NEXT_STEP = "Open the kiosk queue in the Copilot app: /kiosk-evaluate queue"
FAILURE = (
    "I could not make the kiosk issue. "
    "Check the kiosk issues on GitHub before you send the idea again."
)
CONFIG_FAILURE = (
    "I could not make the kiosk issue. The KIOSK_REPO setting is not an owner/name repo."
)

# "/evaluate", or "/evaluate@SomeBot" as Telegram writes it in a group, then the free
# text. "/evaluated" and "/evaluation" are not this command.
_COMMAND = re.compile(r"\A/evaluate(?:@\w+)?(?=\s|\Z)", re.IGNORECASE)

_URL = re.compile(r"https://\S+", re.IGNORECASE)
# Sentence punctuation that is glued to the end of a pasted link, and is not part of it.
_URL_END_PUNCTUATION = ".,;:!?\"'»…"
_URL_CLOSERS = {")": "(", "]": "["}
# Punctuation around a keyword ("deep," or "(acquire)") is part of the keyword.
_WORD_EDGES = ".,;:!?()[]\"'"
# Separators left at the edges of the idea when a link or keyword is taken out.
_IDEA_EDGES = " \t\n,;:–—-"

_SS_HOSTS = ("ss.lv", "ss.com")
# Words that mark a business for sale: Latvian (also typed without diacritics), Russian
# and English. Stems match inflected forms ("pārdodu", "pārdošanai"). The English words
# must be whole, so "for sales teams" is not a sale.
_SALE_WORDS = re.compile(
    r"(?<!\w)(?:p[aā]rdod|p[aā]rdo[sš]ana|продам|прода[её]тся"
    r"|for\s+sale(?!\w)|selling(?!\w))",
    re.IGNORECASE,
)

# Seller contacts and ID codes never go to the kiosk repo. They belong in the private
# vault. A match refuses the whole request: a false alarm costs one edit, but a leak
# stays in the issue history. Dates ("2026-11-30"), year ranges ("2025-2026") and
# amounts with comma separators ("1,250,000") do not match.
_CONTACTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("an e-mail address", re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}")),
    # +371 or 00371, then 8 digits in any grouping: "+371 29 123 456", "00371-2912-3456".
    ("a phone number", re.compile(r"(?:\+|(?<!\d)00)\s*\(?\s*371\s*\)?(?:[\s./-]*\d){8}")),
    # Any other country: a plus and at least 8 digits, as in "+370 612 34567".
    ("a phone number", re.compile(r"\+\s*\(?\d(?:[\s()./-]*\d){7,}")),
    # 371 without the plus, as in a wa.me/37129123456 link.
    ("a phone number", re.compile(r"(?<!\d)371[26]\d{7}(?!\d)")),
    # A local mobile (2x) or landline (6x) number: "29123456", "29 123 456", "29-123-456"
    # or "2912 3456", with any whitespace between the groups. Only these groupings.
    (
        "a phone number",
        re.compile(r"(?<![\d+])[26]\d(?:\d{6}|[\s-]+\d{3}[\s-]+\d{3})(?!\d)"),
    ),
    # "2912 3456" has the shape of two years, so it is never a part of a date or a year
    # range ("2026-11-30", "2025-2026") and never two years ("2012 2025"). They look the
    # same once a message is folded onto one line.
    (
        "a phone number",
        re.compile(
            r"(?<![\d+])(?<!\d[-–—])(?!20\d\d\s+(?:19|20)\d\d(?!\d))"
            r"[26]\d{3}\s+\d{4}(?!\d|[-–—]\d)"
        ),
    ),
    # A company registration code: 11 digits that start with 4 or 5 (also inside a VAT
    # number such as LV40003123456).
    ("a registration code", re.compile(r"(?<!\d)[45]\d{10}(?!\d)")),
    # A personal code: "010190-12345", or the same 11 digits without the hyphen. A
    # personal code starts with a day (01-31) or with 32, never with 371.
    ("a personal code", re.compile(r"(?<!\d)\d{6}-\d{5}(?!\d)")),
    ("a personal code", re.compile(r"(?<!\d)(?!371)[0-3]\d{10}(?!\d)")),
)


class Request(NamedTuple):
    """One ``/evaluate`` request, in the fields of the kiosk issue form."""

    link: str
    idea: str
    kind: str
    depth: str


def command_text(text: object) -> str | None:
    """The free text after ``/evaluate``, or None when the message is not that command."""
    if not isinstance(text, str):
        return None
    match = _COMMAND.match(text)
    return None if match is None else text[match.end():]


def contact_findings(*texts: str) -> list[str]:
    """The kinds of contact or ID data in any of ``texts``, in a fixed order. Never the values."""
    found: list[str] = []
    for what, pattern in _CONTACTS:
        if what not in found and any(pattern.search(text) for text in texts):
            found.append(what)
    return found


def parse(text: str) -> Request:
    """Read the link, the idea, the kind and the depth from the free text.

    - **link**: the first https URL.
    - **idea**: the remaining text, without the keywords.
    - **depth**: the first of ``screen``/``deep``/``plan``, as a word anywhere. Default
      ``screen``.
    - **kind**: the first of ``build``/``acquire``, as a word anywhere. Without one, an
      ss.lv or ss.com ``/business`` link or a sale word makes it ``acquire``, and
      anything else is ``build``.
    """
    link = kind = depth = ""
    lines: list[str] = []
    for line in text.splitlines():
        tokens = line.split()
        kept: list[str] = []
        for token in tokens:
            if not link:
                link = _link_in(token)
                if link:
                    continue
            word = token.strip(_WORD_EDGES).casefold()
            if word in DEPTHS:
                depth = depth or word
            elif word in KINDS:
                kind = kind or word
            else:
                kept.append(token)
        # A line that held only a link or keywords goes. A blank line stays as a break.
        if kept or not tokens:
            lines.append(" ".join(kept))
    idea = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(_IDEA_EDGES)
    if not kind:
        kind = "acquire" if _is_ss_business(link) or _SALE_WORDS.search(idea) else "build"
    return Request(link, idea, kind, depth or DEFAULT_DEPTH)


def issue_title(request: Request) -> str:
    """``Evaluate: <idea or link>`` on one line, with at most 80 characters after the prefix."""
    summary = " ".join((request.idea or request.link).split())
    if len(summary) > TITLE_MAX:
        summary = summary[: TITLE_MAX - 1].rstrip() + "…"
    return TITLE_PREFIX + summary


def issue_labels(request: Request) -> list[str]:
    return [LABEL_EVALUATE, LABEL_DEPTH_PREFIX + request.depth]


def issue_body(request: Request) -> str:
    """The issue body exactly as GitHub renders a submission of kiosk's evaluate.yml form."""
    fields = (
        ("Link", request.link),
        ("The idea", request.idea),
        ("Kind", request.kind),
        ("How deep", request.depth),
        ("Notes", NOTES),
    )
    return "\n\n".join(f"### {label}\n\n{value or NO_RESPONSE}" for label, value in fields)


def refusal_reply(found: list[str]) -> str:
    return (
        f"I did not make the issue. The text contains {_and_list(found)}. "
        "Remove all contacts and ID codes. Then send the idea again. "
        "Keep them in the private vault, not in kiosk."
    )


def created_reply(number: int, url: str, request: Request, missing_labels: list[str]) -> str:
    lines = [
        f"I made kiosk issue #{number}.",
        url,
        f"Kind: {request.kind}. Depth: {request.depth}.",
    ]
    if missing_labels:
        lines.append(
            f"GitHub did not add the labels {', '.join(missing_labels)}. "
            "Add them on GitHub. The queue finds requests by these labels."
        )
    lines.append(NEXT_STEP)
    return "\n".join(lines)


def _and_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _link_in(word: str) -> str:
    """The https link in one whitespace-separated word, or "".

    The whole word is taken out of the idea, so "(https://…)," leaves no brackets behind.
    """
    match = _URL.search(word)
    link = _trim_url(match.group()) if match else ""
    return link if _split(link)[0] else ""


def _trim_url(url: str) -> str:
    while url:
        last = url[-1]
        unbalanced = last in _URL_CLOSERS and url.count(last) > url.count(_URL_CLOSERS[last])
        if last not in _URL_END_PUNCTUATION and not unbalanced:
            break
        url = url[:-1]
    return url


def _split(url: str) -> tuple[str, str]:
    """``(host, path)`` of a URL, or two empty strings when it does not parse."""
    try:
        parts = urlsplit(url)
        return parts.hostname or "", parts.path
    except ValueError:
        return "", ""


def _is_ss_business(link: str) -> bool:
    host, path = _split(link)
    on_ss = any(host == ss or host.endswith("." + ss) for ss in _SS_HOSTS)
    return on_ss and "business" in path.casefold().split("/")
