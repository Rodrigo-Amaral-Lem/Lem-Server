# Test the API and deployment tools

Run from the **Server repository root**. Use an isolated `.venv/`, fictitious records and
disposable databases under ignored `build/`. Never point test runners at production.

## Dependencies and baseline command

Install [server/requirements.txt](../server/requirements.txt) plus `pytest`, `httpx`, `pypdf` and
`python-dotenv` (installer configuration round-trip tests).
Video tests need both `ffmpeg` (to generate real clips) and `ffprobe` (to inspect them) on PATH.
Check `ffmpeg -version` and `ffprobe -version` in the same shell used for pytest. Set `PYTHONPATH`
to the absolute `Server/server` directory:

```powershell
$env:PYTHONPATH = (Resolve-Path server).Path
python -m pytest server/tests deploy/tests -q -rs `
  --basetemp="$PWD/build/test-temp" -o "cache_dir=$PWD/build/pytest-cache"
```

Use a dedicated disposable `--basetemp`: pytest can clear that directory. An **absolute**
`cache_dir` prevents pytest from interpreting a relative value beneath its repository root. Put
other test reports and temporary outputs under `build/` too. Create that directory before
configuring any custom OS temporary paths.

## Checklist identity and revisions

Run `test_question_identity.py`, `test_form_evolution.py` with the Qt projection,
`test_report_corrections.py`, `test_report_revisions.py` and `test_revision_comparison.py`.
Exercise historical and evidence-only rows, reused codes, archived signatures, restored forms,
duplicate media, PDF and ZIP completeness, denied access, stale revisions and retry after
lost acknowledgement. Use `test_maintenance_v7.py` to distinguish a replacement retry from a
separate upload and deletion. Check administrator closure after ownership transfer with
`test_admin_reports.py`. Repeat concurrency and restore cases with `test_postgres_corrections.py`
using the isolated PostgreSQL fixture. Run compatibility and release alignment tests for both
authentication modes, including rejection of 0.20.0 at login and on authenticated requests.
Verify the update notice on 0.21.0 and admission of 0.22.0. Use `test_report_naming.py` and
`test_interventions.py` to compare current downloads with a selected historical revision
after renaming a contract, editing a station or updating commercial coverage.

## What the suites cover

| Area | Examples |
| --- | --- |
| Reports and ownership | Revision conflicts, lost retries, owner changes, deletion, closed-history protection |
| Contract/catalogue | Assignments, trash/retention, import batches, shared station revisions, desktop administration and rollback |
| Checklist | Manual readings/assessments, optional notes, actual photograph requirements and connector expansion |
| Media/export | Image/video admission, duplicate evidence IDs, signatures, PDF text/layout signals and ZIP originals |
| Access/security | Authentication, compatibility interval, request limits, permissions and resource admission |
| Deployment tools | Payload boundaries, safe extraction, configuration preservation, target discovery, update/removal behavior |

`test_sessions.py` checks the fixed server expiry, continued compatibility with existing tokens
and console revocation. Its PostgreSQL case exercises a login in progress during bulk revocation.
`test_own_password.py` checks both account roles, validation, rate limits and session revocation.
Its simultaneous-change case runs with SQLite and with the optional PostgreSQL fixture.

`test_release_alignment.py` inspects the sibling App repository, or `LEM_APP_REPO` if set to another
client repository root. It explicitly skips that cross-repository check when the client is
unavailable. The API/video tests otherwise use Server-owned fixture files under
`server/tests/fixtures`.

Some tests need PowerShell 7 (`PWSH` can select it), Bash/Linux facilities, Docker-command mocks, or
an external Stations workbook. Inspect `-rs` skip reasons. A skipped test is not a passing
deployment or a demonstration that production data is compatible.

The ten `test_stations_import.py` cases require `STATIONS_TEST_WORKBOOK` pointing to the populated
51-record `Import_Sheet_V0-2_Example.xlsm` and `STATIONS_TEST_TEMPLATE` pointing to the blank
`Common/Import_Sheet.xlsm`. Use absolute paths. These tests only read the originals and alter
in-memory copies. Their skip reasons concern missing workbook paths, independently of FFmpeg.

The remote deployment mocks are POSIX executable scripts, including the fake `ssh` and `docker`.
Run those tests on Linux with Bash and PowerShell 7; they are skipped on Windows to prevent the OS
from opening a mock file through a file association. Uninstallation tests also require `fcntl`.

## Focused checks

```powershell
python -m pytest server/tests/test_general_notes.py `
  server/tests/test_rules_057.py `
  server/tests/test_safety_layout.py -q `
  --basetemp="$PWD/build/rules-test-temp" -o "cache_dir=$PWD/build/pytest-cache"
```

Run CLI tests against a disposable database before changing account/ownership logic. Run
media/export tests when touching inspection, evidence references or rendering. Do not use the
destructive update/reset/uninstall commands as a way to test documentation examples.

`test_video_evidence.py` checks video upload retries, deletion, photograph requirements, PDF
generation and exact original bytes in ZIP exports. `test_video_formats.py` generates ten real clips covering
HEVC, 3GP/H.263, H.264 with audio, UHD 4K, the 120-second limit, excessive duration/resolution,
unsupported VP9, multiple video streams and audio-only files. Run both with `-rs` to distinguish
missing executables from failures. The format tests need FFmpeg encoders `libx264`, `libx265`,
`libvpx-vp9`, `h263` and `aac`; use a build that includes all five.

`test_export_concurrency.py` overlaps four real PDF/ZIP requests for the same and different reports,
using owners, another assigned technician and an administrator. It checks PDF text, JSON identity,
original evidence digests, overload while catalogue/sync requests continue, authorization,
trash/restore/deletion, rendering failures and interrupted ZIP streams followed by retry.
These API tests use disposable SQLite databases; they do not measure production capacity or
exercise PostgreSQL row-lock behavior.

`test_evidence_downloads.py` checks original byte ranges, suffixes, stale validators, invalid ranges,
authentication and report association. Its deliberately blocked ASGI sender verifies that slow
downloads release the database pool while holding a download admission slot, and that overload
does not block catalogues. The ZIP concurrency suite also counts original-BLOB queries to prevent
duplicate database reads during PDF/archive generation.

## Generated output and evidence

`test_contract_trash.py` exercises the 30-day gate with existing administrator/technician sessions,
including report creation/update/closure, existence checks and ranged evidence reads. Restoration
must preserve report revisions, answers and original evidence. `test_compatibility.py` checks
server-side login/session admission and update notices; `test_release_alignment.py` checks the
client/server version declarations. Run `deploy/tests/test_client_policy_config.py` on Linux because
it also asserts POSIX permissions on the generated environment file.

Some older workflow tests can write a demonstration PDF into `examples/`. Check Git status after
testing and restore/review that generated sample before staging an unrelated change. Workstation
payloads created by `-PackageOnly` / `--package-only` belong under ignored `build/packages/`.

Keep command transcripts, HTML/JSON test reports, screenshots and detailed audits in an ignored
directory such as `build/test-reports/`. A maintained guide should state a test's purpose, entry point and
prerequisites; individual dated test runs are evidence, not new documentation versions.

For client/native integration, use the [App test guide](../../App/docs/testing.md). Shared
maintenance and documentation checks are in [Common](../../Common/docs/maintenance.md).

`test_report_styles.py` checks default/changed issuers, import preview/commit, closed
report preservation, technician rejection and conflicting administrator revisions.
It also models a pre-branding database snapshot closed by a technician and exported by an
administrator, repeatedly switching LEM/CSMTEC and checking both PDF and ZIP without changing
the report's content, evidence, owner or revision.
`test_postgres_branding.py` repeats these cases against real PostgreSQL/psycopg, including the first
style insertion, a new login and server restart. Set `LEM_TEST_POSTGRES_URL` to a disposable
`postgresql+psycopg` database named `lem_branding_test` on loopback; non-loopback hosts and other
database names are rejected. Each case creates a random schema and drops only that schema during
cleanup. Never use a production database. Without the variable, its five cases explicitly skip;
SQLite success alone does not verify PostgreSQL INSERT result handling.
PDF tests use the actual isolated Qt worker: install the full requirements and Linux
offscreen libraries described in [deployment](deployment.md). The App's
`test_pdf_parity.py` compares native and server output for both brands. Run it when
changing the shared layout, painting bridges, fonts or Qt runtime version.

`test_report_corrections.py` checks desktop/admin/editor gates, cloned signature links, lost-response
retries, competing corrections, invalid answers/dates, cancellation racing commit, original deletion
racing copy creation, rollback after source deletion, retention and purge. It also checks that
editing the first photograph preserves the order in the API, PDF and bundled JSON.
`test_download_devices.py`
uses a real loopback HTTP server with four clients receiving the same 16-MiB original; two close
their sockets early and resume with ranges. It verifies digests, one shared BLOB read, released
connections/handles and cache eviction/failure recovery. Timings from this test are local transport
measurements, not production network benchmarks.

`test_correction_downloads.py` uses real loopback HTTP clients with SQLite and the opt-in isolated
PostgreSQL schema. A technician owns the closed original and downloads its evidence while an
administrator reads, stages and commits a correction. It holds 1 or 8 response bodies, disconnects
some devices, retries the commit, checks replacement links/ownership and compares original bytes.
Eight clients waiting on one cold-cache loader must not block report metadata or staging.
Slow PDF/ZIP workers must hold no DB connection: branding writes and correction commit finish
before the renderer is released, and the already accepted export retains the original snapshot.
Injected disk/rendering failures verify cleanup and preservation of both reports. These tests
separate preparation from transfer; they do not diagnose congestion on a production network.

`test_correction_identity.py` verifies that closed-report identity edits update all memberships of
the physical charger, preserve other historical reports, survive stale imports and are rolled back
with failed replacement. A second administrator updates each of the three fields on a historical
report after the catalogue has changed. The tests also cover a database upgrade with pending copies,
catalogue writes before and after opening, staged/cancelled copies, legacy templates and idempotent
opening/commit retries. `test_postgres_corrections.py`
repeats these checks and replacement/cancellation races using the opt-in PostgreSQL fixture above.
It also holds the catalogue lock in one transaction and requests correction commit in another;
the charger must remain available until the correction acquires the catalogue lock. This checks
lock ordering deterministically, without relying on a deadlock timeout.
Without that variable, ordinary API tests use disposable SQLite databases.

`test_general_notes.py` verifies exact ZIP originals for all seven optional notes fields, even with
empty/null text. Corrected old EST.18 cases inspect the photograph decoded from the PDF and retain
photo/video bytes through two corrections, including historical-signature references.

`test_maintenance_evidence.py` tests the current MAN.16–20 with OK/NOK readings, missing/present photographs,
N/A observations, old v6 draft upgrades and closed-history preservation. Real FFmpeg-generated
videos are accepted as attachments but explicitly fail the mandatory-photograph check.

`test_password_reset.py` checks administrator/technician role gates, stale role listings,
password bounds, preserved account/assignment data, secret-free audit/results and revocation of
all old sessions. Concurrent resets must leave one complete password and no old sessions;
administrators trying to reset each other must both be rejected without deadlock.
`test_postgres_password_reset.py` repeats the role/session/concurrency cases using the disposable
loopback-only PostgreSQL fixture and `LEM_TEST_POSTGRES_URL` described above.

## Work-order routes and checklist v11

Exercise `test_work_routes.py` against SQLite and isolated PostgreSQL with synthetic sites and mocked travel responses. Include a leg just below 120 seconds and one exactly at 120 seconds, edits to IDs and locations, recorded visits, removal of a route and concurrent or repeated corrections. Exercise `test_trip_time_and_recovery.py` with blank/zero and selective settings, each inclusive boundary, an unavailable reading and overrides in both directions for a positive delay. Use `test_form_evolution.py` for the editable v11 projection and the historical closed payload. Check the first question on page two in local and server PDF exports.

## Checklist v8 and recovery deadlines

The preventive purge cases in `test_trip_time_and_recovery.py` cover restoration before the
30-day deadline, expiry, explicit purge, notifications and startup repair. Check that the closed
report and photograph for another contract at the same PCVE remain available.

Run `server/tests/test_trip_time_and_recovery.py` for v7 corrections, the two new millisecond readings, PDF and ZIP contents, and retention. Cases include the exact 48-hour and 14-day limits, preventive reimport, stale removal retries after recovery, a separately deleted job whose corrective coverage is removed, and simultaneous closure/deletion. Permanent commissioning expiry resolves a pending visit on SQLite and PostgreSQL. The PostgreSQL deadline case holds an intervention row lock while recovery waits. Run `test_form_evolution.py` with the App migration projection for cross-component parity.

`test_evidence_downloads.py` checks that a busy upload does not consume the second body, a closed
cache entry reloads a durable original, and a stalled response frees its download slot.
It also forces the temporary multipart file to exceed free space or quota. Check for HTTP 503
and a retry interval of 15 seconds, no new evidence row, a successful retry with identical bytes
and HTTP 400 for a malformed multipart request.
`test_video_formats.py` includes fast-start MP4 files missing samples referenced by the index.

## Checklist v7 regressions

Shared `maintenance-cases.json` covers trip endpoints and earth-resistance boundaries with exact
arithmetic. Exercise 6-digit integer mA grammar, legacy unit conversion/confirmation, untouched
suggestions versus custom notes, and closed-correction migration without losing photographs.
Server `test_maintenance_v7.py` also covers stale writers, incomplete correction rollback, repeated
commit, staged historical v6 upload and forged OK assessments.
Uploads before the next answers PUT must accept the already-projected current checkpoint;
invalid images and stale revisions must not persist a partial migration.
Versions 1–5 also cover safe correction migration, preservation of 8000-character values/notes,
historical signature evidence, required current-form completion and existing-copy GET/write parity.
Native measurement tests mirror boundary cases and verify local reload/closure behavior.
`test_form_evolution.py` adds GET/PUT parity, long merged observations through PDF/ZIP,
transactional reopening of rejected frozen uploads, and malformed/oversized-input rollback.
For its native projection comparisons, build App's `Lem-migration-projection` and set
`LEM_MIGRATION_BINARY` to the absolute executable path; missing native support is an explicit skip.
Keep the matching Qt runtime DLLs on PATH on Windows. The deterministic matrix includes current,
legacy, frozen, closed and unknown future versions, both normal and lost-ACK payloads, and future
connector rules. These checks complement rather than replace the multi-device integration suite.
UI changes require actual Android emulator
screenshots and touch exercises, including portrait, landscape and narrow layouts; offscreen tests
alone do not satisfy the user's instruction. Keep per-run evidence in ongoing_work.

Run `test_contract_excel.py` with SQLite and PostgreSQL for concurrent edits between preview
and confirmation, corrective creation retries, removal after expiry, recovery and legacy
power values. Include `test_connector_checklist.py`, `test_station_catalogue.py` and
`test_pdf_presentation.py` for repeated connector counts, partial workbooks, ambiguous
operator headers and kVA in historical reports and exports.

The `test_contract_notes.py` suite covers membership-scoped Excel instructions, old sheets,
standalone catalogue imports, assigned readers, Android administrator writes, concurrent edits,
lost acknowledgements and detachment. It uses generated workbooks and disposable SQLite data.

`server/tests/test_work_orders.py` checks planning and completion, registration of impediments, mobile receipts and Lisbon civil-time boundaries, independent station operator and customer, scoped grants and competing administrators. With the disposable PostgreSQL fixture configured the same lifecycle and competing-plan tests also exercise real database locks.

The work-order suite exercises simultaneous draft claims, cancellation retries, removal of scoped grants and reusing released IDs in another order on SQLite and PostgreSQL. It crosses the Lisbon daylight-saving change to check the exact 24-hour cutoff, concurrent cleanup, repeat creation requests, monthly codes and recovery of a draft with its attachment.

`server/tests/test_interventions.py` exercises dated XLSX coverage, contract selection, individual and
work-order grants, mixed orders with all three visit types, export identity and concurrent report
creation. It also covers a commissioning draft that predates a future order and can be carried into
a replacement order after cancellation. Run with the disposable PostgreSQL fixture as well as SQLite.

`server/tests/test_field_handoffs.py` closes corrective and commissioning return visits while
preserving the previous draft and photograph. It also checks owner eligibility for the exact
visit, successful same-crew transfers and concurrent individual handoffs on both databases.
After a customer edit, the next visit and the catalogue must show the new name while
the previous visit and its saved report retain the original one.

## Report, visit and import integrity

Run `server/tests/test_visit_sync_integrity.py` on SQLite and on a disposable PostgreSQL database using the documented `LEM_TEST_POSTGRES_URL` fixture. The pair of backends covers competing report acknowledgements, closure during photo inspection, different crews revisiting a charger, partial order completion, catalogue lock ordering, UTF-8 payload limits, clock offsets, detached export history and import receipts. The tests establish transaction ordering with synchronization events.

`server/tests/test_admin_cli.py` exercises PCVE creation and editing with mixed Portuguese and English details. On Windows, run `python -X utf8=0 -m pytest server/tests/test_admin_cli.py` in a cp1252 locale to verify the console reads the shared checklist as UTF-8.
