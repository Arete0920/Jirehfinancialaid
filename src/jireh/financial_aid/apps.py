from django.apps import AppConfig


class FinancialAidConfig(AppConfig):
    name = "jireh.financial_aid"
    label = "financial_aid"
    verbose_name = "Jireh Financial Aid"

    def ready(self):
        from jireh.runtime.restricted_fixtures import install_restricted_fixtures

        install_restricted_fixtures()
