param([ValidateSet("init","start","stop","status")] [string]$Action = "start")
$ErrorActionPreference = "Stop"
$PgBin = "d:\CrowdLens\.local\pgsql\bin"
$PgData = "d:\CrowdLens\.local\pgdata"
$PgLog = "d:\CrowdLens\.local\pg.log"

switch ($Action) {
  "init" {
    if (!(Test-Path "$PgData\PG_VERSION")) {
      & "$PgBin\initdb.exe" -D $PgData -U postgres --encoding=UTF8 --auth=trust
    }
  }
  "start" {
    if (!(Test-Path "$PgData\PG_VERSION")) {
      & "$PgBin\initdb.exe" -D $PgData -U postgres --encoding=UTF8 --auth=trust
    }
    $running = & "$PgBin\pg_ctl.exe" -D $PgData status 2>&1
    if ($LASTEXITCODE -ne 0) {
      & "$PgBin\pg_ctl.exe" -D $PgData -l $PgLog -o "-p 5433 -c shared_buffers=128MB" -w start
    }
    & "$PgBin\psql.exe" -h 127.0.0.1 -p 5433 -U postgres -c "DO `$`$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_admin') THEN CREATE ROLE crowdlens_admin WITH LOGIN SUPERUSER PASSWORD 'crowdlens_dev_admin'; END IF; IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='crowdlens_app') THEN CREATE ROLE crowdlens_app WITH LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'crowdlens_dev_app'; END IF; END `$`$;"
    $dbExists = & "$PgBin\psql.exe" -h 127.0.0.1 -p 5433 -U postgres -tAc "SELECT 1 FROM pg_database WHERE datname='crowdlens';"
    if ($dbExists -ne "1") {
      & "$PgBin\psql.exe" -h 127.0.0.1 -p 5433 -U postgres -c "CREATE DATABASE crowdlens OWNER crowdlens_admin;"
    }
    Write-Output "PostgreSQL 16 ready on 127.0.0.1:5433"
  }
  "stop" {
    & "$PgBin\pg_ctl.exe" -D $PgData -w stop
  }
  "status" {
    & "$PgBin\pg_ctl.exe" -D $PgData status
  }
}
