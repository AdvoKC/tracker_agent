# Runbook: Promise Monitor

How to operate the daily pipeline. The spec is `docs/PRD.md`; the rules for code changes are in `AGENTS.md`.

## What runs, and when

| What | When | How |
|---|---|---|
| Daily run (`promise-monitor run`) | 08:00 WAT. If the machine was off, it runs once at the next boot or login. | systemd user timer `promise-monitor.timer` → `promise-monitor.service` |
| Crash alert email | Only if the run process dies before it can report | `OnFailure=promise-monitor-alert.service` → `promise-monitor alert` |

The stages of a run, in order (each is isolated: one failing doesn't stop the rest):
1. Housekeeping (delete logs older than 90 days)
2. Heartbeat
3. Check what Promise Tracker decided about sent updates (P12; only when switched on)
4. Discover meters
5. Refresh promises (titles and ratings; no articles come from rating changes)
6. News Scout: search Nigerian outlets; results wait on the dashboard's **Evidence** page
7. Mark drafts nobody acted on as stale
8. Email the digests and alerts

The run never writes an update by itself. A coordinator accepts a piece of evidence on the Evidence page; that starts a `write_update` job (`promise-monitor write-update --group ID`) which drafts it (≤100 words, QA-checked) into **Drafts** for approval.

Only one writing command can run at a time, enforced by a Postgres advisory lock. If the timer fires while something else holds it, the run waits up to 30 minutes; if it's still busy, it emails the admin "SKIPPED" and exits 0.

## Daily checks (2 minutes)

1. **Email.** Admin alerts arrive only when something needs you. Subjects:
   - `[promise-monitor] DEGRADED` or `FAILED`
   - `URGENT`: 2 failed runs in a row, no successful run for 36 hours, or the Claude login failed
   - `CRASH`: the process died before it could report
2. **Coordinators** get `[Promise Tracker] N item(s) to review` when their meter has new evidence, stale drafts or Promise Tracker decisions.
3. **Status at a glance:**
   ```bash
   systemctl --user list-timers promise-monitor.timer       # next/last run
   journalctl --user -u promise-monitor.service -n 50       # last run's console output
   ```

## Where to look

- **Runs:** table `runs` (status, stats JSON with `stage_errors` and `warnings`).
  `select started_at, status, stats->'stage_errors' from runs where trigger='cli:run' order by started_at desc limit 5;`
- **Logs:** `logs/YYYY-MM-DD.jsonl`, one JSON object per line, every line tagged with `run_id`. Filter a run with `grep <run_id> logs/2026-11-18.jsonl`.
- **LLM usage:** table `llm_calls` (agent, model, cost_usd, error).
- **Why something was or wasn't found or written:** `news_items` (state `pending|accepted|rejected`, reject_reason, decided_by), `article_groups` (state, notes), `article_group_sources` (verdict per link), `articles` (writer_input, qa_flags), `jobs` (the `write_update` output).

## Common problems

| Symptom | Likely cause | Fix |
|---|---|---|
| URGENT "Claude login failed" | The CLI OAuth session expired | Log in as the service user: run `claude`, type `/login`, then `/exit`. The next run picks it up. |
| FAILED "promisetracker.ng API unreachable" | The site or API is down, or there's no network | Nothing to do. The next run catches up from stored state. Check https://admin.promisetracker.ng if it repeats. |
| "anomaly guard tripped" on a meter | More than 30% of a meter's promises changed at once (bulk edit or data migration on the site) | Nothing was stored. Confirm with the content team that it was deliberate, then run `uv run promise-monitor monitor --meter <id>`. If the guard trips again, raise `monitor.anomaly_change_ratio` temporarily. |
| "skipped (… validation failed …)" | The API changed shape | Check the error in the logs. Refresh fixtures (`tests/fixtures/api/`), update `api/models.py`, add a test. |
| "rate limited by the tracker API" | Too many requests | It continues tomorrow. If persistent, raise `api.min_interval_seconds`. |
| A meter's digests go to the admin | No coordinator is assigned to the meter | Users → the coordinator → tick the meter (or "Make primary" on the meter page). |
| Accepted evidence shows "dead link" | The article's URL now returns 404 (moved or removed) | The coordinator closes it, or writes the update with "Write an update" on the promise page using the working link. |
| Accepted evidence shows "not written (failed)" | Claude was unavailable or the login expired when the job ran | Fix the login if needed, then "Try again" on the Evidence page. |
| Too much irrelevant evidence from one site | A low-quality site on `*.ng` | Add its domain to `blocked` in `config/news_sources.yaml` (editorial decision: note it in the PR). |
| CRASH email | Database down, disk full, or a bug | `journalctl --user -u promise-monitor.service -n 200`. Fix the cause, then run by hand (below). |
| `[promise-monitor] SKIPPED: daily run (lock held)` | A manual command or dashboard job held the run lock for 30 minutes | Check Jobs on the dashboard and `ps -ef \| grep promise-monitor`. A stuck job is killed (whole process group) after 3 hours. Run by hand once it's free. |
| No email at all | SMTP not configured, or the Gmail App Password was revoked | `uv run promise-monitor notify-test`. |

## Manual operations

```bash
uv run promise-monitor run                    # a full run now (respects the lock)
systemctl --user start promise-monitor.service   # same, via systemd (logs to journald)
uv run promise-monitor run --no-email         # without sending email
uv run promise-monitor monitor --meter <id>   # one meter
uv run promise-monitor news-scan --meter <id> # search one meter's news now (~$0.1-0.3 per call)
uv run promise-monitor news-scan --promise <id> # search one promise now (one call; same as the dashboard's "Search news now")
uv run promise-monitor write-update --group <id>  # write an accepted item by hand (what the job runs)
systemctl --user stop promise-monitor.timer   # pause daily runs
systemctl --user start promise-monitor.timer  # resume
scripts/install_timer.sh                      # (re)install / update units after a code change
scripts/install_timer.sh --remove             # uninstall
```

Re-running is always safe. Dedupe keys, the unique (promise, URL) on news items and group states make every stage idempotent. A story is never suggested or written twice for a promise.

The timer only fires while you're logged in unless linger is enabled. Enable it once with `sudo loginctl enable-linger $USER`.

## Admin dashboard (review happens here)

Coordinators work in two places in the **dashboard**:
1. **Evidence:** news the agent found for their promises. Open the article; **Accept & write update** if it reports a real development on that promise, otherwise **Reject**. Accepting starts the write job; the result appears under "Recently accepted" and in Drafts within a minute or two.
2. **Drafts:** edit, then Save & re-check, Approve or Reject. Dead-link items can be closed.

Digests link to `review.dashboard_url`; update it when the dashboard moves to the VPS.

What a superadmin can do from the dashboard:
- **Overview:** health at a glance, plus "Run the pipeline now".
- **Meter page:** "Re-check promises now" and "Re-scan news now". **Draft page:** "Redraft with Claude". These run as **Jobs**; open one to see its output. "busy" means another run held the lock, so try again later.
- **Settings:** News Scout on/off and calls per run, relevance minimum, stale days, anomaly guard, and the named outlets. Every change is audited and applies from the next run.
- **Users → a user:** tick the meters they coordinate, grant temporary cover, change role, reset password.
- **Updates / Searches / Runs / LLM usage / Audit:** everything the agents did and why.


```bash
uv run promise-monitor create-superadmin   # once: your account (asks for a 12+ character password)
uv run promise-monitor dashboard           # then open http://localhost:8800
```
- Set `PM_DASHBOARD_SECRET` in `.env` first. Without it, everyone is signed out whenever the dashboard restarts.
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`
- **To keep it running in the background (optional):** copy `scripts/systemd/promise-monitor-dashboard.service` to `~/.config/systemd/user/`, replacing `@REPO@` with the repo path. Then run `systemctl --user enable --now promise-monitor-dashboard`.
- **Add a coordinator:** Users → Add user. Share the one-time password privately; they must change it at first sign-in. Then open the meter and use "Make primary".
- **Leave cover:** open the meter → "Grant temporary access" → choose the coordinator, the From/Until times (WAT) and a reason. Access starts and ends by itself, and the cover also receives that meter's digest. "Revoke" ends it early.
- **Search context:** set it per meter: names and aliases, search terms, exclude terms, and (superadmin only) extra local outlets. It takes effect from the next run. Every change appears in the Audit log.
- **Sessions:** signing in lasts at most 12 hours. Changing your password signs out every other browser; a superadmin's password reset or role change signs that person out everywhere. One-time passwords are shown on the page once and are never stored in the browser.
- **Binding:** the dashboard refuses to listen on every interface (`0.0.0.0`/`::`). On the VPS keep it on 127.0.0.1 with the HTTPS proxy on the same host, and use a `PM_DASHBOARD_SECRET` of 32+ random characters. If the proxy is on another machine, set `PM_DASHBOARD_PROXY_IPS` to its address (never `*`) so the login throttle sees real client IPs.
- **Login throttle:** 5 wrong passwords from one address for one account block that address for that account for 15 minutes; 20 from one address (any accounts) block that address; an account only locks for everyone after 50 failures from many addresses. Every failed login is in the Audit log (`user.login_failed`, with the email tried and the IP).
- **File permissions:** keep `.env` at mode 600 (`chmod 600 .env`). Logs are created owner-only, and the systemd units run with `UMask=0077`; re-run `scripts/install_timer.sh` after updating so the units pick that up.
- **Someone locked out:** 5 wrong passwords lock that email for 15 minutes. A superadmin can "Reset password" to issue a new one-time password.
- **On the VPS (later):** run it behind an HTTPS reverse proxy (Caddy or nginx), set `PM_DASHBOARD_HTTPS=true`, and start it with `--host` set to the proxy-facing address. The CLI refuses a non-local address otherwise.

## Publishing updates on Promise Tracker (P12)

Coordinators publish an **approved** update **live on promisetracker.ng** from its draft page (**Publish on Promise Tracker**). There is no Promise Tracker editor review first (owner decision 2026-11-27), so the page asks them to tick a confirmation box. They can take it down again with **Unpublish**. Off until the backend endpoints exist; see `docs/integrations/promisetracker-submissions.md`.

- **One-time setup:** generate `PM_TOKEN_KEY` (command in `.env.example`) and put it in `.env`. Keep a copy with your secrets backup: if it's lost or changed, saved tokens can't be read and coordinators must paste them again.
- **Turn it on:** set `submissions.base_url` to the backend's URL and `submissions.enabled: true` in `config/settings.yaml`, then restart the dashboard (`systemctl --user restart promise-monitor-dashboard`).
- **Each coordinator:** is the person who updates that meter on Promise Tracker, and updates they publish here are posted **as them** there. They get their own API key in the Promise Tracker admin (scope `updates:publish`; add `updates:rate` for people trusted to change ratings) and paste it themselves under **Promise Tracker API key** in the sidebar. Nobody else should handle it. **Their email here must be the same as their email on Promise Tracker**, or the key is refused ("belongs to a Promise Tracker account with a different email"). When you add a coordinator, use the email they have in the Promise Tracker admin. The page lists their meters. They can publish only for meters they're **assigned to here** that the key **also** covers. Superadmins are not exempt.
- **Why can't I publish?** The draft page lists every reason:
  - not approved, or already published;
  - switched off;
  - not assigned;
  - no token, or the token doesn't cover the meter;
  - the meter is archived, or the promise was removed;
  - the text fails QA;
  - **Promise Tracker's rating changed since the draft was written** (write a new update);
  - a re-rating update whose token lacks `updates:rate`.

  If the rating changed on Promise Tracker after our last daily refresh, the publish is refused with "now rates this promise …" and nothing is changed.
- **Changing a rating:** only through "Write an update" with a different rating picked. The draft page shows "This update changes the promise's rating: X → Y" and asks for a second tick. Publishing sets the new rating on Promise Tracker at once. News evidence never changes a rating.
- **Unpublishing** is final for that draft: it can't be published again. To correct an update, unpublish it and write a new one ("Write an update" on the promise page). Unpublishing an update that changed the rating puts the old rating back, unless a later update on Promise Tracker has rated the promise since.
- **Take-downs and edits:** the daily run checks live updates and tells the coordinator in their digest if a Promise Tracker editor took one down (with the editor's note) or edited it (text or rating), and what the promise is rated now. "Published by you" is on the token page.
- **"Not sure it was published":** Promise Tracker didn't answer in time. The draft is reserved for you; press **Publish** again (same key). It can never go live twice. Nobody else can publish that draft meanwhile.
- **Replacing your key** (for example when it expires) keeps the old one for checking and unpublishing the updates it published. Only the person who published an update can unpublish it here; anyone else asks a Promise Tracker editor.
- **Password reset, disabling a user or changing their role** also revokes their saved Promise Tracker key: they paste their own key again. Nobody who signs in with a reset password can publish as that person.
- **Lost or leaked token:** revoke it in the Promise Tracker admin, then **Remove token** here. Revoking doesn't unpublish anything. Every publish, unpublish, refusal and failure is in the Audit log (`pt_update.*`).

## Backups

The database holds the only record of what has already been reported.
- Back it up at least weekly:
  `pg_dump -Fc "postgresql://promise_monitor:…@localhost:5432/promise_monitor" > ~/backups/promise_monitor-$(date +%F).dump`
- Restore with `pg_restore -d <empty db> <file>`. If the database is lost entirely, news already decided on may be suggested again.
