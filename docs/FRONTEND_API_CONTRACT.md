# Frontend API Contract: Publishing Queue Vertical Slice

**Status:** contract inventory for the first React migration slice  
**Source of truth:** current FastAPI routes and projections in `tgfarm/api.py`  
**Scope:** list → post details → safe delivery reconciliation, including fenced restart recovery.

## Read model

### `GET /api/posts`

Query parameters:
- `status` (optional): exact post status filter
- `channel_id` (optional)
- `hook_style` (optional)
- `variant` (optional)
- `limit` (1–500, default 50)

Response envelope: `{ "posts": PostListItem[] }`.

The current list projection (`_post_view(detail=False)`) includes:
- Identity and routing: `id`, `channel`, `channel_title`, `platform`
- Editorial metadata: `angle`, `post_format`, `hook`, `excerpt`, `chars`, `quality`
- Lifecycle: `status`, `scheduled_at`, `published_at`, `created_at`, `edited_at`, `reject_reason`
- Media references: `cover: { id } | null`, `video: { id } | null`
- Performance snapshot: `er`, `ctr`, `impressions`, `opens`, `views`
- Telegram delivery reference: `tg_message_id`
- Recovery availability: `publish_recovery_available` (boolean; true when status is `publish_unknown`, `draft`, `gated`, or `scheduled` and a persisted claim token remains). The claim token, `expected_updated_at`, and `expected_context_version` are absent from ordinary list/detail projections.
- Editorial-plan provenance fields forwarded by `plan_provenance(row, plan_labels)`

Date/time values are serialized by FastAPI from the backend datetime values. Treat nullable fields as nullable; do not manufacture zero-valued measurements or missing provenance.

### `GET /api/posts/{post_public_id}`

Returns the same common projection with detail fields added:
- `text`, `body`, `cta`, `sources`, `claims`, `hashtags`
- `format_reason`
- `external_url`, `remote_id`, `external_platform`
- `media[]` with `kind`, `path`, `sha`, `width`, `height`

Unknown post: HTTP 404. The frontend should preserve the queue context and show a local detail error rather than blanking the whole workspace.

### `GET /api/posts/{post_public_id}/trace`

Returns an ordered post event trace, current post status, media count, and the latest stats snapshot. This is the evidence timeline for explaining how a post reached its current state.

## Safe actions

### Reconcile a delivery outcome or recover a fenced attempt

`POST /api/posts/{post_public_id}/reconcile`

Request model:
- `action`: `confirm_published`, `confirm_takeover_published`, `retry_after_check`, or `recover_after_restart`
- `confirm_not_published`: boolean, defaults false
- `confirm_no_active_worker`: boolean, defaults false; required for `recover_after_restart` and `confirm_takeover_published`
- `expected_claim_token`: 32 lowercase hex characters; required for both recovery actions and must match the token returned by the scoped recovery read
- `expected_updated_at`: datetime string; required for all four actions by the HTTP route. Forward the exact string read before operator confirmation, preserving fractional seconds; do not round-trip it through JavaScript `Date` or fetch a replacement version after confirmation.
- `expected_context_version`: opaque string of 64 lowercase hex characters; required for all four actions. Read it from the same scoped context before confirmation and forward it unchanged. It binds the reviewed publication-proof journal and destination identity, which can change without changing `Post.updated_at`. Do not calculate it in the browser or replace it after confirmation.
- `publication_url`: optional URL evidence for either publication-confirmation action (maximum 2048 characters); a stored material URL may supply evidence when this is absent. The takeover drawer requires an entered URL.

Rules enforced by the backend:
1. Ordinary `confirm_published` and `retry_after_check` apply only to `publish_unknown` with no claim. All four actions require both the exact reviewed `updated_at` and `expected_context_version`; a changed row, publication-proof journal, or destination causes a conflict and requires a new operator review.
2. `confirm_published` requires material URL evidence bound to the stored publication identity. It atomically marks only the reviewed unknown row as published, then records publication evidence. A remaining claim returns HTTP 409 with an explanation that the previous worker may still be running; status, claim, and journal remain unchanged on refusal.
3. `retry_after_check` also requires `confirm_not_published=true` (otherwise HTTP 400). It conditionally moves the reviewed unknown row to `scheduled` with a fresh schedule timestamp. A remaining claim returns HTTP 409; this action cannot release a fence.
4. Recovery actions accept `publish_unknown`, `draft`, `gated`, or `scheduled` only while a claim remains. They require `confirm_no_active_worker=true`, the exact reviewed token, row version, and context version. This attestation is not a process-liveness check; the operator must first ensure workers are quiescent. No automatic recovery is performed after restart.
5. `recover_after_restart` additionally requires `confirm_not_published=true`. It conditionally parks every eligible row as `publish_unknown` while clearing only the reviewed token and heartbeat. This prevents an originally `scheduled` row from becoming automatically claimable. Recovery never publishes or authorizes a retry; after checking the destination, the operator must issue a separate `retry_after_check` against a newly reviewed context. This explicit recovery transition is separate from autonomous claim cleanup, which preserves a concurrent verdict.
6. `confirm_takeover_published` requires valid material URL evidence and conditionally resolves the exact reviewed fenced attempt to `published`, clearing its token/heartbeat and recording publication evidence. It does not send a post to a provider.
7. A replacement token or changed version/state/context returns HTTP 409 (`claim_changed`, `reconcile_state_changed`, `no_active_claim`, or `recovery_unavailable`, depending on the action). Missing post is HTTP 404. Missing required attestations/versions/token is HTTP 400; an invalid token/context-version shape is HTTP 422. No refusal authorizes an automatic re-read and resubmit.

The UI must never expose a one-click generic retry for `publish_unknown`. The operator must first inspect the destination, then choose either:
- “Пост найден, подтвердить публикацию”
- “Поста нет, разрешить повтор” with an explicit confirmation step.
- “Снять блокировку после перезапуска” only after confirming both that no post exists and that no worker is active; this action leaves the material needing reconciliation (`publish_unknown`) and requires a separate retry decision.

Drawer and review-board ordinary handlers read the scoped context before confirmation and stop before any confirmation or POST when a claim remains. The board offers opening the material for explicit recovery; it does not silently switch an ordinary action to a takeover. The drawer exposes both recovery actions for the four eligible statuses when `publish_recovery_available=true`, and suppresses “Опубликовать сейчас” while that fence is present. Recovery confirmations name the reviewed state/version and only a short token fingerprint; the POST forwards the exact full token, row version, and opaque context version held locally for that action. The recovery prompt and success toast explain that the material needs reconciliation and that retry is a separate action. A conflict is explained to the operator and requires a fresh review.

### Read a restart-recovery context

`GET /api/posts/{post_public_id}/publish-recovery` is authenticated and post-scoped. It returns `{ "ok": true, "status": "publish_unknown", "expected_claim_token": null, "expected_updated_at": "2026-12-22T12:00:00.123456", "expected_context_version": "<64 lowercase hex characters>" }` for an unknown post without a claim, enabling ordinary reconciliation. `expected_context_version` is additive to the earlier response. If a claim remains, the token is a 32-character lowercase hex string and the status may be `publish_unknown`, `draft`, `gated`, or `scheduled`. A missing post returns HTTP 404; other statuses return HTTP 409 `recovery_unavailable`, and non-unknown rows without a claim return HTTP 409 `no_active_claim`.

Read this context only for an explicit reconciliation/recovery action. The token is not part of list/detail projections and must not be logged, placed in the DOM in full, or persisted in frontend state beyond that action. If the context has no valid row version or 64-hex context version, or a recovery action has no valid token, stop before confirmation and mutation.

### Retry a definite failure

`POST /api/posts/{post_public_id}/retry` is a separate action for a definite failed publish. It is not a substitute for reconciliation. The route returns a conflict when the post is not eligible for that retry; the backend supplies the refusal reason.

### Bulk publish

`POST /api/posts/publish` accepts `{ "post_public_ids": string[] }`.

Before publishing, the backend checks for `publish_unknown` IDs and returns HTTP 409 with `error: "publish_outcome_unknown"`, the affected IDs, and an instruction to reconcile. The frontend must surface that refusal and route the operator to reconciliation, never retry the batch blindly.

## Frontend implementation rules

- FastAPI is authoritative. Do not reimplement publish eligibility in the browser.
- Use generated/maintained TypeScript types for the observed response shapes, but allow additive backend fields.
- Keep `publish_unknown` visually distinct from `failed`, `scheduled`, and `published`.
- Do not turn missing measurements into zero or missing provenance into empty strings.
- Treat detail, trace, and reconciliation as separate API states. A detail request failure must not erase the queue.
- Never place credentials, cookies, tokens, or browser-profile data in React state, DOM, logs, or telemetry.
- Keep all delivery mutations explicit and journalled through the existing API.

## Verified route locations

- `GET /api/posts` and `GET /api/posts/{post_public_id}`
- `GET /api/posts/{post_public_id}/trace`
- `GET /api/posts/{post_public_id}/publish-recovery`
- `POST /api/posts/{post_public_id}/reconcile`
- `POST /api/posts/{post_public_id}/retry`
- `POST /api/posts/publish`

Route declarations and request models live in `tgfarm/api.py`; list/detail field projection is owned by `_post_view`, and reconcile behavior by `_reconcile_publish_outcome`.
