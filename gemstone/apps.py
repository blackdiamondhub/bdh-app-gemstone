from django.apps import AppConfig


class GemstoneConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "gemstone"

    def ready(self):
        # Polls Gemstone and runs the armed automations only inside this app's container
        # (BDH_APP_ID), never in tests or hub_smoke.
        from .connector.worker import start

        start()
