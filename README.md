# VeriFace AI — Smart Attendance System (InsightFace `buffalo_l`)

An automated classroom attendance, biometric kiosk, and assignment management system powered by **Django 5 / DRF / Channels**, **InsightFace (`buffalo_l`) running in-browser via ONNX Runtime Web**, **Supabase (PostgreSQL + Storage)**, **React + TypeScript**, and **Flutter**.

---

## 1. Face Recognition Architecture (Zero Render Model RAM)

To stay comfortably inside Render's **512 MB free-tier RAM limit**, the full **InsightFace (`buffalo_l`)** pipeline (`det_10g.onnx` SCRFD detector + `w600k_r50.onnx` ArcFace ResNet-50) runs **directly inside the user's browser** using `onnxruntime-web`:

- **Pre-Load Browser Model Gate:** Before the portal UI opens, the browser checks IndexedDB (`veriface_insightface_cache_v1`). On the first visit, it downloads `det_10g.onnx` (16.9 MB) and `w600k_r50.onnx` (166 MB) from the public Supabase Storage bucket `insightface-models` with SHA-256 verification and caches them permanently in IndexedDB. Subsequent visits load from IndexedDB with zero network downloads.
- **In-Browser Detection & 512-D Extraction:** SCRFD (`det_10g.onnx`) + 5-point SimilarityTransform alignment (`112x112`) + ArcFace (`w600k_r50.onnx`) produce **512-D L2-normalized embeddings** locally in WebAssembly (`>0.9996` cosine parity with Python `insightface`).
- **Lightweight Render Backend (`CLIENT_SIDE_INFERENCE_ONLY=True`):** The Render backend receives only small JSON arrays of 512-D floats (no image decoding or ONNX models in server RAM) and runs fast vectorized NumPy cosine similarity + margin validation (`FACE_MATCH_THRESHOLD=0.42`, `FACE_MATCH_MARGIN=0.08`), returning explicit `MATCHED`, `UNKNOWN`, or `AMBIGUOUS` states.
- **Optional Local ML Tooling:** `backend/requirements-local-ml.txt` provides Python `insightface` + `onnxruntime` for local CLI batch enrollment (`manage.py sync_face_enrollments`) and offline evaluation.

### Storage Separation
1. **Pretrained Model Cache:** `~/.insightface/models/buffalo_l/` (`det_10g.onnx`, `w600k_r50.onnx`, etc.)
2. **Local Persistent Recognition DB:** `backend/data/face_registry.sqlite3` (managed by `core.face_registry.LocalFaceRegistry`)
3. **Cloud Source of Truth:** Supabase PostgreSQL (`core_customuser`) + Private Storage Bucket (`student-profiles`)

---

## 2. Installation

### Backend Setup

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Configure `backend/.env` (see `backend/.env.example` for all supported variables):

```env
USE_SQLITE=False
DATABASE_URL=postgresql://...
SUPABASE_URL=https://<project>.supabase.co
SUPABASE_SERVICE_ROLE_KEY=<service-role-key>
SUPABASE_STORAGE_BUCKET=student-profiles
USE_SUPABASE_STORAGE=True
DJANGO_SECRET_KEY=<secret-key>

FACE_MODEL_NAME=buffalo_l
INSIGHTFACE_ROOT=~/.insightface
INSIGHTFACE_ALLOW_DOWNLOAD=True
FACE_DET_SIZE=640
FACE_DETECTION_THRESHOLD=0.50
FACE_MIN_SIZE=40
FACE_MIN_BLUR_VARIANCE=25.0
FACE_MATCH_THRESHOLD=0.42
FACE_MATCH_MARGIN=0.08
FACE_MAX_EMBEDDINGS_PER_STUDENT=10
FACE_DUPLICATE_SIMILARITY_THRESHOLD=0.96
```

> **Security:** Never commit `backend/.env` or expose `SUPABASE_SERVICE_ROLE_KEY` in frontend/mobile clients.

---

## 3. Initial Model Download & Caching (`buffalo_l`)

Run once with internet access to download and verify `~/.insightface/models/buffalo_l/`:

```bash
cd backend
.venv/bin/python -c "from core.ai_engine import get_face_analysis, verify_model_cache; get_face_analysis(); print(verify_model_cache(allow_download=False))"
```

Expected required files in `~/.insightface/models/buffalo_l/`:
- `det_10g.onnx`
- `w600k_r50.onnx`

Once cached, the application loads directly from the local directory without downloading on startup.

---

## 4. Supabase Enrollment Sync & Local Database Generation

Fetch enrolled student records from Supabase PostgreSQL and their private images from the `student-profiles` bucket to build `backend/data/face_registry.sqlite3` and update 512-D embeddings:

```bash
cd backend
.venv/bin/python manage.py sync_face_enrollments
```

Options:
- `--force`: Re-process all Supabase images, ignoring SHA-256 deduplication cache.
- `--class-id <id>`: Sync only students in a specific `StudentClass`.
- `--no-db-write`: Update `backend/data/face_registry.sqlite3` only without writing back to `CustomUser.face_embedding`.

You can also refresh enrollments via the authenticated Faculty/Admin API:

```http
POST /api/users/sync-enrollments/
```

Check local engine & registry status:

```http
GET /api/users/registry-status/
```

---

## 5. Running Offline (After Setup)

Once `~/.insightface/models/buffalo_l/` is cached and `backend/data/face_registry.sqlite3` has been generated:

1. Set `INSIGHTFACE_ALLOW_DOWNLOAD=False` in `backend/.env` to strictly enforce offline model loading.
2. Start the ASGI server:

```bash
cd backend
.venv/bin/daphne -b 0.0.0.0 -p 8000 smart_attendance.asgi:application
```

All face detection, 512-D embedding extraction, and student matching run locally on-device using ONNX Runtime (preferring `CUDAExecutionProvider` or `CoreMLExecutionProvider` with automatic `CPUExecutionProvider` fallback) without making external AI API calls or querying Supabase per recognition request.

---

## 6. Testing

Run the Django test suite (uses an isolated in-memory database and temporary face registry):

```bash
cd backend
USE_SQLITE=True .venv/bin/python manage.py test core --verbosity=2
```
