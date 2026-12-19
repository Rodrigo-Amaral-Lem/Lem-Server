# SPDX-License-Identifier: GPL-3.0-only
"""Run correction identity and replacement races against real PostgreSQL locks.

Uses the same loopback-only disposable-schema fixture as the branding checks.
No production URL is accepted; unset LEM_TEST_POSTGRES_URL skips these cases.
"""
import pytest

from test_postgres_branding import postgres_setup
from test_maintenance_v7 import (
    test_photo_retry_identifies_the_exact_migrated_replacement,
    test_replacement_during_sync_read,
)
from test_question_identity import test_versioned_layout_normalizes_only_retained_editable_answers
from test_report_revisions import (
    test_compare_revision_permissions_and_dates,
    test_console_cancel_detects_a_photo_uploaded_during_confirmation,
    test_console_delete_after_competing_correction,
    test_retire_keep_media_reuse_code_repeat_and_export,
    test_history_change_dates_cancel_permissions_and_purge,
    test_old_inline_report_and_changed_attachment,
    test_restore_across_correction_keeps_intervening_versions_and_media,
    test_restore_guards_rollback_and_concurrent_retry,
    test_multiple_missed_corrections_and_final_deletion,
    test_restore_retry_after_opening_another_copy,
)
from test_report_corrections import (
    correction_case,
    test_remove_cloned_evidence_without_reading_its_bytes,
    test_two_concurrent_corrections_only_one_replaces_and_loser_survives,
    test_cancel_racing_commit_never_removes_both_reports,
)
from test_correction_identity import (
    test_correction_accepts_identity_missing_from_frozen_answer,
    test_second_admin_corrects_identity_on_a_historical_report,
    test_upgrade_preserves_pending_corrections_and_checks_later_station_writes,
    test_correction_updates_shared_station_and_preserves_history,
    test_staged_or_cancelled_identity_edit_does_not_change_station,
    test_untouched_legacy_identity_answers_do_not_change_station,
    test_competing_identity_edits_commit_only_the_winners_fields,
    test_failed_correction_rolls_back_identity_and_both_reports,
    test_newer_intervention_is_never_silently_overwritten,
)


@pytest.fixture
def setup(postgres_setup):
    # Reuse the API scenarios unchanged: SQLite cannot validate FOR UPDATE races.
    return postgres_setup


def test_correction_uses_same_lock_order_as_ordinary_closure(correction_case):
    """A concurrent catalogue writer must not create a charger/catalogue cycle."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from sqlalchemy import event, select
    from app.models import Charger
    from app.stations import lock_catalogue
    from test_report_corrections import start
    from test_correction_identity import edited_body

    c, h, _, app, _ = correction_case
    working = start(correction_case)
    engine = app.state.factory.kw['bind']
    catalogue_requested = Event()

    def track_request(connection, cursor, statement, parameters, context, many):
        if 'station_catalogue_lock' in statement.lower() and 'FOR UPDATE' in statement:
            catalogue_requested.set()

    with app.state.factory() as writer:
        # Simulate the first lock taken by ordinary closure/import/console edits.
        lock_catalogue(writer)
        event.listen(engine, 'before_cursor_execute', track_request)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(c.post, f'/api/reports/{working["id"]}/correction/commit',
                                     headers=h, json=edited_body(working))
                try:
                    assert catalogue_requested.wait(10), 'Correction never requested the catalogue lock'
                    # The correction is waiting for us. It must not already hold
                    # this later lock, or two valid operations can deadlock.
                    writer.scalar(select(Charger).where(Charger.id == working['charger_id'])
                                  .with_for_update(nowait=True))
                finally:
                    writer.rollback()
                response = future.result(timeout=15)
                assert response.status_code == 200, response.text
        finally:
            event.remove(engine, 'before_cursor_execute', track_request)
