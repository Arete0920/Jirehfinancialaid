"""Explicit offline two-operator proof and inactive fictional-school commands."""
import argparse
import json
import os
import sys
from uuid import UUID

from .provisioner_admission import ProvisionerUnavailable, command_context
from .provisioner_config import SETTINGS_MODULE, private_json


def _uuid(value):
    try:
        result = UUID(value)
        if not result.int or str(result) != value:
            raise ValueError()
        return result
    except (ValueError, TypeError, AttributeError):
        raise argparse.ArgumentTypeError("An explicit canonical nonzero UUID is required") from None


def _actor_id(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 10 or not 0 < int(value) < 2**31:
        raise argparse.ArgumentTypeError("An explicit positive 32-bit actor ID is required")
    return int(value)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="operation", required=True)
    begin = commands.add_parser("begin", help="Issue one configured setup-action WebAuthn challenge")
    begin.add_argument("--actor-id", type=_actor_id, required=True)
    begin.add_argument("--action", choices=("SCHOOL_SETUP_PROPOSE", "SCHOOL_SETUP_APPROVE"), required=True)
    complete = commands.add_parser("complete", help="Verify the signed assertion for one configured proof")
    complete.add_argument("--actor-id", type=_actor_id, required=True)
    complete.add_argument("--intent-id", type=_uuid, required=True)
    complete.add_argument("--response-file", required=True)
    provision = commands.add_parser("provision", help="Consume both proofs and create the inactive fictional school")
    provision.add_argument("--proposal-proof-id", type=_uuid, required=True)
    provision.add_argument("--approval-proof-id", type=_uuid, required=True)
    return result


def _account(actor_id):
    from django.contrib.auth import get_user_model

    account = get_user_model().objects.filter(pk=actor_id, is_active=True, is_staff=True, is_superuser=True).first()
    if account is None:
        raise ProvisionerUnavailable()
    return account


def begin(*, actor_id, action):
    from jireh.schools.operator_webauthn_actions import begin_setup_action_proof
    from .provisioner_admission import _actor

    with command_context("begin", actor_id=actor_id) as config:
        actor, expected_action = _actor(config, actor_id)
        if action != expected_action:
            raise ProvisionerUnavailable()
        options, identity = begin_setup_action_proof(operator=_account(actor_id),
            credential_id_digest=actor.credential_digest, action=action, setup_intent_id=config.setup_id,
            authorization_reference=config.authorization_reference)
        if identity != actor.proof_id:
            raise ProvisionerUnavailable()
        return {"operation": "begin", "intent_id": str(identity), "options": dict(options)}


def complete(*, actor_id, intent_id, response_file):
    from jireh.schools.operator_webauthn_actions import complete_setup_action_proof
    from .provisioner_admission import _actor

    response = private_json(response_file, maximum=65536)
    with command_context("complete", actor_id=actor_id) as config:
        actor, _ = _actor(config, actor_id)
        if intent_id != actor.proof_id:
            raise ProvisionerUnavailable()
        count = complete_setup_action_proof(operator=_account(actor_id), intent_id=intent_id, response=response)
        return {"operation": "complete", "intent_id": str(intent_id), "verified_counter": count}


def provision(*, proposal_proof_id, approval_proof_id):
    from jireh.schools.synthetic_provisioning import provision_synthetic_inactive_school

    with command_context("provision") as config:
        if proposal_proof_id != config.proposer.proof_id or approval_proof_id != config.approver.proof_id:
            raise ProvisionerUnavailable()
        receipt = provision_synthetic_inactive_school(proposer=_account(config.proposer.user_id),
            approver=_account(config.approver.user_id), payload=config.payload,
            proposal_proof_id=proposal_proof_id, approval_proof_id=approval_proof_id,
            authorization_reference=config.authorization_reference)
        return {"operation": "provision", "receipt_id": str(receipt.pk),
                "school_id": str(receipt.school_id), "is_active": receipt.school.is_active,
                "setup_id": str(receipt.setup_id), "preparation_id": str(receipt.preparation_id),
                "proposal_proof_id": str(receipt.proposal_proof_id), "approval_proof_id": str(receipt.approval_proof_id),
                "proposer_id": receipt.proposal_proof.operator_id, "approver_id": receipt.approval_proof.operator_id}


def main(argv=None):
    arguments = vars(parser().parse_args(argv))
    operation = arguments.pop("operation")
    if os.environ.get("DJANGO_SETTINGS_MODULE") != SETTINGS_MODULE:
        print("fictional_provisioner_unavailable", file=sys.stderr)
        return 2
    import django
    from django.core.exceptions import PermissionDenied, ValidationError
    from django.db import DatabaseError
    from .config import RuntimeConfigurationError

    try:
        django.setup()
        result = {"begin": begin, "complete": complete, "provision": provision}[operation](**arguments)
    except (RuntimeConfigurationError, PermissionDenied, ValidationError, DatabaseError):
        print("fictional_provisioner_unavailable", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
