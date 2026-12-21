# Server architecture and API

The composition root is [create_app()](../server/app/main.py). It creates the database/session
factory, loads the shared template, registers request limits and compatibility policy, bootstraps an
empty installation when requested, and installs authenticated routes. Development can use SQLite;
deployment uses PostgreSQL.

## Closed report revisions

Resolve `rid` through the current closed report and its access checks. All routes below require
administrator access. Comparison and restoration additionally require a Windows or Linux
client. Listing, reading and exporting revisions check the administrator role and current
report access. The app exposes history controls on desktop only.
The history sequence follows the series across correction UUIDs.
It is distinct from the current sync `revision` used for optimistic concurrency.

| Method under `/api/reports/{rid}/revisions` | Result |
| --- | --- |
| GET collection | List revisions, including the baseline for an older closed report |
| GET `/{number}` | Read the saved closed document |
| GET `/{number}/pdf` or `/{number}/bundle` | Render a PDF or ZIP from the selected snapshot |
| GET `/{before}/compare/{after}` | Compare two distinct positive sequence numbers from the same series |
| POST `/{number}/restore` | Supply `base_revision` for the live report and append a restore with `restored_from` |

Comparison returns `before`, `after`, current `revision` and `changes`. Each change identifies the
category, field, change type, code, label and both values. Compare saved forms by permanent key
after known legacy remaps. Distinguish retirement from removal. Match duplicate attachments by
count and metadata per checkpoint, then by digest for renames and filename within type for
replacements. A changed name and digest produce removal and addition. No binary reads are needed.
When comparing v6 with later forms, compare photos from merged questions at their migrated
destination. Keep the retired answers separate. Within v6, moving a photo between the two
original questions still counts as a change.

The first closure, accepted replacements and actual date changes save immutable snapshots.
Older closed reports gain their baseline on the first accepted change. A restore locks the
current record, checks access, revision, originals and attachment UUIDs, and excludes open
corrections. Current fields, attachment references, audit event and revision are committed
together. The same actor can recover a lost restore response while that restore remains the
latest revision, even if a working copy has since opened. The copy still blocks new writes.
A failed or stale write leaves the current document intact.

After successive corrections, the charger catalogue maps each superseded UUID directly to the
visible current report in `report_replacements`. GET on an old UUID returns HTTP 410 with that
same replacement. After permanent deletion, no replacement is advertised.

Each series shares original bytes by SHA-256 after checking equality. Photo IDs and metadata
remain separate. Existing inline data can be promoted transactionally. Permanent deletion of
the report or final contract purge removes the series and its media. Answers and ZIP paths use
permanent keys, while displays and PDF captions use saved codes. Editable drafts project known
migrations before persistence. Closed originals and restored versions retain the saved form.

The server retains the original v6 `retired_answers` when a draft update or correction omits
this field. Trying to edit the saved entries returns HTTP 422. Historical evidence is read-only
even before the first write persists the projected form of a pre-v6 correction.

An identical correction commit or photo replacement can recover its acknowledgement while
the resulting revision is still current. For a replacement, the server also verifies the original
photo UUID and base revision against the receipt stored with the uploaded photo. A different
operation, a missing receipt or a later revision returns HTTP 409. Refresh the report and
reconcile any pending edits before retrying.

For drafts, `GET /api/reports/{rid}?include_stored_payload=true` also returns
`last_revision_replaced_photo`. A true value means a photo replacement accounts for the
latest revision. A device retrying a deletion must treat that revision as a conflict even
when the old photo has disappeared and all answers match. The regular report response and
exports omit the flag and the private receipt.

Report GET and `/exists` recheck the revision after loading the photo list. A concurrent
replacement triggers one fresh read with access checks. A second revision change returns
HTTP 503 with `Retry-After: 1`. Retry the read before deciding whether to resend an edit.

A new PNG upload with a missing or damaged end chunk or a JPEG missing its main image
end marker returns HTTP 422 before the server assigns its photo ID. An embedded JPEG
preview cannot satisfy this check. Progressive scans and trailing camera metadata are
supported. The complete file can reuse the ID. Identical retries of previously accepted
evidence remain valid.

DELETE on an old report ID returns HTTP 410 and the current `replacement_id` while a
corrected successor exists. Review the current record before requesting permanent deletion.
After permanent deletion a repeated DELETE still acknowledges removal.

## Source ownership

| Module | Responsibility |
| --- | --- |
| [main.py](../server/app/main.py) | HTTP inputs, access checks, report transactions, media routes and exports |
| [models.py](../server/app/models.py) | Tables, SQLite/PostgreSQL session creation and explicit station/index upgrades |
| [security.py](../server/app/security.py), [compatibility.py](../server/app/compatibility.py) | Credential/token primitives, login buckets and admitted client-version interval |
| [checklist.py](../server/app/checklist.py), [measurements.py](../server/app/measurements.py), [report_extras.py](../server/app/report_extras.py) | Connector expansion, editable-v6 corrections, reading and signature/copy validation |
| [stations.py](../server/app/stations.py) | Shared physical station identity, immutable PCVE IDs, verified fields and closure checks |
| [importer.py](../server/app/importer.py), [import_profiles.py](../server/app/import_profiles.py) | Bounded Excel parsing, mapping and built-in Stations layout |
| [images.py](../server/app/images.py), [media.py](../server/app/media.py) | Actual image/video inspection rather than trusting filename/MIME |
| [pdf_report.py](../server/app/pdf_report.py), [exports.py](../server/app/exports.py) | Snapshot-based PDF rendering and bounded PDF/JSON/media ZIP output |
| [contract_trash.py](../server/app/contract_trash.py) | Contract retention and permanent cleanup |
| [admin_cli.py](../server/app/admin_cli.py) | Local administrator commands and interactive console |

## Persistent model

A `Station` is the physical charger identity shared across contracts. A `Charger` is that station's
membership in one contract. `Assignment` grants technician access to a contract. `Report` stores the
intervention owner, revision, dates, payload, checklist and charger/contract snapshot. `Photo`
stores evidence bytes and metadata; despite its name, it includes supported videos.

`SessionToken` stores a token digest/expiry. `OwnershipTransfer` and `Audit` retain administrative
history. `DeletedReport` is a tombstone, allowing an old client cache to distinguish permanent
deletion from a report that never existed. `ContractTrash` retains a contract and its dependent data
until restoration or purge. `ImportBatch` makes import retry identity explicit; `ImportProfile`
stores reusable company mapping.

`database()` creates missing tables and performs the explicit station/index upgrades in this source.
It is not a general column-migration framework. Preserve data and configuration when updating; do
not use a reset to bypass an unexplained schema error.

## Authentication and permissions

Native application requests, apart from health and compatibility discovery, require `X-Lem-Client-Version`; most also
require `Authorization: Bearer <token>`. Client versions outside the configured **minimum-to-latest
inclusive interval**, including missing/malformed/newer versions, receive 426. A token alone does
not establish protocol compatibility.

Entra sessions last eight hours. Legacy password logins issue a bearer token valid for 365 days. The server
checks its expiry on every authenticated request and returns 401 for expired or revoked tokens.
Existing tokens retain their original expiry. The [administration console](administration.md)
can revoke one account's sessions or all sessions, including sessions saved by client apps.

For an explicit account switch, the native Entra client posts the selected LEM email to
`/api/entra/account-selection`. The response contains a one-use `selection` reference valid
for five minutes. The native SAML login consumes that reference, asks Microsoft to reauthenticate
and supplies the email as a sign-in hint. The callback checks the email of the bound LEM account
before issuing the native code. A different authenticated account receives HTTP 403. Omitting
`selection` keeps the usual SSO flow and remains compatible with earlier clients.

An Android native login can also request `android_return=true` on `/auth/saml/login`, with or without an account selection. After validating the SAML response, the server shows **Regressar à LEM**. Its link carries the state and one-use code to the registered Android app, which checks the state and exchanges the code with its PKCE verifier. Native clients that omit the option retain the loopback redirect.

Administrators manage contracts, assignments and ownership. Technicians operate within assigned
contracts and edit their own drafts. A technician cannot delete another owner's work or a closed
report. Administrators have wider deletion/ownership actions, but database revision and context
checks still apply. Console-only system/deleted identities are not login accounts.

The dependency/transaction layer rechecks ownership and revision when committing, not only when
initially reading a report. Read/download paths also enforce contract access. See
[security](../../Common/docs/security.md) for implementation limits and deployment boundaries.

## Endpoint map

`{cid}`, `{rid}`, `{pid}` and `{user_id}` represent IDs, not literal path segments. Read the typed
inputs in `main.py` for exact field validation. Interactive `/docs`, `/redoc` and `/openapi.json`
are enabled only when `LEM_API_DOCS=1`.

| Methods and paths | Purpose |
| --- | --- |
| GET `/api/health`, `/api/client-compatibility` | Public service/version-policy checks |
| POST `/api/login`, `/api/logout` | Legacy password login and native session logout |
| GET `/auth/saml/metadata`, `/auth/saml/login`; POST `/auth/saml/acs` | Entra metadata, application-initiated sign-in and signed response handling |
| POST `/api/entra/account-selection` | Accept a native client's chosen email and issue a one-use reference for SAML sign-in |
| POST `/api/entra/exchange`, `/api/entra/technicians` | Native PKCE exchange and administrator-only technician provisioning |
| GET `/api/template` | Initial shared checklist |
| GET/POST `/api/users` | Administrator account listing and legacy account creation |
| PUT `/api/account/password` | Legacy technician or administrator changes their own password with `current_password`, `new_password` and `confirmation`. Keeps the calling session and revokes the account’s other sessions. |
| PUT `/api/users/{user_id}/password` | Legacy administrator resets a technician's password and revokes all their sessions |
| GET/POST `/api/contracts` | Visible contracts / administrator creation |
| PUT `/api/contracts/{cid}/details` | Administrator edits preventive `company`, `year`, `semester` and `kind` with the original values in `previous`. Returns the same ID and the generated name. |
| PUT `/api/corrective-contracts/{cid}/details` | Administrator edits commercial `company`, short `name`, `start` and `end`. Send the original four fields in `previous`, including the full stored name. |
| PUT `/api/interventions/{iid}` | Create a request for a visible station. A technician creating a personal corrective must send `"contract_id": null` and leave technician and notes unset. Omission requests automatic coverage, which requires an administrator. |
| PUT `/api/contracts/{cid}/presentation` | Administrator issuer/client-logo update with `base_revision` |
| GET `/api/contracts/{cid}/presentation` | Current authorized contract presentation before online export |
| PUT `/api/contracts/{cid}/users/{user_id}` | Assign access |
| GET `/api/admin/deleted-contracts`; POST `/api/contracts/{cid}/trash`, `/restore` | Contract trash workflow |
| GET `/api/contracts/{cid}/chargers` | Contract memberships with the current central station details and report summaries |
| GET `/api/contracts/{cid}/removed-chargers`; POST `/api/contracts/{cid}/chargers/{charger_id}/restore` | Administrator lists recoverable preventive IDs and their `purge_after`, then restores the association and its reports. Reimport within 14 days has the same effect. |
| GET `/api/corrective-contracts/{cid}/members`; DELETE `/api/corrective-contracts/{cid}/members/{sid}`; POST `/api/corrective-contracts/{cid}/members/{sid}/restore` | Administrator lists active and recoverable station IDs, removes coverage for 14 days or restores it together with the interventions removed by that operation. |
| POST `/api/interventions/{cid}/trash`; POST `/api/contracts/{cid}/restore` | Administrator deletes a pending intervention with `{"confirmation":"APAGAR"}` or restores it within 48 hours. GET `/api/admin/deleted-contracts` identifies recoverable requests by `kind` and `purge_after`. A closed report blocks this deletion (409). |
| GET / PUT `/api/contracts/{cid}/chargers/{charger_id}/notes` | Read current membership notes, or save them as an administrator using `notes` and `base_revision`. Android and desktop use the same permissions. |
| GET `/api/stations` | One record per PCVE across all active assigned contracts for technicians, or the entire catalogue for administrators |
| GET `/api/stations/{sid}/reports` | Readable report summaries for a visible PCVE, including reports granted through individual work-order visits. IDs currently held for 14-day recovery are excluded. Trash and correction visibility follow report access rules. |
| DELETE `/api/contracts/{cid}/chargers/{charger_id}` | Administrator removes the preventive ID for 14 days. Repeating removal preserves the deadline. During this period its reports are hidden |
| POST `/api/stations/import`; PATCH `/api/stations/{sid}` | Desktop administrator Excel preview and atomic import, or revision-checked edit |
| GET `/api/companies/{company}/import-profile` | Saved mapping for administrators. Percent-encode the company name, including any slash as `%2F`. |
| POST `/api/imports/analyse`, `/api/contracts/{cid}/import` | Excel analysis, preview and atomic import |
| GET `/api/reports/{rid}/exists`, `/api/reports/{rid}` | Creation retry probe / full report |
| PUT `/api/reports/{rid}` | Revision-checked create/update/close |
| GET `/api/reports/{rid}/owners`; POST `/api/reports/{rid}/owner` | Ownership candidates and transfer |
| DELETE `/api/reports/{rid}` | Permanent deletion with revision and draft evidence preconditions |
| POST `/api/reports/{rid}/corrections` | Desktop administrator begins an independent working copy (`id`, `base_revision`) |
| POST `/api/reports/{rid}/correction/commit` | Validate and atomically replace the closed source using a full ReportInput |
| PUT/GET/DELETE `/api/reports/{rid}/photos/{pid}` | Evidence bytes and removals |
| GET `/api/reports/{rid}/pdf`, `/api/reports/{rid}/bundle` | Export an eligible closed report |

Deleting a photo from a draft removes any current or historical signature reference to its ID in
that same report revision. For a correction draft, the change applies to the editable copy.
The original closed report keeps its signed image.

## Contract edits

Read the current contract before editing it. The server compares the original fields under
the catalogue lock. A retry that already matches the saved state succeeds without a second
edit. A competing edit or duplicate name returns 409. Refresh before resolving a conflict.
An edit preserves the contract ID, assignments, PCVE memberships and stored report snapshots.
Use membership operations separately. For a removal, send the listed `membership_revision`
as a query parameter. Recovery advances this revision so a delayed removal returns 409.

### Contract workbooks

Administrators can download the active memberships with `GET /api/contracts/{cid}/ids.xlsx`
or `GET /api/corrective-contracts/{cid}/ids.xlsx`. Both return an importable Stations sheet
with literal identifiers. Preventive workbooks also include membership notes. Incomplete
historical records can use the flexible ID header.

Workbook analysis includes all columns in the first row and in the recommended header, up
to the workbook limit of 256 columns. Other sample rows show up to 60 columns. Use the
header or the recommended mapping to include later fields when reimporting an edited export.

Use `POST /api/contracts/{cid}/import` or `POST /api/corrective-contracts/{cid}/import`
with multipart `file` and JSON-encoded `mapping`. A nonblank `mapping.current_operator`
overrides the operator on all imported rows. Preview first, then send `commit=true`
and reuse the returned `operation_id` for retries of that same import. Creating a corrective
contract via PUT takes the optional `current_operator` as a separate form field.
Reimport updates shared station details by ID and preserves existing reports, omitted IDs
and verified identification fields. Corrective coverage requires existing stations.

Corrective creation stores the digest of the contract fields and parsed rows, including
the effective operator, in `corrective_creation_receipts`. A conflicting PUT with the same
ID returns HTTP 409. For contracts created before receipts, only an unchanged contract
and ID list with no station edits can be replayed. A removed member must be restored
before import. Expiry advances the membership revision so an old removal cannot detach
the newly imported member.

## Station catalogue

A station is keyed by its unique spreadsheet ID. Contract membership retains its own UUID for
reports and permissions. The station list returns the physical UUID, external ID, details and
`updated` revision. Contract rows expose that revision as `station_updated`. The station PATCH
accepts `base_updated` and a map of changed fields. The server returns 409 when a conflicting edit
has advanced the revision.

Station and contract imports run the same Excel parser and merge into the same station records.
Both `power` and `power_limit` use kVA. Older kW headers and suffixes are accepted as
mislabelled kVA values. Startup migration `station-power-kva-v1` updates affected stations
and their revisions once. Historical report responses and new exports use corrected units
while the stored report snapshots and original Excel source cells remain intact.
Older partial imports can also contain additional power columns in Portuguese or English.
These stay separate from the official fields. When the corrected label is already in use,
the server and offline client append a number such as ` · 2` to preserve both values.
The parser extracts **Notas** before constructing station details and raw source fields. Contract
import stores it in `contract_charger_notes`, keyed by the membership UUID. Contract listings
return `contract_notes` and `notes_revision`. A missing note has revision zero. A changed text,
including clearing a note, advances its revision. An identical retry succeeds and a stale edit
of different text returns 409. Existing reports can read notes after detachment. Editing resumes
when the ID is added back to the contract. Permanent contract deletion cascades to its notes.

Station imports can create records before assignment to a contract. Contract imports also create
membership links. Preview is read-only. Previously verified identity fields survive workbook
imports and can be changed explicitly through the station editor. Closing a report can update the
station details while preserving the snapshots of earlier reports.

## Report write lifecycle

A report PUT includes `checklist_version`, `charger_id`, `base_revision`, `status` and `payload`.
On first upload the app sends `station_identity_at_start` with the manufacturer, model and serial
from the device's opening snapshot. This reference stays frozen over retries. Closure changes the
shared station only for a technician correction that passes the concurrent-value check.
For older clients the server treats identity answers already present on first upload as observations.
Later edits are compared with those values. Connector metadata may also be supplied for new work.
Report responses include the physical `station_id` even when the historical snapshot predates the catalogue.
A new report begins at base revision zero.
Existing reports must match their saved checklist version, charger and known revision.

Only the owner can edit answers and evidence or close a report through the ordinary PUT.
Administrators have two separate POST actions, both requiring a positive `base_revision`.

- `/api/reports/{rid}/admin-close` accepts only that revision. It validates the stored draft,
  uses the server clock and resolves the linked visit in the closure transaction.
- `/api/reports/{rid}/times` requires offset-aware ISO 8601 `started` and `finished` values
  on a closed report. The API updates the row and payload in UTC, preserving the snapshot,
  visit and attachments. A stale revision or active correction returns 409. An unchanged
  pair returns the current report without creating another revision.

Both actions preserve the technician and report ID. The audit entry identifies the actor,
owner and revision. Time edits record both pairs of instants in `audit.details`.

Report writes lock the row before validating closure, serializing against
evidence changes and ownership transfers. Catalogue summaries include the report revision so
clients can distinguish server changes from stale cached drafts.

Draft writes accept incomplete answers while still validating shapes, identifiers and provided
signature/copy metadata. Closure additionally checks required values, separate assessments,
observations, actual photographs and referenced signature evidence. Blank optional notes entries are
allowed. [The report contract](../../Common/docs/report-contract.md) defines the current rules.

New reports use the current template. Existing editable v6 reports receive the targeted v6
corrections; closed reports retain their saved template. This is a deliberate exception to treating
every draft template as permanently frozen.

Evidence uploads include `checkpoint` and `base_revision`. Retrying an existing evidence ID
succeeds only for matching report/checkpoint/digest data; changed bytes under the same ID are
rejected. Photo DELETE requires a matching `base_revision` even if the evidence is already absent.
A matching-base no-op returns the same revision. A real removal advances it exactly once. A stale
request returns HTTP 409. After a lost response, clients can read the full report to verify the
expected next revision, unchanged payload and absent evidence before continuing. Repeating the
DELETE at the verified revision is a no-op. Evidence is accepted before the final closure request,
so a closed local report is normally sent as draft → evidence → closed.

## Export and background work

PDF/ZIP rendering uses saved answers and current presentation. For a current report, refresh the
contract and station fields on an export copy. Preserve the intervention reference, use current
linked coverage where applicable and keep explicit revisions historical. Current exports may
pair consecutive photos of the same question. Attachment bytes remain unchanged.

GET `/api/reports/{rid}` and GET `/api/contracts/{cid}/presentation` accept
`include_identity=true` to include `export_identity`. A presentation request may supply
`charger_id` for a pending local closure. The server checks its scope before returning station
details. Default responses and stored reports keep their original shape.
`presentation` contains `issuer` (`Lem`/`CSMTEC`), `client_logos` (0–2 artwork entries),
and its own `revision`; it appears in contract and full-report responses. Settings writes require
administrator access and the contract write lock. Stale `base_revision` returns 409. Exports hold
the contract read lock on PostgreSQL only while staging their snapshot. Atomic revision updates and a single joined
presentation read also prevent lost edits or mixed issuer/client logos on SQLite.
Required files must exist;
missing evidence is reported rather than silently omitted. Both exports stage their metadata
and required originals under the source locks, then release the DB session before rendering
the PDF or assembling the ZIP. The PDF is returned as bytes and the ZIP streams from a spool.
The PDF renders staged photographs and lists videos from their metadata. A ZIP stages
each original once, reuses the staged photographs for its PDF and includes the original videos.
An accepted export can therefore finish with its original content/presentation even if an
administrator commits a correction or changes branding during rendering. A detached export never
reopens the database to recover a missing temporary file: it fails and the user can retry.
Staging/rendering failures clean up temporary files and leave the source/correction records intact.
Already-compressed media and PDF entries are stored without ZIP recompression. Export/image/download
admission slots fail fast with 503 instead of holding database connections while waiting.
Evidence upload admission runs before multipart body consumption. Busy uploads and exhaustion
of temporary space or quota while parsing an evidence PUT return HTTP 503 with `Retry-After: 15`.
Retry with the same evidence ID and bytes. A malformed multipart body still returns HTTP 400.
The server checks for the closing multipart delimiter across incoming chunks. If the
stream ends before the delimiter, it rejects the upload even if the file part arrived
in full. This keeps a trailing, incomplete `replaces_id` from turning a replacement
into an addition.
The admitted slot also bounds temporary multipart storage. Video acceptance
checks complete MP4/3GP boxes and reads referenced packets using the bounded FFprobe process.

Original evidence GET supports single byte ranges (206), SHA-256 ETags and `If-Range`; an invalid
range returns 416 with the representation length. Access and report/photo association are checked
before serving any bytes. A private temporary disk cache shares immutable originals between devices
and range requests, with one loader per original and two database BLOB loads at most in parallel.
The database closes before cache waits or sending. Responses track independent byte positions and read
256-KiB blocks. Disconnects and writes stalled for 30 seconds release the lease and admission slot.
The idle cache budget is 512 MiB and 2048 files, with ten-minute expiry checked on access. Private
temporary files are released by the operating system if the worker exits. Download overload returns
503 with `Retry-After: 2`. The client staggers retries for busy original downloads.

`report_corrections` records source revision, editor, original owner, cloned photo mapping, opening
station identity and commit fingerprint. Editing copies require admin plus
`X-Lem-Client-Platform: windows|linux`, and only their editor can access them. This header implements
a supported-platform policy, not hardware attestation.
Catalogue projections hide working copies from other users/platforms. Normal report PUT/photo gates
also apply to correction drafts; only the commit endpoint can replace the source. Ordinary report
ownership rules remain unchanged. Deletion with `correction_only=true` cannot remove a final report.
The server console can cancel an orphaned working copy but cannot transfer it or delete its source
while it is active. See the [shared correction contract](../../Common/docs/report-contract.md).

Committing changed EST.02/03/04 answers updates the physical station and replacement snapshot
atomically. The private `identity_baseline` column captures the current model, manufacturer and
serial when the correction opens. A conflicting edit after that point returns 409 with reason
`station_identity_conflict` and preserves the original, correction and catalogue. The nullable
column is added during database startup. For an existing open copy, the server can use live
identity as its baseline when the catalogue write is older than the copy. Otherwise it checks
against the historical identity to protect newer data.
Committed correction responses include live `station_update` data on POST and GET for client cache
refresh and lost-response recovery. Retrying the same commit never reapplies its station edits.
Correction commit takes the station-catalogue lock before charger/report locks, matching ordinary
closure/import. Reversing that order creates a PostgreSQL deadlock when both operations overlap.
Every cloned signature reference, including `legacy_signatures` on a repeated correction, follows
the new evidence IDs; it must not refer to the source deleted after a successful replacement.

Report responses and catalogue summaries expose a public `identifier` in the format
`ID_Contrato`, derived from the charger and contract snapshot. Catalogue summaries supply
start and finish separately. PDF and ZIP download headers use the export identifier with UTF-8
filename support. The archive contains the equally named PDF and JSON and groups original
media by checkpoint. Media filenames share the identifier and add the evidence UUID.
The photo list and exports use creation time followed by evidence ID. A rotation or crop
submitted with `replaces_id` inherits the original creation time. The audit records the
replacement when it occurs.
UUIDs address reports and evidence in the API and storage.
[Naming rules](../../Common/docs/report-contract.md#public-report-identifiers-and-export-names)

The lifespan task checks expired contract trash and removed IDs roughly every minute. The 48-hour and 14-day limits use UTC and exclude the exact deadline. Corrective coverage restore and expiry take the same intervention locks and check the deadline after acquiring them. Permanently purging a pending intervention resolves its work-order visit in the same transaction. A job already deleted separately is not restored with its coverage. Restore coverage before separately restoring the job. Export/media limits and retry
semantics are documented in [security](../../Common/docs/security.md); operator procedures are in
[administration](administration.md).

The preventive charger and active corrective member listings include `membership_revision`.
Send the observed value as a query parameter on membership DELETE, including on retries. A retry
at the same revision preserves the deadline. Recovery or reattachment advances the revision and
an older DELETE receives 409. Missing revisions are treated as zero for original memberships.

### Work-order routes and recorded visits

Administrators maintain reusable places through `GET /api/route-places` and `PUT /api/route-places/{pid}`. Each change creates a location revision. The order write can include a route, its forecast receipt and the current order revision. `POST /api/work-orders/{id}/route/preview` calculates times before saving. `GET /api/work-orders/{id}/route` returns the plan, estimates, recorded steps, changes since review and any conflict. A successful administrator review acknowledges the matching revision, signature and receipt through `PUT .../route/review`. Stale writes return 409.

Route items include `kind`, `reference` and `contract` alongside the target, external ID and state. These fields let the client distinguish interventions at the same PCVE. Historical items can have no intervention reference.

When a technician visits stops out of order, the forecast starts the remaining journey from the most recent field record. It keeps the pending stops in their planned order and returns the rows in the order shown to the dispatcher. Editing a place triggers review while a pending stop still uses it.

The forecast uses Europe/Lisbon wall times and defaults to 120 minutes per intervention. Its `traffic_provider` field is `tomtom` when the server requests a travel estimate and empty when all legs can be calculated locally. A queried trip under 120 seconds counts as zero and retains its provider. TomTom forecasts include attribution. The last arrival must precede the order deadline. A changed order or place can flag future steps for review. Completed steps retain their original location revision.

Assigned technicians record arrivals and departures through `PUT .../route/event`. Intervention completion and final arrival are separate events. Administrators use `PUT .../route/correction` to adjust, annul or reinstate a recorded event. Each correction stores its reason, original event, actor and time. Request IDs support safe retries. `DELETE .../route` removes the plan and preserves the order, ID sequence and recorded history.

### Checklist v11 migration and compatibility

App/API 0.22.0 enforce a minimum client of 0.20.1 on login and authenticated requests in both modes.
Editable drafts and administrator corrections upgrade to v11. The migration archives EST.06 and
CARG.05 for preventive and corrective work and retains both for commissioning. Closed reports and in-flight acknowledgements retain their historical form semantics. MAN.13 and MAN.20 use MAN.11. MAN.14 enforces 0–300 ms for blank or zero and 130–500 ms for Seletivo. For a positive custom limit, a measured time above it suggests NOK. An operator override is valid for the same configured and measured values. See the [report contract](../../Common/docs/report-contract.md).
Sync can request `include_stored_payload=true` on a report GET. If the visible form has been
projected, `stored_payload` provides the original answer snapshot for a lost evidence acknowledgement.
Independent photo uploads also persist that migration before validating the projected checkpoint.
Invalid media and stale revisions leave the saved legacy report and originals intact.
Pre-v6 correction copies use the current form with an optional `ANT` section preserving old
answers, observations and evidence. Reused IDs are never treated as current station-identity
fields. Their historical signatures remain evidence; current questions require a new signature.
GET projects an already-open old correction identically to its transactional write migration.
`frozen_history: true` permits completing the staged upload of a previously closed offline v6 or v7 report;
the temporary `template.frozen_upload` state disables editing until its original closure completes.

## Work orders

Administrators can combine preventive memberships, corrective jobs and commissioning jobs in one
ordered list. `GET /api/work-order-candidates` returns targets without a closed report or a pending
order item. `PUT /api/work-orders/{uuid}` takes the same client-generated id, revision, ISO start/due
dates, technician UUIDs and ordered target UUIDs. Each intervention target addresses its own visit,
so one PCVE may have several independently actionable rows. Corrective and commissioning items carry
their public reference in the candidate and order responses. On commissioning rows, `contract` is
null and `contract_id` identifies the internal report scope. Empty orders and repeated targets are
rejected. The code uses the original start month and a serialized monthly counter. A resolved item
retains its result, actor and time.

### Corrective coverage and station interventions

`PUT /api/corrective-contracts/{uuid}` accepts multipart fields `company`, `name`, `start`, `end` and an XLSX `file`. The server reads existing external PCVE IDs from column A of the first worksheet, starting at row 1. It validates all rows before committing coverage. The contract's public name uses its start year, customer and name separated by underscores. The interval may begin on or after 1 January of the current Lisbon year and end up to two calendar years later. Both dates are inclusive. For a leap-day start the anniversary falls on 28 February in a non-leap year.

`GET /api/corrective-contracts?station_id={uuid}` lists the administrator's eligible choices for today, latest start first, then name. `PUT /api/interventions/{uuid}` takes a station UUID, a `kind` of `corrective` or `commissioning`, and optional `technician` and `notes`. For a corrective, omitting `contract_id` applies the first eligible contract. Explicit null creates sporadic work. A supplied contract must cover this station today. Commissioning requires an empty contract choice. Technicians can commission their own visible stations. Administrators can create either type and share a job via `PUT /api/interventions/{uuid}/share`, with the previous and desired technician UUIDs or null. Creation retries use the original request UUID.

The report service represents each intervention by a single-member access scope. Its scope and report target share the intervention UUID. Clients include `X-Lem-Work-Orders: 1` on `GET /api/contracts` to receive intervention scopes. Each such row has an `intervention` object and appears in the intervention menus. The default catalogue lists ordinary contracts. The optional commercial contract is stored independently. Existing membership notes, scoped work-order grants, evidence, closure and corrections apply to the intervention's report. The database catalogue lock serializes creation, planning and the first report claim. For both types, the order grants the assigned crew access to the visit. New reports and closure must wait until the order starts, including closure of an existing directly shared draft.

For corrective work, the intervention catalogue and new visits use the customer
and name from the current commercial contract. Existing visits and saved report
snapshots retain the customer recorded when they were created.

The early-write response is HTTP 409 with `reason = "work_order_not_started"` and the existing Portuguese message in `detail`. The client can recheck this condition using the same report UUID. A resolved visit's draft remains bound to that visit. The active-report guard and intervention catalogue consider the current draft or closed report for the job.

When an individually assigned technician owns the current draft, the administrator's intervention catalogue includes `handoff` with `report_id` and `base_revision`. Send it with `previous` and the new `technician` to `PUT /api/interventions/{uuid}/share`. An accepted handoff changes the owner and individual grant in one transaction, advances the report revision, and records the ownership change. A stale request preserves both the assignment and the draft.

`GET /api/work-orders` lists all orders for administrators and assigned orders for technicians. The header `X-Lem-Work-Orders: 1` includes limited contracts in the ordinary catalogue. The server enforces each membership and Lisbon start date on report creation and updates. An independent whole-contract grant remains effective. Overdue items remain actionable. Closing a report resolves its pending membership in the same transaction. Invalidating via `PUT /api/work-orders/{id}/items/{item}/invalid` requires an assigned technician, revision and observation. It leaves the contract eligible for a future visit.

`GET /api/work-orders?include_cancelled=true` returns a cancelled order, its cancellation time, actor and original item sequence for 24 elapsed hours after cancellation. An administrator can `PUT /api/work-orders/{id}/cancel` with the current revision before the Lisbon start day. This releases pending memberships and reminders. Repeating a successful cancellation during those 24 hours returns the same time and revision.

At the UTC deadline the order disappears from the API. The background cleanup runs on startup and every minute, deleting the order, items, assignments and notifications. It retains the allocated UUID and code to prevent request replays and number reuse. Reports and attachments survive. A draft bound to a deleted visit retains its original work item UUID and is returned with `work_item_expired: true` for read-only recovery.

Limited contracts include `order_targets` so clients can retain authorised offline rows when another contract refreshes. Planning reserves one ordinary draft per pending membership. Draft summaries expose owner, report revision and attachment count. At resolution, any other existing drafts are recorded for read-only recovery by their still-assigned owners. A removed closed report retains its identifier and completion record with `report_removed` set.

During 14-day preventive recovery the catalogue excludes the ID and its server-side reports, including from work orders, station history and export. Restoring the ID reopens normal access. Legacy detachments without a recovery deadline keep the previous draft visibility.
An exact report grant remains valid for an advertised resolved report after the pending visit's scope
leaves the contract catalogue. A closed report GET returns the current versioned `station_update`
alongside the immutable report snapshot so a lost closure response can be reconciled safely.

Draft deletion compares `base_revision` and the evidence list under the report lock shared with
uploads. Send `evidence_digest` as the SHA-256 of the UTF-8 lines `<photo-id> <digest>\n`,
sorted by photo ID. The API returns 409 on a mismatch or a missing digest for a draft with evidence.
An empty list hashes to the SHA-256 of an empty string. Retrying a completed delete returns its
tombstone acknowledgement.

The creator follows automatically. Other administrators subscribe through `PUT /api/work-orders/{id}/follow`. A follower can unsubscribe after completion. Each installation reads its signed-in user's inbox at `GET /api/work-order-notices/{device}` and acknowledges individual notifications with a PUT to the appended notice UUID. Repeating an acknowledgement succeeds. If reassignment withdrew a notice after the phone fetched its inbox, the acknowledgement also succeeds and the phone can continue with the remaining notices. Start notices are returned during the Lisbon start day from 07:00 inclusive to 20:00 exclusive. Old unacknowledged start dates expire. Assignment, impediment and completion events survive offline periods.

### Visit writes and exports in 0.5.4

A pending visit cannot be marked invalid while its contract is in the trash or its PCVE membership is detached. Creating a report against a temporarily detached membership returns HTTP 409 with `reason: "pcve_membership_detached"`. After reattachment, the client can retry the original report and visit subject to the usual ownership and revision checks.

Station edits and standard imports preserve decoded Unicode. Set `repair_legacy_cedillas: true` in an import mapping only for a verified legacy workbook whose text uses Ý or ý in place of cedillas.

Include `work_item_id` on the first and subsequent PUTs from an order. The server stores the original binding in the report transaction. Only the current pending visit can be fulfilled. A prior visit's recovery draft remains available to its eligible owner. Started orders retain their start date. Uploads, closure, membership notes and Excel imports acquire the catalogue lock before contract and membership locks. Each report PUT returns the state it accepted, including the attachment list.

Recovery drafts include `work_item_recovery: true` in report and membership summaries. The owner picker and transfer endpoint evaluate the exact report grant. A scoped technician can receive a recovery draft from their original assigned visit. An independent full grant also gives access. Transfers leave the recovery draft read-only and bound to that same visit.

Both the global station catalogue and contract Excel previews return an `operation_id`. Send that ID, the same workbook and the same mapping when confirming or retrying. The server writes the receipt and changes in one transaction. If a confirmation response is lost, a retry returns the original counters and preserves subsequent station and contract-note edits. Reusing an ID with a different workbook or mapping returns HTTP 409. A fresh preview starts a separate import, even for an identical workbook.

Treat the preview ID as opaque. [import_confirmation.py](../server/app/import_confirmation.py)
binds a UUIDv8 to the destination, workbook digest, mapping, writable station values,
membership state and relevant note revisions. After looking up an existing receipt, the server
checks the first confirmation under the catalogue lock. A mismatch returns HTTP 409 and
requires a fresh preview. Direct imports that omit this ID and older random preview IDs
remain accepted without the first-confirmation conflict check.

Older clients can still confirm without an operation ID. Each such request can apply the import again. Update the server before distributing a client that requires an operation ID for global imports. Both import paths report invalid connector cells during preview and reject the batch at commit.

For contract export, authorized users can include legacy detached memberships within their existing report scope. IDs with a 14-day recovery marker stay hidden even with `GET /api/contracts/{id}/chargers?include_detached=true`.
