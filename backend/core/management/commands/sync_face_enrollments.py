"""
Django Management Command: sync_face_enrollments

Fetches enrolled student images from Supabase Storage (`student-profiles`),
extracts 512-D InsightFace (`buffalo_l`) embeddings, and persists the local
recognition database for offline attendance inference.
"""

import json
from django.core.management.base import BaseCommand

from core.supabase_enrollment import sync_enrollments_from_supabase


class Command(BaseCommand):
    help = "Sync enrolled student images from Supabase into the local InsightFace recognition database."

    def add_arguments(self, parser):
        parser.add_argument("--class-id", type=int, default=None, help="Filter by StudentClass ID.")
        parser.add_argument("--force", action="store_true", help="Re-process all images ignoring SHA-256 cache.")
        parser.add_argument(
            "--no-db-write",
            action="store_true",
            help="Update local SQLite face registry only without writing 512-D vectors back to Django DB.",
        )

    def handle(self, *args, **options):
        self.stdout.write(self.style.NOTICE("Syncing student face enrollments from Supabase..."))
        report = sync_enrollments_from_supabase(
            class_id=options["class_id"],
            force=bool(options["force"]),
            sync_to_django_db=not bool(options["no_db_write"]),
        )
        self.stdout.write(json.dumps(report, indent=2))
        if report["errors"]:
            self.stdout.write(self.style.WARNING(f"Completed with {len(report['errors'])} error(s)."))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Enrolled {report['students_enrolled']}/{report['students_seen']} students "
                    f"({report['embeddings_stored']} 512-D templates stored locally)."
                )
            )
