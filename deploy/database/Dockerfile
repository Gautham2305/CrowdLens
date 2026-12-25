# PostgreSQL with pgBackRest: encrypted base backups and a continuous change log, so a restore can stop at any minute.
FROM docker.io/library/postgres:16.16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93
# Alpine packages take the fixes of the build day; the SBOM records them. su-exec replaces gosu, which carries an old Go library.
RUN apk upgrade --no-cache && apk add --no-cache pgbackrest su-exec \
    && rm /usr/local/bin/gosu && ln -s /sbin/su-exec /usr/local/sbin/gosu
COPY deploy/database/crowdlens-pgbackrest.sh /usr/local/bin/crowdlens-pgbackrest
COPY deploy/database/backup-loop.sh /usr/local/bin/backup-loop
COPY deploy/database/pgbackrest.conf /etc/pgbackrest/pgbackrest.conf
COPY deploy/database/10-roles.sh /docker-entrypoint-initdb.d/10-roles.sh
COPY deploy/postgres-roles.sql /usr/local/share/crowdlens/postgres-roles.sql
RUN chmod 0755 /usr/local/bin/crowdlens-pgbackrest /usr/local/bin/backup-loop \
    && install -d -m 0750 -o postgres -g postgres /var/lib/pgbackrest /var/log/pgbackrest /var/spool/pgbackrest /tmp/pgbackrest
