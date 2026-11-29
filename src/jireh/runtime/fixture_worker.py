"""Explicit offline CLI for fictional intake episodes and payment evidence."""
import argparse
from datetime import datetime, timezone
import json
import os
import re
import sys
from uuid import UUID

from .fixture_worker_config import SETTINGS_MODULE
from .fixture_worker_policy import FixtureWorkerUnavailable, worker_transaction


def _uuid(value):
    try:
        parsed = UUID(value)
        if not parsed.int or str(parsed) != value:
            raise ValueError()
        return parsed
    except (ValueError, TypeError, AttributeError):
        raise argparse.ArgumentTypeError("A canonical nonzero UUID is required") from None


def _positive(value):
    if len(value) > 10 or not value.isascii() or not value.isdecimal() or not 0 < int(value) <= 2147483647:
        raise argparse.ArgumentTypeError("A positive 32-bit integer is required")
    return int(value)


def _instant(value):
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", value) is None:
            raise ValueError()
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError("An explicit UTC ISO-8601 timestamp is required") from None


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="operation", required=True)
    intake = commands.add_parser("intake", help="Append one explicit school-year intake episode")
    payment = commands.add_parser("payment", help="Record one explicit fictional payment event")
    for command in (intake, payment):
        for name in ("school-id", "household-id", "academic-year-id"):
            command.add_argument("--" + name, type=_uuid, required=True)
    intake.add_argument("--window-id", type=_uuid, required=True)
    intake.add_argument("--version", type=_positive, required=True)
    intake.add_argument("--opens-at", type=_instant, required=True)
    intake.add_argument("--closes-at", type=_instant, required=True)
    payment.add_argument("--attempt-id", type=_uuid, required=True)
    payment.add_argument("--event-key", type=_uuid, required=True)
    payment.add_argument("--kind", choices=("SETTLED", "REVERSED"), required=True)
    payment.add_argument("--amount-cents", type=_positive, required=True)
    payment.add_argument("--currency", required=True)
    payment.add_argument("--original-event-id", type=_uuid)
    return result


def _models():
    from jireh.financial_aid.models import SyntheticIntakeWindow, SyntheticPendingPayment
    from jireh.schools.models import AcademicYear, Household, School

    return School, AcademicYear, Household, SyntheticIntakeWindow, SyntheticPendingPayment


def _lock_scope(scope, *, active_school):
    School, AcademicYear, Household, _, _ = _models()
    school_id, household_id, year_id = scope
    school = School.objects.select_for_update().filter(pk=school_id).first()
    if (school is None or (active_school and not school.is_active)
            or not AcademicYear.objects.filter(pk=year_id, school_id=school_id).exists()
            or not Household.objects.filter(pk=household_id, school_id=school_id).exists()):
        raise FixtureWorkerUnavailable()


def append_intake_episode(*, school_id, household_id, academic_year_id, window_id, version, opens_at, closes_at):
    if (type(window_id) is not UUID or not window_id.int or type(version) is not int
            or not 0 < version <= 2147483647
            or any(type(value) is not datetime or value.utcoffset() != timezone.utc.utcoffset(value)
                   for value in (opens_at, closes_at)) or closes_at <= opens_at):
        raise FixtureWorkerUnavailable()
    scope = (school_id, household_id, academic_year_id)
    with worker_transaction(scope, operation="intake"):
        _lock_scope(scope, active_school=True)
        _, _, _, Window, _ = _models()
        expected = dict(academic_year_id=academic_year_id, version=version, opens_at=opens_at, closes_at=closes_at)
        prior = Window.objects.filter(pk=window_id).first()
        if prior is not None:
            if any(getattr(prior, key) != value for key, value in expected.items()):
                raise FixtureWorkerUnavailable()
            return prior
        # Normal model full_clean plus the existing PostgreSQL INSERT trigger
        # require the next immutable version under the school lock.
        row = Window(id=window_id, **expected)
        row.save(force_insert=True, using="default")
        return row


def append_payment_event(*, school_id, household_id, academic_year_id, attempt_id, event_key,
                         kind, amount_cents, currency, original_event_id=None):
    if (any(type(value) is not UUID or not value.int for value in (attempt_id, event_key))
            or kind not in ("SETTLED", "REVERSED") or type(kind) is not str
            or type(amount_cents) is not int or not 0 < amount_cents <= 2147483647
            or type(currency) is not str or re.fullmatch(r"[A-Z]{3}", currency) is None
            or (kind == "SETTLED" and original_event_id is not None)
            or (kind == "REVERSED" and (type(original_event_id) is not UUID or not original_event_id.int))):
        raise FixtureWorkerUnavailable()
    scope = (school_id, household_id, academic_year_id)
    with worker_transaction(scope, operation="payment"):
        _lock_scope(scope, active_school=False)
        _, _, _, _, Pending = _models()
        if not Pending.objects.filter(pk=attempt_id, application__school_id=school_id,
                application__household_id=household_id, application__academic_year_id=academic_year_id).exists():
            raise FixtureWorkerUnavailable()
        from jireh.financial_aid.synthetic_settlement import record_fictional_payment_event

        return record_fictional_payment_event(attempt_id=attempt_id, event_key=event_key, kind=kind,
            amount_cents=amount_cents, currency=currency, original_event_id=original_event_id)


def main(argv=None):
    arguments = vars(parser().parse_args(argv))
    operation = arguments.pop("operation")
    if os.environ.get("DJANGO_SETTINGS_MODULE") != SETTINGS_MODULE:
        print("fictional_fixture_worker_unavailable", file=sys.stderr)
        return 2
    import django
    from django.core.exceptions import ValidationError
    from django.db import DatabaseError
    from django.http import Http404
    from jireh.financial_aid.submission_contract import SubmissionContractError
    from .config import RuntimeConfigurationError

    try:
        django.setup()
        function = append_intake_episode if operation == "intake" else append_payment_event
        row = function(**arguments)
    except (RuntimeConfigurationError, FixtureWorkerUnavailable, DatabaseError, ValidationError,
            Http404, SubmissionContractError):
        print("fictional_fixture_worker_unavailable", file=sys.stderr)
        return 2
    result = {"operation": operation, "id": str(row.pk)}
    if operation == "payment":
        result["event_key"] = str(row.event_key)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
