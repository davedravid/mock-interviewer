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

ABOUT = "https://acme.com/about"
PRODUCTS = "https://acme.com/products"
BLOG = "https://blog.acme.com/launch"
REUTERS = "https://www.reuters.com/tech/acme-funding"
YOUTUBE = "https://www.youtube.com/watch?v=acme"
OLD_NEWS = "https://www.reuters.com/tech/acme-2025"
PROFILE = "https://profiles.example/acme"
PROFILE_2 = "https://blog.profiles.example/acme-team"
PREP = "https://prep.example/acme"
WIKI_CLONE = "https://wikiclone.example/acme"
LOOK_ALIKE = "https://acme.org.in"

GENERAL = [
    {"title": "About Acme", "url": ABOUT, "content": "Acme makes payment APIs."},
    {"title": "Acme products", "url": PRODUCTS, "content": "Acme Pay and Acme Payouts."},
    {"title": "Acme company profile", "url": PROFILE, "content": "Acme has 500 employees."},
    {"title": "Acme team page", "url": PROFILE_2, "content": "Acme has 500 employees."},
    {"title": "Acme interview guide", "url": PREP, "content": "Acme has 500 employees."},
    {"title": "Acme wiki", "url": WIKI_CLONE, "content": "Acme has 500 employees."},
    {"title": "Acme", "url": LOOK_ALIKE, "content": "Acme payments."},
]
NEWS = [
    {"title": "Acme raises funds", "url": REUTERS, "content": "Acme raised $50 million.", "published_date": RECENT},
    {"title": "Acme IPO talk", "url": YOUTUBE, "content": "Acme IPO soon.", "published_date": RECENT},
    {"title": "Acme old news", "url": OLD_NEWS, "content": "Old story.", "published_date": OLD},
]
OFFICIAL = [{"title": "Acme launches Payouts", "url": BLOG, "content": "Acme launched Payouts."}]


class FakeSearcher:
    """Returns different results for general, news and official-site searches."""

    def __init__(self, general=None, news=None, official=None, fail=False):
        self.general = GENERAL if general is None else general
        self.news = NEWS if news is None else news
        self.official = OFFICIAL if official is None else official
        self.fail = fail
        self.calls = []

    def search(self, query, *, news=False, include_domains=None):
        self.calls.append({"query": query, "news": news, "include_domains": include_domains})
        if self.fail:
            raise SearchFailed("service down")
        rows = self.official if include_domains else self.news if news else self.general
        return [SearchResult(**r) for r in rows]


class FakeChat:
    """Returns scripted replies in order and counts calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0
        self.prompts = []
        self.last_used = None

    def invoke(self, messages):
        self.calls += 1
        self.prompts.append(messages[-1].content)
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)] if self.replies else {"facts": []}
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


def fact(section, text, *urls):
    return {"section": section, "text": text, "source_urls": list(urls)}


COMPANY_REPLY = {"results_about": "Acme", "facts": [
    fact("what_it_does", "Acme makes payment APIs.", ABOUT),
    fact("products", "Acme Pay and Acme Payouts.", PRODUCTS),
    fact("recent_news", "Acme raised $50 million.", REUTERS),
]}
ROLE_REPLY = {"results_about": "Acme", "facts": [fact("role_relevant", "Acme is building payouts.", PRODUCTS)]}


def with_facts(*extra):
    return {"results_about": "Acme", "facts": [*COMPANY_REPLY["facts"], *extra]}


def run(tmp_path, searcher, chat, company="Acme", role="Product Manager", **kw):
    return build_brief(company, role, searcher=searcher, chat_factory=lambda: chat,
                       cache=BriefCache(tmp_path), now=kw.pop("now", NOW), **kw)


def by_text(brief):
    return {f.text: f for f in brief.facts}


# --- the happy path and the search plan --------------------------------------


def test_happy_path_labels_and_output(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    facts = by_text(brief)
    assert facts["Acme makes payment APIs."].source_label == "official"
    assert facts["Acme raised $50 million."].source_label == "reputable"
    assert brief.company_part.official_site == "acme.com"
    text = format_brief(brief)
    assert "Official site: acme.com" in text
    assert "Acme makes payment APIs. [1, official]" in text
    assert "Acme raised $50 million. [3, reputable]" in text


def test_official_site_search_is_used_within_the_cap(tmp_path):
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    restricted = [c for c in searcher.calls if c["include_domains"]]
    assert restricted and restricted[0]["include_domains"] == ["acme.com"]
    assert not any(c["query"].startswith('"Acme"') for c in searcher.calls)  # no spare search
    assert len(searcher.calls) == MAX_SEARCHES


def test_not_sure_about_the_site_uses_the_spare_search_instead(tmp_path):
    searcher = FakeSearcher(general=[{"title": "Acme", "url": LOOK_ALIKE, "content": "Acme."}])
    brief = run(tmp_path, searcher, FakeChat({"results_about": "Acme", "facts": []}, {"facts": []}))
    assert not any(c["include_domains"] for c in searcher.calls)
    assert any(c["query"] == '"Acme" company' for c in searcher.calls)
    assert len(searcher.calls) <= MAX_SEARCHES
    assert "Official site: not sure (candidates: acme.org.in)" in format_brief(brief)


def test_never_more_than_five_searches(tmp_path):
    searcher = FakeSearcher(general=[], news=[], official=[])
    run(tmp_path, searcher, FakeChat())
    assert len(searcher.calls) == MAX_SEARCHES


def test_site_missed_by_first_search_is_found_later_for_labels(tmp_path):
    general = [{"title": "Acme profile", "url": PROFILE, "content": "Acme makes payment APIs."}]
    products = general + [{"title": "About Acme", "url": ABOUT, "content": "Acme makes payment APIs."}]

    class LateSite(FakeSearcher):
        def search(self, query, *, news=False, include_domains=None):
            self.general = products if "products" in query else general
            return super().search(query, news=news, include_domains=include_domains)

    searcher = LateSite()
    reply = {"results_about": "Acme", "facts": [fact("what_it_does", "Acme makes payment APIs.", ABOUT)]}
    brief = run(tmp_path, searcher, FakeChat(reply, ROLE_REPLY))
    assert searcher.calls[1]["include_domains"] is None  # was not sure after search 1
    assert any(c["include_domains"] == ["acme.com"] for c in searcher.calls)  # searched once found
    assert brief.company_part.official_site == "acme.com"
    assert by_text(brief)["Acme makes payment APIs."].source_label == "official"


def test_site_found_only_in_the_role_search(tmp_path):
    careers = "https://acme.com/careers/pm"

    class RoleOnly(FakeSearcher):
        def search(self, query, *, news=False, include_domains=None):
            self.general = ([{"title": "Acme PM job", "url": careers, "content": "PM job"}]
                            if "hiring" in query else [{"title": "Acme", "url": PROFILE, "content": "x"}])
            return super().search(query, news=news, include_domains=include_domains)

    role_reply = {"results_about": "Acme", "facts": [fact("role_relevant", "Acme hires PMs for payouts.", careers)]}
    brief = run(tmp_path, RoleOnly(), FakeChat({"results_about": "Acme", "facts": []}, role_reply))
    assert by_text(brief)["Acme hires PMs for payouts."].source_label == "official"
    assert "Official site: acme.com" in format_brief(brief)


def test_site_found_in_role_search_gets_the_official_search(tmp_path):
    careers = "https://acme.com/careers/pm"

    class RoleOnly(FakeSearcher):
        def search(self, query, *, news=False, include_domains=None):
            self.general = ([{"title": "Acme PM job", "url": careers, "content": "PM job"}]
                            if "hiring" in query else [{"title": "Acme", "url": PROFILE, "content": "x"}])
            return super().search(query, news=news, include_domains=include_domains)

    searcher = RoleOnly()
    reply = {"results_about": "Acme", "facts": [fact("what_it_does", "Acme launched Payouts.", BLOG)]}
    brief = run(tmp_path, searcher, FakeChat(reply, ROLE_REPLY))
    assert len(searcher.calls) == MAX_SEARCHES
    assert searcher.calls[-1]["include_domains"] == ["acme.com"]  # the held slot, used last
    assert not any(c["query"] == '"Acme" company' for c in searcher.calls)
    assert by_text(brief)["Acme launched Payouts."].source_label == "official"


def test_site_found_after_company_searches_uses_the_held_slot_before_role(tmp_path):
    general = [{"title": "Acme profile", "url": PROFILE, "content": "x"}]
    products = general + [{"title": "About Acme", "url": ABOUT, "content": "Acme makes payment APIs."}]

    class LateSite(FakeSearcher):
        def search(self, query, *, news=False, include_domains=None):
            self.general = products if "products" in query else general
            return super().search(query, news=news, include_domains=include_domains)

    searcher = LateSite()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    queries = [c["query"] for c in searcher.calls]
    assert searcher.calls[3]["include_domains"] == ["acme.com"]
    assert "hiring" in queries[4]


def test_no_site_anywhere_spends_the_held_slot_on_a_broad_search(tmp_path):
    searcher = FakeSearcher(general=[{"title": "Acme", "url": PROFILE, "content": "x"}])
    run(tmp_path, searcher, FakeChat({"results_about": "Acme", "facts": []}, {"facts": []}))
    assert searcher.calls[-1]["query"] == '"Acme" company'
    assert len(searcher.calls) == MAX_SEARCHES


def test_http_and_https_copies_are_one_source(tmp_path):
    general = GENERAL + [{"title": "About Acme", "url": "http://acme.com/about/", "content": "dup"}]
    brief = run(tmp_path, FakeSearcher(general=general), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert "http://acme.com/about" not in format_brief(brief)


# --- trust rules ------------------------------------------------------------


def test_look_alike_domain_is_unverified(tmp_path):
    reply = with_facts(fact("products", "Acme offers payment links.", LOOK_ALIKE))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme offers payment links."].source_label == "unverified"


def test_stat_from_one_unverified_site_is_dropped(tmp_path):
    reply = with_facts(fact("what_it_does", "Acme has 500 employees.", PROFILE))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert "Acme has 500 employees." not in by_text(brief)
    assert "Dropped 1 statistic(s) from a single unverified source." in brief.company_part.note


def test_stat_from_three_unverified_sites_is_kept_as_corroborated(tmp_path):
    reply = with_facts(fact("what_it_does", "Acme has 500 employees.", PROFILE, PREP, WIKI_CLONE))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    f = by_text(brief)["Acme has 500 employees."]
    assert f.source_label == "corroborated"
    assert "Acme has 500 employees. [2, 3, 4: corroborated]" in format_brief(brief)


def test_two_pages_on_one_site_do_not_corroborate(tmp_path):
    reply = with_facts(fact("what_it_does", "Acme has 500 employees.", PROFILE, PROFILE_2))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert "Acme has 500 employees." not in by_text(brief)


def test_stat_from_reputable_source_is_kept(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert "Acme raised $50 million." in by_text(brief)


def test_plain_year_is_not_a_statistic(tmp_path):
    reply = with_facts(fact("what_it_does", "Acme was founded in 2014.", PROFILE))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme was founded in 2014."].source_label == "unverified"


def test_news_from_youtube_is_dropped(tmp_path):
    reply = with_facts(fact("recent_news", "Acme plans an IPO.", YOUTUBE))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert "Acme plans an IPO." not in by_text(brief)
    assert "Dropped 1 news item(s) from a single unverified source." in brief.company_part.note


def test_news_reported_by_several_sites_is_kept(tmp_path):
    news = NEWS + [{"title": "Acme IPO", "url": "https://othernews.example/acme", "content": "IPO",
                    "published_date": RECENT}]
    reply = with_facts(fact("recent_news", "Acme plans an IPO.", YOUTUBE, "https://othernews.example/acme"))
    brief = run(tmp_path, FakeSearcher(news=news), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme plans an IPO."].source_label == "corroborated"


def test_role_facts_use_the_same_official_site(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert by_text(brief)["Acme is building payouts."].source_label == "official"


def test_made_up_source_urls_are_dropped(tmp_path):
    reply = with_facts(fact("products", "Acme sells rockets.", "https://made-up.example/rockets"))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert "Acme sells rockets." not in by_text(brief)
    assert "Dropped 1 fact(s) whose source was not in the search results." in brief.company_part.note


def test_made_up_url_is_removed_but_real_ones_stay(tmp_path):
    reply = with_facts(fact("products", "Acme Payouts exists.", PRODUCTS, "https://made-up.example/x"))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme Payouts exists."].source_urls == [PRODUCTS]


def test_unknown_section_is_moved_not_dropped(tmp_path):
    reply = with_facts(fact("official", "Acme launched Payouts.", BLOG))
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme launched Payouts."].section == "what_it_does"
    assert "Dropped" not in brief.company_part.note


def test_official_results_use_a_real_section_name(tmp_path):
    chat = FakeChat(COMPANY_REPLY, ROLE_REPLY)
    run(tmp_path, FakeSearcher(), chat)
    assert "| official\n" not in chat.prompts[0]


def test_single_source_url_field_is_accepted(tmp_path):
    reply = {"results_about": "Acme", "facts": [
        {"section": "what_it_does", "text": "Acme makes payment APIs.", "source_url": ABOUT}]}
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert by_text(brief)["Acme makes payment APIs."].source_urls == [ABOUT]


def test_old_news_is_filtered_out(tmp_path):
    chat = FakeChat(COMPANY_REPLY, ROLE_REPLY)
    run(tmp_path, FakeSearcher(), chat)
    assert OLD_NEWS not in chat.prompts[0]
    assert REUTERS in chat.prompts[0]


def test_model_sees_source_types(tmp_path):
    chat = FakeChat(COMPANY_REPLY, ROLE_REPLY)
    run(tmp_path, FakeSearcher(), chat)
    assert "] official | what_it_does" in chat.prompts[0]
    assert "] reputable | recent_news" in chat.prompts[0]


# --- no research --------------------------------------------------------------


def test_unknown_company_says_no_research(tmp_path):
    chat = FakeChat()
    brief = run(tmp_path, FakeSearcher(general=[], news=[], official=[]), chat)
    assert brief.no_research
    assert NO_RESEARCH in format_brief(brief)
    assert chat.calls == 0  # nothing to summarise, so no model call


def test_results_about_a_different_company(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat({"results_about": "Acme Hardware Ltd", "facts": []},
                                                   {"facts": []}))
    assert brief.no_research
    text = format_brief(brief)
    assert "Results are about: Acme Hardware Ltd" in text and NO_RESEARCH in text


def test_wrong_company_drops_facts_and_asks(tmp_path):
    other = {**COMPANY_REPLY, "results_about": "Zenith Corp"}
    brief = run(tmp_path, FakeSearcher(), FakeChat(other, ROLE_REPLY))
    assert brief.company_part.status == "wrong_company"
    assert brief.company_part.facts == []
    assert "No research found for Acme. Results were about Zenith Corp. Did you mean that?" in format_brief(brief)


def test_wrong_company_is_not_cached(tmp_path):
    other = {**COMPANY_REPLY, "results_about": "Zenith Corp"}
    run(tmp_path, FakeSearcher(), FakeChat(other, ROLE_REPLY))
    searcher = FakeSearcher()
    brief = run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert not brief.company_part.from_cache
    assert "Acme makes payment APIs." in by_text(brief)


def test_results_about_many_companies_get_a_plain_message(tmp_path):
    reply = {"results_about": "unclear", "facts": []}
    text = format_brief(run(tmp_path, FakeSearcher(), FakeChat(reply, {"facts": []})))
    assert "The results were about several unrelated companies, so nothing was kept." in text
    assert "Did you mean" not in text


def test_spelling_variant_is_not_a_wrong_company(tmp_path):
    reply = {**COMPANY_REPLY, "results_about": "Acme Inc."}
    brief = run(tmp_path, FakeSearcher(), FakeChat(reply, ROLE_REPLY))
    assert brief.company_part.status == "ok"


# --- official site set by hand ------------------------------------------------


def test_manual_official_site_wins(tmp_path):
    searcher = FakeSearcher()
    brief = run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY), official_site="https://www.acme.org.in/")
    assert brief.company_part.official_site == "acme.org.in"
    assert "Official site: acme.org.in (set by you)" in format_brief(brief)
    assert any(c["include_domains"] == ["acme.org.in"] for c in searcher.calls)


def test_different_manual_site_skips_the_cache(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    brief = run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY), official_site="acme.org.in")
    assert not brief.company_part.from_cache


# --- keeping the prompt small -------------------------------------------------


def test_prompt_is_trimmed_and_keeps_official_results():
    from app.research.brief import PROMPT_TOKEN_BUDGET, _estimate, _format_results, _prompt_results
    rows = [SearchResult(title=f"Page {i}", url=f"https://site{i}.example/p", content=f"story {i} " + "x" * 400)
            for i in range(30)]
    rows.insert(20, SearchResult(title="About Acme", url=ABOUT, content="Acme makes payment APIs."))
    kept = _prompt_results(rows, "acme.com", "system text")
    assert len(kept) <= 15
    assert _estimate("system text" + _format_results(kept, "acme.com")) <= PROMPT_TOKEN_BUDGET
    assert any(r.url == ABOUT for r in kept)


def test_same_text_on_one_site_is_sent_once():
    from app.research.brief import _prompt_results
    rows = [SearchResult(title="a", url="https://x.example/1", content="Same words here."),
            SearchResult(title="b", url="https://x.example/2", content="Same words here.")]
    assert len(_prompt_results(rows, None, "")) == 1


# --- retries ------------------------------------------------------------------


def test_cut_off_reply_is_not_sent_back_on_retry(tmp_path):
    cut = AIMessage('{"results_about": "Acme", "facts": [{"text": "CUT-OFF-MARKER',
                    response_metadata={"finish_reason": "length"})

    class CutOnce(FakeChat):
        def invoke(self, messages):
            self.messages = getattr(self, "messages", []) + [messages]
            if len(self.messages) == 1:
                return cut
            return super().invoke(messages)

    chat = CutOnce(COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(), chat)
    retry = chat.messages[1]
    assert all("CUT-OFF-MARKER" not in str(m.content) for m in retry)
    assert "shorter" in retry[-1].content.lower() or "cut off" in retry[-1].content.lower()
    assert "Acme makes payment APIs." in by_text(brief)


def test_failure_reasons_are_listed_per_provider(tmp_path):
    from app.models import AllProvidersFailed
    err = AllProvidersFailed("planner", ["groq:openai/gpt-oss-120b: tokens-per-minute limit",
                                         "ollama:llama3.2: could not connect"])
    brief = run(tmp_path, FakeSearcher(), FakeChat(err, err))
    note = brief.company_part.note
    assert "tokens-per-minute limit" in note and "could not connect" in note


def test_tavily_failure_gives_no_research_and_is_not_cached(tmp_path):
    chat = FakeChat(COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(fail=True), chat)
    assert brief.no_research and "Search failed" in brief.company_part.note
    assert chat.calls == 0
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert len(searcher.calls) > 0  # the failure was not cached


# --- cache ------------------------------------------------------------------


def test_cache_hit_does_not_call_tavily_or_the_model(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher, chat = FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, searcher, chat, now=NOW + timedelta(days=6))
    assert searcher.calls == [] and chat.calls == 0
    assert brief.company_part.from_cache and brief.role_part.from_cache
    assert by_text(brief)["Acme makes payment APIs."].source_label == "official"  # labels survive the cache


def test_old_format_cache_is_ignored(tmp_path):
    old = {"cached_at": NOW.isoformat(), "data": {"status": "ok", "facts": [
        {"section": "products", "text": "Old fact.", "source_url": PRODUCTS}]}}
    (tmp_path / "company").mkdir()
    (tmp_path / "company" / "acme.json").write_text(json.dumps(old), encoding="utf-8")
    searcher = FakeSearcher()
    brief = run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert not brief.company_part.from_cache
    assert len(searcher.calls) == MAX_SEARCHES
    assert "Old fact." not in by_text(brief)


def test_new_role_reuses_company_facts_but_searches_role(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    brief = run(tmp_path, searcher, FakeChat(ROLE_REPLY), role="Program Manager")
    assert brief.company_part.from_cache and not brief.role_part.from_cache
    assert len(searcher.calls) == 1
    assert by_text(brief)["Acme is building payouts."].source_label == "official"


def test_cache_expires_after_seven_days(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY), now=NOW + timedelta(days=8))
    assert len(searcher.calls) > 0


def test_company_name_is_normalised_for_the_cache(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(), company="  acme ", role="product manager")
    assert searcher.calls == []


def test_refresh_skips_the_cache(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY), refresh=True)
    assert len(searcher.calls) > 0


def test_broken_cache_file_is_a_miss(tmp_path):
    run(tmp_path, FakeSearcher(), FakeChat(COMPANY_REPLY, ROLE_REPLY))
    (tmp_path / "company" / "acme.json").write_text("{broken", encoding="utf-8")
    searcher = FakeSearcher()
    run(tmp_path, searcher, FakeChat(COMPANY_REPLY, ROLE_REPLY))
    assert len(searcher.calls) == 4  # company searches only, the role part was still cached


# --- model problems ---------------------------------------------------------


def test_bad_json_retries_once_then_succeeds(tmp_path):
    chat = FakeChat("sorry, here you go", COMPANY_REPLY, ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(), chat)
    assert brief.company_part.status == "ok"
    assert chat.calls == 3


def test_bad_json_twice_falls_back_with_the_same_rules_and_is_not_cached(tmp_path):
    chat = FakeChat("not json", "still not json", ROLE_REPLY)
    brief = run(tmp_path, FakeSearcher(), chat)
    part = brief.company_part
    assert part.status == "unsummarised"
    titles = {f.text: f for f in part.facts}
    assert titles["About Acme"].source_label == "official"
    assert "Acme IPO talk" not in titles  # YouTube news still dropped in the fallback
    assert BriefCache(tmp_path).get("company", "Acme", now=NOW) is None
    assert BriefCache(tmp_path).get("role", "Acme", role="Product Manager", now=NOW) is not None


def test_model_outage_falls_back_without_crashing(tmp_path):
    brief = run(tmp_path, FakeSearcher(), FakeChat(RuntimeError("all providers busy")))
    assert brief.company_part.status == "unsummarised"
    assert brief.role_part.status == "unsummarised"
