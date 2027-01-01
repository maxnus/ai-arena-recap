# AI Arena Recap — agent guide

Website that aggregates StarCraft 2 bot-vs-bot match data from
[aiarena.net](https://aiarena.net) into a local SQLite DB and serves a
dashboard. The site stays usable when the upstream API is down (except for
direct replay downloads from S3).

## Seasons

Every page is scoped to one competition ("season"). The un-prefixed URLs serve
the tracked one (`settings.competition_id`); every other competition in the DB
stays browsable under `/s/<slug>/` (`/s/2026-season-1/bots/123`). `SeasonMiddleware`
strips that prefix before routing and puts the resolved season in a ContextVar,
so route/query code just calls `season.cid()` — see `web/season.py`.

Two rules follow from that, and breaking either is the classic season bug:

- Never read `settings.competition_id` in `web/` — use `season.cid()`, or the
  page silently shows the live season's numbers under an archived URL.
- Never filter on `CompetitionParticipation.active` directly — use
  `season.ladder_filter()` / `season.ladder_sql()`. aiarena flips *every*
  participation to `active = 0` when a competition closes (this emptied the live
  ladder at the 2026 Season 1 rollover), so closed seasons fall back to final
  division placement (`division_num > 0`).

Internal links must carry `season_base` (templates) or go through `seasonUrl()`
(JS), otherwise a click inside an archived season jumps back to the live one.

**Season rollover runbook.** When aiarena closes a season it opens the next one
the same day. The sync logs a warning naming the new competition and `/healthz`
reports `competition_closed: true`; the site keeps serving the finished season's
final standings until someone acts. To switch over, point `competition_id` at
the new competition (code default or `COMPETITION_ID` in the VPS `.env`) — the
old one becomes an archived season automatically, no data migration.

## Pages

- **Ladder** (`/`) — current competition ranking with ELO, division, W/L/T/crash,
  and per-bot win-rate columns. AG Grid table.
- **Bot detail** (`/bots/{id}`) — author, race, type, status, ELO history chart
  (mean per round + rank trace), per-opponent-race win rates, recent matchups
  table, paginated match history with the bot's and its opponent's tags.
- **Match detail** (`/matches/{id}`) — bots, duration, replay download button,
  match tags grouped by tagger, recent head-to-head between the same two bots.

## Layout

- `src/ai_arena_recap/`
  - `models.py` — SQLModel tables (Bot, Competition, CompetitionParticipation,
    Round, Map, Match, MatchParticipation, MatchTag).
  - `config.py` — pydantic-settings, reads `.env`. `aiarena_api_token` is
    required; everything else has defaults.
  - `db.py` — SQLite engine + `init_db()`.
  - `api_client.py` — `new_client()`, the
    [aiarena-api](https://github.com/maxnus/aiarena-api) client configured
    from settings. Retry/backoff, pacing, paging and the bulk participation
    pager live in that package, installed from PyPI: change them there and
    release it, then take the new version with
    `uv lock --upgrade-package aiarena-api` (raising the lower bound in
    `pyproject.toml` if the recap needs it). CI and the deploy install with
    `uv sync --frozen`, which follows `uv.lock` as it is, so a release the
    lock doesn't name never reaches the site.
  - `sync/` — incremental sync from the API into the DB. `runner.sync_all`
    is the entry point; called both by the scheduler and the `sync` CLI. It
    syncs the tracked competition plus any archived season due a refresh
    (daily); `sync --competition <id>` imports one season on its own.
    `replays.py` runs separately and caches recent replay files locally;
    `replay_archive.py` is the other half of that story (see **Replays**).
    `tags.py` (`backfill-tags -c <id>`) fills in match tags for matches
    stored before tags were kept; new matches get theirs from the round sync,
    which reads them off the same `/matches/?round=N` listing for free.
  - `web/`
    - `app.py` — FastAPI factory with lifespan-managed APScheduler, the
      page-view middleware and `SeasonMiddleware`.
    - `season.py` — resolves which competition a request is about (see
      **Seasons** above) and holds the ladder-membership predicate.
    - `routes/{ladder,bot,match,api}.py` — page + JSON endpoints.
    - `templates/` — Jinja2 (base, _macros, ladder, bot, match).
    - `static/` — `styles.css`, race SVGs, JS helpers.
  - `cli.py` — typer commands (`init-db`, `sync`, `backfill`, `backfill-tags`,
    `sync-replays`, `archive-replays`, `serve`, `probe-replay`).
- `tests/` — pytest with an in-memory SQLite fixture (`tests/conftest.py`
  monkey-patches the global engine so route handlers hit the test DB).
- `.github/workflows/ci.yml` — lint + test on push to main and on every PR.

## Replays

Two stores, and the difference matters:

- **Live cache** (`sync/replays.py`, `REPLAY_CACHE_ENABLED`) — a rolling
  `REPLAY_MAX_AGE_DAYS` window of the current season, flat in the replay root
  as `<match_id>.SC2Replay`, pruned every tick.
- **Season archive** (`sync/replay_archive.py`,
  `archive-replays -c <competition_id>`) — a closed season kept permanently, in
  `<replay_dir>/c<competition_id>/`. Aiarena deletes replays upstream after
  roughly a year (2025 Pre-Season 1 was 74% gone by Sept 2026), so this is a
  race against their cleanup.

The cleanup globs `*.SC2Replay` in the replay root and `glob` does not recurse,
so the archive is structurally out of its reach. Keep it that way: don't flatten
the layout, and don't switch the cleanup to `rglob`.

Both are served by `/matches/{id}/replay` via `find_local_replay`, which prefers
the live cache and falls back to the archive; a miss redirects to a freshly
signed S3 URL.

Sizing, measured on 2026 Season 1 (240k matches, 750-file sample): median replay
326 KB, mean ~1 MB, p90 2.1 MB, max 30 MB — about **220 GB** for a full season.
Step-limit ties average 9 MB and are ~27% of the bytes, so `--max-file-mb` buys a
lot of disk for few replays. `REPLAY_ARCHIVE_MAX_FILE_MB` defaults to 3, which
keeps ~95% of replays for ~118 GB; pass `--max-file-mb 0` for no cap.

Throttling is not optional. Listing hits aiarena's own Django box, which a
previous backfill degraded for two hours at ~26 requests/min; downloads hit their
S3 bucket, whose egress they pay for. Hence two separate limiters —
`--api-rate` (requests/min) and `--mb-per-second` (bandwidth) — and defaults in
`config.py` that are deliberately slow. Runs are resumable: files on disk are the
only state.

## Running locally

Project uses `uv` (see `uv.lock`). `pip install -e .` also works but the lock
file is the source of truth.

```powershell
uv sync --all-groups            # install deps incl. dev
uv run ai-arena-recap init-db   # create SQLite tables
uv run ai-arena-recap sync      # incremental sync from aiarena.net
uv run ai-arena-recap serve     # http://127.0.0.1:8000
```

A long-running dev server may already be on :8000 — check with
`curl http://127.0.0.1:8000/healthz` before starting another one. UI changes
should be loaded in a browser before claiming a task is done; if a real
browser is unavailable, fetch the rendered HTML with curl and verify the
relevant fragment.

## Testing & lint

```powershell
uv run pytest          # unit + integration tests against an in-memory DB
uv run ruff check src tests
```

Both commands run in CI. Keep them green.

Style notes the linter (ruff) is configured for:

- `line-length = 120`, `target-version = py311`.
- `E741` is disabled — `l` is used as the W/L/T loss-count alias throughout
  this codebase. Don't rename to "fix" it.

## CI

GitHub Actions runs lint and tests on every push to `main` and every PR
(see `.github/workflows/ci.yml`). It uses `uv sync --frozen`, so the lock
file must stay in sync with `pyproject.toml`.

**Agents must verify CI status after every push.** Don't tell the user a
push is done until CI has gone green. Workflow:

```powershell
# Right after git push:
& "C:\Program Files\GitHub CLI\gh.exe" run list --limit 1 --json databaseId,status,conclusion,headSha
# Then watch (blocks until completion):
& "C:\Program Files\GitHub CLI\gh.exe" run watch <id> --exit-status
# If failed, read the failing step's log:
& "C:\Program Files\GitHub CLI\gh.exe" run view <id> --log-failed
```

`gh` is installed via winget but not on PATH for non-interactive shells;
invoke the full path `C:\Program Files\GitHub CLI\gh.exe`. If CI fails,
fix the underlying issue (don't just rerun) and push again.

**Importing a past season.** Two routes, and the difference is one of scale:

- `sync --competition N --max-rounds 0` — final standings only, a few seconds.
  The ladder page is complete; match-derived things (ELO chart, match history,
  half the ranking cards) stay empty.
- `backfill --competition N --spread-hours 8` — everything, several hours. See
  `sync/backfill.py`: the live sync's one-request-per-match participation fetch
  is unusable at this scale, so the backfill pages `/match-participations/` by
  bot instead (the only filter that pages reliably to depth) and keeps the rows
  whose match is in scope. Pass several competitions in one call — each bot's
  career is then paged once rather than once per season.

  **Always pass `--spread-hours`, and size it for roughly 3 requests/min.**
  This is not politeness, it is the difference between working and not: at ~26
  requests/min the 2025 import degraded aiarena's participation endpoint over
  about two hours, losing bots to 502s, and it recovered a minute after we
  stopped. The same work at ~3/min ran seven hours with zero errors. Their
  public site stays fast either way, so cheap probes will not warn you — the
  signal is requests failing at progressively shallower offsets.

## Sync health

`/healthz` reports `last_sync` — `ok`, `error`, `seconds` and `age_seconds` for
the last tick that *finished*. Check it, not `competition_last_synced`:
`competition.last_synced` is written near the start of a tick, so a sync that
dies partway leaves every freshness timestamp looking healthy. That is exactly
how a `TypeError` in `archived_due` went unnoticed for five days while bot
metadata sat frozen behind a still-updating ladder.

Two rules follow from it:

- Datetimes come back from SQLite **naive**. Never compare one to an aware
  `utcnow()` in Python — build a naive cutoff (`.replace(tzinfo=None)`) and let
  SQL do the comparison.
- A pass over data that no longer changes (archived seasons) must not be able to
  skip the passes after it. Guard it, log the exception, carry on.

## Conventions

- The app reads from the local DB only — no live API calls in route handlers.
  All network I/O lives in `sync/`.
- Don't hold a DB session while waiting on the network, and don't query from an
  `async def` handler: run the lookup in the threadpool with its own
  `open_session()`, as `match_replay` does. Breaking both froze the whole site.
- Read the competition scope from `web.season`, never `settings.competition_id`
  (see **Seasons**).
- New API/JSON endpoints go under `/api/` and return `{"data": [...]}`-shaped
  responses for the AG Grid tables on the page.
- Tests must not hit the network. `respx` is used to mock httpx where needed.
- `Settings()` is constructed at import time — anything that imports
  `ai_arena_recap.config` requires `AIARENA_API_TOKEN` to be set (CI sets a
  dummy value).
- Prefer extending existing tables/routes over adding new abstractions.
- When changing `pyproject.toml` deps, refresh `uv.lock` (`uv lock`).
