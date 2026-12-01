#!/usr/bin/env bash
# Run once by the image's entrypoint, on an empty volume, as the superuser over the local socket.
# The app's role owns its database and every object the schema creates: the schema runs under
# SET ROLE, since the image would run a *.sql file here as the superuser. Values come from the
# environment through \getenv, so the password is in no argument and no file.
set -euo pipefail

: "${APP_DB_NAME:?}" "${APP_DB_USER:?}" "${APP_DB_PASSWORD:?}"

psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv app_db APP_DB_NAME
\getenv app_user APP_DB_USER
\getenv app_pw APP_DB_PASSWORD
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_pw';
CREATE DATABASE :"app_db" OWNER :"app_user";
SQL

psql -v ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname "$APP_DB_NAME" <<'SQL'
\getenv app_user APP_DB_USER
SET ROLE :"app_user";
\i /schema/01_schema.sql
SQL
