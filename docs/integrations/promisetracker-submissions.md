# Promise Tracker agent-updates API: contract for the backend team

**Status:** v2.1, 2026-11-27 (v1 of 2026-11-19 sent updates to a review queue; v2 forbade ratings; both superseded). **Implemented 2026-11-30** on branch `agent-updates-api` of `AdvoKC/promise_tracker`, not yet deployed: see the [deploy runbook](promisetracker-agent-updates-deploy.md). Keys belong to Promise Tracker admin accounts, and their meters are chosen when the key is issued. Spec owner: PRD §8d (P12). **Laravel implementation guide:** [`promisetracker-submissions-laravel.md`](promisetracker-submissions-laravel.md).

## Why

AdvoKC's tracker-agent dashboard drafts short, sourced updates on promises from news a coordinator has accepted as evidence. The coordinator edits and approves each one. Today they then log in to the Promise Tracker admin and retype it.

This API lets the coordinator **publish the approved update live on promisetracker.ng** from the dashboard, using a token the backend issued to them. **Owner decisions 2026-11-27:** the coordinator's approval is the final editorial step, with no Promise Tracker editor review first. An update may also **change the promise's rating**, exactly as an update made in the admin does. The coordinator (or a Promise Tracker editor) can take it down again.

## How updates work on Promise Tracker today (what this API must reproduce)

Measured from `/view/promise/{id}` responses:

- An update row has `id`, `promise_id`, `blog` (HTML), `status`, `update_type` (always `"update"` so far), `is_published` (`1`), `rating_source_url`, `promise_tracker_type`, `created_by`, `created_at`, `updated_at`.
- **Every update records a rating (`status`), and the promise's rating follows its latest update.** For example, promise `7845cb92…` has an `in_the_works` update (March 2025) followed by a `broken` one (June 2025, "Therefore, we rate this promise Broken"), and the promise is now `broken`. A rating change *is* an update.
- Some rows hold the admin form placeholder `"Select Option"` as `status`. Please never store it for agent updates.
- The `blog` starts with the headline as its own first paragraph (often bold), then the body. It ends with a closing line in plain text ("This promise is rated 'In The Works'"). The closing line has no link, because it already sits on the promise's page.
- The promise also carries `update_count` and `last_updated_at`. Our monitor reads both, so creating or unpublishing an update must keep them right, as the admin does.

## What we need from the backend

1. **A personal API key for each Promise Tracker user who updates meters**, issued in the Promise Tracker admin.
2. **Four endpoints:** `whoami`, `publish`, `get`, `unpublish`.
3. In the admin: a list of agent-published updates (who, when, which token) with an **Unpublish** action for editors, and token revocation.

## Hard rules for the backend

- **Ratings move only through `status`, and only from the rating we expect.** Every publish sends `status` (the rating this update records) and `previous_status` (the rating the update was written against). If the promise's current public rating isn't `previous_status`, refuse with **409 `rating_moved`** and change nothing. That stops a stale draft from overwriting a newer rating.
- **Re-rating needs its own scope.** `status != previous_status` requires the token scope `updates:rate` (403 otherwise). Then set the update's `status`, and the promise's `status` and `last_published_status`, to the new rating, as an admin rating change does. Never accept `not_yet_rated` as a new rating, or a placeholder such as `"Select Option"` (422).
- **Undo restores the rating.** Unpublishing an update that changed the rating puts `previous_status` back, unless a later published update has rated the promise since (then the later one governs, as on the timeline).
- **Scope is enforced server-side.** A key can only publish to promises on its meters. It can only read or unpublish updates published **by its own Promise Tracker user** (with this key or an earlier key of the same user), so routine key rotation doesn't strand older updates.
- **Untrusted HTML.** Sanitise `body_html`, or re-render it from `body_markdown`. Allow only `<p>`, `<a href>` (http/https), `<em>`, `<strong>`.
- **Idempotent publish, across all keys.** The same `Idempotency-Key` (our article id) never creates a second update, whichever key sends it. Make it unique on its own, **not** per key. If it was first used by a different user's key, answer 409 `idempotency_conflict`. Our side also reserves the article before calling you, so one article is only ever sent by one person.

## API keys (tokens)

- **One key per Promise Tracker user** (owner decision 2026-11-27). The key belongs to the person who already updates those meters in the admin, so a published update is **posted as that person**, exactly as if they had added it in the admin. It is created by their user (`created_by` = their Promise Tracker user id) and credited the way their own updates are. Nobody posts under a shared or organisation account.
- **Its meters are that user's meters:** the meters they maintain on Promise Tracker, which `whoami` returns. Our dashboard also requires the same person to be assigned to the meter on our side.
- They paste the key into our dashboard themselves. Our admins never handle another person's key.
- **Same email on both sides (owner decision 2026-11-27).** `whoami` must return the email of the Promise Tracker account the key belongs to. Our dashboard accepts a key only when that email matches the email the person signs in with on our dashboard (case-insensitive). Keys whose `whoami` has no email are refused. Please keep each staff member's email in the Promise Tracker admin the same as the one we give them.
- **Format:** opaque bearer string, high entropy (≥ 32 random bytes), with a recognisable prefix (for example `ptsub_`) so leaked tokens can be found by secret scanners.
- **Scopes:** `updates:publish` allows the four endpoints below for updates that keep the promise's rating. `updates:rate` additionally allows an update to change the rating. Issue `updates:rate` only to coordinators trusted to rate. A token can't edit or delete other updates, change anything else on a promise, or read unpublished content beyond its own updates.
- **Lifetime:** has an expiry (we suggest at most 90 days), and an admin can revoke it at any time. Revoking a token does not unpublish what it published.
- **Storage (backend side):** store only a hash of the token. Show the token once, when it's issued. Never log it.
- **Sent as:** `Authorization: Bearer <token>`.

## Common rules

- **Base URL:** `https://admin.promisetracker.ng/api/v1/promise-tracker/agent-updates`. Change it if you prefer; it's one config value on our side (`submissions.base_url`).
- **Envelope:** the existing one, `{"success": bool, "data": ..., "message": str}`.
- **IDs:** meter and promise ids are the same UUIDs the public API already returns. `update_id` is the id of the promise update (the same id that appears in `updates[]` on `/view/promise/{id}`), as a string.
- **Timestamps:** ISO-8601 with an offset.
- **Rate:** we send at most 1 request per second, one at a time, with an identifying `User-Agent`. A `429` with `Retry-After` is respected. We retry 5xx and timeouts with backoff; a POST retry always carries the same `Idempotency-Key`.
- **HTTPS only.** We never follow redirects (the token must not travel to another host).

| Status | Meaning |
|---|---|
| 401 | Token missing, unknown, expired or revoked |
| 403 | Token valid, but the meter isn't in its scope, or it lacks `updates:publish` |
| 404 | Promise or update not found, or not published by this token |
| 409 | `data.code = "rating_moved"` (with `data.current_status`): the promise's rating isn't `previous_status`. `data.code = "idempotency_conflict"`: key reused with a different payload |
| 422 | Payload failed validation. `data.errors` is a list of `{field, message}` |
| 429 | Slow down |

## `GET /whoami`

Validates a token when a coordinator saves it in our dashboard.

```json
{
  "success": true,
  "data": {
    "token_id": "b1c2…",
    "holder_name": "the Promise Tracker user's display name",
    "email": "the Promise Tracker user's email (must match their dashboard sign-in)",
    "meter_ids": ["6f1e…", "a903…"],
    "scopes": ["updates:publish", "updates:rate"],
    "expires_at": "2027-02-17T00:00:00+00:00"
  },
  "message": "ok"
}
```

## `POST /` (publish an update)

**Headers:** `Authorization: Bearer …`, `Idempotency-Key: <our article_id UUID>`.

```json
{
  "meter_id": "6f1e…",
  "promise_id": "0768fc43-0117-49a5-a113-8d8dfb011acc",
  "update_type": "update",
  "headline": "Lagos opens second phase of the Red Line rail",
  "body_markdown": "…60–100 words with [descriptive links](https://…)… This promise is rated, ‘IN THE WORKS.’",
  "body_html": "<p>…same text, rendered; only <p>, <a href>, <em>, <strong></p>",
  "status": "in_the_works",
  "previous_status": "in_the_works",
  "rating_source_url": null,
  "sources": [
    {"url": "https://…", "title": "…", "publisher": "…", "published_date": "2026-11-12"}
  ],
  "external_ref": "tracker-agents:article:<article_id>",
  "approved_at": "2026-11-19T09:12:00+00:00"
}
```

**Backend behaviour:**

- **Fields:** `status` and `previous_status` are rating values (`kept | broken | stalled | in_the_works | compromised | not_yet_rated`). `rating_source_url` is set only when the update re-rates (our first cited source). The body's closing line is plain text, never a link to the page it's on. We send it as "This promise is rated, 'X.'", or "is now rated" for a re-rate.
- **Checks, in order:**
  - 403 if `meter_id` isn't in the token's scope.
  - 422 if `promise_id` doesn't belong to `meter_id`, if the promise or its meter isn't published or active, or if a rating value is invalid (including a new rating of `not_yet_rated`).
  - 403 if `status != previous_status` and the token lacks `updates:rate`.
  - 409 `rating_moved` if the promise's current public rating isn't `previous_status`.
- **Creates a published update** on that promise in one transaction:
  - The row has `is_published = "1"`, `update_type = "update"` and `status` as sent, and is dated now. `rating_source_url` is set as sent.
  - `blog` is the headline as the first paragraph (bold, like your own updates), then the sanitised body.
  - The update is created **as the key's user** (`created_by` = their user id) and credited exactly like the updates they post in the admin, with the sources as its evidence links.
  - The promise's `update_count` and `last_updated_at` are updated.
  - When `status != previous_status`, the promise's `status` and `last_published_status` become `status`.
  - It appears on promisetracker.ng immediately.
- **Idempotent:** the same key with the same payload returns the original update (200). The same key with a different payload returns 409. A key whose update was unpublished still returns that update (200, `state: "unpublished"`): it is never published a second time.

**Response (`201 Created`):**

```json
{
  "success": true,
  "data": {
    "update_id": "e0a1…",
    "state": "published",
    "public_url": "https://promisetracker.ng/blog/0768fc43-…",
    "published_at": "2026-11-20T09:00:00+00:00",
    "promise_status": "in_the_works"
  },
  "message": "published"
}
```

## `GET /{update_id}`

We check live updates once a day (at most 1 request per second), so the coordinator learns if an editor took one down or edited it.

```json
{
  "success": true,
  "data": {
    "update_id": "e0a1…",
    "state": "published | unpublished",
    "unpublished_by": "token | editor | null",
    "note": "editor's or publisher's reason, or null",
    "status": "the rating this update records now",
    "promise_status": "the promise's public rating now",
    "edited_at": "when a Promise Tracker editor last changed this update's text or rating, or null",
    "updated_at": "…"
  },
  "message": "ok"
}
```

## `DELETE /{update_id}` (unpublish)

Takes one of **this token's** updates down (`is_published = "0"`), in one transaction:
- It updates `update_count` and `last_updated_at`.
- If the update changed the rating and no later published update has rated the promise, it restores `previous_status` as the promise's `status` and `last_published_status`.

Idempotent: unpublishing an already-unpublished update returns 200 with the same body. It returns the same shape as `GET`, with `state: "unpublished"`, `unpublished_by: "token"`, and `promise_status` = the rating after the take-down. 404 for another token's update.

An editor unpublishing an agent update in the admin follows the same rating rule.

## Public API change (optional)

If it's easy, add `"agent_update": true` (or the `external_ref`) to each `updates[]` entry on `/view/promise/{id}` that came from this API. It would let us show it on our side without an extra call. Not required.

## Open questions for the backend team

*Answered while implementing (2026-11-30):* only Super Administrators issue and revoke keys (admin page or `php artisan pt:token:issue`), and every issue and revoke is logged. `previous_status` is compared with `last_published_status`, falling back to `status`.

*Answered from your data (tell us if wrong):*
- The closing line stays, as plain text with no self-link.
- The headline goes first in `blog`.
- `update_type` is `"update"`.
- Attribution (owner decision): the update is posted as the key's user, like their own admin updates.

1. Who can issue API keys (and the `updates:rate` scope) in the admin, and is there an audit trail for issuing and revoking them?
2. Is a draft rating in `status` that differs from `last_published_status` ever used on purpose? We compare `previous_status` with the **public** rating (`last_published_status`, falling back to `status`).
