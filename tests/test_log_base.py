"""log_base.py: parsing, dedupe, the files a run writes, and failure paths.

get() is replaced by a fake that serves fixtures, and time.sleep by a
recorder, so no test waits or touches the network.
"""
import gzip
import io
import json
import os
import shutil
import subprocess
import urllib.error
from datetime import datetime, timezone

import pytest

import log_base as L
from conftest import load_fixture

NOW = datetime(2026, 10, 21, 14, 5, 9, tzinfo=timezone.utc)
TS = "2026-10-21T14:05:09+00:00"

PAGE1 = {"trending": "trending_p1.json", "top_volume": "top_volume_p1.json",
         "new": "new_p1.json"}

ROW_KEYS = {"ts", "network", "pool", "sources", "ranks", "attributes",
            "relationships", "base_token_attr", "quote_token_attr"}
META_KEYS = {"ts", "script_version", "universe", "calls", "ok", "errors",
             "pools_written", "new_paging", "duration_s"}
NEW_PAGING_KEYS = {"pages", "stop", "overlap", "prev_file", "prev_unreadable",
                   "prev_new_pools",
                   "oldest_created_at", "newest_created_at"}
INC = "&include=base_token,quote_token,dex"
FIXED = ([f"/networks/base/trending_pools?page={i}{INC}" for i in range(1, 6)]
         + [f"/networks/base/pools?page={i}&sort=h24_volume_usd_desc{INC}"
            for i in range(1, 6)])
LATEST_ROW_KEYS = {"pool", "sources", "base_token_address",
                   "base_token_symbol", "base_token_name", "dex_id",
                   "base_token_price_usd", "reserve_in_usd", "fdv_usd",
                   "market_cap_usd", "volume_usd_h24", "transactions_h24",
                   "price_change_percentage_h24", "pool_created_at"}


def addr(tag):
    return "0x" + tag.rjust(40, "0")


def new_path(page):
    return f"/networks/base/new_pools?page={page}{INC}"


def fixture_get(path):
    """Page 1 of each source from its fixture, later pages empty. new_pools
    page 1 holds two pools, so paging stops short after page 2."""
    for source, page, p in L.universe_calls():
        if p == path:
            return load_fixture(PAGE1[source]) if page == 1 else {"data": []}
    for page in range(1, L.NEW_MAX_PAGES + 1):
        if path == new_path(page):
            return load_fixture("new_p1.json") if page == 1 else {"data": []}
    raise AssertionError("unexpected path %s" % path)


def new_page(page, n=20):
    """A synthetic new_pools page of n pools, addresses 0x...c<page><i>,
    pool_created_at falling with page and position."""
    data = []
    for i in range(n):
        data.append({"id": "base_" + addr("c%02d%02d" % (page, i)), "type": "pool",
                     "attributes": {"address": addr("c%02d%02d" % (page, i)),
                                    "pool_created_at": "2026-10-21T%02d:%02d:00Z"
                                    % (13 - page, 59 - i)}})
    return {"data": data}


def paging_get(new_pages, fail=(), requested=None):
    """Fixed sources from fixtures; new_pools page N from new_pages[N] (a full
    synthetic page when absent); pages in `fail` raise a 503."""
    def get(path):
        if requested is not None:
            requested.append(path)
        for page in range(1, L.NEW_MAX_PAGES + 1):
            if path == new_path(page):
                if page in fail:
                    raise http_error(503)
                return new_pages.get(page) or new_page(page)
        return fixture_get(path)
    return get


def write_prev(out, rel, rows):
    """A previous run's gz file at out/rel: rows of (address, sources)."""
    path = out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for a, sources in rows:
            fh.write(json.dumps({"pool": a, "sources": sources}) + "\n")
    return path


def meta_of(out):
    return json.loads((out / "2026-10-21" / "140509.meta.json").read_text())


def http_error(code):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(b""))


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(L.time, "sleep", calls.append)
    return calls


@pytest.fixture
def run(tmp_path, monkeypatch, sleeps):
    """Run main() against fixtures into tmp_path; -> (exit code, out dir)."""
    def _run(get=fixture_get):
        monkeypatch.setattr(L, "get", get)
        out = tmp_path / "base"
        return L.main(out_dir=str(out), now=NOW), out
    return _run


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def merged():
    pages = [(s, 1, load_fixture(f)) for s, f in PAGE1.items()]
    return {r["pool"]: r for r in L.merge(pages, TS)}


# ------------------------------------------------------------- universe

def test_fixed_calls_are_trending_then_top_volume():
    assert [p for _, _, p in L.universe_calls()] == FIXED
    assert (L.NEW_MIN_PAGES, L.NEW_MAX_PAGES) == (2, 10)


def test_new_pools_is_fetched_last_and_universe_lists_calls_made(run):
    _, out = run(paging_get({3: new_page(3, 5)}))
    meta = meta_of(out)
    assert [u["path"] for u in meta["universe"]] == FIXED + [new_path(i) for i in (1, 2, 3)]
    assert [(u["source"], u["page"]) for u in meta["universe"][10:]] == [
        ("new", 1), ("new", 2), ("new", 3)]
    assert meta["calls"] == 13 and meta["ok"] == 13


# ------------------------------------------------------------- parsing

def test_parse_payload_keeps_attributes_and_token_objects_verbatim():
    payload = load_fixture("trending_p1.json")
    out = L.parse_payload(payload, 1)
    assert [(a, r) for a, r, _ in out] == [(addr("b01"), 1), (addr("b02"), 2)]
    _, _, row = out[0]
    assert row["attributes"] == payload["data"][0]["attributes"]
    assert row["relationships"] == {"base_token": "base_" + addr("a01"),
                                    "quote_token": "base_" + addr("e0"),
                                    "dex": "uniswap_v3"}
    assert row["base_token_attr"] == payload["included"][0]["attributes"]
    assert row["quote_token_attr"] == payload["included"][1]["attributes"]


def test_rank_counts_from_the_page_offset():
    out = L.parse_payload(load_fixture("trending_p1.json"), 3)
    assert [r for _, r, _ in out] == [41, 42]


def test_missing_included_gives_null_token_attrs():
    row = merged()[addr("b04")]
    assert row["base_token_attr"] is None and row["quote_token_attr"] is None


def test_address_falls_back_to_id():
    item = {"id": "base_" + addr("b09"), "attributes": {}}
    assert L.pool_address(item) == addr("b09")
    assert L.pool_address({"attributes": {}}) is None


# ------------------------------------------------------------- dedupe

def test_dedupe_keeps_every_source_and_rank():
    rows = merged()
    assert len(rows) == 4
    a, b = rows[addr("b01")], rows[addr("b02")]
    assert a["sources"] == ["trending", "new"]
    assert a["ranks"] == {"trending": 1, "new": 2}
    assert b["sources"] == ["trending", "top_volume"]
    assert b["ranks"] == {"trending": 2, "top_volume": 1}
    # first sighting supplies the attributes; later ones are not mixed in
    assert b["attributes"]["reserve_in_usd"] == "45678.9"
    assert set(a) == ROW_KEYS and a["ts"] == TS and a["network"] == "base"


def test_dedupe_ignores_address_case_and_keeps_best_rank_in_a_source():
    p = load_fixture("trending_p1.json")
    upper = json.loads(json.dumps(p))
    upper["data"][1]["attributes"]["address"] = addr("b01").upper().replace("0X", "0x")
    rows = L.merge([("trending", 2, p), ("trending", 1, upper)], TS)
    # page 2 holds b01 at 21 and b02 at 22; page 1 holds b01 at 1 and again,
    # upper-cased, at 2. One row each, b01 at its best rank.
    assert len(rows) == 2
    first = next(r for r in rows if r["pool"].lower() == addr("b01"))
    assert first["ranks"] == {"trending": 1}
    assert first["sources"] == ["trending"]


# ------------------------------------------------------------- a full run

def test_run_writes_gz_meta_and_latest(run):
    code, out = run()
    assert code == 0
    day = out / "2026-10-21"
    rows = read_gz(day / "140509.jsonl.gz")
    assert len(rows) == 4 and all(set(r) == ROW_KEYS for r in rows)

    meta = json.loads((day / "140509.meta.json").read_text())
    assert set(meta) == META_KEYS
    assert meta["ts"] == TS
    assert meta["calls"] == 12 and meta["ok"] == 12 and meta["errors"] == {}
    assert meta["pools_written"] == 4
    assert [u["path"] for u in meta["universe"]] == FIXED + [new_path(1), new_path(2)]
    assert meta["script_version"] == L.script_version()
    # new_pools page 1 holds two pools: page 2 is still fetched, then short
    assert meta["new_paging"] == {
        "pages": 2, "stop": "short", "overlap": False, "prev_file": None,
        "prev_unreadable": None, "prev_new_pools": 0, "oldest_created_at": "2026-10-20T08:00:00Z",
        "newest_created_at": "2026-10-20T08:00:00Z"}

    latest = json.loads((out / "latest.json").read_text())
    assert set(latest) == {"generated_at", "network", "pools_written", "rows"}
    assert latest["generated_at"] == TS and latest["pools_written"] == 4


def test_latest_rows_hold_only_the_listed_fields_copied_as_is(run):
    _, out = run()
    latest = json.loads((out / "latest.json").read_text())
    rows = {r["pool"]: r for r in latest["rows"]}
    assert all(set(r) == LATEST_ROW_KEYS for r in rows.values())
    a = rows[addr("b01")]
    assert a == {
        "pool": addr("b01"), "sources": ["trending", "new"],
        "base_token_address": addr("a01"), "base_token_symbol": "AAA",
        "base_token_name": "Synthetic A", "dex_id": "uniswap_v3",
        "base_token_price_usd": "1.2345", "reserve_in_usd": "45678.9",
        "fdv_usd": "1234567.8", "market_cap_usd": None,
        "volume_usd_h24": "34567.8",
        "transactions_h24": {"buys": 410, "sells": 380, "buyers": 120, "sellers": 95},
        "price_change_percentage_h24": "-5.6",
        "pool_created_at": "2026-10-20T08:00:00Z"}
    d = rows[addr("b04")]
    assert d["dex_id"] == "uniswap_v4"
    assert all(d[k] is None for k in LATEST_ROW_KEYS - {"pool", "sources", "dex_id"})


def test_latest_stays_under_256kb_at_full_universe():
    # 20 pages of 20 (5 + 5 + new_pools at its cap of 10), no overlap: the
    # most rows a run can produce.
    item = load_fixture("trending_p1.json")["data"][0]
    tok = load_fixture("trending_p1.json")["included"][0]
    tok["attributes"]["name"] = "N" * 60
    pages = []
    for n in range(20):
        data = []
        for i in range(20):
            it = json.loads(json.dumps(item))
            it["attributes"]["address"] = addr("f%03d%02d" % (n, i))
            data.append(it)
        pages.append(("trending", n + 1, {"data": data, "included": [tok]}))
    rows = L.merge(pages, TS)
    assert len(rows) == 400
    body = json.dumps({"generated_at": TS, "network": "base", "pools_written": 400,
                       "rows": [L.latest_row(r) for r in rows]},
                      separators=(",", ":"))
    assert L.LATEST_MAX_BYTES == 256 * 1024
    assert len(body.encode()) < L.LATEST_MAX_BYTES


def test_calls_are_spaced(run, sleeps):
    run()
    assert sleeps == [2.5] * 11


def test_a_run_file_is_never_rewritten(run):
    run()
    with pytest.raises(FileExistsError):
        run()


def test_partial_failure_is_recorded_and_exits_zero(run):
    def flaky(path):
        if "new_pools" in path:
            raise http_error(429)
        return fixture_get(path)
    code, out = run(flaky)
    meta = json.loads((out / "2026-10-21" / "140509.meta.json").read_text())
    assert code == 0
    assert meta["ok"] == 10 and meta["errors"] == {"429": 2}
    assert meta["pools_written"] == 3
    assert meta["new_paging"]["pages"] == 2 and meta["new_paging"]["stop"] == "error"
    assert meta["new_paging"]["oldest_created_at"] is None
    assert meta["new_paging"]["newest_created_at"] is None


# ------------------------------------------------------------- new_pools paging

def test_stop_overlap(run, tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/130509.jsonl.gz",
               [(addr("c0305").upper().replace("0X", "0x"), ["trending", "new"]),
                (addr("c0001"), ["new"])])
    requested = []
    code, _ = run(paging_get({}, requested=requested))
    meta = meta_of(out)
    assert code == 0
    assert meta["new_paging"]["pages"] == 3 and meta["new_paging"]["stop"] == "overlap"
    assert meta["new_paging"]["overlap"] is True
    assert meta["new_paging"]["prev_new_pools"] == 2
    assert new_path(4) not in requested
    assert meta["calls"] == 13 and meta["ok"] == 13


def test_overlap_on_page_one_still_fetches_page_two(run, tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/130509.jsonl.gz", [(addr("c0103"), ["new"])])
    requested = []
    run(paging_get({}, requested=requested))
    paging = meta_of(out)["new_paging"]
    assert paging["pages"] == 2 and paging["stop"] == "overlap" and paging["overlap"]
    assert requested[-2:] == [new_path(1), new_path(2)]


def test_stop_short(run, tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/130509.jsonl.gz", [(addr("dead"), ["new"])])
    run(paging_get({4: new_page(4, 19)}))
    meta = meta_of(out)
    assert meta["new_paging"]["pages"] == 4 and meta["new_paging"]["stop"] == "short"
    assert meta["new_paging"]["overlap"] is False
    assert meta["calls"] == 14 and meta["ok"] == 14


def test_stop_short_without_previous_run_is_short(run, tmp_path):
    run(paging_get({3: {"data": []}}))
    paging = meta_of(tmp_path / "base")["new_paging"]
    assert paging["pages"] == 3 and paging["stop"] == "short"
    assert paging["prev_file"] is None


def test_stop_error(run, tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/130509.jsonl.gz", [(addr("dead"), ["new"])])
    requested = []
    code, _ = run(paging_get({}, fail={3}, requested=requested))
    meta = meta_of(out)
    assert code == 0
    assert meta["new_paging"]["pages"] == 3 and meta["new_paging"]["stop"] == "error"
    assert meta["errors"] == {"503": 1}
    assert meta["calls"] == 13 and meta["ok"] == 12
    assert requested[-1] == new_path(3)


def test_error_on_page_one_still_fetches_page_two(run, tmp_path):
    requested = []
    run(paging_get({}, fail={1}, requested=requested))
    meta = meta_of(tmp_path / "base")
    assert meta["new_paging"]["pages"] == 2 and meta["new_paging"]["stop"] == "error"
    assert requested[-1] == new_path(2)
    assert meta["calls"] == 12 and meta["ok"] == 11


def test_stop_cap(run, tmp_path, sleeps):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/130509.jsonl.gz", [(addr("dead"), ["new"])])
    run(paging_get({}))
    meta = meta_of(out)
    assert meta["new_paging"]["pages"] == 10 and meta["new_paging"]["stop"] == "cap"
    assert meta["calls"] == 20 and meta["ok"] == 20
    # b01..b03 from the fixed fixtures, 200 synthetic new pools
    assert meta["pools_written"] == 3 + 200
    assert sleeps == [2.5] * 19


def test_stop_no_previous(run, tmp_path):
    run(paging_get({}))
    meta = meta_of(tmp_path / "base")
    assert meta["new_paging"] == {
        "pages": 10, "stop": "no_previous", "overlap": False, "prev_file": None,
        "prev_unreadable": None, "prev_new_pools": 0, "oldest_created_at": "2026-10-21T03:40:00Z",
        "newest_created_at": "2026-10-21T12:59:00Z"}
    assert meta["calls"] == 20


def test_unreadable_previous_run_is_no_previous(run, tmp_path):
    out = tmp_path / "base"
    bad = out / "2026-10-21" / "130509.jsonl.gz"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"not gzip")
    run(paging_get({}))
    paging = meta_of(out)["new_paging"]
    assert paging["stop"] == "no_previous" and paging["pages"] == 10
    assert paging["prev_file"] is None
    assert paging["prev_unreadable"] == str(bad)
    assert paging["prev_new_pools"] == 0


def test_readable_previous_run_has_no_prev_unreadable(run, tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-21/120000.jsonl.gz", [(addr("dead"), ["new"])])
    run(paging_get({}))
    assert meta_of(out)["new_paging"]["prev_unreadable"] is None


def test_previous_run_is_newest_earlier_file_and_counts_only_new(tmp_path):
    out = tmp_path / "base"
    write_prev(out, "2026-10-20/235959.jsonl.gz", [(addr("1"), ["new"])])
    want = write_prev(out, "2026-10-21/130509.jsonl.gz",
                      [(addr("2"), ["new"]), (addr("3"), ["trending"]),
                       (addr("4"), ["top_volume", "new"])])
    write_prev(out, "2026-10-21/150000.jsonl.gz", [(addr("5"), ["new"])])
    own = str(out / "2026-10-21" / "140509.jsonl.gz")
    path, addrs, bad = L.previous_run(str(out), own)
    assert path == str(want) and bad is None
    assert addrs == {addr("2"), addr("4")}
    assert L.previous_run(str(tmp_path / "missing"), own) == (None, None, None)


def test_prev_file_is_recorded_as_given_outside_the_repo(run, tmp_path):
    out = tmp_path / "base"
    p = write_prev(out, "2026-10-21/130509.jsonl.gz", [(addr("c0201"), ["new"])])
    run(paging_get({}))
    assert meta_of(out)["new_paging"]["prev_file"] == str(p)


def test_created_span_picks_by_parsed_time_and_keeps_raw_strings():
    def row(created, sources=("new",)):
        return {"sources": list(sources),
                "attributes": {"pool_created_at": created}}
    rows = [row("2026-10-21T10:00:00Z"),
            row("2026-10-21T09:30:00+00:00"),
            row("2026-10-21T12:00:00.123Z"),
            row("2026-10-21T13:00:00+02:00"),       # 11:00 UTC
            row("not a time"), row(None), row(12345),
            row("2026-10-22T00:00:00Z", sources=("trending",))]
    assert L.created_span(rows) == ("2026-10-21T09:30:00+00:00",
                                    "2026-10-21T12:00:00.123Z")
    assert L.created_span([row("garbage")]) == (None, None)
    assert L.created_span([]) == (None, None)


def test_repo_path_is_relative_to_the_repo_root():
    p = os.path.join(L.ROOT, "data", "base", "2026-10-21", "130509.jsonl.gz")
    assert L.repo_path(p) == "data/base/2026-10-21/130509.jsonl.gz"


def test_new_pools_ranks_continue_across_pages(run, tmp_path):
    run(paging_get({3: new_page(3, 5)}))
    rows = {r["pool"]: r for r in read_gz(tmp_path / "base" / "2026-10-21" / "140509.jsonl.gz")}
    assert rows[addr("c0100")]["ranks"] == {"new": 1}
    assert rows[addr("c0219")]["ranks"] == {"new": 40}
    assert rows[addr("c0300")]["ranks"] == {"new": 41}
    assert rows[addr("c0304")]["ranks"] == {"new": 45}


# ------------------------------------------------------------- all fail

def test_all_fail_writes_meta_and_exits_one(run):
    def down(path):
        raise http_error(503)
    code, out = run(down)
    assert code == 1
    day = out / "2026-10-21"
    meta = json.loads((day / "140509.meta.json").read_text())
    assert set(meta) == META_KEYS
    assert meta["ok"] == 0 and meta["calls"] == 12
    assert meta["errors"] == {"503": 12} and meta["pools_written"] == 0
    assert not (day / "140509.jsonl.gz").exists()
    assert not (out / "latest.json").exists()


def test_network_errors_are_counted_by_class(run):
    def offline(path):
        raise urllib.error.URLError("no route")
    code, out = run(offline)
    meta = json.loads((out / "2026-10-21" / "140509.meta.json").read_text())
    assert code == 1 and meta["errors"] == {"URLError": 12}


# ------------------------------------------------------------- get()

class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def scripted_urlopen(monkeypatch, script):
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        step = script.pop(0)
        if isinstance(step, int):
            raise http_error(step)
        return FakeResponse(json.dumps(step).encode())
    monkeypatch.setattr(L.urllib.request, "urlopen", urlopen)
    return seen


def test_get_retries_5xx_and_429_with_backoff(monkeypatch, sleeps):
    seen = scripted_urlopen(monkeypatch, [502, 429, {"data": []}])
    assert L.get("/x") == {"data": []}
    assert sleeps == [20, 40]
    assert seen == [L.BASE + "/x"] * 3


def test_get_does_not_retry_4xx(monkeypatch, sleeps):
    scripted_urlopen(monkeypatch, [404])
    with pytest.raises(urllib.error.HTTPError):
        L.get("/x")
    assert sleeps == []


def test_get_raises_after_last_try(monkeypatch, sleeps):
    scripted_urlopen(monkeypatch, [503, 503, 503, 503])
    with pytest.raises(urllib.error.HTTPError) as e:
        L.get("/x")
    assert e.value.code == 503 and sleeps == [20, 40, 60]


# ------------------------------------------------------------- version

@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_script_version_matches_git_hash_object():
    out = subprocess.run(["git", "hash-object", L.__file__],
                         capture_output=True, text=True, check=True)
    assert L.script_version() == out.stdout.strip()
