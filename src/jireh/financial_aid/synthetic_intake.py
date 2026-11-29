"""Immutable intake episodes for the explicitly isolated submission acceptance."""
from django.conf import settings
from django.utils import timezone

from .models import SyntheticIntakeWindow
from .submission_contract import SubmissionContractError


def final_intake_required():
    return getattr(settings, "JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE", False) is True


def current_intake_window(application, *, now=None):
    """Caller holds the school/application locks; a later episode retires prior ones."""
    now = now or timezone.now()
    window = SyntheticIntakeWindow.objects.filter(
        academic_year_id=application.academic_year_id,
        academic_year__school_id=application.school_id,
    ).order_by("-version").first()
    if window is None or not window.opens_at <= now < window.closes_at:
        return None
    return window


def require_intake_window(application):
    window = current_intake_window(application)
    if window is None:
        raise SubmissionContractError("submission_window_closed")
    return window


def attempt_window_current(attempt, application, *, now=None):
    """An unobserved closure remains final because the original episode never changes."""
    if attempt.intake_window_id is None:
        return not final_intake_required()
    window = current_intake_window(application, now=now)
    return (window is not None and attempt.intake_window_id == window.pk
            and window.opens_at <= attempt.created_at < window.closes_at)
