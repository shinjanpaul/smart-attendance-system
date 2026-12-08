from django.apps import AppConfig
from django.db.backends.signals import connection_created


def _set_postgres_search_path(sender, connection, **kwargs):
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SET search_path TO django_app;')


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        connection_created.connect(_set_postgres_search_path, dispatch_uid='veriface_set_pg_search_path')
        # Register automated Supabase Cloud synchronization signals (disabled automatically on Postgres)
        import core.signals  # noqa
