"""Командная строка: creditdss init-db | run | demo | create-user | scheduler | scoring | backup | restore | monitor"""
import argparse
import sys


def cmd_init_db(args) -> None:
    from . import db, migrate
    from .bootstrap import ensure_base
    migrate.upgrade()
    with db.session() as s:
        for line in ensure_base(s, args.admin_password):
            print("  ·", line)
    print("БД готова:", _safe_url())


def cmd_run(args) -> None:
    import uvicorn
    from .config import get_settings
    if not get_settings().public_read_only:
        cmd_init_db(argparse.Namespace(admin_password="admin"))
    ssl = get_settings().ssl
    entry = "/api/public-demo" if get_settings().public_read_only else "/api/docs"
    print(f"СППР «Кредитный скоринг»: {'https' if ssl else 'http'}://{args.host}:{args.port}/   (API: {entry})")
    uvicorn.run("creditdss.main:app", host=args.host, port=args.port, log_level="info", access_log=False, timeout_keep_alive=get_settings().timeout_keep_alive,
                proxy_headers=True, forwarded_allow_ips=get_settings().forwarded_allow_ips, **ssl)


def cmd_scoring(args) -> None:
    import uvicorn
    from .config import get_settings
    print(f"Сервис скоринга: http://{args.host}:{args.port}/score")
    uvicorn.run("creditdss.scoring_service:app", host=args.host, port=args.port, log_level="info", access_log=False, timeout_keep_alive=get_settings().timeout_keep_alive,
                proxy_headers=True, forwarded_allow_ips=get_settings().forwarded_allow_ips)


def cmd_create_user(args) -> None:
    from . import db
    from .models import ROLES, User
    from .security import hash_password
    if args.role not in ROLES:
        sys.exit(f"роль: одна из {', '.join(ROLES)}")
    with db.session() as s:
        if s.query(User).filter(User.login == args.login).first():
            sys.exit("такой логин уже есть")
        s.add(User(login=args.login, full_name=args.name or args.login, role=args.role, limit_amount=args.limit,
                   password_hash=hash_password(args.password)))
        s.commit()
    print("создан", args.login)


def cmd_demo(args) -> None:
    import time
    from . import db, migrate
    from .demo import DEMO_PASSWORD, generate, reset
    from .config import get_settings
    if get_settings().environment.lower() == "production":
        raise SystemExit("Демо-данные запрещены в production")
    t0 = time.time()
    migrate.upgrade()
    s = db.session()
    if args.reset:
        reset(s)
        s = db.session()
    try:
        r = generate(s, months=args.months, log=lambda m: print("  ·", m, flush=True))
    except RuntimeError as e:
        sys.exit(str(e))
    finally:
        s.close()
    v1 = r["v1"]
    print(f"Демо-данные загружены за {time.time() - t0:.0f} с: заявок {r['applications']}, кредитов {r['loans']}.")
    print(f"Методика v1 на истории: ROC AUC {v1['auc']:.3f}, Gini {v1['gini']:.3f}.")
    print(f"Пользователи: admin/admin и officer, underwriter, underwriter2, head, analyst — пароль «{DEMO_PASSWORD}»")


def cmd_scheduler(args) -> None:
    from .scheduler import run_forever
    run_forever()


def cmd_backup(args) -> None:
    from .services import backup
    print("резервная копия только БД (без вложений):", backup.make())


def cmd_restore(args) -> None:
    from .errors import DomainError
    from .services import backup
    try:
        src = backup.resolve(args.file)
    except DomainError as e:
        sys.exit(str(e))
    print(f"Восстановление БД {_safe_url()} из копии {src}.")
    print("Все изменения после создания копии будут потеряны. Программа и планировщик должны быть остановлены.")
    if not args.yes:
        try:
            ans = input("Продолжить? [д/Н]: ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("д", "да", "y", "yes"):
            sys.exit("отменено")
    try:
        safety = backup.restore(src)
    except DomainError as e:
        sys.exit(f"ошибка: {e}")
    print("БД восстановлена. Состояние до восстановления сохранено в", safety)


def cmd_backup_bundle(args) -> None:
    from datetime import datetime
    from pathlib import Path
    from .config import get_settings
    from .errors import DomainError
    from .services import backup_bundle
    st = get_settings()
    if st.public_read_only:
        sys.exit("Резервирование запрещено в публичной витрине")
    output = Path(args.output) if args.output else (
        st.backup_dir / "bundles" / f"creditdss-bundle-{datetime.now():%Y%m%d-%H%M%S-%f}.zip")
    try:
        m = backup_bundle.make_bundle(st.db_url, st.documents_dir, output, quiesced=args.quiesced)
    except DomainError as exc:
        sys.exit(str(exc))
    print(f"Полный комплект: {output}; документов: {m['table_counts']['documents']}; контрольные суммы проверены.")


def cmd_verify_bundle(args) -> None:
    from pathlib import Path
    from .errors import DomainError
    from .services import backup_bundle
    try:
        m = backup_bundle.verify_bundle(Path(args.file))
    except DomainError as exc:
        sys.exit(str(exc))
    print(f"Опись и SHA-256 проверены: {m['database_kind']}; документов: {m['table_counts']['documents']}. "
          "Полноту БД удостоверяет отдельное пробное восстановление.")


def cmd_restore_bundle(args) -> None:
    import os
    import json
    from pathlib import Path
    from .config import get_settings
    from .errors import DomainError
    from .services import backup_bundle
    st = get_settings()
    if st.public_read_only:
        sys.exit("Восстановление запрещено в публичной витрине")
    target = Path(args.target_data_dir).absolute()
    if target.resolve().is_relative_to(st.data_dir.resolve()):
        sys.exit("Целевой каталог должен находиться вне текущей директории данных")
    if not args.isolated:
        sys.exit("Подтвердите --isolated: новый каталог и, для PostgreSQL, новая пустая БД без других писателей")
    try:
        result = backup_bundle.restore_bundle(Path(args.file), target, postgres_url=(
            os.environ.get("CREDITDSS_RESTORE_DATABASE_URL") if args.postgresql else None), upgrade=not args.no_upgrade)
    except DomainError as exc:
        sys.exit(str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print("Проверенное восстановление в изолированное место завершено; рабочая БД не переключена.")


def cmd_monitor(args) -> None:
    from . import db
    from .services import methodology
    with db.session() as s:
        rep = methodology.monitor(s, args.period or methodology.previous_month())
        s.commit()
        print(f"{rep.period}: PSI {rep.psi}, Gini {rep.gini}; оповещения: {'; '.join(rep.alerts) or 'нет'}")


def cmd_verify_audit(args) -> None:
    import json
    from . import db, audit_chain
    try:
        with db.engine().connect() as conn:
            result = audit_chain.verify(conn, anchor_count=args.anchor_count, anchor_sha256=args.anchor_sha256)
    except ValueError:
        raise SystemExit("Некорректная внешняя контрольная точка (данные не выводятся)") from None
    print(json.dumps(result, sort_keys=True))
    if not result["valid"]:
        raise SystemExit(1)


def _safe_url() -> str:
    from .config import get_settings
    url = get_settings().db_url
    if "@" in url:
        head, tail = url.split("@", 1)
        url = head.split("://")[0] + "://***@" + tail
    return url


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="creditdss", description="СППР «Кредитный скоринг»")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("init-db", help="создать или обновить схему БД, завести администратора")
    a.add_argument("--admin-password", default="admin")
    a.set_defaults(func=cmd_init_db)

    a = sub.add_parser("run", help="запустить веб-сервер")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8000)
    a.set_defaults(func=cmd_run)

    a = sub.add_parser("scoring", help="запустить сервис скоринга отдельным процессом")
    a.add_argument("--host", default="127.0.0.1")
    a.add_argument("--port", type=int, default=8001)
    a.set_defaults(func=cmd_scoring)

    a = sub.add_parser("create-user", help="добавить пользователя")
    a.add_argument("login")
    a.add_argument("password")
    a.add_argument("role")
    a.add_argument("--name", default="")
    a.add_argument("--limit", type=float, default=None, help="лимит полномочий, руб.")
    a.set_defaults(func=cmd_create_user)

    a = sub.add_parser("demo", help="загрузить демонстрационные данные (в пустую БД)")
    a.add_argument("--reset", action="store_true", help="сначала удалить все данные")
    a.add_argument("--months", type=int, default=30, help="глубина истории, мес.")
    a.set_defaults(func=cmd_demo)

    sub.add_parser("scheduler", help="планировщик задач отдельным процессом").set_defaults(func=cmd_scheduler)
    sub.add_parser("backup", help="резервная копия БД").set_defaults(func=cmd_backup)
    a = sub.add_parser("restore", help="восстановить БД из резервной копии")
    a.add_argument("file", help="имя копии из папки backup или путь к файлу")
    a.add_argument("--yes", action="store_true", help="не спрашивать подтверждение")
    a.set_defaults(func=cmd_restore)
    a = sub.add_parser("backup-bundle", help="полный офлайн-комплект БД и вложений")
    a.add_argument("--quiesced", action="store_true", help="подтверждение остановки всех писателей")
    a.add_argument("--output", help="новый ZIP; по умолчанию data/backup/bundles/")
    a.set_defaults(func=cmd_backup_bundle)
    a = sub.add_parser("verify-bundle", help="проверить опись и SHA-256 полного комплекта")
    a.add_argument("file")
    a.set_defaults(func=cmd_verify_bundle)
    a = sub.add_parser("restore-bundle", help="восстановить полный комплект в изолированное новое место")
    a.add_argument("file")
    a.add_argument("--target-data-dir", required=True, help="новый каталог вне рабочей директории данных")
    a.add_argument("--isolated", action="store_true", help="подтверждение изоляции и отсутствия писателей")
    a.add_argument("--postgresql", action="store_true", help="использовать CREDITDSS_RESTORE_DATABASE_URL")
    a.add_argument("--no-upgrade", action="store_true", help="восстановить точную старую схему без миграции")
    a.set_defaults(func=cmd_restore_bundle)
    a = sub.add_parser("monitor", help="рассчитать мониторинг методики за месяц")
    a.add_argument("period", nargs="?", help="ГГГГ-ММ, по умолчанию прошлый месяц")
    a.set_defaults(func=cmd_monitor)

    a = sub.add_parser("verify-audit", help="проверить цепочку новых событий без вывода ПДн")
    a.add_argument("--anchor-count", type=int, help="число событий на внешней контрольной точке")
    a.add_argument("--anchor-sha256", help="независимо сохранённый head_sha256 контрольной точки")
    a.set_defaults(func=cmd_verify_audit)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
