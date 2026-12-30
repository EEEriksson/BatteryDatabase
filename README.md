# Battery test database

The instrument sends a JSON header and a data file to the FastAPI service. PostgreSQL indexes the upload, and the original files are stored under `uploads/`.

## Browse tests

Open [Cell Lab](http://localhost:8000/) after starting Compose. Select **Providers**
to browse suppliers, open a provider's batteries, then select a battery to
see its history. Each row opens the recorded header and both downloads.
Open [Test runs](http://localhost:8000/#runs) to browse automatically grouped
measurements. Open a row to filter its tests or choose **Plot run** to compare
all its MAT measurements without changing the selections on the Tests tab.
Anyone with network access to this API can read these files. Keep this instance
on a trusted network.

Type a query or use **Filters → Add term**. Searches ignore case and accept
`AND`, `OR`, parentheses and quoted phrases. `AND` has higher precedence.
Use double quotes around a literal phrase containing an operator. Examples
for the Tests tab include the following.

```text
provider:Samsung AND (type:Charge OR type:Discharge)
provider:Uppsala AND family:NMC622
family:NMC622 OR (batch:GJ3T AND serial:2)
operator:"Lars Eriksson" AND saturated:false
kind:run_end AND battery:Sam33G3-1
```

Battery, run, date, record type and saturation filters apply to the entire
expression. Both selected UTC dates are inclusive. Unknown saturation matches
neither boolean value. The field picker lists the options for each tab.

On **Tests → Filters**, choose **Between** for the start or end voltage and
enter a minimum and maximum in volts. For example, a start range of 3.5 to
3.6 V includes both 3.5 V and 3.6 V. Leave either limit blank for an open-ended
range. **Above** and **Below** exclude values equal to the threshold. When
you filter both voltages, measurements must match both conditions.
The Record column shows start → end in volts. Hover over the values to see
the precision used for filtering.

Voltage filters use the measurement's own indexed header. A missing or
unrecognized voltage cannot match a condition on that field. Values in mV
are converted to V and readings with no unit are treated as V. Run endings
record a separate open-circuit voltage and are excluded from voltage searches.
Legacy records with only an on-disk header have no indexed voltages.

The API runs the SQL migrations on startup. Each new file_pairs row links to one
test_headers row containing the parsed JSON and both original filenames. Raw
files stay on disk. Existing tests use the header on disk and stored filenames.
Paired uploads preserve the supplied header. MAT-only uploads generate one.
The first startup with migration 007 computes and indexes voltage columns for
existing headers. Allow time and disk space for a one-time table rewrite and
lock on large catalogs. Subsequent header writes update the columns automatically.
Migration 008 indexes runs for existing timestamped measurements using the
stored headers. Allow time for this first pass. To upgrade an existing stack,
rebuild both readers with `docker compose up -d --build mat-worker api`.

- GET /tests supports q, limit (1–100, default 25), offset, measured_from
  (inclusive) and measured_before (exclusive). Use timestamps with UTC offsets.
  To scope results, use `battery_id`, `provider_id`, `run_id`,
  `kind=measurement|run_end` or `saturated=true|false`. Append `_gte` or `_lte`
  to `start_voltage` or `end_voltage` for inclusive limits, or `_gt` or `_lt`
  for strict limits. For example, `GET /tests?start_voltage_gte=3.5&start_voltage_lte=3.6`.
  Limits in volts apply before pagination. Responses include
  `start_voltage_v`, `end_voltage_v` and `can_plot` (a MAT measurement candidate).
  Use `comparison_only=true` to fetch just IDs and labels of matching MAT
  measurements in ascending ID order. While `has_more` is true, pass the last
  `pair_id` as `after_id` along with the same filters and omit `offset`.
- GET /providers and /batteries accept q, limit and offset. A provider ID
  narrows /batteries via `provider_id`. Use `unassigned=true` to find batteries
  whose provider is unknown. GET /providers/{provider_id} and
  /batteries/{battery_id} return summaries with counts and dates.
- GET /runs accepts `q`, `battery_id`, `limit` and `offset` and returns run
  summaries, `has_more` and `inactivity_minutes`. Search by battery, provider,
  instrument, tester, channel or status, e.g. `tester:CC1 AND status:inferred`.
  The list excludes final states without measurements. Use the returned
  `run_id` with /tests. A member's pair ID also resolves to its current run.
- GET /runs/{run_id}/editor returns the measurements in chronological order
  with `limit` and `offset`, the eligible neighbors, the saved corrections and
  a `version` for the preview. Use the current run ID from /runs.
- POST /runs/{run_id}/edits accepts JSON with `action`, `target_id` and the
  preview's `version`. For `split` or `reset`, use the measurement's pair ID.
  For `merge`, use the adjacent run ID. A 409 response means the run or a
  neighbor changed. Refresh and review the new preview before trying again.
- GET /tests/{pair_id} returns the indexed fields and parsed header. Both
  detail and catalog rows include `run_id`, `run_status` and `run_ended_at`.
- GET /tests/{pair_id}/impedance returns signed `real`, `imag` and optional
  `frequency_hz` arrays from the shared cache or the isolated MAT worker.
- GET /spectra accepts one to eight repeated `pair_id` parameters. Each item
  in `spectra` has the requested `pair_id` and either `data` or an `error`,
  in request order. Both spectrum routes return 429 when the two reading
  slots per API process are occupied and 503 if an uncached read needs an
  unavailable worker.
- GET /tests/{pair_id}/files/header and /files/data under the same test return attachments.
- POST /upload-pair returns pair_id on success.
- GET /upload-limits returns the active per-file limits in bytes.
- POST /upload-mat accepts one or more data_file parts. A single upload returns
  pair_id on success. A batch returns results in selection order with a filename,
  status and either pair_id or error detail for each file.

Run unit tests with `python -m unittest discover -s tests` on Python 3.11+
with requirements installed. After upgrading, verify a legacy pair and a new pair
through the catalog. Compare both downloads with their originals.
Run `node --test tests/nyquist.test.js` to check the chart geometry and gestures.

### Nyquist diagram

Open a MAT measurement in the catalog to see its impedance spectrum. The
horizontal axis is Re(Z) and the vertical axis is −Im(Z), with equal scale
on both axes by default. Values are treated as ohms and small spectra display in
milliohms. The files do not explicitly declare impedance units. Colors run
from low to high frequency on a logarithmic scale where frequencies are
available. Hover, tap or use the arrow keys to inspect a point.

On the Tests page, apply the search filters and choose **Select all matches**
to replace the selection with matching MAT measurements across every page.
Run endings and non-MAT files are skipped. Canceling the search keeps the
previous selection. To select individual tests, check their rows. The header
checkbox affects just the current page. Your selection persists across searches
and pages until cleared or the tab reloads. Select again to include new uploads.

Choose **Compare** with at least two measurements selected. **Stop loading**
plots the completed batches. Closing the diagram cancels the remaining requests.
Each test has its own color, and all curves share the same impedance units.
The point readout identifies the test and frequency. Click a test label to
show or hide its curve, or use its magnifier to zoom to that curve. **Fit**
returns to all visible curves. File errors appear alongside the other results.

There is no fixed comparison count limit. Selection fetches only metadata,
100 records at a time. The browser requests one batch of up to eight spectra
at a time. The server looks up their paths in one query and closes the database
connection before reading the cache or parsing files sequentially in the worker.
If the server is busy, loading stops and the completed batches remain available.
The tab caches up to 512 spectra or 250,000 points, whichever comes first.
The active diagram can contain more. Large plots use canvas to draw every sample.
Browser memory, rendering speed and server read time still depend on the total
number of samples and files. Zooming and panning happen entirely in the browser.

- Scroll over the plot or pinch to zoom at the pointer or gesture center.
  Drag to pan, or hold Shift and drag a rectangle to zoom into it.
- **+** zooms in on the selected point and **−** zooms out. The same keys
  work when the diagram has focus. Use **Expand diagram** for a larger view.
- **Axes** sets the limits in the displayed units. With **Equal scale** on,
  the plot extends one range as needed to preserve the shape of the spectrum.
  Clear the checkbox to use the exact limits on both axes independently.
- **Fit**, double-click or the **0** key restores the full spectrum with equal scales.

The reader uses `EIS_n.EIS` and `EIS_n.theFreqs`, or rows 1 and 3 of the
legacy MATLAB `Nyquist` matrix. It preserves acquisition order and accepts
up to 10,000 points within the worker response byte limit. Unsupported files
still have details and downloads. State-only records have no spectrum.
To link to a test directly, append `#tests?test_id=<pair_id>` to the catalog URL.

### Shared Nyquist cache

The isolated worker extracts supported spectra while decoding a direct MAT
upload. The API writes a compressed copy after the upload commits. Existing
measurements and JSON + MAT pairs populate the cache on first plot. Uploads
still succeed when spectrum extraction is unsupported or the cache is unwritable.
Run endings have no spectrum. Both chart endpoints share the same entries.

Compose mounts the persistent `spectrum_cache` volume only on the API at
`/var/cache/nyquist`. Standalone development uses `.spectrum-cache/` by default.
Set `SPECTRUM_CACHE_DIR` to an empty string to disable the disk cache in a
standalone process. Keep this directory separate from `uploads/`. PostgreSQL
stores run membership and metadata. The spectrum cache stays outside the backup
set and repopulates on demand after a restore.

Each entry preserves the signed float64 values in acquisition order and is
validated against the pair ID, file size, modification time and format version.
Missing or corrupt entries automatically fall back to the original file.
The two example instrument spectra take about 15 KB each before filesystem
overhead. Size depends on the number of samples and their compressibility.
There is no automatic eviction. Monitor disk space as the catalog grows.

### Upload MAT files

Select **Upload test → MAT files · generate JSON** and choose one or more
Clarity or Sense exports. Each file creates a separate record with a downloadable
JSON header and original MAT. There is no application cap on the number of MAT
files selected. The browser uploads one at a time, shows progress and lets you
stop after the current file. Continue with the remaining files while the page
is open and the same selection is in place. Download the results before
reloading. If a reply was lost, check the catalog for that file before retrying
to avoid duplicate measurements.

The default size limits are **64 MiB per measurement** (including a MAT or
paired data file) and **1 MiB per JSON header**. Set `MAX_DATA_BYTES` and
`MAX_METADATA_BYTES` in `.env` and run `docker compose up -d --build` to change
them. Oversized file parts stop the HTTP request with status 413 before the
handler stores anything. A direct multipart request can contain many MAT files.
It needs temporary space for the batch, and one oversized part rejects the
request. Prefer one request per file for large imports. The UI skips oversized
files and continues with the remaining selection.

Compose runs SciPy in `mat-worker`, a non-root, read-only container on a
private network with the API. It has no database credentials or uploads mount.
Each file gets a fresh process with a 15-second deadline. Memory limits also
apply to expanded arrays, so a highly compressed file can fail even if it is
within the upload limit. If this service is unavailable the API returns 503 for
a single MAT import. The paired route does not use this service. Outside
Compose, an unset `MAT_WORKER_URL` selects a development subprocess that shares
the host filesystem. Treat downloaded originals as trusted only if you know
their source.

The optional fields `location`, `operator`, `procedure_name`, `description`,
`project` and `comment` fill missing values in each header's `test` object.
The filename and MAT values take priority over the shared form entries.
Choose Single Scan, OCV Scan, Alternating Scan or In Operando Scan, or leave
the procedure on **From file**. Blank entries are omitted.

The optional **Battery details** section supplies a manufacturer, production
date, age description, cycle count, battery project and customer. The matching
form keys are `manufacturer`, `production_date`, `age_description`, `cycles`,
`device_project` and `customer`. These fill gaps for every file in the batch.
Leave them blank when the files describe different batteries with different
properties.

With the SSH tunnel on port 8080, run this from the project directory
in PowerShell. Repeat `-F "data_file=@..."` for each additional export.

```powershell
curl.exe -i http://127.0.0.1:8080/upload-mat -F "data_file=@data\SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat" -F "location=Lab 1" -F "procedure_name=OCV Scan"
```

The reader supports MATLAB v5 through v7.2 exports. `SB3a` maps to Clarity
prototype `0.3a`, and `CC1` maps to Sense `0.1`. The middle instrument segment
is omitted from `test.file_name`. The original MAT keeps its full name.
Filename times use Europe/Stockholm. For ambiguous clock changes, use the
paired upload with an explicit offset.

- `Sam33GJ3T-2` maps to label `Sam33G3-2`, internal serial `2`, family `33G3`
  and batch `GJ3T`. Samsung SDI family specifications come from the example.
  Production date, age, project and customer require actual values from the
  export or the form.
- `NMC622-LD17` retains its entire label. The parser treats `NMC622` as the
  family and provisionally reads `LD17` as the internal serial. The catalog
  uses Uppsala as the local provider for this specific battery from the CC1
  export. The MCC filename segment is shared by other instruments. The actual
  cell manufacturer and capacity remain unspecified unless supplied.
- `Lix` and `Lix2` select linear and logarithmic spacing. Separation comes
  from `n_sep`, points per decade from `nfPDec`, and duration from `TestTime`.
  The `io` suffix selects In Operando Scan.
- A trailing `c` or `C` on the current token selects Charge EIS. For example,
  `I0.2c` means charge, and `I2` and `I2D` mean discharge. Peak current in
  amps is the filename factor multiplied by the numeric `I_gain` field.
  The Sense sample gives `5.2546 × 0.0005 = 0.0026273 A`. If gain is missing,
  the reader uses an explicit `I_peak` when available. With only a factor,
  the filename retains it and the JSON omits `test_current_peak`.
- Average current comes from `EIS_n.I_avg`. `EIS_n.sat` sets the boolean
  `test.test_conditions.saturated`. Start and end voltages come from
  `EIS_n.U_sta` and `EIS_n.U_sto`. The top and sampling frequencies come from
  `f_top` and `ratesOut`.

### Automatic test runs

PostgreSQL groups consecutive measurements for the same battery, instrument
model, tester ID and channel in measurement-time order. A battery change on the
same channel starts a new run. Include a distinct `test.channel_number` for
each channel of a multi-channel tester. The direct MAT importer recognizes
explicit numeric `channel_number` fields. Missing channels share an unspecified
channel on that tester. Without a battery, tester ID or measurement time, the
test remains available in **Tests** but has no inferred run.

A new run starts when idle time exceeds **10 minutes**. Exactly 10 minutes
still belongs to the previous run. Idle time starts at the preceding test's
estimated finish, calculated from `test.start_time` and the numeric
`test.signal_parameters.duration` in ms, s, sec, min or h. If the duration
is missing or unsupported, the start time is used. Change
`RUN_INACTIVITY_MINUTES` in `.env` and recreate the API to regroup the catalog.
Late arrivals update neighboring runs. Uploading large historical batches
oldest first avoids repeatedly recalculating the same run.

**Active** means the latest run on its channel is still within the idle window.
**Inferred** means the window expired or the channel moved on without a closing
file. **Completed** means a matching final state was received. Refresh to see
new measurements and status changes. The first measurement identifies a run
until a closing file supplies the run ID. A late file can change membership.

Upload state-only MAT files with **MAT files · generate JSON**. A file with
`U_oc` and no measurement variables closes a run. It records the final
open-circuit voltage in `test.test_conditions.end_voltage`. Its timestamp
comes from the filename. The catalog stores the run flag separately and
counts these files separately from measurements. Regular spectra can also
contain `U_oc`.

The `test_runs` view summarizes the membership recorded in `run_events`.
A delayed marker closes only the most recent matching run on the channel.
It cannot join separate runs across an idle gap, another battery or an earlier
marker. If a marker and a measurement have identical timestamps, the
measurement comes first. The next measurement starts a new run.
The sample ending for serial `1` and the Clarity measurement for serial `2`
belong to different batteries.

### Correcting a run

Open **Test runs → Edit run**. Each change has a confirmation step and
applies to the shared catalog. Anyone with access to this unauthenticated
API can make corrections.

- **Split before** starts a new run at the chosen measurement. The editor
  shows the oldest measurement first. Each side must contain at least one
  measurement. A closing file stays with the later part.
- **Merge with previous run** or **Merge with next run** joins consecutive
  runs for the same battery, instrument and channel, even across a long idle
  gap. A battery change or an explicit final state between them blocks the
  merge. Repeat to combine more than two runs.
- **Restore automatic** under **Manual changes** removes an individual
  correction. Open the later run to restore a split, or the combined run to
  restore a merge. The current inactivity threshold and any new measurements
  determine the resulting grouping.

PostgreSQL stores the corrections in `run_corrections` with the measurements
that define the boundaries. They survive restarts, threshold changes and late
uploads. A measurement arriving inside a merged gap joins the combined run
unless a final state, battery change or manual split intervenes. The normal
database backup includes these rules. Original headers, MAT files and cached
spectra are unchanged.

### Nested instrument headers

[The example header](data/example_instrument_upload.json) illustrates
`device.family` with its manufacturer, model, batch, production date and
attributes. The individual battery has a `device_label`, `internal_serial`,
`age` and `project`. The catalog uses `device.family.manufacturer` as the
default provider. An exact label in `battery_provider_overrides` takes
precedence for provider navigation and search. `manufacturer:` always searches
the recorded manufacturer. Provider assignments leave the JSON unchanged.
`device.project.customer` identifies the customer for the battery project.
`test.project` identifies the measurement project.

Supply `instrument.model` and `device.device_label` for nested headers.
Older `device.device_id`, string family and flat attributes remain readable.
A battery is identified by its provider, label and batch. On upgrade,
existing Samsung labels containing the batch are linked to the corresponding
canonical label. The original headers and attachments remain unchanged.

Titles use the first available value from `test.test_name`, `experiment_name`,
`test.file_name` and the device label. The declared file name is independent of the actual
attachment name. `test.start_time` uses ISO 8601 with an offset and is stored
in `file_pairs.measured_at`. The timezone label is preserved separately.
Missing operator UUIDs and measurement times remain NULL. Date filters exclude
undated tests. A supplied user_id must reference a registered user.

The test_equipment SQL view exposes each pair's schema version, tester ID,
model, serial number, location, firmware version, calibration date and device ID.
The test_device_attributes view gives one row per attribute, keeping the
original JSON value and optional unit. Both read from test_headers to preserve
historical values. Use tester_id to distinguish instruments sharing a model.
Location comes from `test.location` with a fallback to `instrument.location`.
No unit conversion is performed.

PostgreSQL indexes each header in the upload transaction and backfills
existing nested JSONB headers on startup.

- `battery_providers` and `batteries` give suppliers and individual cells
  persistent IDs. The `battery_catalog` view provides activity summaries.
- `test_details` stores the device manufacturer, model and family, declared
  filename, timezone, channel, operator, test type, procedure, description,
  project, comment and linear/logarithmic spacing fields. Operator names
  remain separate from registered accounts. Values containing `|` are
  preserved literally.
- `test_parameters` stores one row per named value in `test_conditions` or
  `signal_parameters`, with its JSON value and optional unit. The structured
  `spacing` object uses the dedicated columns in `test_details`.

With PostgreSQL 16 configured, set `TEST_POSTGRES=1` to include integration
tests. Each test uses its own schema and rolls back all writes. Tests using
the private MAT samples skip when they are absent. Run the following command
after building the API and starting the database and MAT worker.

```sh
docker compose run --rm --no-deps -T -e TEST_POSTGRES=1 -v "./tests:/app/tests:ro" -v "./data:/app/data:ro" api python -m unittest discover -s tests -v
```

Example SQL queries for recorded values follow.

```sql
SELECT e.tester_id, e.device_id, a.attribute_value, a.unit
FROM test_equipment e
JOIN test_device_attributes a USING (pair_id)
WHERE a.attribute_name = 'Nominal Capacity';

SELECT d.file_name, d.operator_name, d.project, p.section, p.name, p.value, p.unit
FROM test_details d
JOIN test_parameters p USING (pair_id)
WHERE d.file_name = '2026-11-08_2_CompositeEIS.csv'
ORDER BY p.section, p.name;
```

## Test locally

Start Docker Desktop. From the repository directory in PowerShell, create `.env` from the example if you are setting up a fresh database.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set a unique `DB_PASS` before first startup. Keep your existing `.env` if you already have a PostgreSQL volume.

```powershell
docker compose up -d --build
docker compose ps
```

Open [the local API docs](http://localhost:8000/docs). Use `POST /upload-pair` to submit the JSON header as `metadata_file` and the measurement file as `data_file`. The test user seeded on startup is `alice` with UUID `11111111-1111-1111-1111-111111111111`. Verify the upload through the instrument lookup and check its `measured_at` field.

## Upload directories

MAT imports and nested JSON pairs now use the first three characters of a
random token to spread files across up to 4,096 directories. For example,
`uploads/pairs/ab/c/` contains the header and data of tokens beginning with
`abc`. Existing paths continue to work. The older flat JSON format retains
its instrument and date directories.

To organize earlier generated pairs on another installation, first build
the updated images and ensure PostgreSQL is running. During a maintenance
window, stop imports and wait for any active backup to finish. Run the
following from the deployment directory. Check each result before continuing.

```sh
docker compose build api mat-worker backup
docker compose stop api backup
docker compose run --rm --no-deps backup now
docker compose run --rm --no-deps api python -m app.upload_storage
docker compose run --rm --no-deps api python -m app.upload_storage --apply
docker compose up -d
docker compose run --rm --no-deps backup now
```

The preview reports how many pairs would move. The migration keeps originals
until the database commits, verifies the files and preserves IDs. It leaves
unreferenced files alone. If interrupted after commit, a duplicate old file
may remain. Confirm paths before cleaning up any duplicate.

## Automatic backups and restore checks

The Compose `backup` service runs when the stack is up. It takes the first
snapshot when none exists, then takes a snapshot every 24 hours and keeps
seven verified recovery points by default. After downtime it catches up when
due. Each has a fresh PostgreSQL dump, checksums and a complete uploads tree
including unreferenced files. Unchanged uploads share space between snapshots
using hard links, separate from the live files. This also works across the
directory migration. If the disk cannot create hard links, uploads are copied.
Check the `linked` and `copied` counts in the backup log. Treat backups as
read-only because modifying a shared file affects every copy linked to it.

The service still checks every backed-up file, restores each dump in a temporary
database, verifies file references and compares JSON headers to the restored
records before marking the snapshot verified.

The default destination is `./backups` and is ignored by Git. **A backup on
the same drive cannot protect against drive failure.** Set `BACKUP_DIR` to a
separate mounted drive outside `uploads/` on the server. Protect that directory
like the original measurements. Allow space for distinct files, the retained
dumps and manifests, a new snapshot, temporary indexes and a temporary
database. Configure `BACKUP_KEEP` and
`BACKUP_INTERVAL_HOURS` in `.env`. Apply changes with `docker compose up -d --build`.

Check service health and the latest result, then optionally verify the newest
backup again or take a fresh snapshot after a large import.

```sh
docker compose ps backup
docker compose logs --tail 20 backup
docker compose run --rm --no-deps backup verify
docker compose run --rm --no-deps backup now
```

See [backup recovery instructions](backup/README.md) for restoring into a fresh environment.

## Set up the home server

For a Linux server, install Git, Docker Engine, and the Docker Compose plugin for your distribution. For a private repository, give the server read access to the remote, for example through a read-only SSH deploy key if your Git host supports it. [Docker Engine installation](https://docs.docker.com/engine/install/) · [Compose plugin installation](https://docs.docker.com/compose/install/linux/)

From your server account over SSH:

```sh
docker compose version
git clone <repository-url> docker_database
cd docker_database
cp .env.example .env
chmod 600 .env
```

Set a unique `DB_PASS` in the server's `.env`, then start and check the stack.

```sh
docker compose up -d --build
docker compose ps
curl -fsS http://localhost:8000/openapi.json -o /dev/null
```

If the API is still starting or the check fails, run `docker compose logs --tail 50 api db`. From your laptop on the home network, open `http://<server-lan-ip>:8000/docs`. The instrument uploads to `http://<server-lan-ip>:8000/upload-pair`. Keep port 8000 on your trusted LAN and leave router port forwarding disabled. The API currently has no authentication. PostgreSQL's published port is bound to the server's loopback interface.

## Deploy an update

1. Make and test changes locally. Commit them and push to your Git remote. This workflow assumes you deploy from `main`.
2. SSH into the server and run the following from the same checkout directory each time.

```sh
git pull --ff-only && docker compose up -d --build
docker compose ps
curl -fsS http://localhost:8000/openapi.json -o /dev/null
```

3. Use a known instrument lookup to check the database connection, then test a new upload when the change affects ingestion.

Compose preserves the PostgreSQL named volume and the `uploads/` bind mount when it recreates containers. Treat both as server data and back them up together. The server checkout only receives committed code, so keep its `.env` and measurement files local to that machine. `docker compose down -v` deletes the database volume.
