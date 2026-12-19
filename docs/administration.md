# Administration and recovery

Use an account authorized for the target installation. Administrative commands mutate the database
selected by `DATABASE_URL`; verify the target before editing or deleting data. Run local examples
from the **Server repository root**, and keep local logs/test data in ignored `build/`.

## Entra accounts and migration

On the VM, run `bash deploy/manage-entra.sh /etc/lem/dev.env entra plan` for a read-only directory match for each active restored account. Use the pilot environment file on that VM. Confirm the email, local UUID, role and directory Object ID before running `entra bind UUID --email EMAIL --role ROLE --object-id OID` with the same wrapper. An approved account keeps its reports, assignments and legacy password hash. Correct historical emails from the shell after checking the account holder. Bindings use the tenant and object IDs; an email alone grants no access.

For a new administrator use `entra create --role admin --email EMAIL` on the shell. An administrator can create a technician by email in the app. Invite external clients through Entra B2B first, then use `entra create --role client --email EMAIL`, `entra grant-contract USER CONTRACT` and `entra publish REPORT` to expose an approved closed revision in the browser portal. Entra assignment and LEM permissions are separate. Changing authentication mode invalidates previous sessions. Set the server mode explicitly when returning to legacy.

## Changing your own password (legacy)

Technicians and administrators can open **Conta e ligação → Alterar a minha password**.
Enter the current password, enter the new password twice (12–200 characters) and select
**Guardar password**. The current session stays active with its original expiry. Other
devices must sign in again. The server records the account ID and `user.password.change`.

## Technician password reset in the app (legacy)

An authenticated administrator can open **Gestão → Contas e acessos**, select a technician and
choose **Repor password do técnico…**. Enter the new password twice (12–200 characters).
The API independently rejects non-administrator callers and every target role except `tech`,
including an account promoted since the app loaded its list. It changes the salted password hash,
revokes all sessions and records `user.password.reset` with actor/target in one transaction.
Reports, ownership and assignments remain intact; devices must log in with the new password.
Use the console below for administrator password recovery. Install the updated API before using
this new app action; it adds no migration or incompatibility for existing clients.

## Account and data console

On the installed host, from the installation root:

```bash
bash deploy/manage-server.sh help
bash deploy/manage-server.sh users list
```

[manage-server.sh](../deploy/manage-server.sh) runs `python -m app.admin_cli` inside the Compose API
container using that installation's `.env`. It requires Docker access as the invoking account; use
sudo when required. With no arguments it starts the interactive `lem-admin>` console. Use `help` for
examples and `exit` to leave.

For a local development database, activate the `.venv/` described in
[Deployment](deployment.md#local-development), keep the same `DATABASE_URL`, then run from the
Server repository root:

```powershell
$env:PYTHONPATH = (Resolve-Path server).Path
python -m app.admin_cli help
```

Do not use the bootstrap module merely to change an existing account.

| Commands | Purpose |
| --- | --- |
| `users list [--include-deleted]`, `users show EMAIL_OR_ID` | Inspect accounts |
| `users create --email EMAIL --name "Name" --role tech` | Create a technician; `admin` is the other active role |
| `users update EMAIL_OR_ID --name "Name" --email NEW_EMAIL --role tech` | Change selected account properties |
| `users assign EMAIL_OR_ID CONTRACT_ID`, `users unassign EMAIL_OR_ID CONTRACT_ID` | Manage contract access |
| `users password EMAIL_OR_ID` | Prompt for a replacement password and revoke sessions |
| `users revoke-sessions EMAIL_OR_ID`, `users revoke-sessions --all` | Require a fresh login for one account or every account |
| `users password-hash EMAIL_OR_ID` | Show the stored one-way hash, not the original password |
| `users delete EMAIL_OR_ID` | Remove login identity while retaining required historical references |
| `contracts list [--deleted]`, `contracts trash ID`, `contracts restore ID`, `contracts purge ID` | Inspect, retain, restore or permanently purge a contract |
| `reports list [--contract ID] [--unowned]`, `reports show ID` | Inspect reports and owners |
| `reports owner REPORT_ID EMAIL_OR_ID [--assign-access]` | Transfer ownership, optionally assigning needed access |
| `reports delete ID` | Permanently delete a report and its evidence |
| `chargers list CONTRACT_ID` | Inspect contract membership/station data |
| `chargers add CONTRACT_ID --external-id ID --set model=MODEL` | Add a membership/station |
| `chargers update CONTRACT_ID CHARGER_UUID --details-json FILE` | Merge a JSON patch into charger details |

For a recovery draft, `reports owner` checks the recipient's access to the original visit. A colleague
assigned to that visit can receive the draft with that grant alone. Assignment only to a later visit
to the same charger is insufficient. Use `--assign-access` only when you intend to grant access to
the entire preventive contract.

While a device uploads a historical offline closure, leave the original technician in charge.
Ownership transfer and intervention handoff can resume if the technician reopens the report
as an editable draft. A crew change can proceed during the upload if the technician keeps
direct access to the contract. Recovery drafts from earlier visits do not block the new crew.

If evidence changes while `reports delete` awaits confirmation, inspect the updated report
before trying again. A competing correction may still need the same original files. Preserve
the editor's pending work and resolve that working copy before permanently deleting the report.

Account creation supports `--if-missing`. Creation/password commands accept `--generate`; printing
generated credentials requires `--show-password`. Account/role changes protect the last active
administrator. Destructive commands have confirmation prompts; `APAGAR` is not a preview mode. Do
not automate a confirmation merely to make an operation unattended.

To require a fresh login from the installed server, run one of these commands:

```bash
bash deploy/manage-server.sh users revoke-sessions tecnico@example.test
bash deploy/manage-server.sh users revoke-sessions --all
```

Use the user's email or UUID for one account. An explicit `--all` also revokes administrators'
sessions. The command reports the number of deleted session records and records a
`console.sessions.revoke` audit entry. Devices are asked to sign in on their next authenticated
request. Users can enter with their existing password and keep their reports and assignments.

[server/manage.py](../server/manage.py) is a smaller local bootstrap/recovery CLI:

```powershell
python server/manage.py create-admin --email admin@example.test
python server/manage.py reset-password --email admin@example.test
```

It prompts twice for a password and commits directly to the selected database. It does not recover
old plaintext passwords. Prefer the full administrator console for routine account/data management.

## Editing contracts

In **Gestão**, select the contract and choose **Modificar contrato**. For a preventive
contract the year, semester, company and contract type determine its name. For example,
changing the type from `TRE_Lidl` to `O&M_SLA_Lidl` updates the last part of the name.
Choose **Guardar alterações** and check the refreshed list. If another administrator has
saved a different edit, reload the contract before applying your changes.

Use **Gerir IDs do contrato** to remove or restore a PCVE. Removing an ID affects its
membership in that contract. Other contracts using the same physical station keep their
own notes and reports. Recover the ID within 14 days to retain its history.

Technicians can create personal corrective requests outside a contract for stations they
can already see. An administrator handles commercial coverage and assignment to others.

## Closing for a technician and adjusting times

Confirm that the technician has synchronized the draft and attachments. In the report menu,
choose **Fechar pelo técnico…** and **Fechar agora**. Normal checks still apply to answers,
mandatory photographs and signatures. The server closes the report at its current time.
To adjust only the interval on a closed report, choose **Editar início e fim…** and enter
local device times. Finish or cancel any full correction first. The same technician owns
the report after both operations. Audit events are `report.admin-close` and `report.times`.

## Inspect or restore a closed revision

On Windows or Linux, sign in as an administrator with access to the synchronized current report.
Choose **Opções** → **Histórico de revisões…**. Export a selected PDF or ZIP, or choose
**Comparar…** and select **De** and **Para**. Filter changes by question, answer, note,
attachment or report data. The history starts at the first saved closure or the available
baseline. Earlier overwritten documents cannot be recovered.

To reinstate a saved form and its attachments, finish or cancel open corrections first.
Choose **Restaurar…** and confirm **Criar revisão N**. This appends a closed revision,
keeps the intervening versions and records `report.restore`. Ownership, live report ID,
work order and station catalogue stay unchanged. Refresh the history after a conflict.
To apply current rules, open **Corrigir report fechado…** and submit the separate editable
copy. The original remains current until acceptance. Permanent deletion also removes the
series and shared originals. Keep independent database backups.

## Excel import and physical station identity

In the ID manager of either type of contract, use **Exportar Excel**, edit the required rows
and select **Importar Excel**. The optional **Operador atual** applies to every imported ID
and takes precedence over worksheet values. Leave it empty to use the sheet. Omitted IDs
and existing reports remain linked. Review shared station updates carefully. In corrective
contracts, recover removed memberships explicitly and register new stations in the catalogue first.

Import is analysis → mapping/preview → commit. Preview does not apply catalogue changes. A commit is
atomic and includes a retry/batch identity. Keep source identifiers as text so leading zeroes in
serial numbers and similar fields survive.

If another administrator changes a field being imported after preview, the server rejects
the confirmation. Compare the current PCVE or membership with the workbook before starting
a new preview. A removed corrective ID must be recovered first. Preview identifies its row.

Partial sheets can use the recognized power and operator headers without the full template.
Keep only one operator column, even when using a mix of English and Portuguese headers.
Write each connector count once, for example **2 x CCS2**. The first server startup after
the update corrects legacy power and power-limit labels to kVA, preserving their numbers.
Keep using kVA for new records. Original source cells and closed report snapshots are retained.

The built-in `lem-stations-v1` profile recognizes the **Station ID** layout. Required cell values
are Station ID, Morada, CCDR, Fabricante and Tomadas / Fichas. Nº(s) Série, Modelo, Fornecimento de
Energia, Potência (kVA) and Limitação de Potência (kVA) may be empty, as may Código Postal, Latitude,
Longitude and CPE Associado. Keep all template headers in their expected columns, including those
whose values are optional. If preview identifies an Excel error such as `#REF!` in a mapped field,
correct the indicated cell before confirming. One error blocks the entire batch. Contract imports
also check the **Notas** cell. A literal text cell containing the same characters remains valid.
Model (EST.03) and serial number (EST.04) must be filled in the report
before closure; drafts can retain these answers empty. The exact field/header mapping is maintained in
[import_profiles.py](../server/app/import_profiles.py), not in a separate versioned document.

You can use a generic mapping or a saved profile, including for a company with a slash in
its name. When you reimport an exported sheet, the suggested mapping includes additional
fields through column 256. Before saving, the parser validates the workbook structure,
required cells, duplicates, coordinates, scalar values and connector configuration.
Reimporting a stale workbook preserves fields a technician has already confirmed.

The optional **Notas** column (O in the supplied workbook) contains instructions for that ID
in the selected contract. Reimporting a blank cell clears the notes for that ID. Omitting the
column preserves them. A standalone PCVE catalogue import ignores the column. Administrators
can also edit notes in the app using the notes icon beside the contract card's navigation button.

An explicitly mapped notes column belongs to the membership even if it has a custom header
in the Stations template. Recalculate and save the workbook in Excel when any mapped field
contains a formula. Preview identifies the cell if its calculated result is missing. A deliberately
blank mapped optional field can clear the existing value when the workbook is reimported.

Enter latitude between −90 and 90 and longitude between −180 and 180. Both decimal commas and
decimal points are accepted. Preview identifies the cell for an invalid coordinate or connector
count. Correct the marked cells before confirming the batch.

If the connection drops after you confirm a preview, retry that same preview. The server returns
its recorded result and preserves notes edited since the import. Start a new preview when you
intend to apply the workbook again.

Each PCVE has one `Station` record. A `Charger` UUID links that record to a contract. The contract
import creates or updates the station and adds the link. Every linked contract reads the same
station details. Stations remain in the catalogue when a contract is purged.

Desktop administrators can import a workbook directly from **IDs de PCVEs** and edit an existing
station from its record. A direct import updates the catalogue independently of contract membership.
The desktop accepts the Stations template or a first-row header with ID or Identificador. The editor
checks the station revision before saving and records the administrator action in the audit log.
The PCVE ID is permanent. The importer discards the site-name field and retains the postal address
and coordinates. In **Gestão → Contratos → Gerir IDs do contrato**, **Adicionar ou atualizar por Excel** creates or updates the central PCVE and links it to the selected contract. Every linked contract reads that same record. Desktop administrators can also choose **Editar**. **Retirar** keeps the central PCVE in the catalogue. The selected contract’s ID and its reports can be recovered for 14 days.
Open **Relatórios associados** on the PCVE to browse reports in contracts available to your account.

Closing a report can confirm manufacturer, model and serial via EST.02–EST.04. Concurrent
inconsistent corrections return a conflict. Historical snapshots are preserved. Supply the permanent PCVE ID when adding a station with the console.

### Connectors and work-order locations

Excel import recognizes **MastHood** and preserves counts in the per-connector load tests.
When interpreting connector types, the server treats a historical **CCS** label as **CCS2**.
Use **CCS1** or **CCS2** for new entries.

Administrators can create an office or rest location when planning a route. Record its name, address and coordinates and add a description. Editing the address or coordinates flags pending routes that use it for review. Opening each affected route refreshes its remaining schedule. Performed visits keep the recorded location. Correct a mistaken arrival or departure from its route and supply the reason for the audit history.

## Ownership, trash and deletion

Ownership transfer records history and checks revision/access. Removing a contract assignment does
not silently grant another technician ownership. Protect pending work on devices before making
administrative changes that remove their access.

| Administrator action | Recovery on the server |
| --- | --- |
| Delete a pending corrective or commissioning request | Select **Apagar pedido** on its detail screen and type **APAGAR**. Within **48 hours**, open **Recuperar pedidos apagados** in the same list and choose **Recuperar pedido**. The request, its synchronized draft and evidence return together. A closed report protects the request from this operation. |
| Remove an ID from a preventive contract | Within **14 days**, choose **Gerir IDs do contrato → Recuperar IDs retirados → Recuperar** or import the same ID into that contract again. After expiry, adding the ID allows new work but does not recover expired reports. The central PCVE and other contracts remain available. |
| Remove an ID from a corrective contract | Under **Contratos de corretivas**, open **Gerir IDs** for the contract. **Retirar** removes its coverage and the associated interventions and reports. **Recuperar** restores them for **14 days**. A request deleted separately keeps its own 48-hour deadline. Recover coverage first and then recover that request separately before its deadline. |

Refresh the membership list before confirming a new removal after another administrator restores an ID.
Permanently deleting an intervention request or preventive contract records an impediment on each
affected pending visit. Followers receive a notice and the order completes if no visits remain pending.
On the first startup after this update, the server also resolves stranded visits when the contract is
absent and a purge audit record or intervention deletion record confirms removal.

Recovery ends at the displayed deadline even if the background purge has not yet run. Pre-upgrade detached IDs without a recorded expiry keep their historical handling.

Trashing a whole preventive contract retains dependent records for **30 days** unless restored or explicitly purged. A
lifespan sweep checks expiry approximately every minute. Purging is irreversible and differs from
hiding/trashing. Report deletion is permanent and records a tombstone. If evidence changed after
the draft was opened, refresh the report and review the new attachments before trying deletion again.
When a device receives HTTP 410 with unsent work, it retains a separate local recovery copy for its
owner and blocks further writes to the deleted report ID.

## Backup and restore — on the server

From the installation root:

```bash
bash deploy/backup.sh
```

The script writes a private timestamped PostgreSQL custom-format dump under `deploy/backups/` using
`pg_dump`. Report evidence is in the database and is included. `.env` and HTTPS certificate volumes
are **not** part of that dump; preserve configuration/certificates through their own controlled
backup process. Keep an off-host copy if the backup must survive host loss.

Restoration is an operator-controlled procedure, not a feature of `backup.sh`. Stop API writes,
identify the intended database/volume, preserve the current state, restore the selected custom dump
with PostgreSQL `pg_restore`, then start the API and verify catalogue, reports, evidence and login.
Do not generate a fresh database password against an existing initialized volume. No restore of a
production database was performed as part of this documentation update.

### Move a backup to a new server

This procedure **replaces the destination database**; it does not merge installations.
It assumes a custom `.dump` made by `deploy/backup.sh`, the PostgreSQL 17 Compose layout,
and a fresh destination with matching or newer compatible LEM source. Do not restore an
unknown newer schema into older server code. Keep the old server and backup until checks pass.
The Linux login can be `rodrigo_lem` while PostgreSQL's role/database remain `lem`.

1. Prepare the new Ubuntu host using [First installation](deployment.md#first-installation--on-the-server).
   Log in as `rodrigo_lem`, put the Server source in `/home/rodrigo_lem/apps/Lem`, and run
   `LEM_DOMAIN=lem.example.com bash deploy/install-ubuntu.sh --user rodrigo_lem` there.
   Use a temporary hostname resolving to the new host if the production hostname still serves
   the old host; the installer checks HTTPS. Keep the new `.env` and its database password.
   Do not overwrite it with the old host's configuration after the database volume is initialized.
2. For a final cutover, stop writes on the **old host**, then create the backup from its
   installation root. This takes the old application offline; do not resume writes there
   while users begin working on the new host. An existing backup restores only its snapshot.

   ```bash
   sudo docker compose --env-file deploy/.env -f deploy/compose.yml stop proxy api
   bash deploy/backup.sh
   ```

3. Transfer the exact timestamped dump printed by the backup command over SSH. For example,
   from a workstation (replace hostnames and the timestamp):

   ```bash
   scp lem@OLD_SERVER:/home/lem/apps/Lem/deploy/backups/lem-TIMESTAMP.dump ./lem-transfer.dump
   scp ./lem-transfer.dump rodrigo_lem@NEW_SERVER:~/lem-transfer.dump
   ```

   Compare `sha256sum` on both Linux hosts (or `Get-FileHash` on Windows). Restrict access to
   every transferred copy: `chmod 600 ~/lem-transfer.dump` on the new host. The dump contains
   accounts, reports, signatures and database-stored evidence; treat it as private data.

4. On the **new host**, logged in as `rodrigo_lem`, run the following block from the installation
   root. The subshell stops on any error. It preserves the destination snapshot before replacement,
   validates the archive, and restores in one transaction; failed restoration leaves services
   stopped for diagnosis. Never use `down -v` or `--reset-database` for this procedure.

   ```bash
   cd /home/rodrigo_lem/apps/Lem
   (
     set -e
     compose=(sudo docker compose --env-file deploy/.env -f deploy/compose.yml)
     test -s "$HOME/lem-transfer.dump"
     sudo -v
     "${compose[@]}" exec -T db pg_restore --list < "$HOME/lem-transfer.dump" > /dev/null
     "${compose[@]}" stop proxy api
     bash deploy/backup.sh
     "${compose[@]}" exec -T db pg_restore \
       -U lem -d lem --clean --if-exists --no-owner --no-privileges \
       --exit-on-error --single-transaction < "$HOME/lem-transfer.dump"
     "${compose[@]}" up -d api proxy
   )
   ```

   `--clean` replaces objects from the dump, and `--single-transaction` rolls back those
   changes if restoration fails. If schema differences cause an error, keep the API stopped
   and investigate compatibility; do not remove error checks or delete volumes to force a restore.
   `--no-owner --no-privileges` avoids importing old database ownership/grants. The new database
   role password remains the one in the new `.env`; the Linux account name is irrelevant here.

5. Inspect `sudo docker compose --env-file deploy/.env -f deploy/compose.yml ps` and
   `logs --tail=80 api proxy` using the same Compose options. Check
   `curl --fail https://lem.example.com/api/health`, log in with an **account from the backup**,
   and verify contracts, draft/closed reports, photographs, signatures and PDF/ZIP exports.
   The fresh install's bootstrap administrator is replaced by backed-up accounts; changing
   `ADMIN_PASSWORD` does not reset their passwords. Use the account console above if needed.
6. Point clients at the new HTTPS URL, or move production DNS after verification. If changing
   from a temporary hostname, update `LEM_DOMAIN` in the new `deploy/.env`, point DNS at the new
   host and run `sudo docker compose --env-file deploy/.env -f deploy/compose.yml up -d api proxy`;
   then verify HTTPS again. The deployment `--domain` option asserts a hostname and does not
   change it. Fresh TLS volumes obtain new certificates; the database dump contains no certificates.
   Retain the old host offline for recovery. Returning to it after new writes requires reconciling
   those writes; simply restarting it would lose the new server's changes.

These are operator-run steps; repository checks do not constitute a live database restore test.

## Stop, uninstall or remove a prototype

The maintained host-side removal procedure is [deploy/UNINSTALL.md](../deploy/UNINSTALL.md). It
covers preview, `--stop`, `--purge`, backup handling, confirmation and missing-configuration
recovery. `--stop` keeps files/data/certificates; `--purge` removes the selected installation and
owned data, while retaining a private sibling backup of configuration/prior backups. Removal is not
transactional.

[remove-prototype.py](../deploy/remove-prototype.py) is a separate first-install cleanup tool. Run
it from the new Server checkout/package root with `--installation PATH` identifying the old
prototype. The new checkout must not be inside the old installation being removed. Its default is a
plan; only `--delete` performs irreversible removal. It is not an update mechanism and does not
replace preserving a working installation's configuration.
