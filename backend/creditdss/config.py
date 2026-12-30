"""Настройки системы: переменные окружения с префиксом CREDITDSS_ или файл .env."""
import os
import secrets
import sys
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator
from .http_security import DEFAULT_CSP

_WEAK_SECRETS = {"change-me", "длинная-случайная-строка-для-подписи-токенов"}
_secret_cache: dict[Path, str] = {}


def _default_data_dir() -> Path:
    # в собранной Windows-версии данные лежат рядом с exe, иначе — в backend/data
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data"
    return Path(__file__).resolve().parent.parent / "data"


def _env_files() -> tuple[str, ...]:
    if getattr(sys, "frozen", False):
        return (str(Path(sys.executable).resolve().parent / ".env"), ".env")
    return (".env",)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CREDITDSS_", env_file=_env_files(), extra="ignore", hide_input_in_errors=True)

    data_dir: Path = _default_data_dir()
    # postgresql+psycopg://user:pass@host:5432/credit_db  или sqlite:///путь.db
    database_url: str = ""
    # ключ подписи токенов входа; не задан — создаётся случайный и хранится в data/secret.key
    secret_key: str = ""
    token_hours: int = 12

    # сервис скоринга (А-1, И-2): пусто — расчёт в этом же процессе; иначе адрес сервиса, например http://scoring:8001
    scoring_url: str = ""
    scoring_timeout: float = 10.0
    scoring_batch_workers: int = Field(default=4, ge=1, le=8)
    # Opt-in durable scoring queue; local/synchronous behavior is unchanged by default.
    scoring_deferred_enabled: bool = False
    scoring_job_max_pending: int = Field(default=256, ge=1, le=10000)
    # ключ, которым основной сервер подписывает запросы к сервису скоринга (заголовок X-Service-Key)
    scoring_key: str = ""

    # ключ, с которым АБС передаёт сведения об обслуживании кредитов (заголовок X-API-Key)
    integration_allowed_origins: str = ""  # comma-separated operator-managed HTTPS origins
    abs_api_key: str = "abs-demo-key"

    # вход через службу каталогов (В-1): пусто — только локальные учётные записи
    ldap_url: str = ""            # ldap://dc.bank.local
    ldap_domain: str = ""         # BANK — вход как BANK\login
    ldap_timeout: int = 5

    # максимальный размер прикрепляемого файла, МБ (П-3)
    max_upload_mb: int = 20

    # HTTPS прямо в сервере (Б-1): сертификат и закрытый ключ в формате PEM
    ssl_certfile: str = ""
    ssl_keyfile: str = ""

    host: str = "127.0.0.1"
    port: int = 8000
    no_browser: bool = False

    # Separate anonymous public showcase; never mounts the operational API or its database.
    public_read_only: bool = False
    scheduler_enabled: bool = True
    timezone: str = "Europe/Moscow"
    cors_origins: str = ""
    environment: str = Field(default_factory=lambda: os.getenv("ENV", "development"))
    hsts_enabled: bool | None = None  # None: enabled in production only
    csp_policy: str = DEFAULT_CSP
    forwarded_allow_ips: str = "127.0.0.1"
    timeout_keep_alive: int = Field(default=65, ge=1, le=300)
    statement_timeout_ms: int = Field(default=30000, ge=1000, le=300000)
    rate_limit_enabled: bool = True
    rate_limit_ordinary: int = Field(default=60, ge=1, le=10000)
    rate_limit_auth: int = Field(default=10, ge=1, le=1000)
    rate_limit_heavy: int = Field(default=30, ge=1, le=5000)
    rate_limit_redis_url: str = ""  # Render Key Value URL, never commit it

    @model_validator(mode="after")
    def production_secrets(self):
        if self.public_read_only:
            self.scheduler_enabled = False
            self.ldap_url = ""
            self.abs_api_key = ""
            self.scoring_url = ""
            self.scoring_deferred_enabled = False
            return self
        if self.environment.lower() != "production":
            return self
        if not self.secret_key or self.secret_key in _WEAK_SECRETS or len(self.secret_key) < 32:
            raise ValueError("Production requires a unique secret key of at least 32 characters")
        if self.abs_api_key.endswith("-demo-key"):
            self.abs_api_key = ""
        return self

    @property
    def use_hsts(self) -> bool:
        return self.hsts_enabled if self.hsts_enabled is not None else self.environment.lower() == "production"

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'creditdss.db').as_posix()}"

    @property
    def token_secret(self) -> str:
        """Ключ подписи токенов (Б-1). Без CREDITDSS_SECRET_KEY создаётся один раз и хранится в data/secret.key."""
        if self.secret_key and self.secret_key not in _WEAK_SECRETS:
            return self.secret_key
        path = self.data_dir / "secret.key"
        cached = _secret_cache.get(path)
        if cached:
            return cached
        self.ensure_dirs()
        try:
            with open(path, "x", encoding="ascii") as f:
                f.write(secrets.token_urlsafe(48))
        except FileExistsError:
            pass
        key = path.read_text(encoding="ascii").strip()
        if not key:
            raise RuntimeError(f"Пустой файл ключа {path}: удалите его, ключ создастся заново")
        _secret_cache[path] = key
        return key

    @property
    def ssl(self) -> dict:
        if not self.ssl_certfile:
            return {}
        return {"ssl_certfile": self.ssl_certfile, "ssl_keyfile": self.ssl_keyfile or None}

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backup"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.documents_dir, self.backup_dir, self.outbox_dir):
            os.makedirs(d, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
