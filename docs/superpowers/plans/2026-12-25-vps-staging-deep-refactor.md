# Deep Refactor, Bug Fixes & Python 3.15 Alignment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate all 12 verified bugs and pre-v0.3 legacy code, decompose oversized/coupled modules across a strict 6-layer acyclic DAG (`<= 450 LOC` per `app/` file), modernize idiomatically to Python 3.15 + stricter Ruff, consolidate `tests/`, and align all 5 docs to single ownership on branch `refactor/py315-deep-cleanup` (ready to merge into `feat/parallel-vps-staging`).

**Architecture:** Six incremental phases executed in strict order so bug fixes and legacy removals stay independently auditable before structural splits, Python 3.15 modernization, test consolidation, and documentation realignment. Structural decomposition enforces a strict 6-layer DAG (`L0` leaf `config`/`fs_utils`/`llm_types` -> `L1` `db`/`google_health`/`barcode.{decoder,client}` -> `L2` `ai` -> `L3` `i18n`/`barcode.adapter` -> `L4` `oauth_server`/`telegram` -> `L5` `main`), guarded by AST checks in `tests/test_architecture_guardrails.py`.

**Tech Stack:** Python 3.15 (`cpython-3.15.2`, PEP 649/695/749/758/810/814), `uv`, `pytest` + `pytest-asyncio`, `ruff >= 0.17`, `python-telegram-bot`, `pydantic-ai-slim`, `fastapi`, `httpx2`, `aiosqlite`, `cryptography` (Fernet), `Pillow`, `zxing-cpp`.

**Spec:** `docs/superpowers/specs/2026-12-25-vps-staging-deep-refactor-design.md`

---

## Global Constraints

- Runtime target: Python `>=3.15` (`cpython-3.15.2`, `python:3.15-slim`), `uv`, Ruff `0.17+` (`target-version = "py315"`).
- Existing `main` (`67ddb16`, v0.3.1) SQLite DB compatibility: all live DBs already have v0.3 columns and Fernet ciphertext; existing DBs still contain legacy `meal_drafts.media_paths_json` (`DEFAULT '[]'`), which code stops reading/writing and fresh `SCHEMA_SQL` omits without table rebuilds.
- Keep `_verify_existing_ciphertext_key()` during startup `init()` as a fail-fast guard against wrong `TOKEN_ENCRYPTION_KEY`; `FernetCryptoMixin._decrypt()` fails closed (`RuntimeError`) on any non-empty string lacking the `fernet:` prefix without leaking raw content.
- Do **not** add `/cancel` to Telegram's `/` command menu (`app/i18n/templates/commands.json` / `COMMAND_ORDER`).
- Do **not** preserve redundant internal facade wrappers or compatibility shims; keep external user-facing Telegram commands and active `.env` variables intact (removing only `MEDIA_CACHE_DIR`).
- Keep `scripts/sanitize_staging_db.py` `KNOWN_TABLES` synchronized with SQLite tables.
- Preserve all security invariants: invite-only RBAC, Group `-1` private-chat-only gate, SSRF-safe 6-provider allowlist, 6 OAuth security headers, `PRAGMA secure_delete=ON`, zero secrets/PII/announcement bodies/invite labels in logs.
- Branching: all commits land on `refactor/py315-deep-cleanup` (branched from `feat/parallel-vps-staging` at `8b3d084`); merge back only after Task 19 passes.
- Every task ends with `uv run pytest -q`, `uv run ruff check app tests scripts`, and `uv run ruff format --check app tests scripts` passing.
- After Task 12, every `.py` file under `app/` must be `<= 450 LOC`, the runtime import graph strictly acyclic, and all 6-layer AST rules enforced.

## Review Focus

1. **Live `main` v0.3.1 SQLite DB containing legacy `meal_drafts.media_paths_json`:** Opening a pre-existing v0.3.1 DB after removing `media_paths_json` from `SCHEMA_SQL` and `app/db/*` must still create, read, update, and clean up drafts without SQL errors -> pinned to **Task 4** (`test_v031_database_with_legacy_media_paths_column_works`).
2. **Fail-closed Fernet decryption on unexpected plaintext in SQLite:** Passing an unencrypted non-empty string to `_decrypt()` must raise `RuntimeError` without leaking the raw value in the exception message -> pinned to **Task 4** (`test_decrypt_fails_closed_on_unencrypted_value_without_leaking`).
3. **Weekly summary retry firing after user disables weekly summary or removes `/llm` key mid-backoff:** The queued retry must re-read current user/LLM/OAuth state, abort without calling the LLM, and close cleanly without spamming errors -> pinned to **Task 1** (`test_weekly_summary_retry_refreshes_state_and_aborts_if_disabled_or_unconfigured`).
4. **Non-food meal photo or refinement leaving both `items=[]` and `hydration=[]`:** `MealAnalysisResult` must still parse cleanly without triggering LLM retry loops, and tapping `Save` must show a user-facing empty-draft notice with 0 Google Health calls and no `"Saved"` confirmation -> pinned to **Task 3** (`test_empty_meal_draft_parses_but_save_is_rejected`).
5. **PEP 810 `lazy import` + PEP 649 native annotations in `app/ai/factory.py`:** Importing `app.ai.factory` in a clean Python 3.15 interpreter must not eagerly import unused provider SDKs (`anthropic`, `openai`, `groq`, `mistralai`), while building a `google` `FallbackModel` still succeeds -> pinned to **Task 13** (`test_ai_factory_lazy_imports_provider_sdks`).

## File Structure

Target module layout after Phase 3 (all `app/**/*.py` files `<= 450 LOC`):

- **Layer 0 (Leaf):** `app/config.py`, `app/fs_utils.py`, `app/llm_types.py` (new, replaces `app/ai/providers.py`).
- **Layer 1 (Data & External I/O):**
  - `app/db/`: `__init__.py`, `base.py`, `crypto.py`, `schema.py`, `models.py`, `users.py`, `invites.py` (new), `profiles.py` (new), `meals.py`, `oauth.py`, `messaging.py`.
  - `app/google_health/`: `__init__.py`, `oauth.py` (absorbs `build_authorization_url`), `scoped.py` (new), `client.py`, `models.py`, `parsers.py` (new), `queries.py`.
  - `app/barcode/` (new package, replaces `app/barcode.py`): `__init__.py`, `decoder.py`, `client.py`.
- **Layer 2 (AI Core):** `app/ai/`: `__init__.py`, `factory.py`, `runner.py` (new), `errors.py`, `models.py`, `personas.py`, `prompts.py`, `context.py` (absorbs 7d compaction), `history.py`, `router.py`, `analyzer.py`, `coach.py`.
- **Layer 3 (App Services):**
  - `app/i18n/`: `__init__.py`, `_common.py`, `validation.py` (new), `service.py` (owns `I18nLike` & `i18n_for_user`), `translator.py`, `invite_guide.py`, `templates/`.
  - `app/barcode/adapter.py` (Layer 3 because it constructs `app.ai.models.MealAnalysisResult`).
- **Layer 4 (Transports):**
  - `app/oauth_server.py`.
  - `app/telegram/`: `auth.py`, `concurrency.py`, `state.py` (sole owner of all `bot_data` keys), `deps.py`, `messaging.py` (+ optional `chunking.py`), `progress.py`, `formatters.py`, `announcements.py` (+ optional `announcement_schedule.py`), `jobs.py`, `handlers.py` (absorbs free-form text/voice intake), `callbacks.py`.
  - `app/telegram/retry/` (replaces `retry_queue.py`): `__init__.py`, `models.py`, `cards.py`, `service.py`.
  - `app/telegram/features/`: `account.py`, `admin_users.py` (new), `admin_announce.py` (new), `barcode.py` (new), `coach.py`, `llm_views.py` (new), `llm_setup.py`, `meals.py`, `meal_callbacks.py` (new), `onboarding_gate.py` (new), `onboarding.py`, `profile.py`.
- **Layer 5 (Composition Root):** `app/main.py`.
- **Deleted files:** `app/telegram/media.py`, `app/ai/providers.py`, `app/barcode.py`, `app/telegram/retry_queue.py`, `app/telegram/features/admin.py`.
- **Tests consolidated in Phase 5:** shared builders/fixtures in `tests/conftest.py`; fold `test_meal_draft_flow.py` and `test_oauth_expiry_alert.py`; merge `test_provider_agnostic_llm.py` + `test_byok_llm.py`; split overlapping OAuth/security suites into `test_oauth_server.py`, `test_security_rbac_and_isolation.py`, `test_meal_save_rollback.py`; split all >100 LOC test functions to `<= 80 LOC`.
- **Docs realigned in Phase 6:** `README.md`, `SECURITY.md`, `docs/ARCHITECTURE.md`, `docs/SETUP_GUIDE.md`, `docs/USER_GUIDE.md`, `.env.example`, `.env.staging.example`.

---

## Phase 1 — Verified Bug Fixes & Observability

### Task 1: Fix RetryQueue Concurrency, Lifecycle & Scheduling Bugs, Weekly Summary Retries, and Cleanup Observability

**Files:**
- Modify: `app/telegram/retry_queue.py:147-225,400-785`
- Modify: `app/telegram/jobs.py:85-100,168-278`
- Modify: `app/db/models.py:139-148`
- Modify: `app/db/meals.py:240-269`
- Test: `tests/test_ai_retry_queue.py`, `tests/test_multiuser_jobs_and_media.py`, `tests/test_data_lifecycle_hygiene.py`

**Interfaces:**
- Consumes: `RetryQueueService`, `Database.run_periodic_cleanup`, `CleanupStats`, `weekly_summary_dispatcher_job`.
- Produces: `CleanupStats.deleted_pending_announcements: int = 0`; `RetryQueueService.run_with_retry(...)` invokes `await on_terminal("queue_full")` when rejected due to user/global queue capacity; `execute_task` acquires `user_locks` before `_semaphore`.

- [ ] **Step 1: Write failing regression tests**
  - In `tests/test_ai_retry_queue.py`:
    - `test_queue_full_invokes_on_terminal`: fill `max_pending_per_user=1`, trigger second task with `on_terminal` callback, assert `on_terminal` called once with `"queue_full"`.
    - `test_execute_task_acquires_user_lock_before_semaphore`: hold User A's lock while launching 3 retries for User A and 1 retry for User B (`max_concurrency=3`); assert User B's retry completes without waiting for User A's lock to release.
    - `test_shutdown_and_cancel_all_for_user_cancel_running_task`: start a slow in-flight retry task, verify `shutdown()` and `cancel_all_for_user()` both cancel `running_task`.
    - `test_job_queue_none_sends_manual_notice_not_scheduled`: fail an `AUTO_RETRY` error in `_handle_retry_exception` with `job_queue=None`; assert status is `AWAITING_MANUAL` and message uses `ai_retry.exhausted_manual` (not `ai_retry.scheduled` or `ai_retry.retry_failed_rescheduled`).
    - `test_handle_retry_exception_scheduler_error_falls_back_to_manual`: raise `RuntimeError` from `job_queue.run_once` inside `_handle_retry_exception`; assert task transitions to `AWAITING_MANUAL` (never stuck in `PENDING`).
  - In `tests/test_multiuser_jobs_and_media.py`:
    - `test_weekly_summary_queue_full_marks_week_complete`: when `retry_queue` rejects due to full queue, assert `last_weekly_summary_key` is persisted so next minute's poll skips the user.
    - `test_weekly_summary_retry_refreshes_state_and_aborts_if_disabled_or_unconfigured`: run retry with `is_retry=True` after disabling `weekly_summary_enabled` and separately after deleting `/llm` config; assert `fetch_and_generate_weekly_summary` is not called and week is marked complete.
  - In `tests/test_data_lifecycle_hygiene.py`:
    - `test_cleanup_stats_counts_deleted_pending_announcements`: insert a stale `pending_announcements` row (>7d old), run `run_periodic_cleanup()`, assert `stats.deleted_pending_announcements == 1`.

- [ ] **Step 2: Run tests to verify they fail**
  - Run: `uv run pytest tests/test_ai_retry_queue.py tests/test_multiuser_jobs_and_media.py tests/test_data_lifecycle_hygiene.py -q`
  - Expected: FAIL on the 8 new assertions.

- [ ] **Step 3: Implement fixes in `retry_queue.py`, `jobs.py`, `db/models.py`, `db/meals.py`**
  - `retry_queue.py`:
    - Add a small helper `_cancel_running_task(task: RetryTask) -> None` and call it before `_release(task)` in `cancel_task`, `cancel_all_for_user`, and `shutdown`.
    - In `run_with_retry`, when user or global capacity is full and eviction fails, invoke `await on_terminal("queue_full")` (guarded with `try/except`) before returning `False`.
    - In `execute_task`, change `async with self._semaphore, self.user_locks.acquire(target_user_id):` to `async with self.user_locks.acquire(target_user_id), self._semaphore:`.
    - In `_handle_retry_exception`, wrap `_schedule_task(...)` in `try/except Exception` falling back to `RetryTaskStatus.AWAITING_MANUAL`; send `ai_retry.exhausted_manual` whenever `job_queue is None` or scheduling fails (checking `task.status == RetryTaskStatus.PENDING` before sending `ai_retry.scheduled` / `ai_retry.retry_failed_rescheduled`).
  - `jobs.py`:
    - In `_dispatch_weekly_summary_for_user._run_weekly_summary(is_retry: bool)`: when `is_retry` is `True`, re-fetch `active_user = await db.get_user(uid)`, check `active_user is not None and active_user.weekly_summary_enabled`, rebuild `active_i18n`, re-fetch `active_llm = await db.get_user_llm_config(uid)` and `active_tokens = await db.get_oauth_tokens(uid)`; if missing/disabled, mark week complete and return without calling the LLM.
    - Include `pending_announcements={stats.deleted_pending_announcements}` in the periodic cleanup info log and condition.
  - `db/models.py` & `db/meals.py`: add `deleted_pending_announcements: int = 0` to `CleanupStats` and capture `cur.rowcount` from the `DELETE FROM pending_announcements` statement.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add app/telegram/retry_queue.py app/telegram/jobs.py app/db/models.py app/db/meals.py tests/test_ai_retry_queue.py tests/test_multiuser_jobs_and_media.py tests/test_data_lifecycle_hygiene.py && git commit -m "fix(retry,jobs,db): resolve queue starvation, shutdown leak, weekly retry bugs, and cleanup count"`

---

### Task 2: Fix Google Health Client (`401`/JSON), Queries (`403` Masking/Cancellation), and Coach Tool Error Handling

**Files:**
- Modify: `app/google_health/client.py:328-460`
- Modify: `app/google_health/queries.py:258-328,535-560`
- Modify: `app/ai/coach.py:69-108`
- Test: `tests/test_google_health_payloads.py`, `tests/test_ai_agents.py`

**Interfaces:**
- Consumes: `GoogleHealthClient._request`, `GoogleHealthClient._refresh_access_token`, `_safe_query`, `_gather_cancelling_on_auth_error`, `create_coach_agent`.
- Produces: `_request` guarantees 1 post-refresh retry even when `401` lands on the final transient attempt; `get_health_range_summary` raises `GoogleHealthAPIError` when all non-403 queries fail; Coach tools return unavailable text on `GoogleHealthAPIError`.

- [ ] **Step 1: Write failing regression tests**
  - In `tests/test_google_health_payloads.py`:
    - `test_request_401_on_final_retry_attempt_still_retries_with_refreshed_token`: mock HTTP responses `[503, 503, 401, 200]`; assert final call succeeds with refreshed Bearer token.
    - `test_client_wraps_invalid_json_in_domain_error`: return `200` with body `b"<html>bad gateway</html>"` from both token refresh (`GoogleHealthAuthError` or `GoogleHealthAPIError`) and API request (`GoogleHealthAPIError`), asserting `JSONDecodeError` does not leak.
    - `test_range_summary_partial_403_does_not_mask_total_outage`: return `403` for `weight` and `500` for all remaining queries; assert `get_health_range_summary` raises `GoogleHealthAPIError` instead of returning all zeros.
    - `test_gather_cancels_siblings_immediately_on_auth_or_cancelled_error`: start a slow task first and a fast `GoogleHealthAuthError` task second; assert slow task is cancelled immediately without waiting for completion, and also assert cancellation on outer `asyncio.CancelledError`.
  - In `tests/test_ai_agents.py`:
    - `test_coach_tools_handle_google_health_api_error_gracefully`: raise `GoogleHealthAPIError(503, "boom")` in `fetch_daily_health_data` and `fetch_range_health_data`; assert tools return an unavailable message string instead of propagating.

- [ ] **Step 2: Run tests to verify they fail**
  - Run: `uv run pytest tests/test_google_health_payloads.py tests/test_ai_agents.py -q`
  - Expected: FAIL on the 5 new tests.

- [ ] **Step 3: Implement fixes in `client.py`, `queries.py`, `coach.py`**
  - `client.py`:
    - Replace fixed `for attempt in range(3):` with `transient_attempts = 0` + `refreshed_after_401 = False` loop (`while True:`), allowing up to 2 transient retries (`transient_attempts < 2`) independently of 1 `401` token refresh retry.
    - Wrap `resp.json()` in `try/except ValueError as exc:` in `_refresh_access_token` (raising `GoogleHealthAuthError` with `error_key="missing_access_token"`) and `_request` (raising `GoogleHealthAPIError(resp.status_code, "Invalid JSON response from Google Health API.")`).
  - `queries.py`:
    - Pass optional `skipped_403: set[str] | None = None` into `_safe_query` / `_safe_daily_rollup` / `_safe_reconcile`; record skipped keys on HTTP `403`. In `get_health_range_summary`, compute `attempted = len(tasks) - len(skipped_403)` and raise the first error in `error_tracker` when `attempted > 0 and len(error_tracker) == attempted`.
    - Rewrite `_gather_cancelling_on_auth_error` using `asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)` and a `finally` block that cancels and awaits all unfinished tasks on any `BaseException` (including `CancelledError`).
  - `coach.py`: catch `GoogleHealthAPIError as exc` in `fetch_daily_health_data` and `fetch_range_health_data` and return `f"GOOGLE HEALTH API UNAVAILABLE: {exc}"`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add app/google_health/client.py app/google_health/queries.py app/ai/coach.py tests/test_google_health_payloads.py tests/test_ai_agents.py && git commit -m "fix(gh,coach): fix 401 final retry, JSON errors, 403 outage masking, sibling cancellation, and tool errors"`

---

### Task 3: Fix Empty Meal Draft Save, 403 `rollback_note`, Conflicting States, `reply_html_safe`, Group -1 Callback Ack, and `ZoneInfo` Guard

**Files:**
- Modify: `app/ai/models.py:95-129`
- Modify: `app/i18n/templates/messages.json` (add `"callbacks.empty_draft"`)
- Modify: `app/telegram/features/meals.py:955-1055`
- Modify: `app/telegram/features/llm_setup.py:245-340`
- Modify: `app/telegram/features/onboarding.py:380-465`
- Modify: `app/telegram/features/profile.py:215-320`
- Modify: `app/telegram/messaging.py:421-445`
- Modify: `app/telegram/announcements.py:92-155`
- Test: `tests/test_security_and_rollback.py`, `tests/test_telegram_safe_calls.py`, `tests/test_announcements.py`, `tests/test_i18n_and_onboarding.py`, `tests/test_coach_personas_and_profile.py`

**Interfaces:**
- Consumes: `MealAnalysisResult`, `clear_conflicting_text_states`, `answer_callback_safe`, `_is_html_parse_error` (in `messaging.py`).
- Produces: `MealAnalysisResult.is_empty -> bool`; `callbacks.empty_draft` message key.

- [ ] **Step 1: Write failing regression tests**
  - `tests/test_security_and_rollback.py`:
    - `test_empty_meal_draft_parses_but_save_is_rejected`: parse `MealAnalysisResult(summary_title="Empty", consumed_at_iso="2026-12-25T12:00:00Z", items=[], hydration=[])` (succeeds, `analysis.is_empty is True`), run `handle_meal_callback(action="save")`, assert 0 Google Health calls, draft stays untouched (not deleted), and reply uses `callbacks.empty_draft`.
    - `test_partial_save_403_includes_rollback_note`: create 1 nutrition entry then fail hydration with `GoogleHealthAPIError(403, "forbidden")`; assert `callbacks.save_missing_scope` output includes the rollback note text.
  - `tests/test_telegram_safe_calls.py`:
    - `test_reply_html_safe_propagates_disable_preview_to_all_chunks`: send >4096-char HTML with `disable_web_page_preview=True`; assert every chunk received `disable_web_page_preview=True`.
    - `test_reply_html_safe_reraises_non_html_bad_request`: raise `BadRequest("Not enough rights to send text messages")`; assert it is re-raised instead of retrying plain text.
  - `tests/test_i18n_and_onboarding.py`:
    - `test_unauthorized_callback_in_group_minus_one_answers_query`: unauthorized user taps callback; assert `query.answer` was awaited before `ApplicationHandlerStop`.
    - `test_onb_persona_custom_clears_conflicting_states`: seed `llm_setup_states` and `admin_announce_states`; tap `onb:persona_custom`; assert conflicting keys cleared.
  - `tests/test_coach_personas_and_profile.py`:
    - `test_profile_and_llm_callbacks_clear_conflicting_text_states`: assert `prof:persona_custom`, `prof:wday:1`, `llm:pick:google`, and `llm:tier:default` each call `clear_conflicting_text_states` keeping only their own state key.
  - `tests/test_announcements.py`:
    - `test_announcements_handle_value_error_from_invalid_zoneinfo`: pass a timezone containing `..` / invalid characters that raises `ValueError` in `ZoneInfo(...)`; assert `is_within_business_hours`, `next_business_window_utc`, and `_has_valid_timezone` return safe defaults instead of raising.

- [ ] **Step 2: Run tests to verify they fail**
  - Run: `uv run pytest tests/test_security_and_rollback.py tests/test_telegram_safe_calls.py tests/test_announcements.py tests/test_i18n_and_onboarding.py tests/test_coach_personas_and_profile.py -q`
  - Expected: FAIL on new tests.

- [ ] **Step 3: Implement fixes**
  - `app/ai/models.py`: add `@property def is_empty(self) -> bool: return not self.items and not self.hydration`.
  - `app/i18n/templates/messages.json`: add `"callbacks.empty_draft": "⚠️ Nothing to save — this draft has no food or hydration items. Send text/voice to add items or tap Cancel."` and update `"callbacks.save_missing_scope"` to accept `{rollback_note}`.
  - `app/telegram/features/meals.py`: reject `save` early if `analysis.is_empty` via `edit_query_message_safe` with `callbacks.empty_draft`; pass `rollback_note=rollback_note` into `callbacks.save_missing_scope`.
  - `llm_setup.py`, `onboarding.py`, `profile.py`: call `clear_conflicting_text_states(context.bot_data, user_id, keep=...)` on `llm:pick`, `llm:tier`, `onb:persona_custom`, `prof:persona_custom`, and `prof:wday:*`; in `onboarding.py` call `await answer_callback_safe(query)` for unauthorized callbacks before `ApplicationHandlerStop`.
  - `app/telegram/messaging.py`: pass `dict(kwargs)` to all chunks in `reply_html_safe` (stripping `reply_markup` from non-final chunks only, preserving `disable_web_page_preview` everywhere); check `if not _is_html_parse_error(exc): raise` before plain-text fallback.
  - `app/telegram/announcements.py`: catch `(ZoneInfoNotFoundError, ValueError)` in `is_within_business_hours`, `next_business_window_utc`, and `_has_valid_timezone`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add app/ai/models.py app/i18n/templates/messages.json app/telegram/features/meals.py app/telegram/features/llm_setup.py app/telegram/features/onboarding.py app/telegram/features/profile.py app/telegram/messaging.py app/telegram/announcements.py tests/ && git commit -m "fix(telegram,ai): guard empty saves, keep 403 rollback note, clear callback states, and harden HTML/ZoneInfo"`

---

## Phase 2 — Pre-v0.3 Legacy & Dead Code Removal

### Task 4: Remove `media_cache`/`media_paths` Pipeline, Pre-v0.3 Migrations & Tighten Fernet `_decrypt()`

**Files:**
- Delete: `app/telegram/media.py`
- Modify: `app/config.py`, `Dockerfile`, `docker-compose.yml`, `.env.example`, `.env.staging.example`
- Modify: `app/db/schema.py`, `app/db/crypto.py`, `app/db/models.py`, `app/db/base.py`, `app/db/meals.py`, `app/db/users.py`
- Modify: `app/telegram/state.py`, `app/telegram/features/account.py`, `app/telegram/features/meals.py`, `app/telegram/jobs.py`
- Modify: `app/i18n/templates/messages.json` (`"callbacks.cancelled": "❌ Entry cancelled."`)
- Modify: `tests/conftest.py` and tests referencing `media_cache_dir`, `media_paths`, `stale_media_paths`, or plaintext migration
- Test: `tests/test_sqlite_encryption.py`, `tests/test_data_lifecycle_hygiene.py`, `tests/test_multiuser_jobs_and_media.py`

**Interfaces:**
- Consumes: `Database`, `init_schema_and_verify_key` (renamed from `init_schema_and_migrate`).
- Produces: `MealDraftRecord` without `media_paths`; `CleanupStats` without `stale_media_paths`; `create_meal_draft` / `update_meal_draft` without `media_paths`; `delete_user_completely(uid) -> bool`; `reset_user_personal_data(uid) -> None`; `offboard_user(...) -> tuple[bool, int]`; `FernetCryptoMixin._decrypt()` raises `RuntimeError` on any non-empty value lacking `fernet:` prefix.

- [ ] **Step 1: Write failing tests for v0.3.1 compatibility & fail-closed decryption**
  - In `tests/test_sqlite_encryption.py`:
    - `test_v031_database_with_legacy_media_paths_column_works`: create a SQLite DB with `meal_drafts` containing the legacy `media_paths_json TEXT NOT NULL DEFAULT '[]'` column and an encrypted user/draft; run `await db.init()`, `create_meal_draft`, `get_meal_draft`, `update_meal_draft`, and `run_periodic_cleanup`; assert all succeed with zero SQL errors.
    - `test_decrypt_fails_closed_on_unencrypted_value_without_leaking`: call `db._decrypt("secret-plaintext-token")`; assert `RuntimeError` raised and `"secret-plaintext-token"` not in `str(exc_info.value)`.

- [ ] **Step 2: Run tests to verify they fail**
  - Run: `uv run pytest tests/test_sqlite_encryption.py -k "v031_database or fails_closed" -v`
  - Expected: FAIL (`_decrypt` currently returns plaintext; `create_meal_draft` still requires `media_paths`).

- [ ] **Step 3: Remove `media_cache`/`media_paths`, pre-v0.3 migrations, and tighten `_decrypt()`**
  - Delete `app/telegram/media.py`.
  - Remove `media_cache_dir` from `app/config.py`, `MEDIA_CACHE_DIR` from `docker-compose.yml`, `.env.example`, `.env.staging.example`, and `/app/data/media_cache` creation from `Dockerfile`.
  - `app/db/crypto.py`: remove `"media_paths_json"` from `_ENCRYPTED_COLUMN_SPECS`; remove unused `_SHA256_HEX_RE`; update `_decrypt()` to raise `RuntimeError("Database field is missing expected encryption prefix.")` for non-empty values not starting with `_FERNET_PREFIX`.
  - `app/db/schema.py`: remove `_SCHEMA_MIGRATIONS`, `_run_schema_migrations`, `_migrate_plaintext_fields_in_conn`; drop `media_paths_json` from `CREATE TABLE meal_drafts`; rename `init_schema_and_migrate` -> `init_schema_and_verify_key` (keeping `PRAGMA journal_mode=WAL`, `SCHEMA_SQL`, and `_verify_existing_ciphertext_key`).
  - `app/db/models.py`, `base.py`, `meals.py`, `users.py`: remove `media_paths`, `stale_media_paths`, `_collect_user_media_paths`; simplify `delete_user_completely -> bool`, `reset_user_personal_data -> None`, and `_purge_meal_drafts_in_conn -> int`.
  - `app/telegram/state.py`, `account.py`, `meals.py`, `jobs.py`: remove all media cleanup imports/calls and `media_paths` args (`offboard_user` returns `(deleted, cancelled_tasks)`). Rename `cleanup_stale_media_job` -> `periodic_cleanup_job`.
  - Update `tests/conftest.py` and tests to remove `media_cache_dir`/`media_paths` references and replace obsolete plaintext-migration tests with fail-closed tests.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(db,telegram): remove legacy media_cache/media_paths and pre-v0.3 migrations; fail closed on decrypt"`

---

### Task 5: Remove Dead/Shadowed Code, Shims, Unused Parameters & Duplicate Lookups

**Files:**
- Modify: `app/telegram/handlers.py:64-68`
- Modify: `app/telegram/callbacks.py:55-68`
- Modify: `app/telegram/features/onboarding.py:380-405`
- Modify: `app/telegram/features/llm_setup.py:205-245`
- Modify: `app/oauth_server.py:70-90,315-360`
- Modify: `app/telegram/features/admin.py:50-55,480-520`
- Modify: `app/telegram/announcements.py:190-200` (and callers)
- Modify: `app/i18n/_common.py:220-245`
- Modify: `app/db/users.py:387-440`
- Modify: `app/telegram/jobs.py:168-285,375-399`
- Modify: `app/telegram/concurrency.py:52-65`
- Modify: `app/telegram/features/meals.py:765-795`
- Modify: `app/telegram/retry_queue.py:655-670`
- Test: update affected unit tests calling modified internal signatures.

**Interfaces:**
- Produces: `handle_llm_callback(update, context, *, active_user: UserRecord | None = None)` (single DB auth lookup when called from Group `-1`); `register_jobs(application: Application, settings: Settings) -> None`; `atomic_write_json(path: Path, data: dict[str, Any]) -> None`; `update_user_weekly_summary` without `reset_schedule`.

- [ ] **Step 1: Add targeted check/test for single auth lookup on `llm:` callback**
  - In `tests/test_byok_llm.py`: add `test_llm_callback_from_group_minus_one_avoids_redundant_user_lookup` counting `db.get_user` calls during `handle_onboarding_callback` on `llm:back` (assert `<= 2`, down from 3+).
  - In `tests/test_config.py` or `tests/test_concurrency.py`: remove any test calling deleted `active_lock_count()`.

- [ ] **Step 2: Run new test to verify failure**
  - Run: `uv run pytest tests/test_byok_llm.py -k redundant_user_lookup -v`
  - Expected: FAIL (`db.get_user` called 3+ times).

- [ ] **Step 3: Apply dead-code removals across listed files**
  - Remove shadowed Group-0 `llm:` branches in `handlers.py` and `callbacks.py`.
  - Pass `active_user` from `onboarding.py` into `handle_llm_callback` so it skips redundant `get_authorized_user`.
  - Remove `_invoke_oauth_complete` in `oauth_server.py` (call 4-arg `on_oauth_complete` directly).
  - Remove `_PROCESSING_ANNOUNCE_SENTINEL` in `admin.py`.
  - Remove `_send_with_retry_after` wrapper in `announcements.py` (call `send_with_retry_after` directly).
  - Remove `restrict_permissions` param in `app/i18n/_common.py:atomic_write_json`.
  - Remove `reset_schedule` param in `app/db/users.py:update_user_weekly_summary`.
  - Remove unused `settings` param in `jobs.py:_dispatch_weekly_summary_for_user` and annotate `register_jobs(application: Application, settings: Settings) -> None`.
  - Remove unused `UserLockManager.active_lock_count()`.
  - Remove duplicate `get_user_llm_config_or_prompt` in `meals.py:handle_voice_or_audio` (let `handle_meal_or_coach_input` own the check).
  - Fix `i18n: I18nService` -> `i18n: I18nLike` in `retry_queue.py`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "chore: remove dead Group-0 branches, shims, unused params, and redundant lookups"`

---

## Phase 3 — Deep Structural Decomposition of `app/`

### Task 6: Create Layer-0 `app/llm_types.py` and `app/ai/runner.py`

**Files:**
- Create: `app/llm_types.py`
- Delete: `app/ai/providers.py`
- Create: `app/ai/runner.py`
- Modify: `app/db/users.py`, `app/db/models.py`, `app/ai/personas.py`, `app/ai/factory.py`, `app/ai/router.py`, `app/ai/analyzer.py`, `app/ai/coach.py`, `app/i18n/translator.py`, `app/i18n/invite_guide.py`, `app/i18n/service.py`, `app/telegram/**`, and test imports referencing `app.ai.providers`.

**Interfaces:**
- Produces:
  - `app/llm_types.py`: `AllowedProvider`, `ProviderPreset`, `PROVIDER_PRESETS`, `UserLLMConfig`, `KeyValidationStatus`, `KeyValidationResult`, `sanitize_model_name`, `mask_api_key`, `MAX_CUSTOM_PERSONA_CHARS` (pure Pydantic + stdlib, zero `pydantic_ai` imports).
  - `app/ai/runner.py`: `async def run_agent_with_timeout[DepsT, OutputT](agent: Agent[DepsT, OutputT], prompt: Any, *, timeout: float, owns_agent: bool, deps: DepsT | None = None, message_history: Any = None, model_settings: Any = None) -> Any`.

- [ ] **Step 1: Update/add test verifying `app.db` never imports `app.ai` and `run_agent_with_timeout` closes owned agents**
  - Add `test_app_db_does_not_import_app_ai` in `tests/test_architecture_guardrails.py` (subprocess check mirroring `test_app_db_does_not_import_pydantic_ai`).
  - Add `test_run_agent_with_timeout_manages_lifecycle` in `tests/test_ai_agents.py` testing `owns_agent=True` enters/exits context manager and `owns_agent=False` skips `__aenter__`/`__aexit__`.

- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_architecture_guardrails.py tests/test_ai_agents.py -k "does_not_import_app_ai or manages_lifecycle" -v`
  - Expected: FAIL.

- [ ] **Step 3: Create `app/llm_types.py`, delete `app/ai/providers.py`, create `app/ai/runner.py`, and migrate all call sites**
  - Move `MAX_CUSTOM_PERSONA_CHARS` into `app/llm_types.py` (re-export from `app/db/models.py` only if needed inside `app/db/` — prefer importing directly from `app.llm_types`).
  - Replace all 6 `if agent is not None / else async with` + `asyncio.wait_for` blocks in `router.py`, `analyzer.py`, `coach.py`, `i18n/translator.py`, and `i18n/invite_guide.py` with `run_agent_with_timeout`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(core,ai): extract Layer-0 llm_types and shared run_agent_with_timeout runner"`

---

### Task 7: Split `app/db/users.py` and `app/i18n/service.py` (with `I18nLike` & `i18n_for_user`)

**Files:**
- Create: `app/db/invites.py`, `app/db/profiles.py`, `app/i18n/validation.py`
- Modify: `app/db/users.py`, `app/db/__init__.py`, `app/i18n/service.py`
- Modify callers of `i18n.for_user(...)` and `I18nLike`: `app/main.py`, `app/oauth_server.py`, `app/telegram/deps.py`, `app/telegram/callbacks.py`, `app/telegram/features/onboarding.py`, `app/telegram/jobs.py`, `app/telegram/retry_queue.py`, `app/barcode.py`

**Interfaces:**
- Produces:
  - `app/db/invites.py`: `InvitesMixin` (`create_invite_token`, `redeem_invite_token`, `count_pending_invites`).
  - `app/db/profiles.py`: `ProfilesMixin` (`save_user_llm_config`, `get_user_llm_config`, `delete_user_llm_config`, `get_user_profile`, `upsert_user_profile`, `update_user_coach_settings`).
  - `app/db/users.py`: `UsersMixin` (accounts, identity, locale, weekly summary, privacy, offboarding, `list_onboarded_users`).
  - `app/i18n/validation.py`: catalog validation/repair helpers & `UserI18nView`.
  - `app/i18n/service.py`: `I18nService`, `I18nLike = I18nService | UserI18nView`, and `i18n_for_user(service: I18nService, user: UserLocaleProtocol | None) -> UserI18nView` (no runtime `app.db` import).

- [ ] **Step 1: Write test for `i18n_for_user` handling `None` and preserving `language_name`/`iana_timezone`**
  - In `tests/test_i18n_and_onboarding.py`: add `test_i18n_for_user_preserves_locale_fields_and_defaults_none`.

- [ ] **Step 2: Run test to verify failure**
  - Run: `uv run pytest tests/test_i18n_and_onboarding.py -k i18n_for_user -v`
  - Expected: FAIL (`ImportError`).

- [ ] **Step 3: Perform splits and switch all callers to `app.i18n.service.{I18nLike, i18n_for_user}`**
  - Keep every modified/new file `<= 450 LOC`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(db,i18n): split users/i18n modules and centralize I18nLike and i18n_for_user"`

---

### Task 8: Split `app/google_health/`, Move 7d Compaction to `app/ai/context.py`, and Slim `app/oauth_server.py`

**Files:**
- Create: `app/google_health/scoped.py`, `app/google_health/parsers.py`
- Modify: `app/google_health/client.py`, `app/google_health/oauth.py`, `app/google_health/queries.py`
- Modify: `app/ai/context.py`, `app/oauth_server.py`, `app/telegram/features/meals.py`, `app/telegram/features/account.py`, `app/telegram/jobs.py`, and affected tests

**Interfaces:**
- Produces:
  - `app/google_health/scoped.py`: `GoogleHealthAuthError`, `GoogleHealthAccountNotLinkedError`, `GoogleHealthAPIError`, `ScopedGoogleHealthProtocol`, `ScopedGoogleHealthClient`.
  - `app/google_health/oauth.py`: absorbs `build_authorization_url(settings, db, telegram_user_id, *, ttl_minutes: int = 15) -> str`.
  - `app/google_health/parsers.py`: public `parse_meal_log_point`, `parse_sleep_point`, `parse_exercise_point`, `apply_body_and_recovery`, `apply_nutrition_rollup`, `apply_hydration_rollup`, `apply_total_calories_rollup`, `compute_calorie_balance`, `civil_date_from_rollup`, `parse_iso_dt`.
  - `app/ai/context.py`: owns `compact_7d_nutrition_history(parsed_meals: list[tuple[date, MealLogSummary]], *, target_date: date, max_chars: int = 1500) -> str`.
  - `app/google_health/queries.py`: `get_meal_context_bundle(...) -> tuple[DailyHealthSummary | None, list[tuple[date, MealLogSummary]] | None]` (uncompacted!).

- [ ] **Step 1: Add test pinning uncompacted `get_meal_context_bundle` + `app.ai.context.compact_7d_nutrition_history`**
  - In `tests/test_meal_memory_heni_and_strategy.py`: update/add test asserting `get_meal_context_bundle(..., include_7d_history=True)` returns parsed `list[tuple[date, MealLogSummary]]` and `compact_7d_nutrition_history` produces the compact digest string.

- [ ] **Step 2: Run test to verify failure**
  - Run: `uv run pytest tests/test_meal_memory_heni_and_strategy.py -k bundle -v`
  - Expected: FAIL.

- [ ] **Step 3: Perform module splits, move `build_authorization_url` and 7d compaction, and extract HTML/exchange helpers in `oauth_server.py`**
  - Ensure `features/meals.py` calls `compact_7d_nutrition_history(recent_7d_meals, target_date=target_date)`.
  - Verify all files in `app/google_health/` and `app/oauth_server.py` are `<= 450 LOC`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(gh,oauth,ai): split scoped/parsers, move OAuth URL & 7d compaction, slim oauth_server"`

---

### Task 9: Convert `app/barcode.py` into `app/barcode/` Package with Shared HTTP Client

**Files:**
- Delete: `app/barcode.py`
- Create: `app/barcode/__init__.py`, `app/barcode/decoder.py`, `app/barcode/client.py`, `app/barcode/adapter.py`
- Modify: `app/main.py` (create/store/close `off_http_client` in `bot_data`), `app/telegram/features/meals.py` (pass `http_client`), `tests/test_barcode.py`

**Interfaces:**
- Produces:
  - `app/barcode/decoder.py` (Layer 1): `decode_barcode_from_image`, `decode_barcode_async`.
  - `app/barcode/client.py` (Layer 1): `BarcodeLookupStatus`, `BarcodeProduct`, `BarcodeLookupResult`, `fetch_openfoodfacts_product(..., http_client: httpx2.AsyncClient | None = None)`.
  - `app/barcode/adapter.py` (Layer 3): `infer_meal_type`, `build_meal_analysis_from_product`, `format_product_context_for_llm` (imports `I18nLike` from `app.i18n.service` under `TYPE_CHECKING`).

- [ ] **Step 1: Add test verifying `fetch_openfoodfacts_product` reuses passed `httpx2.AsyncClient` without closing it**
  - In `tests/test_barcode.py`: `test_fetch_openfoodfacts_reuses_shared_http_client`.

- [ ] **Step 2: Run test to verify failure**
  - Run: `uv run pytest tests/test_barcode.py -k reuses_shared_http_client -v`
  - Expected: FAIL (`TypeError: unexpected keyword argument 'http_client'`).

- [ ] **Step 3: Create `app/barcode/` package, delete `app/barcode.py`, and wire `off_http_client` lifecycle in `app/main.py`**
  - Close `off_http_client` inside `finally:` in `app/main.py:run()` alongside `gh_client.close()`.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(barcode): split into decoder/client/adapter package with shared httpx2 client"`

---

### Task 10: Split `retry_queue.py` into `app/telegram/retry/`, Deduplicate `announcements.py` & `messaging.py`, Unify `state.py`/`deps.py`

**Files:**
- Delete: `app/telegram/retry_queue.py`
- Create: `app/telegram/retry/__init__.py`, `app/telegram/retry/models.py`, `app/telegram/retry/cards.py`, `app/telegram/retry/service.py`
- Create (if needed for `<= 450 LOC`): `app/telegram/announcement_schedule.py`, `app/telegram/chunking.py`
- Modify: `app/telegram/state.py`, `app/telegram/deps.py`, `app/telegram/announcements.py`, `app/telegram/messaging.py`, `app/telegram/features/{meals,coach,admin,onboarding}.py`, `app/telegram/{callbacks,jobs}.py`, `app/main.py`, and affected tests

**Interfaces:**
- Produces:
  - `app/telegram/retry/`: `RetryTaskStatus`, `RetryTask`, `RetryOperation`, `TerminalCallback`, `build_retry_keyboard`, `RetryQueueService`, constants.
  - `app/telegram/state.py`: single canonical owner of `ADMIN_ANNOUNCE_STATES_KEY` and `ADMIN_ANNOUNCE_DRAFTS_KEY` (removed from `announcements.py`).
  - `app/telegram/deps.py`: single `resolve_reply_target`, shared `refresh_for_retry`, shared `authorized_user_context` (auth + lock + refresh async context manager).
  - `app/telegram/announcements.py`: single shared `_deliver_throttled_batch(...)` helper used by both `broadcast_admin_announcement` and `dispatch_due_pending_announcements`.

- [ ] **Step 1: Write unit tests for `refresh_for_retry` and `authorized_user_context` in `tests/test_concurrency.py`**
  - Verify `refresh_for_retry` re-fetches user/i18n/llm and returns `None` (sending `llm.not_configured`) when key removed; verify `authorized_user_context` acquires lock and re-checks user existence.

- [ ] **Step 2: Run test to verify failure**
  - Run: `uv run pytest tests/test_concurrency.py -k "refresh_for_retry or authorized_user_context" -v`
  - Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement `retry/` package, unify `state.py`/`deps.py`, and deduplicate `announcements.py`/`messaging.py`**
  - Ensure every file in `app/telegram/` (outside `features/`, handled in Tasks 11–12) is `<= 450 LOC`; split `announcement_schedule.py` and `chunking.py` cleanly if needed.

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(telegram): split retry package, unify state/deps helpers, deduplicate announcements/messaging"`

---

### Task 11: Split `app/telegram/features/meals.py` into `barcode.py`, `meals.py`, `meal_callbacks.py`, and Intake Routing

**Files:**
- Create: `app/telegram/features/barcode.py`, `app/telegram/features/meal_callbacks.py`
- Modify: `app/telegram/features/meals.py`, `app/telegram/handlers.py`, `app/telegram/callbacks.py`, `app/main.py`, and affected tests

**Interfaces:**
- Produces:
  - `app/telegram/features/barcode.py`: `cmd_barcode`, `handle_image_document`, `process_barcode_photo`, `extract_barcode_caption`, `pop_active_barcode_pending`.
  - `app/telegram/features/meals.py`: `build_draft_keyboard`, `build_undo_keyboard`, `download_media_bytes`, `handle_photo`, `analyze_and_send_meal_draft`, `refine_existing_draft`.
  - `app/telegram/features/meal_callbacks.py`: `handle_meal_callback` decomposed into `_handle_toggle`, `_handle_cancel`, `_handle_save`, `_handle_undo`.
  - `app/telegram/handlers.py`: absorbs `handle_meal_or_coach_input` and `handle_voice_or_audio` (free-form text/voice intent routing & Coach dispatch).

- [ ] **Step 1: Verify existing meal/barcode/callback tests pass as baseline note**
  - Check line counts target: `barcode.py`, `meals.py`, `meal_callbacks.py`, and `handlers.py` each `<= 450 LOC`.

- [ ] **Step 2: Move code into `features/barcode.py`, `features/meal_callbacks.py`, `features/meals.py`, and `handlers.py`; adopt `refresh_for_retry` and `authorized_user_context`**
  - Update imports in `app/main.py`, `app/telegram/callbacks.py`, and tests. Pass `bot_data.get("off_http_client")` into `fetch_openfoodfacts_product`.

- [ ] **Step 3: Run tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 4: Commit**
  - `git add -A && git commit -m "refactor(telegram): split meals.py into barcode, meals, meal_callbacks, and handlers intake"`

---

### Task 12: Split `admin.py`, `onboarding.py`, `llm_setup.py`, Decompose `profile.py`, and Enforce 6-Layer + `<= 450 LOC` Guardrails

**Files:**
- Delete: `app/telegram/features/admin.py`
- Create: `app/telegram/features/admin_users.py`, `app/telegram/features/admin_announce.py`, `app/telegram/features/onboarding_gate.py`, `app/telegram/features/llm_views.py`
- Modify: `app/telegram/features/onboarding.py`, `app/telegram/features/llm_setup.py`, `app/telegram/features/profile.py`, `app/telegram/handlers.py`, `app/telegram/callbacks.py`, `app/main.py`
- Modify: `tests/test_architecture_guardrails.py` and affected feature tests

**Interfaces:**
- Produces: all `app/**/*.py` files strictly `<= 450 LOC` and compliant with the 6-layer DAG.

- [ ] **Step 1: Expand `tests/test_architecture_guardrails.py` with the full guardrail suite**
  - Keep `test_no_runtime_import_cycles_in_app`, `test_app_db_does_not_import_pydantic_ai`, `test_oauth_server_has_no_private_http_access_or_slf001`.
  - Add:
    - `test_six_layer_import_boundaries`: enforce `app.db` forbids `{pydantic_ai, app.ai, app.i18n, app.barcode, app.telegram}`; `app.google_health` forbids `{app.ai, app.i18n, app.barcode, app.telegram}`; `app.ai` forbids `{app.i18n, app.barcode, app.telegram}`; `app.barcode.{decoder,client}` forbid `{app.ai, app.i18n, app.telegram}`; `app.barcode.adapter` forbids `app.telegram`.
    - `test_no_private_cross_module_imports`: forbid `from app.x import _y` across all `app/` modules (allowing only `app.i18n._common` imports inside `app.i18n.*`).
    - `test_all_app_modules_within_max_loc`: assert every `.py` file under `app/` has `<= 450` lines.

- [ ] **Step 2: Run guardrails test to confirm current oversized/coupled spots fail**
  - Run: `uv run pytest tests/test_architecture_guardrails.py -v`
  - Expected: FAIL on oversized `admin.py`, `onboarding.py`, `llm_setup.py` (and any remaining private cross-module imports).

- [ ] **Step 3: Split `admin.py`, `onboarding.py`, `llm_setup.py`, and decompose `handle_profile_callback` in `profile.py`**
  - Fix any private cross-module import flagged by the new guardrail.
  - Update imports in `app/main.py`, `handlers.py`, `callbacks.py`, and tests.

- [ ] **Step 4: Run full suite, guardrails, and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS (including all AST & `<= 450 LOC` guardrails).

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(telegram): split admin/onboarding/llm_setup/profile and enforce 6-layer + 450 LOC guardrails"`

---

## Phase 4 — Python 3.15 Modernization & Ruff Hardening

### Task 13: Align `app/` to Python 3.15 (PEP 649/695/749/758/810/814 & Stdlib/Pillow/Assert Hygiene)

**Files:**
- Modify: all `app/**/*.py` files as needed (`factory.py`, `analyzer.py`, `barcode/decoder.py`, `oauth_server.py`, `fs_utils.py`, `i18n/_common.py`, `google_health/parsers.py`, `ai/history.py`, `ai/personas.py`, `ai/errors.py`, `llm_types.py`, `telegram/progress.py`, `telegram/retry/service.py`, etc.)
- Test: `tests/test_provider_agnostic_llm.py` (or `tests/test_architecture_guardrails.py`)

**Interfaces:**
- Consumes: 6-layer modular `app/` from Phase 3.
- Produces: zero `from __future__ import annotations` under `app/`; PEP 810 `lazy import` for LLM SDKs and imaging deps; PEP 814 `frozendict` constant maps; PEP 695 `type` aliases; PEP 758 `except A, B:`; zero production `assert` statements under `app/`.

- [ ] **Step 1: Write failing test `test_ai_factory_lazy_imports_provider_sdks` (Review Focus #5)**
  - Run a subprocess importing `app.ai.factory`, assert none of `anthropic`, `openai`, `groq`, `mistralai` (or their `pydantic_ai.models.*` modules) are in `sys.modules`; then build a `google` `FallbackModel` via `build_model(TEST_LLM_CONFIG)` and assert success.
  - Add `test_no_future_annotations_or_production_asserts_in_app` checking `app/**/*.py` AST for `from __future__ import annotations` and `ast.Assert`.

- [ ] **Step 2: Run tests to verify failure**
  - Run: `uv run pytest tests/test_architecture_guardrails.py -k "lazy_imports or no_future_annotations" -v`
  - Expected: FAIL.

- [ ] **Step 3: Apply Python 3.15 modernizations across `app/`**
  - Remove all `from __future__ import annotations` under `app/`.
  - PEP 810 `lazy from ... import ...` / `lazy import` in `app/ai/factory.py` (using `match provider:` dispatch over the 6 providers), `app/barcode/decoder.py` (`PIL`, `zxingcpp`), and `app/ai/analyzer.py` (`PIL`).
  - PEP 814 `frozendict` for immutable constant maps (`PROVIDER_PRESETS`, `_PERSONA_DIRECTIVES`, `_HTTP_KIND_MAP`, `_PRIORITY`, `OAUTH_SECURITY_HEADERS`, `_MODEL_TIERS`, nutrient lookup maps).
  - PEP 695 `type` aliases for `I18nLike`, `RetryOperation`, `TerminalCallback`, `CatalogTranslatorFn`, `AnnouncementTranslatorFn`, `ModelTier`.
  - PEP 758 unparenthesized `except A, B:` consistently.
  - Stdlib & hygiene cleanups: `datetime.fromisoformat(value)` without `.replace("Z", "+00:00")`; `typing.Self` for `__aenter__` / `@model_validator` / classmethod constructors; proper `__aexit__` types (`type[BaseException] | None`, `BaseException | None`, `TracebackType | None`); `Path.chmod()` / `Path.replace()`; `Annotated[str | None, Query()] = None` in `oauth_server.py`; `text.startswith((...))`; close intermediate Pillow `Image` objects in `optimize_image_bytes` and merge nested `with` statements (`SIM117`); replace `logger.exception` outside `except` (`LOG004`) with `logger.error`; replace all production `assert` statements with explicit `if ...: return`/`raise`; drop redundant `int(round(...))` (`RUF046`) and unnecessary ternaries (`FURB110`).

- [ ] **Step 4: Run tests and Ruff**
  - Run: `uv run pytest -q -W default && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS with zero deprecation warnings from `app/`.

- [ ] **Step 5: Commit**
  - `git add -A && git commit -m "refactor(py315): adopt PEP 649/695/758/810/814 and remove production asserts"`

---

### Task 14: Harden Ruff Configuration in `pyproject.toml`

**Files:**
- Modify: `pyproject.toml`
- Modify: any `app/`, `tests/`, or `scripts/` files flagged by the stricter ruleset

- [ ] **Step 1: Expand `[tool.ruff.lint]` in `pyproject.toml`**
  - Set `select = ["E", "F", "I", "UP", "B", "FURB", "LOG", "PIE", "PTH", "FAST", "RUF", "SIM", "PYI"]`.
  - Set `ignore = ["E501"]` (add `RUF001`/`RUF002` only if triggered by intentional UI emojis/en-dashes, documenting why in a comment).
  - Add narrow `per-file-ignores` for `tests/` only if needed (e.g., `S101` not selected; `SIM117` only if fixture readability needs it).

- [ ] **Step 2: Run Ruff check and format**
  - Run: `uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Fix every reported violation cleanly (no blind `# noqa` except genuine intentional cases).

- [ ] **Step 3: Verify full test suite**
  - Run: `uv run pytest -q -W default`
  - Expected: PASS.

- [ ] **Step 4: Commit**
  - `git add -A && git commit -m "chore(ruff): enable stricter Python 3.15 lint ruleset"`

---

## Phase 5 — Full Test Suite Restructuring (`tests/`)

### Task 15: Upgrade `tests/conftest.py` with Shared Builders/Fixtures and Adopt `RecordingBot`

**Files:**
- Modify: `tests/conftest.py`
- Modify: Telegram test files currently rebuilding `SimpleNamespace`/`AsyncMock` fake bots, updates, callback queries, contexts, DBs, and `I18nService` inline

**Interfaces:**
- Produces in `tests/conftest.py`: `make_update(...)`, `make_callback_update(...)`, `make_context(...)`, `make_db(tmp_path, *, admin_id=100, with_oauth=False, with_llm=False)`, `make_i18n(tmp_path)`, plus pytest fixtures `settings`, `db`, `i18n`, `bot` (`RecordingBot`).

- [ ] **Step 1: Add the shared builders and fixtures to `tests/conftest.py`**
  - Keep existing `TEST_FERNET_KEY`, `TEST_LLM_CONFIG`, `RecordingBot`, `make_test_settings`, `make_test_jpeg_bytes`, `make_sample_meal`, `make_connected_gh_db`.

- [ ] **Step 2: Migrate inline boilerplate across Telegram tests to use `conftest.py` builders & `RecordingBot`**
  - Replace repeated `SimpleNamespace` Update/Message/CallbackQuery/Context construction and `Database`+`init()`+`ensure_admin_user` setup blocks without changing assertions.

- [ ] **Step 3: Verify tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS (identical or higher test count).

- [ ] **Step 4: Commit**
  - `git add -A && git commit -m "test: add shared conftest builders/fixtures and adopt RecordingBot"`

---

### Task 16: Consolidate Overlapping Test Files

**Files:**
- Delete: `tests/test_meal_draft_flow.py`, `tests/test_oauth_expiry_alert.py`, `tests/test_provider_agnostic_llm.py`, `tests/test_security_and_rollback.py`, `tests/test_multiuser_oauth_privacy.py`, `tests/test_multiuser_security.py` (after moving all unique tests)
- Create/Update: `tests/test_byok_llm.py` (merged BYOK + provider-agnostic + factory tests), `tests/test_oauth_server.py` (OAuth callback/XSS/headers/getIdentity/partial scopes), `tests/test_security_rbac_and_isolation.py` (RBAC/invites/IDOR/SSRF/log hygiene), `tests/test_meal_save_rollback.py` (draft flow, atomic save, rollback, undo), `tests/test_multiuser_jobs_and_media.py` (absorbs OAuth expiry alert tests)

- [ ] **Step 1: Inventory unique assertions in files being merged**
  - Deduplicate exact duplicates (e.g., overlapping OAuth XSS/headers tests) while preserving 100% of unique behavioral assertions.

- [ ] **Step 2: Consolidate into the target domain test files and delete superseded files**

- [ ] **Step 3: Verify tests and Ruff**
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 4: Commit**
  - `git add -A && git commit -m "test: consolidate overlapping meal, OAuth, BYOK, and security test files"`

---

### Task 17: Split All Monolithic Test Functions (`> 80 LOC`)

**Files:**
- Modify: any file under `tests/` containing a `test_*` function exceeding 80 lines (originally 28 functions >100 LOC, led by `test_sqlite_encryption.py`, `test_google_health_payloads.py`, `test_data_lifecycle_hygiene.py`, `test_staging_sync.py`, `test_byok_llm.py`, `test_barcode.py`, etc.)

- [ ] **Step 1: Identify every `test_*` function `> 80 LOC` via AST one-liner**
  - Run: `uv run python -c "import ast, pathlib; [print(f'{p}:{n.lineno} {n.name} ({n.end_lineno - n.lineno + 1}L)') for p in sorted(pathlib.Path('tests').glob('test_*.py')) for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith('test_') and (n.end_lineno - n.lineno + 1) > 80]"`

- [ ] **Step 2: Split each listed function into focused, single-concern tests (`<= 80 LOC` each)**
  - Use shared helpers/fixtures from `conftest.py` instead of duplicating setup.

- [ ] **Step 3: Re-run the AST check, pytest, and Ruff**
  - Verify AST check outputs zero functions `> 80 LOC`.
  - Run: `uv run pytest -q && uv run ruff check app tests scripts && uv run ruff format --check app tests scripts`
  - Expected: PASS.

- [ ] **Step 4: Commit**
  - `git add tests/ && git commit -m "test: split monolithic test functions into focused single-concern tests"`

---

## Phase 6 — Documentation Single-Owner Realignment & Final Verification

### Task 18: Realign All 5 Docs and Env Templates to Single Ownership & Zero Drift

**Files:**
- Modify: `README.md`, `docs/USER_GUIDE.md`, `docs/SETUP_GUIDE.md`, `SECURITY.md`, `docs/ARCHITECTURE.md`, `.env.example`, `.env.staging.example`

- [ ] **Step 1: Update each file strictly within its single-owner scope**
  - **`README.md`:** concise overview & quick start; fix `translate_announcement_text` (plain text `output_type=str`, not Structured Output); describe `/cancel` accurately as a direct command (not in `/` menu); remove `media_cache` / `MEDIA_CACHE_DIR`.
  - **`docs/USER_GUIDE.md`:** strictly end-user manual; remove Section 7 Administrator Commands (link to `docs/SETUP_GUIDE.md`); fix overstated native `audio/ogg` claim for Anthropic & OpenAI presets; document full `/cancel` scope (custom persona, weekly time, `/barcode`, `/llm`, locale reconfiguration, `/announce`) as a direct command; remove legacy media cache mentions.
  - **`docs/SETUP_GUIDE.md`:** remove stale "Upgrading from Single-User (`main`) to Multi-User BYOK" section; remove `MEDIA_CACHE_DIR`; update `OPENFOODFACTS_USER_AGENT` default to `MiniHealthCoach/<version>` (also in `.env.example` & `.env.staging.example`); document `DB_FILENAME` and `sanitize_staging_db.py` fail-closed `KNOWN_TABLES` + explicit `RETAIN_ADMIN_TABLES` delete invariants; deduplicate shared-`GOOGLE_CLIENT_ID` warning; drop redundant `-p health-coach-staging` flags (or explain why kept).
  - **`SECURITY.md`:** canonical owner of threat model, trust boundaries & security controls; add `X-Frame-Options: DENY` and `Content-Security-Policy`; document Group `-1` private-chat-only gate (`ChatType.PRIVATE`); document fail-closed Fernet decryption and complete removal of `media_cache`.
  - **`docs/ARCHITECTURE.md`:** replace `Database._run_schema_migrations()` with `init_schema_and_verify_key()` (`app/db/schema.py`); fix `get_meal_context_bundle` breakdown (3 `daily_rollup` + 1 `exercise` `reconcile` + optional 7d `nutrition-log` `reconcile`, returning uncompacted records); fix `/healthz` `503` conditions (`!tg_app.running` OR `!updater.running` OR `!db.check_health()`); update module diagram to the 6-layer architecture; link to `SECURITY.md` instead of repeating security bullets verbatim.

- [ ] **Step 2: Grep-verify zero stale references remain**
  - Run: `git grep -n -E "MEDIA_CACHE_DIR|media_cache|_run_schema_migrations|MiniHealthCoach/0\.1|Single-User \(.main.\)" README.md SECURITY.md docs/ARCHITECTURE.md docs/SETUP_GUIDE.md docs/USER_GUIDE.md .env.example .env.staging.example`
  - Expected: zero matches.

- [ ] **Step 3: Commit**
  - `git add README.md SECURITY.md docs/ARCHITECTURE.md docs/SETUP_GUIDE.md docs/USER_GUIDE.md .env.example .env.staging.example && git commit -m "docs: realign documentation to single ownership, 6-layer architecture, and zero drift"`

---

### Task 19: Final Whole-Branch Verification & Merge Readiness Report

**Files:** none (verification only)

- [ ] **Step 1: Run full verification suite**
  - Run:
    - `uv run pytest -v -W default`
    - `uv run ruff check app tests scripts`
    - `uv run ruff format --check app tests scripts`
    - `find app -name '*.py' -exec wc -l {} + | sort -rn | head -n 15`
    - `find tests -name '*.py' -exec wc -l {} + | tail -n 1`
    - `git diff --stat feat/parallel-vps-staging..HEAD`

- [ ] **Step 2: Confirm every constraint holds**
  - All tests pass with zero regressions and zero `app/` deprecation warnings.
  - Zero Ruff lint or format issues.
  - Largest file in `app/` is `<= 450 LOC`.
  - Branch `refactor/py315-deep-cleanup` is clean and ready to merge into `feat/parallel-vps-staging`.
  - Present before/after LOC metrics and ask user before merging into `feat/parallel-vps-staging` (do not merge or push unasked).
