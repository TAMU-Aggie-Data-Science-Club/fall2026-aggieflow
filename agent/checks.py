"""Checks that run in code after the model answers. No model calls here, and no fixed
replies: the model writes every answer, greetings and "couldn't find it" included (#156).

1. unsupported / new_facts: a reply with no sources that states a number or link no
   earlier answer or lookup has (the student's claims don't count). agent/graph.py check
   asks the model which facts are new and uses these only when that call fails; it sends
   such a reply back to the model to look it up or say it couldn't find it.
2. A passage id, or a bare site name like (anex.us) when only one source is
   from that site, cited in place of a link becomes that link.
   Any link in the answer that no tool returned is removed. The site a called tool
   searches (SITES, given to the model when a lookup finds nothing) and links already in
   the conversation are allowed too.
3. A "Sources:" list is added, unless the answer cites nothing and opens by declining or
   is just a question. Live data says when it was fetched.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:  # standard library only at run time, so eval/score.py can use declines()
    from agent.state import Passage

# Where to look when a lookup finds nothing: the site each tool searches. The tools node
# tells the model, so it can point the student there in its own words.
SITES = {
    "search_student_rules": ("the Student Rules", "https://student-rules.tamu.edu"),
    "search_registrar": ("the Registrar", "https://registrar.tamu.edu"),
    "search_tech_help": ("Technology Services", "https://it.tamu.edu"),
    "search_degree_plans": ("the catalog", "https://catalog.tamu.edu"),
    "get_course": ("the catalog", "https://catalog.tamu.edu"),
    "search_transportation": ("Transportation Services", "https://transport.tamu.edu"),
    "get_course_grades": ("anex.us", "https://anex.us"),
    "get_professor_grades": ("anex.us", "https://anex.us"),
    "get_professor_ratings": ("RateMyProfessors", "https://www.ratemyprofessors.com"),
    "search_libraries": ("the University Libraries", "https://library.tamu.edu"),
    "get_library_hours": ("the Libraries' hours", "https://library.tamu.edu/about/hours.html"),
    "list_library_equipment": ("the Tech Bar", "https://library.tamu.edu/services/techbar.html"),
}


def tools_called(messages: list) -> list[str]:
    """Names of the tools the agent called this turn, in order."""
    return [c["name"] for m in messages for c in (getattr(m, "tool_calls", None) or [])]


def where_to_look(tool: str) -> str:
    """The note added to a tool's empty or failed result: the site it searches."""
    if tool not in SITES:
        return ""
    label, url = SITES[tool]
    return f"If you can't answer, suggest the student look at {label} ({url})."


# Stops at brackets, quotes and the full-width 【】 some models (gpt-oss) wrap citations in.
URL = re.compile(r"https?://[^\s)\]>\"'【】]+")

BARE_SITE = re.compile(r"\(((?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+)\)", re.IGNORECASE)

NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")

# "1. ..." or "2) ..." at the start of a line: list numbering, not a fact.
LIST_NUMBER = re.compile(r"(?m)^\s*\d+[.)]\s+")

# Number words a made-up count is written with ("You get four Q-drops"). Not "one": it's
# mostly a pronoun ("this one").
NUMBER_WORDS = {"zero": "0", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12"}
NUMBER_WORD = re.compile(r"\b(" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)

# The model saying, in the first person, that it found nothing or can't help ("I'm not
# sure", "I couldn't find...", "I can't write essays"). "If you don't know your password"
# isn't one.
DECLINED = re.compile(
    r"\bI(?:[’']m| am) not sure"
    r"|\bI (?:couldn[’']?t|could not|can[’']?t|cannot|wasn[’']?t able to|was not able to|didn[’']?t)"
    r" (?:find|look|locate|help|do|write|answer|check|access|get)"
    r"|\bI don[’']?t (?:know|have)"
    r"|^(?:sorry,? )?not sure",  # "Not sure." on its own
    re.IGNORECASE)

# "MATH 151". Upper case only, so "get 100" isn't one; the student's words are upper-cased first.
COURSE = re.compile(r"\b([A-Z]{4})[ -]?(\d{3})\b")

SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def declines(answer: str) -> bool:
    """Whether the answer opens by declining: its first two sentences say, in the first
    person, that it's not sure, couldn't find it or can't help. A decline later on ("...
    I'm not sure about summer") hedges an answer instead."""
    return any(DECLINED.search(s) for s in SENTENCE_END.split(answer.strip())[:2])


def asks_only(answer: str) -> bool:
    """Whether the answer is just one question ("Which Professor Kim: Math or Finance?")."""
    text = answer.strip()
    return text.endswith("?") and "\n" not in text and len(SENTENCE_END.split(text)) == 1


def new_facts(answer: str, earlier: str, student: str = "") -> list[str]:
    """Numbers (digits or words like "four") and links in answer that earlier (the text
    that can support it: earlier answers and tool results) doesn't have. Used when no tool
    returned a passage: then every new number or link is something the model made up,
    while repeating an earlier answer is fine. student is what the student said: it
    doesn't support facts ("i get 6 q drops right?"), but its course codes can be repeated.
    List numbering and a rounding of an earlier number (2.81 as 2.8) aren't new."""
    seen = set(NUMBER.findall(earlier)) | {_key(u) for u in URL.findall(earlier)}
    seen_words = {w.lower() for w in NUMBER_WORD.findall(earlier)}
    decimals = [float(n) for n in NUMBER.findall(earlier) if re.fullmatch(r"\d+\.\d+", n)]
    links = [_clean(u) for u in URL.findall(answer) if _key(u) not in seen]
    text = LIST_NUMBER.sub("", URL.sub(" ", answer))
    courses = {m.groups() for m in COURSE.finditer(student.upper())}
    text = COURSE.sub(lambda m: " " if m.groups() in courses else m.group(0), text)
    numbers = [n for n in NUMBER.findall(text) if n not in seen and not _rounds(n, decimals)]
    words = [w for w in NUMBER_WORD.findall(text)
             if w.lower() not in seen_words and NUMBER_WORDS[w.lower()] not in seen]
    return list(dict.fromkeys(links + numbers + words))


def _rounds(number: str, decimals: list[float]) -> bool:
    """Whether number is one of decimals rounded to fewer places (2.8 or 3 for 2.81)."""
    if not re.fullmatch(r"\d+(?:\.\d+)?", number):
        return False
    places = len(number.partition(".")[2])
    return any(abs(round(d, places) - float(number)) < 1e-9 for d in decimals)


def unsupported(answer: str, earlier: str, looked_up: bool, student: str = "") -> list[str]:
    """The code-only stand-in for agent/graph.py's model check (when that call fails): the
    new numbers and links, and, after a lookup that found nothing ("The Aggies won."), an
    answer that doesn't decline."""
    facts = new_facts(answer, earlier, student)
    if looked_up and not facts and not declines(answer):
        facts = ["an answer, though the lookup found nothing"]
    return facts


def _clean(url: str) -> str:
    return url.rstrip(".,;:")


def _key(url: str) -> str:
    """A link to compare by: https://anex.us/ and https://anex.us are the same page."""
    return _clean(url).rstrip("/")


def finalize(answer: str, sources: list[Passage], called: list[str] = (),
             earlier: str = "") -> tuple[str, list[Passage]]:
    """Return (final answer text, passages it cites). called is the tools the agent
    called this turn, in order. earlier is the conversation before this answer: links it
    has (an earlier answer's source) can be repeated."""
    by_url: dict[str, Passage] = {}
    for p in sources:
        by_url.setdefault(p["source_url"], p)
    by_key = {_key(url): url for url in by_url}

    cited: list[str] = []
    allowed = {_key(SITES[name][1]) for name in called if name in SITES}
    allowed |= {_key(u) for u in URL.findall(earlier)}

    def keep_or_drop(match: re.Match) -> str:
        key = _key(match.group(0))
        if key in by_key:
            if by_key[key] not in cited:
                cited.append(by_key[key])
            return match.group(0)
        # where to look, from a lookup that found nothing, or a link the conversation already
        # has: kept, not a source
        if key in allowed:
            return match.group(0)
        return "[link removed: not from a source]"

    # Some models (Gemini Flash Lite) cite a passage's id instead of its link; swap in the link.
    ids = sorted({p["id"] for p in sources if p.get("source_url")}, key=len, reverse=True)
    if ids:
        url_of = {p["id"]: p["source_url"] for p in sources if p.get("source_url")}
        answer = re.sub("|".join(map(re.escape, ids)), lambda m: url_of[m.group(0)], answer)

    # "(anex.us)": a bare site name becomes the link when only one source is from that site.
    hosts: dict[str, set[str]] = {}
    for url in by_url:
        host = urlsplit(url).netloc.lower().removeprefix("www.")
        hosts.setdefault(host, set()).add(url)

    def site_to_link(match: re.Match) -> str:
        urls = hosts.get(match.group(1).lower().removeprefix("www."), set())
        return f"({next(iter(urls))})" if len(urls) == 1 else match.group(0)

    answer = BARE_SITE.sub(site_to_link, answer)

    text = URL.sub(keep_or_drop, answer).strip()

    # Nothing to list: no sources, or the answer cites none and opens by saying it found
    # nothing, or is just a question ("Which Professor Kim?").
    if not sources or not cited and (declines(text) or asks_only(text)):
        return text, []

    # If the model cited nothing, list everything it was given.
    urls = cited or list(by_url)
    lines = []
    for url in urls:
        p = by_url[url]
        line = f"- {p['title']}: {url}"
        if p["id"].endswith(":live"):
            line += f" (as of {p['fetched_at']})"
        lines.append(line)
    return f"{text}\n\nSources:\n" + "\n".join(lines), [by_url[u] for u in urls]
