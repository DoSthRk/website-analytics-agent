"""Suspected crawler sessions on product landing pages, from GA4 fingerprints.

A fingerprint is session channel x country x city x screen resolution x
browser x operating system. For each day, a fingerprint counts as suspected
crawler traffic when, over the trailing window (that day and the days before
it), it has at least ``min_sessions`` sessions and an engaged-session rate at
or below ``max_engaged_rate``. Real visitors engage 55-65% of the time on
genemedi.net; dozens of sessions with almost no engagement are not people.
A fingerprint matching one of the rule's ``signatures`` (device traits no
visitor has, such as a square screen on a Mac) is crawler traffic whatever its
volume or engagement: some headless crawlers are counted as engaged often
enough to pass the rate test.
The window is trailing, not the calendar month, so early-month days are judged
on enough history and a finished day does not change when the month goes on.

The result is a share per day and report line: suspected crawler sessions
divided by all product landing sessions in the fingerprint report. The share,
not the count, is applied to the dashboard's product landing sessions, because
the two GA4 reports do not always agree on the total (in late 2025 the stored
daily landing-page report has a third fewer sessions than the fingerprint
report), and subtracting one report's count from the other's would overshoot.

The fingerprint report's date range also gives the Google organic share:
product landing sessions with source / medium ``google / organic`` (a second
report, see GOOGLE_DIMENSIONS), crawler fingerprints left out, divided by all
product landing sessions in the fingerprint report. Both shares come from one report, so
they add up consistently when applied to the stored landing count.

The GA4 fingerprint report is saved per data date: the site-wide totals per
fingerprint (the rule looks at the whole site), the product-page sessions
already mapped to report lines, and the Google organic part of those. Re-running
the rule needs no GA4 reads; a URL rule change needs the days fetched again,
like the daily-facts store.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from website_analytics.daily_facts_store import _atomic_write
from website_analytics.page_classification import PageDimension, canonical_page_path
from website_analytics.product_mapping import ProductMapping, match_product_rule

FINGERPRINT_DIMENSIONS = (
    "sessionDefaultChannelGroup",
    "country",
    "city",
    "screenResolution",
    "browser",
    "operatingSystem",
)
REPORT_DIMENSIONS = ("date", "landingPagePlusQueryString", *FINGERPRINT_DIMENSIONS)
# Documents without the "google" list predate the Google organic share and must be fetched again.
REPORT_VERSION = 2
GOOGLE_CHANNEL = "Organic Search"
# GA4 allows 9 dimensions including filter fields and the hostname filter, so
# Google organic comes from a second report: the channel dimension is replaced
# by a google / organic filter and put back as GOOGLE_CHANNEL in each row.
GOOGLE_DIMENSIONS = ("date", "landingPagePlusQueryString", *FINGERPRINT_DIMENSIONS[1:])
GOOGLE_FILTER = {"sessionSourceMedium": "google / organic"}

Fingerprint = tuple[str, ...]


@dataclass(frozen=True)
class CrawlerRule:
    version: str
    window_days: int
    min_sessions: float
    max_engaged_rate: float
    # Each signature is ((FINGERPRINT_DIMENSIONS index, value), ...); all pairs must match.
    signatures: tuple[tuple[tuple[int, str], ...], ...] = ()

    def flags(self, sessions: float, engaged: float) -> bool:
        return sessions >= self.min_sessions and engaged <= self.max_engaged_rate * sessions

    def matches(self, key: Fingerprint) -> bool:
        return any(all(key[index] == value for index, value in signature) for signature in self.signatures)


def _signatures(items: Any) -> tuple[tuple[tuple[int, str], ...], ...]:
    if items is None:
        return ()
    if not isinstance(items, list):
        raise ValueError("crawler rule signatures must be a list")
    signatures = []
    for item in items:
        if not isinstance(item, dict) or not item or not set(item) <= set(FINGERPRINT_DIMENSIONS):
            raise ValueError(f"a crawler signature needs one or more of {FINGERPRINT_DIMENSIONS}")
        if set(item) <= {"sessionDefaultChannelGroup", "country", "city"}:
            raise ValueError("a crawler signature must name a device trait (screen, browser or OS)")
        signatures.append(tuple(sorted((FINGERPRINT_DIMENSIONS.index(name), str(value)) for name, value in item.items())))
    return tuple(signatures)


def load_crawler_rule(path: Path, site: str) -> CrawlerRule:
    document = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if document.get("site") != site:
        raise ValueError("crawler rule belongs to another site")
    rule = CrawlerRule(
        version=str(document.get("version") or ""),
        window_days=int(document["window_days"]),
        min_sessions=float(document["min_sessions"]),
        max_engaged_rate=float(document["max_engaged_rate"]),
        signatures=_signatures(document.get("signatures")),
    )
    if not rule.version or not 7 <= rule.window_days <= 62 or rule.min_sessions < 1 or not 0 <= rule.max_engaged_rate < 1:
        raise ValueError("crawler rule needs a version, a 7-62 day window, min_sessions >= 1 and a rate in [0, 1)")
    return rule


# ---------------------------------------------------------------- store


def fingerprint_days(
    rows: Iterable[Mapping[str, Any]],
    *,
    google_rows: Iterable[Mapping[str, Any]],
    days: Sequence[date],
    mapping: ProductMapping,
    page_dimension: PageDimension,
    ga4_metadata: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Turn GA4 fingerprint report rows into one document per requested day.

    ``google_rows`` come from the GOOGLE_DIMENSIONS report with GOOGLE_FILTER.
    Only the canonical path is used to find the product line; query strings and
    paths are not stored.
    """
    wanted = {day.isoformat() for day in days}
    site: dict[str, dict[Fingerprint, list[float]]] = {day: defaultdict(lambda: [0.0, 0.0]) for day in wanted}
    product: dict[str, dict[tuple[str, ...], list[float]]] = {day: defaultdict(lambda: [0.0, 0.0]) for day in wanted}
    google: dict[str, dict[tuple[str, ...], list[float]]] = {day: defaultdict(lambda: [0.0, 0.0]) for day in wanted}
    lines: dict[str, str | None] = {}
    for row in rows:
        day = str(row["date"])[:10]
        if day not in wanted:
            raise ValueError(f"fingerprint row outside the requested days: {day}")
        key = tuple(str(row[name]) for name in FINGERPRINT_DIMENSIONS)
        sessions, engaged = float(row["sessions"]), float(row["engagedSessions"])
        site[day][key][0] += sessions
        site[day][key][1] += engaged
        raw = str(row["landingPagePlusQueryString"])
        if raw not in lines:
            lines[raw] = _report_line(raw, mapping, page_dimension)
        line = lines[raw]
        if line is not None:
            product[day][(line, *key)][0] += sessions
            product[day][(line, *key)][1] += engaged
    for row in google_rows:
        day = str(row["date"])[:10]
        if day not in wanted:
            raise ValueError(f"Google organic row outside the requested days: {day}")
        raw = str(row["landingPagePlusQueryString"])
        if raw not in lines:
            lines[raw] = _report_line(raw, mapping, page_dimension)
        line = lines[raw]
        if line is not None:
            key = (GOOGLE_CHANNEL, *(str(row[name]) for name in FINGERPRINT_DIMENSIONS[1:]))
            google[day][(line, *key)][0] += float(row["sessions"])
            google[day][(line, *key)][1] += float(row["engagedSessions"])
    meta = dict(ga4_metadata or {})
    return {
        day: {
            "data_date": day,
            "report_version": REPORT_VERSION,
            "mapping_version": mapping.version,
            "page_classification_version": page_dimension.version,
            "ga4": meta,
            "fingerprints": [[*key, *_whole(values)] for key, values in sorted(site[day].items())],
            "product": [[*key, *_whole(values)] for key, values in sorted(product[day].items())],
            "google": [[*key, *_whole(values)] for key, values in sorted(google[day].items())],
        }
        for day in sorted(wanted)
    }


def _report_line(raw: str, mapping: ProductMapping, page_dimension: PageDimension) -> str | None:
    path = canonical_page_path(raw)
    if not path:
        return None
    page = page_dimension.classify(path)
    rule = match_product_rule(mapping, path, page.page_class, page.template)
    if rule is None or not rule.include_in_product_report or page.page_class != "product_page":
        return None
    return rule.report_line_id


def _whole(values: Sequence[float]) -> list[float | int]:
    return [int(value) if float(value).is_integer() else value for value in values]


def save_fingerprint_days(store: Path, documents: Mapping[str, Mapping[str, Any]], fetched_at: datetime) -> list[str]:
    store.mkdir(parents=True, exist_ok=True)
    for day, document in sorted(documents.items()):
        _atomic_write(store / f"{day}.json", {**document, "fetched_at": fetched_at.isoformat(timespec="seconds")})
    return sorted(documents)


def load_fingerprint_days(store: Path) -> dict[str, dict[str, Any]]:
    documents: dict[str, dict[str, Any]] = {}
    for path in sorted(Path(store).glob("????-??-??.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("data_date") != path.stem:
            raise ValueError(f"fingerprint file is mislabeled: {path.name}")
        documents[path.stem] = document
    return documents


# ---------------------------------------------------------------- rule


def _check_days(documents: Mapping[str, Mapping[str, Any]], targets: Sequence[date], mapping_version: str) -> None:
    missing = [day.isoformat() for day in targets if day.isoformat() not in documents]
    if missing:
        raise ValueError(f"crawler fingerprints are missing {len(missing)} days, first {missing[0]}")
    versions = {str(documents[day.isoformat()].get("mapping_version")) for day in targets}
    if versions != {mapping_version}:
        raise ValueError(f"crawler fingerprints use product mapping {sorted(versions)}, daily facts use {mapping_version}")


def _flagged_days(
    documents: Mapping[str, Mapping[str, Any]], targets: Sequence[date], rule: CrawlerRule,
) -> Iterator[tuple[date, set[Fingerprint]]]:
    """Fingerprints flagged on each target day, from the trailing window of stored days."""
    site_by_day = {
        day: {tuple(entry[:-2]): (float(entry[-2]), float(entry[-1])) for entry in document["fingerprints"]}
        for day, document in documents.items()
    }
    window: dict[Fingerprint, list[float]] = defaultdict(lambda: [0.0, 0.0])

    def add(day: date, sign: int) -> None:
        for key, (sessions, engaged) in site_by_day.get(day.isoformat(), {}).items():
            totals = window[key]
            totals[0] += sign * sessions
            totals[1] += sign * engaged

    first = targets[0] - timedelta(days=rule.window_days - 1)
    wanted = set(targets)
    day = first
    while day <= targets[-1]:
        add(day, +1)
        if day - timedelta(days=rule.window_days) >= first:
            add(day - timedelta(days=rule.window_days), -1)
        if day in wanted:
            yield day, {key for key, (sessions, engaged) in window.items() if rule.flags(sessions, engaged)}
        day += timedelta(days=1)


def _is_crawler(entry: Sequence[Any], flagged: set[Fingerprint], rule: CrawlerRule) -> bool:
    """A product or Google row [line, *fingerprint, sessions, engaged] from crawler traffic."""
    key = tuple(entry[1:-2])
    return key in flagged or rule.matches(key)


def landing_shares(
    documents: Mapping[str, Mapping[str, Any]],
    days: Iterable[date],
    rule: CrawlerRule,
    *,
    mapping_version: str,
) -> tuple[dict[date, dict[str, float]], dict[date, dict[str, float]], dict[date, dict[str, float]]]:
    """Suspected crawler share and Google organic share (crawlers left out) of
    product landing sessions, and the suspected crawler share of engaged
    product landing sessions, per report line and day.

    Lines without product sessions in the fingerprint report are left out (share 0).
    Every requested day must have a stored document of the current report
    version made with the same product mapping; earlier days of a window that
    are not stored are simply absent (only the first weeks of history have a
    shorter window).
    """
    targets = sorted(set(days))
    if not targets:
        return {}, {}, {}
    _check_days(documents, targets, mapping_version)
    old = [day.isoformat() for day in targets if "google" not in documents[day.isoformat()]]
    if old:
        raise ValueError(f"crawler fingerprints lack Google organic rows for {len(old)} days, first {old[0]}; fetch them again")
    crawler: dict[date, dict[str, float]] = {}
    google: dict[date, dict[str, float]] = {}
    engaged: dict[date, dict[str, float]] = {}
    for day, flagged in _flagged_days(documents, targets, rule):
        document = documents[day.isoformat()]
        # sessions, crawler sessions, engaged sessions, crawler engaged sessions
        totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
        for entry in document["product"]:
            line = totals[str(entry[0])]
            line[0] += float(entry[-2])
            line[2] += float(entry[-1])
            if _is_crawler(entry, flagged, rule):
                line[1] += float(entry[-2])
                line[3] += float(entry[-1])
        organic: dict[str, float] = defaultdict(float)
        for entry in document["google"]:
            if not _is_crawler(entry, flagged, rule):
                organic[str(entry[0])] += float(entry[-2])
        if set(organic) - set(totals):
            raise ValueError(f"Google organic rows for {day} name lines without product sessions")
        crawler[day] = {line: bot / total for line, (total, bot, _, _) in totals.items() if total > 0}
        google[day] = {line: organic[line] / total for line, (total, *_) in totals.items() if total > 0}
        engaged[day] = {line: bot / total for line, (_, _, total, bot) in totals.items() if total > 0}
    return crawler, google, engaged


def crawler_shares(
    documents: Mapping[str, Mapping[str, Any]],
    days: Iterable[date],
    rule: CrawlerRule,
    *,
    mapping_version: str,
) -> dict[date, dict[str, float]]:
    """Suspected crawler share of product landing sessions per report line and day.

    Works on documents of every report version (the Google list is not needed).
    """
    targets = sorted(set(days))
    if not targets:
        return {}
    _check_days(documents, targets, mapping_version)
    result: dict[date, dict[str, float]] = {}
    for day, flagged in _flagged_days(documents, targets, rule):
        totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for entry in documents[day.isoformat()]["product"]:
            line = totals[str(entry[0])]
            line[0] += float(entry[-2])
            if _is_crawler(entry, flagged, rule):
                line[1] += float(entry[-2])
        result[day] = {line: bot / total for line, (total, bot) in totals.items() if total > 0}
    return result


def load_landing_shares(
    store: Path, rule_path: Path, *, site: str, days: Iterable[date], mapping_version: str,
    extra: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[date, dict[str, float]], dict[date, dict[str, float]], dict[date, dict[str, float]]]:
    """Stored fingerprint days (plus freshly fetched ``extra`` ones) run through the site rule."""
    documents = load_fingerprint_days(store) | dict(extra or {})
    return landing_shares(documents, days, load_crawler_rule(rule_path, site), mapping_version=mapping_version)


def monthly_summary(
    documents: Mapping[str, Mapping[str, Any]], shares: Mapping[date, Mapping[str, float]],
    google: Mapping[date, Mapping[str, float]] | None = None,
) -> list[dict[str, Any]]:
    """Fingerprint-report product landing sessions, suspected crawler share and,
    with ``google``, Google organic sessions and their share of the rest, by month."""
    months: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for day, per_line in shares.items():
        totals: dict[str, float] = defaultdict(float)
        for entry in documents[day.isoformat()]["product"]:
            totals[str(entry[0])] += float(entry[-2])
        month = months[day.isoformat()[:7]]
        month[0] += sum(totals.values())
        month[1] += sum(share * totals[line] for line, share in per_line.items())
        month[2] += 1
        if google is not None:
            month[3] += sum(share * totals[line] for line, share in google.get(day, {}).items())
    result = []
    for month, (total, bot, days, organic) in sorted(months.items()):
        row: dict[str, Any] = {"month": month, "days": int(days), "product_sessions": round(total),
                               "suspected_crawler": round(bot), "share": round(bot / total, 3) if total else None}
        if google is not None:
            row["google_organic"] = round(organic)
            row["google_share_of_clean"] = round(organic / (total - bot), 3) if total > bot else None
        result.append(row)
    return result
