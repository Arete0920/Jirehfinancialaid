"""Operator-only restricted router; no customer routes or activation endpoint."""
from .operator_portal_urls import urlpatterns as operator_patterns
from .restricted_probes import urlpatterns as probes

urlpatterns = [*probes, *operator_patterns]
