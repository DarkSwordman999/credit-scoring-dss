"""Provision the CreditDSS database on the existing Render Postgres instance."""
import os

import psycopg
from psycopg import sql
from psycopg.errors import DuplicateDatabase, UniqueViolation
from sqlalchemy.engine import make_url

CREDIT_DATABASE = "creditdss_demo"


def provision() -> str:
    instance = make_url(os.environ["CREDITDSS_RENDER_INSTANCE_URL"])
    if instance.get_backend_name() not in ("postgres", "postgresql") or not instance.database:
        raise ValueError("An existing PostgreSQL database URL is required")
    if instance.database == CREDIT_DATABASE:
        raise ValueError("The bootstrap URL must identify the existing database")
    instance = instance.update_query_dict({"sslmode": "require"})
    target = instance.set(drivername="postgresql+psycopg", database=CREDIT_DATABASE)

    with psycopg.connect(instance.set(drivername="postgresql").render_as_string(hide_password=False),
                         autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (CREDIT_DATABASE,))
            if cursor.fetchone() is None:
                try:
                    cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(CREDIT_DATABASE)))
                except (DuplicateDatabase, UniqueViolation):
                    # Another deployment may have created the same database.
                    cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (CREDIT_DATABASE,))
                    if cursor.fetchone() is None:
                        raise
    return target.render_as_string(hide_password=False)


if __name__ == "__main__":
    print(provision())
