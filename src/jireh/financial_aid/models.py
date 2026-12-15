"""Scoped annual evidence; final submission is isolated fictional acceptance only."""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from jireh.schools.models import (
    AcademicYear,
    Household,
    HouseholdStudent,
    School,
    ScopedQuerySet,
    GrantImmutableBinding,
    SyntheticFinancialScopeAdmission,
    UUIDStampedModel,
)


class AidApplication(UUIDStampedModel):
    STATUS_DRAFT = "DRAFT"
    STATUS_SUBMITTED = "SUBMITTED"

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="aid_applications"
    )
    academic_year = models.ForeignKey(
        AcademicYear, on_delete=models.PROTECT, related_name="aid_applications"
    )
    household = models.ForeignKey(
        Household, on_delete=models.PROTECT, related_name="aid_applications"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_aid_drafts_created",
    )
    status = models.CharField(
        max_length=24,
        default=STATUS_DRAFT,
        choices=[(STATUS_DRAFT, "Draft"), (STATUS_SUBMITTED, "Submitted (fictional acceptance)")],
    )

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["DRAFT", "SUBMITTED"]), name="jireh_aid_valid_state",
            ),
            models.UniqueConstraint(
                fields=["school", "academic_year", "household"],
                name="jireh_aid_one_household_year",
            )
        ]

    def clean(self):
        super().clean()
        previous = type(self).objects.filter(pk=self.pk).first() if not self._state.adding else None
        if previous is not None and previous.status == self.STATUS_SUBMITTED:
            if (self.status, self.school_id, self.household_id, self.academic_year_id, self.created_by_id) != (
                previous.status, previous.school_id, previous.household_id,
                previous.academic_year_id, previous.created_by_id,
            ):
                raise ValidationError("Submitted application identity and state are immutable.")
        if self.status == self.STATUS_SUBMITTED and (
            self._state.adding or not SyntheticFinalSubmissionAudit.objects.filter(
                submission__application_id=self.pk,
            ).exists()
        ):
            raise ValidationError("Submitted state requires its original snapshot and audit.")
        if self.school_id and self.academic_year_id:
            if self.academic_year.school_id != self.school_id:
                raise ValidationError(
                    {"academic_year": "Academic year belongs to another school."}
                )
        if self.school_id and self.household_id:
            if self.household.school_id != self.school_id:
                raise ValidationError(
                    {"household": "Household belongs to another school."}
                )


class ApplicationStudentQuerySet(models.QuerySet):
    def active(self):
        return self.filter(removed_at__isnull=True)

    def for_school(self, school_id):
        if not school_id:
            raise ValueError("school_id is required")
        return self.filter(
            application__school_id=school_id,
            household_student__household__school_id=school_id,
            household_student__student__school_id=school_id,
        )


class AidApplicationStudent(UUIDStampedModel):
    """An included child linked through a specific household-student record.

    The relationship is to HouseholdStudent, not just Student. A child who
    belongs to separate households therefore has separate selection records.
    This relation is not an authorization grant.
    """

    application = models.ForeignKey(
        AidApplication, on_delete=models.PROTECT, related_name="student_selections"
    )
    household_student = models.ForeignKey(
        HouseholdStudent, on_delete=models.PROTECT, related_name="aid_selections"
    )

    generation = models.PositiveIntegerField(default=1)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="jireh_child_selections_removed",
    )

    objects = ApplicationStudentQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["application", "household_student"],
                condition=Q(removed_at__isnull=True),
                name="jireh_aid_one_active_child",
            ),
            models.UniqueConstraint(
                fields=["application", "household_student", "generation"],
                name="jireh_aid_child_generation",
            ),
            models.CheckConstraint(condition=Q(generation__gte=1), name="jireh_child_generation_positive"),
            models.CheckConstraint(
                condition=Q(removed_at__isnull=True, removed_by__isnull=True)
                          | Q(removed_at__isnull=False, removed_by__isnull=False),
                name="jireh_child_removal_pair",
            ),
        ]

    def clean(self):
        super().clean()
        if not self.application_id or not self.household_student_id:
            return
        application = self.application
        link = self.household_student
        if (
            link.household_id != application.household_id
            or link.household.school_id != application.school_id
            or link.student.school_id != application.school_id
            or application.academic_year.school_id != application.school_id
        ):
            raise ValidationError(
                "Selected child must belong to the application household and school."
            )
        if application.status != AidApplication.STATUS_DRAFT:
            raise ValidationError("Only a draft application may select students.")
        if self._state.adding and (self.removed_at is not None or self.removed_by_id is not None):
            raise ValidationError("A new child selection must be active.")
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (old.application_id, old.household_student_id, old.generation, old.created_at) != (
                self.application_id, self.household_student_id, self.generation, self.created_at,
            ) or old.removed_at is not None or self.removed_at is None or self.removed_by_id is None:
                raise ValidationError("Child selection history is immutable.")
            from jireh.schools.models import HouseholdAccess

            if (self.removed_at < old.created_at
                    or not HouseholdAccess.objects.filter(household_id=application.household_id,
                        user_id=self.removed_by_id, user__is_active=True, is_active=True).exists()
                    or SyntheticAidSubmission.objects.filter(application_id=application.pk).exists()):
                raise ValidationError("Child removal is unavailable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Child selection history cannot be deleted.")


class AuditQuerySet(models.QuerySet):
    def for_school(self, school_id):
        if not school_id:
            raise ValueError("school_id is required")
        return self.filter(
            school_id=school_id,
            application__school_id=school_id,
            application__household__school_id=school_id,
        )


class AidAuditEvent(UUIDStampedModel):
    """Minimal, school-scoped event proof for authorized draft mutations.

    Records actor, application and event kind without income, documents or
    student names. Not a tamper-proof regulatory audit system: raw SQL and
    queryset writes can bypass model-level immutability protections.
    """

    ACTION_DRAFT_CREATED = "DRAFT_CREATED"
    ACTION_STUDENT_SELECTED = "STUDENT_SELECTED"

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="jireh_aid_audit_events"
    )
    application = models.ForeignKey(
        AidApplication, on_delete=models.PROTECT, related_name="audit_events"
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_aid_events_performed",
    )
    action = models.CharField(
        max_length=32,
        choices=[
            (ACTION_DRAFT_CREATED, "Household draft created"),
            (ACTION_STUDENT_SELECTED, "Student selected in draft"),
        ],
    )
    student_selection = models.ForeignKey(
        AidApplicationStudent,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="audit_events",
    )

    objects = AuditQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(action="DRAFT_CREATED", student_selection__isnull=True)
                    | Q(action="STUDENT_SELECTED", student_selection__isnull=False)
                ),
                name="jireh_aid_event_action_selection",
            ),
            models.UniqueConstraint(
                fields=["application"],
                condition=Q(action="DRAFT_CREATED"),
                name="jireh_one_draft_created_event",
            ),
            models.UniqueConstraint(
                fields=["student_selection"],
                condition=Q(action="STUDENT_SELECTED"),
                name="jireh_one_student_selected_event",
            ),
        ]

    def clean(self):
        super().clean()
        if not self.application_id or not self.school_id:
            return
        application = self.application
        if (
            self.school_id != application.school_id
            or application.household.school_id != self.school_id
        ):
            raise ValidationError("Audit event school must match its application.")
        if self.action == self.ACTION_DRAFT_CREATED:
            if self.student_selection_id is not None:
                raise ValidationError("Draft creation cannot reference a selection.")
        elif self.action == self.ACTION_STUDENT_SELECTED:
            if not self.student_selection_id:
                raise ValidationError("Student selection event requires a selection.")
            if self.student_selection.application_id != application.pk:
                raise ValidationError("Audit selection belongs to another application.")
            if (
                self.student_selection.household_student.household_id
                != application.household_id
            ):
                raise ValidationError("Audit selection belongs to another household.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Existing audit records cannot be edited.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Audit records cannot be deleted through instances.")


# This is a *synthetic demonstration receipt*, not the annual application's
# legally accepted SUBMITTED state. It does not authorize financial collection.
SYNTHETIC_DISCLOSURE_VERSION = "synthetic-demo-v1"


class SyntheticAidSubmission(UUIDStampedModel):
    """Immutable, one-per-application evidence for a fictional submission.

    Real AidApplication.status remains DRAFT; production routing never includes
    this workflow. Only actor, a fixed fictional disclosure version, and UTC
    creation time are retained; no financial answers or private child details.
    """

    application = models.OneToOneField(
        AidApplication, on_delete=models.PROTECT,
        related_name="synthetic_submission",
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_synthetic_submissions",
    )
    consent_version = models.CharField(max_length=64)
    accuracy_attested = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(accuracy_attested=True),
                name="jireh_synthetic_attested_true",
            ),
            models.CheckConstraint(
                condition=Q(consent_version="synthetic-demo-v1"),
                name="jireh_synthetic_disclosure_v1",
            ),
        ]

    def clean(self):
        super().clean()
        if self.consent_version != SYNTHETIC_DISCLOSURE_VERSION:
            raise ValidationError("Only the fixed synthetic disclosure is supported.")
        if self.accuracy_attested is not True:
            raise ValidationError("Explicit synthetic attestation is required.")
        if not self.application_id or not self.actor_user_id:
            return
        from jireh.schools.models import HouseholdAccess

        app = self.application
        if (
            app.status != AidApplication.STATUS_DRAFT
            or not app.school.is_active
            or not app.household.is_active
            or not app.student_selections.active().exists()
            or not self.actor_user.is_active
            or not HouseholdAccess.objects.filter(
                household_id=app.household_id,
                user_id=self.actor_user_id,
                is_active=True,
            ).exists()
        ):
            raise ValidationError("Synthetic submission requires an authorized draft.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Synthetic submission evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Synthetic submission evidence cannot be deleted.")


SYNTHETIC_OFFER_AMOUNT_CENTS = 25_000
SYNTHETIC_OFFER_BUCKET = "need"


class SyntheticAidOffer(UUIDStampedModel):
    """One fictional $250 offered-aid record per selected child.

    NOT a real AidAward, allocation, award acceptance, tuition credit, payment,
    ledger or commitment of school funds. Only used by synthetic test services.
    """

    application = models.ForeignKey(
        AidApplication, on_delete=models.PROTECT, related_name="synthetic_offers",
    )
    student_selection = models.OneToOneField(
        AidApplicationStudent, on_delete=models.PROTECT,
        related_name="synthetic_offer",
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_synthetic_offers_created",
    )
    bucket = models.CharField(max_length=16, default=SYNTHETIC_OFFER_BUCKET)
    amount_cents = models.PositiveIntegerField(default=SYNTHETIC_OFFER_AMOUNT_CENTS)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(bucket="need"),
                name="jireh_syn_offer_bucket",
            ),
            models.CheckConstraint(
                condition=Q(amount_cents=25000),
                name="jireh_syn_offer_fixed_amount",
            ),
        ]

    def clean(self):
        super().clean()
        if (
            self.bucket != SYNTHETIC_OFFER_BUCKET
            or type(self.amount_cents) is not int
            or self.amount_cents != SYNTHETIC_OFFER_AMOUNT_CENTS
        ):
            raise ValidationError("Only the fixed $250 synthetic example is supported.")
        if not self.application_id or not self.student_selection_id or not self.actor_user_id:
            return
        from jireh.schools.models import SchoolStaffAccess

        app = self.application
        selection = self.student_selection
        if (
            selection.application_id != app.pk
            or app.status != AidApplication.STATUS_DRAFT
            or not app.school.is_active
            or not self.actor_user.is_active
            or not SyntheticAidSubmission.objects.filter(application_id=app.pk).exists()
            or not SchoolStaffAccess.objects.filter(
                school_id=app.school_id,
                user_id=self.actor_user_id,
                role=SchoolStaffAccess.ROLE_AID_DIRECTOR,
                is_active=True,
            ).exists()
        ):
            raise ValidationError("Synthetic offer requires a submitted demo case and director.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Synthetic offer evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Synthetic offered aid cannot be deleted.")


def _live_synthetic_admission(scope_id):
    return SyntheticFinancialScopeAdmission.objects.filter(
        pk=scope_id, revoked_at__isnull=True, school__is_active=True,
        household__is_active=True, household__school_id=models.F("school_id"),
        academic_year__school_id=models.F("school_id"),
    ).values("school_id", "household_id", "academic_year_id").first()


class SyntheticSupportingDocumentAdmission(GrantImmutableBinding, UUIDStampedModel):
    """Trusted, independently issued fictional supporting-PDF authorization.

    No HTTP endpoint can issue or revoke a receipt. A receipt authorizes
    exactly one application's digest and byte count, not arbitrary uploads.
    """
    IMMUTABLE_FIELDS = ("id", "created_at", "scope_id", "application_id", "sha256", "byte_count")
    scope = models.ForeignKey(SyntheticFinancialScopeAdmission, on_delete=models.PROTECT, related_name="+")
    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT, related_name="+")
    sha256 = models.CharField(max_length=64)
    byte_count = models.PositiveIntegerField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["application", "sha256"], name="jireh_supporting_doc_admission_unique"),
            models.CheckConstraint(condition=Q(sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_supporting_doc_admission_digest"),
            models.CheckConstraint(condition=Q(byte_count__gte=1, byte_count__lte=10 * 1024 * 1024),
                                   name="jireh_supporting_doc_admission_size"),
            models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at")),
                                   name="jireh_supporting_doc_admission_revocation"),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch

        if not all(isinstance(value, uuid.UUID) and value.int for value in
                   (self.pk, self.scope_id, self.application_id)):
            raise ValidationError("Nonzero supporting document scope identities are required.")
        if type(self.sha256) is not str or not fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValidationError("An exact supporting document SHA-256 is required.")
        if type(self.byte_count) is not int or not 1 <= self.byte_count <= 10 * 1024 * 1024:
            raise ValidationError("Supporting document size is outside the approved policy.")
        if self._state.adding:
            if self.revoked_at is not None:
                raise ValidationError("An admission receipt must start unrevoked.")
            admission = _live_synthetic_admission(self.scope_id)
            if admission is None or not AidApplication.objects.filter(
                    pk=self.application_id, status=AidApplication.STATUS_DRAFT, **admission).exists():
                raise ValidationError("Supporting document authorization scope unavailable.")
        else:
            old = type(self).objects.filter(pk=self.pk).values("revoked_at").first()
            if old is None or (old["revoked_at"] is not None and old["revoked_at"] != self.revoked_at):
                raise ValidationError("Supporting document revocation cannot be rewritten.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Supporting document authorization history is immutable.")


class SyntheticTaxPackAdmission(GrantImmutableBinding, UUIDStampedModel):
    """Trusted encrypted fictional tax pack and its exact generated PDF inventory."""
    IMMUTABLE_FIELDS = ("id", "created_at", "scope_id", "application_id",
                        "pack_sha256", "pack_ciphertext", "inventory")
    scope = models.ForeignKey(SyntheticFinancialScopeAdmission, on_delete=models.PROTECT, related_name="+")
    application = models.OneToOneField(AidApplication, on_delete=models.PROTECT, related_name="+")
    pack_sha256 = models.CharField(max_length=64)
    pack_ciphertext = models.BinaryField(max_length=262172, editable=False)
    inventory = models.JSONField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pack_sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_tax_pack_admission_digest"),
            models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at")),
                                   name="jireh_tax_pack_admission_revocation"),
        ]

    def clean(self):
        super().clean()
        from django.http import Http404
        from .synthetic_tax_wage_documents import decode_durable_tax_pack

        if not all(isinstance(value, uuid.UUID) and value.int for value in
                   (self.pk, self.scope_id, self.application_id)):
            raise ValidationError("Exact tax pack identities required.")
        if not self._state.adding:
            prior = type(self).objects.filter(pk=self.pk).values("revoked_at").first()
            if prior is None or (prior["revoked_at"] is not None and prior["revoked_at"] != self.revoked_at):
                raise ValidationError("Tax pack revocation cannot be rewritten.")
            return
        admission = _live_synthetic_admission(self.scope_id)
        if self.revoked_at is not None or admission is None or not AidApplication.objects.filter(
                pk=self.application_id, status=AidApplication.STATUS_DRAFT, **admission).exists():
            raise ValidationError("Tax pack admission unavailable.")
        scope = tuple(admission[name] for name in ("school_id", "household_id", "academic_year_id"))
        try:
            decode_durable_tax_pack(self, scope)
        except Http404:
            raise ValidationError("Tax pack admission authentication failed.") from None

    def delete(self, *args, **kwargs):
        raise ValidationError("Tax pack admission history is immutable.")


class FinancialDocument(UUIDStampedModel):
    """School-bound document metadata; no file bytes or original file name.

    This model is currently reachable only through a synthetic-only service,
    not a runtime URL. The opaque object identifier is never exposed as a URL.
    """

    STATE_ACTIVE = "ACTIVE"
    STATE_DELETE_PENDING = "DELETE_PENDING"
    STATE_DELETED = "DELETED"
    STATES = [
        (STATE_ACTIVE, "Scanned"),
        (STATE_DELETE_PENDING, "Pending secure removal"),
        (STATE_DELETED, "Removed"),
    ]

    school = models.ForeignKey(School, on_delete=models.PROTECT)
    household = models.ForeignKey(Household, on_delete=models.PROTECT)
    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT, related_name="document_records")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    object_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_key = models.UUIDField(unique=True, editable=False)
    version = models.PositiveIntegerField()
    category = models.CharField(max_length=48)
    detected_media_type = models.CharField(max_length=96)
    byte_count = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=STATES, default=STATE_ACTIVE)
    deleted_at = models.DateTimeField(null=True, blank=True)
    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["application", "version"], name="jireh_document_app_version_unique"
            ),
            models.CheckConstraint(
                condition=Q(byte_count__gt=0), name="jireh_document_positive_bytes"
            ),
            models.CheckConstraint(
                condition=Q(version__gt=0), name="jireh_document_positive_version"
            ),
        ]

    def clean(self):
        super().clean()
        if not self.school_id or not self.household_id or not self.application_id:
            return
        app = self.application
        if (
            app.school_id != self.school_id
            or app.household_id != self.household_id
            or app.status != AidApplication.STATUS_DRAFT
            or self.household.school_id != self.school_id
            or app.academic_year.school_id != self.school_id
        ):
            raise ValidationError("Document metadata scope mismatch.")
        if self._state.adding:
            return
        old = type(self).objects.filter(pk=self.pk).values(
            "school_id", "household_id", "application_id", "created_by_id",
            "object_key", "request_key", "version", "category",
            "detected_media_type", "byte_count", "sha256",
        ).first()
        if old and any(getattr(self, name) != old[name] for name in old):
            raise ValidationError("Document identity and content metadata are immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Documents require the scoped secure-delete service.")


class FinancialDocumentEvent(UUIDStampedModel):
    """Metadata-only document lifecycle event; excludes file values and names."""

    ACTION_CREATED = "CREATED"
    ACTION_DELETED = "DELETED"
    document = models.ForeignKey(FinancialDocument, on_delete=models.PROTECT, related_name="events")
    school = models.ForeignKey(School, on_delete=models.PROTECT)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    action = models.CharField(
        max_length=16,
        choices=[(ACTION_CREATED, "Created"), (ACTION_DELETED, "Deleted")],
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["document", "action"], name="jireh_document_once_per_event"
            )
        ]

    def clean(self):
        super().clean()
        if self.document_id and self.school_id and self.document.school_id != self.school_id:
            raise ValidationError("Document audit school mismatch.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Document audit events are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Document audit events are append-only.")


class SyntheticQuestionnaireDraft(UUIDStampedModel):
    """One encrypted, disposable financial-answer snapshot per annual draft.

    No legal consent, verification, live collection or scoring is represented.
    The separate revision events contain metadata only, not prior answers.
    """

    application = models.OneToOneField(
        AidApplication, on_delete=models.PROTECT,
        related_name="synthetic_questionnaire",
    )
    revision = models.PositiveIntegerField()
    ciphertext = models.BinaryField(max_length=32796, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(revision__gt=0), name="jireh_syn_questionnaire_revision_positive",
            ),
        ]


class SyntheticQuestionnaireEvent(UUIDStampedModel):
    """Append-only actor and revision evidence; no values or consent."""

    questionnaire = models.ForeignKey(
        SyntheticQuestionnaireDraft, on_delete=models.PROTECT, related_name="events",
    )
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["questionnaire", "revision"], name="jireh_syn_questionnaire_event_unique",
            ),
            models.CheckConstraint(
                condition=Q(revision__gt=0), name="jireh_syn_questionnaire_event_positive",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Questionnaire revision evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Questionnaire revision evidence is immutable.")

SYNTHETIC_REVIEW_VERSION = "fictional-review-v1"


class SyntheticApplicationReview(UUIDStampedModel):
    """Immutable rehearsal confirmation, never consent or final submission."""

    questionnaire = models.ForeignKey(
        SyntheticQuestionnaireDraft, on_delete=models.PROTECT, related_name="reviews",
    )
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    questionnaire_revision = models.PositiveIntegerField()
    state_digest = models.CharField(max_length=64)
    # Zero represents the original fixture catalog, or an unbound legacy review.
    school_question_revision = models.PositiveIntegerField(default=0)
    disclosure_version = models.CharField(max_length=32, default=SYNTHETIC_REVIEW_VERSION)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["questionnaire", "actor_user", "state_digest"],
                name="jireh_syn_review_actor_state_unique",
            ),
            models.CheckConstraint(
                condition=Q(questionnaire_revision__gt=0, disclosure_version="fictional-review-v1"),
                name="jireh_syn_review_revision_version",
            ),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch
        from jireh.schools.models import HouseholdAccess

        if not isinstance(self.state_digest, str) or not fullmatch(r"[0-9a-f]{64}", self.state_digest):
            raise ValidationError("Invalid fictional review evidence.")
        if not self.questionnaire_id or not self.actor_user_id:
            return
        snapshot = self.questionnaire
        draft = snapshot.application
        catalog_revision = SyntheticSchoolQuestionRevision.objects.filter(school_id=draft.school_id,
            academic_year_id=draft.academic_year_id).order_by("-revision").values_list("revision", flat=True).first()
        if (
            self.school_question_revision != (catalog_revision or 0)
            or self.questionnaire_revision != snapshot.revision
            or draft.status != AidApplication.STATUS_DRAFT
            or draft.household.school_id != draft.school_id
            or draft.academic_year.school_id != draft.school_id
            or not draft.school.is_active
            or not draft.household.is_active
            or not self.actor_user.is_active
            or not HouseholdAccess.objects.filter(
                household_id=draft.household_id, user_id=self.actor_user_id, is_active=True,
            ).exists()
        ):
            raise ValidationError("Invalid fictional review scope.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional review evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional review evidence is immutable.")


class FictionalSchoolPlanRevision(UUIDStampedModel):
    """A saved tuition, capacity and budget revision for a disposable school year."""

    school = models.ForeignKey(School, on_delete=models.PROTECT)
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    plan_payload = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["academic_year", "revision"], name="jireh_school_plan_year_revision"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="jireh_school_plan_positive_revision"),
        ]

    def as_plan(self):
        from .annual_school_plan import AnnualSchoolPlanError, FictionalAnnualSchoolPlan, FictionalGradeBand

        try:
            payload = dict(self.plan_payload)
            grade_bands = payload.pop("grade_bands")
            if type(self.plan_payload) is not dict or type(grade_bands) is not list:
                raise TypeError
            return FictionalAnnualSchoolPlan(
                grade_bands=tuple(FictionalGradeBand(**band) for band in grade_bands), **payload,
            )
        except (AnnualSchoolPlanError, KeyError, TypeError, ValueError):
            raise ValidationError({"plan_payload": "Invalid fictional school plan."}) from None

    def clean(self):
        super().clean()
        self.as_plan()
        if self.school_id and self.academic_year_id and self.academic_year.school_id != self.school_id:
            raise ValidationError({"academic_year": "Academic year belongs to another school."})

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional school plan revisions are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional school plan revisions are immutable.")


class FictionalNeedDecision(UUIDStampedModel):
    """Append-only, nonbinding household need decision in the disposable rehearsal."""

    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT)
    questionnaire = models.ForeignKey(SyntheticQuestionnaireDraft, on_delete=models.PROTECT)
    questionnaire_revision = models.PositiveIntegerField()
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT)
    receipt = models.ForeignKey(SyntheticAidSubmission, on_delete=models.PROTECT, null=True, blank=True)
    handoff = models.ForeignKey("SyntheticPrepaymentHandoff", on_delete=models.PROTECT, null=True, blank=True)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    amount_cents = models.PositiveBigIntegerField()
    need_cents = models.PositiveBigIntegerField()
    remaining_budget_cents = models.PositiveBigIntegerField()
    calculation_version = models.CharField(max_length=64)
    dataset_sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["application", "revision"], name="jireh_need_decision_revision"),
            models.CheckConstraint(
                condition=Q(receipt__isnull=False, handoff__isnull=True)
                | Q(receipt__isnull=True, handoff__isnull=False),
                name="jireh_need_decision_one_evidence",
            ),
            models.CheckConstraint(
                condition=Q(revision__gt=0, questionnaire_revision__gt=0)
                & (Q(revision__gt=1) | Q(amount_cents__gt=0))
                & Q(amount_cents__lte=models.F("need_cents"))
                & Q(calculation_version="fictional-regional-need-v1"),
                name="jireh_need_decision_valid",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional need decisions are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional need decisions are immutable.")


class FictionalIncomeEvidenceReview(UUIDStampedModel):
    """Immutable acceptance of a versioned server-supplied fictional evidence reference."""

    questionnaire = models.ForeignKey(SyntheticQuestionnaireDraft, on_delete=models.PROTECT)
    questionnaire_revision = models.PositiveIntegerField()
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    evidence_id = models.UUIDField()
    accepted_on = models.DateField()
    reassess_on = models.DateField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["questionnaire", "questionnaire_revision", "plan", "evidence_id"],
                name="jireh_fictional_income_review_scope",
            ),
            models.CheckConstraint(
                condition=Q(questionnaire_revision__gt=0, reassess_on__gt=models.F("accepted_on")),
                name="jireh_fictional_income_review_valid",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional income evidence reviews are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional income evidence reviews are immutable.")


SYNTHETIC_HANDOFF_NOTICE_VERSION = "fictional-handoff-v1"


class SyntheticPrepaymentHandoff(UUIDStampedModel):
    """Explicit fictional handoff tied to an immutable family confirmation."""

    confirmation = models.OneToOneField(
        SyntheticApplicationReview, on_delete=models.PROTECT, related_name="prepayment_handoff",
    )

    # Null preserves evidence created before the versioned notice existed.
    notice_version = models.CharField(max_length=32, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(notice_version__isnull=True) | Q(notice_version="fictional-handoff-v1"),
                name="jireh_syn_handoff_notice_version",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional prepayment handoffs are immutable.")
        if self.notice_version != SYNTHETIC_HANDOFF_NOTICE_VERSION:
            raise ValidationError("Current fictional handoff notice required.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional prepayment handoffs are immutable.")


class SyntheticPendingPayment(UUIDStampedModel):
    """A fictional, revision-bound payment attempt while the application stays DRAFT."""

    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT)
    handoff = models.OneToOneField(SyntheticPrepaymentHandoff, on_delete=models.PROTECT)
    consent_receipt = models.ForeignKey("SyntheticConsentReceipt", on_delete=models.PROTECT, null=True, blank=True)
    disclosure_version = models.CharField(max_length=32)
    fee_amount_cents = models.PositiveIntegerField()
    fee_currency = models.CharField(max_length=3)
    fee_obligation_key = models.CharField(max_length=100)
    invalidated_at = models.DateTimeField(null=True, blank=True)
    intake_window = models.ForeignKey("SyntheticIntakeWindow", on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(invalidated_at__isnull=False) | Q(consent_receipt__isnull=False),
                name="jireh_syn_active_payment_consent",
            ),
            models.UniqueConstraint(
                fields=["application"], condition=Q(invalidated_at__isnull=True),
                name="jireh_one_current_pending_payment",
            ),
        ]


class SyntheticConsentReceipt(UUIDStampedModel):
    """Fixture-only affirmative evidence; no legal consent or live intake."""

    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT)
    grant = models.ForeignKey("schools.HouseholdAccess", on_delete=models.PROTECT)
    grant_epoch = models.DateTimeField()
    action_id = models.UUIDField()
    collection = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True)
    review = models.ForeignKey(SyntheticApplicationReview, on_delete=models.PROTECT, null=True, blank=True)
    use_version = models.CharField(max_length=64)
    use_digest = models.CharField(max_length=64)
    accuracy_version = models.CharField(max_length=64, blank=True)
    accuracy_digest = models.CharField(max_length=64, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["application", "grant", "action_id"], name="jireh_syn_consent_action"),
            models.UniqueConstraint(fields=["application", "grant", "grant_epoch"],
                condition=Q(review__isnull=True, withdrawn_at__isnull=True), name="jireh_syn_consent_current"),
            models.UniqueConstraint(fields=["collection", "review"],
                condition=Q(review__isnull=False, withdrawn_at__isnull=True), name="jireh_syn_review_consent_current"),
            models.CheckConstraint(condition=(
                Q(collection__isnull=True, review__isnull=True, accuracy_version="", accuracy_digest="")
                | Q(collection__isnull=False, review__isnull=False,
                    accuracy_version="jireh-accuracy-attestation-v1",
                    accuracy_digest="429e0891b0a08dc33d54a8edf2c8aa47fe4fcc954f8d4ea948109d581c20a6e2")
            ) & Q(use_version="jireh-financial-aid-consent-v1",
                  use_digest="098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff"),
                name="jireh_syn_consent_clause_shape"),
        ]

    def clean(self):
        super().clean()
        if not self.application_id or not self.grant_id:
            return
        from jireh.runtime.customer_family_sessions import nonprivileged_family_account

        application, grant = self.application, self.grant
        if (self.action_id is None or self.action_id.int == 0
                or application.status != AidApplication.STATUS_DRAFT
                or grant.household_id != application.household_id
                or application.household.school_id != application.school_id
                or application.academic_year.school_id != application.school_id
                or not application.school.is_active or not application.household.is_active
                or not grant.is_active or grant.updated_at != self.grant_epoch
                or not nonprivileged_family_account(grant.user)):
            raise ValidationError("Invalid fictional consent scope.")
        if self.review_id and self.collection_id:
            review, collection = self.review, self.collection
            if (review.questionnaire.application_id != application.pk
                    or review.actor_user_id != grant.user_id
                    or review.questionnaire_revision != review.questionnaire.revision
                    or collection.application_id != application.pk or collection.grant_id != grant.pk
                    or collection.grant_epoch != self.grant_epoch or collection.review_id is not None
                    or collection.withdrawn_at is not None):
                raise ValidationError("Invalid fictional consent scope.")

    def save(self, *args, **kwargs):
        if not self._state.adding or self.withdrawn_at is not None:
            raise ValidationError("Fictional consent evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional consent evidence is immutable.")


class SyntheticPaymentEvent(UUIDStampedModel):
    """Immutable settlement/reversal evidence from trusted disposable fixtures only."""

    SETTLED = "SETTLED"
    REVERSED = "REVERSED"
    attempt = models.ForeignKey(SyntheticPendingPayment, on_delete=models.PROTECT)
    event_key = models.UUIDField(unique=True)
    kind = models.CharField(max_length=8, choices=[(SETTLED, "Settled"), (REVERSED, "Reversed")])
    original = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True)
    amount_cents = models.PositiveIntegerField()
    currency = models.CharField(max_length=3)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount_cents__gt=0), name="jireh_fixture_event_positive_amount"),
            models.CheckConstraint(
                condition=Q(kind="SETTLED", original__isnull=True) | Q(kind="REVERSED", original__isnull=False),
                name="jireh_fixture_event_kind_shape",
            ),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch
        from jireh.runtime.fixture_worker_policy import payment_event_scope_allowed

        attempt = SyntheticPendingPayment.objects.select_related("application", "consent_receipt", "handoff").filter(
            pk=self.attempt_id,
        ).first()
        if (attempt is None or attempt.consent_receipt_id is None
                or attempt.consent_receipt.application_id != attempt.application_id
                or attempt.consent_receipt.review_id != attempt.handoff.confirmation_id):
            raise ValidationError("Fictional settlement evidence unavailable.")
        app = attempt.application
        if not payment_event_scope_allowed(app.school_id, app.household_id, app.academic_year_id):
            raise ValidationError("Fictional settlement evidence unavailable.")
        if (self.event_key is None or self.event_key.int == 0
                or type(self.amount_cents) is not int or not 0 < self.amount_cents <= 2147483647
                or not fullmatch(r"[A-Z]{3}", self.currency or "")):
            raise ValidationError("Invalid fictional payment event.")
        if self.kind == self.REVERSED and self.original_id:
            prior = type(self).objects.filter(pk=self.original_id).first()
            if (prior is None or prior.kind != self.SETTLED or prior.attempt_id != self.attempt_id
                    or prior.amount_cents != self.amount_cents or prior.currency != self.currency):
                raise ValidationError("Reversal must identify its exact original event.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Payment event history is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Payment event history is immutable.")


class SyntheticIntakeWindow(UUIDStampedModel):
    """Immutable fixture intake episode; reopening never extends an old attempt."""

    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    opens_at = models.DateTimeField()
    closes_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["academic_year", "version"], name="jireh_intake_year_version"),
            models.CheckConstraint(condition=Q(version__gt=0), name="jireh_intake_version_positive"),
            models.CheckConstraint(condition=Q(closes_at__gt=models.F("opens_at")), name="jireh_intake_order"),
        ]

    def clean(self):
        super().clean()
        last = type(self).objects.filter(academic_year_id=self.academic_year_id).order_by("-version").first()
        if self.version != (last.version + 1 if last else 1):
            raise ValidationError("Intake changes require the next immutable episode.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Intake episodes are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Intake history is immutable.")


class SyntheticFinalSubmission(UUIDStampedModel):
    """Original encrypted submitted evidence, never a live provider-paid record."""

    application = models.OneToOneField(AidApplication, on_delete=models.PROTECT, related_name="final_submission")
    action_id = models.UUIDField(unique=True)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    consent = models.ForeignKey(SyntheticConsentReceipt, on_delete=models.PROTECT)
    settlement = models.OneToOneField(SyntheticPaymentEvent, on_delete=models.PROTECT)
    questionnaire = models.ForeignKey(SyntheticQuestionnaireDraft, on_delete=models.PROTECT)
    questionnaire_revision = models.PositiveIntegerField()
    review_digest = models.CharField(max_length=64)
    questionnaire_ciphertext = models.BinaryField(max_length=32796, editable=False)
    evidence_ciphertext = models.BinaryField(max_length=65564, editable=False)
    selection_ids = models.JSONField()
    document_ids = models.JSONField()
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(questionnaire_revision__gt=0), name="jireh_final_revision_positive"),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch
        from jireh.runtime.customer_family_sessions import nonprivileged_family_account
        from .synthetic_final_submission import fixture_final_submission_allowed, snapshot_evidence

        if not all((self.application_id, self.consent_id, self.settlement_id, self.questionnaire_id)):
            return
        app, consent, event, questionnaire = self.application, self.consent, self.settlement, self.questionnaire
        catalog_revision = SyntheticSchoolQuestionRevision.objects.filter(school_id=app.school_id,
            academic_year_id=app.academic_year_id).order_by("-revision").values_list("revision", flat=True).first()
        if (not fixture_final_submission_allowed(app.school_id, app.household_id, app.academic_year_id)
                or app.status != AidApplication.STATUS_DRAFT or not app.school.is_active or not app.household.is_active
                or self.action_id is None or self.action_id.int == 0
                or not fullmatch(r"[0-9a-f]{64}", self.review_digest or "")
                or questionnaire.application_id != app.pk or self.questionnaire_revision != questionnaire.revision
                or bytes(self.questionnaire_ciphertext) != bytes(questionnaire.ciphertext)
                or not 28 < len(self.evidence_ciphertext) <= 65564
                or consent.application_id != app.pk or consent.grant.user_id != self.actor_user_id
                or not consent.grant.is_active or consent.grant_epoch != consent.grant.updated_at
                or consent.withdrawn_at is not None or consent.review_id is None
                or consent.review.state_digest != self.review_digest
                or consent.review.questionnaire_id != questionnaire.pk
                or consent.review.questionnaire_revision != self.questionnaire_revision
                or consent.review.school_question_revision != (catalog_revision or 0)
                or event.attempt.application_id != app.pk or event.attempt.consent_receipt_id != consent.pk
                or event.kind != SyntheticPaymentEvent.SETTLED or event.amount_cents != 5500 or event.currency != "USD"
                or not nonprivileged_family_account(self.actor_user)):
            raise ValidationError("Invalid fictional submitted evidence.")
        selections = sorted(str(value) for value in app.student_selections.active().values_list("pk", flat=True))
        documents = sorted(str(value) for value in app.document_records.filter(
            state=FinancialDocument.STATE_ACTIVE,
        ).values_list("pk", flat=True))
        if not selections or not documents or self.selection_ids != selections or self.document_ids != documents:
            raise ValidationError("Submitted evidence must preserve the exact reviewed roster and documents.")
        if self.plan_id and (self.plan.school_id, self.plan.academic_year_id) != (app.school_id, app.academic_year_id):
            raise ValidationError("Submitted school policy scope mismatch.")
        # Authenticate the manifest while the external key is available. The
        # database guards protect relationships and history, not key possession.
        from .submission_contract import SubmissionContractError
        try:
            snapshot_evidence(self, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        except SubmissionContractError:
            raise ValidationError("Invalid encrypted submitted evidence.") from None

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Submitted evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Submitted evidence is immutable.")


class SyntheticFinalSubmissionAudit(UUIDStampedModel):
    """Required append-only transition event, containing no financial answers."""

    submission = models.OneToOneField(SyntheticFinalSubmission, on_delete=models.PROTECT, related_name="audit")
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    def clean(self):
        super().clean()
        if self.submission_id and self.submission.actor_user_id != self.actor_user_id:
            raise ValidationError("Submission audit actor mismatch.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Submission audit is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Submission audit is immutable.")


class _SyntheticAmendmentRecord(UUIDStampedModel):
    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT,
                                   related_name="%(class)s_records")
    action_id = models.UUIDField(unique=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        from jireh.runtime.customer_financial_policy import financial_scope_allowed

        if not self.submission_id:
            return
        app = self.submission.application
        if (getattr(settings, "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE", False) is not True
                or not financial_scope_allowed(app.school_id, app.household_id, app.academic_year_id)
                or app.status != AidApplication.STATUS_SUBMITTED
                or not app.school.is_active or not app.household.is_active
                or self.action_id is None or self.action_id.int == 0):
            raise ValidationError("Fictional amendment scope unavailable.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Amendment evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Amendment evidence is immutable.")


class SyntheticAmendmentReceipt(_SyntheticAmendmentRecord):
    """Affirmative collection evidence or a version-bound family request."""

    PURPOSE_COLLECTION = "COLLECTION"
    CORRECTION_REQUEST = "CORRECTION_REQUEST"
    WITHDRAWAL_REQUEST = "WITHDRAWAL_REQUEST"
    purpose = models.CharField(max_length=24, choices=[
        (PURPOSE_COLLECTION, "Collection consent"), (CORRECTION_REQUEST, "Correction request"),
        (WITHDRAWAL_REQUEST, "Withdrawal request"),
    ])
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    grant = models.ForeignKey("schools.HouseholdAccess", on_delete=models.PROTECT)
    grant_epoch = models.DateTimeField()
    base_version = models.PositiveIntegerField(null=True, blank=True)
    collection = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True)
    proposal = models.ForeignKey("SyntheticAmendmentProposal", on_delete=models.PROTECT, null=True, blank=True)
    review_digest = models.CharField(max_length=64, blank=True)
    use_version = models.CharField(max_length=64, blank=True)
    use_digest = models.CharField(max_length=64, blank=True)
    accuracy_version = models.CharField(max_length=64, blank=True)
    accuracy_digest = models.CharField(max_length=64, blank=True)
    reason_ciphertext = models.BinaryField(max_length=16412, default=bytes, blank=True, editable=False)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(
                Q(purpose="COLLECTION", base_version__isnull=True, collection__isnull=True,
                  proposal__isnull=True, review_digest="", accuracy_version="", accuracy_digest="")
                | Q(purpose="CORRECTION_REQUEST", base_version__gt=0, base_version__isnull=False, collection__isnull=False,
                    proposal__isnull=False)
                | Q(purpose="WITHDRAWAL_REQUEST", base_version__gt=0, base_version__isnull=False, collection__isnull=True,
                    proposal__isnull=True, accuracy_version="", accuracy_digest="")
            ), name="jireh_amend_receipt_shape"),
            models.UniqueConstraint(fields=["proposal"], condition=Q(purpose="CORRECTION_REQUEST"),
                                    name="jireh_amend_one_request_proposal"),
            models.UniqueConstraint(fields=["submission", "grant", "grant_epoch"],
                condition=Q(purpose="COLLECTION", withdrawn_at__isnull=True),
                name="jireh_amend_current_collection"),
        ]

    def clean(self):
        super().clean()
        from .submission_contract import (
            ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION,
        )
        if not self.submission_id or not self.grant_id:
            return
        app, grant = self.submission.application, self.grant
        if (grant.household_id != app.household_id or grant.user_id != self.actor_user_id
                or not grant.is_active or not grant.user.is_active or self.grant_epoch != grant.updated_at
                or self.withdrawn_at is not None):
            raise ValidationError("Amendment requester scope mismatch.")
        if self.purpose in (self.PURPOSE_COLLECTION, self.CORRECTION_REQUEST) and (
                self.use_version != USE_CONSENT_VERSION or self.use_digest != USE_CONSENT_SHA256):
            raise ValidationError("Amendment use consent required.")
        if self.purpose == self.PURPOSE_COLLECTION:
            if self.reason_ciphertext:
                raise ValidationError("Collection receipt cannot contain a request reason.")
            return
        if not 28 < len(self.reason_ciphertext) <= 16412:
            raise ValidationError("Encrypted amendment reason required.")
        if self.purpose == self.CORRECTION_REQUEST:
            if (self.accuracy_version != ACCURACY_VERSION or self.accuracy_digest != ACCURACY_SHA256
                    or not self.proposal_id or not self.collection_id
                    or self.proposal.submission_id != self.submission_id
                    or self.proposal.collection_id != self.collection_id
                    or self.proposal.base_version != self.base_version
                    or self.proposal.review_digest != self.review_digest
                    or self.collection.actor_user_id != self.actor_user_id
                    or self.collection.grant_epoch != self.grant_epoch
                    or self.collection.purpose != self.PURPOSE_COLLECTION or self.collection.withdrawn_at is not None):
                raise ValidationError("Amendment review and consent binding mismatch.")


class SyntheticAmendmentProposal(_SyntheticAmendmentRecord):
    """Immutable encrypted proposed financial answers; never effective on save."""

    collection = models.ForeignKey(SyntheticAmendmentReceipt, on_delete=models.PROTECT)
    base_version = models.PositiveIntegerField()
    base_decision = models.ForeignKey("SyntheticAmendmentDecision", on_delete=models.PROTECT, null=True, blank=True)
    review_digest = models.CharField(max_length=64)
    answers_ciphertext = models.BinaryField(max_length=32796, editable=False)
    evidence_ciphertext = models.BinaryField(max_length=65564, editable=False)
    selection_ids = models.JSONField()
    document_ids = models.JSONField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(Q(base_version=1, base_decision__isnull=True)
                | Q(base_version__gt=1, base_decision__isnull=False)), name="jireh_amend_base_binding"),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch

        if not self.submission_id or not self.collection_id:
            return
        collection = self.collection
        if (collection.submission_id != self.submission_id
                or collection.purpose != SyntheticAmendmentReceipt.PURPOSE_COLLECTION
                or collection.withdrawn_at is not None
                or not fullmatch(r"[0-9a-f]{64}", self.review_digest or "")
                or not 28 < len(self.answers_ciphertext) <= 32796
                or not 28 < len(self.evidence_ciphertext) <= 65564
                or self.selection_ids != self.submission.selection_ids
                or self.document_ids != self.submission.document_ids):
            raise ValidationError("Invalid proposed amendment evidence.")
        if self.base_decision_id and (
                self.base_decision.submission_id != self.submission_id
                or self.base_decision.outcome != SyntheticAmendmentDecision.APPROVED
                or self.base_decision.applied_version != self.base_version):
            raise ValidationError("Amendment base version mismatch.")


class SyntheticAmendmentDecision(_SyntheticAmendmentRecord):
    """Separate authorized review outcome and immutable effective-version audit."""

    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    request = models.OneToOneField(SyntheticAmendmentReceipt, on_delete=models.PROTECT,
                                  related_name="decision")
    reviewer_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewer_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    outcome = models.CharField(max_length=16, choices=[(APPROVED, "Approved"), (REJECTED, "Rejected")])
    applied_version = models.PositiveIntegerField(null=True, blank=True)
    reason_ciphertext = models.BinaryField(max_length=16412, editable=False)

    class Meta:
        permissions = [("review_synthetic_submission_amendment", "Review fictional submitted amendments")]
        constraints = [
            models.CheckConstraint(condition=(Q(outcome="APPROVED", applied_version__gt=1, applied_version__isnull=False)
                | Q(outcome="REJECTED", applied_version__isnull=True)), name="jireh_amend_decision_shape"),
            models.UniqueConstraint(fields=["submission", "applied_version"],
                condition=Q(applied_version__isnull=False), name="jireh_amend_version_unique"),
        ]

    def clean(self):
        super().clean()
        if not self.submission_id or not self.request_id or not self.reviewer_grant_id:
            return
        from jireh.schools.models import SchoolStaffAccess
        request = self.request
        grant = SchoolStaffAccess.objects.select_related("user").filter(
            pk=self.reviewer_grant_id, school_id=self.submission.application.school_id,
            user_id=self.reviewer_user_id, is_active=True, role="AID_DIRECTOR",
        ).first()
        if (request.submission_id != self.submission_id
                or request.purpose == SyntheticAmendmentReceipt.PURPOSE_COLLECTION
                or request.actor_user_id == self.reviewer_user_id
                or grant is None or grant.school_id != self.submission.application.school_id
                or grant.user_id != self.reviewer_user_id or not grant.is_active
                or grant.role != "AID_DIRECTOR" or not grant.user.is_active or grant.user.is_superuser
                or not 28 < len(self.reason_ciphertext) <= 16412):
            raise ValidationError("Amendment reviewer scope mismatch.")
        from django.contrib.auth import get_user_model
        permission = dict(codename="review_synthetic_submission_amendment",
                          content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision")
        actor = get_user_model().objects.get(pk=self.reviewer_user_id)
        if (not actor.is_active or actor.is_superuser or (not actor.user_permissions.filter(**permission).exists()
                and not actor.groups.filter(permissions__codename=permission["codename"],
                    permissions__content_type__app_label=permission["content_type__app_label"],
                    permissions__content_type__model=permission["content_type__model"]).exists())):
            raise ValidationError("Separate amendment review permission required.")
        from jireh.schools.models import HouseholdAccess
        from .synthetic_amendments import (
            _collection, _current_base, _key, _read_reason, _receipt_current, _request_evidence,
        )
        if self.outcome == self.APPROVED:
            request = SyntheticAmendmentReceipt.objects.select_related("proposal", "collection").get(pk=self.request_id)
            requester = HouseholdAccess.objects.select_related("user").filter(pk=request.grant_id).first()
            if requester is None or not _receipt_current(request, requester):
                raise ValidationError("Current amendment request required.")
            if request.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST and (
                    _collection(self.submission, requester, request.collection_id) is None):
                raise ValidationError("Current amendment collection consent required.")
        try:
            key = _key(None)
            _read_reason(self, key)
            _request_evidence(request, key)
            if self.outcome == self.APPROVED:
                current = _current_base(self.submission, request.base_version, key)
                if self.applied_version != current["version"] + 1:
                    raise ValidationError("Next amendment version required.")
        except ValueError:
            raise ValidationError("Current valid amendment evidence required.") from None


class _SyntheticSubmittedAidRecord(UUIDStampedModel):
    """Append-only isolated assessment/decision evidence, separate from the demo."""

    action_id = models.UUIDField(unique=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        if (getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is not True
                or self.action_id is None or self.action_id.int == 0):
            raise ValidationError("Fictional submitted aid action unavailable.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Submitted aid history is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Submitted aid history is immutable.")


class SyntheticResidenceReview(_SyntheticSubmittedAidRecord):
    """Director review of one document in an immutable fictional source version."""

    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT)
    amendment = models.ForeignKey(SyntheticAmendmentDecision, on_delete=models.PROTECT, null=True, blank=True)
    document = models.ForeignKey(FinancialDocument, on_delete=models.PROTECT)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewer_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    source_version = models.PositiveIntegerField()
    source_digest = models.CharField(max_length=64)
    document_sha256 = models.CharField(max_length=64)
    evidence_authenticator = models.CharField(max_length=64, editable=False)
    evidence_method = models.CharField(max_length=64)
    effective_on = models.DateField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["submission", "source_version"], name="jireh_residence_source_unique"),
            models.CheckConstraint(
                condition=Q(source_version=1, amendment__isnull=True) | Q(source_version__gt=1, amendment__isnull=False),
                name="jireh_residence_source_shape",
            ),
        ]

    def save(self, *args, **kwargs):
        raise ValidationError("Use the authorized submitted residence review service.")

    def _append(self):
        return super().save(force_insert=True)


class SyntheticSchoolQuestionRevision(_SyntheticSubmittedAidRecord):
    """Immutable scoped synthetic school-question publication history."""

    school = models.ForeignKey(School, on_delete=models.PROTECT)
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    actor_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    catalog_payload = models.JSONField()
    catalog_sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["school", "academic_year", "revision"],
                                    name="jireh_school_question_revision"),
            models.CheckConstraint(condition=Q(revision__gt=0, catalog_sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_school_question_metadata"),
        ]

    def as_definitions(self):
        from .questionnaire_validation import QuestionnaireValidationError
        from .school_question_versions import school_question_catalog_definitions, school_question_catalog_digest

        if self.catalog_sha256 != school_question_catalog_digest(self.catalog_payload):
            raise QuestionnaireValidationError("school_question_catalog_integrity")
        return school_question_catalog_definitions(self.catalog_payload, school_id=self.school_id,
            academic_year_id=self.academic_year_id, revision=self.revision)

    def clean(self):
        super().clean()
        if self.school_id and self.academic_year_id and self.created_by_id and self.actor_grant_id:
            from .submitted_aid import validate_school_question_record

            validate_school_question_record(self)


class SyntheticAidPolicyRevision(_SyntheticSubmittedAidRecord):
    """Explicit school/year rules; no commercial policy is supplied by default."""

    school = models.ForeignKey(School, on_delete=models.PROTECT)
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT)
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    version = models.CharField(max_length=64)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    actor_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    policy_payload = models.JSONField()
    policy_sha256 = models.CharField(max_length=64)

    class Meta:
        permissions = [("configure_synthetic_aid_policy", "Configure fictional submitted aid policy")]
        constraints = [
            models.UniqueConstraint(fields=["school", "academic_year", "revision"],
                                    name="jireh_sub_aid_policy_revision"),
            models.UniqueConstraint(fields=["school", "academic_year", "version"],
                                    name="jireh_sub_aid_policy_version"),
            models.CheckConstraint(condition=Q(revision__gt=0), name="jireh_sub_aid_policy_positive"),
        ]

    def clean(self):
        super().clean()
        if self.school_id and self.academic_year_id and self.plan_id and self.created_by_id and self.actor_grant_id:
            from .submitted_aid import validate_policy_record

            validate_policy_record(self)


class SyntheticTaxWageReview(_SyntheticSubmittedAidRecord):
    """Encrypted, append-only fictional tax comparison; never an assessment approval."""

    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT)
    policy = models.ForeignKey(SyntheticAidPolicyRevision, on_delete=models.PROTECT)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewer_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    source_version = models.PositiveIntegerField()
    tax_year = models.PositiveSmallIntegerField()
    confirmation_digest = models.CharField(max_length=64, unique=True)
    reviewed_at = models.DateTimeField()
    review_ciphertext = models.BinaryField(max_length=32796, editable=False)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(source_version__gte=1, tax_year=2025),
                                   name="jireh_tax_wage_review_source"),
        ]

    def clean(self):
        super().clean()
        from jireh.runtime.restricted_admission import restricted_profile_available, restricted_profile_requested
        from .synthetic_tax_wage_documents import tax_wage_runtime_enabled

        if ((restricted_profile_requested() and not restricted_profile_available("customer"))
                or not tax_wage_runtime_enabled()
                or not self.review_ciphertext or not 28 < len(self.review_ciphertext) <= 32796):
            raise ValidationError("Fictional tax wage review unavailable.")

    def save(self, *args, **kwargs):
        raise ValidationError("Use the authorized tax wage review service.")

    def _append(self):
        from jireh.runtime.restricted_admission import restricted_profile_requested

        if restricted_profile_requested():
            raise ValidationError("Restricted tax reviews require the private journal.")
        return super().save(force_insert=True)


class SyntheticGeographicAssessmentAdmission(GrantImmutableBinding, UUIDStampedModel):
    """Trusted, version-specific admission for an independently evaluated fictional case."""

    IMMUTABLE_FIELDS = ("id", "created_at", "scope_id", "submission_id", "source_version",
                        "source_decision_id", "policy_id", "policy_revision", "plan_id", "fixture_id",
                        "fixture_revision", "fixture_sha256", "result_sha256", "fixture_ciphertext", "expires_at")
    scope = models.ForeignKey(SyntheticFinancialScopeAdmission, on_delete=models.PROTECT, related_name="+")
    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT, related_name="+")
    source_version = models.PositiveIntegerField()
    source_decision = models.ForeignKey(SyntheticAmendmentDecision, on_delete=models.PROTECT,
                                        null=True, blank=True, related_name="+")
    policy = models.ForeignKey(SyntheticAidPolicyRevision, on_delete=models.PROTECT, related_name="+")
    policy_revision = models.PositiveIntegerField()
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT, related_name="+")
    fixture_id = models.UUIDField()
    fixture_revision = models.PositiveIntegerField()
    fixture_sha256 = models.CharField(max_length=64)
    result_sha256 = models.CharField(max_length=64)
    fixture_ciphertext = models.BinaryField(max_length=262172, editable=False)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["submission", "fixture_id", "fixture_revision"],
                                    name="jireh_geographic_admission_fixture"),
            models.CheckConstraint(condition=Q(source_version=1, source_decision__isnull=True)
                                   | Q(source_version__gt=1, source_decision__isnull=False),
                                   name="jireh_geographic_admission_source"),
            models.CheckConstraint(condition=Q(fixture_revision__gt=0, policy_revision__gt=0,
                                               fixture_sha256__regex=r"^[0-9a-f]{64}$",
                                               result_sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_geographic_admission_metadata"),
            models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at")),
                                   name="jireh_geographic_admission_revocation"),
        ]

    def clean(self):
        super().clean()
        if self._state.adding:
            from .durable_geographic_admission import decode_assessment_admission
            from .submitted_aid_policy import SubmittedAidError

            try:
                if self.revoked_at is not None or _live_synthetic_admission(self.scope_id) is None:
                    raise SubmittedAidError("assessment_admission_unavailable")
                decode_assessment_admission(self, self.submission)
            except (SubmittedAidError, AttributeError, SyntheticFinalSubmission.DoesNotExist):
                raise ValidationError("Geographic assessment admission unavailable.") from None
        else:
            prior = type(self).objects.filter(pk=self.pk).values("revoked_at").first()
            if prior is None or (prior["revoked_at"] is not None and prior["revoked_at"] != self.revoked_at):
                raise ValidationError("Geographic assessment admission revocation is terminal.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Geographic assessment admission history is immutable.")


class SyntheticSubmittedAssessment(_SyntheticSubmittedAidRecord):
    """Frozen evaluation of one submitted version using one explicit policy."""

    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT)
    source_version = models.PositiveIntegerField()
    source_decision = models.ForeignKey(SyntheticAmendmentDecision, on_delete=models.PROTECT, null=True, blank=True)
    policy = models.ForeignKey(SyntheticAidPolicyRevision, on_delete=models.PROTECT)
    plan = models.ForeignKey(FictionalSchoolPlanRevision, on_delete=models.PROTECT)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    actor_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    fixture_id = models.UUIDField()
    fixture_revision = models.PositiveIntegerField()
    assessed_at = models.DateTimeField()
    valid_until = models.DateTimeField()
    evidence_ciphertext = models.BinaryField(max_length=262172, editable=False)
    evidence_sha256 = models.CharField(max_length=64)
    result_payload = models.JSONField()

    class Meta:
        permissions = [("assess_synthetic_submitted_aid", "Assess fictional submitted aid evidence")]
        constraints = [
            models.CheckConstraint(condition=(Q(source_version=1, source_decision__isnull=True)
                | Q(source_version__gt=1, source_decision__isnull=False)), name="jireh_sub_assessment_source"),
            models.CheckConstraint(condition=Q(fixture_revision__gt=0), name="jireh_sub_assessment_fixture_rev"),
            models.CheckConstraint(condition=Q(valid_until__gt=models.F("assessed_at")),
                                   name="jireh_sub_assessment_validity"),
        ]

    def clean(self):
        super().clean()
        if (self.submission_id and self.policy_id and self.plan_id
                and self.actor_user_id and self.actor_grant_id):
            from .submitted_aid import validate_assessment_record

            validate_assessment_record(self)


class SyntheticStudentAidDecision(_SyntheticSubmittedAidRecord):
    """One authorized student/bucket slot or its explicit replacement."""

    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT)
    assessment = models.ForeignKey(SyntheticSubmittedAssessment, on_delete=models.PROTECT)
    selection = models.ForeignKey(AidApplicationStudent, on_delete=models.PROTECT)
    bucket = models.CharField(max_length=16, choices=[
        ("need", "Need"), ("mission", "Mission"), ("marketing", "Marketing/enrollment"),
        ("merit", "Merit"), ("hardship", "Hardship"),
    ])
    revision = models.PositiveIntegerField()
    supersedes = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="successor")
    amount_cents = models.PositiveBigIntegerField()
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    actor_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    reason_ciphertext = models.BinaryField(max_length=16412, editable=False)

    class Meta:
        permissions = [("decide_synthetic_student_aid", "Decide fictional submitted student aid")]
        constraints = [
            models.UniqueConstraint(fields=["submission", "selection", "bucket", "revision"],
                                    name="jireh_sub_decision_slot_revision"),
            models.CheckConstraint(condition=(Q(revision=1, supersedes__isnull=True)
                | Q(revision__gt=1, supersedes__isnull=False)), name="jireh_sub_decision_predecessor"),
            models.CheckConstraint(condition=Q(bucket__in=["need", "mission", "marketing", "merit", "hardship"]),
                                   name="jireh_sub_decision_bucket"),
        ]

    def clean(self):
        super().clean()
        if (self.submission_id and self.assessment_id and self.selection_id
                and self.actor_user_id and self.actor_grant_id):
            from .submitted_aid import validate_decision_record

            validate_decision_record(self)

    def save(self, *args, **kwargs):
        raise ValidationError("Record a student aid decision together with its required audit.")

    def _save_with_audit(self, metadata):
        from django.db import transaction

        with transaction.atomic():
            super().save(force_insert=True)
            SyntheticStudentAidDecisionAudit.objects.create(
                decision=self, actor_user_id=self.actor_user_id, action_id=self.action_id, metadata=metadata,
            )
        return self


class SyntheticStudentAidDecisionAudit(_SyntheticSubmittedAidRecord):
    """Required atomic record of the policy, actor and checked budget transition."""

    decision = models.OneToOneField(SyntheticStudentAidDecision, on_delete=models.PROTECT, related_name="audit")
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    metadata = models.JSONField()

    def clean(self):
        super().clean()
        if self.decision_id and self.actor_user_id:
            from .submitted_aid import validate_decision_audit_record

            validate_decision_audit_record(self)


class SyntheticContributorGrant(GrantImmutableBinding, UUIDStampedModel):
    """Trusted synthetic contributor authorization, never issued by an HTTP runtime.

    Each grant binds one questionnaire revision. Earlier grant identities and
    revocations remain immutable when a trusted issuer authorizes a new revision.
    """

    IMMUTABLE_FIELDS = ("id", "created_at", "scope_id", "application_id", "user_id",
                        "member_id", "questionnaire_revision", "expires_at", "binding_sha256")
    scope = models.ForeignKey(SyntheticFinancialScopeAdmission, on_delete=models.PROTECT, related_name="+")
    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    member_id = models.UUIDField()
    questionnaire_revision = models.PositiveIntegerField()
    expires_at = models.DateTimeField()
    binding_sha256 = models.CharField(max_length=64)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["application", "member_id", "questionnaire_revision"],
                                    name="jireh_contributor_grant_member_rev"),
            models.UniqueConstraint(fields=["application", "user", "questionnaire_revision"],
                                    name="jireh_contributor_grant_user_rev"),
            models.CheckConstraint(condition=Q(questionnaire_revision__gt=0),
                                   name="jireh_contributor_grant_positive"),
            models.CheckConstraint(condition=Q(binding_sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_contributor_grant_digest"),
            models.CheckConstraint(condition=Q(expires_at__gt=models.F("created_at")),
                                   name="jireh_contributor_grant_expiry"),
            models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at")),
                                   name="jireh_contributor_grant_revocation"),
        ]

    def clean(self):
        super().clean()
        from datetime import UTC
        from hashlib import sha256
        from django.contrib.auth import get_user_model
        from django.utils import timezone
        from jireh.runtime.customer_family_sessions import nonprivileged_family_account
        from jireh.schools.models import HouseholdAccess

        if (not all(isinstance(value, uuid.UUID) and value.int for value in
                    (self.pk, self.scope_id, self.application_id, self.member_id))
                or type(self.user_id) is not int or self.user_id <= 0
                or type(self.questionnaire_revision) is not int or self.questionnaire_revision <= 0
                or self.expires_at is None or timezone.is_naive(self.expires_at)):
            raise ValidationError("Exact contributor grant identities are required.")
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).values("revoked_at").first()
            if old is None or (old["revoked_at"] is not None and old["revoked_at"] != self.revoked_at):
                raise ValidationError("Contributor grant revocation cannot be rewritten.")
            return
        if self.revoked_at is not None or self.expires_at <= timezone.now():
            raise ValidationError("Contributor grant must start current and unrevoked.")
        admission = _live_synthetic_admission(self.scope_id)
        actor = get_user_model().objects.filter(pk=self.user_id).first()
        if (admission is None or actor is None or not nonprivileged_family_account(actor)
                or HouseholdAccess.objects.filter(user_id=self.user_id,
                    household_id=admission["household_id"], is_active=True).exists()
                or not AidApplication.objects.filter(pk=self.application_id,
                    status=AidApplication.STATUS_DRAFT, **admission).exists()
                or not SyntheticQuestionnaireDraft.objects.filter(application_id=self.application_id,
                    revision=self.questionnaire_revision).exists()):
            raise ValidationError("Contributor grant scope unavailable.")
        previous = type(self).objects.filter(application_id=self.application_id)
        if (previous.filter(member_id=self.member_id).exclude(user_id=self.user_id).exists()
                or previous.filter(user_id=self.user_id).exclude(member_id=self.member_id).exists()):
            raise ValidationError("Contributor identity cannot be reassigned.")
        values = (self.pk, self.user_id, admission["school_id"], admission["household_id"],
                  admission["academic_year_id"], self.application_id, self.member_id,
                  self.questionnaire_revision, self.expires_at.astimezone(UTC).isoformat())
        if self.binding_sha256 != sha256("|".join(map(str, values)).encode("ascii")).hexdigest():
            raise ValidationError("Contributor grant binding is invalid.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Contributor grant history is immutable.")


class SyntheticContributorEvidence(UUIDStampedModel):
    """Append-only private evidence for a pre-authorized disposable contributor."""

    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    grant_id = models.UUIDField()
    member_id = models.UUIDField()
    action_id = models.UUIDField(unique=True)
    questionnaire_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField()
    grant_sha256 = models.CharField(max_length=64)
    policy_sha256 = models.CharField(max_length=64)
    reporting_year = models.PositiveIntegerField()
    balance_date = models.CharField(max_length=10)
    ciphertext = models.BinaryField(max_length=32796, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["grant_id", "revision"], name="jireh_private_contributor_revision"),
            models.CheckConstraint(condition=Q(revision__gt=0, questionnaire_revision__gt=0),
                                   name="jireh_private_contributor_positive"),
        ]

    def save(self, *args, **kwargs):
        raise ValidationError("Use the authorized private contributor evidence service.")

    def _append(self):
        if not self._state.adding:
            raise ValidationError("Private contributor evidence is immutable.")
        return super().save(force_insert=True)

    def delete(self, *args, **kwargs):
        raise ValidationError("Private contributor evidence is immutable.")


class SyntheticContributorEvidenceReview(UUIDStampedModel):
    """Immutable school verification of one private evidence revision, not an award."""

    evidence = models.OneToOneField(SyntheticContributorEvidence, on_delete=models.PROTECT, related_name="school_review")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewer_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    action_id = models.UUIDField(unique=True)
    evidence_sha256 = models.CharField(max_length=64)
    outcome = models.CharField(max_length=20, choices=[("VERIFIED", "Reviewed evidence"),
                                                       ("NEEDS_CORRECTION", "Needs correction")])

    class Meta:
        permissions = [("review_private_contributor_evidence", "Review private fictional contributor evidence")]
        constraints = [models.CheckConstraint(condition=Q(outcome__in=["VERIFIED", "NEEDS_CORRECTION"]),
                                               name="jireh_private_contributor_review_outcome")]

    def save(self, *args, **kwargs):
        raise ValidationError("Use the authorized private contributor review service.")

    def _append(self):
        if not self._state.adding:
            raise ValidationError("Private contributor review is immutable.")
        return super().save(force_insert=True)

    def delete(self, *args, **kwargs):
        raise ValidationError("Private contributor review is immutable.")


class SyntheticContributorReconciliation(UUIDStampedModel):
    """Immutable school decision on an exact, non-aggregated private evidence basis."""

    application = models.ForeignKey(AidApplication, on_delete=models.PROTECT)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reviewer_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    action_id = models.UUIDField(unique=True)
    basis = models.JSONField()
    basis_sha256 = models.CharField(max_length=64)
    registry_sha256 = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    outcome = models.CharField(max_length=20, choices=[("INCLUDED", "Already included in household record"),
                                                       ("NEEDS_CORRECTION", "Needs correction")])

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(outcome__in=["INCLUDED", "NEEDS_CORRECTION"]),
                                   name="jireh_private_reconciliation_outcome"),
            models.UniqueConstraint(fields=["application", "basis_sha256"], name="jireh_private_reconciliation_basis"),
        ]

    def save(self, *args, **kwargs):
        raise ValidationError("Use the authorized private reconciliation service.")

    def _append(self):
        if not self._state.adding:
            raise ValidationError("Private reconciliation is immutable.")
        return super().save(force_insert=True)

    def delete(self, *args, **kwargs):
        raise ValidationError("Private reconciliation is immutable.")


class SyntheticDirectorAwardSessionEvent(_SyntheticSubmittedAidRecord):
    """Immutable events for a fictional director award cycle."""

    CONFIGURED = "CONFIGURED"
    BUCKETS_SAVED = "BUCKETS_SAVED"
    AWARDS_STAGED = "AWARDS_STAGED"
    PREVIEWED = "PREVIEWED"
    COMMITTED = "COMMITTED"
    VERIFIED = "VERIFIED"
    STAGES = (CONFIGURED, BUCKETS_SAVED, AWARDS_STAGED, PREVIEWED, COMMITTED, VERIFIED)
    MAX_CIPHERTEXT_BYTES = 262172

    session_id = models.UUIDField()
    school = models.ForeignKey(School, on_delete=models.PROTECT)
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    actor_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    stage = models.CharField(max_length=16)
    payload_ciphertext = models.BinaryField(max_length=MAX_CIPHERTEXT_BYTES, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("session_id", "revision"),
                                    name="jireh_dir_session_revision"),
            models.CheckConstraint(condition=Q(revision__gt=0, stage__in=(
                "CONFIGURED", "BUCKETS_SAVED", "AWARDS_STAGED", "PREVIEWED", "COMMITTED", "VERIFIED")),
                name="jireh_dir_session_stage"),
        ]

    def clean(self):
        super().clean()
        from .director_award_session import validate_session_event

        validate_session_event(self)


class SyntheticInformationRequestEvent(UUIDStampedModel):
    """Append-only confidential correspondence on a submitted fictional case."""

    STAGES = ("DRAFT", "PUBLISH", "RESPOND", "RESUME", "DELIVERY_ATTEMPT", "DELIVERY_OUTCOME")
    MAX_CIPHERTEXT_BYTES = 65564

    submission = models.ForeignKey(SyntheticFinalSubmission, on_delete=models.PROTECT)
    request_id = models.UUIDField()
    action_id = models.UUIDField(unique=True)
    revision = models.PositiveIntegerField()
    stage = models.CharField(max_length=16)
    source_version = models.PositiveIntegerField()
    source_digest = models.CharField(max_length=64)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    director_grant = models.ForeignKey("schools.SchoolStaffAccess", on_delete=models.PROTECT, null=True, blank=True)
    household_grant = models.ForeignKey("schools.HouseholdAccess", on_delete=models.PROTECT, null=True, blank=True)
    grant_epoch = models.DateTimeField()
    payload_ciphertext = models.BinaryField(max_length=MAX_CIPHERTEXT_BYTES, editable=False)

    delivery_attempt_id = models.UUIDField(null=True, blank=True)
    recipient_binding_digest = models.CharField(max_length=64, null=True, blank=True)
    delivery_outcome = models.CharField(max_length=16, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("request_id", "revision"), name="jireh_info_request_revision"),
            models.CheckConstraint(condition=Q(revision__gt=0, source_version__gt=0,
                source_digest__regex=r"^[0-9a-f]{64}$"), name="jireh_info_request_metadata"),
            models.CheckConstraint(condition=(
                Q(stage__in=("DRAFT", "PUBLISH", "RESUME", "DELIVERY_ATTEMPT", "DELIVERY_OUTCOME"), director_grant__isnull=False, household_grant__isnull=True)
                | Q(stage="RESPOND", director_grant__isnull=True, household_grant__isnull=False)),
                name="jireh_info_request_role"),
            models.CheckConstraint(condition=(
                Q(stage__in=("DRAFT", "PUBLISH", "RESPOND", "RESUME"), delivery_attempt_id__isnull=True,
                  recipient_binding_digest__isnull=True, delivery_outcome__isnull=True)
                | (Q(delivery_attempt_id__isnull=False, recipient_binding_digest__isnull=False,
                     recipient_binding_digest__regex=r"^[0-9a-f]{64}$")
                   & (Q(stage="DELIVERY_ATTEMPT", delivery_outcome__isnull=True)
                      | Q(stage="DELIVERY_OUTCOME", delivery_outcome__isnull=False,
                          delivery_outcome__in=("SMTP_ACCEPTED", "FAILED", "AMBIGUOUS", "CONFIRMED", "BOUNCED"))))),
                name="jireh_info_delivery_fields"),
            models.UniqueConstraint(fields=("delivery_attempt_id",), condition=Q(stage="DELIVERY_ATTEMPT"),
                name="jireh_info_delivery_attempt"),
        ]

    def clean(self):
        super().clean()
        from .information_request_storage import validate_event_record

        validate_event_record(self)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Information request history is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Information request history is immutable.")


# Register the isolated E08 storage models with Django model discovery.
from .award_response_db_models import (  # noqa: E402, F401
    SyntheticAwardResponseEvent,
    SyntheticAwardResponseHead,
    SyntheticAwardResponseOffer,
)
