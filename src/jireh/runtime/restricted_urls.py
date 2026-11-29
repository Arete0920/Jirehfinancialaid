"""Customer-only restricted router; existing handlers retain their own guards."""
from .customer_financial_portal_urls import urlpatterns as customer_patterns
from .restricted_probes import urlpatterns as probes

urlpatterns = [*probes, *customer_patterns]
