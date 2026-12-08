"""Explicit fictional acceptance configuration; not evidence of a working target."""
from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jireh.schools.school_setup_preflight import (
    SchoolSetupCandidate, SchoolSetupPreflightError, validate_school_setup_candidate,
)
from .config import RuntimeConfig, RuntimeConfigurationError, _host, _required, read_runtime_config
from .restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX


FIXTURE_MODE = "FICTIONAL-DATA-ONLY"
DURABLE_CUSTOMER_MODE = "DURABLE-SYNTHETIC-ONLY"

SETTINGS_MODULES = {
    "customer": "jireh.runtime.restricted_settings",
    "operator": "jireh.runtime.restricted_operator_settings",
}
URLCONFS = {
    "customer": "jireh.runtime.restricted_urls",
    "operator": "jireh.runtime.restricted_operator_urls",
}
_ROLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SOURCE_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class RestrictedRuntimeConfig:
    surface: str
    runtime: RuntimeConfig = field(repr=False)
    origin: str
    rp_id: str
    other_origin: str
    migration_role: str
    journal_role: str
    fixture_scopes: tuple = ()
    fixture_manifest: bytes | None = field(default=None, repr=False)
    questionnaire_key: bytes | None = field(default=None, repr=False)
    document_key: bytes | None = field(default=None, repr=False)
    document_root: str | None = None
    clamd_socket: str | None = None
    clamd_host: str | None = None
    clamd_port: int | None = None
    operator_ids: tuple[int, ...] = ()
    preparation: tuple[int, SchoolSetupCandidate] | None = None
    provisioner_role: str | None = None
    durable_scope: bool = False


def _origin(source, name):
    value = _required(source, name)
    try:
        parts = urlsplit(value)
        host = _host(parts.hostname or "", name)
        if parts.port is not None:
            raise ValueError()
    except ValueError:
        raise RuntimeConfigurationError(f"{name} requires an exact HTTPS hostname origin") from None
    if "." not in host or value != f"https://{host}":
        raise RuntimeConfigurationError(f"{name} requires an exact HTTPS hostname origin")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return value, host
    raise RuntimeConfigurationError(f"{name} requires a DNS hostname for WebAuthn")


def _external_path(source, name):
    path = Path(_required(source, name))
    try:
        if not path.is_absolute() or path.is_symlink():
            raise OSError()
        resolved = path.resolve(strict=True)
        if resolved.is_relative_to(_SOURCE_ROOT):
            raise OSError()
    except OSError:
        raise RuntimeConfigurationError(f"{name} requires an existing external absolute path") from None
    return resolved


def _private_key(source, name):
    path = _external_path(source, name)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600)
                    or metadata.st_size != 32):
                raise OSError()
            key = stream.read(33)
        if len(key) != 32:
            raise OSError()
    except OSError:
        raise RuntimeConfigurationError(f"{name} requires a private process-owned 32-byte key file") from None
    return path, key


def _json(source, name, maximum=16384):
    value = _required(source, name)
    if len(value) > maximum:
        raise RuntimeConfigurationError(f"{name} exceeds its configuration limit")
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        raise RuntimeConfigurationError(f"{name} requires valid JSON") from None


def _scopes(source):
    name = "JIREH_RESTRICTED_FIXTURE_SCOPES"
    raw = _json(source, name)
    if type(raw) is not list or not 0 < len(raw) <= 100:
        raise RuntimeConfigurationError(f"{name} requires 1 to 100 exact fixture scopes")
    scopes = []
    try:
        for scope in raw:
            if type(scope) is not list or len(scope) != 3 or any(type(value) is not str for value in scope):
                raise ValueError()
            parsed = tuple(UUID(value) for value in scope)
            if any(not identifier.int or str(identifier) != value for identifier, value in zip(parsed, scope)):
                raise ValueError()
            scopes.append(parsed)
        if len(set(scopes)) != len(scopes):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise RuntimeConfigurationError(f"{name} requires unique canonical nonzero UUID triples") from None
    return tuple(scopes)


def _scanner(source):
    if source.get("JIREH_CLAMD_UNIX_SOCKET"):
        if source.get("JIREH_CLAMD_HOST") or source.get("JIREH_CLAMD_PORT"):
            raise RuntimeConfigurationError("Configure exactly one local ClamAV endpoint")
        path = _external_path(source, "JIREH_CLAMD_UNIX_SOCKET")
        if len(str(path)) > 103 or not stat.S_ISSOCK(path.stat().st_mode):
            raise RuntimeConfigurationError("JIREH_CLAMD_UNIX_SOCKET requires an existing Unix socket")
        return str(path), None, None
    host = _required(source, "JIREH_CLAMD_HOST")
    port = _required(source, "JIREH_CLAMD_PORT")
    try:
        if not ipaddress.ip_address(host).is_loopback or not port.isascii() or not port.isdecimal():
            raise ValueError()
        number = int(port)
        if not 1 <= number <= 65535:
            raise ValueError()
    except ValueError:
        raise RuntimeConfigurationError("ClamAV requires a literal loopback address and valid port") from None
    return None, host, number


def read_restricted_config(*, surface: str, env: Mapping[str, str] | None = None) -> RestrictedRuntimeConfig:
    source = os.environ if env is None else env
    mode = source.get("JIREH_RESTRICTED_ACCEPTANCE")
    durable = surface == "customer" and mode == DURABLE_CUSTOMER_MODE
    if surface not in SETTINGS_MODULES or (mode != FIXTURE_MODE and not durable):
        raise RuntimeConfigurationError("Explicit restricted fictional acceptance is required")
    if source.get("DJANGO_SETTINGS_MODULE") not in (None, SETTINGS_MODULES[surface]):
        raise RuntimeConfigurationError("Restricted acceptance requires its own settings module")
    if any(source.get(name) for name in (
        "JIREH_POSTGRES_CI_ONLY", "JIREH_POSTGRES_CI_PASSWORD", "JIREH_LOCAL_DEMO_ONLY", "JIREH_LOCAL_DEMO_DB",
    )):
        raise RuntimeConfigurationError("CI and disposable demo activation are forbidden")
    runtime = read_runtime_config(source)
    if runtime.db_name in ("jireh_ci", "test_jireh_ci") or runtime.db_user == "jireh_ci":
        raise RuntimeConfigurationError("A separately provisioned acceptance database and login are required")
    if durable != runtime.db_user.startswith(DURABLE_CUSTOMER_ROLE_PREFIX):
        raise RuntimeConfigurationError("Durable customer mode and dedicated database login must agree")
    customer = _origin(source, "JIREH_RESTRICTED_CUSTOMER_ORIGIN")
    operator = _origin(source, "JIREH_RESTRICTED_OPERATOR_ORIGIN")
    if customer == operator:
        raise RuntimeConfigurationError("Customer and operator origins must be distinct")
    (origin, rp_id), (other_origin, _) = (customer, operator) if surface == "customer" else (operator, customer)
    if runtime.allowed_hosts != (rp_id,):
        raise RuntimeConfigurationError("JIREH_ALLOWED_HOSTS must equal this profile's single RP hostname")
    migration_role = _required(source, "JIREH_MIGRATION_ROLE")
    journal_role = _required(source, "JIREH_JOURNAL_ROLE")
    from .fixture_worker_config import role_identifier

    provisioner_role = role_identifier(_required(source, "JIREH_PROVISIONER_ROLE"))
    roles = (runtime.db_user, migration_role, journal_role, provisioner_role)
    if len(set(roles)) != 4 or any(_ROLE.fullmatch(role) is None for role in roles):
        raise RuntimeConfigurationError("Runtime, migration, journal and provisioner roles must be distinct explicit identifiers")
    common = dict(surface=surface, runtime=runtime, origin=origin, rp_id=rp_id, other_origin=other_origin,
                  migration_role=migration_role, journal_role=journal_role, provisioner_role=provisioner_role)
    if surface == "customer":
        from .restricted_fixtures import read_fixture_manifest

        if durable:
            if any(name in source for name in ("JIREH_RESTRICTED_FIXTURE_SCOPES", "JIREH_RESTRICTED_FIXTURES_FILE")):
                raise RuntimeConfigurationError("Durable customer mode cannot load startup fixture authorization")
            scopes, manifest = (), None
        else:
            scopes = _scopes(source)
            manifest = read_fixture_manifest(_external_path(source, "JIREH_RESTRICTED_FIXTURES_FILE"), scopes=scopes)
        questionnaire_file, questionnaire_key = _private_key(source, "JIREH_QUESTIONNAIRE_KEY_FILE")
        document_file, document_key = _private_key(source, "JIREH_DOCUMENT_KEY_FILE")
        root = _external_path(source, "JIREH_DOCUMENT_ROOT")
        metadata = root.stat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid()
                or stat.S_IMODE(metadata.st_mode) != 0o700
                or questionnaire_key == document_key
                or questionnaire_file.is_relative_to(root) or document_file.is_relative_to(root)):
            raise RuntimeConfigurationError("Separate external keys and private process-owned document storage are required")
        unix_socket, host, port = _scanner(source)
        return RestrictedRuntimeConfig(
            **common, fixture_scopes=scopes, fixture_manifest=manifest, questionnaire_key=questionnaire_key,
            document_key=document_key, document_root=str(root),
            clamd_socket=unix_socket, clamd_host=host, clamd_port=port, durable_scope=durable,
        )
    ids = _json(source, "JIREH_RESTRICTED_OPERATOR_IDS", maximum=1024)
    if (type(ids) is not list or not 2 <= len(ids) <= 20
            or any(type(value) is not int or not 0 < value < 2**63 for value in ids)
            or len(set(ids)) != len(ids)):
        raise RuntimeConfigurationError("An explicit allowlist of at least two distinct operators is required")
    preparation = None
    if source.get("JIREH_RESTRICTED_PREPARATION"):
        raw = _json(source, "JIREH_RESTRICTED_PREPARATION", maximum=4096)
        try:
            if (type(raw) is not dict or set(raw) != {"operator_id", "candidate"}
                    or type(raw["operator_id"]) is not int or raw["operator_id"] not in ids):
                raise ValueError()
            candidate = validate_school_setup_candidate(raw["candidate"])
            if not candidate.code.startswith("synthetic-"):
                raise ValueError()
            ZoneInfo(candidate.timezone)
            preparation = raw["operator_id"], candidate
        except (ValueError, SchoolSetupPreflightError, ZoneInfoNotFoundError):
            raise RuntimeConfigurationError("Only an explicit allowlisted fictional preparation candidate is accepted") from None
    return RestrictedRuntimeConfig(**common, operator_ids=tuple(ids), preparation=preparation)
