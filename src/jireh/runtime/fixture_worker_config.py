"""Explicit configuration for an offline fictional evidence writer only."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping
from uuid import UUID

from .config import RuntimeConfig, RuntimeConfigurationError, _required, read_runtime_config


SETTINGS_MODULE = "jireh.runtime.fixture_worker_settings"
SCOPE_SCHEMA = "jireh-offline-fixture-worker-v1"
MAX_SCOPE_BYTES = 16384
_SOURCE_ROOT = Path(__file__).resolve().parents[3]
_ROLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SCOPE_ERROR = "Worker scopes require a private external file containing exact fictional UUID scopes"
FORBIDDEN_ENV = (
    "JIREH_RESTRICTED_ACCEPTANCE", "JIREH_POSTGRES_CI_ONLY", "JIREH_POSTGRES_CI_PASSWORD",
    "JIREH_LOCAL_DEMO_ONLY", "JIREH_LOCAL_DEMO_DB", "JIREH_QUESTIONNAIRE_KEY_FILE",
    "JIREH_DOCUMENT_KEY_FILE", "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", "JIREH_DOCUMENT_ROOT",
    "JIREH_RESTRICTED_FIXTURES_FILE", "JIREH_RESTRICTED_FIXTURE_SCOPES",
)


@dataclass(frozen=True, slots=True)
class FixtureWorkerConfig:
    runtime: RuntimeConfig = field(repr=False)
    fixture_role: str
    migration_role: str
    journal_role: str
    customer_role: str
    operator_role: str
    scopes: tuple[tuple[UUID, UUID, UUID], ...] = field(repr=False)


def role_identifier(value):
    if (type(value) is not str or _ROLE.fullmatch(value) is None or value.startswith("pg_")
            or value in {"public", "postgres", "current_user", "session_user", "current_role", "jireh_ci"}):
        raise RuntimeConfigurationError("Explicit distinct application role identifiers are required")
    return value


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _constant(_value):
    raise ValueError()


def read_scopes(path):
    """Freeze an external process-owned scope list; never read financial keys."""
    try:
        path = Path(path)
        if not path.is_absolute() or path.is_symlink():
            raise ValueError()
        resolved = path.resolve(strict=True)
        if resolved.is_relative_to(_SOURCE_ROOT):
            raise ValueError()
        descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                    or not 0 < info.st_size <= MAX_SCOPE_BYTES):
                raise ValueError()
            raw = stream.read(MAX_SCOPE_BYTES + 1)
        if not 0 < len(raw) <= MAX_SCOPE_BYTES:
            raise ValueError()
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
        if (type(value) is not dict or set(value) != {"schema", "scopes"}
                or value["schema"] != SCOPE_SCHEMA or type(value["scopes"]) is not list
                or not 1 <= len(value["scopes"]) <= 100):
            raise ValueError()
        scopes = []
        for row in value["scopes"]:
            if type(row) is not list or len(row) != 3 or any(type(item) is not str for item in row):
                raise ValueError()
            parsed = tuple(UUID(item) for item in row)
            if any(not item.int or str(item) != raw for item, raw in zip(parsed, row, strict=True)):
                raise ValueError()
            scopes.append(parsed)
        if len(set(scopes)) != len(scopes):
            raise ValueError()
        return tuple(scopes)
    except (OSError, TypeError, ValueError, UnicodeError, RecursionError):
        raise RuntimeConfigurationError(_SCOPE_ERROR) from None


def read_fixture_worker_config(env: Mapping[str, str] | None = None):
    source = os.environ if env is None else env
    if (source.get("DJANGO_SETTINGS_MODULE") != SETTINGS_MODULE
            or source.get("JIREH_FIXTURE_WORKER") != "FICTIONAL-DATA-ONLY"):
        raise RuntimeConfigurationError("Explicit offline fictional worker settings and activation are required")
    if any(source.get(name) for name in FORBIDDEN_ENV):
        raise RuntimeConfigurationError("Worker activation cannot include CI, HTTP profiles, or financial keys/storage")
    runtime = read_runtime_config(source)
    if runtime.db_name in ("jireh_ci", "test_jireh_ci"):
        raise RuntimeConfigurationError("The worker requires a separately provisioned acceptance database")
    names = ("JIREH_FIXTURE_WORKER_ROLE", "JIREH_MIGRATION_ROLE", "JIREH_JOURNAL_ROLE",
             "JIREH_CUSTOMER_ROLE", "JIREH_OPERATOR_ROLE")
    roles = tuple(role_identifier(_required(source, name)) for name in names)
    if len(set(roles)) != len(roles) or runtime.db_user != roles[0]:
        raise RuntimeConfigurationError("Worker login must be distinct from HTTP, migration, and journal roles")
    return FixtureWorkerConfig(runtime, *roles,
        read_scopes(_required(source, "JIREH_FIXTURE_WORKER_SCOPES_FILE")))
