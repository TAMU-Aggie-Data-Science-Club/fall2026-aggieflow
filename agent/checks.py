"""Checks that run in code after the model answers. No model calls here, and no fixed
replies: the model writes every answer, greetings and "couldn't find it" included (#156).

1. new_facts: a reply with no sources that states a number or link the conversation
   doesn't already have. The graph sends it back to the model to look it up or say it
   couldn't find it (agent/graph.py check).
2. A passage id, or a bare site name like (anex.us) when only one source is
   from that site, cited in place of a link becomes that link.
   Any link in the answer that no tool returned is removed. The site a called tool
   searches (SITES, given to the model when a lookup finds nothing) is allowed too.
3. A "Sources:" list is added, unless the answer cites nothing and declines or asks a
   question. Live data says when it was fetched.
"""

import re
from urllib.parse import urlsplit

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

# The model saying it found nothing ("I'm not sure", "I couldn't find..."): no Sources list then.
DECLINED = re.compile(r"not sure|couldn[’']?t find|could not find|don[’']?t know|wasn[’']?t able to find",
                      re.IGNORECASE)


def new_facts(answer: str, earlier: str) -> list[str]:
    """Numbers and links in answer that earlier (the conversation so far: questions,
    answers, tool results) doesn't have. Used when no tool returned a passage: then every
    new number or link is something the model made up, while repeating what was already
    said, or the student's own course number, is fine."""
    seen = set(NUMBER.findall(earlier)) | {_clean(u) for u in URL.findall(earlier)}
    links = [_clean(u) for u in URL.findall(answer)]
    numbers = NUMBER.findall(URL.sub(" ", answer))
    return list(dict.fromkeys(f for f in links + numbers if f not in seen))


def _clean(url: str) -> str:
    return url.rstrip(".,;:")


def finalize(answer: str, sources: list[Passage], called: list[str] = ()) -> tuple[str, list[Passage]]:
    """Return (final answer text, passages it cites). called is the tools the agent
    called this turn, in order."""
    by_url: dict[str, Passage] = {}
    for p in sources:
        by_url.setdefault(p["source_url"], p)

    cited: list[str] = []
    sites = {SITES[name][1] for name in called if name in SITES}

    def keep_or_drop(match: re.Match) -> str:
        url = _clean(match.group(0))
        if url in by_url:
            if url not in cited:
                cited.append(url)
            return match.group(0)
        if url in sites:  # where to look, from a lookup that found nothing: kept, not a source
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

    # Nothing to list: no sources, or the answer cites none and says it found nothing, or asks
    # a clarifying question ("Which Professor Kim?") or chats ("Anything else?").
    if not sources or not cited and (DECLINED.search(text) or text.endswith("?")):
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
