# zimupc deployment

Kehuzx is a separate Compose project under `C:\Deploy\kehuzx`. It shares only the
external `zimu-kehuzx-private` Docker network with Zimu. PostgreSQL remains on the
Kehuzx default network; API, web, and MCP publish no host ports.

## Release layout

```text
C:\Deploy\kehuzx\
  releases\<git-sha>\
  shared\.env
  current -> releases\<git-sha>
```

Create the persistent deployment env from `deploy/zimupc.env.example`. The owner
database credential is used only by PostgreSQL and migrations; API, MCP, and
bootstrap use the restricted runtime role created during first initialization.
All application secrets and both database passwords must be distinct high-entropy values. Set
`KEHUZX_RELEASE_SHA` to the exact release commit. Never copy the env file into a
release or Docker image.

## Protect the existing Zimu database

Before recreating any Zimu service, make a binary PostgreSQL backup from the
currently running Compose project and restore it into a temporary database. This
does not print or copy database credentials; it uses the existing container
environment. Stop the release if the restore check does not contain tables.

```powershell
$ErrorActionPreference = 'Stop'
function Invoke-Native([scriptblock]$Command, [string]$FailureMessage) {
  & $Command
  if ($LASTEXITCODE -ne 0) { throw $FailureMessage }
}
$backendIds = @(& docker ps --filter 'label=com.docker.compose.service=backend' --format '{{.ID}}')
if ($LASTEXITCODE -ne 0 -or $backendIds.Count -ne 1) {
  throw 'expected exactly one running Zimu backend container'
}
$zimuProject = (& docker inspect --format `
  '{{ index .Config.Labels "com.docker.compose.project" }}' $backendIds[0]).Trim()
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($zimuProject)) {
  throw 'cannot resolve the live Zimu Compose project'
}
$postgresIds = @(& docker ps `
  --filter "label=com.docker.compose.project=$zimuProject" `
  --filter 'label=com.docker.compose.service=postgres' --format '{{.ID}}')
if ($LASTEXITCODE -ne 0 -or $postgresIds.Count -ne 1) {
  throw 'expected exactly one running Zimu PostgreSQL container'
}
$postgres = $postgresIds[0]
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backupDir = "C:\Deploy\zimu\backups\before-kehuzx-$stamp"
$backupFile = Join-Path $backupDir 'zimu.dump'
$containerBackup = "/tmp/zimu-before-kehuzx-$stamp.dump"
$restoreDb = "zimu_restore_check_$($stamp.Replace('-', ''))"
New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

try {
  Invoke-Native {
    docker exec -e BACKUP_PATH=$containerBackup $postgres sh -lc `
      'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "$BACKUP_PATH"'
  } 'Zimu database backup failed'
  Invoke-Native {
    docker cp "${postgres}:${containerBackup}" $backupFile
  } 'copying the Zimu backup failed'
  Invoke-Native {
    docker exec -e RESTORE_DB=$restoreDb $postgres sh -lc `
      'createdb -U "$POSTGRES_USER" "$RESTORE_DB"'
  } 'creating the restore-check database failed'
  Invoke-Native {
    docker exec -e RESTORE_DB=$restoreDb -e BACKUP_PATH=$containerBackup `
      $postgres sh -lc 'pg_restore -U "$POSTGRES_USER" -d "$RESTORE_DB" "$BACKUP_PATH"'
  } 'restoring the Zimu backup failed'
  $tableCount = (& docker exec -e RESTORE_DB=$restoreDb $postgres sh -lc `
    'psql -U "$POSTGRES_USER" -d "$RESTORE_DB" -Atc "SELECT count(*) FROM pg_tables WHERE schemaname = ''app''"').Trim()
  if ($LASTEXITCODE -ne 0 -or [int]$tableCount -le 0) {
    throw 'restore-check database contains no Zimu app tables'
  }
} finally {
  & docker exec -e RESTORE_DB=$restoreDb $postgres sh -lc `
    'dropdb -U "$POSTGRES_USER" --if-exists "$RESTORE_DB"' 2>$null
  & docker exec -e BACKUP_PATH=$containerBackup $postgres sh -lc `
    'rm -f "$BACKUP_PATH"' 2>$null
}
```

## Deploy

Run from the new release directory in PowerShell:

```powershell
$ErrorActionPreference = 'Stop'
function Invoke-Native([scriptblock]$Command, [string]$FailureMessage) {
  & $Command
  if ($LASTEXITCODE -ne 0) { throw $FailureMessage }
}
$envFile = 'C:\Deploy\kehuzx\shared\.env'
docker network inspect zimu-kehuzx-private *> $null
if ($LASTEXITCODE -ne 0) {
  Invoke-Native { docker network create zimu-kehuzx-private } 'network creation failed'
}
Invoke-Native {
  docker compose --env-file $envFile -f compose.production.yml config --quiet
} 'compose configuration is invalid'
Invoke-Native {
  docker compose --env-file $envFile -f compose.production.yml build
} 'image build failed'
Invoke-Native {
  docker compose --env-file $envFile -f compose.production.yml run --rm provision-runtime
} 'runtime database role provisioning failed'
```

For the first empty database only, generate a separate one-time
`C:\Deploy\kehuzx\shared\bootstrap.env`, then run:

```powershell
$bootstrapFile = 'C:\Deploy\kehuzx\shared\bootstrap.env'
try {
  Invoke-Native {
    docker compose --env-file $envFile --env-file $bootstrapFile `
      -f compose.production.yml --profile bootstrap run --rm bootstrap
  } 'administrator bootstrap failed'
} finally {
  Remove-Item $bootstrapFile -Force -ErrorAction SilentlyContinue
}
```

For every release, including an existing database, start or recreate the services:

```powershell
Invoke-Native {
  docker compose --env-file $envFile -f compose.production.yml up -d --wait --no-build
} 'Kehuzx startup failed'
```

After Kehuzx is healthy, deploy the matching Zimu release so its backend and
Nginx join the same network. Zimu uses `http://kehuzx-mcp:9100/mcp`; the browser
uses `/kehuzx/` through the Zimu gateway. Do not publish port 9100.

The Zimu deployment env must reuse the exact Kehuzx follow-up read token, write
token, and Approval signing key and set:

```text
ZIMU_KEHUZX_NETWORK=zimu-kehuzx-private
KEHUZX_MCP_ENABLED=true
KEHUZX_MCP_ENDPOINT=http://kehuzx-mcp:9100/mcp
KEHUZX_MCP_WRITE_ENABLED=true
KEHUZX_MCP_WRITE_ENDPOINT=http://kehuzx-mcp:9100/mcp
FOLLOWUP_ASSIGNMENT_WORKER_ENABLED=false
```

Recreate Zimu backend and Nginx, verify the authenticated read and writer
`initialize`/`tools/list` probes, then change only
`FOLLOWUP_ASSIGNMENT_WORKER_ENABLED=true` and recreate the backend. This staged
activation prevents pending Assignments from running before the identity and
contract probes pass.

## Verify

- `docker compose ... ps` reports `db`, `api`, `mcp`, and `web` healthy.
- An unauthenticated MCP initialize request is rejected.
- The follow-up read token lists exactly the five approved read tools.
- The write token lists the deterministic write tools; a write still requires a
  valid short-lived Zimu Approval grant.
- `http://127.0.0.1/kehuzx/` loads through Zimu Nginx and `/kehuzx/api/health`
  reports both application and database health.

## Roll back

Point `current` to the previous release and run its Compose file with the shared
env and the previous `KEHUZX_RELEASE_SHA`, using `up -d --no-build`. Release-tagged
images are retained so switching directories does not silently reuse new code.
Alembic migrations in this delivery are additive; do not delete or recreate
the `kehuzx_postgres-data` volume. If the new Zimu integration fails, disable its
Assignment worker first, then roll back Zimu and Kehuzx independently.
