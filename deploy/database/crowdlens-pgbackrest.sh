#!/bin/sh
# pgBackRest with its keys read from files. Example: crowdlens-pgbackrest info
# To keep backups in a bucket, set PGBACKREST_REPO1_TYPE=s3 and the PGBACKREST_REPO1_S3_* names on the service,
# and give it the secrets backup_s3_key and backup_s3_key_secret.
set -eu
secrets="${SECRETS_DIR:-/run/secrets}"
PGBACKREST_REPO1_CIPHER_PASS="$(cat "$secrets/backup_key")"
export PGBACKREST_REPO1_CIPHER_PASS
if [ -r "$secrets/backup_s3_key" ]; then
  PGBACKREST_REPO1_S3_KEY="$(cat "$secrets/backup_s3_key")"
  PGBACKREST_REPO1_S3_KEY_SECRET="$(cat "$secrets/backup_s3_key_secret")"
  export PGBACKREST_REPO1_S3_KEY PGBACKREST_REPO1_S3_KEY_SECRET
fi
# A restored server fetches its change log through this command, and it needs the same keys.
PGBACKREST_CMD="$(command -v "$0")"
export PGBACKREST_CMD
export PGBACKREST_STANZA=crowdlens
exec pgbackrest "$@"
