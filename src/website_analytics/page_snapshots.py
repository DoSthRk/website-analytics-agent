"""Daily snapshots of public product pages, compared day over day.

The CMS change log does not describe www.genemedi.net yet (the hub is still
importing existing pages), so changes are observed on the public site itself:
each watched page is fetched once a day and reduced to what a visitor or Google
sees, namely the HTTP status, title, meta description, meta robots, canonical
link, H1 headings and the visible text split into blocks (one per paragraph,
list item, table cell, heading and so on). Scripts, styles and Cloudflare's
per-request tokens (Rocket Loader script types, obfuscated e-mail addresses) are
left out, so fetching the same page twice gives the same snapshot.

Two snapshots of a page are compared field by field. Body text is compared as
a multiset of blocks: words in blocks that disappeared or appeared, relative to
the page's own words on the previous day. Blocks found on a large share of the
day's pages (menus, footers: ``boilerplate``) are not the page's own words and
are left out of both. A block that changed on many pages the same day
(a menu, footer or shared template text) is a site-wide change, reported once by
``shared_blocks`` and left out of each page's body change.

A change is the day it was first observed, not the day it was made: pages are
fetched once a day, and the CMS may publish earlier.
"""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from website_analytics.page_classification import canonical_page_path

SNAPSHOT_VERSION = 1
USER_AGENT = "Mozilla/5.0 (compatible; genemedi-page-monitor/1.0)"
# Body change thresholds, as for the CMS hub's "major" body edits.
MAJOR_SHARE = 0.15
MAJOR_WORDS = 50

_SKIP = {"script", "style", "noscript", "template", "svg", "iframe"}
_BLOCK = {
    "address", "article", "aside", "blockquote", "br", "caption", "dd", "details", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "option", "p", "pre", "section", "summary", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "ul",
}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_SPACE = re.compile(r"\s+")
_CF_EMAIL = "[email protected]"
# A block that is only a price, such as "$62.00": price edits are reported apart from text edits.
_PRICE = re.compile(r"^(?:US)?[$€£¥]\s?\d[\d,]*(?:\.\d+)?$")


@dataclass(frozen=True)
class PageSnapshot:
    url: str
    status: int
    location: str = ""
    title: str = ""
    description: str = ""
    robots: str = ""
    canonical: str = ""
    h1: tuple[str, ...] = ()
    blocks: tuple[str, ...] = ()
    error: str = ""

    @property
    def words(self) -> int:
        return sum(_word_count(block) for block in self.blocks)

    @property
    def ok(self) -> bool:
        return not self.error


@dataclass(frozen=True)
class PageChange:
    url: str
    kinds: tuple[str, ...]
    details: Mapping[str, object] = field(default_factory=dict)


def _clean(text: str) -> str:
    # Cloudflare replaces each e-mail address with this placeholder (its key changes per request).
    return _SPACE.sub(" ", _SPACE.sub(" ", unescape(text)).replace(_CF_EMAIL, "")).strip()


def _word_count(text: str) -> int:
    return len(text.split())


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.h1_depth = 0
        self.title: list[str] = []
        self.h1: list[str] = []
        self.h1_text: list[str] = []
        self.meta: dict[str, str] = {}
        self.canonical = ""
        self.blocks: list[str] = []
        self.text: list[str] = []

    def _flush(self) -> None:
        text = _clean("".join(self.text))
        if text:
            self.blocks.append(text)
        self.text = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name.lower(): (value or "") for name, value in attrs}
        if tag == "meta":
            name = values.get("name", "").lower()
            if name in ("description", "robots") and name not in self.meta:
                self.meta[name] = _clean(values.get("content", ""))
            return
        if tag == "link":
            if "canonical" in values.get("rel", "").lower().split() and not self.canonical:
                self.canonical = values.get("href", "").strip()
            return
        if tag == "title" and not self.title:
            self.in_title = True
            return
        if tag in _SKIP and tag not in _VOID:
            self.skip_depth += 1
            return
        if tag in _BLOCK:
            self._flush()
        if tag == "h1":
            self.h1_depth += 1
            self.h1_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
            return
        if tag in _SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag == "h1" and self.h1_depth:
            self.h1_depth -= 1
            heading = _clean("".join(self.h1_text))
            if heading:
                self.h1.append(heading)
        if tag in _BLOCK:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title.append(data)
            return
        if self.skip_depth:
            return
        self.text.append(data)
        if self.h1_depth:
            self.h1_text.append(data)


def parse_page(url: str, status: int, html: str, location: str = "") -> PageSnapshot:
    """Reduce one fetched page to the fields that are compared."""
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    parser._flush()
    return PageSnapshot(
        url=url,
        status=status,
        location=location,
        title=_clean("".join(parser.title)),
        description=parser.meta.get("description", ""),
        robots=parser.meta.get("robots", "").lower(),
        canonical=parser.canonical,
        h1=tuple(parser.h1),
        blocks=tuple(parser.blocks),
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


def check_url(url: str, host: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != host or parts.username or parts.port:
        raise ValueError(f"only https://{host}/ pages are watched")


def fetch_page(url: str, *, host: str, timeout: float = 30.0, opener=None) -> PageSnapshot:
    """GET one page without following redirects; a redirect is recorded, not followed."""
    check_url(url, host)
    opener = opener or build_opener(_NoRedirect())
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return parse_page(url, response.status, body)
    except HTTPError as error:
        location = error.headers.get("Location", "") if error.headers else ""
        if 300 <= error.code < 400:
            return PageSnapshot(url=url, status=error.code, location=location)
        body = error.read().decode("utf-8", errors="replace") if error.fp else ""
        return parse_page(url, error.code, body)
    except (URLError, TimeoutError, OSError) as error:
        return PageSnapshot(url=url, status=0, error=type(error).__name__)


def fetch_pages(
    urls: Sequence[str], *, host: str, workers: int = 4, fetch: Callable[[str], PageSnapshot] | None = None,
) -> dict[str, PageSnapshot]:
    if not 1 <= workers <= 8:
        raise ValueError("use 1-8 workers")
    fetch = fetch or (lambda url: fetch_page(url, host=host))
    for url in urls:
        check_url(url, host)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(urls, pool.map(fetch, urls)))


def _block_delta(before: Sequence[str], after: Sequence[str], ignore: frozenset[str]) -> tuple[Counter, Counter]:
    old, new = Counter(before), Counter(after)
    removed, added = old - new, new - old
    for block in ignore:
        removed.pop(block, None)
        added.pop(block, None)
    return removed, added


def _own_words(snapshot: PageSnapshot, ignore: frozenset[str]) -> int:
    return sum(_word_count(block) for block in snapshot.blocks if block not in ignore)


def boilerplate(snapshots: Iterable[PageSnapshot], min_share: float = 0.3) -> frozenset[str]:
    """Blocks found on at least ``min_share`` of the day's pages (menus, footers): not page content."""
    pages = [snapshot for snapshot in snapshots if snapshot.ok and snapshot.status == 200]
    counts: Counter = Counter()
    for snapshot in pages:
        counts.update(set(snapshot.blocks))
    return frozenset(block for block, seen in counts.items() if pages and seen / len(pages) >= min_share)


def changed_blocks(before: PageSnapshot, after: PageSnapshot) -> set[str]:
    removed, added = _block_delta(before.blocks, after.blocks, frozenset())
    return set(removed) | set(added)


def shared_blocks(pairs: Iterable[tuple[PageSnapshot, PageSnapshot]], min_pages: int) -> dict[str, int]:
    """Blocks that appeared or disappeared on at least ``min_pages`` pages: site-wide changes."""
    counts: Counter = Counter()
    for before, after in pairs:
        if before.ok and after.ok and before.status == after.status == 200:
            counts.update(changed_blocks(before, after))
    return {block: pages for block, pages in counts.items() if pages >= min_pages}


def compare(before: PageSnapshot, after: PageSnapshot, *, ignore: frozenset[str] = frozenset()) -> PageChange | None:
    """What changed on one page between two days; ``None`` when nothing did or a fetch failed."""
    if not (before.ok and after.ok):
        return None
    kinds: list[str] = []
    details: dict[str, object] = {}
    if before.status != after.status or before.location != after.location:
        kinds.append("状态")
        details["status"] = [before.status, after.status]
        if after.location:
            details["location"] = after.location
    if before.status != 200 or after.status != 200:
        return PageChange(after.url, tuple(kinds), details) if kinds else None
    for kind, key in (("标题", "title"), ("描述", "description"), ("H1", "h1"), ("Canonical", "canonical"),
                      ("Robots", "robots")):
        old, new = getattr(before, key), getattr(after, key)
        if old != new:
            kinds.append(kind)
            details[key] = [list(old), list(new)] if isinstance(old, tuple) else [old, new]
    removed, added = _block_delta(before.blocks, after.blocks, ignore)
    prices = [block for block in removed + added if _PRICE.match(block)]
    if prices:
        kinds.append("价格")
        details["prices"] = {"before": sorted(b for b in removed if _PRICE.match(b)),
                             "after": sorted(b for b in added if _PRICE.match(b))}
        removed = Counter({b: n for b, n in removed.items() if not _PRICE.match(b)})
        added = Counter({b: n for b, n in added.items() if not _PRICE.match(b)})
    words = sum(_word_count(block) * count for block, count in (removed + added).items())
    if words:
        own_before, own_after = _own_words(before, ignore), _own_words(after, ignore)
        share = words / max(own_before, 1)
        kinds.append("正文大改" if share >= MAJOR_SHARE or words >= MAJOR_WORDS else "正文小改")
        details["body"] = {"words_before": own_before, "words_after": own_after,
                           "words_changed": words, "share": round(share, 4)}
    return PageChange(after.url, tuple(kinds), details) if kinds else None


def save_snapshots(path: Path, day: date, snapshots: Mapping[str, PageSnapshot]) -> None:
    document = {"version": SNAPSHOT_VERSION, "day": day.isoformat(),
                "pages": [asdict(snapshot) for snapshot in snapshots.values()]}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False)
    temporary.replace(path)


def load_snapshots(path: Path) -> tuple[date, dict[str, PageSnapshot]]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        document = json.load(handle)
    if document.get("version") != SNAPSHOT_VERSION:
        raise ValueError("unsupported page snapshot version")
    pages = {}
    for raw in document["pages"]:
        raw = dict(raw, h1=tuple(raw.get("h1", ())), blocks=tuple(raw.get("blocks", ())))
        pages[raw["url"]] = PageSnapshot(**raw)
    return date.fromisoformat(document["day"]), pages


def merge_latest(latest: Mapping[str, PageSnapshot], today: Mapping[str, PageSnapshot]) -> dict[str, PageSnapshot]:
    """The last good snapshot of every page: a failed fetch keeps the earlier one."""
    return dict(latest) | {url: snapshot for url, snapshot in today.items() if snapshot.ok}


def daily_changes(
    latest: Mapping[str, PageSnapshot], today: Mapping[str, PageSnapshot], *, shared_min_pages: int,
) -> tuple[dict[str, int], list[PageChange]]:
    """Site-wide block changes and each page's changes against its last good snapshot."""
    pairs = [(latest[url], snapshot) for url, snapshot in today.items() if url in latest]
    shared = shared_blocks(pairs, shared_min_pages)
    ignore = boilerplate(today.values()) | frozenset(shared)
    return shared, [change for before, after in pairs if (change := compare(before, after, ignore=ignore))]


def select_watch_pages(
    gsc_pages: Iterable[tuple[str, float]],
    ga4_landings: Iterable[tuple[str, float]],
    classify: Callable[[str], str | None],
    *,
    host: str,
    min_impressions: float,
    min_engaged: float,
) -> list[dict[str, object]]:
    """Product pages worth fetching daily.

    ``gsc_pages`` are (page URL, impressions) and ``ga4_landings`` (landing path, engaged sessions)
    rows from any number of report windows; a page's best window counts. ``classify`` maps a
    canonical path to its report line, or ``None`` for pages outside the product report. The URL
    keeps the site's own letter case (paths are case-sensitive on the site, canonical keys are not),
    taken from Search Console when it has the page.
    """
    impressions: Counter = Counter()
    engaged: Counter = Counter()
    urls: dict[str, str] = {}
    for url, value in gsc_pages:
        parts = urlsplit(url)
        path = canonical_page_path(url)
        if path is None or parts.hostname != host:
            continue
        impressions[path] = max(impressions[path], value)
        urls[path] = f"https://{host}{parts.path}"
    for landing, value in ga4_landings:
        path = canonical_page_path(landing)
        if path is None:
            continue
        engaged[path] = max(engaged[path], value)
        urls.setdefault(path, f"https://{host}{urlsplit(landing).path}")
    rows = []
    for path in sorted(set(impressions) | set(engaged)):
        if impressions[path] < min_impressions and engaged[path] < min_engaged:
            continue
        line = classify(path)
        if line is None:
            continue
        rows.append({"url": urls[path], "path": path, "line": line,
                     "impressions_max": impressions[path], "engaged_max": engaged[path]})
    return rows
