# Tests

Offline unit tests for the backend (433 tests). They use the standard library
only, so there is nothing to pip install. Run them from `backend/`:

```bash
python3 -m unittest discover tests        # add -v for per-test output
python3 -m unittest discover tests -p test_carts.py   # one file
```

| File | Covers |
| --- | --- |
| `test_api.py` | `api.py`: parsers, normalisers, `_request` retries / cache / gzip |
| `test_bandcamp_bot.py` | `bandcamp_bot.search_page` paging, interrupted scans, HTTP retries |
| `test_ratelimit.py` | shared rate limiter: 429 cool-down, background priority |
| `test_net_budget.py` | request budget: background budgets, 429 / 403 pauses, context in worker threads, persistent server caches (price checks, tracklists, My Feed badge, Fan Feed per-fan refresh, avatar lookup), `/api/debug/net` |
| `test_feed.py` | `feed.py` helpers + an end-to-end `build_feed` |
| `test_discovery.py` | For You seeded by likes / playlists, `why` reasons, `/api/smartfeed` |
| `test_dig.py` | `dig.py`: My Feed, supporters, fan crates, supporter radio |
| `test_freefinds.py` | `freefinds.py`: packs, mass-upload filter, back-in-time paging, seen memory |
| `test_tags.py` | genre tags + release year on every release response |
| `test_exclusions.py` | "Not for me" artist exclusions |
| `test_likes_streams.py` | per-track likes, track wishlisting, expired stream URLs (410) |
| `test_follow_folders.py` | `/api/folders` and `/api/follows` |
| `test_carts.py` | multiple in-app carts (`/api/cart`) |
| `test_bccart.py` | `bccart.py` + `/api/cart/bandcamp` (Buy on Bandcamp) |
| `test_downloader.py` | `downloader.py`: queue, HQ / LQ jobs, files, tagging |
| `test_store.py` | `store.py` (SQLite tags, events, migrations) |
| `test_server.py` | `server.py` HTTP layer: static caching, keep-alive, registries |
| `test_platform_hooks.py` | `platform_hooks.py`: paths, `install()` overrides, secrets |

## Isolation

Every test module starts with `import _support`. `tests/_support.py` does this:

- **Temp data dir.** It points `BCD_SUPPORT_DIR` and `BCD_DOWNLOAD_DIR` at a fresh
  `bcd-tests-*` temp folder *before* any app module is imported. Config, session,
  carts, the SQLite DB and downloads therefore never touch your real
  `~/Library/Application Support/BandcampBot`. Store tests also use their own
  temp SQLite file per test.
- **No network.** It replaces `urllib.request.urlopen` with a function that
  raises, so a call that isn't mocked fails loudly instead of reaching Bandcamp.
  Bandcamp responses are fabricated fixtures (including malformed or missing
  fields), fed in by patching `api.*` / `bot.*` functions, injecting a fake
  `fetch`, or patching `urlopen`.
- **No persistent cache.** It switches `netcache` (the on-disk cache of Bandcamp
  answers) off, so nothing carries from one test to the next; tests of
  persistence turn it on and clear it themselves.
- **No sleeping.** It swaps the shared rate limiter for a no-op and stubs
  `bandcamp_bot._backoff`. `test_api` patches `time.sleep` for `api._request`
  retries.
- It puts `backend/` and `backend/app/` on `sys.path`, because the app modules
  import each other as top-level names.

Tests check public behaviour (return shapes, ranking, filtering, HTTP responses)
rather than internals, so refactors of the modules shouldn't break them. If a
known bug is ever pinned with `@unittest.expectedFailure`, add a
`KNOWN BUG` comment. Once the bug is fixed, the run reports an "unexpected
success"; delete the decorator then. There are none at the moment.
