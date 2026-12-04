# Changes

Dated record of changes to what this repo logs. The universe changes only with
the owner's approval and a line here.

- 2026-10-21: Initial universe for network `base`: trending_pools pages 1-5,
  pools pages 1-5 with sort=h24_volume_usd_desc, new_pools pages 1-2, all with
  include=base_token,quote_token,dex. The sort value is UNVERIFIED until the
  first run's meta file shows those five calls succeeding.
  The sort value h24_volume_usd_desc is documented for CoinGecko's
  /onchain/networks/{network}/pools (20 per page, max 10 pages on non-paid
  plans); assumed identical on api.geckoterminal.com until the first Actions
  run.
- 2026-12-04 (owner decision): evidence rule, one route only. Rows whose
  run ts is after a test's registration time in Zirqo-Dev/signal-log's test
  ledger may count as evidence for that test, read through
  Zirqo-Dev/signal-log and nowhere else. Every row from before signal-log's
  go-live (its first live hourly ingest), and anything built from those rows,
  backfill included, is practice data only and is never evidence. No other
  repo or hypothesis may use this data as evidence.
- 2026-12-04 (owner decision): new_pools is no longer fixed at pages 1-2.
  Each run pages it from page 1 (at least 2 pages, at most 10) until a page
  contains a pool address from the previous run's new pools, comes back
  short, or fails. trending and top_volume are unchanged. Each meta file
  records new_paging: pages fetched, why paging stopped, and the
  pool_created_at span covered. Files before this line used the fixed 2 pages.
  latest.json's size warning moves from 200 KB to 256 KB, since a 10-page
  run can reach about 400 rows.
