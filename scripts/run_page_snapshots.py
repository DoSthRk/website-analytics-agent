"""Daily snapshot of the watched product pages on the public site, compared with the last good one.

Read-only everywhere: GET requests to https://<host>/ pages (no redirects
followed), the GSC/GA4 caches and the read-only route table that classifies
pages. Nothing is written to Feishu. The store holds:

    watch_list.json          pages to fetch, rebuilt from the caches every 7 days
    snapshots/<day>.json.gz  that day's fetch (kept --keep-days days)
    latest.json.gz           every page's last good snapshot
    changes/<day>.json       what changed, observed that day (kept)

The day is the Asia/Shanghai date of the run. A second run the same day is
refused: it would compare the page with itself.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from run_period_refresh import _load_env  # noqa: E402

from website_analytics.adapters.page_dimension import create_page_dimension_adapter  # noqa: E402
from website_analytics.config import load_sites, require_site  # noqa: E402
from website_analytics.page_classification import build_page_dimension, load_page_classification  # noqa: E402
from website_analytics.page_snapshots import (  # noqa: E402
    daily_changes,
    fetch_pages,
    load_snapshots,
    merge_latest,
    save_snapshots,
    select_watch_pages,
)
from website_analytics.product_mapping import load_product_mapping, match_product_rule  # noqa: E402

TIMEZONE = ZoneInfo("Asia/Shanghai")


def _write_json(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(document, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(path)


def _cache_rows(cache: Path, since: date, report: str, url_field: str, value_field: str):
    """(URL or path, value) rows of one report from cache files written since ``since``."""
    for file in sorted(cache.glob("*.json")):
        if date.fromtimestamp(file.stat().st_mtime) < since:
            continue
        try:
            document = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # being written by a sync; the next rebuild reads it
        for row in document.get(report) or []:
            if row.get(url_field):
                yield row[url_field], float(row.get(value_field) or 0)


def build_watch_list(args, site) -> list[dict[str, object]]:
    mapping = load_product_mapping(args.mapping, site.site_key)
    if mapping is None or site.inquiry_source is None:
        raise SystemExit("an approved product mapping and the read-only route source are required")
    dimension = build_page_dimension(
        load_page_classification(args.page_classification, site.site_key),
        create_page_dimension_adapter(site.inquiry_source).query(),
    )

    def classify(path: str) -> str | None:
        page = dimension.classify(path)
        rule = match_product_rule(mapping, path, page.page_class, page.template)
        if rule is None or not rule.include_in_product_report or page.page_class != "product_page":
            return None
        return rule.report_line_id

    since = datetime.now(TIMEZONE).date() - timedelta(days=args.traffic_days)
    cache = args.cache_dir / site.site_key
    return select_watch_pages(
        _cache_rows(cache / "gsc", since, "GSC Pages", "page", "impressions"),
        _cache_rows(cache / "ga4", since, "GA4 Pages", "landingPagePlusQueryString", "engagedSessions"),
        classify, host=args.host, min_impressions=args.min_impressions, min_engaged=args.min_engaged,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--site-config", type=Path, required=True)
    parser.add_argument("--site", default="genemedi-net")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--page-classification", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--host", default="www.genemedi.net")
    parser.add_argument("--min-impressions", type=float, default=200)
    parser.add_argument("--min-engaged", type=float, default=3)
    parser.add_argument("--traffic-days", type=int, default=56)
    parser.add_argument("--list-days", type=int, default=7, help="rebuild the watch list when older than this")
    parser.add_argument("--keep-days", type=int, default=60)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--shared-min-pages", type=int, default=20)
    parser.add_argument("--max-failure-share", type=float, default=0.2)
    args = parser.parse_args()
    if not 7 <= args.keep_days <= 400:
        raise SystemExit("--keep-days must be 7-400")

    today = datetime.now(TIMEZONE).date()
    latest_path = args.store / "latest.json.gz"
    latest_day, latest = load_snapshots(latest_path) if latest_path.exists() else (None, {})
    if latest_day == today:
        print(json.dumps({"status": "already_ran", "day": today.isoformat()}))
        return 0

    _load_env(args.env_file)
    site = require_site(load_sites(args.site_config), args.site)
    list_path = args.store / "watch_list.json"
    listing = json.loads(list_path.read_text(encoding="utf-8")) if list_path.exists() else None
    if listing is None or date.fromisoformat(listing["built_on"]) <= today - timedelta(days=args.list_days):
        listing = {"built_on": today.isoformat(), "pages": build_watch_list(args, site)}
        _write_json(list_path, listing)
    pages = listing["pages"]
    if not pages:
        raise SystemExit("the watch list is empty")

    started = time.monotonic()
    snapshots = fetch_pages(sorted({page["url"] for page in pages}), host=args.host, workers=args.workers)
    failed = sum(1 for snapshot in snapshots.values() if not snapshot.ok)
    save_snapshots(args.store / "snapshots" / f"{today.isoformat()}.json.gz", today, snapshots)
    summary: dict[str, object] = {
        "status": "ok", "day": today.isoformat(), "previous": latest_day and latest_day.isoformat(),
        "watch_list_built_on": listing["built_on"], "pages": len(snapshots),
        "seconds": round(time.monotonic() - started),
        "http_status": dict(Counter(str(snapshot.status) for snapshot in snapshots.values())),
        "failed": failed,
    }
    if failed > args.max_failure_share * len(snapshots):
        # Do not record changes or move the baseline on a run where the site was mostly unreachable.
        summary["status"] = "too_many_failures"
        print(json.dumps(summary, ensure_ascii=False))
        return 1

    lines = {page["url"]: page["line"] for page in pages}
    paths = {page["url"]: page["path"] for page in pages}
    shared, changes = daily_changes(latest, snapshots, shared_min_pages=args.shared_min_pages)
    _write_json(args.store / "changes" / f"{today.isoformat()}.json", {
        "day": today.isoformat(), "compared_with": latest_day and latest_day.isoformat(),
        "host": args.host, "pages": len(snapshots), "failed": failed,
        "shared_blocks": [{"pages": count, "text": text} for text, count in sorted(shared.items(), key=lambda kv: -kv[1])],
        "changes": [{"url": change.url, "path": paths.get(change.url), "line": lines.get(change.url),
                     "kinds": list(change.kinds), "details": change.details} for change in changes],
    })
    save_snapshots(latest_path, today, merge_latest(latest, snapshots))
    cutoff = today - timedelta(days=args.keep_days)
    for old in (args.store / "snapshots").glob("*.json.gz"):
        if date.fromisoformat(old.name.removesuffix(".json.gz")) < cutoff:
            os.remove(old)
    summary |= {"shared_blocks": len(shared), "changed_pages": len(changes),
                "kinds": dict(Counter(kind for change in changes for kind in change.kinds))}
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
