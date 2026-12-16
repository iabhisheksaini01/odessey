#!/usr/bin/env bash
# Runs once, when the postgres volume is empty. Each component gets its own role and databases
# so the app cannot touch Temporal's tables and the other way round.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv urmp_password URMP_DB_PASSWORD
\getenv temporal_password TEMPORAL_DB_PASSWORD
CREATE ROLE urmp LOGIN PASSWORD :'urmp_password';
CREATE DATABASE urmp OWNER urmp;
CREATE ROLE temporal LOGIN PASSWORD :'temporal_password';
CREATE DATABASE temporal OWNER temporal;
CREATE DATABASE temporal_visibility OWNER temporal;
\connect urmp
CREATE EXTENSION IF NOT EXISTS vector;
SQL
