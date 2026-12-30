"""Работа с базой данных SQLite."""
import sqlite3
from pathlib import Path

from flask import current_app, g

SCHEMA = Path(__file__).parent / "schema.sql"


def connect(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row          # строки как словари: row["name"]
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    """Одно подключение на запрос; закрывается в close_db."""
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(error=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def create_tables(path):
    conn = connect(path)
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    # Add only the optional explanation field; every pre-existing application is retained.
    conn.execute("BEGIN IMMEDIATE")
    if "recommendation_reason" not in {row["name"] for row in conn.execute("PRAGMA table_info(applications)")}:
        conn.execute("ALTER TABLE applications ADD COLUMN recommendation_reason TEXT")
    conn.commit()
    conn.close()
