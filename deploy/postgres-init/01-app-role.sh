#!/bin/sh
# Runs once, when the database volume is first created. Creates the role the API uses and its database.
#
# The role is deliberately NOT a superuser and cannot bypass row level security: the database policies
# that keep one organization's rows from another are only enforced for such a role. The superuser
# (POSTGRES_PASSWORD) is for backups and admin work, never for the API.
set -e

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<SQL
CREATE ROLE construction_app LOGIN PASSWORD '${DB_APP_PASSWORD}'
  NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
CREATE DATABASE construction OWNER construction_app;
SQL
