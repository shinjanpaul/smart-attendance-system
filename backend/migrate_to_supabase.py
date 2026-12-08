"""
VeriFace AI • Idempotent SQLite -> Supabase PostgreSQL & Private Storage Migration

Rules enforced:
- Reads DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY strictly from env / .env.
- Never copies legacy SQLite admin/teacher password hashes (uses INITIAL_* env or unusable password).
- Preserves exact SQLite primary keys and 128-D / multi-angle face_embedding structures.
- Migrates media files into private Supabase Storage bucket without exposing service keys.
- Resets all PostgreSQL sequences (including core_task and core_submission) and verifies FK counts.

Usage:
  1. Ensure USE_SQLITE=False and DATABASE_URL (Session Pooler port 5432) are set in .env
  2. Run: python manage.py migrate --noinput
  3. Dry-run / backup check: python migrate_to_supabase.py --dry-run
  4. Execute migration: python migrate_to_supabase.py --execute
"""

import argparse
import json
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

import django

BASE_DIR = Path(__file__).resolve().parent
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'smart_attendance.settings')
django.setup()

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import connection, transaction
from core.models import AttendanceLog, CustomUser, StudentClass, StudentClass as _SC, Subject, Submission, Task
from core.supabase_storage import SupabasePrivateStorage, supabase_storage_configured


DEFAULT_BACKUP_ROOT = Path.home() / '.veriface_backups'

SUBJECT_TEACHER_MAP = {
    'IT801': 'prof_sudipta',
    'IT802': 'prof_rituparna',
    'IT803': 'prof_ananya',
    'CS601': 'prof_debashis',
    'AD401': 'prof_rajesh',
}


def create_offline_backups(sqlite_path: Path, backup_root: Path):
    """Creates immutable SQLite backup via sqlite3.backup() and copies media outside the repo."""
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    out_dir = backup_root / f"veriface_backup_{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    db_backup_path = out_dir / 'db.sqlite3.backup'
    with sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True) as src:
        with sqlite3.connect(db_backup_path.as_posix()) as dst:
            src.backup(dst)

    media_src = BASE_DIR / 'media'
    media_dst = out_dir / 'media'
    if media_src.exists():
        shutil.copytree(media_src, media_dst, dirs_exist_ok=True)

    return out_dir, db_backup_path, media_dst


def read_sqlite_snapshot(sqlite_path: Path):
    """Reads all tables from SQLite strictly in read-only URI mode."""
    conn = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    data = {}
    for table in (
        'core_studentclass',
        'core_subject',
        'core_customuser',
        'core_attendancelog',
        'core_task',
        'core_submission',
    ):
        cur.execute(f"SELECT * FROM {table} ORDER BY id")
        data[table] = [dict(r) for r in cur.fetchall()]

    conn.close()
    return data


def _resolve_local_media_file(rel_path: str):
    if not rel_path:
        return None
    clean = str(rel_path).replace('\\', '/').lstrip('/')
    if clean.startswith('media/'):
        clean = clean[6:]
    candidates = [
        BASE_DIR / 'media' / clean,
        BASE_DIR / 'media' / 'profiles' / os.path.basename(clean),
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return clean, p
    return clean, None


def _upload_media_if_present(storage, rel_path: str, uploaded_stats: list):
    clean, local_path = _resolve_local_media_file(rel_path)
    if not clean or not local_path or not storage:
        return clean
    with open(local_path, 'rb') as f:
        saved_name = storage._save(clean, ContentFile(f.read(), name=clean))
    uploaded_stats.append(saved_name)
    return saved_name


def _parse_json_field(val):
    if val is None or val == '':
        return None
    if isinstance(val, (list, dict)):
        return val
    return json.loads(val)


def reset_postgres_sequences():
    """Resets PostgreSQL sequences for all migrated core tables including task and submission."""
    tables = [
        'core_studentclass',
        'core_subject',
        'core_customuser',
        'core_attendancelog',
        'core_task',
        'core_submission',
    ]
    with connection.cursor() as cur:
        for tbl in tables:
            cur.execute(
                f"""
                SELECT setval(
                    pg_get_serial_sequence(%s, 'id'),
                    COALESCE((SELECT MAX(id) FROM {tbl}), 1),
                    (SELECT MAX(id) IS NOT NULL FROM {tbl})
                );
                """,
                [tbl],
            )


def run_migration(execute: bool = False):
    sqlite_path = BASE_DIR / 'db.sqlite3'
    if not sqlite_path.exists():
        raise FileNotFoundError(f"SQLite source database not found at {sqlite_path}")

    engine = settings.DATABASES.get('default', {}).get('ENGINE', '')
    if execute and 'postgresql' not in engine:
        raise RuntimeError(
            "Target database is not PostgreSQL. Set USE_SQLITE=False and DATABASE_URL in .env first."
        )

    snapshot = read_sqlite_snapshot(sqlite_path)
    counts_src = {k: len(v) for k, v in snapshot.items()}

    print("=== VeriFace AI Migration Plan Summary ===")
    print(f"Target DB Engine: {engine}")
    print(f"Source counts (SQLite): {json.dumps(counts_src, indent=2)}")

    if not execute:
        print("\n[DRY-RUN] No writes performed. Re-run with --execute to migrate.")
        return

    backup_dir, db_bak, media_bak = create_offline_backups(sqlite_path, DEFAULT_BACKUP_ROOT)
    print(f"[BACKUP] SQLite backed up to: {db_bak}")
    print(f"[BACKUP] Media backed up to:  {media_bak}")

    storage = SupabasePrivateStorage() if supabase_storage_configured() else None
    if storage:
        storage.ensure_private_bucket()
        print(f"[STORAGE] Verified private bucket '{storage.bucket}' on Supabase Storage.")
    else:
        print("[STORAGE] WARNING: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not configured; media not uploaded to cloud storage.")

    uploaded_files = []
    initial_admin_pwd = os.getenv('INITIAL_ADMIN_PASSWORD')
    initial_faculty_pwd = os.getenv('INITIAL_FACULTY_PASSWORD')

    with transaction.atomic():
        # 1. StudentClass
        for row in snapshot['core_studentclass']:
            StudentClass.objects.update_or_create(
                id=row['id'],
                defaults={
                    'name': row['name'],
                    'department': row['department'],
                },
            )

        # 2. CustomUser (before assigning Subject.teacher, preserving exact IDs)
        for row in snapshot['core_customuser']:
            username = row['username']
            role = row['role']
            raw_emb = _parse_json_field(row['face_embedding'])

            # Hammad has no registered profile picture; ensure no stale mirrored vector is migrated
            pic_rel = row['profile_picture'] or ''
            if username.lower() == 'hammad_akhter' and not pic_rel:
                raw_emb = None

            stored_pic_name = ''
            if pic_rel:
                stored_pic_name = _upload_media_if_present(storage, pic_rel, uploaded_files)

            user, _ = CustomUser.objects.update_or_create(
                id=row['id'],
                defaults={
                    'username': username,
                    'first_name': row['first_name'] or '',
                    'last_name': row['last_name'] or '',
                    'email': row['email'] or '',
                    'role': role,
                    'department': row['department'] or 'Information Technology',
                    'roll_number': row['roll_number'] or None,
                    'student_class_id': row['student_class_id'],
                    'face_embedding': raw_emb,
                    'profile_picture': stored_pic_name or '',
                    'is_staff': bool(row['is_staff']) or role in ('ADMIN', 'TEACHER'),
                    'is_active': bool(row['is_active']),
                    'is_superuser': bool(row['is_superuser']) or role == 'ADMIN',
                },
            )
            # Never migrate weak/legacy SQLite hashes
            if role == 'ADMIN' or user.is_superuser:
                if initial_admin_pwd:
                    user.set_password(initial_admin_pwd)
                else:
                    user.set_unusable_password()
            elif role == 'TEACHER':
                if initial_faculty_pwd:
                    user.set_password(initial_faculty_pwd)
                else:
                    user.set_unusable_password()
            else:
                user.set_unusable_password()
            user.save(update_fields=['password'])

        # 3. Subject (with teacher FK mapping)
        teachers_by_uname = {
            u.username.lower(): u.id
            for u in CustomUser.objects.filter(role='TEACHER')
        }
        for row in snapshot['core_subject']:
            t_uname = SUBJECT_TEACHER_MAP.get(row['code'])
            teacher_id = teachers_by_uname.get(t_uname.lower()) if t_uname else None
            Subject.objects.update_or_create(
                id=row['id'],
                defaults={
                    'name': row['name'],
                    'code': row['code'],
                    'student_class_id': row['student_class_id'],
                    'teacher_id': teacher_id,
                },
            )

        # 4. AttendanceLog (preserving all records under SESSION_1)
        for row in snapshot['core_attendancelog']:
            snap_rel = row['snapshot'] or ''
            stored_snap = _upload_media_if_present(storage, snap_rel, uploaded_files) if snap_rel else ''
            AttendanceLog.objects.update_or_create(
                id=row['id'],
                defaults={
                    'student_id': row['student_id'],
                    'student_class_id': row['student_class_id'],
                    'subject_id': row['subject_id'],
                    'session_slot': row.get('session_slot') or 'SESSION_1',
                    'date': row['date'],
                    'status': row['status'],
                    'verification_method': row['verification_method'],
                    'confidence_score': row['confidence_score'],
                    'snapshot': stored_snap or '',
                },
            )

        # 5. Task
        for row in snapshot['core_task']:
            Task.objects.update_or_create(
                id=row['id'],
                defaults={
                    'title': row['title'],
                    'description': row['description'],
                    'assigned_by_id': row['assigned_by_id'],
                    'assigned_to_id': row['assigned_to_id'],
                    'deadline': row['deadline'],
                    'priority': row['priority'],
                    'status': row['status'],
                },
            )

        # 6. Submission
        for row in snapshot['core_submission']:
            sub_rel = row['submission_file'] or ''
            stored_sub = _upload_media_if_present(storage, sub_rel, uploaded_files) if sub_rel else ''
            Submission.objects.update_or_create(
                id=row['id'],
                defaults={
                    'task_id': row['task_id'],
                    'student_id': row['student_id'],
                    'submission_file': stored_sub or '',
                    'status': row['status'],
                    'feedback': row['feedback'],
                    'score': row['score'],
                },
            )

    reset_postgres_sequences()

    counts_dst = {
        'core_studentclass': StudentClass.objects.count(),
        'core_subject': Subject.objects.count(),
        'core_customuser': CustomUser.objects.count(),
        'core_attendancelog': AttendanceLog.objects.count(),
        'core_task': Task.objects.count(),
        'core_submission': Submission.objects.count(),
    }

    print("\n=== Migration Reconciliation ===")
    for k, src_cnt in counts_src.items():
        dst_cnt = counts_dst[k]
        status_str = "OK" if src_cnt == dst_cnt else "MISMATCH"
        print(f"  {k:20s}: SQLite={src_cnt} -> Postgres={dst_cnt} [{status_str}]")
    print(f"  Media files uploaded to private storage: {len(uploaded_files)}")
    print(f"  Offline backup directory: {backup_dir}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Migrate SQLite data and media to Supabase PostgreSQL + Storage.')
    parser.add_argument('--execute', action='store_true', help='Perform the PostgreSQL migration after backups.')
    parser.add_argument('--dry-run', action='store_true', help='Inspect SQLite counts without writing to PostgreSQL.')
    args = parser.parse_args()
    run_migration(execute=bool(args.execute))
