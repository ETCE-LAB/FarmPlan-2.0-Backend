#!/bin/sh
set -eu

# Idempotently create the Analysis Service login role and its own database on the shared
# PostgreSQL instance (ADR 0007, ADR 0010). Connects as the cluster administrator via the standard
# PG* environment variables; never prints the password.
: "${ANALYSIS_DB_NAME:?ANALYSIS_DB_NAME is required}"
: "${ANALYSIS_DB_USER:?ANALYSIS_DB_USER is required}"
: "${ANALYSIS_DB_PASSWORD:?ANALYSIS_DB_PASSWORD is required}"

case "$ANALYSIS_DB_NAME$ANALYSIS_DB_USER" in
    *[!a-z0-9_]*) echo "ANALYSIS_DB_NAME and ANALYSIS_DB_USER may only contain a-z, 0-9 and _" >&2; exit 1 ;;
esac

psql --no-psqlrc --set=ON_ERROR_STOP=1 --quiet \
    --set=db_user="$ANALYSIS_DB_USER" --set=db_password="$ANALYSIS_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'db_user', :'db_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'db_user') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'db_user', :'db_password') \gexec
SQL

psql --no-psqlrc --set=ON_ERROR_STOP=1 --quiet \
    --set=db_name="$ANALYSIS_DB_NAME" --set=db_user="$ANALYSIS_DB_USER" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'db_name', :'db_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db_name') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db_name') \gexec
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', :'db_name', :'db_user') \gexec
SQL

echo "analysis database ready"
