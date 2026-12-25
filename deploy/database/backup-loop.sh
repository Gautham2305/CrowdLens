#!/bin/sh
# One backup a day: full on Sunday, the changes since then on other days. Each run is verified and then reported,
# so a backup that stops for any reason raises the BackupStale alert.
set -u
until crowdlens-pgbackrest stanza-create; do sleep 30; done
while :; do
  kind=diff
  [ "$(date -u +%u)" = 7 ] && kind=full
  if crowdlens-pgbackrest --type="$kind" backup && crowdlens-pgbackrest check && crowdlens-pgbackrest --output=text --verbose verify | grep -q "status: ok"; then
    psql -qv ON_ERROR_STOP=1 -c "INSERT INTO public.service_heartbeats(service, instance) VALUES ('backup', 'database')
      ON CONFLICT (service, instance) DO UPDATE SET seen_at = CURRENT_TIMESTAMP"
    sleep 86000
  else
    echo "The backup failed. Next attempt in 15 minutes." >&2
    sleep 900
  fi
done
