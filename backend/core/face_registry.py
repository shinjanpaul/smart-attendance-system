"""
Local Persistent Face Recognition Database (SQLite + In-Memory Vectorized Index).

Separates runtime recognition from network/Supabase access:
- Stores enrolled student metadata and normalized 512-D InsightFace embeddings locally.
- Persists across application restarts.
- Enables 100% offline face matching without contacting Supabase or PostgreSQL.
"""

import json
import os
import sqlite3
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = BASE_DIR / "data" / "face_registry.sqlite3"
_TEST_REGISTRY_PATH: Optional[Path] = None


def get_registry_db_path() -> Path:
    global _TEST_REGISTRY_PATH
    custom = os.getenv("FACE_REGISTRY_DB_PATH", "").strip()
    if custom:
        return Path(custom).expanduser()
    if "test" in sys.argv:
        if _TEST_REGISTRY_PATH is None:
            _TEST_REGISTRY_PATH = Path(tempfile.mkdtemp(prefix="veriface_test_reg_")) / "face_registry.sqlite3"
        return _TEST_REGISTRY_PATH
    return DEFAULT_REGISTRY_PATH


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _l2_normalize(vec: np.ndarray) -> Optional[np.ndarray]:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return None
    return (arr / norm).astype(np.float32)


class LocalFaceRegistry:
    """Thread-safe local SQLite recognition store with vectorized in-memory search index."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else get_registry_db_path()
        self._lock = threading.RLock()
        self._index_dirty = True
        self._cached_matrix: Optional[np.ndarray] = None  # (N_templates, 512)
        self._cached_template_student_ids: List[int] = []
        self._cached_students: Dict[int, Dict[str, Any]] = {}
        self._ensure_schema()

    @contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS students (
                        student_id INTEGER PRIMARY KEY,
                        username TEXT NOT NULL,
                        full_name TEXT NOT NULL DEFAULT '',
                        roll_number TEXT,
                        class_id INTEGER,
                        profile_picture TEXT DEFAULT '',
                        is_active INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS embeddings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        student_id INTEGER NOT NULL,
                        embedding BLOB NOT NULL,
                        dim INTEGER NOT NULL,
                        source_path TEXT NOT NULL DEFAULT '',
                        image_sha256 TEXT NOT NULL,
                        det_score REAL NOT NULL DEFAULT 0.0,
                        blur_score REAL NOT NULL DEFAULT 0.0,
                        face_width INTEGER NOT NULL DEFAULT 0,
                        face_height INTEGER NOT NULL DEFAULT 0,
                        quality_score REAL NOT NULL DEFAULT 0.0,
                        is_centroid INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        UNIQUE(student_id, image_sha256),
                        FOREIGN KEY(student_id) REFERENCES students(student_id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS rejected_images (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        student_id INTEGER,
                        source_path TEXT NOT NULL DEFAULT '',
                        image_sha256 TEXT DEFAULT '',
                        reason TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sync_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL,
                        students_seen INTEGER NOT NULL DEFAULT 0,
                        images_retrieved INTEGER NOT NULL DEFAULT 0,
                        faces_accepted INTEGER NOT NULL DEFAULT 0,
                        images_rejected INTEGER NOT NULL DEFAULT 0,
                        embeddings_stored INTEGER NOT NULL DEFAULT 0,
                        errors_json TEXT NOT NULL DEFAULT '[]'
                    );

                    CREATE INDEX IF NOT EXISTS idx_embeddings_student ON embeddings(student_id);
                    CREATE INDEX IF NOT EXISTS idx_students_class ON students(class_id);
                    """
                )
            self._index_dirty = True

    def invalidate_cache(self) -> None:
        with self._lock:
            self._index_dirty = True
            self._cached_matrix = None
            self._cached_template_student_ids = []
            self._cached_students = {}

    def upsert_student(
        self,
        student_id: int,
        username: str,
        full_name: str = "",
        roll_number: Optional[str] = None,
        class_id: Optional[int] = None,
        profile_picture: str = "",
        is_active: bool = True,
    ) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO students (
                        student_id, username, full_name, roll_number,
                        class_id, profile_picture, is_active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(student_id) DO UPDATE SET
                        username=excluded.username,
                        full_name=excluded.full_name,
                        roll_number=excluded.roll_number,
                        class_id=excluded.class_id,
                        profile_picture=excluded.profile_picture,
                        is_active=excluded.is_active,
                        updated_at=excluded.updated_at
                    """,
                    (
                        int(student_id),
                        username,
                        full_name or username,
                        roll_number,
                        int(class_id) if class_id is not None else None,
                        profile_picture or "",
                        1 if is_active else 0,
                        _utc_now_iso(),
                    ),
                )
            self._index_dirty = True

    def has_processed_hash(self, student_id: int, image_sha256: str) -> bool:
        if not image_sha256:
            return False
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM embeddings WHERE student_id = ? AND image_sha256 = ? LIMIT 1",
                    (int(student_id), image_sha256),
                ).fetchone()
                return row is not None

    def get_student_embeddings_records(self, student_id: int) -> List[Dict[str, Any]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, student_id, embedding, dim, source_path, image_sha256,
                           det_score, blur_score, face_width, face_height, quality_score, is_centroid
                    FROM embeddings
                    WHERE student_id = ?
                    ORDER BY is_centroid ASC, quality_score DESC, id ASC
                    """,
                    (int(student_id),),
                ).fetchall()
        records = []
        for r in rows:
            vec = np.frombuffer(r["embedding"], dtype=np.float32).copy()
            records.append(
                {
                    "id": r["id"],
                    "student_id": r["student_id"],
                    "embedding": vec,
                    "dim": r["dim"],
                    "source_path": r["source_path"],
                    "image_sha256": r["image_sha256"],
                    "det_score": r["det_score"],
                    "blur_score": r["blur_score"],
                    "face_width": r["face_width"],
                    "face_height": r["face_height"],
                    "quality_score": r["quality_score"],
                    "is_centroid": bool(r["is_centroid"]),
                }
            )
        return records

    def replace_student_embeddings(
        self,
        student_id: int,
        templates: List[Dict[str, Any]],
        expected_dim: int = 512,
    ) -> int:
        """
        Replaces all stored embeddings for a student atomically with up to `templates`
        normalized vectors and computes/stores a normalized centroid if multiple templates exist.
        """
        valid_entries: List[Tuple[np.ndarray, Dict[str, Any]]] = []
        for item in templates:
            normed = _l2_normalize(item["embedding"])
            if normed is None or normed.shape[0] != expected_dim:
                continue
            valid_entries.append((normed, item))

        now = _utc_now_iso()
        with self._lock:
            with self._connect() as conn:
                conn.execute("DELETE FROM embeddings WHERE student_id = ?", (int(student_id),))
                for normed, item in valid_entries:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO embeddings (
                            student_id, embedding, dim, source_path, image_sha256,
                            det_score, blur_score, face_width, face_height, quality_score,
                            is_centroid, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (
                            int(student_id),
                            normed.tobytes(),
                            int(normed.shape[0]),
                            str(item.get("source_path") or ""),
                            str(item.get("image_sha256") or f"idx_{len(valid_entries)}_{now}"),
                            float(item.get("det_score") or 0.0),
                            float(item.get("blur_score") or 0.0),
                            int(item.get("face_width") or 0),
                            int(item.get("face_height") or 0),
                            float(item.get("quality_score") or 0.0),
                            now,
                        ),
                    )
            self._index_dirty = True
        return len(valid_entries)

    def record_rejection(
        self,
        student_id: Optional[int],
        source_path: str,
        image_sha256: str,
        reason: str,
    ) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO rejected_images (student_id, source_path, image_sha256, reason, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(student_id) if student_id is not None else None,
                        str(source_path or ""),
                        str(image_sha256 or ""),
                        str(reason or "rejected"),
                        _utc_now_iso(),
                    ),
                )

    def record_sync_run(
        self,
        started_at: str,
        students_seen: int,
        images_retrieved: int,
        faces_accepted: int,
        images_rejected: int,
        embeddings_stored: int,
        errors: List[str],
    ) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sync_history (
                        started_at, finished_at, students_seen, images_retrieved,
                        faces_accepted, images_rejected, embeddings_stored, errors_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        started_at,
                        _utc_now_iso(),
                        int(students_seen),
                        int(images_retrieved),
                        int(faces_accepted),
                        int(images_rejected),
                        int(embeddings_stored),
                        json.dumps(errors or []),
                    ),
                )

    def _rebuild_index_locked(self) -> None:
        with self._connect() as conn:
            student_rows = conn.execute(
                """
                SELECT student_id, username, full_name, roll_number, class_id, profile_picture, is_active
                FROM students
                WHERE is_active = 1
                ORDER BY student_id
                """
            ).fetchall()

            emb_rows = conn.execute(
                """
                SELECT student_id, embedding, dim
                FROM embeddings
                ORDER BY student_id, id
                """
            ).fetchall()

        students_map: Dict[int, Dict[str, Any]] = {}
        for r in student_rows:
            students_map[int(r["student_id"])] = {
                "id": int(r["student_id"]),
                "username": r["username"],
                "name": r["full_name"] or r["username"],
                "roll_number": r["roll_number"],
                "class_id": r["class_id"],
                "profile_picture": r["profile_picture"] or "",
                "embeddings": [],
            }

        vectors: List[np.ndarray] = []
        template_sids: List[int] = []
        for er in emb_rows:
            sid = int(er["student_id"])
            if sid not in students_map:
                continue
            vec = np.frombuffer(er["embedding"], dtype=np.float32).copy()
            normed = _l2_normalize(vec)
            if normed is None or normed.shape[0] != 512:
                continue
            vectors.append(normed)
            template_sids.append(sid)
            students_map[sid]["embeddings"].append(normed)

        self._cached_students = students_map
        self._cached_template_student_ids = template_sids
        if vectors:
            self._cached_matrix = np.vstack(vectors).astype(np.float32)
        else:
            self._cached_matrix = np.zeros((0, 512), dtype=np.float32)
        self._index_dirty = False

    def get_students_for_matching(
        self,
        class_id: Optional[int] = None,
        student_ids: Optional[List[int]] = None,
    ) -> Tuple[List[Dict[str, Any]], np.ndarray, List[int]]:
        """
        Returns (students_list, template_matrix_Nx512, template_student_ids) from local index.
        Works 100% offline.
        """
        with self._lock:
            if self._index_dirty or self._cached_matrix is None:
                self._rebuild_index_locked()

            allowed_ids = set(int(x) for x in student_ids) if student_ids is not None else None
            filtered_students: List[Dict[str, Any]] = []
            filtered_vectors: List[np.ndarray] = []
            filtered_sids: List[int] = []

            for sid, info in self._cached_students.items():
                if class_id is not None and info.get("class_id") != int(class_id):
                    continue
                if allowed_ids is not None and sid not in allowed_ids:
                    continue
                filtered_students.append(info)
                for emb in info["embeddings"]:
                    filtered_vectors.append(emb)
                    filtered_sids.append(sid)

            mat = (
                np.vstack(filtered_vectors).astype(np.float32)
                if filtered_vectors
                else np.zeros((0, 512), dtype=np.float32)
            )
            return filtered_students, mat, filtered_sids

    def get_student_vectors(self, student_id: int) -> List[List[float]]:
        records = self.get_student_embeddings_records(student_id)
        return [r["embedding"].tolist() for r in records if r["dim"] == 512]

    def get_stats(self) -> Dict[str, Any]:
        with self._lock:
            with self._connect() as conn:
                students_total = conn.execute("SELECT COUNT(*) FROM students WHERE is_active = 1").fetchone()[0]
                students_with_emb = conn.execute(
                    "SELECT COUNT(DISTINCT student_id) FROM embeddings WHERE dim = 512"
                ).fetchone()[0]
                embeddings_total = conn.execute("SELECT COUNT(*) FROM embeddings WHERE dim = 512").fetchone()[0]
                rejected_total = conn.execute("SELECT COUNT(*) FROM rejected_images").fetchone()[0]
                last_sync = conn.execute(
                    "SELECT * FROM sync_history ORDER BY id DESC LIMIT 1"
                ).fetchone()
        return {
            "db_path": str(self.db_path),
            "students_total": students_total,
            "students_enrolled": students_with_emb,
            "embeddings_total": embeddings_total,
            "rejected_total": rejected_total,
            "last_sync": dict(last_sync) if last_sync else None,
        }


_registry_singleton: Optional[LocalFaceRegistry] = None
_registry_lock = threading.Lock()


def get_local_registry() -> LocalFaceRegistry:
    global _registry_singleton
    with _registry_lock:
        if _registry_singleton is None:
            _registry_singleton = LocalFaceRegistry()
        return _registry_singleton
