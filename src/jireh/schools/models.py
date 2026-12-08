"""Independent school, household, and student identities.

No HTTP endpoints or access grants are provided by these models. A student's
link to two households does not expose either household's financial records.
Application services must use authenticated school scope and authorize each
household separately before reading sensitive data.
"""

import uuid

from django.conf import settings
from django.contrib.sessions.base_session import AbstractBaseSession
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q


class RestrictedCustomerSession(AbstractBaseSession):
    """Customer bearer sessions in a table unavailable to the operator login."""

    @classmethod
    def get_session_store_class(cls):
        from jireh.runtime.restricted_customer_sessions import SessionStore

        return SessionStore


class RestrictedOperatorSession(AbstractBaseSession):
    """Operator bearer sessions in a table unavailable to the customer login."""

    @classmethod
    def get_session_store_class(cls):
        from jireh.runtime.restricted_operator_sessions import SessionStore

        return SessionStore


class ScopedQuerySet(models.QuerySet):
    def for_school(self, school_id):
        if not school_id:
            raise ValueError("school_id is required")
        return self.filter(school_id=school_id)


class LinkQuerySet(models.QuerySet):
    def for_school(self, school_id):
        if not school_id:
            raise ValueError("school_id is required")
        return self.filter(
            household__school_id=school_id,
            student__school_id=school_id,
        )


class UUIDStampedModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        # Validate direct writes. Bulk/update/raw operations bypass this hook;
        # future APIs must not use those paths for linked identities.
        self.full_clean()
        return super().save(*args, **kwargs)


class School(UUIDStampedModel):
    code = models.SlugField(max_length=64, unique=True)
    name = models.CharField(max_length=255)
    timezone = models.CharField(max_length=64, default="UTC")
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class AcademicYear(UUIDStampedModel):
    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="academic_years"
    )
    name = models.CharField(max_length=32)
    start_date = models.DateField()
    end_date = models.DateField()

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "name"], name="jireh_school_year_unique"
            ),
            models.CheckConstraint(
                condition=Q(end_date__gt=F("start_date")),
                name="jireh_year_end_after_start",
            ),
        ]

    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.end_date <= self.start_date:
            raise ValidationError({"end_date": "Must be after start_date."})


class Household(UUIDStampedModel):
    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="households"
    )
    name = models.CharField(max_length=160)
    is_active = models.BooleanField(default=True)

    objects = ScopedQuerySet.as_manager()

    def __str__(self):
        return self.name


class Student(UUIDStampedModel):
    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="students"
    )
    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)

    objects = ScopedQuerySet.as_manager()

    def __str__(self):
        return f"{self.first_name} {self.last_name}"


class HouseholdStudent(UUIDStampedModel):
    """School-bounded link; not a household visibility/permission grant."""

    household = models.ForeignKey(
        Household, on_delete=models.PROTECT, related_name="student_links"
    )
    student = models.ForeignKey(
        Student, on_delete=models.PROTECT, related_name="household_links"
    )

    objects = LinkQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["household", "student"],
                name="jireh_household_student_unique",
            ),
        ]

    def clean(self):
        super().clean()
        if not self.household_id or not self.student_id:
            return
        if self.household.school_id != self.student.school_id:
            raise ValidationError(
                "Household and student must belong to the same school."
            )




class GrantImmutableBinding(models.Model):
    """Protect a persisted grant's identity through ordinary Django saves.

    Privileged database writers and QuerySet.update() bypass clean(); on
    PostgreSQL, migration schools.0004 also blocks direct UPDATE and DELETE.
    The active flag may be changed for revocation; authorization to change
    that flag and to create grants is a separate, not-yet-exposed workflow.
    """

    IMMUTABLE_FIELDS = ()

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original_grant_id = self.pk

    def clean(self):
        super().clean()
        if self._state.adding:
            return
        if self.pk != self._original_grant_id:
            raise ValidationError({"id": "A persisted grant ID is immutable."})
        previous = type(self).objects.filter(pk=self.pk).values(
            *self.IMMUTABLE_FIELDS
        ).first()
        if previous is None:
            return
        changed = {
            name: "A grant's existing identity cannot be reassigned."
            for name in self.IMMUTABLE_FIELDS
            if getattr(self, name) != previous[name]
        }
        if changed:
            raise ValidationError(changed)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Access grants cannot be deleted; revoke them using is_active."
        )

class SyntheticFinancialScopeAdmission(GrantImmutableBinding, UUIDStampedModel):
    """Migration-owned synthetic scope receipt; not an actor grant or runtime switch.

    One receipt per scope is retained permanently. Revocation is terminal.
    Only a trusted migration writer may issue or revoke a receipt.
    """

    IMMUTABLE_FIELDS = (
        "id", "created_at", "school_id", "household_id", "academic_year_id", "evidence_sha256",
    )

    evidence_sha256 = models.CharField(max_length=64)
    revoked_at = models.DateTimeField(null=True, blank=True)
    academic_year = models.ForeignKey(AcademicYear, on_delete=models.PROTECT, related_name="+")
    household = models.ForeignKey(Household, on_delete=models.PROTECT, related_name="+")
    school = models.ForeignKey(School, on_delete=models.PROTECT, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["school", "household", "academic_year"],
                                    name="jireh_unique_synthetic_financial_scope"),
            models.CheckConstraint(condition=Q(evidence_sha256__regex=r"^[0-9a-f]{64}$"),
                                   name="jireh_financial_scope_evidence_digest"),
            models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=F("created_at")),
                                   name="jireh_financial_scope_revocation_time"),
        ]

    def clean(self):
        super().clean()
        from re import fullmatch

        if not all(isinstance(value, uuid.UUID) and value.int for value in
                   (self.pk, self.school_id, self.household_id, self.academic_year_id)):
            raise ValidationError("Nonzero synthetic scope identities are required.")
        if not isinstance(self.evidence_sha256, str) or not fullmatch(r"[0-9a-f]{64}", self.evidence_sha256):
            raise ValidationError({"evidence_sha256": "An exact SHA-256 evidence identity is required."})
        if self._state.adding:
            if self.revoked_at is not None:
                raise ValidationError("A scope receipt must start unrevoked.")
            if not Household.objects.filter(
                pk=self.household_id, school_id=self.school_id, is_active=True,
                school__is_active=True, school__academic_years__pk=self.academic_year_id,
            ).exists():
                raise ValidationError("The synthetic scope is unavailable or crosses schools.")
        else:
            previous = type(self).objects.filter(pk=self.pk).values("revoked_at").first()
            if previous is None:
                raise ValidationError("The persisted scope receipt is unavailable.")
            if previous["revoked_at"] is not None and self.revoked_at != previous["revoked_at"]:
                raise ValidationError("Scope revocation cannot be undone or rewritten.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Scope receipts cannot be deleted; revoke the receipt instead.")


class HouseholdAccess(GrantImmutableBinding, UUIDStampedModel):
    """Explicit user-to-household grant. Never inferred from a shared child.

    Grants are provisioned by trusted internal services; no self-enrollment or
    public write endpoint is provided here. A user's school access through this
    record is limited to this household, not all households at that school.
    """

    IMMUTABLE_FIELDS = ("id", "created_at", "household_id", "user_id")

    household = models.ForeignKey(
        Household, on_delete=models.PROTECT, related_name="access_grants"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_household_access",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["household", "user"],
                name="jireh_household_access_unique",
            )
        ]


class SchoolStaffAccess(GrantImmutableBinding, UUIDStampedModel):
    """Explicit aid-director role at exactly one school.

    No self-service provisioning or implicit superuser/email-based privilege.
    Future staff roles require a separately approved permission matrix.
    """

    ROLE_AID_DIRECTOR = "AID_DIRECTOR"
    IMMUTABLE_FIELDS = ("id", "created_at", "school_id", "user_id", "role")

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="staff_access_grants"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_school_staff_access",
    )
    role = models.CharField(
        max_length=32,
        choices=[(ROLE_AID_DIRECTOR, "Financial aid director")],
    )
    is_active = models.BooleanField(default=True)

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school", "user"],
                name="jireh_staff_access_school_user_unique",
            ),
            models.CheckConstraint(
                condition=Q(role="AID_DIRECTOR"),
                name="jireh_staff_aid_director_only",
            ),
        ]


class GrantTransitionEvent(UUIDStampedModel):
    """DB-captured grant status history; not human operator authorization.

    On PostgreSQL the transition trigger writes events atomically for grant
    INSERT and actual is_active changes, even when QuerySet.update() is used.
    The DB role is NOT the identity of a human operator. No public API exists.
    """

    KIND_HOUSEHOLD = "HOUSEHOLD"
    KIND_STAFF = "STAFF"
    ACTION_CREATED = "CREATED"
    ACTION_REVOKED = "REVOKED"
    ACTION_REACTIVATED = "REACTIVATED"

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="grant_transition_events"
    )
    grant_kind = models.CharField(
        max_length=16,
        choices=[(KIND_HOUSEHOLD, "Household"), (KIND_STAFF, "Staff")],
    )
    grant_id = models.UUIDField()
    scope_id = models.UUIDField()
    subject_user_id = models.CharField(max_length=128)
    action = models.CharField(
        max_length=16,
        choices=[
            (ACTION_CREATED, "Created"),
            (ACTION_REVOKED, "Revoked"),
            (ACTION_REACTIVATED, "Reactivated"),
        ],
    )
    is_active = models.BooleanField()
    database_role = models.CharField(max_length=128)

    objects = ScopedQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(
                fields=["school", "grant_id"],
                name="jireh_grant_event_lookup",
            )
        ]

    def save(self, *args, **kwargs):
        raise ValidationError(
            "Grant transition events are written by PostgreSQL triggers only."
        )

    def delete(self, *args, **kwargs):
        raise ValidationError("Grant transition events are append-only.")


class SchoolGrantDecisionEvent(UUIDStampedModel):
    """Actor-attributed record of authorized school access decisions.

    Unlike database-role-only GrantTransitionEvent, actor_user records the
    authenticated principal that passed the school-scoped director check.
    This log covers only authorized calls through grant_admin. PostgreSQL prevents
    ordinary raw SQL updates/deletes; privileged DB roles remain a limit.
    """

    KIND_HOUSEHOLD = "HOUSEHOLD"
    KIND_STAFF = "STAFF"
    ACTION_CREATED = "CREATED"
    ACTION_REVOKED = "REVOKED"

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="grant_decisions"
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_grant_decisions_performed",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_grant_decisions_received",
    )
    grant_kind = models.CharField(
        max_length=16,
        choices=[(KIND_HOUSEHOLD, "Household"), (KIND_STAFF, "Staff")],
    )
    grant_id = models.UUIDField()
    scope_id = models.UUIDField()
    action = models.CharField(
        max_length=16,
        choices=[(ACTION_CREATED, "Created"), (ACTION_REVOKED, "Revoked")],
    )

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(grant_kind__in=["HOUSEHOLD", "STAFF"]),
                name="jireh_operator_valid_kind",
            ),
            models.CheckConstraint(
                condition=Q(action__in=["CREATED", "REVOKED"]),
                name="jireh_operator_action_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["school", "grant_id"], name="jireh_operator_grant_lookup"
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Existing grant decision records cannot be edited.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Grant decision records cannot be deleted.")



class HouseholdInvitation(UUIDStampedModel):
    """Pending household invitation. This is NOT an access grant.

    Only a SHA-256 digest of a high-entropy one-time secret is persisted.
    No public redemption or delivery routes are enabled by this model.
    """

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="household_invitations"
    )
    household = models.ForeignKey(
        Household, on_delete=models.PROTECT, related_name="invitations"
    )
    email = models.EmailField(max_length=254)
    token_digest = models.CharField(max_length=64, unique=True)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_household_invitations_issued",
    )
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    redeemed_at = models.DateTimeField(null=True, blank=True)
    redeemed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="jireh_household_invitations_redeemed",
    )

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["household", "email"],
                condition=Q(revoked_at__isnull=True, redeemed_at__isnull=True),
                name="jireh_open_household_invite",
            ),
        ]
        indexes = [
            models.Index(
                fields=["school", "household"], name="jireh_invite_school_house"
            )
        ]

    def clean(self):
        super().clean()
        if self.school_id and self.household_id:
            if self.household.school_id != self.school_id:
                raise ValidationError(
                    "Invitation school must match the household's school."
                )
        if self.email and self.email != self.email.strip().casefold():
            raise ValidationError({"email": "Use a normalized email address."})
        if self._state.adding:
            return
        previous = type(self).objects.filter(pk=self.pk).values(
            "id", "created_at", "school_id", "household_id", "email",
            "token_digest", "invited_by_id", "expires_at", "revoked_at",
            "redeemed_at", "redeemed_by_id",
        ).first()
        if previous is None:
            return
        identity_fields = (
            "id", "created_at", "school_id", "household_id", "email",
            "token_digest", "invited_by_id", "expires_at",
        )
        if any(getattr(self, name) != previous[name] for name in identity_fields):
            raise ValidationError("Invitation identity cannot be changed.")
        if previous["revoked_at"] is not None and (
            self.revoked_at != previous["revoked_at"]
        ):
            raise ValidationError("An invitation cannot be unrevoked or revised.")
        if previous["redeemed_at"] is not None and (
            self.redeemed_at != previous["redeemed_at"]
            or self.redeemed_by_id != previous["redeemed_by_id"]
        ):
            raise ValidationError("A redeemed invitation cannot be changed.")
        if self.revoked_at is not None and self.redeemed_at is not None:
            raise ValidationError("Redeemed invitations cannot be revoked.")
        if (self.redeemed_at is None) != (self.redeemed_by_id is None):
            raise ValidationError("Redemption must identify the actor and time.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Invitations must be revoked, never deleted.")


class SchoolInvitationEvent(UUIDStampedModel):
    """Actor-attributed issue/revoke evidence for pending invitations."""

    ACTION_ISSUED = "ISSUED"
    ACTION_REVOKED = "REVOKED"
    ACTION_REDEEMED = "REDEEMED"

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="invitation_events"
    )
    invitation = models.ForeignKey(
        HouseholdInvitation,
        on_delete=models.PROTECT,
        related_name="audit_events",
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_invitation_events_performed",
    )
    action = models.CharField(
        max_length=16,
        choices=[
            (ACTION_ISSUED, "Issued"),
            (ACTION_REVOKED, "Revoked"),
            (ACTION_REDEEMED, "Redeemed"),
        ],
    )

    objects = ScopedQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invitation", "action"],
                name="jireh_invite_event_unique_action",
            ),
        ]
        indexes = [
            models.Index(
                fields=["school", "invitation"],
                name="jireh_invite_event_lookup",
            )
        ]

    def clean(self):
        super().clean()
        if self.school_id and self.invitation_id:
            if self.invitation.school_id != self.school_id:
                raise ValidationError("Invitation audit school mismatch.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Invitation audit events are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Invitation audit events cannot be deleted.")


class MailboxChallenge(UUIDStampedModel):
    """Single-use mailbox-control proof, independent of a household invitation.

    Its opaque token must be sent only to its designated mailbox by a
    separately verified trusted sender. This model is never itself a grant.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_mailbox_challenges",
    )
    email = models.EmailField(max_length=254)
    token_digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "email"],
                condition=Q(consumed_at__isnull=True),
                name="jireh_one_open_mailbox_proof",
            ),
        ]

    def clean(self):
        super().clean()
        if self.email and self.email != self.email.strip().casefold():
            raise ValidationError({"email": "Use a normalized email address."})
        if self._state.adding:
            return
        previous = type(self).objects.filter(pk=self.pk).values(
            "id", "created_at", "user_id", "email", "token_digest",
            "expires_at", "consumed_at",
        ).first()
        if previous is None:
            return
        immutable = ("id", "created_at", "user_id", "email", "token_digest", "expires_at")
        if any(getattr(self, name) != previous[name] for name in immutable):
            raise ValidationError("Mailbox challenge identity cannot change.")
        if previous["consumed_at"] is not None and (
            self.consumed_at != previous["consumed_at"]
        ):
            raise ValidationError("A used challenge cannot be modified.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Mailbox challenge records cannot be deleted.")


class RedemptionAttemptBudget(UUIDStampedModel):
    """Durable user-wide redemption throttle; no tokens or target IDs stored.

    One row per authenticated account, shared across sessions and schools.
    The caller locks the auth user before updating this row to serialize
    concurrent attempts on PostgreSQL. No public routing is enabled here.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="jireh_redemption_attempt_budget",
    )
    window_started_at = models.DateTimeField()
    attempt_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(attempt_count__lte=10),
                name="jireh_redemption_attempt_max10",
            ),
        ]


class LoginAttemptBudget(UUIDStampedModel):
    """Test-only durable authentication throttle, keyed by an HMAC digest.

    No username, password, client IP, user-agent or session ID is persisted.
    An index on identifier_digest and a database check enforce the budget.
    """

    identifier_digest = models.CharField(max_length=64, unique=True)
    window_started_at = models.DateTimeField()
    attempt_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(attempt_count__lte=10),
                name="jireh_login_attempt_max10",
            ),
        ]


class VerifiedRecoveryContact(UUIDStampedModel):
    """Account-bound mailbox proof; never trust User.email by itself."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_recovery_contacts",
    )
    proof = models.OneToOneField(
        MailboxChallenge, on_delete=models.PROTECT,
        related_name="recovery_contact",
    )
    email = models.EmailField(max_length=254)
    verified_at = models.DateTimeField()
    superseded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(superseded_at__isnull=True),
                name="jireh_one_current_recovery_contact",
            ),
        ]

    def clean(self):
        super().clean()
        if self.email and self.email != self.email.strip().casefold():
            raise ValidationError({"email": "Use a normalized mailbox."})
        if self.proof_id:
            if self.proof.user_id != self.user_id or self.proof.email != self.email:
                raise ValidationError("Recovery proof must match account and mailbox.")
            if self.proof.consumed_at is None:
                raise ValidationError("Recovery proof must be consumed before enrollment.")
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).values(
                "user_id", "proof_id", "email", "verified_at",
                "superseded_at",
            ).first()
            if previous:
                if any(
                    getattr(self, field) != previous[field]
                    for field in ("user_id", "proof_id", "email", "verified_at")
                ):
                    raise ValidationError("Recovery contact identity is immutable.")
                if previous["superseded_at"] is not None and (
                    self.superseded_at != previous["superseded_at"]
                ):
                    raise ValidationError("Superseded recovery contacts are immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Recovery contacts cannot be deleted.")


class RecoveryContactRotationEvent(UUIDStampedModel):
    """Actor-attributed immutable evidence of an old-to-new mailbox rotation."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_recovery_contact_rotations",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_recovery_rotations_performed",
    )
    old_contact = models.OneToOneField(
        VerifiedRecoveryContact, on_delete=models.PROTECT,
        related_name="rotation_out",
    )
    new_contact = models.OneToOneField(
        VerifiedRecoveryContact, on_delete=models.PROTECT,
        related_name="rotation_in",
    )

    def clean(self):
        super().clean()
        if self.old_contact_id and self.new_contact_id:
            if self.old_contact_id == self.new_contact_id:
                raise ValidationError("Rotation requires distinct contacts.")
            if (self.old_contact.user_id != self.user_id
                    or self.new_contact.user_id != self.user_id
                    or self.actor_id != self.user_id):
                raise ValidationError("Recovery rotation account mismatch.")
            if self.old_contact.superseded_at is None:
                raise ValidationError("Old recovery contact must be superseded.")
            if self.new_contact.superseded_at is not None:
                raise ValidationError("New recovery contact must be active.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Recovery rotation evidence is append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Recovery rotation evidence cannot be deleted.")


class PasswordRecoveryChallenge(UUIDStampedModel):
    """Opaque one-use recovery credential tied to a proven recovery contact."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_password_recovery_challenges",
    )
    contact = models.ForeignKey(
        VerifiedRecoveryContact, on_delete=models.PROTECT,
        related_name="recovery_challenges",
    )
    token_digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    password_changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(consumed_at__isnull=True),
                name="jireh_one_open_recovery_challenge",
            )
        ]

    def clean(self):
        super().clean()
        if self.contact_id and self.contact.user_id != self.user_id:
            raise ValidationError("Recovery credential account mismatch.")
        if self.password_changed_at is not None and self.consumed_at is None:
            raise ValidationError("Completed recovery must consume its credential.")
        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).values(
                "user_id", "contact_id", "token_digest", "expires_at",
                "consumed_at", "password_changed_at",
            ).first()
            if previous:
                immutable = ("user_id", "contact_id", "token_digest", "expires_at")
                if any(getattr(self, field) != previous[field] for field in immutable):
                    raise ValidationError("Recovery credential identity is immutable.")
                if previous["consumed_at"] is not None and (
                    self.consumed_at != previous["consumed_at"]
                    or self.password_changed_at != previous["password_changed_at"]
                ):
                    raise ValidationError("Consumed recovery credential is immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Recovery credentials cannot be deleted.")


class RecoveryAttemptBudget(UUIDStampedModel):
    """No raw account identifier or credential is saved in throttle rows."""

    PURPOSE_ISSUE = "ISSUE"
    PURPOSE_CONFIRM = "CONFIRM"

    identifier_digest = models.CharField(max_length=64)
    purpose = models.CharField(
        max_length=8,
        choices=[(PURPOSE_ISSUE, "Issue"), (PURPOSE_CONFIRM, "Confirm")],
    )
    window_started_at = models.DateTimeField()
    attempt_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["identifier_digest", "purpose"],
                name="jireh_recovery_budget_identity_purpose",
            ),
            models.CheckConstraint(
                condition=Q(attempt_count__lte=10),
                name="jireh_recovery_budget_max10",
            ),
        ]


class FirstDirectorBootstrapRequest(UUIDStampedModel):
    """Internal-only, two-operator first director approval record.

    Both operators must be separately allowlisted and authenticated by a
    trusted caller. No public routes or deployment settings enable this.
    A prior director grant at this school permanently disqualifies bootstrap.
    """

    school = models.ForeignKey(
        School, on_delete=models.PROTECT,
        related_name="first_director_bootstrap_requests",
    )
    subject = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_first_director_requests",
    )
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_first_director_proposals",
    )
    authorization_reference = models.CharField(max_length=120)
    expires_at = models.DateTimeField()
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="jireh_first_director_approvals",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    grant = models.OneToOneField(
        SchoolStaffAccess, on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="initial_director_approval",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["school"],
                condition=Q(approved_at__isnull=True, closed_at__isnull=True),
                name="jireh_one_pending_initial_director",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        approved_at__isnull=True,
                        approved_by__isnull=True,
                        grant__isnull=True,
                    ) | Q(
                        approved_at__isnull=False,
                        approved_by__isnull=False,
                        grant__isnull=False,
                        closed_at__isnull=True,
                    )
                ),
                name="jireh_initial_director_state_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(approved_by__isnull=True)
                    | ~Q(proposed_by=F("approved_by"))
                ),
                name="jireh_initial_director_dual_control",
            ),
        ]

    def clean(self):
        super().clean()
        if not self._state.adding:
            before = type(self).objects.filter(pk=self.pk).values(
                "school_id", "subject_id", "proposed_by_id",
                "authorization_reference", "expires_at",
                "approved_by_id", "approved_at", "closed_at", "grant_id",
            ).first()
            if before:
                identity = (
                    "school_id", "subject_id", "proposed_by_id",
                    "authorization_reference", "expires_at",
                )
                if any(getattr(self, field) != before[field] for field in identity):
                    raise ValidationError("Initial director proposal identity is immutable.")
                if before["approved_at"] is not None or before["closed_at"] is not None:
                    state = ("approved_by_id", "approved_at", "closed_at", "grant_id")
                    if any(getattr(self, field) != before[field] for field in state):
                        raise ValidationError("Closed director approval is immutable.")

        if self.approved_by_id and self.approved_by_id == self.proposed_by_id:
            raise ValidationError("Distinct operators are required.")
        if self.grant_id and (
            self.grant.school_id != self.school_id
            or self.grant.user_id != self.subject_id
            or self.grant.role != SchoolStaffAccess.ROLE_AID_DIRECTOR
            or not self.grant.is_active
        ):
            raise ValidationError("Initial director approval grant binding invalid.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Initial director approvals cannot be deleted.")



class OperatorWebAuthnChallenge(UUIDStampedModel):
    """Internal-only, single-use challenge bound to one privileged operator.

    No browser route, enrolled-credential storage, session, or privilege grant
    is provided. On PostgreSQL, migration 0015 forbids rewriting or deleting
    finalized rows even through QuerySet.update()/raw SQL.
    """

    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_webauthn_challenges",
    )
    rp_id = models.CharField(max_length=253)
    origin = models.CharField(max_length=261)
    credential_id_digest = models.CharField(max_length=64)
    challenge = models.CharField(max_length=128, unique=True)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operator"],
                condition=Q(closed_at__isnull=True),
                name="jireh_one_open_webauthn_operator",
            ),
            models.CheckConstraint(
                condition=(
                    Q(verified_at__isnull=True) | Q(closed_at__isnull=False)
                ),
                name="jireh_webauthn_verified_closed",
            ),
        ]

    def clean(self):
        super().clean()
        if self.origin != f"https://{self.rp_id}":
            raise ValidationError("WebAuthn relying-party origin mismatch.")
        if self.verified_at is not None and self.closed_at is None:
            raise ValidationError("Verified challenges must be closed.")
        if not self._state.adding:
            before = type(self).objects.filter(pk=self.pk).values(
                "operator_id", "rp_id", "origin", "credential_id_digest",
                "challenge", "expires_at", "closed_at", "verified_at",
            ).first()
            if before:
                immutable = (
                    "operator_id", "rp_id", "origin",
                    "credential_id_digest", "challenge", "expires_at",
                )
                if any(getattr(self, field) != before[field] for field in immutable):
                    raise ValidationError("Operator challenge identity is immutable.")
                if before["closed_at"] is not None:
                    raise ValidationError("Closed operator challenges are immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Operator challenges cannot be deleted.")


class OperatorWebAuthnCredential(UUIDStampedModel):
    """Internal-only WebAuthn public credential record, NOT enrollment approval.

    This table is not writable by any HTTP endpoint. A future verified
    enrollment ceremony must set enrollment_verified_at. Synthetic tests may
    seed it; no real operator credentials can be provisioned by this module.
    A credential's ID, public key, operator and RP are permanently bound.
    """

    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_webauthn_credentials",
    )
    credential_id_digest = models.CharField(max_length=64, unique=True)
    credential_data = models.BinaryField(max_length=4096)
    rp_id = models.CharField(max_length=253)
    origin = models.CharField(max_length=261)
    enrollment_verified_at = models.DateTimeField(null=True, blank=True)
    sign_count = models.PositiveBigIntegerField(default=0)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(sign_count__lte=4294967295),
                name="jireh_operator_webauthn_counter32",
            ),
        ]

    def clean(self):
        super().clean()
        if self.origin != f"https://{self.rp_id}":
            raise ValidationError("Operator credential RP origin mismatch.")
        # Validate that the trusted enrollment bytes contain the SAME
        # credential identifier as the database's unique lookup digest.
        # This only validates structure, NOT an enrollment ceremony.
        from .operator_webauthn import _known_credential
        import hashlib
        import hmac

        try:
            credential = _known_credential(bytes(self.credential_data))
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid operator credential public data.") from exc
        actual = hashlib.sha256(credential.credential_id).hexdigest()
        if (not isinstance(self.credential_id_digest, str)
                or not hmac.compare_digest(actual, self.credential_id_digest)):
            raise ValidationError("Operator credential identifier mismatch.")
        if self.enrollment_verified_at is not None and self.revoked_at is not None:
            if self.revoked_at < self.enrollment_verified_at:
                raise ValidationError("Credential revocation predates enrollment.")
        if not 0 <= self.sign_count <= 4294967295:
            raise ValidationError("Invalid WebAuthn signature counter.")

        if self._state.adding:
            return
        previous = type(self).objects.filter(pk=self.pk).values(
            "operator_id", "credential_id_digest", "credential_data",
            "rp_id", "origin", "enrollment_verified_at",
            "sign_count", "revoked_at",
        ).first()
        if previous is None:
            return
        immutable = ("operator_id", "credential_id_digest", "rp_id", "origin")
        if any(getattr(self, key) != previous[key] for key in immutable):
            raise ValidationError("Operator credential identity is immutable.")
        if bytes(self.credential_data) != bytes(previous["credential_data"]):
            raise ValidationError("Operator credential public key is immutable.")
        if (previous["enrollment_verified_at"] is not None
                and self.enrollment_verified_at != previous["enrollment_verified_at"]):
            raise ValidationError("Operator enrollment proof is immutable.")
        if previous["revoked_at"] is not None and self.revoked_at != previous["revoked_at"]:
            raise ValidationError("Revoked operator credentials are immutable.")
        if self.sign_count < previous["sign_count"]:
            raise ValidationError("Operator credential counter cannot decrease.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Operator credentials cannot be deleted.")


class OperatorWebAuthnRegistration(UUIDStampedModel):
    """One-use internal registration ceremony, not verified identity enrollment."""

    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_webauthn_registrations",
    )
    rp_id = models.CharField(max_length=253)
    origin = models.CharField(max_length=261)
    challenge = models.CharField(max_length=128, unique=True)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    credential_id_digest = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operator"], condition=Q(closed_at__isnull=True),
                name="jireh_one_open_operator_registration",
            ),
            models.CheckConstraint(
                condition=(
                    Q(credential_id_digest__isnull=True) |
                    Q(closed_at__isnull=False)
                ),
                name="jireh_operator_registration_closed",
            ),
        ]

    def clean(self):
        super().clean()
        if self.origin != f"https://{self.rp_id}":
            raise ValidationError("Registration origin must match its RP.")
        if self.credential_id_digest is not None and self.closed_at is None:
            raise ValidationError("Registered credential requires closed ceremony.")
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).values(
                "operator_id", "rp_id", "origin", "challenge", "expires_at",
                "closed_at", "credential_id_digest",
            ).first()
            if old:
                for field in ("operator_id", "rp_id", "origin",
                              "challenge", "expires_at"):
                    if getattr(self, field) != old[field]:
                        raise ValidationError("Registration binding is immutable.")
                if old["closed_at"] is not None:
                    raise ValidationError("Closed registration is immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Registration history cannot be deleted.")

class OperatorWebAuthnPossessionChallenge(UUIDStampedModel):
    """One-use proof for a pending credential, not operator approval or MFA."""

    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_possession_proofs",
    )
    credential = models.ForeignKey(
        "OperatorWebAuthnCredential", on_delete=models.PROTECT,
        related_name="jireh_possession_proofs",
    )
    challenge = models.CharField(max_length=128, unique=True)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_sign_count = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operator"], condition=Q(closed_at__isnull=True),
                name="jireh_one_open_possession_proof",
            ),
            models.CheckConstraint(
                condition=(
                    Q(verified_at__isnull=True, verified_sign_count__isnull=True)
                    | Q(verified_at__isnull=False, closed_at__isnull=False,
                        verified_sign_count__isnull=False)
                ),
                name="jireh_possession_proof_verified_closed",
            ),
            models.CheckConstraint(
                condition=Q(verified_sign_count__isnull=True)
                | Q(verified_sign_count__lte=4294967295),
                name="jireh_possession_proof_counter32",
            ),
        ]

    def clean(self):
        super().clean()
        if self.credential_id is not None and self.operator_id is not None:
            if self.credential.operator_id != self.operator_id:
                raise ValidationError("Proof operator and credential mismatch.")
        if (self.verified_at is None) != (self.verified_sign_count is None):
            raise ValidationError("Proof and counter must be recorded together.")
        if self.verified_at is not None and self.closed_at is None:
            raise ValidationError("Verified proof must be closed.")
        if not self._state.adding:
            before = type(self).objects.filter(pk=self.pk).values(
                "operator_id", "credential_id", "challenge", "expires_at",
                "closed_at", "verified_at", "verified_sign_count",
            ).first()
            if before:
                for name in ("operator_id", "credential_id", "challenge", "expires_at"):
                    if getattr(self, name) != before[name]:
                        raise ValidationError("Proof identity is immutable.")
                if before["closed_at"] is not None:
                    raise ValidationError("Closed proof is immutable.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Proof evidence cannot be deleted.")


class OperatorWebAuthnEnrollmentApproval(UUIDStampedModel):
    """Append-only owner/manager identity attestation for one pending key.

    A completed WebAuthn possession proof and an independently checked
    identity reference must precede activation. Only the internal gated
    approval service may produce these records. No public activation route.
    """

    ROLE_OWNER = "OWNER"
    ROLE_INTEGRATION_MANAGER = "INTEGRATION_MANAGER"
    ROLE_CHOICES = (
        (ROLE_OWNER, "Owner"),
        (ROLE_INTEGRATION_MANAGER, "Integration manager"),
    )

    credential = models.OneToOneField(
        "OperatorWebAuthnCredential", on_delete=models.PROTECT,
        related_name="jireh_enrollment_approval",
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_approved_enrollments",
    )
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_enrollment_approvals",
    )
    approver_role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    registration = models.ForeignKey(
        "OperatorWebAuthnRegistration", on_delete=models.PROTECT,
        related_name="jireh_enrollment_approvals",
    )
    possession_proof = models.OneToOneField(
        "OperatorWebAuthnPossessionChallenge", on_delete=models.PROTECT,
        related_name="jireh_enrollment_approval",
    )
    identity_verification_reference = models.CharField(max_length=120)
    approved_at = models.DateTimeField()

    def clean(self):
        super().clean()
        if not self._state.adding:
            raise ValidationError("Credential approval evidence is immutable.")
        if not all((
            self.credential_id, self.operator_id, self.approver_id,
            self.possession_proof_id, self.registration_id,
        )):
            return
        if self.approver_id == self.operator_id:
            raise ValidationError("Self-approval is forbidden.")
        if self.credential.operator_id != self.operator_id:
            raise ValidationError("Credential owner mismatch.")
        if (self.possession_proof.operator_id != self.operator_id
                or self.possession_proof.credential_id != self.credential_id
                or self.possession_proof.verified_at is None
                or self.possession_proof.verified_sign_count is None):
            raise ValidationError("A verified possession proof is required.")
        if (self.registration.operator_id != self.operator_id
                or self.registration.credential_id_digest
                != self.credential.credential_id_digest
                or self.registration.closed_at is None):
            raise ValidationError("A completed registration is required.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Credential approval evidence cannot be deleted.")


class OperatorWebAuthnActionIntent(UUIDStampedModel):
    """Action-bound verified key evidence; no privilege until consumed atomically."""

    ACTION_DIRECTOR_PROPOSE = "DIRECTOR_PROPOSE"
    ACTION_DIRECTOR_APPROVE = "DIRECTOR_APPROVE"
    ACTION_SETUP_PROPOSE = "SCHOOL_SETUP_PROPOSE"
    ACTION_SETUP_APPROVE = "SCHOOL_SETUP_APPROVE"
    ACTION_CHOICES = (
        (ACTION_DIRECTOR_PROPOSE, "Director proposal"),
        (ACTION_DIRECTOR_APPROVE, "Director approval"),
        (ACTION_SETUP_PROPOSE, "School setup proposal"),
        (ACTION_SETUP_APPROVE, "School setup approval"),
    )

    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_privileged_action_intents",
    )
    challenge = models.OneToOneField(
        "OperatorWebAuthnChallenge", on_delete=models.PROTECT,
        related_name="jireh_privileged_action_intent",
    )
    action = models.CharField(max_length=24, choices=ACTION_CHOICES)
    payload_digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    def clean(self):
        super().clean()
        if (self.operator_id is not None and self.challenge_id is not None
                and self.challenge.operator_id != self.operator_id):
            raise ValidationError("Action intent operator/challenge mismatch.")
        if (self.challenge_id is not None
                and self.expires_at != self.challenge.expires_at):
            raise ValidationError("Action intent and challenge expiry mismatch.")
        if not self._state.adding:
            before = type(self).objects.filter(pk=self.pk).values(
                "operator_id", "challenge_id", "action",
                "payload_digest", "expires_at", "consumed_at",
            ).first()
            if before:
                immutable = ("operator_id", "challenge_id", "action",
                             "payload_digest", "expires_at")
                if any(getattr(self, name) != before[name] for name in immutable):
                    raise ValidationError("Action intent binding is immutable.")
                if before["consumed_at"] is not None:
                    raise ValidationError("Consumed action intent is immutable.")
        if self.consumed_at is not None:
            if (self.challenge.verified_at is None
                    or self.consumed_at > self.expires_at):
                raise ValidationError("Action intent requires timely verified assertion.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Action intent evidence cannot be deleted.")


class OperatorWebAuthnRecovery(UUIDStampedModel):
    """Immutable owner/manager authorization and revocation of a lost key.

    Revocation does not enroll a replacement, create a session, or reinstate
    an operator. This is an internal audit record; no recovery HTTP endpoint.
    """

    REASON_LOST = "LOST"
    REASON_COMPROMISED = "COMPROMISED"
    REASON_CHOICES = (
        (REASON_LOST, "Lost credential"),
        (REASON_COMPROMISED, "Compromised credential"),
    )

    credential = models.OneToOneField(
        "OperatorWebAuthnCredential", on_delete=models.PROTECT,
        related_name="jireh_recovery",
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_recoveries",
    )
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_authorized_operator_recoveries",
    )
    approver_role = models.CharField(
        max_length=20,
        choices=OperatorWebAuthnEnrollmentApproval.ROLE_CHOICES,
    )
    reason = models.CharField(max_length=12, choices=REASON_CHOICES)
    identity_verification_reference = models.CharField(max_length=120)
    authorized_at = models.DateTimeField()

    def clean(self):
        super().clean()
        if not self._state.adding:
            raise ValidationError("Operator recovery evidence is immutable.")
        if not all((self.credential_id, self.operator_id,
                    self.authorized_by_id, self.authorized_at)):
            return
        if self.authorized_by_id == self.operator_id:
            raise ValidationError("Self-recovery is forbidden.")
        if self.credential.operator_id != self.operator_id:
            raise ValidationError("Recovered credential has a different owner.")
        if self.credential.revoked_at != self.authorized_at:
            raise ValidationError("Recovery must atomically revoke the original key.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Operator recovery evidence cannot be deleted.")


class OperatorWebAuthnRecoveryReplacement(UUIDStampedModel):
    """Immutable completion record for a distinct, fully approved new key.

    Replacement is separately registered and approved using the ordinary
    identity/possession flow. This record never activates any credential.
    """

    recovery = models.OneToOneField(
        "OperatorWebAuthnRecovery", on_delete=models.PROTECT,
        related_name="jireh_replacement",
    )
    replacement_credential = models.OneToOneField(
        "OperatorWebAuthnCredential", on_delete=models.PROTECT,
        related_name="jireh_recovery_replacement",
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_operator_recovery_replacements",
    )
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_confirmed_recovery_replacements",
    )
    approver_role = models.CharField(
        max_length=20,
        choices=OperatorWebAuthnEnrollmentApproval.ROLE_CHOICES,
    )
    confirmation_reference = models.CharField(max_length=120)
    confirmed_at = models.DateTimeField()

    def clean(self):
        super().clean()
        if not self._state.adding:
            raise ValidationError("Recovery replacement evidence is immutable.")
        if not all((self.recovery_id, self.replacement_credential_id,
                    self.operator_id, self.confirmed_by_id, self.confirmed_at)):
            return
        if self.operator_id == self.confirmed_by_id:
            raise ValidationError("Self-confirmed recovery is forbidden.")
        if self.recovery.operator_id != self.operator_id:
            raise ValidationError("Recovery operator mismatch.")
        if self.recovery.credential_id == self.replacement_credential_id:
            raise ValidationError("Lost credential cannot be its own replacement.")
        credential = self.replacement_credential
        old = self.recovery.credential
        if (credential.operator_id != self.operator_id
                or credential.rp_id != old.rp_id
                or credential.origin != old.origin
                or credential.enrollment_verified_at is None
                or credential.created_at <= self.recovery.authorized_at
                or credential.enrollment_verified_at <= self.recovery.authorized_at
                or credential.revoked_at is not None
                or self.confirmed_at < credential.enrollment_verified_at):
            raise ValidationError("A separate, newly approved active key is required.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Recovery replacement evidence cannot be deleted.")


class SchoolSetupIntent(UUIDStampedModel):
    """Immutable receipt for an unapproved school setup proposal.

    The initial preparation record is its own audit receipt: actor, exact
    candidate fingerprint, request key and timestamps commit together. This
    is not a runnable job, a verified authorization, or a School identity.
    A later separately approved service must bind verified operator authority
    and a validated candidate to any execution decision.
    """

    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_school_setup_intents",
    )
    idempotency_key = models.UUIDField(unique=True)
    candidate_digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(idempotency_key=uuid.UUID(int=0)),
                name="jireh_setup_intent_key_nonzero",
            ),
            models.CheckConstraint(
                condition=Q(candidate_digest__regex=r"^[0-9a-f]{64}$"),
                name="jireh_setup_intent_digest",
            ),
        ]

    def clean(self):
        super().clean()
        if (not isinstance(self.candidate_digest, str)
                or len(self.candidate_digest) != 64
                or any(c not in "0123456789abcdef" for c in self.candidate_digest)):
            raise ValidationError("Invalid setup candidate fingerprint.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("School setup intent evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("School setup intent evidence cannot be deleted.")


class SchoolPreparationEvent(UUIDStampedModel):
    """Append-only, bounded pre-activation job history for one setup receipt.

    The stream is the durable job state; no mutable status or active-school
    grant is duplicated here. Only the separately guarded rehearsal service
    can establish a valid transition. This is not a school-creation authority.
    """

    intent = models.ForeignKey(
        SchoolSetupIntent, on_delete=models.PROTECT,
        related_name="preparation_events",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="jireh_school_preparation_events",
    )
    request_key = models.UUIDField()
    sequence = models.PositiveSmallIntegerField()
    attempt = models.PositiveSmallIntegerField()
    action = models.CharField(
        max_length=16,
        choices=[
            ("QUEUED", "Queued"), ("STARTED", "Started"),
            ("PREPARED", "Prepared"), ("FAILED", "Failed"),
            ("REQUEUED", "Requeued"),
        ],
    )
    reason = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["intent", "sequence"], name="jireh_prep_event_sequence",
            ),
            models.UniqueConstraint(
                fields=["intent", "request_key", "action"],
                name="jireh_prep_event_request_action",
            ),
            models.CheckConstraint(
                condition=~Q(request_key=uuid.UUID(int=0)),
                name="jireh_prep_event_nonzero_key",
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1, sequence__lte=9,
                            attempt__gte=1, attempt__lte=3),
                name="jireh_prep_event_bounds",
            ),
            models.CheckConstraint(
                condition=(
                    Q(action__in=["QUEUED", "STARTED", "PREPARED"], reason="")
                    | Q(action="FAILED", reason="SCHOOL_CODE_CONFLICT")
                    | Q(action="REQUEUED", reason="CODE_CONFLICT_RECHECK")
                ),
                name="jireh_prep_event_reason",
            ),
        ]

    def clean(self):
        super().clean()
        if (self.intent_id and self.actor_id
                and self.intent.proposed_by_id != self.actor_id):
            raise ValidationError("Preparation evidence requires the receipt owner.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("School preparation evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("School preparation evidence cannot be deleted.")


class SyntheticSchoolProvisioningReceipt(UUIDStampedModel):
    """Immutable disposable rehearsal evidence; not live activation authority."""

    setup = models.OneToOneField(
        SchoolSetupIntent, on_delete=models.PROTECT,
        related_name="synthetic_provisioning_receipt",
    )
    preparation = models.OneToOneField(
        SchoolPreparationEvent, on_delete=models.PROTECT,
        related_name="synthetic_provisioning_receipt",
    )
    school = models.OneToOneField(
        School, on_delete=models.PROTECT,
        related_name="synthetic_provisioning_receipt",
    )
    proposal_proof = models.OneToOneField(
        OperatorWebAuthnActionIntent, on_delete=models.PROTECT,
        related_name="synthetic_setup_proposal_receipt",
    )
    approval_proof = models.OneToOneField(
        OperatorWebAuthnActionIntent, on_delete=models.PROTECT,
        related_name="synthetic_setup_approval_receipt",
    )
    reference_digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(proposal_proof=F("approval_proof")),
                name="jireh_synth_setup_distinct_proofs",
            ),
            models.CheckConstraint(
                condition=Q(reference_digest__regex=r"^[0-9a-f]{64}$"),
                name="jireh_synth_setup_reference_digest",
            ),
        ]

    def clean(self):
        super().clean()
        if not all((self.setup_id, self.preparation_id, self.school_id,
                    self.proposal_proof_id, self.approval_proof_id)):
            return
        proposal, approval = self.proposal_proof, self.approval_proof
        if (
            self.preparation.intent_id != self.setup_id
            or self.preparation.actor_id != self.setup.proposed_by_id
            or self.preparation.action != "PREPARED"
            or self.school.is_active
            or not self.school.code.startswith("synthetic-")
            or proposal.operator_id != self.setup.proposed_by_id
            or approval.operator_id == proposal.operator_id
            or proposal.action != OperatorWebAuthnActionIntent.ACTION_SETUP_PROPOSE
            or approval.action != OperatorWebAuthnActionIntent.ACTION_SETUP_APPROVE
            or proposal.consumed_at is None or approval.consumed_at is None
        ):
            raise ValidationError("Invalid synthetic provisioning evidence.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Synthetic provisioning evidence is immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Synthetic provisioning evidence cannot be deleted.")


class FictionalContributorException(UUIDStampedModel):
    """One pending contributor review marker for an authorized fictional draft."""

    application = models.OneToOneField("financial_aid.AidApplication", on_delete=models.PROTECT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional contributor review requests are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional contributor review requests are immutable.")


class FictionalContributorDecision(UUIDStampedModel):
    """Immutable school director disposition for one fictional contributor hold."""

    class Outcome(models.TextChoices):
        ALTERNATE_EVIDENCE = "alternate_evidence_accepted", "Alternate evidence accepted"
        CONTRIBUTOR_EXCEPTION = "contributor_exception_approved", "Contributor exception approved"

    marker = models.OneToOneField(FictionalContributorException, on_delete=models.PROTECT, related_name="resolution")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    outcome = models.CharField(max_length=40, choices=Outcome)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=Q(outcome__in=("alternate_evidence_accepted", "contributor_exception_approved")),
            name="jireh_contributor_decision_outcome",
        )]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Fictional contributor decisions are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Fictional contributor decisions are immutable.")


class DirectorWebAuthnCredential(UUIDStampedModel):
    """School-grant-bound public key, distinct from the Arete operator registry.

    No live enrollment mechanism is authorized. An enrollment timestamp is
    trusted fixture evidence only until a separate enrollment process is accepted.
    """

    grant = models.ForeignKey(SchoolStaffAccess, on_delete=models.PROTECT)
    credential_id_digest = models.CharField(max_length=64, unique=True)
    credential_data = models.BinaryField(max_length=4096)
    rp_id = models.CharField(max_length=253)
    enrollment_verified_at = models.DateTimeField(null=True, blank=True)
    sign_count = models.PositiveBigIntegerField(default=0)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(sign_count__lte=4294967295),
                                   name="jireh_director_credential_counter32"),
        ]

    def clean(self):
        super().clean()
        import hashlib
        import hmac
        from .operator_webauthn import _known_credential, _server

        try:
            _server(rp_id=self.rp_id, origin=f"https://{self.rp_id}")
            credential = _known_credential(bytes(self.credential_data))
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid director credential.") from exc
        digest = hashlib.sha256(credential.credential_id).hexdigest()
        if not isinstance(self.credential_id_digest, str) or not hmac.compare_digest(digest, self.credential_id_digest):
            raise ValidationError("Director credential identifier mismatch.")
        if self.revoked_at and self.enrollment_verified_at and self.revoked_at < self.enrollment_verified_at:
            raise ValidationError("Credential revocation predates enrollment.")
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).first()
            if old is not None and (
                self.grant_id != old.grant_id or self.rp_id != old.rp_id
                or self.credential_id_digest != old.credential_id_digest
                or bytes(self.credential_data) != bytes(old.credential_data)
                or self.sign_count < old.sign_count
                or (old.enrollment_verified_at is not None and self.enrollment_verified_at != old.enrollment_verified_at)
                or (old.revoked_at is not None and self.revoked_at != old.revoked_at)
            ):
                raise ValidationError("Director credential binding or history cannot be rewritten.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Director credentials cannot be deleted.")


class DirectorWebAuthnChallenge(UUIDStampedModel):
    """Durable, one-use assertion bound to a school grant and session digest."""

    credential = models.ForeignKey(DirectorWebAuthnCredential, on_delete=models.PROTECT)
    session_digest = models.CharField(max_length=64)
    challenge = models.CharField(max_length=128, unique=True)
    expires_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_sign_count = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["credential"], condition=Q(closed_at__isnull=True),
                                    name="jireh_one_open_director_challenge"),
            models.CheckConstraint(
                condition=(Q(verified_at__isnull=True, verified_sign_count__isnull=True)
                           | Q(verified_at__isnull=False, closed_at__isnull=False,
                               verified_at=F("closed_at"), verified_sign_count__isnull=False,
                               verified_sign_count__gte=1, verified_sign_count__lte=4294967295)),
                name="jireh_director_verified_challenge",
            ),
        ]

    def clean(self):
        super().clean()
        if not self._state.adding:
            old = type(self).objects.filter(pk=self.pk).first()
            if old is not None and (
                old.closed_at is not None or any(
                    getattr(self, name) != getattr(old, name) for name in
                    ("credential_id", "session_digest", "challenge", "expires_at")
                )
            ):
                raise ValidationError("Director challenge history cannot be rewritten.")

    def delete(self, *args, **kwargs):
        raise ValidationError("Director challenge history cannot be deleted.")
