#!/bin/bash
# Runs once, when the database is created. Role passwords come from files that only this service receives.
set -euo pipefail
for role in app control auth billing platform; do
  name="POSTGRES_${role^^}_PASSWORD"
  export "$name"="$(cat "/run/secrets/postgres_${role}_password")"
done
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /usr/local/share/crowdlens/postgres-roles.sql
