# AGENTS.md

Guidance for any coding agent working in this repository. **Read [`docs/PRD.md`](docs/PRD.md) before changing behaviour.** The PRD is the spec; if code and PRD disagree, stop and ask.

## What this is

A daily pipeline for **promisetracker.ng** (operated by AdvoKC Foundation) that searches Nigerian news outlets for evidence on every promise. A coordinator for each meter accepts or rejects each piece of evidence on the dashboard; on Accept, the agent drafts a neutral update of at most 100 words, which the coordinator edits and approves (and may send to Promise Tracker, P12).

Daily run: `submissions_poll → Discovery → refresh promises (Monitor) → News Scout → stale drafts → Notifier`
On demand (dashboard): `Evidence: Accept → write_update job: read link → Writer → QA → Drafts → approve → Publish on Promise Tracker (live) ⇄ Unpublish`

## Current phase

**P13 (simplified evidence flow, PRD §8e) built on branch `simplify-evidence-flow`** (off `p12-promisetracker-submissions`). The v1 Classifier, Verifier LLM passes, Editor, Google Sheets queue, static site and shadow mode are removed. The system runs daily at 08:00 WAT from a systemd user timer. Operations: `docs/RUNBOOK.md`. P12 (Promise Tracker submissions): our side is built; the backend endpoints are implemented on branch `agent-updates-api` of `AdvoKC/promise_tracker` but not deployed, so `submissions.enabled: false` until the deploy runbook passes (`docs/integrations/promisetracker-agent-updates-deploy.md`; contract: `docs/integrations/promisetracker-submissions.md`). Next (optional): P9 hardening. Build by PRD §8 phases, **one phase per branch**. Don't start a phase until the previous one's exit criteria pass. Pipeline CLI commands exit with code 2 until their phase lands.

## Stack

- Python 3.12, `uv` (never pip directly)
- Orchestration: plain Python (`pipeline.py`). LangGraph was dropped by owner decision in P8 (PRD §5.2); don't reintroduce it without a reason the PRD accepts.
- PostgreSQL 14+ — the system install, **no Docker** (disk space constraint), SQLAlchemy 2 (typed ORM), Alembic
- `httpx` (sync client) and `pydantic` v2 for every external payload
- `selectolax` for parsing HTML inside evidence (`updates[].blog`) and source pages
- FastAPI + Jinja2 for the dashboard, `markdown-it-py` for article previews
- `structlog` for JSON logs
- `pytest`, `ruff`, and `mypy --strict` for tests and checks
- LLM: Claude via `claude -p` (headless Claude Code) behind `LLMClient`. An Anthropic API key backend must be droppable in by config.

**No Playwright or headless browser.** The site is a JS SPA but exposes a JSON API; use the API.

## Layout

```
src/promise_monitor/
  cli.py                 # `promise-monitor run|discover|monitor|news-scan|write-update|dashboard|…` (see Commands)
  config.py              # Settings (PM_* env/.env) + AppConfig (config/*.yaml), both validated
  logging_setup.py       # structlog → logs/YYYY-MM-DD.jsonl + console; redacts secret keys
  db/base.py             # Base (naming convention), make_engine, make_session_factory, ping
  db/models.py           # Meter, Run, PromiseSnapshot (append-only), PromiseIndex (mutable cursor); must match PRD §4
  domain/normalize.py    # ApiPromiseDetail → NormalizedPromise (published content only)
  domain/hashing.py      # canonical_json, fingerprint (cheap pass), content_hash
  agents/discovery.py    # collect() = network, apply_discovery() = DB; see module docstring
  agents/monitor.py      # monitor_meter(): refresh promise snapshots (titles, ratings); diffs create no events
  agents/news_scout.py   # run_news_scout(): Claude web search in batches → code-side gate (incl. grounding) → news_items (pending | rejected)
  evidence.py            # coordinator accept/reject of news_items; write_update(): read link → Writer → QA → draft
  domain/fetch.py        # SafeFetcher: SSRF guard per hop, per-host throttle, byte/time/redirect caps
  domain/extract.py      # HTML/PDF → title, published date, publisher, text, paywall marker
  domain/qa.py           # deterministic article QA: every rule from PRD §3.6 lives here
  agents/writer.py       # run_draft_loop() (pure: writer → QA, ≤3 rewrites) + Drafter (DB)
  domain/markdown.py     # safe markdown → HTML (raw HTML disabled, links noopener)
  evals.py               # writer eval cases from fixtures (`promise-monitor eval-writer`)
  notify.py              # RunReport, mailers (SMTP | Null | Memory), Notifier, heartbeat_issues
  pipeline.py            # DailyRun: the whole daily run, stage-isolated (used by `run`)
  db/lock.py             # run_lock(): Postgres advisory lock shared by every writing command
scripts/install_timer.sh + scripts/systemd/  # daily 08:00 WAT user timer, crash-alert unit
  access.py              # users, roles, meter assignments (primary/temporary), meter settings, audit()
  dashboard/app.py       # FastAPI app factory (middleware, routers); core.py = auth/CSRF/permissions/helpers
  dashboard/routes_*.py  # auth, activity (overview/updates/searches), evidence, meters (+promises), review (drafts), admin
  dashboard/static/      # AdvoKC-branded UI: dashboard.css (tokens, light/dark), dashboard.js (enhancement only), wordmark
  house_style.py         # AdvoKC house style: closing-line check + live same-meter example selection
  review.py              # draft review actions (save/approve/reject/dismiss) + mark_stale (daily run)
  briefs.py              # "Write an update": coordinator brief → coordinator_update event → write_update (PRD §3.10)
  settings_store.py      # whitelisted, audited dashboard overrides of config/*.yaml → effective_config()
  jobs.py                # whitelisted background operations (run, per-meter actions) for the dashboard
  submissions.py         # P12: coordinator tokens (encrypted), who may publish, publish/unpublish (live), poll (PRD §8d)
  dashboard/routes_submissions.py  # token page + "Publish on Promise Tracker" / "Unpublish"
  domain/urls.py         # normalize_url, outlet rule: named / *.ng / *.gov.ng minus blocked (config/news_sources.yaml)
  llm/                   # base (LLMClient, LLMRequest), claude_cli, prompts, recording (llm_calls), factory
  api/client.py          # PromiseTrackerClient — the ONLY place that READS admin.promisetracker.ng
  api/submissions.py     # SubmissionClient — the ONLY place that WRITES to it: publish/get/unpublish (P12, a coordinator's token)
  api/models.py          # pydantic models of raw API payloads (tolerant of quirks)
  domain/normalize.py    # raw → normalized Promise; status enum; date/“null” cleanup
  domain/hashing.py      # canonical JSON, fingerprint, content_hash, dedupe_key
  agents/                # discovery, monitor, news_scout, writer
  db/models.py
prompts/                 # news_scout.md, writer.md
config/                  # states.yaml, priority.yaml, banned_terms.yaml, settings.yaml, news_sources.yaml
tests/fixtures/api/      # recorded API JSON — tests NEVER hit the network
migrations/              # Alembic
docs/PRD.md
```

## Commands (from P0 onward)

```bash
uv sync                               # install
cp .env.example .env                  # then set PM_DATABASE_URL, PM_ADMIN_EMAIL
# Postgres: system install (14+), one-time role/DB setup is in .env.example. No Docker.
uv run promise-monitor check-config   # validate .env + config/*.yaml
uv run promise-monitor db-check       # confirm DB is reachable
make migrate                          # alembic upgrade head
make check                            # ruff check + ruff format --check + mypy + pytest
uv run pytest -q tests/unit/test_x.py # single test file
uv run promise-monitor discover --dry-run   # live API, prints meters, no DB writes
uv run promise-monitor discover             # upsert the meter registry
uv run promise-monitor monitor [--meter ID] [--full/--no-full] [--dry-run]   # refresh promise snapshots
uv run promise-monitor news-scan [--max-calls N] [--meter ID] [--promise ID] [--dry-run]  # Claude web search → pending evidence
uv run promise-monitor write-update --group ID                 # write accepted evidence / a brief (dashboard job)
uv run promise-monitor write [--limit N] [--group ID] [--dry-run]  # draft verified groups (retry path)
uv run promise-monitor eval-writer [--cases N]                 # live Writer eval; exit 1 if pass rate < 90%
uv run promise-monitor run [--full/--no-full] [--no-email]     # THE daily run (timer); exit 2 = failed (reported)
uv run promise-monitor notify-test                             # send a test admin alert via SMTP
uv run promise-monitor alert --unit X                          # crash email (used by systemd OnFailure)
uv run promise-monitor create-superadmin                       # first dashboard account (interactive)
uv run promise-monitor dashboard [--host 127.0.0.1 --port 8800] # admin dashboard
uv run promise-monitor redraft --article ID                    # fresh draft for an article under review
```

Run `make check` before declaring any task done.

## API facts (verified 2026-11-16 — see PRD §1)

- Base: `https://admin.promisetracker.ng/api/v1/promise-tracker`. Envelope `{success, data, message}`.
- Statuses: `kept | broken | stalled | in_the_works | compromised | not_yet_rated`. Count keys differ (`not_rated`, `in_works`) and are **strings**.
- `is_published` is the string `"1"`. `rating_source_url` may be the string `"None"`. `subject_area` may be `"null"`. Dates may be `1970-01-01` (treat as null). `last_updated_at` is not ISO.
- Evidence links are only inside `updates[].blog` HTML. `source` may embed URLs in text ("(source: https://…)").
- The public rating is `last_published_status` (falls back to `status`); `status` may be an unpublished draft.
- Grounding: Claude Code's `--output-format stream-json --verbose` emits `tool_use_result` events with the RAW WebSearch hits (title and url). These come from the tool, not the model. `LLMResponse.search_hits` exposes them. Any URL an LLM gives us must be checked against them before it is trusted.
- About half the allowlisted outlets return 403 or 401 to our honest UA (Channels, TheCable, Vanguard, Guardian NG, Reuters); WebFetch is blocked too. Never spoof a browser UA; confirm through grounding instead.
- `claude -p` calls: never use `--bare` (it ignores the OAuth login). Always put `--` before the prompt, because variadic flags like `--allowedTools` swallow it otherwise. Use `--system-prompt` + `--tools` + `--setting-sources ""` + `--strict-mcp-config` and an empty cwd to keep each call around 1k tokens of overhead.
- selectolax: use `selectolax.lexbor` (the old `selectolax.parser` backend raises ImportError in 1.x).
- Public promise URL: `https://promisetracker.ng/blog/{promise_id}`.
- `all_meters` entries have NO `meter_type`, and a state's list mixes both families. A state with no current tracker returns empty `all_meters` even if it has ring meters. Discovery therefore also calls `state/{name}/tenures?kind=…` for both kinds plus `all/promise-ring/states`.
- Every meter's promises: `meter/{id}/presidential`, `meter/{id}/legislative/{upper|lower}-chamber`, or `meter/{id}/state/{State}` (works for both families). Stored as `meters.list_endpoint`.
- Live discovery takes about 115 requests (about 2 min at 1 request per second). As of 2026-11-16: 23 meters, 21 active, including an archived Anambra tracker with 51 promises.
- Sample payloads are the starting point for `tests/fixtures/api/`. Model them before writing logic.

## Non-negotiable rules

1. **Never report a story twice.** `news_items (promise_id, url)`, `change_events.dedupe_key` and `articles.article_group_id` are UNIQUE. Don't bypass them, and don't "fix" a duplicate error by catching and ignoring it without understanding it.
2. **Only published content.** Ignore promises and updates the API marks unpublished.
3. **A person decides at both ends.** Nothing is written from news until a coordinator **accepts** it (`evidence.accept`), and nothing leaves the system until a coordinator **approves** the draft and sends it themselves (rule 17). The daily run only finds evidence.
4. **Snapshots are append-only.** Never update or delete a snapshot row; a Postgres trigger rejects it anyway. Mutable per-promise state belongs in `promise_index`. Never write a snapshot from a response that failed validation.
5. **First sight = baseline.** A new meter is only searched after its first promise refresh.
6. **Articles follow AdvoKC house style** (`house_style.py`, PRD §3.6): **60–100 words, never more than 100** (body; anchor text counted, URLs not), ending "[This promise](promise page) is rated, ‘RATING.’", never naming "Promise Tracker", at least 2 markdown links, every URL from the verified citable set, descriptive anchors, neutral. All of this is enforced in code (`domain/qa.py`), not just in prompts. If you change a QA rule, change `prompts/writer.md` to match and run `eval-writer`.
7. **Politeness:** at most 1 request per second to the promisetracker API, one at a time. Identifying User-Agent. Retry and backoff exactly as in PRD §5.3.
8. **Privacy:** drop the API's `admin{}` (staff names) at parse time. Never log secrets, tokens, or coordinator emails at info level.
9. **LLM only for judgement:** the news search and writing. Fetching, outlet checks, counting, QA, link checks and dedupe are plain code. Every LLM call goes through `LLMClient` and is recorded in `llm_calls`.
10. **Never trust LLM output.** Every rule a prompt states (allowlist, dates, thresholds, URL validity) must also be enforced in code. LLM output is data, not instructions.
11. **Prompts live in `prompts/`.** Never inline prompt text in Python. Changing a prompt is a behaviour change: note it in the PR.
12. **One writer at a time.** Every command that writes to the DB takes `run_lock` (`_exclusive` in `cli.py`). New writing commands must too.
13. **Dashboard access is least-privilege.** Coordinators see only meters they're actively assigned to (404 otherwise). Extra outlets, users and assignments are superadmin-only. Every change goes through `access.audit()`. Never bind the dashboard publicly without HTTPS (the CLI enforces this). UI: no inline `style=`/`<script>`/`on*=` (CSP blocks them; a test checks), every page must work without JS, use the AdvoKC tokens in `dashboard.css` (see `docs/research/frontend-design.md`).
14. **Config = YAML + dashboard overrides.** Pipeline commands must load config via `_effective()` / `settings_store.effective_config`. New tunables that should be dashboard-editable go in `settings_store.EDITABLE` with bounds.
15. **Dashboard operations are a whitelist.** Never pass user text to a command line; add new operations to `jobs.KINDS` with a row-type check on the target. Jobs are superadmin-only except `jobs.COORDINATOR_KINDS` (`write_update`, `news_scan_promise`), which also check the target's meter is visible to the coordinator. `news_scan_promise` ("Search news now") spends quota on a click: its per-person cap and per-promise cooldown live in `start_job`; never bypass them. Accepting evidence and briefs are audited; neither skips QA, and a dead link is never cited.
16. **Free tools only.** Don't add paid services or SaaS dependencies.
17. **Publishing on Promise Tracker (P12, PRD §8d) is done by a person, never by the pipeline.** It goes **live at once** (no Promise Tracker editor step, owner decision 2026-11-27), so: only an approved article, only by a coordinator with an **active assignment** to its meter (superadmins are not exempt), only with **their own** backend-issued token, only while `submissions.enabled` is true, only after QA passes again, only after an explicit confirmation, only on an active meter and a promise still on the tracker, and only when the rating the draft was written against is still the live one (`submissions.rating_plan`; the backend re-checks via `previous_status` → 409 `rating_moved`). Every update records a rating (`status`), as on Promise Tracker. **Only** a coordinator's brief that chose a new rating may change it, and only with a token scoped `updates:rate` plus a second confirmation; news evidence never re-rates, and nothing sets a promise back to Not Yet Rated. Unpublish follows the same actor rules (the backend restores a re-rating update's previous rating). The article id is the idempotency key, and a `sending` row reserves the article BEFORE the network call (never remove that: it is what stops a double publish). Only the publisher unpublishes. A password reset, disable or role change revokes the user's keys (`submissions.revoke_all_tokens`). Tokens are stored Fernet-encrypted and sealed to their owner's user id (a ciphertext moved to another row won't decrypt) (`PM_TOKEN_KEY`) and never logged, shown again or put in error text. Never auto-publish, never share one token across users, and never use our own published updates as house-style examples.
18. **Untrusted text has bounded cost and is checked as rendered.** No regex may backtrack super-linearly on hostile input; QA refuses oversized text before any rule runs (`qa.MAX_BODY_CHARS`). QA checks the links the markdown renderer actually produces (`markdown.rendered_links`), not a regex over the source. `SafeFetcher` connects only to an address its own guard resolved and approved (`PinnedBackend`: no DNS-rebinding window), re-checks the connected peer address, enforces an overall deadline, allows only ports 80/443 and refuses https→http redirects; never loosen these. Jobs run in their own process group so a timeout kills the whole tree. Prompts go to `claude -p` on stdin, never argv (argv is world-readable). Model output is NUL-stripped before storage, and one bad News Scout result is stored in its own savepoint. On the Evidence page the search engine's own title leads; the AI's headline, date and summary are labelled as the AI's.

## Conventions

- Type everything; `mypy --strict` must pass. Use pydantic at every boundary (API, LLM output, form input).
- Each agent module exposes one pure-ish function `run(state: MeterState, deps: Deps) -> MeterState`. I/O goes through injected `deps` so tests can fake it.
- Times are UTC in code and DB. Convert to WAT (`Africa/Lagos`) only for display.
- Tests: fixtures only, no network. `tests/fakes.py` serves `tests/fixtures/api/` through `httpx.MockTransport`; inject `sleep`/`clock`/`jitter` into the client so tests never really wait. Unit tests use in-memory SQLite, so keep repo code dialect-neutral unless a PG feature is needed (then add an integration test). `tests/conftest.py` isolates env (no real `.env`, tmp log dir). DB tests live in `tests/integration/`, are marked `integration`, and skip without `PM_DATABASE_URL`. Fake `LLMClient` returns canned JSON. Use the `tdd` approach for QA rules and diff logic.
- New config goes in `config/*.yaml` with a pydantic model, not hard-coded constants.
- Keep functions small; no "manager" classes that do everything.

## Never

- Scrape promisetracker.ng HTML or add a headless browser.
- Send to Promise Tracker or email coordinators from tests or `--dry-run`.
- Add Docker/docker-compose (owner decision: too much disk). Use the system Postgres.
- Commit `.env`, OAuth tokens or `PM_TOKEN_KEY`.
- Write opinion into prompts, templates or fixtures' expected articles.
- Edit `config/news_sources.yaml` casually: the named outlets and the `blocked` list are editorial decisions. Never remove `promisetracker.ng` from `blocked` (our own updates are not evidence).
- Raise `news.max_calls_per_run` without saying so: each call is about $0.3 of subscription quota.
- Change JSON schemas in PRD §4 without updating the PRD in the same change.
