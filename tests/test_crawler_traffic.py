from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from website_analytics import crawler_traffic
from website_analytics.crawler_traffic import (
    CrawlerRule,
    crawler_shares,
    fingerprint_days,
    landing_shares,
    load_crawler_rule,
    load_fingerprint_days,
    monthly_summary,
    save_fingerprint_days,
)

RULE = CrawlerRule("t", window_days=7, min_sessions=30, max_engaged_rate=0.05)
BOT = ("Direct", "Singapore", "Singapore", "1280x1200", "Chrome", "Windows")
HUMAN = ("Organic Search", "Germany", "Berlin", "1920x1080", "Chrome", "Windows")
SQUARE = ("Direct", "Singapore", "Singapore", "1366x1366", "Chrome", "Macintosh")
DAY0 = date(2026, 11, 1)


def _doc(day, site, product, version="4", google=None):
    """site: {fingerprint: (sessions, engaged)}; product: {(line, fingerprint): sessions or (sessions, engaged)};
    google: {(line, fingerprint): sessions}."""
    return {
        "data_date": day.isoformat(),
        "mapping_version": version,
        "fingerprints": [[*key, s, e] for key, (s, e) in site.items()],
        "product": [[line, *key, *(s if isinstance(s, tuple) else (s, 0))] for (line, key), s in product.items()],
        "google": [[line, *key, s, 0] for (line, key), s in (google or {}).items()],
    }


def test_fingerprint_is_flagged_on_its_trailing_window_only():
    # 10 bot sessions a day with no engagement: 30 reached on the third day.
    docs = {
        (DAY0 + timedelta(days=i)).isoformat(): _doc(
            DAY0 + timedelta(days=i), {BOT: (10, 0), HUMAN: (40, 25)}, {("A", BOT): 6, ("A", HUMAN): 20})
        for i in range(4)
    }
    result = crawler_shares(docs, [DAY0 + timedelta(days=i) for i in range(4)], RULE, mapping_version="4")
    assert [result[DAY0 + timedelta(days=i)]["A"] for i in range(4)] == [0, 0, pytest.approx(6 / 26), pytest.approx(6 / 26)]


def test_old_days_leave_the_window():
    days = [DAY0 + timedelta(days=i) for i in range(10)]
    docs = {day.isoformat(): _doc(day, {BOT: (40 if i == 0 else 0, 0)}, {("A", BOT): 1, ("A", HUMAN): 3})
            for i, day in enumerate(days)}
    result = crawler_shares(docs, days, RULE, mapping_version="4")
    # Flagged while day 0 is inside the 7-day window (days 0-6), not after.
    assert [result[day]["A"] for day in days] == [0.25] * 7 + [0.0] * 3


def test_engaged_fingerprints_are_never_flagged():
    docs = {DAY0.isoformat(): _doc(DAY0, {HUMAN: (500, 300)}, {("A", HUMAN): 200})}
    assert crawler_shares(docs, [DAY0], RULE, mapping_version="4") == {DAY0: {"A": 0.0}}


def test_missing_day_and_other_mapping_are_refused():
    docs = {DAY0.isoformat(): _doc(DAY0, {}, {})}
    with pytest.raises(ValueError, match="missing 1 days"):
        crawler_shares(docs, [DAY0, DAY0 + timedelta(days=1)], RULE, mapping_version="4")
    with pytest.raises(ValueError, match="product mapping"):
        crawler_shares(docs, [DAY0], RULE, mapping_version="5")


def test_report_rows_become_daily_documents_without_paths(monkeypatch, tmp_path):
    rule = SimpleNamespace(include_in_product_report=True, report_line_id="A")
    monkeypatch.setattr(crawler_traffic, "match_product_rule",
                        lambda mapping, path, page_class, template: rule if path.startswith("/product") else None)
    dimension = SimpleNamespace(version="pc4", classify=lambda path: SimpleNamespace(
        page_class="product_page" if path.startswith("/product") else "information_page", template=""))
    mapping = SimpleNamespace(version="4")

    def row(day, path, key, sessions, engaged):
        return {"date": day, "landingPagePlusQueryString": path, "sessions": sessions, "engagedSessions": engaged,
                **dict(zip(crawler_traffic.FINGERPRINT_DIMENSIONS, key))}

    def google_row(day, path, key, sessions, engaged):
        # The Google report has no channel dimension; its filter implies Organic Search.
        return {"date": day, "landingPagePlusQueryString": path, "sessions": sessions, "engagedSessions": engaged,
                **dict(zip(crawler_traffic.GOOGLE_DIMENSIONS[2:], key[1:]))}

    rows = [row("2026-11-01", "/product/x?utm=1", BOT, 5, 0), row("2026-11-01", "/Product/X/", BOT, 3, 0),
            row("2026-11-01", "/news/y", BOT, 7, 0), row("2026-11-01", "/product/z", HUMAN, 4, 3),
            row("2026-11-01", "/news/y", HUMAN, 6, 4)]
    # Two Google rows for the same product page merge; the news page is not a product.
    google_rows = [google_row("2026-11-01", "/product/z", HUMAN, 2, 2), google_row("2026-11-01", "/product/z?x=1", HUMAN, 1, 1),
                   google_row("2026-11-01", "/news/y", HUMAN, 6, 4)]
    docs = fingerprint_days(rows, google_rows=google_rows, days=[DAY0, DAY0 + timedelta(days=1)], mapping=mapping,
                            page_dimension=dimension, ga4_metadata={"sampled": False})
    first = docs["2026-11-01"]
    assert sorted(map(tuple, first["fingerprints"])) == sorted([(*BOT, 15, 0), (*HUMAN, 10, 7)])
    assert sorted(map(tuple, first["product"])) == sorted([("A", *BOT, 8, 0), ("A", *HUMAN, 4, 3)])
    assert first["google"] == [["A", "Organic Search", *HUMAN[1:], 3, 3]] and first["report_version"] == 2
    assert len(crawler_traffic.REPORT_DIMENSIONS) + 1 <= 9 and len(crawler_traffic.GOOGLE_DIMENSIONS) + 2 <= 9
    assert docs["2026-11-02"]["fingerprints"] == [] and first["page_classification_version"] == "pc4"
    assert "/product" not in str(docs)

    save_fingerprint_days(tmp_path, docs, datetime(2026, 11, 26, 12, 0))
    loaded = load_fingerprint_days(tmp_path)
    assert set(loaded) == {"2026-11-01", "2026-11-02"} and loaded["2026-11-01"]["fetched_at"] == "2026-11-26T12:00:00"

    with pytest.raises(ValueError, match="outside the requested days"):
        fingerprint_days([row("2026-10-31", "/product/x", BOT, 1, 0)], google_rows=[], days=[DAY0], mapping=mapping,
                         page_dimension=dimension)
    with pytest.raises(ValueError, match="Google organic row outside"):
        fingerprint_days([], google_rows=[google_row("2026-10-31", "/product/x", HUMAN, 1, 0)], days=[DAY0],
                         mapping=mapping, page_dimension=dimension)


def test_monthly_summary_reports_share():
    docs = {DAY0.isoformat(): _doc(DAY0, {BOT: (90, 0)}, {("A", BOT): 90, ("A", HUMAN): 10})}
    crawler = crawler_shares(docs, [DAY0], RULE, mapping_version="4")
    assert monthly_summary(docs, crawler) == [
        {"month": "2026-11", "days": 1, "product_sessions": 100, "suspected_crawler": 90, "share": 0.9}]
    assert monthly_summary(docs, crawler, {DAY0: {"A": 0.05}})[0] | {} == {
        "month": "2026-11", "days": 1, "product_sessions": 100, "suspected_crawler": 90, "share": 0.9,
        "google_organic": 5, "google_share_of_clean": 0.5}


def test_repository_rule_loads_and_rejects_other_sites(tmp_path):
    rule = load_crawler_rule("config/crawler_rules/genemedi-net.yaml", "genemedi-net")
    assert (rule.window_days, rule.min_sessions, rule.max_engaged_rate) == (28, 30, 0.05)
    assert rule.matches(SQUARE) and not rule.matches(HUMAN) and not rule.matches(BOT)
    with pytest.raises(ValueError, match="another site"):
        load_crawler_rule("config/crawler_rules/genemedi-net.yaml", "other")
    bad = tmp_path / "rule.yaml"
    bad.write_text("site: genemedi-net\nversion: x\nwindow_days: 3\nmin_sessions: 30\nmax_engaged_rate: 0.05\n")
    with pytest.raises(ValueError, match="7-62 day window"):
        load_crawler_rule(bad, "genemedi-net")
    base = "site: genemedi-net\nversion: x\nwindow_days: 28\nmin_sessions: 30\nmax_engaged_rate: 0.05\n"
    for signatures, message in (("signatures:\n  - colour: red\n", "one or more of"),
                                ("signatures:\n  - country: Singapore\n", "device trait"),
                                ("signatures: {}\n", "must be a list")):
        bad.write_text(base + signatures)
        with pytest.raises(ValueError, match=message):
            load_crawler_rule(bad, "genemedi-net")


def test_signature_flags_a_fingerprint_whatever_its_volume_and_engagement():
    # A few well-engaged sessions: the rate test would never flag them.
    doc = _doc(DAY0, {SQUARE: (8, 3), HUMAN: (40, 25)}, {("A", SQUARE): (5, 2), ("A", HUMAN): (15, 6)},
               google={("A", ("Organic Search", *SQUARE[1:])): 2, ("A", HUMAN): 6})
    docs = {DAY0.isoformat(): doc}
    assert crawler_shares(docs, [DAY0], RULE, mapping_version="4") == {DAY0: {"A": 0.0}}
    rule = CrawlerRule("t", window_days=7, min_sessions=30, max_engaged_rate=0.05,
                       signatures=(((3, "1366x1366"), (4, "Chrome"), (5, "Macintosh")),))
    assert crawler_shares(docs, [DAY0], rule, mapping_version="4") == {DAY0: {"A": 0.25}}
    # The Google row is matched on its own fingerprint, even without a site-wide row for it.
    _, google, engaged = landing_shares(docs, [DAY0], rule, mapping_version="4")
    assert google == {DAY0: {"A": pytest.approx(6 / 20)}}
    assert engaged == {DAY0: {"A": pytest.approx(2 / 8)}}  # the crawler's engaged sessions come out of item 7


def test_google_share_leaves_out_crawler_fingerprints_and_needs_new_documents():
    organic_bot = ("Organic Search", *BOT[1:])
    organic_human = ("Organic Search", *HUMAN[1:])
    doc = _doc(DAY0, {organic_bot: (40, 0), organic_human: (20, 12)},
               {("A", organic_bot): 10, ("A", organic_human): 20, ("A", BOT): 10},
               google={("A", organic_bot): 10, ("A", organic_human): 8})
    crawler, google, engaged = landing_shares({DAY0.isoformat(): doc}, [DAY0], RULE, mapping_version="4")
    assert crawler == {DAY0: {"A": 0.25}}  # BOT (Direct) has no site sessions, so only the organic bot is flagged
    assert google == {DAY0: {"A": pytest.approx(8 / 40)}}
    assert crawler_shares({DAY0.isoformat(): doc}, [DAY0], RULE, mapping_version="4") == crawler

    old = {key: value for key, value in doc.items() if key != "google"}
    assert crawler_shares({DAY0.isoformat(): old}, [DAY0], RULE, mapping_version="4") == crawler
    with pytest.raises(ValueError, match="lack Google organic rows for 1 days"):
        landing_shares({DAY0.isoformat(): old}, [DAY0], RULE, mapping_version="4")
