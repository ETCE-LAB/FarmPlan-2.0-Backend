#!/bin/sh
set -eu

# Idempotently create the Catalog Service login role and its own database on the shared
# PostgreSQL instance (ADR 0007). Connects as the cluster administrator via the standard
# PG* environment variables; never prints the password.
: "${CATALOG_DB_NAME:?CATALOG_DB_NAME is required}"
: "${CATALOG_DB_USER:?CATALOG_DB_USER is required}"
: "${CATALOG_DB_PASSWORD:?CATALOG_DB_PASSWORD is required}"

case "$CATALOG_DB_NAME$CATALOG_DB_USER" in
    *[!a-z0-9_]*) echo "CATALOG_DB_NAME and CATALOG_DB_USER may only contain a-z, 0-9 and _" >&2; exit 1 ;;
esac

psql --no-psqlrc --set=ON_ERROR_STOP=1 --quiet \
    --set=db_user="$CATALOG_DB_USER" --set=db_password="$CATALOG_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'db_user', :'db_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'db_user') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'db_user', :'db_password') \gexec
SQL

psql --no-psqlrc --set=ON_ERROR_STOP=1 --quiet \
    --set=db_name="$CATALOG_DB_NAME" --set=db_user="$CATALOG_DB_USER" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'db_name', :'db_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db_name') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db_name') \gexec
SELECT format('GRANT CONNECT, TEMPORARY ON DATABASE %I TO %I', :'db_name', :'db_user') \gexec
SQL

# pg_trgm is a trusted extension; create it as administrator so the service role does
# not need extra privileges.
PGDATABASE="$CATALOG_DB_NAME" psql --no-psqlrc --set=ON_ERROR_STOP=1 --quiet \
    -c "CREATE EXTENSION IF NOT EXISTS pg_trgm"
echo "catalog database ready"
