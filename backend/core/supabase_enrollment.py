"""
Supabase Student Enrollment Retrieval & Processing Pipeline.

Connects to the project's existing Supabase PostgreSQL database (`CustomUser`)
and private Supabase Storage bucket (`student-profiles`), downloads enrolled
student images securely using backend-only credentials, validates image quality
with InsightFace (`buffalo_l`), selects up to 10 diverse high-quality embeddings
per student, and persists them in the local recognition database (`LocalFaceRegistry`).
"""

import hashlib
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings

from .ai_engine import (
    DUPLICATE_SIMILARITY_THRESHOLD,
    FACE_DETECTION_THRESHOLD,
    FACE_EMBEDDING_DIM,
    FACE_MIN_BLUR_VARIANCE,
    FACE_MIN_SIZE,
    MAX_EMBEDDINGS_PER_STUDENT,
    analyze_faces,
    assess_face_quality,
    decode_image_with_exif,
    ensure_8bit_bgr,
    get_face_analysis,
    select_diverse_embeddings,
)
from .face_registry import LocalFaceRegistry, get_local_registry
from .models import CustomUser

logger = logging.getLogger(__name__)


class SupabaseEnrollmentClient:
    """Secure authenticated client for Supabase Storage bucket listing and downloads."""

    def __init__(
        self,
        supabase_url: Optional[str] = None,
        service_role_key: Optional[str] = None,
        bucket: Optional[str] = None,
        timeout: float = 15.0,
        max_retries: int = 3,
    ):
        self.base_url = (supabase_url or getattr(settings, "SUPABASE_URL", "")).rstrip("/")
        self.service_key = service_role_key or getattr(settings, "SUPABASE_SERVICE_ROLE_KEY", "")
        self.bucket = bucket or getattr(settings, "SUPABASE_STORAGE_BUCKET", "student-profiles")
        self.timeout = float(timeout)
        self.max_retries = int(max_retries)

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.service_key and self.bucket)

    def _headers(self, content_type: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    @staticmethod
    def normalize_object_path(raw_path: str) -> str:
        clean = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
        if clean.startswith("media/"):
            clean = clean[6:]
        return clean

    @staticmethod
    def _encode_path(clean_path: str) -> str:
        return "/".join(urllib.parse.quote(part, safe="") for part in clean_path.split("/") if part)

    def _request_with_retries(self, req: urllib.request.Request) -> bytes:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if 200 <= resp.status < 300:
                        return resp.read()
                    raise RuntimeError(f"HTTP {resp.status}")
            except urllib.error.HTTPError as exc:
                # Do not retry permanent 4xx errors (400, 401, 403, 404)
                if 400 <= exc.code < 500 and exc.code != 429:
                    raise
                last_exc = exc
            except Exception as exc:
                last_exc = exc
            if attempt < self.max_retries:
                time.sleep(0.4 * (2 ** (attempt - 1)))
        raise RuntimeError(f"Request failed after {self.max_retries} attempts: {last_exc}")

    def list_bucket_objects(self, prefix: str = "", page_size: int = 100) -> List[str]:
        """
        Recursively lists all object keys in the private Supabase Storage bucket
        using offset/limit pagination.
        """
        if not self.is_configured:
            return []

        discovered_files: List[str] = []
        queue: List[str] = [prefix.strip("/")]

        while queue:
            curr_prefix = queue.pop(0)
            offset = 0
            while True:
                list_url = f"{self.base_url}/storage/v1/object/list/{self.bucket}"
                payload = json.dumps(
                    {
                        "prefix": curr_prefix,
                        "limit": page_size,
                        "offset": offset,
                        "sortBy": {"column": "name", "order": "asc"},
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    list_url,
                    data=payload,
                    headers=self._headers(content_type="application/json"),
                    method="POST",
                )
                raw = self._request_with_retries(req)
                entries = json.loads(raw.decode("utf-8"))
                if not entries:
                    break

                for entry in entries:
                    name = (entry.get("name") or "").strip("/")
                    if not name:
                        continue
                    full_key = f"{curr_prefix}/{name}" if curr_prefix else name
                    # Supabase storage folder placeholders have id=None and metadata=None
                    if entry.get("id") is None and entry.get("metadata") is None:
                        queue.append(full_key)
                    else:
                        discovered_files.append(full_key)

                if len(entries) < page_size:
                    break
                offset += page_size

        return discovered_files

    def download_storage_object(self, object_path: str) -> bytes:
        """Downloads a private object from Supabase Storage using service_role auth."""
        if not self.is_configured:
            raise RuntimeError("Supabase Storage credentials are not configured.")
        clean = self.normalize_object_path(object_path)
        encoded = self._encode_path(clean)
        url = f"{self.base_url}/storage/v1/object/authenticated/{self.bucket}/{encoded}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        return self._request_with_retries(req)

    def fetch_legacy_profile_urls(self) -> Dict[str, str]:
        """
        Optional fallback lookup for `public.profiles.profile_picture_url`
        if a student record has no `profile_picture` path in `student-profiles`.
        """
        if not self.is_configured:
            return {}
        try:
            url = f"{self.base_url}/rest/v1/profiles?select=username,profile_picture_url&role=eq.STUDENT"
            req = urllib.request.Request(url, headers=self._headers(), method="GET")
            raw = self._request_with_retries(req)
            rows = json.loads(raw.decode("utf-8"))
            return {
                str(r["username"]).strip().lower(): str(r["profile_picture_url"]).strip()
                for r in rows
                if r.get("username") and r.get("profile_picture_url")
            }
        except Exception as exc:
            logger.debug("Legacy public.profiles lookup skipped: %s", exc)
            return {}

    def download_external_url(self, url: str) -> bytes:
        req = urllib.request.Request(url, method="GET")
        return self._request_with_retries(req)


def _discover_student_image_sources(
    student: CustomUser,
    bucket_objects: List[str],
    legacy_urls: Dict[str, str],
) -> List[Tuple[str, str]]:
    """
    Maps a student record (`CustomUser`) to all candidate image sources.
    Returns deduplicated list of `(source_kind, source_path_or_url)` where
    `source_kind` is `'storage'` or `'url'`.
    """
    sources: List[Tuple[str, str]] = []
    seen = set()

    def _add(kind: str, val: str) -> None:
        norm = val.strip()
        if not norm:
            return
        key = (kind, norm)
        if key not in seen:
            seen.add(key)
            sources.append(key)

    # 1. Primary path from Django CustomUser.profile_picture
    pic_name = SupabaseEnrollmentClient.normalize_object_path(
        getattr(getattr(student, "profile_picture", None), "name", "") or ""
    )
    if pic_name:
        _add("storage", pic_name)

    # 2. Any multi-image folder convention in bucket `student-profiles`:
    #    e.g. profiles/<student_id>/..., profiles/students/<student_id>/...,
    #         profiles/<username>/..., profiles/<roll_number>/..., students/<student_id>/...
    prefixes = [
        f"profiles/{student.id}/",
        f"profiles/students/{student.id}/",
        f"students/{student.id}/",
    ]
    if student.username:
        prefixes.append(f"profiles/{student.username}/")
        prefixes.append(f"profiles/students/{student.username}/")
    if student.roll_number:
        prefixes.append(f"profiles/{student.roll_number}/")

    prefixes_lower = tuple(p.lower() for p in prefixes)
    for obj_key in bucket_objects:
        if obj_key.lower().startswith(prefixes_lower):
            _add("storage", obj_key)

    # 3. Legacy fallback URL from public.profiles only if no storage path exists
    if not sources and student.username:
        legacy_url = legacy_urls.get(student.username.strip().lower())
        if legacy_url:
            _add("url", legacy_url)

    return sources


def _evaluate_enrollment_image(photo_bytes: bytes) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Validates a single enrollment image with InsightFace (`buffalo_l`).
    Rejects corrupt images, 0-face images, multi-face ambiguous images, and low-quality crops.
    Returns `(accepted_template_dict, rejection_reason)`.
    """
    img = decode_image_with_exif(photo_bytes, max_dim=1280)
    if img is None:
        return None, "invalid_or_corrupt_image"

    app = get_face_analysis()

    def _detect_and_validate(frame_bgr):
        faces = app.get(frame_bgr)
        if not faces:
            return [], "no_face_detected"

        # Count reasonably confident detections to catch group/ambiguous enrollment photos
        significant_faces = [
            f for f in faces if float(getattr(f, "det_score", 0.0) or 0.0) >= max(0.35, FACE_DETECTION_THRESHOLD - 0.1)
        ]
        if len(significant_faces) > 1:
            return [], f"ambiguous_multiple_faces (count={len(significant_faces)})"

        valid_candidates = []
        last_reason = "no_valid_face"
        for f in faces:
            ok, reason, metrics = assess_face_quality(
                frame_bgr,
                f,
                min_det_score=FACE_DETECTION_THRESHOLD,
                min_size=FACE_MIN_SIZE,
                min_blur_variance=FACE_MIN_BLUR_VARIANCE,
                strict_blur=True,
            )
            if not ok:
                last_reason = reason
                continue
            emb = getattr(f, "normed_embedding", None)
            if emb is None:
                emb = getattr(f, "embedding", None)
            arr = ensure_8bit_bgr(frame_bgr)
            _ = arr  # keep explicit BGR guarantee
            valid_candidates.append(
                {
                    "embedding": emb.tolist(),
                    "det_score": metrics["det_score"],
                    "blur_score": metrics["blur_score"],
                    "luminance": metrics["luminance"],
                    "face_width": metrics["face_width"],
                    "face_height": metrics["face_height"],
                    "quality_score": metrics["quality_score"],
                }
            )
        if not valid_candidates:
            return [], last_reason
        return valid_candidates, "ok"

    candidates, reason = _detect_and_validate(img)
    if not candidates and reason == "no_face_detected":
        # Check rotated orientations in case EXIF orientation tag was stripped
        import cv2

        for rot in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_180):
            rotated = ensure_8bit_bgr(cv2.rotate(img, rot))
            if rotated is None:
                continue
            rot_cands, rot_reason = _detect_and_validate(rotated)
            if rot_cands:
                candidates, reason = rot_cands, rot_reason
                break
            if rot_reason != "no_face_detected":
                reason = rot_reason
                break

    if not candidates:
        return None, reason

    return candidates[0], "ok"


def sync_enrollments_from_supabase(
    class_id: Optional[int] = None,
    student_ids: Optional[List[int]] = None,
    force: bool = False,
    sync_to_django_db: bool = True,
    registry: Optional[LocalFaceRegistry] = None,
    client: Optional[SupabaseEnrollmentClient] = None,
) -> Dict[str, Any]:
    """
    Retrieves enrolled student records and their images from Supabase, validates and
    extracts 512-D InsightFace (`buffalo_l`) embeddings, selects up to 10 diverse
    templates per student, and persists them into `LocalFaceRegistry`.
    """
    started_at = datetime.now(timezone.utc).isoformat()
    reg = registry or get_local_registry()
    sb_client = client or SupabaseEnrollmentClient()

    if not sb_client.is_configured:
        raise RuntimeError(
            "Supabase Storage is not configured. Check SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, "
            "and SUPABASE_STORAGE_BUCKET in backend/.env."
        )

    # Ensure InsightFace model is initialized once before looping over students
    get_face_analysis()

    students_qs = CustomUser.objects.filter(role="STUDENT", is_active=True).order_by("id")
    if class_id is not None:
        students_qs = students_qs.filter(student_class_id=int(class_id))
    if student_ids:
        students_qs = students_qs.filter(id__in=[int(s) for s in student_ids])

    bucket_objects: List[str] = []
    errors: List[str] = []
    try:
        bucket_objects = sb_client.list_bucket_objects(prefix="")
    except Exception as exc:
        err_msg = f"Failed to list Supabase Storage bucket '{sb_client.bucket}': {exc}"
        logger.warning(err_msg)
        errors.append(err_msg)

    legacy_urls: Dict[str, str] = {}

    report: Dict[str, Any] = {
        "started_at": started_at,
        "bucket": sb_client.bucket,
        "bucket_objects_discovered": len(bucket_objects),
        "students_seen": 0,
        "students_enrolled": 0,
        "images_retrieved": 0,
        "images_skipped_cached": 0,
        "faces_accepted": 0,
        "images_rejected": 0,
        "embeddings_stored": 0,
        "rejections": [],
        "errors": errors,
        "students": [],
    }

    for student in students_qs.iterator(chunk_size=100):
        report["students_seen"] += 1
        full_name = f"{student.first_name} {student.last_name}".strip() or student.username
        pic_name = SupabaseEnrollmentClient.normalize_object_path(
            getattr(getattr(student, "profile_picture", None), "name", "") or ""
        )

        reg.upsert_student(
            student_id=student.id,
            username=student.username,
            full_name=full_name,
            roll_number=student.roll_number,
            class_id=student.student_class_id,
            profile_picture=pic_name,
            is_active=student.is_active,
        )

        sources = _discover_student_image_sources(student, bucket_objects, legacy_urls)
        if not sources:
            if not legacy_urls:
                legacy_urls = sb_client.fetch_legacy_profile_urls()
                sources = _discover_student_image_sources(student, bucket_objects, legacy_urls)

        if not sources:
            reason = "no_image_path_in_supabase"
            report["images_rejected"] += 1
            report["rejections"].append(
                {"student_id": student.id, "username": student.username, "source": "", "reason": reason}
            )
            reg.record_rejection(student.id, "", "", reason)
            report["students"].append(
                {
                    "student_id": student.id,
                    "username": student.username,
                    "name": full_name,
                    "images_found": 0,
                    "embeddings_stored": 0,
                    "status": "no_images",
                }
            )
            continue

        existing_records = [] if force else reg.get_student_embeddings_records(student.id)
        existing_hashes = {r["image_sha256"]: r for r in existing_records if r["dim"] == FACE_EMBEDDING_DIM}
        candidate_templates: List[Dict[str, Any]] = list(existing_records) if not force else []
        seen_batch_hashes = set(existing_hashes.keys())
        new_embeddings_added = 0

        for kind, src in sources:
            try:
                if kind == "storage":
                    raw_bytes = sb_client.download_storage_object(src)
                else:
                    raw_bytes = sb_client.download_external_url(src)
            except Exception as exc:
                err_msg = f"Download failed for student={student.username} ({src}): {exc}"
                logger.error(err_msg)
                report["errors"].append(err_msg)
                report["images_rejected"] += 1
                report["rejections"].append(
                    {"student_id": student.id, "username": student.username, "source": src, "reason": f"download_failed: {exc}"}
                )
                reg.record_rejection(student.id, src, "", f"download_failed: {exc}")
                continue

            report["images_retrieved"] += 1
            img_sha = hashlib.sha256(raw_bytes).hexdigest()

            if not force and img_sha in seen_batch_hashes:
                report["images_skipped_cached"] += 1
                continue
            seen_batch_hashes.add(img_sha)

            tpl, rej_reason = _evaluate_enrollment_image(raw_bytes)
            # Release raw image bytes promptly to minimize memory footprint
            del raw_bytes

            if tpl is None:
                report["images_rejected"] += 1
                report["rejections"].append(
                    {
                        "student_id": student.id,
                        "username": student.username,
                        "source": src,
                        "image_sha256": img_sha[:16],
                        "reason": rej_reason,
                    }
                )
                reg.record_rejection(student.id, src, img_sha, rej_reason)
                continue

            report["faces_accepted"] += 1
            tpl["source_path"] = src
            tpl["image_sha256"] = img_sha
            candidate_templates.append(tpl)
            new_embeddings_added += 1

        # Deduplicate near-identical angles & retain up to MAX_EMBEDDINGS_PER_STUDENT diverse templates
        selected_templates = select_diverse_embeddings(
            candidate_templates,
            max_count=MAX_EMBEDDINGS_PER_STUDENT,
            dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
        )

        stored_count = reg.replace_student_embeddings(
            student_id=student.id,
            templates=selected_templates,
            expected_dim=FACE_EMBEDDING_DIM,
        )
        if stored_count > 0:
            report["students_enrolled"] += 1
        report["embeddings_stored"] += stored_count

        if sync_to_django_db and stored_count > 0:
            new_vectors = [t["embedding"] for t in selected_templates]
            # Only write if changed or legacy 128-D vectors are still in Django DB
            if new_embeddings_added > 0 or force or student.face_embedding != new_vectors:
                student.face_embedding = new_vectors
                student._skip_supabase_sync = True
                student.save(update_fields=["face_embedding"])

        report["students"].append(
            {
                "student_id": student.id,
                "username": student.username,
                "name": full_name,
                "images_found": len(sources),
                "embeddings_stored": stored_count,
                "status": "enrolled" if stored_count > 0 else "rejected",
            }
        )

    reg.record_sync_run(
        started_at=started_at,
        students_seen=report["students_seen"],
        images_retrieved=report["images_retrieved"],
        faces_accepted=report["faces_accepted"],
        images_rejected=report["images_rejected"],
        embeddings_stored=report["embeddings_stored"],
        errors=report["errors"],
    )
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["registry_stats"] = reg.get_stats()
    return report
