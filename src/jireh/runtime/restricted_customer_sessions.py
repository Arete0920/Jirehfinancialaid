"""Django's database session behavior with a customer-only relation and salt.

Extension points follow Django 5.2's database-backed session engine contract:
https://docs.djangoproject.com/en/5.2/topics/http/sessions/#extending-database-backed-session-engines
"""
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore


class SessionStore(DatabaseSessionStore):
    @classmethod
    def get_model_class(cls):
        from jireh.schools.models import RestrictedCustomerSession

        return RestrictedCustomerSession

    def get_expire_at_browser_close(self):
        """Keep restricted cookies nonpersistent without changing database expiry."""
        return True

    async def aget_expire_at_browser_close(self):
        return True

    @property
    def key_salt(self):
        return "jireh.restricted.customer.session.v1"
