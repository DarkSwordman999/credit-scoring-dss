"""Launcher logic tests; Windows EXE packaging itself is not exercised here."""
import importlib.util
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
import uvicorn

from creditdss import __version__

spec = importlib.util.spec_from_file_location("creditdss_windows_launcher", Path(__file__).resolve().parents[2] / "packaging/windows/launcher.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


def test_reserve_skips_taken_port_and_holds_socket():
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        first = occupied.getsockname()[1]
        if first == 65535:
            return  # platform ephemeral upper edge; cannot choose a larger port
        with launcher._reserve_socket("127.0.0.1", first) as sock:
            assert first < sock.getsockname()[1] <= first + 99
            with socket.socket() as challenger:
                try:
                    challenger.bind(sock.getsockname())
                except OSError:
                    pass
                else:
                    raise AssertionError("selected port was not reserved")


def test_failed_or_unhealthy_server_is_not_opened(monkeypatch, capsys):
    server = SimpleNamespace(should_exit=False, started=True)
    monkeypatch.setattr(launcher, "_health_probe", lambda *_: False)
    assert not launcher._await_ready(server, "http://127.0.0.1:8000/", timeout=0.02, interval=0.005)
    server.should_exit = True
    monkeypatch.setattr(launcher.webbrowser, "open", lambda *_: (_ for _ in ()).throw(AssertionError("browser opened")))
    launcher._announce_ready(server, "http://127.0.0.1:8000/", True)
    assert "Браузер не открыт" in capsys.readouterr().out


def test_real_uvicorn_health_then_browser(monkeypatch):
    app = FastAPI()

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__}

    with launcher._reserve_socket("127.0.0.1", 0) as sock:
        port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}/"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        opened = []

        def open_browser(value):
            assert server.started and launcher._health_probe(url)
            opened.append(value)
            return True

        monkeypatch.setattr(launcher.webbrowser, "open", open_browser)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            assert launcher._await_ready(server, url, timeout=5.0, interval=0.01)
            launcher._announce_ready(server, url, True)
            assert opened == [url]
            launcher._announce_ready(server, url, False)
            assert opened == [url]
        finally:
            server.should_exit = True
            thread.join(5)
        assert not thread.is_alive()


def test_plain_http_probe_does_not_initialize_tls(monkeypatch):
    # The frozen build used to fail with FileNotFoundError in an unused SSL
    # trust store even though the application's HTTP endpoint returned 200.
    class Response:
        status = 200
        def read(self, size):
            return ('{"status":"ok","version":"%s"}' % __version__).encode()
        def close(self):
            pass
    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8000)
        def request(self, method, path):
            assert (method, path) == ("GET", "/api/health")
        def getresponse(self):
            return Response()
        def close(self):
            pass
    def no_tls(*args, **kwargs):
        raise FileNotFoundError("controlled unavailable CA store")
    monkeypatch.setattr(launcher.tls, "create_default_context", no_tls)
    monkeypatch.setattr(launcher, "HTTPConnection", Connection)
    assert launcher._health_probe("http://127.0.0.1:8000/")
    assert not launcher._health_probe("https://127.0.0.1:8000/", "missing-cert.pem")
