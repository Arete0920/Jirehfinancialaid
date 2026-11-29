"""Private, exact fictional setup configuration for an offline provisioner."""
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from jireh.schools.school_setup_preflight import SchoolSetupCandidate, validate_school_setup_candidate
from .config import RuntimeConfig, RuntimeConfigurationError, _required, read_runtime_config
from .fixture_worker_config import FORBIDDEN_ENV, role_identifier
from .restricted_config import _origin


SETTINGS_MODULE = "jireh.runtime.provisioner_settings"
SCHEMA = "jireh-offline-provisioning-v1"
_ROOT = Path(__file__).resolve().parents[3]
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_REFERENCE = re.compile(r"SYNTHETIC-[A-Z0-9-]{0,110}\Z")
_ERROR = "Explicit private fictional provisioning configuration required"


@dataclass(frozen=True, slots=True)
class ProvisioningActor:
    user_id: int
    credential_digest: str
    proof_id: UUID


@dataclass(frozen=True, slots=True)
class ProvisionerConfig:
    runtime: RuntimeConfig = field(repr=False)
    provisioner_role: str
    migration_role: str
    journal_role: str
    customer_role: str
    operator_role: str
    fixture_role: str
    setup_id: UUID
    preparation_id: UUID
    candidate: SchoolSetupCandidate = field(repr=False)
    authorization_reference: str = field(repr=False)
    origin: str
    rp_id: str
    proposer: ProvisioningActor
    approver: ProvisioningActor

    @property
    def actors(self):
        return (self.proposer, self.approver)

    @property
    def payload(self):
        return asdict(self.candidate)

    @property
    def candidate_json(self):
        return json.dumps(["jireh.school-setup-intent.v1", self.candidate.code, self.candidate.name,
            self.candidate.timezone, self.candidate.idempotency_key],
            ensure_ascii=True, separators=(",", ":"), allow_nan=False)

    @property
    def candidate_digest(self):
        return sha256(self.candidate_json.encode("ascii")).hexdigest()


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError()
        value[key] = item
    return value


def _constant(_value):
    raise ValueError()


def private_json(path, *, maximum=16384):
    """Bounded non-executable data only; never load an authenticator private key."""
    try:
        path = Path(path)
        if not path.is_absolute() or path.is_symlink():
            raise ValueError()
        resolved = path.resolve(strict=True)
        if resolved.is_relative_to(_ROOT):
            raise ValueError()
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                    or not 0 < info.st_size <= maximum):
                raise ValueError()
            raw = stream.read(maximum + 1)
        if not 0 < len(raw) <= maximum:
            raise ValueError()
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
        if type(value) is not dict:
            raise ValueError()
        return value
    except (OSError, TypeError, ValueError, UnicodeError, RecursionError):
        raise RuntimeConfigurationError(_ERROR) from None


def _exact(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise ValueError()


def _uuid(value):
    if type(value) is not str:
        raise ValueError()
    result = UUID(value)
    if not result.int or str(result) != value:
        raise ValueError()
    return result


def _actor(value):
    _exact(value, ("user_id", "credential_digest", "proof_id"))
    if (type(value["user_id"]) is not int or not 0 < value["user_id"] < 2**31
            or type(value["credential_digest"]) is not str or _DIGEST.fullmatch(value["credential_digest"]) is None):
        raise ValueError()
    return ProvisioningActor(value["user_id"], value["credential_digest"], _uuid(value["proof_id"]))


def read_provisioner_config(env=None):
    source = os.environ if env is None else env
    if (source.get("DJANGO_SETTINGS_MODULE") != SETTINGS_MODULE
            or source.get("JIREH_OFFLINE_PROVISIONER") != "FICTIONAL-DATA-ONLY"
            or any(source.get(name) for name in (*FORBIDDEN_ENV, "JIREH_FIXTURE_WORKER"))):
        raise RuntimeConfigurationError(_ERROR)
    runtime = read_runtime_config(source)
    names = ("JIREH_PROVISIONER_ROLE", "JIREH_MIGRATION_ROLE", "JIREH_JOURNAL_ROLE",
             "JIREH_CUSTOMER_ROLE", "JIREH_OPERATOR_ROLE", "JIREH_FIXTURE_WORKER_ROLE")
    roles = tuple(role_identifier(_required(source, name)) for name in names)
    if (len(set(roles)) != 6 or runtime.db_user != roles[0]
            or runtime.db_name in ("jireh_ci", "test_jireh_ci")):
        raise RuntimeConfigurationError(_ERROR)
    value = private_json(_required(source, "JIREH_PROVISIONER_CONFIG_FILE"))
    try:
        _exact(value, ("schema", "setup_id", "preparation_id", "candidate", "authorization_reference",
                       "operator_origin", "proposer", "approver"))
        if (value["schema"] != SCHEMA or type(value["authorization_reference"]) is not str
                or _REFERENCE.fullmatch(value["authorization_reference"]) is None):
            raise ValueError()
        candidate = validate_school_setup_candidate(value["candidate"])
        if not candidate.code.startswith("synthetic-") or candidate.timezone not in available_timezones():
            raise ValueError()
        ZoneInfo(candidate.timezone)
        origin, rp_id = _origin({"origin": value["operator_origin"]}, "origin")
        proposer, approver = _actor(value["proposer"]), _actor(value["approver"])
        if (runtime.allowed_hosts != (rp_id,) or proposer.user_id == approver.user_id
                or proposer.credential_digest == approver.credential_digest or proposer.proof_id == approver.proof_id):
            raise ValueError()
        return ProvisionerConfig(runtime, *roles, _uuid(value["setup_id"]), _uuid(value["preparation_id"]),
            candidate, value["authorization_reference"], origin, rp_id, proposer, approver)
    except (ValueError, TypeError, KeyError, AttributeError, ZoneInfoNotFoundError, OSError):
        raise RuntimeConfigurationError(_ERROR) from None
