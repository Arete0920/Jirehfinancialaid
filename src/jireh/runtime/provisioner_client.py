"""Typed same-connection calls and exact readback for two provisioning writes."""
from uuid import UUID

from django.db import connections
from psycopg import sql

from .provisioner_admission import ProvisionerUnavailable, _actor, operation_context
from .restricted_sql.provisioning.operations import PROOF_APPEND, PROVISION


def _execute(routine, values):
    connection = connections["default"]
    if ((routine is not PROOF_APPEND and routine is not PROVISION)
            or connection.vendor != "postgresql" or connection.alias != "default" or not connection.in_atomic_block
            or len(values) != len(routine.arguments)):
        raise ProvisionerUnavailable()
    for value, (_, kind) in zip(values, routine.arguments, strict=True):
        if ((kind == "uuid" and (type(value) is not UUID or not value.int))
                or (kind == "integer" and (type(value) is not int or not 0 < value < 2**31))
                or (kind == "text" and (type(value) is not str or not 0 < len(value.encode("utf-8")) <= 4096))):
            raise ProvisionerUnavailable()
    casts = sql.SQL(",").join(sql.SQL("%s::{}").format(sql.SQL(kind)) for _, kind in routine.arguments)
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("SELECT {}({})").format(sql.Identifier("public", routine.name), casts), values)
        result = cursor.fetchone()
    if type(result) is not tuple or len(result) != 1 or type(result[0]) is not UUID or not result[0].int:
        raise ProvisionerUnavailable()
    return result[0]


def append_setup_proof(*, account, challenge, action, digest):
    from jireh.schools.models import OperatorWebAuthnActionIntent

    command = operation_context()
    config = command.config
    actor, expected_action = _actor(config, command.actor_id)
    if account.pk != actor.user_id or action != expected_action or challenge.operator_id != actor.user_id:
        raise ProvisionerUnavailable()
    expected = dict(id=actor.proof_id, operator_id=actor.user_id, challenge_id=challenge.pk,
        action=action, payload_digest=digest, expires_at=challenge.expires_at, consumed_at=None)
    row = OperatorWebAuthnActionIntent(**expected)
    row.full_clean()
    identity = _execute(PROOF_APPEND, (actor.proof_id, actor.user_id, challenge.pk, config.setup_id,
        config.preparation_id, action, config.authorization_reference, actor.credential_digest, config.rp_id, config.origin))
    saved = OperatorWebAuthnActionIntent.objects.filter(pk=identity).first()
    if (identity != actor.proof_id or saved is None or any(getattr(saved, name) != value for name, value in expected.items())
            or saved.created_at is None or saved.updated_at is None or saved.updated_at < saved.created_at):
        raise ProvisionerUnavailable()
    return saved


def provision_inactive(*, setup, prepared, proposer, approver, candidate):
    from jireh.schools.models import SyntheticSchoolProvisioningReceipt
    from jireh.schools.synthetic_provisioning import _read_exact_replay, _reference_digest

    command = operation_context(final=True)
    config = command.config
    if (setup.pk != config.setup_id or prepared.pk != config.preparation_id
            or proposer.pk != config.proposer.user_id or approver.pk != config.approver.user_id
            or candidate != config.candidate):
        raise ProvisionerUnavailable()
    identity = _execute(PROVISION, (config.setup_id, config.preparation_id, config.proposer.user_id,
        config.approver.user_id, config.proposer.proof_id, config.approver.proof_id, config.candidate_json,
        config.authorization_reference, config.rp_id, config.origin,
        config.proposer.credential_digest, config.approver.credential_digest))
    saved = SyntheticSchoolProvisioningReceipt.objects.filter(pk=identity, setup_id=config.setup_id).first()
    if (saved is None or saved.created_at is None or saved.updated_at is None
            or saved.updated_at < saved.created_at):
        raise ProvisionerUnavailable()
    saved.full_clean()
    saved.school.full_clean()
    return _read_exact_replay(saved, candidate=candidate, setup=setup, preparation=prepared,
        proposer=proposer, approver=approver, proposal_id=config.proposer.proof_id, approval_id=config.approver.proof_id,
        reference=config.authorization_reference, digest=_reference_digest(config.authorization_reference))
