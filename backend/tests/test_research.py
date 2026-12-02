"""Company research with a fake search engine and a fake model. Costs nothing."""

import json
from datetime import datetime, timedelta, timezone

from langchain_core.messages import AIMessage

from app.research.brief import NO_RESEARCH, build_brief, format_brief
from app.research.cache import BriefCache
from app.research.search import MAX_SEARCHES, SearchFailed, SearchResult

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
RECENT = (NOW - timedelta(days=20)).isoformat()
OLD = (NOW - timedelta(days=400)).isoformat()


class FakeSearcher:
    def __init__(self, results=None, fail=False):
        self.results = results if results is not None else default_results()
        self.fail = fail
        self.calls = []

    def search(self, query, *, news=False):
        self.calls.append(query)
        if self.fail:
            raise SearchFailed("service down")
        return [SearchResult(**r) for r in self.results]


def default_results():
    return [
        {"title": "Acme overview", "url": "https://acme.example/about", "content": "Acme makes payment APIs."},
        {"title": "Acme products", "url": "https://acme.example/products", "content": "Acme Pay and Acme Payouts."},
        {"title": "Acme raises funds", "url": "https://news.example/acme", "content": "Acme raised money.",
         "published_date": RECENT},
    ]


class FakeChat:
    """Returns scripted replies in order and counts calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0
        self.last_used = None

    def invoke(self, messages):
        self.calls += 1
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


COMPANY_REPLY = {"results_about": "Acme", "facts": [
    {"section": "what_it_does", "text": "Acme makes payment APIs.", "source_url": "https://acme.example/about"},
    {"section": "products", "text": "Acme Pay and Acme Payouts.", "source_url": "https://acme.example/products"},
    {"section": "recent_news", "text": "Acme raised money.", "source_url": "https://news.example/acme"},
]}
ROLE_REPLY = {"results_about": "Acme", "facts": [
    {"section": "role_relevant", "text": "Acme is building payouts.", "source_url": "https://acme.example/products"},
]}


def run(tmp_path, searcher, chat, **kw):
    return build_brief("Acme", "Product Manager", searcher=searcher, chat_factory=lambda: chat,
                       cache=BriefCache(tmp_path), now=kw.pop("now", NOW), **kw)


def test_happy_path_every_fact_has_a_real_source(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert brief.company_part.status == "ok" and brief.role_part.status == "ok"
    assert len(brief.facts) == 4
    assert all(f.source_url.startswith("https://") for f in brief.facts)
    text = format_brief(brief)
    assert "Results are about: Acme" in text and "[1] https://acme.example/about" in text


def test_never_more_than_five_searches(tmp_path):
    searcher = FakeSearcher(results=[])  # thin results trigger the spare search
    brief = run(tmp_path, searcher, FakeChat(COMPANY_REPLY))
    assert len(searcher.calls) <= MAX_SEARCHES
    assert brief.searches_used == len(searcher.calls) == 5


def test_unknown_company_says_no_research(tmp_path):
    chat = FakeChat()
    brief = run(tmp_path, FakeSearcher(results=[]), chat)
    assert brief.no_research
    assert NO_RESEARCH in format_brief(brief)
    assert chat.calls == 0  # nothing to summarise, so no model call


def test_results_about_a_different_company(tmp_path):
    wrong = {"results_about": "Acme Hardware Ltd", "facts": []}
    brief = run(tmp_path, FakeSearcher(), FakeChat(wrong, {"facts": []}))
    assert brief.no_research
    text = format_brief(brief)
    assert "Results are about: Acme Hardware Ltd" in text
    assert NO_RESEARCH in text


def test_mismatch_is_flagged(tmp_path):
    other = {**COMPANY_REPLY, "results_about": "Zenith Corp"}
    text = format_brief(run(tmp_path, FakeSearcher(), FakeChat(other, ROLE_REPLY)))
    assert "check this is the company you meant" in text


def test_tavily_failure_gives_no_research_and_is_not_cached(tmp_path):
    chat = FakeChat(COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(fail=True), chat)
    assert brief.no_research
    assert "Search failed" in brief.company_part.note
    assert chat.calls == 0
    # next run must search again, not reuse the failure
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert len(searcher.calls) > 0


def test_cache_hit_does_not_call_tavily_or_the_model(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher, chat = FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, searcher, chat, now=NOW + timedelta(days=6))
    assert searcher.calls == [] and chat.calls == 0
    assert brief.company_part.from_cache and brief.role_part.from_cache
    assert len(brief.facts) == 4


def test_new_role_reuses_company_facts_but_searches_role(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    brief = build_brief("Acme", "Program Manager", searcher=searcher,
                        chat_factory=lambda: FakeChat(ROLE_REPLY), cache=BriefCache(tmp_path), now=NOW)
    assert brief.company_part.from_cache and not brief.role_part.from_cache
    assert len(searcher.calls) == 1


def test_cache_expires_after_seven_days(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY), now=NOW + timedelta(days=8))
    assert len(searcher.calls) > 0


def test_company_name_is_normalised_for_the_cache(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    build_brief("  acme ", "product manager", searcher=searcher, chat_factory=lambda: FakeChat(),
                cache=BriefCache(tmp_path), now=NOW)
    assert searcher.calls == []


def test_refresh_skips_the_cache(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY), refresh=True)
    assert len(searcher.calls) > 0


def test_made_up_source_urls_are_dropped(tmp_path):
    invented = {"results_about": "Acme", "facts": [
        *COMPANY_REPLY["facts"],
        {"section": "products", "text": "Acme sells rockets.", "source_url": "https://made-up.example/rockets"},
    ]}
    brief = run(tmp_path, FakeSearcher(), FakeChat(invented, ROLE_REPLY))
    assert all("made-up" not in f.source_url for f in brief.facts)
    assert "Dropped 1 fact" in brief.company_part.note


def test_old_news_is_filtered_out(tmp_path):
    results = default_results()
    results[2]["published_date"] = OLD
    seen = []

    class Spy(FakeChat):
        def invoke(self, messages):
            seen.append(messages[-1].content)
            return super().invoke(messages)

    run(tmp_path, FakeSearcher(results=results), Spy(COMPANY_REPLY, ROLE_REPLY))
    company_prompt = seen[0]
    assert "Found by: recent_news" not in company_prompt


def test_bad_json_retries_once_then_succeeds(tmp_path):
    chat = FakeChat("sorry, here you go", COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(), chat)
    assert brief.company_part.status == "ok"
    assert chat.calls == 3


def test_bad_json_twice_falls_back_to_search_titles_and_is_not_cached(tmp_path):
    chat = FakeChat("not json", "still not json", ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(), chat)
    assert brief.company_part.status == "unsummarised"
    assert {f.text for f in brief.company_part.facts} >= {"Acme overview", "Acme products"}
    assert BriefCache(tmp_path).get("company", "Acme", now=NOW) is None
    assert BriefCache(tmp_path).get("role", "Acme", role="Product Manager", now=NOW) is not None


def test_model_outage_falls_back_without_crashing(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(RuntimeError("all providers busy")))
    assert brief.company_part.status == "unsummarised"
    assert brief.role_part.status == "unsummarised"


def test_broken_cache_file_is_a_miss(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    (tmp_path / "company" / "acme.json").write_text("{broken", encoding="utf-8")
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert len(searcher.calls) == 3  # company searches only, the role part was still cached
