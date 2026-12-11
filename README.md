# VeriFace AI — Smart Attendance System (InsightFace `buffalo_l`)

An automated classroom attendance, biometric kiosk, and assignment management system powered by **Django 5 / DRF / Channels**, **InsightFace (`buffalo_l`)**, **Supabase (PostgreSQL + Private Storage)**, **React + TypeScript**, and **Flutter**.

---

## 1. Face Recognition Architecture

The face recognition pipeline uses **InsightFace (`FaceAnalysis`)** with the pretrained **`buffalo_l`** model:

- **Face Detection:** SCRFD (`det_10g.onnx`) with configurable detection confidence (`FACE_DETECTION_THRESHOLD`) and minimum bounding-box size (`FACE_MIN_SIZE`).
- **Face Recognition:** ArcFace ResNet-50 (`w600k_r50.onnx`) producing **512-D L2-normalized embeddings**.
- **Orientation & Quality Controls:** EXIF orientation correction (`ImageOps.exif_transpose`), landmark-based rotation normalization (90° / 180° / 270°), illumination bounds, and normalized `112x112` Laplacian blur filtering (`FACE_MIN_BLUR_VARIANCE`).
- **Multi-Template Enrollment:** Up to `10` diverse, high-quality embeddings per student (`FACE_MAX_EMBEDDINGS_PER_STUDENT`), deduplicating near-identical angles (`FACE_DUPLICATE_SIMILARITY_THRESHOLD`).
- **Cosine Similarity & Ambiguity Rejection:** Vectorized cosine similarity matching against each student's enrolled templates with acceptance threshold (`FACE_MATCH_THRESHOLD`) and top-1 vs top-2 margin check (`FACE_MATCH_MARGIN`), returning explicit `UNKNOWN` or `AMBIGUOUS` states instead of forced matches.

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
