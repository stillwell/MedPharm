# MedPharm ERP - Copyright (C) 2026 Enlightec Ltd.
# Licensed under the GNU General Public License v3.0 or later.
"""Security configuration loader. Validates HIPAA-relevant env vars at boot."""

import logging
import os
import secrets
import tempfile
from dataclasses import dataclass, field


DEFAULT_JWT_SECRET = "medpharm-dev-secret-change-in-production"

# Secret values that have been published in this repository (source code,
# launch scripts, compose files). A secret equal to one of these is public,
# so it is treated as if it were not set at all.
PUBLIC_PLACEHOLDER_SECRETS = frozenset({
    DEFAULT_JWT_SECRET,
    "dev-secret-do-not-use-in-production",
    "change-this-in-production",
})

_log = logging.getLogger("medpharm.security")

# Idle sign-out after 15 minutes, per HIPAA auto-logoff guidance.
DEFAULT_IDLE_TIMEOUT_SECONDS = 900
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SecurityConfigError(RuntimeError):
    pass


@dataclass
class SecurityConfig:
    jwt_secret: str
    flask_secret: str
    field_encryption_key: str
    token_expiry_seconds: int = 86400
    refresh_expiry_seconds: int = 604800
    # 15 min, per HIPAA auto-logoff guidance. 0 turns idle sign-out off;
    # the absolute session lifetime cap still applies.
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS
    lockout_threshold: int = 5
    lockout_window_seconds: int = 900          # count failures in a 15-min window
    lockout_duration_seconds: int = 1800       # 30-min lockout after threshold
    password_min_length: int = 12
    password_history: int = 5
    password_max_age_days: int = 90
    require_mfa_for_staff: bool = False
    require_tls: bool = True
    hsts_max_age: int = 31536000
    cors_origins: str = ""
    environment: str = "development"
    allowed_hosts: list = field(default_factory=list)
    # Hard ceiling on a single session's lifetime, regardless of activity.
    # 0 means "8 × idle_timeout_seconds" — the historical default — or
    # 8 × the default idle timeout (2 h) when idle sign-out is off.
    absolute_session_lifetime_seconds: int = 0
    # Strict CSP drops 'unsafe-inline' for scripts; opt-in because it
    # requires every inline <script> in the templates to be moved out.
    strict_csp: bool = False
    # Default per-IP rate limit for unauthenticated endpoints.
    rate_limit_per_minute: int = 60

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in ("production", "prod")


def _env(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    if val is None:
        return None
    return val.strip() or None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_seconds(name: str, default: int) -> int:
    """A duration in whole seconds, 0 or more. A blank, non-numeric or
    negative value is a mistake, so it falls back to the default (with a
    warning) rather than being used as-is."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        _log.warning("%s=%r is not a whole number of seconds; using %d.",
                     name, raw, default)
        return default
    if value < 0:
        _log.warning("%s=%d is negative; using %d.", name, value, default)
        return default
    return value


def idle_timeout_from_env() -> int:
    """MEDPHARM_IDLE_TIMEOUT in seconds. 0 turns idle sign-out off (the
    portal and the desktop app both read it this way); a blank, negative or
    non-numeric value means the default, 900 seconds (15 minutes)."""
    return _env_seconds("MEDPHARM_IDLE_TIMEOUT", DEFAULT_IDLE_TIMEOUT_SECONDS)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def secrets_dir() -> str:
    """Folder for secrets MedPharm generates on first run.

    MEDPHARM_SECRETS_DIR wins; otherwise the folder that holds the SQLite
    database (MEDPHARM_DB_PATH), which is the persistent volume in the Docker
    images; otherwise <project>/data, which install.sh creates and .gitignore
    excludes.
    """
    explicit = _env("MEDPHARM_SECRETS_DIR")
    if explicit:
        return explicit
    db_path = _env("MEDPHARM_DB_PATH")
    if db_path:
        return os.path.dirname(os.path.abspath(db_path))
    return os.path.join(_PROJECT_ROOT, "data")


def load_or_create_secret(filename: str, generate) -> str:
    """Return the secret stored in secrets_dir()/filename, creating it with
    generate() on first use. Creation is atomic, so several processes (for
    example gunicorn workers) starting together all end up with the same
    value. If the folder can't be written, a random per-process secret is
    returned so the app still starts, and a warning is logged."""
    folder = secrets_dir()
    path = os.path.join(folder, filename)
    try:
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log.warning("Could not read %s (%s); using a temporary secret.", path, exc)
        return generate()

    tmp = None
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        value = generate()
        fd, tmp = tempfile.mkstemp(prefix=f".{filename}.", dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        os.chmod(tmp, 0o600)
        os.link(tmp, path)          # fails if another process got there first
        _log.warning("Generated %s. Keep it with your backups.", path)
        return value
    except FileExistsError:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as exc:
        _log.warning(
            "Could not save a generated secret to %s (%s). Using a temporary "
            "one for this process; set MEDPHARM_SECRETS_DIR to a writable "
            "folder to keep it across restarts.", path, exc)
        return generate()
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _configured_jwt_secret() -> str | None:
    """MEDPHARM_JWT_SECRET, unless it is unset or a published placeholder."""
    value = _env("MEDPHARM_JWT_SECRET")
    if value in PUBLIC_PLACEHOLDER_SECRETS:
        _log.warning("MEDPHARM_JWT_SECRET is a published placeholder; ignoring it.")
        return None
    return value


_JWT_SECRET: str | None = None


def resolve_jwt_secret() -> str:
    """The secret that signs API tokens: MEDPHARM_JWT_SECRET when it is set to
    a real value, otherwise a random secret generated once per install."""
    global _JWT_SECRET
    if _JWT_SECRET is None:
        _JWT_SECRET = _configured_jwt_secret() or load_or_create_secret(
            ".jwt_secret", lambda: secrets.token_urlsafe(48))
    return _JWT_SECRET


def load_security_config() -> SecurityConfig:
    env = (_env("MEDPHARM_ENV") or _env("FLASK_ENV") or "development").lower()

    jwt_secret = resolve_jwt_secret()
    flask_secret = _env("MEDPHARM_SECRET_KEY")
    if not flask_secret or flask_secret in PUBLIC_PLACEHOLDER_SECRETS:
        flask_secret = load_or_create_secret(".flask_secret", lambda: secrets.token_hex(32))
    field_key = _env("MEDPHARM_FIELD_KEY") or ""

    cfg = SecurityConfig(
        jwt_secret=jwt_secret,
        flask_secret=flask_secret,
        field_encryption_key=field_key,
        token_expiry_seconds=_env_int("MEDPHARM_TOKEN_EXPIRY", 86400),
        refresh_expiry_seconds=_env_int("MEDPHARM_REFRESH_EXPIRY", 604800),
        idle_timeout_seconds=idle_timeout_from_env(),
        lockout_threshold=_env_int("MEDPHARM_LOCKOUT_THRESHOLD", 5),
        lockout_window_seconds=_env_int("MEDPHARM_LOCKOUT_WINDOW", 900),
        lockout_duration_seconds=_env_int("MEDPHARM_LOCKOUT_DURATION", 1800),
        password_min_length=_env_int("MEDPHARM_PWD_MIN_LEN", 12),
        password_history=_env_int("MEDPHARM_PWD_HISTORY", 5),
        password_max_age_days=_env_int("MEDPHARM_PWD_MAX_AGE_DAYS", 90),
        require_mfa_for_staff=_env_bool("MEDPHARM_REQUIRE_MFA", False),
        require_tls=_env_bool("MEDPHARM_REQUIRE_TLS", True),
        hsts_max_age=_env_int("MEDPHARM_HSTS_MAX_AGE", 31536000),
        cors_origins=_env("MEDPHARM_CORS_ORIGINS") or "",
        environment=env,
        allowed_hosts=(_env("MEDPHARM_ALLOWED_HOSTS") or "").split(","),
        absolute_session_lifetime_seconds=_env_seconds(
            "MEDPHARM_ABSOLUTE_SESSION_LIFETIME", 0),
        strict_csp=_env_bool("MEDPHARM_STRICT_CSP", False),
        rate_limit_per_minute=_env_int("MEDPHARM_RATE_LIMIT_PER_MIN", 60),
    )
    return cfg


def require_production_secrets(cfg: SecurityConfig) -> list[str]:
    """
    Return a list of validation errors when running in production mode without
    proper secrets configured. Callers decide whether to abort or warn.
    """
    errors: list[str] = []
    if _configured_jwt_secret() is None:
        errors.append(
            "MEDPHARM_JWT_SECRET is not set, so a generated per-host secret "
            "is in use. Set a cryptographically random 32+ byte secret, shared "
            "by every API host, before production."
        )
    if not cfg.field_encryption_key:
        errors.append(
            "MEDPHARM_FIELD_KEY is not set. Generate one with "
            "`python -m security.encryption generate-key` and store it "
            "in your secret manager."
        )
    if cfg.cors_origins.strip() == "*":
        errors.append(
            "MEDPHARM_CORS_ORIGINS=* is not safe for production. Pin to "
            "your patient-portal and client origins."
        )
    if not cfg.require_tls:
        errors.append(
            "MEDPHARM_REQUIRE_TLS is disabled. PHI transmission security "
            "requires TLS in production."
        )
    return errors
