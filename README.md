# Battery test database

The instrument sends a JSON header and a data file to the FastAPI service. PostgreSQL indexes the upload, and the original files are stored under `uploads/`.

## Browse tests

After starting Compose, open [Battery tests](http://localhost:8000/). Search by
experiment, cell, instrument, operator, project, device model, test type,
procedure, registered username or test UUID. The date
filters include both selected UTC days. Select an experiment to view its header
and download either original file. Anyone with network access to the API can
read these files. Keep this instance on a trusted network.

The API runs the SQL migrations on startup. Each new file_pairs row links to one
test_headers row containing the parsed JSON and both original filenames. Raw
files stay on disk. Existing tests use the header on disk and stored filenames.
Paired uploads preserve the supplied header. MAT-only uploads generate one.

- GET /tests supports q, limit (1–100, default 25), offset, measured_from
  (inclusive) and measured_before (exclusive). Use timestamps with UTC offsets.
- GET /tests/{pair_id} returns the indexed fields and parsed header.
- GET /tests/{pair_id}/files/header and /files/data under the same test return attachments.
- POST /upload-pair returns pair_id on success.
- POST /upload-mat accepts one or more data_file parts. A single upload returns
  pair_id on success. A batch returns results in selection order with a filename,
  status and either pair_id or error detail for each file.

Run unit tests with `python -m unittest discover -s tests` on Python 3.11+
with requirements installed. After upgrading, verify a legacy pair and a new pair
through the catalog. Compare both downloads with their originals.

### Upload MAT files

Select **Upload test → MAT files · generate JSON** and choose one or more
Clarity or Sense exports. Each file creates a separate test with a downloadable
JSON header and original MAT. If a batch partly succeeds, retry only the
files listed as failed.

The optional fields `location`, `operator`, `procedure_name`, `description`,
`project` and `comment` fill missing values in each header's `test` object.
The filename and MAT values take priority over the shared form entries.
Choose Single Scan, OCV Scan, Alternating Scan or In Operando Scan, or leave
the procedure on **From file**. Blank entries are omitted.

With the SSH tunnel on port 8080, run this from the project directory
in PowerShell. Repeat `-F "data_file=@..."` for each additional export.

```powershell
curl.exe -i http://127.0.0.1:8080/upload-mat -F "data_file=@data\SB3a_MCC_Sam33GJ3T-2-I2-Lix2_2026-09-12_17.40.48.mat" -F "location=Lab 1" -F "procedure_name=OCV Scan"
```

The reader supports MATLAB v5 through v7.2 exports. The sample maps
`SB3a` to Clarity prototype `0.3a` (`CC` means Sense). The model-specific
segment is omitted from the JSON filename field. The full battery label
`Sam33GJ3T-2` identifies the cell. For Samsung 33G3 cells, the reader also
extracts batch and serial. Other battery labels retain their original ID.
Filename times use Europe/Stockholm. For ambiguous clock changes, use the
paired upload with an explicit offset.

`Lix` and `Lix2` select linear and logarithmic spacing. The reader takes
separation from `n_sep` and points per decade from `nfPDec`. The `io`
suffix selects In Operando Scan. A trailing `c` or `C` on the current
token (e.g. `I0.2c`) selects Charge EIS. `I2` and `I2D` select Discharge
EIS. `I2` supplies a peak current multiplier
of 2. Average current comes from `EIS_n.I_avg`. The reader uses
`EIS_n.U_sta` and `EIS_n.U_sto` for start and end voltages, and `f_top`
and `ratesOut` for top and sampling frequencies.

### Nested instrument headers

For the nested format, supply instrument.model and device.device_id. They
map to instruments.model_name and cells.cell_name. New uploads use the first
available title from `test.test_name`, `experiment_name`, `test.file_name`
and `device.device_id`. The declared file name is independent of the actual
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

The local example in `data/example_instrument_upload.json` is a header.
Upload it with the corresponding measurement file. PostgreSQL populates
these tables in the same transaction as the header and backfills existing
nested JSONB headers on startup.

- `test_details` stores the device manufacturer, model and family, declared
  filename, timezone, channel, operator, test type, procedure, description,
  project, comment and linear/logarithmic spacing fields. Operator names
  remain separate from registered accounts. Values containing `|` are
  preserved literally.
- `test_parameters` stores one row per named value in `test_conditions` or
  `signal_parameters`, with its JSON value and optional unit. The structured
  `spacing` object uses the dedicated columns in `test_details`.

With the example present and PostgreSQL 16 configured, set
`TEST_POSTGRES=1` to include the integration test. It uses a temporary
transaction with its own schema and rolls back all writes.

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
