# Promise Tracker agent-updates API: deploy runbook

**What:** the backend half of P12 (PRD §8d). It's the four endpoints in [`promisetracker-submissions.md`](promisetracker-submissions.md) (contract v2.1), API keys, and an **Agent Updates** admin page.
**Code:** branch `agent-updates-api` of `AdvoKC/promise_tracker` (Laravel app in `promise_tracker/`). That repo ignores `*.md`, so this runbook lives here.
**Status (2026-11-30):** built and tested against a throwaway MySQL. **Not deployed.** Our side stays `submissions.enabled: false` until step 9 passes.

## What the branch adds

All changes are additive. Two new tables, no existing columns changed, no new Composer packages.

| Area | Files |
|---|---|
| Tables | `submission_tokens` (key hash, owner admin, meters, scopes, expiry, revocation); `agent_updates` (which key published which update, and the rating move it made) |
| API | `GET whoami`, `POST /`, `GET {update}`, `DELETE {update}` under `/api/v1/promise-tracker/agent-updates`, with bearer-key middleware and a limit of 60 requests a minute per key |
| Publishing | `App\Services\AgentUpdates\AgentUpdatePublisher`. It does what the admin does for an editor's update: a published `updates` row created **as the key's admin**, `update_count`, `last_updated_at`, `status` and `last_published_status`, rating history with an https source, follower emails and WhatsApp, the admin notification feed, and the activity log |
| HTML | `UpdateHtml`: the body is re-rendered from markdown with raw HTML stripped, then reduced to `<p>`, `<a href>` (http/https only), `<em>` and `<strong>`. The client's `body_html` is never stored |
| Admin | **Agent Updates** page (sidebar). Editors with `agent-updates.view` see the list. Those with `agent-updates.unpublish` can take an update down with a reason, which the coordinator sees. **API keys** tab (Super Administrator only): issue a key, shown once; revoke a key |
| Existing admin flows | Unpublish or delete of an agent update restores the rating it set (unless a later update rated the promise) and counts it once. An edit marks it `edited_at`. Re-publishing makes it live again |
| CLI | `php artisan pt:token:issue <admin id or email> --meter=<uuid> [--meter=…] [--days=90] [--rate]`, `pt:token:list`, `pt:token:revoke <id>` |
| Tests | `tests/Feature/AgentUpdatesApiTest.php`: 20 tests covering the Laravel guide's §9 checklist plus the admin hooks |

### Decisions made while building (differences from the guide)

- **Keys belong to `admins`** (staff accounts), not `users` (learners). `whoami.email` is the admin's email, which must match the coordinator's tracker-agent dashboard email.
- **Meters are chosen when the key is issued.** Promise Tracker has no table assigning staff to meters, so `--meter` (CLI) or the meter checklist (admin page) is required.
- **Idempotency compares a canonical payload hash** (key order and whitespace don't matter), not the raw bytes. Our client may rebuild the payload when it retries after an unknown outcome.
- **A re-rate needs `rating_source_url`** (422 otherwise), as the admin already requires a source for every rating change. Our client sends the first cited source.
- **Answers to the contract's open questions:**
  1. Only Super Administrators issue and revoke keys (admin page or CLI). Every issue and revoke is logged without the key.
  2. `previous_status` is compared with `last_published_status`, falling back to `status`, as our monitor already assumes.

## Before you start

- **Never run the test suite on the live box.** The existing tests use `RefreshDatabase` and the live `.env` points at `promise_tracker_db`, so a run there would wipe production. Tests need a separate database (see "Testing" below).
- The live checkout is `/var/www` (the git repo root, owned by root), with the app in `/var/www/promise_tracker`. It matched `origin/master` (`6d9036f`) on 2026-11-30.
- The admin bundle needs **Node 20 or newer** to build (Vite 5). The server has Node 18.19, so build on a machine with Node 20, or install Node 20 with nvm for the build user.

## Deploy (live)

```bash
# 1. Back up the database (outside the web root)
mkdir -p ~/backups && mysqldump --single-transaction promise_tracker_db | gzip > ~/backups/pt-before-agent-updates-$(date +%F-%H%M).sql.gz

# 2. Get the code (after review: merge agent-updates-api into master first, then pull master)
cd /var/www && sudo git fetch origin && sudo git checkout agent-updates-api   # or: sudo git pull origin master

# 3. Autoload the new classes (no new packages)
cd /var/www/promise_tracker && composer dump-autoload -o --no-dev

# 4. Two new tables (additive)
php artisan migrate --force

# 5. Permissions agent-updates.view / agent-updates.unpublish (adds only; safe to re-run)
php artisan db:seed --class=AgentUpdatePermissionSeeder --force

# 6. Admin page: build with Node >= 20 (here, or elsewhere and copy public/build)
npm ci && npm run build

# 7. Pick up the new code
sudo systemctl reload php8.4-fpm
php artisan queue:restart
```

8. **Smoke test** (live):
   - `curl -s -o /dev/null -w '%{http_code}\n' https://admin.promisetracker.ng/api/v1/promise-tracker/agent-updates/whoami` returns **401**.
   - Admin → **Agent Updates** → **API keys**: issue a key for one coordinator on one meter. Without "may change ratings", the key can't re-rate.
9. **First real publish.** The coordinator pastes the key on the tracker-agent dashboard's Promise Tracker key page; `whoami` must accept it (the emails match). Then, in tracker-agents:
   - set `submissions.enabled: true` in `config/settings.yaml`;
   - publish one approved update on a test promise and check it on promisetracker.ng;
   - unpublish it from the dashboard.

   From then on, **Publish on Promise Tracker** puts updates live at once.

**Rollback:**

```bash
sudo git checkout 6d9036f
php artisan migrate:rollback --step=2   # drops only the two new tables
npm run build
sudo systemctl reload php8.4-fpm
php artisan queue:restart
```

Updates already published stay as normal updates. Unpublish them in the admin first if they should go.

## Testing (never against live)

The tests ran against a private MySQL 8.0 started as an ordinary user, with its own data directory and socket and nothing shared with the live server:

```bash
mysqld --no-defaults --initialize-insecure --datadir=$DIR/data --user=$(whoami)
mysqld --no-defaults --datadir=$DIR/data --socket=$DIR/mysqld.sock --port=3317 --bind-address=127.0.0.1 --mysqlx=OFF --user=$(whoami) &
mysql --no-defaults -S $DIR/mysqld.sock -uroot -e "CREATE DATABASE pt_test CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
# in a CLONE of the repo: .env with APP_ENV=testing, DB_SOCKET=$DIR/mysqld.sock, DB_DATABASE=pt_test
composer install && php vendor/bin/phpunit
```

Results on 2026-11-30:

- **PHPUnit:** 160 tests (140 existing and 20 new). The 20 new tests pass. The same 2 tests that already failed on `master` still fail: `ExampleTest` needs a Vite build manifest, and `FollowMeterTest::test_follow_overview_totals_daily_series_and_per_meter_rows` fails a count assertion.
- **End to end:** our real `SubmissionClient` ran over HTTP against the branch (`php artisan serve`), covering `whoami`, publish, replay, `get`, re-rate, a stale draft refused with `rating_moved`, unpublish (twice), and an unknown id returning 404. Everything matched the contract.
