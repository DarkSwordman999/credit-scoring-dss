"""Транзакционная защита новых активных заявок без изменения исторических записей."""
from alembic import op
import sqlalchemy as sa

ACTIVE = "status NOT IN ('rejected', 'issued', 'client_refused')"
TABLE = "application_active_clients"
TRIGGERS = ("application_guard_insert", "application_guard_update", "application_guard_delete")


def install() -> None:
    dialect = op.get_context().dialect.name
    if dialect == "postgresql":
        # Исключаем запись между подсчётом исторических заявок и установкой триггеров.
        op.execute("LOCK TABLE applications IN SHARE ROW EXCLUSIVE MODE")
    elif dialect != "sqlite":
        raise RuntimeError("Unsupported database for application admission guard")
    op.create_table(
        TABLE,
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id"), primary_key=True),
        sa.Column("active_count", sa.Integer, nullable=False),
        sa.CheckConstraint("active_count > 0", name="ck_application_active_count_positive"),
    )
    op.execute(f"""INSERT INTO {TABLE}(client_id, active_count)
        SELECT client_id, count(*) FROM applications WHERE {ACTIVE} GROUP BY client_id""")
    # Один PK на клиента: атомарная резервация при вставке/реактивации/переносе.
    # Уже активные строки того же клиента могут продолжать обычный жизненный цикл.
    old_active = "OLD." + ACTIVE
    new_active = "NEW." + ACTIVE
    release = f"""DELETE FROM {TABLE} WHERE client_id = OLD.client_id AND active_count = 1;
        UPDATE {TABLE} SET active_count = active_count - 1
        WHERE client_id = OLD.client_id AND active_count > 1;"""
    # Удаление перед UPDATE выше оставляет счётчик >=1 и корректно сериализует
    # параллельное завершение нескольких legacy-заявок только после блокировки строки.
    if dialect == "postgresql":
        release = f"""PERFORM 1 FROM {TABLE} WHERE client_id = OLD.client_id FOR UPDATE;
        {release}"""
        op.execute(f"""CREATE FUNCTION application_admission_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF {new_active} THEN
                    INSERT INTO {TABLE} VALUES (NEW.client_id, 1);
                END IF;
                RETURN NEW;
            ELSIF TG_OP = 'DELETE' THEN
                IF {old_active} THEN
                    {release}
                END IF;
                RETURN OLD;
            END IF;
            IF ({new_active}) AND (NOT ({old_active}) OR NEW.client_id <> OLD.client_id) THEN
                INSERT INTO {TABLE} VALUES (NEW.client_id, 1);
            END IF;
            IF ({old_active}) AND (NOT ({new_active}) OR NEW.client_id <> OLD.client_id) THEN
                {release}
            END IF;
            RETURN NEW;
        END;
        $$""")
        op.execute("""CREATE TRIGGER application_guard_insert
            AFTER INSERT OR UPDATE OF client_id, status OR DELETE ON applications
            FOR EACH ROW EXECUTE FUNCTION application_admission_guard()""")
    else:
        def reserve(condition: str) -> str:
            # RAISE(ABORT) не позволяет INSERT OR IGNORE обойти защиту.
            return f"""SELECT RAISE(ABORT, 'active application already exists')
                WHERE ({condition}) AND EXISTS (SELECT 1 FROM {TABLE} WHERE client_id = NEW.client_id);
                INSERT INTO {TABLE}(client_id, active_count) SELECT NEW.client_id, 1 WHERE ({condition});"""

        added = f"({new_active}) AND (NOT ({old_active}) OR NEW.client_id <> OLD.client_id)"
        removed = f"({old_active}) AND (NOT ({new_active}) OR NEW.client_id <> OLD.client_id)"
        op.execute(f"""CREATE TRIGGER application_guard_insert AFTER INSERT ON applications
            WHEN {new_active} BEGIN {reserve(new_active)} END""")
        op.execute(f"""CREATE TRIGGER application_guard_update AFTER UPDATE OF client_id, status ON applications
            BEGIN
                {reserve(added)}
                DELETE FROM {TABLE} WHERE client_id = OLD.client_id AND active_count = 1 AND ({removed});
                UPDATE {TABLE} SET active_count = active_count - 1
                    WHERE client_id = OLD.client_id AND active_count > 1 AND ({removed});
            END""")
        op.execute(f"""CREATE TRIGGER application_guard_delete AFTER DELETE ON applications
            WHEN {old_active} BEGIN {release} END""")
    if not op.get_context().as_sql:
        # Только число групп в журнале миграции, без клиентских идентификаторов.
        groups = op.get_bind().execute(sa.text(
            f"SELECT count(*) FROM {TABLE} WHERE active_count > 1"
        )).scalar_one()
        print(f"Application admission guard installed; historical conflict groups preserved: {groups}", flush=True)


def uninstall() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP TRIGGER application_guard_insert ON applications")
        op.execute("DROP FUNCTION application_admission_guard()")
    else:
        for name in TRIGGERS:
            op.execute(f"DROP TRIGGER {name}")
    op.drop_table(TABLE)
