#!/bin/sh
set -eu

: "${CREDITDSS_RENDER_INSTANCE_URL:?Set the Render Postgres instance connection string}"
: "${CREDITDSS_ADMIN_PASSWORD:?Set a unique administrator password}"

CREDITDSS_DATABASE_URL="$(python /app/render_database.py)"
export CREDITDSS_DATABASE_URL
unset CREDITDSS_RENDER_INSTANCE_URL

export CREDITDSS_ENVIRONMENT="${CREDITDSS_ENVIRONMENT:-production}"
python - <<'PYTHON'
import os
from creditdss import db, migrate
from creditdss.bootstrap import ensure_base

migrate.upgrade()
with db.session() as session:
    ensure_base(session, admin_password=os.environ["CREDITDSS_ADMIN_PASSWORD"])
PYTHON

unset CREDITDSS_ADMIN_PASSWORD
exec uvicorn creditdss.main:app --no-access-log --host 0.0.0.0 --port "${PORT:-10000}" --proxy-headers \
    --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}" --timeout-keep-alive "${UVICORN_TIMEOUT_KEEP_ALIVE:-65}"
