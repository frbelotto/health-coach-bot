# Deep Refactor, Bug Fixes & Python 3.15 Alignment — Design Specification

**Date:** 2026-12-25  
**Branch:** `feat/parallel-vps-staging` (baseline `main` = `67ddb16`, v0.3.1)  
**Scope:** Option 3 — Deep Complete Refactoring (`app/`, `tests/`, `docs/`, config, and Python 3.15 alignment)

---

## 1. Intent & Why

Branch `feat/parallel-vps-staging` has already progressed significantly over `main` (v0.3.1), adding parallel VPS staging tooling and an initial modularization pass. However, a full audit of the branch surfaced concrete correctness bugs, pre-v0.3 legacy remnants, duplicated logic, oversized multi-responsibility modules, heavy test boilerplate, Python 3.15 modernization opportunities, and documentation drift.

Current repository footprint (~31,458 LOC total):

- `app/`: **16,629 LOC** across 59 Python files (largest: `features/meals.py` 1,153L, `google_health/queries.py` 852L, `telegram/retry_queue.py` 785L, `db/users.py` 701L, `google_health/client.py` 662L, `barcode.py` 571L, `features/onboarding.py` 570L, `features/admin.py` 570L, `features/llm_setup.py` 519L, `telegram/announcements.py` 512L, `telegram/messaging.py` 508L)
- `tests/`: **13,045 LOC** across 26 test files + `conftest.py` (738 `SimpleNamespace(` calls, 500 `AsyncMock(` calls, 28 test functions >100 LOC, `RecordingBot` used in only 1 file)
- `docs/` + `README.md` + `SECURITY.md`: **1,147 LOC** across 5 Markdown files
- `scripts/`: **637 LOC** (`sync_staging_db.sh` 446L, `sanitize_staging_db.py` 191L)

The goal of this refactoring is to eliminate all verified bugs, strip dead and pre-v0.3 legacy code, establish crisp single-responsibility module boundaries across `app/` and `tests/`, align the entire codebase idiomatically with Python 3.15 (`cpython-3.15.2`, Ruff `0.17+`), and establish single-owner, drift-free documentation.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- Fix all **12 verified bugs** with targeted regression tests.
- Remove all pre-v0.3 legacy (`media_cache`/`media_paths`, `_SCHEMA_MIGRATIONS`, `_migrate_plaintext_fields_in_conn`, single-user upgrade guide) and dead shims/parameters.
- Establish a clean, modular `app/` architecture with an explicit, acyclic dependency DAG (target `<= 450 LOC` per `.py` file under `app/`, zero `app.db ↔ app.ai` mutual coupling, zero domain→transport inversions).
- Modernize `app/` idiomatically to Python 3.15 and enforce a stricter Ruff ruleset across `app`, `tests`, and `scripts`.
- Dramatically shrink and clarify `tests/` by moving repetitive Telegram/DB/i18n setup into shared `conftest.py` builders/fixtures, merging overlapping files, and splitting all 28 monolithic >100 LOC test functions without losing behavioral coverage.
- Realign all 5 documentation files plus `.env.example`/`.env.staging.example` around strict single ownership with zero factual drift.

### Non-Goals
- Adding new user-facing features or changing Telegram command UX.
- Adding `/cancel` to Telegram's `/` command menu (`commands.json` / `COMMAND_ORDER` remain without `/cancel`, per explicit user decision).
- Changing external APIs (Google Health API v4, Open Food Facts API v2, Pydantic AI 6-provider allowlist) or container hardening posture (`appuser` `10001`, `cap_drop: [ALL]`, `no-new-privileges`, loopback OAuth bind + Tailscale Funnel).

### Anti-Goals
- Breaking existing production or staging SQLite databases created on `main` (v0.3.1).
- Preserving redundant internal facade classes, compatibility shims, or legacy module re-exports purely for backward compatibility of internal imports (explicitly rejected by the user).
- Weakening any security boundary (mandatory Fernet encryption, fail-fast key verification, invite-only RBAC, Group `-1` private-chat gate, SSRF-safe allowlist, 6 OAuth security headers, `PRAGMA secure_delete=ON`, secret/PII log hygiene).
- Over-fragmenting cohesive logic into trivial ~20-line files that lack a real responsibility boundary.

---

## 3. Constraints & Compatibility Baseline (`main` v0.3.1)

- **Deployment baseline:** Every running instance (production and staging) is at least on `main` (`67ddb16`, v0.3.1), which already includes all v0.3 schema columns (`coach_persona`, `coach_custom_prompt`, `coach_history_feedback_enabled`, `coach_life_impact_enabled`, `logged_entries.coach_tip`, `logged_entries.meal_type`, `user_profile.routine_and_training`, `user_profile.active_plan`, `users.last_announced_at`, `pending_announcements`), mandatory Fernet column encryption, multi-user BYOK, and in-memory meal photo processing (`media_paths=[]`).
- **Existing SQLite compatibility (`meal_drafts.media_paths_json`):** Existing databases created on `main` still carry the unused `media_paths_json` column (with `DEFAULT '[]'`). The refactored code stops reading and writing it and omits it from fresh `SCHEMA_SQL` `CREATE TABLE meal_drafts` DDL, so existing `main` databases keep working without a destructive table rebuild.
- **Encryption guardrails:** Retain `_verify_existing_ciphertext_key()` during startup `init()` as a fail-fast check against a wrong `TOKEN_ENCRYPTION_KEY`. Tighten `FernetCryptoMixin._decrypt()` to fail closed (`RuntimeError`) on any non-empty value lacking the `fernet:` prefix instead of returning plaintext silently.
- **Staging DB sanitizer:** Keep `scripts/sanitize_staging_db.py` `KNOWN_TABLES` aligned with the SQLite schema (`users`, `user_llm_config`, `oauth_tokens`, `user_profile`, `pending_announcements`, `invite_tokens`, `oauth_states`, `meal_drafts`, `logged_entries`, `coach_messages`).
- **Active `.env` contract:** Keep all active environment variables intact, removing only `MEDIA_CACHE_DIR`.
- **Toolchain & runtime:** Python `>=3.15` (`cpython-3.15.2`, `python:3.15-slim`), `uv`, Ruff `0.17+` (`target-version = "py315"`).
- **Phase gate:** Every phase must end with `uv run pytest`, `uv run ruff check app tests scripts`, and `uv run ruff format --check app tests scripts` all passing.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
| --- | --- | --- | --- |
| **1. Surgical Cleanup + Bugs + Py 3.15 + Docs** | Fix the 12 bugs, remove `media_cache` and pre-v0.3 migrations, extract a few shared helpers, apply Python 3.15 syntax, fix docs. | Smallest diff risk, but leaves `meals.py` (1,153L), `users.py` (701L), `queries.py` (852L), `retry_queue.py` (785L), and 13kL test boilerplate untouched. | Rejected |
| **2. Cleanup + Focused Structural Refactor + Py 3.15 + Docs** | Everything in Approach 1 plus splitting the largest bottlenecks (`meals.py`, `users.py`, `queries.py`), adding `conftest.py` builders, and consolidating 2–3 overlapping test files. | Balanced diff size, but leaves mid-large modules (`retry_queue.py`, `barcode.py`, `admin.py`, `onboarding.py`, `llm_setup.py`) and monolithic >100L tests intact. | Rejected |
| **3. Deep Complete Refactoring** | Everything in Approach 2 plus decomposing every >450L module by responsibility, simplifying internal facades without legacy shims, and restructuring all 26 test files (splitting all 28 monolithic >100L tests). | Largest diff on an already-large branch; mitigated by executing in 6 independently verified phases with strict AST guardrails. Maximizes clarity, eliminates bloat, and cleanly aligns code, tests, and docs to Python 3.15. | **Selected by user** |

---

## 5. Phase-by-Phase Design (6 Ordered Phases)

### Phase 1 — Verified Bug Fixes & Observability

Fix all 12 verified bugs in `app/` before structural moves so behavior changes stay crisp and auditable:

1. **Weekly summary spam loop on full retry queue** (`app/telegram/jobs.py`, `app/telegram/retry_queue.py`):
   - When `run_with_retry` rejects a task because per-user or global queue limits are reached, invoke `on_terminal("queue_full")` (or return an explicit `RetryOutcome` enum) so `_dispatch_weekly_summary_for_user` marks `last_weekly_summary_key` and stops re-triggering every 60s until midnight.
2. **Stale credentials/settings during weekly summary retries** (`app/telegram/jobs.py`):
   - On `is_retry=True`, re-fetch `user`, `i18n`, and `llm_config`, and re-verify `user.weekly_summary_enabled` and OAuth token presence before running `fetch_and_generate_weekly_summary`.
3. **Global retry semaphore starvation / head-of-line blocking** (`app/telegram/retry_queue.py`):
   - In `execute_task`, invert lock acquisition order to acquire `user_locks.acquire(target_user_id)` **before** `self._semaphore` so one user holding their lock cannot consume all 3 global retry slots and block other users. Normal handlers never acquire `_semaphore`, so lock inversion cannot deadlock.
4. **`shutdown()` and `cancel_all_for_user()` leaking active `running_task`** (`app/telegram/retry_queue.py`):
   - Capture `running = task.running_task` before calling `_release(task)` and cancel `running` when `running is not None and not running.done() and running is not asyncio.current_task()`, matching `cancel_task()`.
5. **Partial-scope `403` masking full Google Health API outage** (`app/google_health/queries.py`):
   - Track `403`-skipped queries separately from errors in `_safe_query` / `get_health_range_summary`. Raise `GoogleHealthAPIError` whenever at least one non-`403` query ran and **every** non-`403` query failed, instead of silently returning an all-zero summary.
6. **`401` on final retry attempt & unhandled `JSONDecodeError`** (`app/google_health/client.py`):
   - Track token refresh separately from transient-error retry attempts so a `401` on the last transient retry still gets one post-refresh retry instead of raising bogus `GoogleHealthAPIError(500, "Maximum retry attempts exceeded.")`.
   - Catch `ValueError` around `resp.json()` in `_refresh_access_token` and `_request` and wrap into `GoogleHealthAuthError` / `GoogleHealthAPIError` (matching `verify_account_linked`).
7. **Orphaned sibling tasks in `_gather_cancelling_on_auth_error`** (`app/google_health/queries.py`):
   - Await tasks using `asyncio.wait(..., return_when=asyncio.FIRST_EXCEPTION)` (or equivalent cancellation logic) so auth errors cancel siblings immediately rather than blocking behind earlier dict entries, and cancel all unfinished sibling tasks in `finally` on any `BaseException` (including `CancelledError`).
8. **`job_queue=None` misleading schedule message & stuck `PENDING` state** (`app/telegram/retry_queue.py`):
   - When `_schedule_task` downgrades to `AWAITING_MANUAL` because `job_queue is None`, send the manual-retry notice instead of `ai_retry.scheduled` / `ai_retry.retry_failed_rescheduled`.
   - Guard `_schedule_task` inside `_handle_retry_exception` with `try/except` so scheduler errors cleanly transition to `AWAITING_MANUAL` instead of leaving `task.status == PENDING` with no scheduled job.
9. **Conflicting text-capture states on callback entry points** (`app/telegram/features/llm_setup.py`, `onboarding.py`, `profile.py`):
   - Call `clear_conflicting_text_states(bot_data, user_id, keep=...)` on `llm:pick`, `llm:tier`, `onb:persona_custom`, `prof:persona_custom`, and `prof:wday:*`.
10. **Uncaught `GoogleHealthAPIError` inside Coach agent tools** (`app/ai/coach.py`):
    - Catch `GoogleHealthAPIError` in `fetch_daily_health_data` and `fetch_range_health_data` and return a clear unavailable notice to the model (matching `run_coach_chat` and `run_strategy_reality_check`).
11. **Empty meal draft saving & discarded `rollback_note` on `403`** (`app/ai/models.py`, `app/telegram/features/meals.py`):
    - Keep `MealAnalysisResult` permissive (do **not** add a Pydantic `@model_validator` rejecting empty drafts, so non-food photos and iterative item removals do not trigger broken LLM retries — *settled in builder review*). Add an `is_empty` property (`not self.items and not self.hydration`) on `MealAnalysisResult`, and reject save strictly inside the `save` callback with a user-facing notice and delete/keep guidance instead of reporting success after 0 writes.
    - Include `rollback_note` when reporting partial-save HTTP `403` failures.
12. **Minor/edge correctness & observability fixes**:
    - `app/telegram/messaging.py` (`reply_html_safe`): propagate `disable_web_page_preview` to **all** chunks when splitting `>4096` chars, and fall back to plain text only when `_is_html_parse_error(exc)` is true.
    - `app/telegram/features/onboarding.py`: call `answer_callback_safe(query)` for unauthorized callback queries before raising `ApplicationHandlerStop` so Telegram does not spin until timeout.
    - `app/telegram/announcements.py`: catch `(ZoneInfoNotFoundError, ValueError)` (written as `except ZoneInfoNotFoundError, ValueError:` after Phase 4) around all `ZoneInfo(...)` calls.
    - `app/db/models.py`, `app/db/meals.py`, `app/telegram/jobs.py`: add `deleted_pending_announcements: int` to `CleanupStats` and include it in periodic cleanup logs.

### Phase 2 — Pre-v0.3 Legacy & Dead Code Removal

- **Remove `media_cache` / `media_paths` pipeline completely:**
  - Delete `app/telegram/media.py`.
  - Remove `media_cache_dir` from `app/config.py`, `MEDIA_CACHE_DIR` from `docker-compose.yml`, `.env.example`, and `.env.staging.example`, and `mkdir -p .../media_cache` from `Dockerfile`.
  - Remove `media_paths`, `media_paths_json`, `stale_media_paths`, `_collect_user_media_paths`, `cleanup_user_media_paths`, and redundant double-cleanup calls from `app/db/*`, `app/telegram/state.py`, `app/telegram/features/account.py`, `app/telegram/features/meals.py`, `app/telegram/jobs.py`, and `tests/conftest.py`.
- **Remove pre-v0.3 schema/plaintext migration code:**
  - Remove `_SCHEMA_MIGRATIONS`, `_run_schema_migrations`, and `_migrate_plaintext_fields_in_conn` from `app/db/schema.py`.
  - Omit `media_paths_json` from `SCHEMA_SQL` `CREATE TABLE meal_drafts` and `_ENCRYPTED_COLUMN_SPECS` (existing `main` DBs keep the inert column undisturbed).
  - Keep `_verify_existing_ciphertext_key()` during `init()`.
  - Tighten `FernetCryptoMixin._decrypt()` so any non-empty string missing the `fernet:` prefix raises `RuntimeError` (fail-closed).
- **Remove dead, shadowed, or redundant code:**
  - Remove shadowed Group-0 `llm:` routing branches in `app/telegram/handlers.py` and `app/telegram/callbacks.py`.
  - Eliminate the triple `db.get_user` hit between Group `-1` (`onboarding.py`) and `handle_llm_callback` (`llm_setup.py`) by passing the already-authorized `UserRecord`.
  - Remove `_invoke_oauth_complete` `inspect.signature` 3-arg shim in `app/oauth_server.py`.
  - Remove redundant `_PROCESSING_ANNOUNCE_SENTINEL` in `app/telegram/features/admin.py`.
  - Remove 1-line `_send_with_retry_after` wrapper in `app/telegram/announcements.py`.
  - Remove unused `restrict_permissions: bool = False` param in `app/i18n/_common.py:atomic_write_json`.
  - Remove unused `reset_schedule: bool = False` param in `app/db/users.py:update_user_weekly_summary` (also eliminates its duplicate SQL assignment bug).
  - Remove unused `settings: Settings` param in `app/telegram/jobs.py:_dispatch_weekly_summary_for_user` and properly type `register_jobs(application: Application, settings: Settings)`.
  - Remove unused `UserLockManager.active_lock_count()` in `app/telegram/concurrency.py`.
  - Remove duplicate `get_user_llm_config_or_prompt` call inside `handle_voice_or_audio` (`meals.py`).
  - Fix incorrect `i18n: I18nService` type annotation in `retry_queue.py` to `I18nLike`.

### Phase 3 — Deep Structural Decomposition of `app/`

Establish a strict, acyclic 6-layer dependency architecture (updated to reflect actual `app.i18n → app.ai` and `app.barcode/adapter → app.ai` edges verified in the repo — *settled in builder review*):

```mermaid
flowchart TD
    L0["Layer 0 (Leaf): config, fs_utils, llm_types"]
    L1["Layer 1 (Data & External I/O): db, google_health, barcode/{decoder,client}"]
    L2["Layer 2 (AI Core): ai (factory, runner, models, errors, personas, prompts, context, history, router, analyzer, coach)"]
    L3["Layer 3 (App Services): i18n, barcode/adapter"]
    L4["Layer 4 (Transports): oauth_server, telegram"]
    L5["Layer 5 (Composition Root): main"]

    L5 --> L4 --> L3 --> L2 --> L1 --> L0
    L4 --> L2
    L4 --> L1
    L4 --> L0
    L3 --> L1
    L3 --> L0
    L2 --> L0
    L1 --> L0
```

**Note on layer purity:**
- `app/llm_types.py` (new leaf module, pure Pydantic + stdlib, zero `pydantic_ai` imports) owns `AllowedProvider`, `ProviderPreset`, `PROVIDER_PRESETS`, `UserLLMConfig`, `KeyValidationStatus`, `KeyValidationResult`, `sanitize_model_name`, `mask_api_key`, and `MAX_CUSTOM_PERSONA_CHARS`. Neither `app.db` nor `app.ai` imports the other!
- `app/i18n/service.py` owns `type I18nLike = I18nService | UserI18nView` and a single helper `i18n_for_user(i18n_service, user)` (fixing the `app.barcode → app.telegram.deps` inversion and removing duplicated `for_user(...)` argument lists). `i18n_for_user` accepts a structural locale protocol or `TYPE_CHECKING` reference so `app.i18n` never needs a runtime import of `app.db`.
- `app/barcode/decoder.py` and `app/barcode/client.py` stay in Layer 1 (zero `app.ai`/`app.i18n`/`app.telegram` imports); `app/barcode/adapter.py` sits in Layer 3 because it builds `app.ai.models.MealAnalysisResult`.
- `app/ai` never imports `app.i18n`, `app.barcode`, or `app.telegram`.

**Module-by-module decomposition (target `<= 450 LOC` per `.py` file under `app/`):**

| Current Module | New Structure | Responsibility Split |
| --- | --- | --- |
| `app/ai/providers.py` (215L) | `app/llm_types.py` (Layer 0) | Pure SSRF-safe BYOK config/allowlist types & validators; removes `app.db → app.ai` edge. |
| `app/ai/{router,analyzer,coach}.py`, `app/i18n/{translator,invite_guide}.py` | Add `app/ai/runner.py` (or helper in `factory.py`) | Single `run_agent_with_timeout(...)` helper eliminating the 6x duplicated `if agent is not None / else async with` + `asyncio.wait_for` pattern. |
| `app/db/users.py` (701L) | `app/db/users.py`, `app/db/invites.py`, `app/db/profiles.py` | Split cleanly into accounts/locale/weekly/offboarding (`users.py`), invite tokens (`invites.py`), and profile/coach settings/BYOK config (`profiles.py`). Internal facades may be simplified freely where cleaner. |
| `app/google_health/client.py` (662L) | `app/google_health/scoped.py` + `app/google_health/client.py` | Separate `ScopedGoogleHealthProtocol`, `ScopedGoogleHealthClient`, and exception classes (`scoped.py`) from HTTP transport, OAuth refresh, pagination, and endpoints (`client.py`). |
| `app/google_health/oauth.py` (57L) + `app/oauth_server.py` (419L) | Move `build_authorization_url` into `app/google_health/oauth.py`; slim `app/oauth_server.py` | `oauth.py` owns all Google OAuth URL/scope/revoke primitives; `oauth_server.py` extracts HTML page rendering and token exchange helpers out of `oauth_callback`. |
| `app/google_health/queries.py` (852L) | `app/google_health/parsers.py` + `app/google_health/queries.py` + move compaction to `app/ai/context.py` | Point parsers (including public `parse_meal_log_point`) & body/recovery assembly in `parsers.py`; concurrent fetch orchestration in `queries.py`; LLM prompt compaction (`compact_7d_nutrition_history`, `_compact_meal_bucket`) in `app/ai/context.py`. `get_meal_context_bundle` changes its return contract to uncompacted `(today_summary: DailyHealthSummary \| None, recent_7d_meals: list[tuple[date, MealLogSummary]] \| None)` and callers (`features/meals.py`) pass `recent_7d_meals` to `compact_7d_nutrition_history(...)`, avoiding any Layer 1 → Layer 2 inversion (*settled in builder review*). |
| `app/i18n/service.py` (484L) | `app/i18n/validation.py` + `app/i18n/service.py` | Extract catalog validation/repair helpers (and `UserI18nView` if needed) into `validation.py` so `service.py` (with `I18nLike` and `i18n_for_user`) stays comfortably `<= 450 LOC` (*settled in builder review*). |
| `app/barcode.py` (571L) | `app/barcode/` (`__init__.py`, `decoder.py`, `client.py`, `adapter.py`) | Local Pillow/`zxing-cpp` decode (`decoder.py`); Open Food Facts v2 client & product models reusing a lifecycle-managed shared `httpx2.AsyncClient` (`client.py`); meal-draft/LLM prompt adapters (`adapter.py`, Layer 3). |
| `app/telegram/state.py` (397L) + `announcements.py` (512L) | `state.py` owns **all** `bot_data` keys; deduplicate `announcements.py` (split into `announcement_schedule.py` + `announcements.py` if still `> 450 LOC`) | Remove duplicate `ADMIN_ANNOUNCE_STATES_KEY` / `ADMIN_ANNOUNCE_DRAFTS_KEY` from `announcements.py`. Extract one shared throttled `Semaphore(3)` + `rate_lock` + `gather` broadcast delivery helper; move timezone/business-hours & eligibility classification into `announcement_schedule.py` if needed to meet `<= 450 LOC` (*settled in builder review*). |
| `app/telegram/deps.py` (260L) + `messaging.py` (508L) | Consolidate shared Telegram helpers (split `chunking.py` out of `messaging.py` if still `> 450 LOC`) | Single `resolve_reply_target` in `deps.py` (remove duplicates in `messaging.py`/`onboarding.py`), shared `refresh_for_retry`, shared `authorized_user_context` (auth + lock + refresh), and streamline overlapping chunk/HTML-fallback helpers in `messaging.py`; extract HTML/text chunking into `chunking.py` if needed to meet `<= 450 LOC` (*settled in builder review*). |
| `app/telegram/retry_queue.py` (785L) | `app/telegram/retry/` (`__init__.py`, `models.py`, `cards.py`, `service.py`) | Enums/dataclasses/constants (`models.py`), inline keyboard & status-card rendering (`cards.py`), queue registry/scheduling/lock/error state machine (`service.py`). |
| `app/telegram/features/meals.py` (1,153L) | `features/barcode.py`, `features/meals.py`, `features/meal_callbacks.py`, intake routing in `handlers.py` (or `features/intake.py`) | Barcode command/photo/document flow (`barcode.py`); media download, meal draft creation/refinement, photo handler (`meals.py`); `toggle`, `cancel`, `save`+rollback, `undo` callbacks (`meal_callbacks.py`); free-form text/voice intent routing & Coach dispatch (`handlers.py` or `features/intake.py`). |
| `app/telegram/features/admin.py` (570L) | `features/admin_users.py` + `features/admin_announce.py` | Separate `/invite`, `/users`, `/revoke` from `/announce` preview, callbacks, and text capture. |
| `app/telegram/features/onboarding.py` (570L) | `features/onboarding_gate.py` + `features/onboarding.py` | Separate Group `-1` middleware, private-chat gate, and lazy locale/command sync from Step 2/3 keyboards and confirmation flows. |
| `app/telegram/features/llm_setup.py` (519L) | `features/llm_views.py` + `features/llm_setup.py` | Separate keyboard/HTML panel builders from `/llm` command, decomposed callback router, and secret-deleting key/tier capture. |
| `app/telegram/features/profile.py` (444L) | Keep cohesive, decompose `handle_profile_callback` (199L) | Extract focused per-action helper functions cleanly inside `profile.py`. |

**Expanded AST guardrails (`tests/test_architecture_guardrails.py`):**
- Zero runtime import cycles under `app/`.
- `app.db` never imports `pydantic_ai`, `app.ai`, `app.i18n`, `app.barcode`, or `app.telegram`.
- `app.google_health` never imports `app.ai`, `app.i18n`, `app.barcode`, or `app.telegram`.
- `app.ai` never imports `app.i18n`, `app.barcode`, or `app.telegram`.
- `app.barcode` never imports `app.telegram` (and `app.barcode.{decoder,client}` never import `app.ai` or `app.i18n`).
- No private cross-module imports (`from app.x import _y`) anywhere under `app/` (generalized beyond `invite_guide` → `i18n.service`, with an explicit narrow exemption only for internal sibling `_common` if kept).
- Maximum module length guardrail: every `.py` file under `app/` must be `<= 450 LOC`.

### Phase 4 — Python 3.15 Modernization & Ruff Hardening

- **Remove `from __future__ import annotations`** across `app/` (PEP 649/749 native deferred annotations); verify Pydantic v2, Pydantic AI, and FastAPI runtime behavior across the full suite.
- **PEP 810 `lazy import` / `lazy from ... import ...`:**
  - Lazy-import the 6 provider SDK pairs (`google`, `openai`, `anthropic`, `openrouter`, `groq`, `mistral`) in `app/ai/factory.py` using `match provider:` dispatch so startup loads only the provider(s) actually invoked.
  - Lazy-import `PIL` and `zxingcpp` in `app/barcode/decoder.py` and `PIL` in `app/ai/analyzer.py`.
- **PEP 814 `frozendict`:** use built-in `frozendict` for immutable module-level lookup mappings (`PROVIDER_PRESETS`, `_PERSONA_DIRECTIVES`, `_HTTP_KIND_MAP`, `_PRIORITY`, `OAUTH_SECURITY_HEADERS`, `_MODEL_TIERS`, nutrient lookup maps).
- **PEP 695 `type` aliases:** replace `I18nLike = ...`, `RetryOperation = ...`, `TerminalCallback = ...`, `CatalogTranslatorFn = ...`, `AnnouncementTranslatorFn = ...`, `ModelTier = ...` with `type ... = ...`.
- **PEP 758 unparenthesized `except A, B:`** consistently across `app/`.
- **Stdlib & hygiene cleanups:**
  - Drop `.replace("Z", "+00:00")` in `datetime.fromisoformat(value)`.
  - Use `typing.Self` for `__aenter__`, `@model_validator`, and classmethod constructors.
  - Use proper `__aexit__` annotations (`type[BaseException] | None`, `BaseException | None`, `TracebackType | None`).
  - Use `Path.chmod()` and `Path.replace()` instead of `os.chmod()` / `os.replace()`.
  - Use `Annotated[str | None, Query()] = None` in FastAPI routes (`app/oauth_server.py`).
  - Merge multi-`startswith` checks into tuple form (`PIE810`).
  - Properly close intermediate Pillow `Image` objects in `optimize_image_bytes` (fixing `PLW2901` resource leaks) and combine nested `with` statements (`SIM117`).
  - Replace `logger.exception(...)` outside `except` handlers (`LOG004`) with `logger.error(...)`.
  - Replace all 15 production `assert` statements in `app/` with explicit runtime guard checks.
  - Remove redundant `int(round(...))` (`RUF046`) and unnecessary ternary expressions (`FURB110`).
- **Ruff configuration (`pyproject.toml`):**
  - Expand `[tool.ruff.lint] select` to `["E", "F", "I", "UP", "B", "FURB", "LOG", "PIE", "PTH", "FAST", "RUF", "SIM", "PYI"]`.
  - Keep `ignore = ["E501"]` (plus `RUF001`/`RUF002` only if triggered by intentional UI typography such as en-dashes or emojis).

### Phase 5 — Full Test Suite Restructuring (`tests/`)

- **Shared fixtures & builders (`tests/conftest.py`):**
  - Add reusable factories/fixtures: `make_update(...)`, `make_callback_update(...)`, `make_context(...)`, `make_db(...)` / `db_env`, and `make_i18n(...)`, and adopt `RecordingBot` broadly across handler/feature tests to eliminate repeated `SimpleNamespace`/`AsyncMock` scaffolding.
- **Consolidate overlapping test files:**
  - Fold `test_meal_draft_flow.py` (76L) into the meal/lifecycle tests.
  - Fold `test_oauth_expiry_alert.py` (132L) into the jobs tests.
  - Merge `test_provider_agnostic_llm.py` (144L) + `test_byok_llm.py` (254L) into one cohesive BYOK/LLM suite.
  - Deduplicate overlapping OAuth and security tests scattered across `test_security_and_rollback.py`, `test_multiuser_oauth_privacy.py`, and `test_multiuser_security.py` into cleanly scoped domain files (`test_oauth_server.py`, `test_security_rbac_and_isolation.py`, `test_meal_save_rollback.py`).
- **Decompose oversized tests & align coverage:**
  - Split all 28 monolithic test functions `>100 LOC` into focused, single-concern tests (target `<= 80 LOC` per test function).
  - Remove obsolete `media_cache` / legacy plaintext-migration tests while preserving fail-closed Fernet decryption and wrong-`TOKEN_ENCRYPTION_KEY` startup failure tests.
  - Add explicit regression tests covering all 12 Phase 1 bug fixes.

### Phase 6 — Documentation Single-Owner Realignment

Fix all 11 verified drift items and assign each document a single clear ownership scope:

- **`README.md`** (concise overview, quick start, command table):
  - Fix `translate_announcement_text` description (`output_type=str` plain text, not Structured Output).
  - Describe `/cancel` accurately as a direct command (do **not** claim it is in the `/` menu).
  - Remove `media_cache` / `MEDIA_CACHE_DIR` mentions.
- **`docs/USER_GUIDE.md`** (strictly end-user manual):
  - Remove duplicated Section 7 Administrator Commands and link to `docs/SETUP_GUIDE.md`.
  - Fix overstated native `audio/ogg` claim for Anthropic and OpenAI presets.
  - Document the full `/cancel` scope (custom persona, weekly time, `/barcode`, `/llm`, locale reconfiguration, `/announce`) as a direct command.
  - Remove legacy media cache mentions.
- **`docs/SETUP_GUIDE.md`** (VPS deployment, staging, backup/restore, admin operations):
  - Remove stale "Upgrading from Single-User (`main`) to Multi-User BYOK" section.
  - Remove `MEDIA_CACHE_DIR`; update `OPENFOODFACTS_USER_AGENT` default to `MiniHealthCoach/<version>` (also update `.env.example` and `.env.staging.example`).
  - Document `DB_FILENAME` and `scripts/sanitize_staging_db.py` fail-closed `KNOWN_TABLES` + explicit `RETAIN_ADMIN_TABLES` delete invariants.
  - Deduplicate the shared-`GOOGLE_CLIENT_ID` revocation warning inside `SETUP_GUIDE.md`.
  - Remove redundant `-p health-coach-staging` flags in examples where `docker-compose.staging.yml` already sets `name: health-coach-staging` (or explain explicitly why kept).
- **`SECURITY.md`** (canonical single owner of threat model, trust boundaries & security controls):
  - Add the 2 omitted OAuth security headers (`X-Frame-Options: DENY`, `Content-Security-Policy`).
  - Document the Group `-1` private-chat-only gate (`ChatType.PRIVATE`).
  - Document fail-closed Fernet decryption and complete removal of `media_cache`.
- **`docs/ARCHITECTURE.md`** (system context, flows, data model, updated module map, ADRs):
  - Replace outdated `Database._run_schema_migrations()` reference with `init_schema_and_migrate()` (`app/db/schema.py`).
  - Fix `get_meal_context_bundle` query breakdown (3 `daily_rollup` calls + 1 `exercise` `reconcile` + optional 7d `nutrition-log` `reconcile`).
  - Fix `/healthz` `503` conditions (`!tg_app.running` OR `!updater.running` OR `!db.check_health()`).
  - Document the new 6-layer module layout and link directly to `SECURITY.md` instead of repeating security bullets verbatim.

---

## 6. What's Left to the Builder

The planner/builder has latitude to settle the following without re-consulting the user:

- Exact composition style inside `app/db/` (focused mixins vs. composed domain repositories) as long as internal imports stay clean, zero dead shims remain, and `app.db` never imports `app.ai` or `pydantic_ai`.
- Exact placement of `handlers.py` vs. `features/intake.py` for free-form text/voice intake routing, and exact private helper names inside newly split modules.
- Exact signature of `RetryOutcome` vs. `on_terminal("queue_full")` between `RetryQueueService` and `jobs.py`.
- Exact pytest fixture scopes (function vs. module) and helper names in `tests/conftest.py`.
- Exact Ruff `per-file-ignores` in `pyproject.toml` if a test-only pattern (e.g., `S101` or `SIM117` in test fixtures) warrants a targeted exemption.
- How `app/barcode/client.py` receives its shared `httpx2.AsyncClient` lifecycle hook in `app/main.py` (closed cleanly on shutdown alongside `GoogleHealthClient`).
