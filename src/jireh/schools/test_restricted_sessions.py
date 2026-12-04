"""Restricted session persistence and signing-domain regression coverage."""
from datetime import timedelta
from uuid import uuid4

from django.contrib.sessions.backends.db import SessionStore as DefaultSessionStore
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.sessions.models import Session
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from jireh.runtime.restricted_customer_sessions import SessionStore as CustomerSessionStore
from jireh.runtime.restricted_operator_sessions import SessionStore as OperatorSessionStore
from jireh.schools.models import RestrictedCustomerSession, RestrictedOperatorSession


@override_settings(SECRET_KEY="fictional-common-secret-for-session-isolation-tests", SECRET_KEY_FALLBACKS=[])
class RestrictedSessionIsolationTests(TestCase):
    def row(self, model, store_class, key, value, *, expired=False):
        return model.objects.create(
            session_key=key, session_data=store_class().encode({"fictional_probe": value}),
            expire_date=timezone.now() + timedelta(minutes=-1 if expired else 5),
        )

    def test_backends_and_model_decoders_use_separate_tables_and_salts(self):
        self.assertIs(CustomerSessionStore.get_model_class(), RestrictedCustomerSession)
        self.assertIs(OperatorSessionStore.get_model_class(), RestrictedOperatorSession)
        self.assertIs(RestrictedCustomerSession.get_session_store_class(), CustomerSessionStore)
        self.assertIs(RestrictedOperatorSession.get_session_store_class(), OperatorSessionStore)
        self.assertEqual(RestrictedCustomerSession._meta.db_table, "schools_restrictedcustomersession")
        self.assertEqual(RestrictedOperatorSession._meta.db_table, "schools_restrictedoperatorsession")
        self.assertEqual(CustomerSessionStore().key_salt, "jireh.restricted.customer.session.v1")
        self.assertEqual(OperatorSessionStore().key_salt, "jireh.restricted.operator.session.v1")
        self.assertEqual(len({CustomerSessionStore().key_salt, OperatorSessionStore().key_salt,
                              DefaultSessionStore().key_salt}), 3)

    def test_same_key_loads_only_the_selected_surface_namespace(self):
        key = uuid4().hex
        rows = (
            (RestrictedCustomerSession, CustomerSessionStore, "customer"),
            (RestrictedOperatorSession, OperatorSessionStore, "operator"),
            (Session, DefaultSessionStore, "default"),
        )
        for model, store, value in rows:
            self.row(model, store, key, value)
        for model, store, value in rows:
            with self.subTest(surface=value):
                self.assertEqual(store(session_key=key).load(), {"fictional_probe": value})
                self.assertEqual(model.objects.get(session_key=key).get_decoded(), {"fictional_probe": value})

    def test_customer_session_key_does_not_resolve_in_operator_or_default_backend(self):
        key = uuid4().hex
        self.row(RestrictedCustomerSession, CustomerSessionStore, key, "customer-only")
        self.assertEqual(OperatorSessionStore(session_key=key).load(), {})
        self.assertEqual(DefaultSessionStore(session_key=key).load(), {})
        self.assertEqual(CustomerSessionStore(session_key=key).load(), {"fictional_probe": "customer-only"})

    def test_copied_signed_payload_is_rejected_even_when_secrets_match(self):
        customer, operator, default = CustomerSessionStore(), OperatorSessionStore(), DefaultSessionStore()
        stores = (customer, operator, default)
        payloads = [store.encode({"fictional_probe": label})
                    for store, label in zip(stores, ("customer", "operator", "default"))]
        for index, store in enumerate(stores):
            for source, payload in enumerate(payloads):
                with self.subTest(target=index, source=source):
                    if index == source:
                        self.assertIn("fictional_probe", store.decode(payload))
                    else:
                        with self.assertLogs("django.security.SuspiciousSession", level="WARNING"):
                            self.assertEqual(store.decode(payload), {})
        key = uuid4().hex
        copied = RestrictedOperatorSession.objects.create(
            session_key=key, session_data=payloads[0], expire_date=timezone.now() + timedelta(minutes=5),
        )
        with self.assertLogs("django.security.SuspiciousSession", level="WARNING"):
            self.assertEqual(copied.get_decoded(), {})

    def test_legitimate_update_rotation_and_delete_do_not_touch_matching_foreign_keys(self):
        for own_model, own_store, other_model, other_store in (
            (RestrictedCustomerSession, CustomerSessionStore, RestrictedOperatorSession, OperatorSessionStore),
            (RestrictedOperatorSession, OperatorSessionStore, RestrictedCustomerSession, CustomerSessionStore),
        ):
            with self.subTest(surface=own_model._meta.db_table):
                store = own_store()
                store["fictional_probe"] = "own-create"
                store.create()
                old_key = store.session_key
                self.row(other_model, other_store, old_key, "other-preserved")
                self.row(Session, DefaultSessionStore, old_key, "default-preserved")
                self.assertEqual(own_store(session_key=old_key).load(), {"fictional_probe": "own-create"})
                store["fictional_probe"] = "own-update"
                store.save()
                self.assertEqual(own_store(session_key=old_key).load(), {"fictional_probe": "own-update"})
                store.cycle_key()
                new_key = store.session_key
                self.assertNotEqual(new_key, old_key)
                self.assertFalse(own_model.objects.filter(session_key=old_key).exists())
                self.assertEqual(own_store(session_key=new_key).load(), {"fictional_probe": "own-update"})
                store.delete()
                self.assertFalse(own_model.objects.filter(session_key=new_key).exists())
                self.assertEqual(other_store(session_key=old_key).load(), {"fictional_probe": "other-preserved"})
                self.assertEqual(DefaultSessionStore(session_key=old_key).load(), {"fictional_probe": "default-preserved"})

    @override_settings(
        SESSION_COOKIE_AGE=900, SESSION_EXPIRE_AT_BROWSER_CLOSE=True,
        SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_DOMAIN=None,
        SESSION_COOKIE_PATH="/", SESSION_SAVE_EVERY_REQUEST=False,
    )
    def test_browser_close_cookie_preserves_explicit_database_expiry(self):
        for surface, model, store_class in (
            ("customer", RestrictedCustomerSession, CustomerSessionStore),
            ("operator", RestrictedOperatorSession, OperatorSessionStore),
        ):
            for expiry in (900, 300):
                with self.subTest(surface=surface, expiry=expiry), override_settings(
                    SESSION_ENGINE=f"jireh.runtime.restricted_{surface}_sessions",
                    SESSION_COOKIE_NAME=f"__Host-jireh_{surface}",
                ):
                    request = RequestFactory().get("/", secure=True)
                    middleware = SessionMiddleware(lambda request: HttpResponse())
                    middleware.process_request(request)
                    request.session["fictional_probe"] = surface
                    request.session.set_expiry(expiry)
                    before = timezone.now()
                    response = middleware.process_response(request, HttpResponse())
                    after = timezone.now()

                    cookie = response.cookies[f"__Host-jireh_{surface}"]
                    self.assertEqual(cookie["max-age"], "")
                    self.assertEqual(cookie["expires"], "")
                    self.assertEqual(cookie["domain"], "")
                    self.assertEqual(cookie["path"], "/")
                    self.assertTrue(cookie["secure"])
                    self.assertTrue(cookie["httponly"])
                    self.assertEqual(cookie["samesite"], "Lax")

                    row = model.objects.get(session_key=cookie.value)
                    self.assertGreaterEqual(row.expire_date, before + timedelta(seconds=expiry))
                    self.assertLessEqual(row.expire_date, after + timedelta(seconds=expiry))
                    self.assertEqual(store_class(session_key=cookie.value).load()["fictional_probe"], surface)
                    model.objects.filter(session_key=cookie.value).update(
                        expire_date=timezone.now() - timedelta(seconds=1),
                    )
                    self.assertEqual(store_class(session_key=cookie.value).load(), {})

    def test_expiry_cleanup_stays_in_its_surface_table(self):
        key = uuid4().hex
        for model, store in ((RestrictedCustomerSession, CustomerSessionStore),
                             (RestrictedOperatorSession, OperatorSessionStore), (Session, DefaultSessionStore)):
            self.row(model, store, key, "expired-fixture", expired=True)
        CustomerSessionStore.clear_expired()
        self.assertFalse(RestrictedCustomerSession.objects.filter(session_key=key).exists())
        self.assertTrue(RestrictedOperatorSession.objects.filter(session_key=key).exists())
        self.assertTrue(Session.objects.filter(session_key=key).exists())
        OperatorSessionStore.clear_expired()
        self.assertFalse(RestrictedOperatorSession.objects.filter(session_key=key).exists())
        self.assertTrue(Session.objects.filter(session_key=key).exists())
