#!/bin/sh
set -eu

export CREDITDSS_ENVIRONMENT="${CREDITDSS_ENVIRONMENT:-production}"

# Anonymous showcase: no attachment to the old database, migrations or seed.
# Use the same Boolean spellings accepted by Pydantic Settings.
case "$(printf '%s' "${CREDITDSS_PUBLIC_READ_ONLY:-false}" | tr '[:upper:]' '[:lower:]')" in
    1|true|t|yes|y|on)
        unset CREDITDSS_RENDER_INSTANCE_URL CREDITDSS_DATABASE_URL CREDITDSS_ADMIN_PASSWORD
        unset CREDITDSS_SECRET_KEY CREDITDSS_ABS_API_KEY CREDITDSS_LDAP_URL CREDITDSS_SCORING_URL
        unset CREDITDSS_SCORING_KEY CREDITDSS_LDAP_DOMAIN CREDITDSS_INTEGRATION_ALLOWED_ORIGINS
        export CREDITDSS_SCHEDULER_ENABLED=false
        exec uvicorn creditdss.main:app --no-access-log --host 0.0.0.0 --port "${PORT:-10000}" --proxy-headers \
            --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}" --timeout-keep-alive "${UVICORN_TIMEOUT_KEEP_ALIVE:-65}"
        ;;
    0|false|f|no|n|off) ;;
    *) echo "Invalid CREDITDSS_PUBLIC_READ_ONLY" >&2; exit 1 ;;
esac

: "${CREDITDSS_RENDER_INSTANCE_URL:?Set the Render Postgres instance connection string}"
: "${CREDITDSS_ADMIN_PASSWORD:?Set a unique administrator password}"

CREDITDSS_DATABASE_URL="$(python /app/render_database.py)"
export CREDITDSS_DATABASE_URL
unset CREDITDSS_RENDER_INSTANCE_URL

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
