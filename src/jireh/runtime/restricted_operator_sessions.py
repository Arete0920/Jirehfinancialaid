"""Django's database session behavior with an operator-only relation and salt."""
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore


class SessionStore(DatabaseSessionStore):
    @classmethod
    def get_model_class(cls):
        from jireh.schools.models import RestrictedOperatorSession

        return RestrictedOperatorSession

    @property
    def key_salt(self):
        return "jireh.restricted.operator.session.v1"
