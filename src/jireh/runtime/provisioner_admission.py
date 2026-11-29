"""Narrow command/transaction capabilities for offline fictional provisioning."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import os

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction

from .provisioner_config import ProvisionerConfig, SETTINGS_MODULE
from .restricted_profiles import _CUSTOMER, _FORBIDDEN, _OPERATOR


class ProvisionerUnavailable(PermissionDenied):
    def __init__(self):
        super().__init__("Offline fictional provisioning unavailable")


_ENABLED = ("JIREH_OPERATOR_WEBAUTHN_CHALLENGES_ENABLED", "JIREH_OPERATOR_ACTION_MFA_ENABLED",
            "JIREH_SCHOOL_SETUP_ACTION_MFA_ENABLED")


@dataclass(slots=True)
class _Command:
    config: ProvisionerConfig
    connection: object
    stage: str
    actor_id: int | None
    root_transaction: object | None = None
    deferred_proofs: set = field(default_factory=set)


_command = ContextVar("jireh_offline_provisioning_command", default=None)


def provisioner_requested():
    return (getattr(settings, "SETTINGS_MODULE", None) == SETTINGS_MODULE
        or bool(getattr(settings, "JIREH_OFFLINE_PROVISIONER", False))
        or bool(os.environ.get("JIREH_OFFLINE_PROVISIONER")))


def configuration():
    config = getattr(settings, "JIREH_PROVISIONER_CONFIG", None)
    if (type(config) is not ProvisionerConfig or getattr(settings, "SETTINGS_MODULE", None) != SETTINGS_MODULE
            or getattr(settings, "JIREH_OFFLINE_PROVISIONER", False) is not True
            or getattr(settings, "ROOT_URLCONF", None) != SETTINGS_MODULE
            or getattr(settings, "WSGI_APPLICATION", None) is not None
            or getattr(settings, "ASGI_APPLICATION", None) is not None
            or getattr(settings, "MIDDLEWARE", None) != [] or getattr(settings, "DATABASE_ROUTERS", None) != []
            or getattr(settings, "JIREH_RESTRICTED_CONFIG", None) is not None
            or getattr(settings, "JIREH_FIXTURE_WORKER", False) is not False
            or getattr(settings, "JIREH_OPERATOR_PREPARATION_ACCEPTANCE", False) is not False
            or getattr(settings, "JIREH_FINANCIAL_FIXTURE_SCOPES", None) != ()
            or getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None) is not None
            or getattr(settings, "JIREH_BOOTSTRAP_OPERATOR_IDS", None) != tuple(actor.user_id for actor in config.actors)
            or any(getattr(settings, name, False) is not (name in _ENABLED)
                   for name in (*_CUSTOMER, *_OPERATOR, *_FORBIDDEN))):
        raise ProvisionerUnavailable()
    return config


def _active(stage=None, *, atomic=False):
    value = _command.get()
    config = configuration()
    connection = connections["default"]
    if (type(value) is not _Command or value.config is not config or value.connection is not connection
            or connection.vendor != "postgresql" or connection.alias != "default"
            or (stage is not None and value.stage != stage)
            or (atomic and (connection.in_atomic_block is not True or not connection.atomic_blocks))):
        raise ProvisionerUnavailable()
    return value


def _audit(config):
    from .provisioner_audit import audit_provisioner

    if not audit_provisioner(connections["default"], config=config).ready:
        raise ProvisionerUnavailable()


def _scope(config, *, require_credentials):
    from django.contrib.auth import get_user_model
    from jireh.schools.demo_preparation_jobs import _verified_history
    from jireh.schools.demo_setup_intents import _candidate_evidence
    from jireh.schools.models import OperatorWebAuthnCredential, SchoolSetupIntent

    key, digest = _candidate_evidence(config.payload, privileged=True)
    setup = SchoolSetupIntent.objects.filter(pk=config.setup_id, idempotency_key=key,
        proposed_by_id=config.proposer.user_id, candidate_digest=digest).first()
    history = _verified_history(setup) if setup is not None else []
    if not history or history[-1].action != "PREPARED" or history[-1].pk != config.preparation_id:
        raise ProvisionerUnavailable()
    for actor in config.actors:
        if not get_user_model().objects.filter(pk=actor.user_id, is_active=True, is_staff=True, is_superuser=True).exists():
            raise ProvisionerUnavailable()
        if require_credentials and not OperatorWebAuthnCredential.objects.filter(operator_id=actor.user_id,
                credential_id_digest=actor.credential_digest, rp_id=config.rp_id, origin=config.origin,
                enrollment_verified_at__isnull=False, revoked_at__isnull=True).exists():
            raise ProvisionerUnavailable()


@contextmanager
def command_context(stage, *, actor_id=None):
    """Keep existing durable challenge transactions and the final durable unit."""
    config = configuration()
    connection = connections["default"]
    if (stage not in ("begin", "complete", "provision") or _command.get() is not None
            or connection.vendor != "postgresql" or connection.alias != "default" or connection.in_atomic_block
            or (stage == "provision" and actor_id is not None)
            or (stage != "provision" and (type(actor_id) is not int or actor_id not in {actor.user_id for actor in config.actors}))):
        raise ProvisionerUnavailable()
    # Fixed session path covers the existing begin/complete service's separate
    # durable transactions. No role, authentication identity, or TLS changes.
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION search_path = pg_catalog, public, pg_temp")
    with transaction.atomic(using="default"):
        _audit(config)
        _scope(config, require_credentials=stage != "provision")
    token = _command.set(_Command(config, connection, stage, actor_id))
    try:
        yield config
    finally:
        _command.reset(token)


def _actor(config, actor_id):
    for actor, action in zip(config.actors, ("SCHOOL_SETUP_PROPOSE", "SCHOOL_SETUP_APPROVE"), strict=True):
        if actor.user_id == actor_id:
            return actor, action
    raise ProvisionerUnavailable()


def _digest(config, actor_id, action):
    from jireh.schools.operator_webauthn_actions import _setup_action_digest

    return _setup_action_digest(operator_id=actor_id, action=action, setup_intent_id=config.setup_id,
                               authorization_reference=config.authorization_reference)


def guard_begin(*, operator, credential_digest, action, digest):
    if not provisioner_requested():
        return None
    command = _active("begin")
    actor, expected_action = _actor(command.config, command.actor_id)
    if (operator.pk != actor.user_id or credential_digest != actor.credential_digest or action != expected_action
            or digest != _digest(command.config, actor.user_id, action)):
        raise ProvisionerUnavailable()
    return command


def guard_complete(*, operator, intent_id, allowed_actions):
    if not provisioner_requested():
        return
    from jireh.schools.models import OperatorWebAuthnActionIntent

    command = _active("complete")
    actor, action = _actor(command.config, command.actor_id)
    if (operator.pk != actor.user_id or intent_id != actor.proof_id
            or tuple(allowed_actions) != ("SCHOOL_SETUP_PROPOSE", "SCHOOL_SETUP_APPROVE")
            or not OperatorWebAuthnActionIntent.objects.filter(pk=intent_id, operator_id=actor.user_id,
                action=action, payload_digest=_digest(command.config, actor.user_id, action)).exists()):
        raise ProvisionerUnavailable()


def provision_context(*, proposer, approver, payload, proposal_proof_id, approval_proof_id, authorization_reference):
    if not provisioner_requested():
        return None
    command = _active("provision")
    config = command.config
    if (proposer.pk != config.proposer.user_id or approver.pk != config.approver.user_id
            or payload != config.payload or proposal_proof_id != config.proposer.proof_id
            or approval_proof_id != config.approver.proof_id or authorization_reference != config.authorization_reference):
        raise ProvisionerUnavailable()
    return command


@contextmanager
def provision_transaction(command):
    if command is None:
        yield
        return
    current = _active("provision", atomic=True)
    if current is not command or command.root_transaction is not None:
        raise ProvisionerUnavailable()
    _audit(command.config)
    command.root_transaction = command.connection.atomic_blocks[0]
    try:
        yield
    finally:
        command.deferred_proofs.clear()
        command.root_transaction = None


def guard_consume(*, account, intent_id, action, digest):
    if not provisioner_requested():
        return None
    command = _active("provision", atomic=True)
    actor, expected_action = _actor(command.config, account.pk)
    if (command.root_transaction is not command.connection.atomic_blocks[0]
            or intent_id != actor.proof_id or action != expected_action
            or digest != _digest(command.config, account.pk, action)
            or intent_id in command.deferred_proofs):
        raise ProvisionerUnavailable()
    return command


def defer_consumption(command, intent):
    current = _active("provision", atomic=True)
    if current is not command or current.root_transaction is not current.connection.atomic_blocks[0]:
        raise ProvisionerUnavailable()
    actor, action = _actor(command.config, intent.operator_id)
    if intent.pk != actor.proof_id or intent.action != action or intent.consumed_at is None:
        raise ProvisionerUnavailable()
    # Preserve the existing model checks without granting raw consumed_at DML.
    intent.full_clean()
    command.deferred_proofs.add(intent.pk)


def operation_context(*, final=False):
    command = _active("provision" if final else "begin", atomic=True)
    if final and (command.root_transaction is not command.connection.atomic_blocks[0]
            or command.deferred_proofs != {actor.proof_id for actor in command.config.actors}):
        raise ProvisionerUnavailable()
    _audit(command.config)
    return command
