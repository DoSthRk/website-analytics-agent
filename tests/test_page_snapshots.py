import importlib.util
import json
import sys
from datetime import date, datetime
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from website_analytics.page_snapshots import (
    PageSnapshot,
    boilerplate,
    compare,
    daily_changes,
    fetch_page,
    fetch_pages,
    load_snapshots,
    merge_latest,
    parse_page,
    save_snapshots,
    select_watch_pages,
    shared_blocks,
)

HOST = "www.example.com"
URL = f"https://{HOST}/i/widget"


def _html(body: str, title: str = "Widget | Shop", description: str = "Buy a widget", token: str = "aaa") -> str:
    return f"""<!doctype html><html><head><title>{title}</title>
<meta name="description" content="{description}"><meta name="robots" content="INDEX,follow">
<link rel="canonical" href="https://{HOST}/i/widget">
<script src="/js/main.js" type="{token}-text/javascript"></script><style>p {{ color: red }}</style></head>
<body><nav><ul><li>Home</li><li>Products</li></ul></nav>
<h1>Widget <span>pro</span></h1>{body}
<footer><p>Mail <span class="__cf_email__" data-cfemail="{token}">[email&#160;protected]</span> today</p></footer>
</body></html>"""


def test_page_is_reduced_to_compared_fields_without_per_request_tokens():
    first = parse_page(URL, 200, _html("<p>One two &amp; three.</p><table><tr><td>A</td><td>B</td></tr></table>"))
    assert first.title == "Widget | Shop" and first.description == "Buy a widget" and first.robots == "index,follow"
    assert first.canonical == f"https://{HOST}/i/widget" and first.h1 == ("Widget pro",)
    assert first.blocks == ("Home", "Products", "Widget pro", "One two & three.", "A", "B", "Mail today")
    again = parse_page(URL, 200, _html("<p>One two &amp; three.</p><table><tr><td>A</td><td>B</td></tr></table>",
                                       token="bbb"))
    assert again == first and compare(first, again) is None


def test_compare_reports_fields_and_body_size():
    before = parse_page(URL, 200, _html("<p>" + "word " * 100 + "</p><p>keep this</p>"))
    small = parse_page(URL, 200, _html("<p>" + "word " * 100 + "</p><p>keep that</p>"))
    change = compare(before, small)
    assert change.kinds == ("正文小改",) and change.details["body"]["words_changed"] == 4
    retitled = parse_page(URL, 200, _html("<p>" + "word " * 100 + "</p><p>keep this</p>", title="New",
                                          description="Other"))
    assert compare(before, retitled).kinds == ("标题", "描述")
    rewritten = parse_page(URL, 200, _html("<p>" + "text " * 100 + "</p><p>keep this</p>"))
    assert compare(before, rewritten).kinds == ("正文大改",)


def test_price_edits_are_reported_apart_from_text():
    table = "<table><tr><td>100 ug</td><td>{a}</td></tr><tr><td>1 mg</td><td>{b}</td></tr></table>"
    before = parse_page(URL, 200, _html("<p>About</p>" + table.format(a="$62.00", b="$615.00")))
    after = parse_page(URL, 200, _html("<p>About</p>" + table.format(a="$186.00", b="$1,845.00")))
    change = compare(before, after)
    assert change.kinds == ("价格",)
    assert change.details == {"prices": {"before": ["$615.00", "$62.00"], "after": ["$1,845.00", "$186.00"]}}
    long = "<p>About</p><p>" + "kit " * 40 + "</p>"
    before = parse_page(URL, 200, _html(long + table.format(a="$62.00", b="$615.00")))
    reworded = parse_page(URL, 200, _html(long.replace("About", "Overview") + table.format(a="$186.00", b="$1,845.00")))
    assert compare(before, reworded).kinds == ("价格", "正文小改")


def test_boilerplate_is_left_out_of_body_share():
    pages = [parse_page(f"https://{HOST}/i/{n}", 200, _html(f"<p>page {n} " + "x " * 20 + "</p>")) for n in range(4)]
    common = boilerplate(pages, min_share=0.5)
    assert {"Home", "Products", "Mail today"} <= common and "page 0 " + "x " * 19 + "x" not in common
    edited = parse_page(pages[0].url, 200, _html("<p>page 0 " + "x " * 20 + "</p><p>new line here</p>"))
    change = compare(pages[0], edited, ignore=common)
    # 3 new words against the page's own 22 words: menu, footer and the shared H1 are not counted.
    assert change.details["body"] == {"words_before": 22, "words_after": 25, "words_changed": 3, "share": 0.1364}
    assert change.kinds == ("正文小改",)


def test_shared_changes_are_counted_once_and_left_out_of_pages():
    pairs = []
    for n in range(3):
        old = parse_page(f"https://{HOST}/i/{n}", 200, _html(f"<p>page {n}</p><p>Old banner</p>"))
        new = parse_page(old.url, 200, _html(f"<p>page {n}</p><p>New banner</p>"))
        pairs.append((old, new))
    shared = shared_blocks(pairs, min_pages=3)
    assert shared == {"Old banner": 3, "New banner": 3}
    assert all(compare(old, new, ignore=frozenset(shared)) is None for old, new in pairs)


def test_status_and_redirect_changes_and_failed_fetches():
    live = parse_page(URL, 200, _html("<p>x</p>"))
    gone = parse_page(URL, 404, _html("<p>Error 404</p>", title="404 Page"))
    assert compare(live, gone).kinds == ("状态",) and compare(live, gone).details["status"] == [200, 404]
    moved = PageSnapshot(URL, 301, location=f"https://{HOST}/i/new")
    assert compare(live, moved).details == {"status": [200, 301], "location": f"https://{HOST}/i/new"}
    assert compare(live, PageSnapshot(URL, 0, error="TimeoutError")) is None


class _Response:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    def __init__(self, outcome):
        self.outcome, self.requests = outcome, []

    def open(self, request, timeout):
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_fetch_records_redirects_errors_and_refuses_other_hosts():
    opener = _Opener(_Response(200, _html("<p>x</p>").encode()))
    snapshot = fetch_page(URL, host=HOST, opener=opener)
    assert snapshot.status == 200 and snapshot.title == "Widget | Shop"
    assert opener.requests[0].get_header("User-agent").startswith("Mozilla/5.0 (compatible; genemedi-page-monitor")
    headers = Message()
    headers["Location"] = "/i/other"
    redirect = HTTPError(URL, 301, "Moved", headers, None)
    assert fetch_page(URL, host=HOST, opener=_Opener(redirect)) == PageSnapshot(URL, 301, location="/i/other")
    missing = HTTPError(URL, 404, "Not Found", Message(), BytesIO(_html("<p>gone</p>", title="404").encode()))
    assert fetch_page(URL, host=HOST, opener=_Opener(missing)).title == "404"
    assert fetch_page(URL, host=HOST, opener=_Opener(URLError("down"))).error == "URLError"
    for bad in ("http://www.example.com/i/x", "https://evil.example.com/i/x", "https://user@www.example.com/x"):
        with pytest.raises(ValueError, match="only https"):
            fetch_page(bad, host=HOST, opener=opener)
    with pytest.raises(ValueError, match="only https"):
        fetch_pages([URL, "https://other.example.com/"], host=HOST, fetch=lambda url: None)


def test_snapshots_round_trip(tmp_path):
    pages = {URL: parse_page(URL, 200, _html("<p>x</p>")), f"{URL}2": PageSnapshot(f"{URL}2", 0, error="URLError")}
    fetched = fetch_pages(list(pages), host=HOST, workers=2, fetch=pages.__getitem__)
    save_snapshots(tmp_path / "2026-12-01.json.gz", date(2026, 12, 1), fetched)
    assert load_snapshots(tmp_path / "2026-12-01.json.gz") == (date(2026, 12, 1), pages)


def test_latest_keeps_the_last_good_snapshot_and_changes_compare_against_it():
    old = parse_page(URL, 200, _html("<p>first</p>"))
    other = f"https://{HOST}/i/other"
    latest = merge_latest({}, {URL: old, other: PageSnapshot(other, 0, error="URLError")})
    assert latest == {URL: old}
    failed = {URL: PageSnapshot(URL, 0, error="TimeoutError")}
    assert merge_latest(latest, failed) == latest
    new = parse_page(URL, 200, _html("<p>second</p>"))
    shared, changes = daily_changes(latest, {URL: new, other: parse_page(other, 200, _html("<p>x</p>"))},
                                    shared_min_pages=5)
    assert shared == {} and [change.kinds for change in changes] == [("正文大改",)]


def test_watch_pages_keep_site_case_and_need_traffic_and_a_product_line():
    gsc = [(f"https://{HOST}/i/GM-Ab-1", 150), (f"https://{HOST}/i/GM-Ab-1", 250), (f"https://{HOST}/i/News", 900),
           ("https://other.example.com/i/GM-Ab-2", 900), (f"https://{HOST}/i/GM-Ab-3", 10)]
    ga4 = [("/i/gm-ab-1?utm=x", 1), ("/i/GM-Ab-4?x=1", 3), ("/i/GM-Ab-3", 2)]
    rows = select_watch_pages(gsc, ga4, lambda path: None if "news" in path else "AB", host=HOST,
                              min_impressions=200, min_engaged=3)
    assert rows == [
        {"url": f"https://{HOST}/i/GM-Ab-1", "path": "/i/gm-ab-1", "line": "AB", "impressions_max": 250, "engaged_max": 1},
        {"url": f"https://{HOST}/i/GM-Ab-4", "path": "/i/gm-ab-4", "line": "AB", "impressions_max": 0, "engaged_max": 3},
    ]


def _runner():
    spec = importlib.util.spec_from_file_location("run_page_snapshots", "scripts/run_page_snapshots.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_daily_run_saves_baseline_then_changes_and_refuses_a_second_run(monkeypatch, tmp_path, capsys):
    module = _runner()
    env = tmp_path / "env"
    env.write_text("", encoding="utf-8")
    monkeypatch.setattr(module, "load_sites", lambda path: {})
    monkeypatch.setattr(module, "require_site", lambda sites, key: SimpleNamespace(site_key="s"))
    built = []
    monkeypatch.setattr(module, "build_watch_list", lambda args, site: built.append(1) or [
        {"url": URL, "path": "/i/widget", "line": "AB", "impressions_max": 500, "engaged_max": 0}])
    pages = {"html": _html("<p>first</p>")}
    monkeypatch.setattr(module, "fetch_pages", lambda urls, host, workers: {
        url: parse_page(url, 200, pages["html"]) for url in urls})
    clock = {"day": date(2026, 12, 2)}

    class _Clock:
        @staticmethod
        def now(tz):
            return datetime.combine(clock["day"], datetime.min.time(), tz)

    monkeypatch.setattr(module, "datetime", _Clock)
    store = tmp_path / "store"
    argv = ["run_page_snapshots.py", "--site-config", "x", "--env-file", str(env), "--mapping", "m",
            "--page-classification", "p", "--cache-dir", "c", "--store", str(store), "--host", HOST]
    monkeypatch.setattr(sys, "argv", argv)
    assert module.main() == 0
    first = json.loads(capsys.readouterr().out)
    assert first["previous"] is None and first["changed_pages"] == 0 and built == [1]
    assert module.main() == 0 and json.loads(capsys.readouterr().out)["status"] == "already_ran"

    clock["day"], pages["html"] = date(2026, 12, 3), _html("<p>first</p>", title="New title")
    assert module.main() == 0
    second = json.loads(capsys.readouterr().out)
    assert second["previous"] == "2026-12-02" and second["kinds"] == {"标题": 1} and built == [1]
    saved = json.loads((store / "changes" / "2026-12-03.json").read_text(encoding="utf-8"))
    assert saved["changes"][0]["path"] == "/i/widget" and saved["changes"][0]["line"] == "AB"
    assert sorted(p.name for p in (store / "snapshots").iterdir()) == ["2026-12-02.json.gz", "2026-12-03.json.gz"]

    clock["day"] = date(2026, 12, 4)
    monkeypatch.setattr(module, "fetch_pages", lambda urls, host, workers: {
        url: PageSnapshot(url, 0, error="URLError") for url in urls})
    assert module.main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "too_many_failures"
    assert load_snapshots(store / "latest.json.gz")[0] == date(2026, 12, 3)
    assert not (store / "changes" / "2026-12-04.json").exists()
