"""
VeriFace AI • Django Signals for Legacy SQLite -> Supabase REST Mirroring
Disabled automatically when Django connects directly to Supabase PostgreSQL
(single source of truth mode).
"""

from django.conf import settings
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from .models import CustomUser, StudentClass, Subject, AttendanceLog


def _legacy_sync_enabled():
    db_engine = settings.DATABASES.get('default', {}).get('ENGINE', '')
    if 'postgresql' in db_engine or not getattr(settings, 'USE_SQLITE', True):
        return False
    return bool(getattr(settings, 'ENABLE_LEGACY_SUPABASE_SYNC', False))


@receiver(post_save, sender=CustomUser)
def on_user_saved(sender, instance, **kwargs):
    if not _legacy_sync_enabled() or getattr(instance, '_skip_supabase_sync', False):
        return
    try:
        from .supabase_sync import push_user_to_supabase
        push_user_to_supabase(instance)
    except Exception as e:
        print(f"[Supabase Signal] Error syncing user '{instance.username}': {e}")


@receiver(post_delete, sender=CustomUser)
def on_user_deleted(sender, instance, **kwargs):
    try:
        from .face_registry import get_local_registry
        reg = get_local_registry()
        reg.upsert_student(
            student_id=instance.id,
            username=instance.username,
            full_name=f"{instance.first_name} {instance.last_name}".strip() or instance.username,
            roll_number=instance.roll_number,
            class_id=instance.student_class_id,
            is_active=False,
        )
    except Exception:
        pass
    if not _legacy_sync_enabled():
        return
    try:
        from .supabase_sync import delete_user_from_supabase
        delete_user_from_supabase(instance.username)
    except Exception as e:
        print(f"[Supabase Signal] Error deleting user '{instance.username}': {e}")


@receiver(post_save, sender=StudentClass)
def on_class_saved(sender, instance, **kwargs):
    if not _legacy_sync_enabled() or getattr(instance, '_skip_supabase_sync', False):
        return
    try:
        from .supabase_sync import push_class_to_supabase
        push_class_to_supabase(instance)
    except Exception as e:
        print(f"[Supabase Signal] Error syncing class '{instance.name}': {e}")


@receiver(post_delete, sender=StudentClass)
def on_class_deleted(sender, instance, **kwargs):
    if not _legacy_sync_enabled():
        return
    try:
        from .supabase_sync import delete_class_from_supabase
        delete_class_from_supabase(instance.id)
    except Exception as e:
        print(f"[Supabase Signal] Error deleting class: {e}")


@receiver(post_save, sender=Subject)
def on_subject_saved(sender, instance, **kwargs):
    if not _legacy_sync_enabled() or getattr(instance, '_skip_supabase_sync', False):
        return
    try:
        from .supabase_sync import push_subject_to_supabase
        push_subject_to_supabase(instance)
    except Exception as e:
        print(f"[Supabase Signal] Error syncing subject '{instance.code}': {e}")


@receiver(post_delete, sender=Subject)
def on_subject_deleted(sender, instance, **kwargs):
    if not _legacy_sync_enabled():
        return
    try:
        from .supabase_sync import delete_subject_from_supabase
        delete_subject_from_supabase(instance.id)
    except Exception as e:
        print(f"[Supabase Signal] Error deleting subject: {e}")


@receiver(post_save, sender=AttendanceLog)
def on_attendance_saved(sender, instance, **kwargs):
    if not _legacy_sync_enabled() or getattr(instance, '_skip_supabase_sync', False):
        return
    try:
        from .supabase_sync import push_attendance_log_to_supabase
        push_attendance_log_to_supabase(instance)
    except Exception as e:
        print(f"[Supabase Signal] Error syncing attendance for '{instance.student.username}': {e}")
