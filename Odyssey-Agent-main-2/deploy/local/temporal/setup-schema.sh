#!/bin/sh
# Connection settings come from SQL_* variables. setup-schema -v 0.0 only creates the version
# table; update-schema then applies every versioned migration not yet recorded, so re-runs are
# safe.
set -eu

SCHEMA_ROOT=/etc/temporal/schema/postgresql/v12

migrate() {
    database=$1
    schema_dir=$2
    temporal-sql-tool --db "$database" setup-schema -v 0.0
    temporal-sql-tool --db "$database" update-schema -d "$SCHEMA_ROOT/$schema_dir/versioned"
}

migrate temporal temporal
migrate temporal_visibility visibility
