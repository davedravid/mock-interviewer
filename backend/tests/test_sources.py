"""Source labels, statistics and official site detection. Pure code, no network."""

import pytest

from app.research.sources import (
    detect_official_site,
    fact_label,
    has_statistic,
    reputable_domains,
    site_of,
    url_label,
)

REPUTABLE = {"reuters.com", "economictimes.indiatimes.com", "en.wikipedia.org"}


@pytest.mark.parametrize("url,expected", [
    ("https://razorpay.com/sg/about", "official"),
    ("https://blog.razorpay.com/post", "official"),
    ("https://www.razorpay.com/", "official"),
    ("https://www.reuters.com/tech/razorpay", "reputable"),
    ("https://economictimes.indiatimes.com/tech/x", "reputable"),
    ("https://en.wikipedia.org/wiki/Razorpay", "reputable"),
    ("https://timesofindia.indiatimes.com/x", "unverified"),  # same parent site, not on the list
    ("https://razorpay.org.in", "unverified"),  # look-alike domain
    ("https://notrazorpay.com/about", "unverified"),
    ("https://www.youtube.com/watch?v=abc", "unverified"),
    ("https://nextsprints.com/guide/razorpay", "unverified"),
])
def test_url_labels(url, expected):
    assert url_label(url, "razorpay.com", REPUTABLE) == expected


def test_no_official_site_means_nothing_is_official():
    assert url_label("https://razorpay.com/about", None, REPUTABLE) == "unverified"


def test_corroborated_needs_two_different_sites():
    urls = ["https://a.example/x", "https://b.example/y", "https://c.example/z"]
    assert fact_label(urls, None, REPUTABLE) == "corroborated"


def test_two_pages_on_one_site_are_not_corroboration():
    urls = ["https://profiles.example/a", "https://blog.profiles.example/b"]
    assert fact_label(urls, None, REPUTABLE) == "unverified"


def test_best_label_wins():
    urls = ["https://a.example/x", "https://www.reuters.com/y"]
    assert fact_label(urls, None, REPUTABLE) == "reputable"
    assert fact_label(urls + ["https://razorpay.com/about"], "razorpay.com", REPUTABLE) == "official"


@pytest.mark.parametrize("url,site", [
    ("https://blog.razorpay.com/x", "razorpay.com"),
    ("https://www.razorpay.org.in/", "razorpay.org.in"),
    ("https://shop.acme.co.uk/a", "acme.co.uk"),
])
def test_site_of_ignores_subdomains(url, site):
    assert site_of(url) == site


@pytest.mark.parametrize("text,is_stat", [
    ("PM hiring grew 40% YoY.", True),
    ("It has 92 percent retention.", True),
    ("Valued at $33B in talks.", True),
    ("Raised 500 crore.", True),
    ("Revenue doubled last year.", True),
    ("It serves 8 million businesses.", True),
    ("It has 3 products.", True),
    ("Razorpay was founded in 2014.", False),
    ("Acme offers payment links and payouts.", False),
])
def test_statistics(text, is_stat):
    assert has_statistic(text) is is_stat


def test_allowlist_file_has_the_requested_outlets():
    domains = reputable_domains()
    for d in ("reuters.com", "livemint.com", "cbinsights.com", "en.wikipedia.org", "ft.com", "sifted.eu",
              "dealroom.co", "pitchbook.com", "theinformation.com", "theverge.com", "wsj.com"):
        assert d in domains


# --- official site -----------------------------------------------------------


def test_official_site_found_from_about_page_and_look_alike_ignored():
    site = detect_official_site("Razorpay", [
        ("https://zpage.in/startups/razorpay", "Razorpay profile"),
        ("https://razorpay.com/sg/about", "About Razorpay"),
        ("https://razorpay.org.in", "Razorpay"),
    ])
    assert site.domain == "razorpay.com"
    assert site.note == "razorpay.com"


def test_company_suffix_words_are_ignored():
    site = detect_official_site("Razorpay Software Pvt Ltd", [("https://razorpay.com/about", "About")])
    assert site.domain == "razorpay.com"


def test_only_a_look_alike_means_not_sure():
    site = detect_official_site("Razorpay", [("https://razorpay.org.in", "Razorpay")])
    assert site.domain is None
    assert "not sure" in site.note and "razorpay.org.in" in site.note


def test_two_strong_candidates_means_not_sure():
    site = detect_official_site("Acme", [("https://acme.com/about", "About"), ("https://acme.in/about", "About")])
    assert site.domain is None
    assert "acme.com" in site.note and "acme.in" in site.note


def test_matching_domain_without_an_official_page_is_not_enough():
    site = detect_official_site("Acme", [("https://acme.com/blog/some-post", "A post")])
    assert site.domain is None


def test_no_matching_domain_means_not_sure():
    site = detect_official_site("Acme", [("https://news.example/acme", "Acme news")])
    assert site.domain is None
    assert "no site in the results" in site.note


def test_elevenlabs_style_domain():
    site = detect_official_site("ElevenLabs", [("https://elevenlabs.io/", "ElevenLabs")])
    assert site.domain == "elevenlabs.io"
