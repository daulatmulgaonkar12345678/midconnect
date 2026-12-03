# V20 Category Slug Migration: Rollback Safety Review

Scope: `backend/migrations/V20_backfill_category_slugs.py` and its tests. Verified only against a disposable local MongoDB 7.0.14 on 127.0.0.1:27117. No production database was touched, and no `--apply` or production rollback was run.

## 1. Backup validation
- The backup is written before any write to the `categories` collection. A duplicate-slug scan runs before the backup and before any write.
- Backup creation failure (OSError) is converted to a blocked run, exit 2. It no longer escapes as a traceback.
- Rollback validates backup structure before opening a database write. A record with `slug_field_present: false` and a non-null slug is rejected before database access.
- Tests: `test_backup_creation_failure_exits_2`, `test_backup_validation_failure_exits_2`, `test_backup_rejects_absent_field_with_non_null_slug`, `test_v20_rollback_fails_closed_on_invalid_backup_structure`, `test_v20_backup_file_creation_never_overwrites_existing_backup`.

## 2. Conditional restoration
- Restore writes are conditional on `assigned_slug` at write time. A slug changed after V20 is not overwritten. The write checks `matched_count`.
- A document already in its pre-V20 state counts as ALREADY and is not written. This makes a rerun after a partial rollback idempotent.
- A per-document `PyMongoError` during restore is reported as a conflict (exit 3). The document is not overwritten.
- Tests: `test_v20_rollback_restores_exact_slug_field_state`, `test_v20_rollback_skips_slug_changed_after_v20`, `test_v20_rollback_write_is_conditional_on_assigned_slug_at_write_time`, `test_rollback_write_error_mid_run_is_incomplete_and_rerun_recovers`, `test_rollback_rerun_is_idempotent_and_exits_zero`.

## 3. Index provenance
- A unique sparse index that V20 created is dropped before nulls are restored. An index that existed before V20 is never dropped. If restored state would violate it, the rollback fails closed.
- Missing-field documents are not counted as explicit nulls under a pre-existing index. Only explicit null or empty slugs are counted.
- Tests: `test_v20_rollback_drops_v20_created_index_before_restoring_nulls`, `test_v20_rollback_never_drops_preexisting_index_and_fails_closed`, `test_v20_rollback_preserves_preexisting_index_for_single_null_restore`, `test_rollback_missing_field_docs_do_not_count_as_nulls_under_preexisting_index`, `test_v20_rollback_fails_closed_when_restored_state_violates_unique_index`.

## 4. Deleted documents
- A backed-up category that no longer exists counts as not restored. The run is incomplete and exits 3. It is no longer skipped silently with exit 0.
- Test: `test_rollback_with_deleted_category_is_incomplete_exit_3`.

## 5. Partial rollback
- Preflight is read-only. Conflicts found in preflight abort the whole rollback (exit 2) before any mutation, and the index is left in place. Tests: `test_v20_rollback_preflight_failure_leaves_database_untouched`, `test_v20_rollback_preflight_precedes_every_mutation_structurally`.
- A rollback that stops mid-run exits 3 and reports the incomplete status. Rerunning it recovers the remaining documents.

## 6. Rerun safety
- Reruns are safe: already-restored documents are ALREADY, documents still holding the V20 slug are restored, and nothing is overwritten. Verified against a disposable DB.

## 7. Exit-code contract
- `0` success: the migration or rollback completed and every check passed.
- `2` blocked / precondition failure: nothing was written, or the run failed closed before any unsafe mutation. Examples: missing `MONGO_URL`, an invalid or duplicate pre-existing slug, a backup that cannot be created or validated, an incompatible existing index, and a dry-run that `--apply` would refuse (printed as `DRY-RUN BLOCKED (exit 2): ...`).
- `3` incomplete / operational failure: part of the work was done and the run stopped. Examples: a partial backfill, unresolved concurrent conflicts, index creation failing after backfill, a rollback write error mid-run, and a backed-up category that was deleted. Rerunning is safe.
- Tests: `test_v20_exit_codes.py` (mocked, every case), `test_category_slug_resolution.py` and `test_v20_coverage_gaps.py` (DB-backed).

## 8. Coverage matrix (15 scenarios)
Type: `unit` = pure, no DB. `DB` = disposable MongoDB 7.0.14 on 127.0.0.1:27117 only. `mock` = mocked, no DB. Results are from the run recorded in section 9.

| # | Scenario | Test name(s) | Type | Result |
|---|---|---|---|---|
| 1 | Backfill missing slugs | `test_v20_apply_backup_writes_then_index_creation`, `test_v20_build_slug_plan_processes_full_collection_without_cap` | DB | PASS |
| 2 | Preserve existing valid slugs | `test_successful_apply_preserves_existing_valid_slugs`, `test_v20_empty_plan_still_reconciles_index`, `test_v20_fails_closed_on_preexisting_duplicate_slugs` | DB | PASS |
| 3 | Missing / null / empty distinctions in rollback | `test_v20_rollback_restores_exact_slug_field_state`, `test_rollback_restores_original_empty_string_slug`, `test_rollback_missing_field_docs_do_not_count_as_nulls_under_preexisting_index` | DB | PASS |
| 4 | Unique sparse index only after backfill | `test_v20_apply_backup_writes_then_index_creation`, `test_index_creation_failure_after_backfill_exits_3` | DB, mock | PASS |
| 5 | Reject duplicate pre-existing slugs | `test_v20_fails_closed_on_preexisting_duplicate_slugs`, `test_duplicate_existing_slug_exits_2` | DB, mock | PASS |
| 6 | Reject incompatible indexes | `test_v20_verify_slug_index_rejects_incompatible_semantic_options`, `test_v20_verify_slug_index_fails_closed_on_malformed_index` | DB | PASS |
| 7 | Concurrent population without overwrite | `test_v20_conditional_write_never_overwrites_concurrent_slug` | DB | PASS, **caveat: helper-level check, not a true concurrent race** |
| 8 | Unresolved conflicts detected | `test_v20_apply_conflicts_reported_and_index_deferred`, `test_partial_backfill_with_conflicts_exits_3` | DB, mock | PASS |
| 9 | No index while null/empty remain | `test_empty_string_slug_after_apply_blocks_unique_sparse_index`, `test_concurrent_unresolved_conflicts_defer_index_exit_3`, `test_v20_apply_conflicts_reported_and_index_deferred` | DB, mock | PASS |
| 10 | Rollback when V20 created index | `test_v20_rollback_drops_v20_created_index_before_restoring_nulls` | DB | PASS |
| 11 | Rollback when index pre-existed | `test_v20_rollback_never_drops_preexisting_index_and_fails_closed`, `test_v20_rollback_preserves_preexisting_index_for_single_null_restore` | DB | PASS |
| 12 | Preserve newer slugs in rollback | `test_v20_rollback_skips_slug_changed_after_v20`, `test_v20_rollback_write_is_conditional_on_assigned_slug_at_write_time` | DB | PASS |
| 13 | Partial rollback reported | `test_rollback_write_error_mid_run_is_incomplete_and_rerun_recovers`, `test_rollback_with_deleted_category_is_incomplete_exit_3` | DB | PASS |
| 14 | Rerun rollback safely | `test_rollback_rerun_is_idempotent_and_exits_zero` | DB | PASS |
| 15 | 53-category verification (9 required + 44 extra) | `test_fixture_53_categories_passes_real_verification_on_disposable_db`, `test_post_verify_passes_for_53_categories_with_44_additional_valid_slugs` | DB, unit | PASS |

Scenario 7 is only partly covered. The test checks that the conditional write refuses to overwrite a slug that was set concurrently. It does not run two writers at once, so a real race is untested.

## 9. Verification run (this change)
- Disposable DB (`PHASE1_TEST_MONGO_URL=mongodb://127.0.0.1:27117/`, `PHASE1_TEST_DB_NAME=midconnect_phase1_test`): 109 passed across `test_category_slug_resolution.py`, `test_v20_post_verification.py`, `test_v20_exit_codes.py`, `test_v20_isolation.py`, `test_v20_coverage_gaps.py`.
- Pure, no DB env: 60 passed, 49 skipped (the skips are the DB-gated tests, each with its reason).
- New tests in `test_v20_coverage_gaps.py`: `test_rollback_restores_original_empty_string_slug`, `test_empty_string_slug_after_apply_blocks_unique_sparse_index`, `test_successful_apply_preserves_existing_valid_slugs`, `test_dry_run_blocked_prints_exact_message_and_writes_nothing`. All pass.
- `py_compile` on the migration and the new test file: exit 0. `git diff --check`: exit 0.

## Limits
- All DB-backed tests run only when `PHASE1_TEST_MONGO_URL` and `PHASE1_TEST_DB_NAME` are set. Without them, those tests skip (45 skipped). They were run on the disposable instance only.
- The 9 public slugs remain mandatory. Additional valid slugs are accepted (53-category fixture passes).
- Production has not been rolled back or validated against live data. The production-side audit is still a separate, owner-run step.
