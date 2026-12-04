#!/usr/bin/env python3
"""Log raw GeckoTerminal pool snapshots for Base. Raw only.

One run fetches the universe of pool-list pages, dedupes the pools by
address and writes them as they came: the pool's attributes verbatim, the ids
it points at, and the included token objects verbatim. Nothing is scored,
tiered, filtered or derived. Anything that wants a number computed from these
rows computes it downstream, from the files, where it can be redone.

The universe: trending_pools pages 1-5 and pools (by 24h volume) pages 1-5,
fixed, then new_pools last. new_pools is paged from page 1, at least 2 pages
and at most 10. After each page from page 2 on, paging stops at the first of:
  overlap      a pool address on any new_pools page so far (compared
               lower-case) is among the previous run's rows whose sources
               include "new"
  short        the page returned fewer than 20 pools
  error        the page failed after get()'s retries
  cap          page 10 was fetched
  no_previous  page 10 was fetched and there was no readable previous run
A page-1 overlap, short page or error is recorded and stops paging after page
2. The previous run is the newest data/base/YYYY-MM-DD/HHMMSS.jsonl.gz on disk
earlier than this run's own file, read from disk. Address overlap only: no
rule uses pool_created_at or list order.

Per run:
  data/base/YYYY-MM-DD/HHMMSS.jsonl.gz   one row per pool, never rewritten
  data/base/YYYY-MM-DD/HHMMSS.meta.json  what was asked, what came back
  data/base/latest.json                  a small copy for a dashboard tab,
                                         overwritten every run

Exits 1 when every call failed, after writing the meta file, so the run goes
red and the failure is still on disk. A partial failure exits 0: the meta
file's ok and errors say what was missed.
"""
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

NETWORK = "base"
BASE = "https://api.geckoterminal.com/api/v2"
HEADERS = {"Accept": "application/json;version=20230302",
           "User-Agent": "scout-raw-data/0.1"}
INCLUDE = "base_token,quote_token,dex"
SPACING_S = 2.5          # between calls, as in a sibling project's collector
OUT_DIR = "data/base"

# The universe. Changing it changes what every later file means, so it moves
# only with the owner's approval and a dated line in docs/CHANGES.md.
#
# trending and top_volume fetch a fixed number of pages, first. new fetches
# between NEW_MIN_PAGES and NEW_MAX_PAGES pages, last, and stops at the first
# page (from page 2 on) that overlaps the previous run's new pools, comes back
# short, or fails; see the module docstring and fetch_new().
#
# UNVERIFIED: sort=h24_volume_usd_desc on /pools. A sibling project never calls
# /pools, and neither the API nor its docs were reachable from the authoring
# environment. If the value is rejected, the meta file's errors will show a
# 4xx for those five calls on the first run.
UNIVERSE = (
    # (source, path, pages, extra query); pages is (min, max) for new
    ("trending",   f"/networks/{NETWORK}/trending_pools", 5,       ""),
    ("top_volume", f"/networks/{NETWORK}/pools",          5,       "&sort=h24_volume_usd_desc"),
    ("new",        f"/networks/{NETWORK}/new_pools",      (2, 10), ""),
)
NEW_SOURCE = "new"
NEW_MIN_PAGES, NEW_MAX_PAGES = UNIVERSE[2][2]

# GeckoTerminal's page size. A rank is (page - 1) * PAGE_SIZE + position, so
# a failed page leaves a gap in the ranks rather than shifting every later
# pool up by twenty.
PAGE_SIZE = 20

LATEST_MAX_BYTES = 256 * 1024   # warn-only; a 10-page new_pools run can reach ~400 rows


def call_path(source, page):
    """The request path for one page of one source."""
    for s, path, _, extra in UNIVERSE:
        if s == source:
            return f"{path}?page={page}{extra}&include={INCLUDE}"
    raise KeyError(source)


def universe_calls():
    """-> [(source, page, path)] for the fixed sources, in fetch order.
    new_pools is not listed: its pages are decided while fetching."""
    return [(source, page, call_path(source, page))
            for source, _, pages, _ in UNIVERSE
            if isinstance(pages, int)
            for page in range(1, pages + 1)]


def script_version(path=__file__):
    """git hash-object of this file, computed without git."""
    with open(path, "rb") as fh:
        body = fh.read()
    return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()


def get(path, tries=4):
    """collect.py's get(), retrying 5xx as well as 429. Backoff 20s, 40s,
    60s; the last failure is raised for the caller to count."""
    for i in range(tries):
        try:
            req = urllib.request.Request(BASE + path, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            retryable = e.code == 429 or 500 <= e.code < 600
            if not retryable or i == tries - 1:
                raise
            wait = 20 * (i + 1)
            print(f"  {e.code} on {path}, retrying in {wait}s")
            time.sleep(wait)


def error_key(e):
    """The status code for an HTTP error, else the exception's class name."""
    return str(e.code) if isinstance(e, urllib.error.HTTPError) else type(e).__name__


# ------------------------------------------------------------- parsing

def _rel_id(rel, key):
    return ((rel.get(key) or {}).get("data") or {}).get("id")


def _included(payload):
    """{(type, id): attributes} for the response's included[] objects."""
    out = {}
    for item in payload.get("included") or []:
        if isinstance(item, dict) and item.get("id"):
            out[(item.get("type"), item["id"])] = item.get("attributes")
    return out


def pool_address(item):
    """attributes.address, falling back to the id's part after the network
    prefix ("base_0x..."). None when the item carries neither."""
    addr = (item.get("attributes") or {}).get("address")
    if addr:
        return addr
    pid = item.get("id") or ""
    return pid.split("_", 1)[1] if "_" in pid else None


def parse_payload(payload, page):
    """-> [(address, rank, row)] for one page, rows without ts/sources/ranks."""
    inc = _included(payload)
    out = []
    for i, item in enumerate(payload.get("data") or []):
        addr = pool_address(item)
        if not addr:
            print(f"WARN page {page} item {i}: no pool address, not written")
            continue
        rel = item.get("relationships") or {}
        ids = {k: _rel_id(rel, k) for k in ("base_token", "quote_token", "dex")}
        out.append((addr, (page - 1) * PAGE_SIZE + i + 1, {
            "pool": addr,
            "attributes": item.get("attributes"),
            "relationships": ids,
            "base_token_attr": inc.get(("token", ids["base_token"])),
            "quote_token_attr": inc.get(("token", ids["quote_token"])),
        }))
    return out


def merge(pages, ts):
    """Dedupe pages from every source into one row per pool.

    `pages` is [(source, page, payload)] in fetch order. The first sighting
    supplies attributes; every later one adds its source and its rank. Within
    one source the best (lowest) rank is kept.
    """
    rows, order = {}, []
    for source, page, payload in pages:
        for addr, rank, parsed in parse_payload(payload, page):
            key = addr.lower()
            row = rows.get(key)
            if row is None:
                row = {"ts": ts, "network": NETWORK, "pool": parsed["pool"],
                       "sources": [], "ranks": {},
                       "attributes": parsed["attributes"],
                       "relationships": parsed["relationships"],
                       "base_token_attr": parsed["base_token_attr"],
                       "quote_token_attr": parsed["quote_token_attr"]}
                rows[key] = row
                order.append(key)
            if source not in row["sources"]:
                row["sources"].append(source)
            if source not in row["ranks"] or rank < row["ranks"][source]:
                row["ranks"][source] = rank
    return [rows[k] for k in order]


def latest_row(row):
    """The dashboard copy: these fields only, as-is, null when missing."""
    a = row.get("attributes") or {}
    bt = row.get("base_token_attr") or {}
    return {
        "pool": row.get("pool"),
        "sources": row.get("sources"),
        "base_token_address": bt.get("address"),
        "base_token_symbol": bt.get("symbol"),
        "base_token_name": bt.get("name"),
        "dex_id": (row.get("relationships") or {}).get("dex"),
        "base_token_price_usd": a.get("base_token_price_usd"),
        "reserve_in_usd": a.get("reserve_in_usd"),
        "fdv_usd": a.get("fdv_usd"),
        "market_cap_usd": a.get("market_cap_usd"),
        "volume_usd_h24": (a.get("volume_usd") or {}).get("h24"),
        "transactions_h24": (a.get("transactions") or {}).get("h24"),
        "price_change_percentage_h24": (a.get("price_change_percentage") or {}).get("h24"),
        "pool_created_at": a.get("pool_created_at"),
    }


# ------------------------------------------------------------- new_pools paging

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def repo_path(path):
    """path relative to the repo root when it lies inside it, else as given."""
    rel = os.path.relpath(os.path.abspath(path), ROOT)
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return path
    return rel.replace(os.sep, "/")


def previous_run(out_dir, own_gz):
    """-> (path, {lower-case address}, unreadable) for the newest run file on
    disk that is earlier than own_gz, the addresses being its rows whose
    sources include "new".

    (None, None, None) when there is no such file; (None, None, path) when
    the newest one exists but cannot be read. Paths are
    YYYY-MM-DD/HHMMSS.jsonl.gz under out_dir, so they sort chronologically.
    """
    own = os.path.relpath(own_gz, out_dir).replace(os.sep, "/")
    try:
        found = []
        for day in os.listdir(out_dir):
            d = os.path.join(out_dir, day)
            if not os.path.isdir(d):
                continue
            for name in os.listdir(d):
                rel = f"{day}/{name}"
                if name.endswith(".jsonl.gz") and rel < own:
                    found.append(rel)
    except OSError as e:
        print(f"WARN cannot list {out_dir}: {type(e).__name__}: {e}")
        return None, None, None
    if not found:
        return None, None, None
    path = os.path.join(out_dir, *max(found).split("/"))
    try:
        addrs = set()
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                row = json.loads(line)
                if NEW_SOURCE in (row.get("sources") or []):
                    addrs.add(row["pool"].lower())
        return path, addrs, None
    except Exception as e:
        print(f"WARN previous run {path} not readable: {type(e).__name__}: {e}")
        return None, None, path


def page_addresses(payload):
    return {a.lower() for a in map(pool_address, payload.get("data") or [])
            if isinstance(a, str) and a}


def fetch_new(fetch, prev_addrs):
    """Page new_pools from page 1 until the stop rule fires.

    `fetch(source, page)` returns the payload, or None when the page failed.
    `prev_addrs` is the previous run's new pool addresses, None when there is
    no readable previous run. -> (pages, stop, overlap).
    """
    overlap = short = error = False
    for page in range(1, NEW_MAX_PAGES + 1):
        payload = fetch(NEW_SOURCE, page)
        if payload is None:
            error = True
        else:
            if prev_addrs and page_addresses(payload) & prev_addrs:
                overlap = True
            if len(payload.get("data") or []) < PAGE_SIZE:
                short = True
        if page < NEW_MIN_PAGES:
            continue           # page-1 findings stop paging after page 2
        if overlap:
            return page, "overlap", overlap
        if short:
            return page, "short", overlap
        if error:
            return page, "error", overlap
        if page == NEW_MAX_PAGES:
            return page, "cap" if prev_addrs is not None else "no_previous", overlap


def parse_ts(value):
    """An ISO 8601 timestamp ("Z" allowed) as an aware datetime, None when it
    does not parse. A value without an offset is taken as UTC."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def created_span(rows):
    """(oldest, newest) pool_created_at over the rows whose sources include
    "new", chosen by parsed time and returned as the raw strings; values that
    do not parse are skipped. (None, None) when none parse."""
    vals = []
    for r in rows:
        if NEW_SOURCE in r["sources"]:
            raw = (r.get("attributes") or {}).get("pool_created_at")
            dt = parse_ts(raw)
            if dt is not None:
                vals.append((dt, raw))
    if not vals:
        return None, None
    return min(vals, key=lambda v: v[0])[1], max(vals, key=lambda v: v[0])[1]


# ------------------------------------------------------------- writing

def write_rows(path, rows):
    # "x": a run's file is never rewritten. A second run in the same second
    # fails loudly instead of replacing the first.
    with gzip.open(path, "xt", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def write_json(path, obj, indent=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=indent, separators=None if indent else (",", ":"))
        fh.write("\n")
    os.replace(tmp, path)


def main(out_dir=OUT_DIR, now=None):
    start = time.monotonic()
    now = now or datetime.now(timezone.utc)
    ts = now.isoformat(timespec="seconds")
    day = os.path.join(out_dir, now.strftime("%Y-%m-%d"))
    stem = os.path.join(day, now.strftime("%H%M%S"))
    prev_path, prev_addrs, prev_bad = previous_run(out_dir, stem + ".jsonl.gz")

    calls, pages, errors = [], [], {}

    def fetch(source, page):
        path = call_path(source, page)
        if calls:
            time.sleep(SPACING_S)
        calls.append((source, page, path))
        try:
            payload = get(path)
        except Exception as e:
            key = error_key(e)
            errors[key] = errors.get(key, 0) + 1
            print(f"WARN {path}: {type(e).__name__}: {e}")
            return None
        payload = payload if isinstance(payload, dict) else {}
        pages.append((source, page, payload))
        return payload

    for source, page, _ in universe_calls():
        fetch(source, page)
    new_pages, stop, overlap = fetch_new(fetch, prev_addrs)
    ok = len(pages)

    rows = merge(pages, ts)
    oldest, newest = created_span(rows)
    os.makedirs(day, exist_ok=True)

    if ok:
        write_rows(stem + ".jsonl.gz", rows)
        latest = {"generated_at": ts, "network": NETWORK,
                  "pools_written": len(rows),
                  "rows": [latest_row(r) for r in rows]}
        latest_path = os.path.join(out_dir, "latest.json")
        write_json(latest_path, latest)
        size = os.path.getsize(latest_path)
        print(f"latest.json: {size} bytes")
        if size > LATEST_MAX_BYTES:
            print(f"WARN latest.json is over {LATEST_MAX_BYTES} bytes")

    meta = {
        "ts": ts,
        "script_version": script_version(),
        "universe": [{"source": s, "page": p, "path": path} for s, p, path in calls],
        "calls": len(calls),
        "ok": ok,
        "errors": errors,
        "pools_written": len(rows) if ok else 0,
        "new_paging": {
            "pages": new_pages,
            "stop": stop,
            "overlap": overlap,
            "prev_file": repo_path(prev_path) if prev_path else None,
            "prev_unreadable": repo_path(prev_bad) if prev_bad else None,
            "prev_new_pools": len(prev_addrs) if prev_addrs else 0,
            "oldest_created_at": oldest,
            "newest_created_at": newest,
        },
        "duration_s": round(time.monotonic() - start, 1),
    }
    write_json(stem + ".meta.json", meta, indent=2)

    print(f"{ok}/{len(calls)} calls ok, {meta['pools_written']} pools, "
          f"errors {errors or 'none'}; new_pools {new_pages} pages, stop {stop}")
    if not ok:
        print("every call failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
