"""How much to trust a source. All of this is plain code, never the model.

- official: the company's own site (or a subdomain of it)
- reputable: on the allowlist in reputable_sources.txt
- corroborated: the same fact was reported by 2 or more different sites
- unverified: everything else (profile sites, prep sites, videos, look-alikes)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Literal
from urllib.parse import urlparse

Label = Literal["official", "reputable", "corroborated", "unverified"]
TRUSTED: tuple[str, ...] = ("official", "reputable", "corroborated")

ALLOWLIST_FILE = Path(__file__).with_name("reputable_sources.txt")

# Endings made of two parts, so "razorpay.org.in" is read as razorpay + org.in
TWO_PART_SUFFIXES = {
    "co.in", "org.in", "net.in", "gov.in", "ac.in", "firm.in", "gen.in", "ind.in",
    "co.uk", "org.uk", "ac.uk", "com.au", "net.au", "com.sg", "co.jp", "com.br", "co.nz", "co.za",
}
# Endings a company's own site normally uses. Anything else is "not sure".
OFFICIAL_SUFFIXES = {"com", "in", "co.in", "io", "ai", "co"}
# Words dropped from a company name before matching it to a domain.
NAME_FILLER = {
    "inc", "ltd", "limited", "pvt", "private", "llc", "llp", "corp", "corporation", "co", "company",
    "technologies", "technology", "tech", "software", "labs", "solutions", "services", "group", "the",
}
OFFICIAL_PAGE_HINTS = ("about", "company", "who-we-are", "our-story", "home", "careers")


def host_of(url: str) -> str:
    host = (urlparse(url.strip()).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def split_domain(host: str) -> tuple[str, str]:
    """'blog.razorpay.co.in' -> ('razorpay', 'co.in')."""
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_PART_SUFFIXES:
        return parts[-3], ".".join(parts[-2:])
    if len(parts) >= 2:
        return parts[-2], parts[-1]
    return host, ""


def site_of(url: str) -> str:
    """The site a URL belongs to, ignoring subdomains: 'blog.razorpay.com' -> 'razorpay.com'."""
    name, suffix = split_domain(host_of(url))
    return f"{name}.{suffix}" if suffix else name


@lru_cache(maxsize=1)
def reputable_domains() -> frozenset[str]:
    lines = ALLOWLIST_FILE.read_text(encoding="utf-8").splitlines()
    return frozenset(l.strip().lower() for l in lines if l.strip() and not l.strip().startswith("#"))


def _on_list(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def url_label(url: str, official_site: str | None, reputable: Iterable[str] | None = None) -> Label:
    """Label for a single source."""
    host = host_of(url)
    if official_site and (host == official_site or host.endswith("." + official_site)):
        return "official"
    if _on_list(host, reputable if reputable is not None else reputable_domains()):
        return "reputable"
    return "unverified"


def fact_label(urls: list[str], official_site: str | None, reputable: Iterable[str] | None = None) -> Label:
    """Best label across a fact's sources. Two pages on one site count as one source."""
    labels = {url_label(u, official_site, reputable) for u in urls}
    if "official" in labels:
        return "official"
    if "reputable" in labels:
        return "reputable"
    if len({site_of(u) for u in urls}) >= 2:
        return "corroborated"
    return "unverified"


# --- statistics -------------------------------------------------------------

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_STAT_WORDS = re.compile(
    r"%|\bpercent\b|\bper cent\b|\b(?:thousand|million|billion|trillion|lakh|crore|doubled|tripled|quadrupled)\b",
    re.IGNORECASE,
)


def _is_year(token: str) -> bool:
    return len(token) == 4 and token.isdigit() and 1900 <= int(token) <= 2099


def has_statistic(text: str) -> bool:
    """Percentages, growth, money and counts. A plain year like 2014 does not count."""
    if _STAT_WORDS.search(text):
        return True
    return any(not _is_year(n) for n in _NUMBER.findall(text))


# --- finding the official site ---------------------------------------------


def name_key(company: str) -> str:
    words = re.findall(r"[a-z0-9]+", company.lower())
    core = [w for w in words if w not in NAME_FILLER] or words
    return "".join(core)


HOW_TEXT = {
    "about_page": "confirmed by an about page",
    "name_match": "auto-detected",
    "manual": "set by you",
}


@dataclass
class OfficialSite:
    domain: str | None  # set only when we are confident
    candidates: list[str] = field(default_factory=list)
    how: str | None = None  # "about_page", "name_match" or "manual"

    @property
    def note(self) -> str:
        if self.domain:
            return f"{self.domain} ({HOW_TEXT[self.how]})" if self.how in HOW_TEXT else self.domain
        if self.candidates:
            return "not sure (candidates: " + ", ".join(self.candidates) + ")"
        return "not sure (no site in the results matches the company name)"


def clean_domain(value: str) -> str:
    """'https://www.Razorpay.com/about' -> 'razorpay.com'."""
    v = value.strip().lower()
    if "://" not in v:
        v = "https://" + v
    return host_of(v)


def manual_site(domain: str) -> OfficialSite:
    return OfficialSite(domain=clean_domain(domain), how="manual")


def detect_official_site(company: str, urls_and_titles: Iterable[tuple[str, str]]) -> OfficialSite:
    """Pick the company's own site from search results, or admit we are not sure.

    Only domains whose name equals the company name (after tidying) count.
    1. Confirmed: exactly one of them has an about, company, home or careers
       page AND a normal company ending (.com, .in, .co.in, .io, .ai, .co).
    2. Auto-detected: otherwise, exactly one of them has a normal ending at
       all, so razorpay.com wins over the look-alike razorpay.org.in.
    Anything else is "not sure".
    """
    key = name_key(company)
    candidates: dict[str, bool] = {}  # domain -> has an official-looking page
    for url, title in urls_and_titles:
        name, suffix = split_domain(host_of(url))
        if not suffix or name.replace("-", "") != key:
            continue
        domain = f"{name}.{suffix}"
        path = (urlparse(url).path or "/").strip("/").lower()
        looks_official = (
            path == ""
            or any(h in path.split("/") or path.startswith(h) for h in OFFICIAL_PAGE_HINTS)
            or "official" in (title or "").lower()
        )
        candidates[domain] = candidates.get(domain, False) or looks_official

    normal = [d for d in candidates if split_domain(d)[1] in OFFICIAL_SUFFIXES]
    strong = [d for d in normal if candidates[d]]
    if len(strong) == 1:
        return OfficialSite(domain=strong[0], candidates=sorted(candidates), how="about_page")
    if not strong and len(normal) == 1:
        return OfficialSite(domain=normal[0], candidates=sorted(candidates), how="name_match")
    return OfficialSite(domain=None, candidates=sorted(candidates))


def same_company(found: str | None, asked: str) -> bool:
    """Is 'found' (what the results were about) the company that was asked for?

    Ignores spaces, punctuation and words like Ltd, so 'Eleven Labs' matches
    'ElevenLabs' and 'Razorpay Software Pvt Ltd' matches 'Razorpay'.
    """
    if not found:
        return True
    a, b = name_key(found), name_key(asked)
    return bool(a) and bool(b) and (a in b or b in a)
