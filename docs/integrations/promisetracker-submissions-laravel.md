# Promise Tracker agent updates: Laravel implementation guide

**For:** the Promise Tracker backend team. **Implements:** [`promisetracker-submissions.md`](promisetracker-submissions.md) (the contract). **Status:** implemented 2026-11-30 on branch `agent-updates-api` of `AdvoKC/promise_tracker`. The real code differs where this draft says ADAPT; see the [deploy runbook](promisetracker-agent-updates-deploy.md) for what was built and how to deploy it. Draft v2.1, 2026-11-27 (updates are published live and may change the rating, as admin updates do; the v1 review-queue design of 2026-11-20 is superseded).

This is a starting point, not drop-in code. We haven't seen your codebase, so every place that touches your existing models is marked **ADAPT**. Those are the `Promise`, `PromiseUpdate` and `Meter` models, their column names, and how a promise belongs to a meter. The rest (tokens, middleware, endpoints, errors) can be used largely as written. It targets Laravel 11+ and PHP 8.2+.

## What you're building

1. **API keys (publishing tokens).** Each key belongs to **one Promise Tracker user**: the person who updates those meters in the admin today. Updates published with it are **created as that user**, so they appear exactly like the updates that person posts by hand. A key covers that user's meters, expires, can be revoked, and is stored only as a SHA-256 hash. Staff issue keys with an Artisan command, or from an admin screen that calls the same service.
2. **Four endpoints** under `/api/v1/promise-tracker/agent-updates`: `GET whoami`, `POST /` (publish), `GET {update}` and `DELETE {update}` (unpublish).
3. **Published updates.** A publish creates a normal promise update with `is_published = "1"`: it is live on promisetracker.ng at once.
   - Like every update, it records a rating (`status`). Usually that is the promise's current rating.
   - With the `updates:rate` scope, it may set a new one, and then the promise's rating follows, exactly as when an editor rates through an update.
   - The client always says which rating it expects to replace (`previous_status`). A stale draft therefore can't overwrite a newer rating (409 `rating_moved`).
   - An `agent_updates` row records which token published which update and the rating move it made. The token can see and unpublish only its own, and unpublishing restores the previous rating when nothing later rated the promise.
4. **Admin:** a list of agent-published updates with an **Unpublish** button for editors, and token issuing and revocation.

Our client is already built and tested against this contract. It sends at most 1 request per second, retries only with the same `Idempotency-Key`, and never follows redirects.

## 1. Migrations

```php
// database/migrations/2026_11_20_000001_create_submission_tokens_table.php
Schema::create('submission_tokens', function (Blueprint $t) {
    $t->uuid('id')->primary();
    $t->foreignId('user_id')->constrained('users'); // ADAPT: your admin users table; updates are posted as this user
    $t->string('holder_name');                   // copied from the user, for whoami
    $t->string('holder_email')->nullable();      // for your records; never returned by the API
    $t->char('token_hash', 64)->unique();        // sha256 of the full token
    $t->char('last4', 4);
    $t->json('meter_ids');                       // ["6f1e…", …] meter UUIDs as strings
    $t->json('scopes');                          // ["updates:publish"] or ["updates:publish", "updates:rate"]
    $t->timestamp('expires_at');
    $t->timestamp('revoked_at')->nullable();
    $t->timestamp('last_used_at')->nullable();
    $t->foreignId('created_by')->nullable();     // ADAPT: your admin users table
    $t->timestamps();
});

// database/migrations/2026_11_27_000002_create_agent_updates_table.php
Schema::create('agent_updates', function (Blueprint $t) {
    $t->uuid('id')->primary();
    $t->foreignUuid('token_id')->constrained('submission_tokens');
    $t->uuid('idempotency_key');
    $t->char('payload_hash', 64);
    $t->uuid('meter_id');
    $t->uuid('promise_id');
    $t->uuid('promise_update_id');               // ADAPT: type of your updates' primary key
    $t->string('headline', 200);
    $t->text('body_markdown');
    $t->json('sources');
    $t->string('external_ref', 200);
    $t->string('status', 20);                     // the rating this update records
    $t->string('previous_status', 20);            // the rating it replaced (== status unless re-rated)
    $t->string('rating_source_url', 2048)->nullable();
    $t->timestamp('approved_at');
    $t->timestamp('edited_at')->nullable();       // set when an editor changes its text or rating
    $t->timestamp('unpublished_at')->nullable();
    $t->string('unpublished_by', 10)->nullable(); // token | editor
    $t->text('note')->nullable();                 // reason given when unpublished
    $t->timestamps();
    $t->unique('idempotency_key');               // across ALL keys: one article = one update
    $t->unique('promise_update_id');
});
```

## 2. Models

```php
// app/Models/SubmissionToken.php
class SubmissionToken extends Model
{
    use HasUuids;

    protected $guarded = [];
    protected $hidden = ['token_hash'];
    protected $casts = [
        'meter_ids' => 'array', 'scopes' => 'array',
        'expires_at' => 'datetime', 'revoked_at' => 'datetime', 'last_used_at' => 'datetime',
    ];

    /** The Promise Tracker user the key belongs to: updates are posted as them. */
    public function user(): BelongsTo
    {
        return $this->belongsTo(User::class);   // ADAPT: your admin users model
    }

    public function isUsable(): bool
    {
        return $this->revoked_at === null && $this->expires_at->isFuture();
    }

    public function covers(string $meterId): bool
    {
        return in_array(strtolower($meterId), array_map('strtolower', $this->meter_ids), true);
    }
}

// app/Models/AgentUpdate.php
class AgentUpdate extends Model
{
    use HasUuids;

    protected $guarded = [];
    protected $casts = ['sources' => 'array', 'approved_at' => 'datetime', 'unpublished_at' => 'datetime'];

    public function promiseUpdate(): BelongsTo
    {
        return $this->belongsTo(PromiseUpdate::class, 'promise_update_id')->withTrashed(); // ADAPT
    }

    public function token(): BelongsTo
    {
        return $this->belongsTo(SubmissionToken::class, 'token_id');
    }

    /** Live unless we recorded an unpublish, or an editor unpublished/deleted it in the admin. */
    public function currentState(): string
    {
        $u = $this->promiseUpdate;
        $live = $this->unpublished_at === null && $u !== null && ! $u->trashed()
            && (string) $u->is_published === '1';
        return $live ? 'published' : 'unpublished';
    }

    /** "editor" covers changes made in the admin without going through this API. */
    public function unpublishedBy(): ?string
    {
        return $this->currentState() === 'published' ? null : ($this->unpublished_by ?? 'editor');
    }
}
```

## 3. Issuing tokens

A token is `ptsub_` followed by 48 random characters. `Str::random` uses `random_bytes`, which gives about 285 bits of entropy. Only its hash is stored, and the full token is shown **once**.

```php
// app/Services/SubmissionTokens.php
class SubmissionTokens
{
    public const PREFIX = 'ptsub_';

    /** @return array{0: SubmissionToken, 1: string} the row and the plain token (show once) */
    public function issue(User $user, ?array $meterIds = null, int $days = 90, ?int $by = null): array
    {
        // Default: the meters this user maintains. ADAPT to how meters are assigned to staff.
        $meterIds ??= $user->meters()->pluck('id')->all();
        $plain = self::PREFIX . Str::random(48);
        $token = SubmissionToken::create([
            'user_id' => $user->id,
            'holder_name' => $user->name,
            'holder_email' => $user->email,
            'token_hash' => hash('sha256', $plain),
            'last4' => substr($plain, -4),
            'meter_ids' => array_values(array_map('strtolower', $meterIds)),
            'scopes' => ['updates:publish'],
            'expires_at' => now()->addDays(min($days, 90)),
            'created_by' => $by,
        ]);
        Log::info('submission_token.issued', [            // never log $plain
            'token_id' => $token->id, 'user_id' => $user->id, 'meters' => $token->meter_ids, 'by' => $by,
        ]);
        return [$token, $plain];
    }

    public function revoke(SubmissionToken $token, ?int $by = null): void
    {
        $token->update(['revoked_at' => now()]);
        Log::info('submission_token.revoked', ['token_id' => $token->id, 'by' => $by]);
    }

    public function find(?string $plain): ?SubmissionToken
    {
        if (! is_string($plain) || ! str_starts_with($plain, self::PREFIX) || strlen($plain) > 200) {
            return null;
        }
        return SubmissionToken::where('token_hash', hash('sha256', $plain))->first();
    }
}
```

```php
// routes/console.php
Artisan::command('pt:token:issue {user : admin user id or email} {--meter=*} {--days=90}', function (SubmissionTokens $tokens) {
    $user = User::where('id', $this->argument('user'))->orWhere('email', $this->argument('user'))->firstOrFail(); // ADAPT
    $meters = $this->option('meter') ?: null;   // default: the meters this user maintains
    if ($meters !== null) {
        $known = Meter::whereIn('id', $meters)->pluck('id')->map(fn ($id) => strtolower($id))->all(); // ADAPT
        if (count($known) !== count($meters)) {
            $this->error('Unknown meter id in --meter.');
            return 1;
        }
    }
    [$token, $plain] = $tokens->issue($user, $meters, (int) $this->option('days'));
    $this->info("Token for {$token->holder_name}, expires {$token->expires_at->toDateString()}:");
    $this->line($plain);
    $this->warn('Copy it now and give it to that user privately. It cannot be shown again.');
})->purpose('Issue a Promise Tracker agent-updates (publishing) token');

Artisan::command('pt:token:revoke {id}', function (SubmissionTokens $tokens) {
    $tokens->revoke(SubmissionToken::findOrFail($this->argument('id')));
    $this->info('Revoked.');
});

Artisan::command('pt:token:list', function () {
    $this->table(['id', 'holder', 'meters', '…last4', 'expires', 'revoked', 'last used'],
        SubmissionToken::orderByDesc('created_at')->get()->map(fn ($t) => [
            $t->id, $t->holder_name, count($t->meter_ids), $t->last4,
            $t->expires_at->toDateString(), $t->revoked_at?->toDateString() ?? '-', $t->last_used_at?->diffForHumans() ?? 'never',
        ]));
});
```

Example: `php artisan pt:token:issue amina@advokc.example --days=90` (her own meters), or add `--meter=6f1e…` to limit it.

To issue tokens from the admin panel instead, call `SubmissionTokens::issue()` from that screen and show the plain token once on the confirmation page. Limit the screen to the staff allowed to issue tokens; that's open question 1 in the contract. A user may also be allowed to issue their own key from their profile page.

## 4. Envelope and errors

Every response uses the existing envelope. Validation errors need the contract's shape, `data.errors: [{field, message}]`, rather than Laravel's default `{"errors": {"field": [...]}}`.

```php
// app/Http/Controllers/Api/Envelope.php
trait Envelope
{
    protected function ok(mixed $data, string $message = 'ok', int $status = 200): JsonResponse
    {
        return response()->json(['success' => true, 'data' => $data, 'message' => $message], $status);
    }

    protected function fail(int $status, string $message, mixed $data = null): JsonResponse
    {
        return response()->json(['success' => false, 'data' => $data, 'message' => $message], $status);
    }

    protected function invalid(array $errors): JsonResponse
    {
        $list = [];
        foreach ($errors as $field => $messages) {
            foreach ((array) $messages as $m) {
                $list[] = ['field' => $field, 'message' => $m];
            }
        }
        return $this->fail(422, 'validation failed', ['errors' => $list]);
    }
}
```

## 5. Token middleware

```php
// app/Http/Middleware/AuthenticateSubmissionToken.php
class AuthenticateSubmissionToken
{
    public function __construct(private SubmissionTokens $tokens) {}

    public function handle(Request $request, Closure $next): Response
    {
        $token = $this->tokens->find($request->bearerToken());
        if ($token === null || ! $token->isUsable()) {
            return response()->json(['success' => false, 'data' => null,
                'message' => 'token missing, unknown, expired or revoked'], 401);
        }
        if (! in_array('updates:publish', $token->scopes, true)) {
            return response()->json(['success' => false, 'data' => null,
                'message' => 'token lacks the updates:publish scope'], 403);
        }
        if ($token->last_used_at === null || $token->last_used_at->lt(now()->subMinutes(5))) {
            $token->forceFill(['last_used_at' => now()])->saveQuietly();
        }
        $request->attributes->set('submissionToken', $token);
        return $next($request);
    }
}
```

Make sure no request logger, APM or error tracker records the `Authorization` header for these routes. Sentry, Telescope and Laravel's own exception context can all capture headers.

## 6. Routes and rate limit

```php
// bootstrap/app.php → withMiddleware(): $middleware->alias(['submission.token' => AuthenticateSubmissionToken::class]);

// AppServiceProvider::boot()
RateLimiter::for('agent-updates', fn (Request $r) =>
    Limit::perMinute(60)->by(optional($r->attributes->get('submissionToken'))->id ?: $r->ip()));

// routes/api.php  (the 'api' prefix is added by Laravel → /api/v1/promise-tracker/agent-updates/…)
Route::prefix('v1/promise-tracker/agent-updates')
    ->middleware(['submission.token', 'throttle:agent-updates'])
    ->group(function () {
        Route::get('whoami', [AgentUpdateController::class, 'whoami']);
        Route::post('/', [AgentUpdateController::class, 'store']);
        Route::get('{update}', [AgentUpdateController::class, 'show']);       // ADAPT: ->whereUuid if your ids are UUIDs
        Route::delete('{update}', [AgentUpdateController::class, 'destroy']);
    });
```

When the throttle trips, Laravel answers 429 with `Retry-After`, which our client already respects.

## 7. Controller

`{update}` in the routes is the **promise update id** (`promise_update_id`), because that's the id the public API shows and the one we store.

```php
// app/Http/Controllers/Api/AgentUpdateController.php
class AgentUpdateController extends Controller
{
    use Envelope;

    private const RATINGS = ['kept', 'broken', 'stalled', 'in_the_works', 'compromised', 'not_yet_rated'];
    private const FORBIDDEN = ['last_published_status', 'rating'];   // ratings move only via `status`

    public function whoami(Request $request): JsonResponse
    {
        $t = $request->attributes->get('submissionToken');
        return $this->ok([
            'token_id' => $t->id,
            'holder_name' => $t->holder_name,
            'email' => $t->user->email,   // ADAPT; required: our dashboard matches it to the sign-in email
            'meter_ids' => $t->meter_ids,
            'scopes' => $t->scopes,
            'expires_at' => $t->expires_at->toIso8601String(),
        ]);
    }

    public function store(Request $request): JsonResponse
    {
        /** @var SubmissionToken $t */
        $t = $request->attributes->get('submissionToken');

        $key = (string) $request->header('Idempotency-Key');
        if (! Str::isUuid($key)) {
            return $this->invalid(['Idempotency-Key' => ['header must be a UUID']]);
        }
        $hash = hash('sha256', $request->getContent()); // our client re-sends byte-identical bodies

        if ($existing = AgentUpdate::where('idempotency_key', $key)->first()) {
            $sameUser = $existing->token->user_id === $t->user_id;              // ADAPT
            return $sameUser && $existing->payload_hash === $hash
                ? $this->ok($this->receipt($existing))                 // 200: same update, never a 2nd
                : $this->fail(409, 'Idempotency-Key reused with a different payload',
                    ['code' => 'idempotency_conflict']);
        }

        if ($bad = array_values(array_intersect(self::FORBIDDEN, array_keys($request->all())))) {
            return $this->invalid([$bad[0] => ['send the rating as status']]);
        }

        $v = Validator::make($request->all(), [
            'meter_id' => ['required', 'uuid'],
            'promise_id' => ['required', 'uuid'],
            'headline' => ['required', 'string', 'max:200'],
            'body_markdown' => ['required', 'string', 'max:5000'],
            'body_html' => ['required', 'string', 'max:20000'],   // accepted but NOT trusted, see below
            'update_type' => ['required', Rule::in(['update'])],
            'status' => ['required', Rule::in(self::RATINGS)],
            'previous_status' => ['required', Rule::in(self::RATINGS)],
            'rating_source_url' => ['nullable', 'url:https', 'max:2048'],
            'sources' => ['required', 'array', 'min:1', 'max:20'],
            'sources.*.url' => ['required', 'url:https', 'max:2048'],
            'sources.*.title' => ['nullable', 'string', 'max:300'],
            'sources.*.publisher' => ['nullable', 'string', 'max:200'],
            'sources.*.published_date' => ['nullable', 'date_format:Y-m-d'],
            'external_ref' => ['required', 'string', 'max:200'],
            'approved_at' => ['required', 'date'],
        ]);
        if ($v->fails()) {
            return $this->invalid($v->errors()->toArray());
        }
        $in = $v->validated();

        if (! $t->covers($in['meter_id'])) {
            return $this->fail(403, "this token doesn't cover meter {$in['meter_id']}");
        }
        // ADAPT: how a promise belongs to a meter, and how a published promise is marked.
        $promise = Promise::whereKey($in['promise_id'])
            ->where('meter_id', $in['meter_id'])
            ->where('is_published', '1')
            ->first();
        if ($promise === null) {
            return $this->invalid(['promise_id' => ['published promise not found on this meter']]);
        }
        $rerates = $in['status'] !== $in['previous_status'];
        if ($rerates && $in['status'] === 'not_yet_rated') {
            return $this->invalid(['status' => ['an update cannot set a promise back to not yet rated']]);
        }
        if ($rerates && ! in_array('updates:rate', $t->scopes, true)) {
            return $this->fail(403, "this token can't change ratings (scope updates:rate)");
        }

        $row = DB::transaction(function () use ($t, $key, $hash, $in, $promise, $rerates) {
            // Lock the promise so two publishes can't both pass the rating check.
            $promise = Promise::whereKey($promise->id)->lockForUpdate()->first();   // ADAPT
            $public = $promise->last_published_status ?? $promise->status;
            if ($public !== $in['previous_status']) {
                return ['rating_moved' => $public];                 // nothing written
            }
            // Re-render from markdown and drop any raw HTML; never store body_html as sent.
            $html = Str::markdown($in['body_markdown'], [
                'html_input' => 'strip', 'allow_unsafe_links' => false,
            ]);
            // ADAPT: your PromiseUpdate columns. The headline is the first paragraph, as in
            // your own updates; the closing line arrives as plain text (no self-link).
            $update = PromiseUpdate::create([
                'promise_id' => $promise->id,
                'blog' => '<p><strong>' . e($in['headline']) . '</strong></p>' . $html,
                'status' => $in['status'],
                'rating_source_url' => $in['rating_source_url'] ?? null,
                'update_type' => 'update',
                'is_published' => '1',
                'created_by' => $t->user_id,        // ADAPT: posted AS this user, like their admin updates
            ]);
            // ADAPT: do here whatever your admin does when an update is saved.
            $promise->update_count = $promise->updates()->where('is_published', '1')->count();
            $promise->last_updated_at = now();
            if ($rerates) {
                $promise->status = $in['status'];
                $promise->last_published_status = $in['status'];
            }
            $promise->save();
            return AgentUpdate::create([
                'token_id' => $t->id,
                'idempotency_key' => $key,
                'payload_hash' => $hash,
                'meter_id' => strtolower($in['meter_id']),
                'promise_id' => $in['promise_id'],
                'promise_update_id' => $update->id,
                'headline' => $in['headline'],
                'body_markdown' => $in['body_markdown'],
                'sources' => $in['sources'],
                'external_ref' => $in['external_ref'],
                'status' => $in['status'],
                'previous_status' => $in['previous_status'],
                'rating_source_url' => $in['rating_source_url'] ?? null,
                'approved_at' => $in['approved_at'],
            ]);
        });
        if (is_array($row)) {
            return $this->fail(409, 'the promise rating changed',
                ['code' => 'rating_moved', 'current_status' => $row['rating_moved']]);
        }

        Log::info('agent_update.published', ['update_id' => $row->promise_update_id,
            'token_id' => $t->id, 'promise_id' => $row->promise_id]);
        return $this->ok($this->receipt($row), 'published', 201);
    }

    public function show(Request $request, string $update): JsonResponse
    {
        $row = $this->own($request, $update);
        return $row === null ? $this->fail(404, 'update not found') : $this->ok($this->status($row));
    }

    public function destroy(Request $request, string $update): JsonResponse
    {
        $row = $this->own($request, $update);
        if ($row === null) {
            return $this->fail(404, 'update not found');
        }
        if ($row->currentState() === 'published') {             // idempotent: no-op when already down
            DB::transaction(fn () => $this->takeDown($row, 'token', null));
            Log::info('agent_update.unpublished', ['update_id' => $row->promise_update_id,
                'token_id' => $row->token_id, 'by' => 'token']);
        }
        return $this->ok($this->status($row->fresh()));
    }

    /**
     * Unpublish, keeping the promise consistent. Used by destroy() AND the admin's editor
     * Unpublish button. If this update set the rating and no later published update exists,
     * the rating goes back to previous_status; otherwise the latest update keeps governing.
     */
    public function takeDown(AgentUpdate $row, string $by, ?string $note): void
    {
        $promise = Promise::whereKey($row->promise_id)->lockForUpdate()->first();   // ADAPT
        $row->promiseUpdate->update(['is_published' => '0']);                         // ADAPT
        $row->update(['unpublished_at' => now(), 'unpublished_by' => $by, 'note' => $note]);
        $later = $promise->updates()->where('is_published', '1')
            ->where('created_at', '>', $row->promiseUpdate->created_at)->exists();    // ADAPT
        if ($row->status !== $row->previous_status && ! $later) {
            $promise->status = $row->previous_status;
            $promise->last_published_status = $row->previous_status;
        }
        $promise->update_count = $promise->updates()->where('is_published', '1')->count();
        $promise->last_updated_at = now();
        $promise->save();
    }

    /** Only updates published by THIS key's user (any of their keys): anything else is a 404. */
    private function own(Request $request, string $update): ?AgentUpdate
    {
        $t = $request->attributes->get('submissionToken');
        return AgentUpdate::where('promise_update_id', $update)
            ->whereHas('token', fn ($q) => $q->where('user_id', $t->user_id))   // ADAPT
            ->first();
    }

    private function receipt(AgentUpdate $a): array
    {
        return [
            'update_id' => (string) $a->promise_update_id,
            'state' => $a->currentState(),
            'public_url' => "https://promisetracker.ng/blog/{$a->promise_id}",   // ADAPT if it differs
            'published_at' => $a->created_at->toIso8601String(),
            'promise_status' => $this->publicRating($a),
        ];
    }

    private function publicRating(AgentUpdate $a): ?string
    {
        $p = Promise::find($a->promise_id);                                            // ADAPT
        return $p ? ($p->last_published_status ?? $p->status) : null;
    }

    private function status(AgentUpdate $a): array
    {
        return [
            'update_id' => (string) $a->promise_update_id,
            'state' => $a->currentState(),
            'unpublished_by' => $a->unpublishedBy(),
            'note' => $a->note,
            'status' => $a->promiseUpdate->status,                                     // ADAPT
            'promise_status' => $this->publicRating($a),
            'edited_at' => $a->edited_at?->toIso8601String(),
            'updated_at' => $a->updated_at->toIso8601String(),
        ];
    }
}
```

**Note on scope:** `show()` and `destroy()` find updates published by the *same Promise Tracker user*, with any of their keys. When a key is replaced, its owner can still check and unpublish older updates. Another user's key gets 404. Our side checks each update with the key it was published with while that key is still valid, and otherwise with the publisher's current key.

## 8. Admin changes (small)

- **Agent updates list:** a screen listing `agent_updates` newest first (promise, headline, holder, published at, state) with a link to the update. Add a "via tracker-agent" label on these updates wherever editors see updates.
- **Editor unpublish:** a button that calls `takeDown($row, 'editor', $note)`, so the rating rule is the same as for the API. The note is shown to the coordinator in our dashboard. Unpublishing or deleting the update elsewhere in the admin also reads as `unpublished` by `editor`.
- **Editor edits:** when an editor saves changes to an agent-published update (text or rating), set `agent_updates.edited_at = now()`. We tell the coordinator about it the next day.
- **Tokens screen (optional):** list, issue and revoke tokens using `SubmissionTokens`. Restrict it to senior staff. Revoking a token does not unpublish anything.

## 9. Tests to have (Pest or PHPUnit feature tests)

1. **`whoami`:** no token, wrong prefix, unknown, expired or revoked all return 401. A token without `updates:publish` returns 403. A valid token returns 200 with the meters and `expires_at`.
2. **Publish refused:**
   - A meter outside the token returns 403.
   - A promise on another meter, or an unpublished one, returns 422 with `data.errors[0].field === 'promise_id'`.
   - A missing `Idempotency-Key` returns 422.
   - A body with `rating` or `last_published_status` returns 422. So does an invalid `status` (for example `"Select Option"`), or a new rating of `not_yet_rated`.
3. **Valid publish (same rating):** returns 201 with `state: "published"`, `update_id` and `promise_status`. It creates an update with `is_published = "1"` and `status = previous_status`, visible on the public `/view/promise/{id}` with the headline first. The promise's rating is unchanged, and `update_count` and `last_updated_at` are updated.
4. **Ratings:**
   - `previous_status` different from the public rating returns 409 `rating_moved` with `current_status`, and nothing is written.
   - A re-rate without `updates:rate` returns 403.
   - A re-rate with `updates:rate` sets the update's `status` and the promise's `status` and `last_published_status`.
   - Unpublishing it (API or editor) restores `previous_status`, unless a later published update exists.
   - Two concurrent publishes against the same `previous_status`: one wins and the other gets 409.
5. **Idempotency:** the same key with the same body returns 200 with the same `update_id` and adds no second update. The same key with a different body returns 409. The same key after an unpublish returns 200 `unpublished` and does not republish.
6. **HTML safety:** a `<script>` or `onerror=` in `body_markdown` or `body_html` never reaches the stored `blog`; `javascript:` links are dropped.
7. **Status and unpublish:**
   - `GET {id}` is `published`, with `status`, `promise_status` and `edited_at`. `edited_at` is set after an editor edit.
   - `DELETE {id}` makes it `unpublished`/`token`, hides it from the public API, returns `promise_status`, and is idempotent.
   - An editor unpublish in the admin reads as `unpublished`/`editor` with the note.
   - Another token's id returns 404 for both `GET` and `DELETE`.
8. **Throttle:** the 61st request in a minute returns 429 with `Retry-After`.
9. **Logging:** the `Authorization` header and the plain token appear in no log line, which you can check with `Log::spy()`.

## 10. Rolling it out

1. Deploy to staging and give us the staging base URL. We point `submissions.base_url` at it and publish one real test update on a test promise end to end, then unpublish it.
2. Issue a token for one coordinator on one meter. Check that whoami works in our dashboard (Promise Tracker token page).
3. Go live: switch our base URL to production, issue the real tokens, and we set `submissions.enabled: true`. From then on, a coordinator's **Publish on Promise Tracker** puts the update live at once.

Please also answer the open questions at the end of the contract. Question 1 decides who may issue keys. Question 2 (draft ratings) decides which rating `previous_status` is compared with.
