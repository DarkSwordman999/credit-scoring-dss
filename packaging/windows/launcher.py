"""СППР «Кредитный скоринг» для Windows: запуск без установки.

КредитныйСкоринг.exe            — подготовить БД (data\\creditdss.db рядом с программой), запустить сервер, открыть браузер;
КредитныйСкоринг.exe demo       — загрузить демонстрационные данные (в пустую БД);
КредитныйСкоринг.exe <команда>  — любая команда creditdss (init-db, backup, create-user, monitor, …).
"""
import json
from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import os
import socket
import ssl as tls
import sys
import threading
import time
import webbrowser
from urllib.parse import urlsplit


def _reserve_socket(host: str, initial_port: int) -> socket.socket:
    """Reserve now and pass the SAME socket to uvicorn, avoiding bind races."""
    if not 0 <= initial_port <= 65535:
        raise OSError("Недопустимый порт")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    for port in range(initial_port, min(initial_port + 100, 65536)):
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((host, port))
            return s
        except OSError:
            s.close()
    raise OSError("Не найден доступный порт в пределах 100 попыток")


def _health_probe(url: str, certfile: str | None = None) -> bool:
    from creditdss import __version__
    try:
        # HTTPConnection is direct and does not initialize unrelated HTTPS
        # handlers/certificate stores. urllib.build_opener did that even for
        # HTTP and failed in an otherwise healthy frozen PyInstaller build.
        target = urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname or target.port is None:
            return False
        if target.scheme == "https":
            # Keep full TLS and hostname verification for HTTPS, using the
            # configured certificate trust only for this local probe.
            context = tls.create_default_context(cafile=certfile)
            connection = HTTPSConnection(target.hostname, target.port, timeout=0.8, context=context)
        else:
            connection = HTTPConnection(target.hostname, target.port, timeout=0.8)
        with closing(connection):
            connection.request("GET", target.path.rstrip("/") + "/api/health")
            with closing(connection.getresponse()) as response:
                obj = json.loads(response.read(4096))
                return response.status == 200 and obj.get("status") == "ok" and obj.get("version") == __version__
    except (OSError, ValueError, AttributeError, HTTPException):
        return False


def _await_ready(server, url: str, certfile: str | None = None, timeout: float = 60.0,
                 interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not server.should_exit:
        if server.started and _health_probe(url, certfile):
            return True
        time.sleep(interval)
    return False


def _announce_ready(server, url: str, open_browser: bool, certfile: str | None = None) -> None:
    if not _await_ready(server, url, certfile):
        print("Сервер не подтвердил готовность за 60 секунд или завершил запуск с ошибкой. "
              "Браузер не открыт; проверьте журнал, БД и сертификат HTTPS.", flush=True)
        return
    print(f"\nСППР «Кредитный скоринг» работает: {url}\nНе закрывайте это окно, пока работаете с программой.\n", flush=True)
    if open_browser and not webbrowser.open(url):
        print(f"Не удалось автоматически открыть браузер. Откройте {url} вручную.", flush=True)


def _ask_demo() -> bool:
    from creditdss import db
    from creditdss.models import Application
    with db.session() as s:
        if s.query(Application).count() > 0:
            return False
    try:
        ans = input("База пуста. Загрузить демонстрационные данные (около минуты)? [Д/н]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("", "д", "да", "y", "yes")


def main() -> None:
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    from creditdss.cli import main as cli
    args = sys.argv[1:]
    if args:
        cli(args)
        return
    from creditdss.config import get_settings
    st = get_settings()
    if not st.public_read_only:
        cli(["init-db"])
        if _ask_demo():
            cli(["demo"])
    try:
        sock = _reserve_socket(st.host, st.port)
    except OSError:
        raise SystemExit("Не удалось выбрать локальный порт. Проверьте CREDITDSS_HOST и CREDITDSS_PORT.") from None
    with sock:
        port = sock.getsockname()[1]
        ssl = st.ssl
        browser_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(st.host, st.host)
        if ":" in browser_host:
            browser_host = f"[{browser_host}]"
        url = f"{'https' if ssl else 'http'}://{browser_host}:{port}/"
        print("Запуск сервера; ожидается подтверждение готовности…", flush=True)
        import uvicorn
        from creditdss.main import app
        server = uvicorn.Server(uvicorn.Config(app, host=st.host, port=port, log_level="warning", **ssl))
        threading.Thread(target=_announce_ready, args=(server, url, not st.no_browser,
                         ssl.get("ssl_certfile")), daemon=True).start()
        server.run(sockets=[sock])


if __name__ == "__main__":
    main()
