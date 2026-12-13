# Battery test database

The instrument sends a JSON header and a data file to the FastAPI service. PostgreSQL indexes the upload, and the original files are stored under `uploads/`.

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
