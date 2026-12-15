"""E08 storage models registered by financial_aid.models."""
import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from .award_response_db import EVENT_TABLE, HEAD_TABLE, OFFER_TABLE
from .award_response_journal import MAX_CIPHERTEXT_BYTES, MAX_EVENTS
from .award_response_persistence import MAX_OFFER_CIPHERTEXT_BYTES


class _AppendOnly(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("Award response history is immutable.")
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Award response history is immutable.")


class SyntheticAwardResponseOffer(_AppendOnly):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    decision = models.OneToOneField("financial_aid.SyntheticStudentAidDecision", on_delete=models.PROTECT)
    offer_sha256 = models.CharField(max_length=64)
    ciphertext = models.BinaryField(max_length=MAX_OFFER_CIPHERTEXT_BYTES, editable=False)

    class Meta:
        db_table = OFFER_TABLE
        constraints = [models.CheckConstraint(condition=Q(offer_sha256__regex=r"^[0-9a-f]{64}$"),
                                              name="jireh_award_offer_digest")]


class SyntheticAwardResponseHead(_AppendOnly):
    # Head replacement is deliberately through the locked full-head CAS only.
    offer = models.OneToOneField(SyntheticAwardResponseOffer, primary_key=True, on_delete=models.PROTECT)
    count = models.PositiveSmallIntegerField()
    tail_sha256 = models.CharField(max_length=64)
    authenticator = models.CharField(max_length=64)

    class Meta:
        db_table = HEAD_TABLE
        constraints = [models.CheckConstraint(condition=Q(count__gte=1, count__lte=MAX_EVENTS,
            tail_sha256__regex=r"^[0-9a-f]{64}$", authenticator__regex=r"^[0-9a-f]{64}$"),
            name="jireh_award_head_metadata")]


class SyntheticAwardResponseEvent(_AppendOnly):
    action_id = models.UUIDField(primary_key=True, editable=False)
    offer = models.ForeignKey(SyntheticAwardResponseOffer, on_delete=models.PROTECT)
    successor = models.OneToOneField("financial_aid.SyntheticStudentAidDecision", null=True, blank=True, on_delete=models.PROTECT)
    revision = models.PositiveSmallIntegerField()
    previous_sha256 = models.CharField(max_length=64)
    ciphertext = models.BinaryField(max_length=MAX_CIPHERTEXT_BYTES, editable=False)

    class Meta:
        db_table = EVENT_TABLE
        constraints = [models.UniqueConstraint(fields=("offer", "revision"), name="jireh_award_event_revision"),
            models.CheckConstraint(condition=Q(revision__gte=1, revision__lte=MAX_EVENTS,
                previous_sha256__regex=r"^[0-9a-f]{64}$"), name="jireh_award_event_metadata")]
