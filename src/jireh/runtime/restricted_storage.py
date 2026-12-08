"""Use the existing encrypted local store and real ClamAV INSTREAM adapter."""
from functools import reduce
from hashlib import sha256
from operator import or_

from django.conf import settings
from django.db.models import Q

from jireh.financial_aid.clamav_instream import ClamdInstreamScanner, ClamdScanError
from jireh.financial_aid.local_encrypted_backend import (
    LocalEncryptedClamdBackend, PrivateDocumentStorageError,
)
from .restricted_config import RestrictedRuntimeConfig
from .restricted_fixtures import MAX_SUPPORTING_DOCUMENT_BYTES
from .restricted_admission import restricted_profile_available


class _RestrictedScanner(ClamdInstreamScanner):
    def scan(self, contents):
        try:
            return super().scan(contents)
        except ClamdScanError:
            raise PrivateDocumentStorageError("restricted_scanner_unavailable") from None


def build_restricted_document_backend(config):
    """Construct adapters only; this does not prove scanner or storage readiness."""
    if type(config) is not RestrictedRuntimeConfig or config.surface != "customer":
        raise PrivateDocumentStorageError("restricted_storage_unavailable")
    scanner = _RestrictedScanner(
        unix_socket_path=config.clamd_socket,
        loopback_host=config.clamd_host,
        port=config.clamd_port,
        max_bytes=MAX_SUPPORTING_DOCUMENT_BYTES,
    )
    return LocalEncryptedClamdBackend(
        root=config.document_root, encryption_key=config.document_key,
        scanner=scanner, max_bytes=MAX_SUPPORTING_DOCUMENT_BYTES,
    )


def restricted_document_backend():
    """Never substitute fixture scanning, temporary storage, or generated keys."""
    if not restricted_profile_available("customer"):
        raise PrivateDocumentStorageError("restricted_storage_unavailable")
    return build_restricted_document_backend(settings.JIREH_RESTRICTED_CONFIG)


def check_customer_dependencies(config):
    """Check the real scanner, private root, and one available sample per stored key."""
    from jireh.financial_aid.models import FinancialDocument, SyntheticQuestionnaireDraft
    from jireh.financial_aid.synthetic_questionnaire_storage import _decrypt

    backend = build_restricted_document_backend(config)
    if backend.inspect(b"Jireh fictional readiness check\n")[1] is not True:
        raise PrivateDocumentStorageError("restricted_scanner_unavailable")
    # Never create a health object, or read another household to verify a key.
    if config.durable_scope:
        from django.db.models import Exists, OuterRef
        from .customer_financial_policy import live_durable_scope_records

        records = live_durable_scope_records()
        if not records.exists():
            raise PrivateDocumentStorageError("restricted_scope_unavailable")
        scope = Exists(records.filter(school_id=OuterRef("application__school_id"),
            household_id=OuterRef("application__household_id"),
            academic_year_id=OuterRef("application__academic_year_id")))
    elif not config.fixture_scopes:
        raise PrivateDocumentStorageError("restricted_scope_unavailable")
    else:
        scope = reduce(or_, (Q(application__school_id=school, application__household_id=household,
                              application__academic_year_id=year) for school, household, year in config.fixture_scopes))
    document = FinancialDocument.objects.filter(scope, state=FinancialDocument.STATE_ACTIVE).order_by("pk").values(
        "object_key", "byte_count", "sha256").first()
    if document is not None:
        data = backend.get(str(document["object_key"]))
        if len(data) != document["byte_count"] or sha256(data).hexdigest() != document["sha256"]:
            raise PrivateDocumentStorageError("restricted_document_integrity_failed")
    questionnaire = SyntheticQuestionnaireDraft.objects.filter(scope).select_related("application").order_by("pk").first()
    if questionnaire is not None:
        _decrypt(questionnaire, questionnaire.application, config.questionnaire_key)
