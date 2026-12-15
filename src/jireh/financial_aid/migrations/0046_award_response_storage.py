"""Independent encrypted offer, event and protected-head storage."""
import uuid

import django.db.models.deletion
from django.db import migrations, models

from jireh.financial_aid.award_response_db_guard import install_guard, remove_guard


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0045_correspondence_delivery")]
    operations = [
        migrations.CreateModel(
            name="SyntheticAwardResponseOffer",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("decision", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
                    to="financial_aid.syntheticstudentaiddecision")),
                ("offer_sha256", models.CharField(max_length=64)),
                ("ciphertext", models.BinaryField(editable=False, max_length=16412)),
            ],
            options={"db_table": "financial_aid_syntheticawardresponseoffer", "constraints": [
                models.CheckConstraint(condition=models.Q(offer_sha256__regex=r"^[0-9a-f]{64}$"),
                                       name="jireh_award_offer_digest")]},
        ),
        migrations.CreateModel(
            name="SyntheticAwardResponseHead",
            fields=[
                ("offer", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, primary_key=True,
                    serialize=False, to="financial_aid.syntheticawardresponseoffer")),
                ("count", models.PositiveSmallIntegerField()),
                ("tail_sha256", models.CharField(max_length=64)),
                ("authenticator", models.CharField(max_length=64)),
            ],
            options={"db_table": "financial_aid_syntheticawardresponsehead", "constraints": [
                models.CheckConstraint(condition=models.Q(count__gte=1, count__lte=3,
                    tail_sha256__regex=r"^[0-9a-f]{64}$", authenticator__regex=r"^[0-9a-f]{64}$"),
                    name="jireh_award_head_metadata")]},
        ),
        migrations.CreateModel(
            name="SyntheticAwardResponseEvent",
            fields=[
                ("action_id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("offer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                    to="financial_aid.syntheticawardresponseoffer")),
                ("revision", models.PositiveSmallIntegerField()),
                ("previous_sha256", models.CharField(max_length=64)),
                ("ciphertext", models.BinaryField(editable=False, max_length=16412)),
            ],
            options={"db_table": "financial_aid_syntheticawardresponseevent", "constraints": [
                models.UniqueConstraint(fields=("offer", "revision"), name="jireh_award_event_revision"),
                models.CheckConstraint(condition=models.Q(revision__gte=1, revision__lte=3,
                    previous_sha256__regex=r"^[0-9a-f]{64}$"), name="jireh_award_event_metadata")]},
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
