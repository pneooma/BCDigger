# Tests

Offline unit tests for the backend's pure / parsing logic (`app/api.py`,
`app/dig.py`, `app/feed.py`, `app/store.py`). Standard library only — no pip
installs. Run from the project root:

```bash
python3 -m unittest discover tests        # add -v for per-test output
```

- **No network.** `tests/_support.py` replaces `urllib.request.urlopen` with a
  function that raises, neutralizes the rate limiter, and puts `app/` on
  `sys.path`. Bandcamp responses are fabricated fixtures (including malformed /
  missing fields) fed in by patching `api.*` functions or `urlopen`.
- **No real database.** Store tests point `store` at a temp SQLite file per test
  and never touch `~/Library/Application Support/BandcampBot/digger.db`.
- **Known bugs** are marked `@unittest.expectedFailure` with a `KNOWN BUG/GAP`
  comment. When one gets fixed the run reports an "unexpected success" — delete
  the decorator then.
- Tests target public behaviour (return shapes, ranking, filtering), not
  internals, so they should survive refactors of the modules under test.
