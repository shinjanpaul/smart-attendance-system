"""
Backend AI Face Recognition Engine for Smart Attendance System.

Uses InsightFace (`FaceAnalysis`) with the pretrained `buffalo_l` model:
- Detection: SCRFD (`det_10g.onnx`)
- Recognition: ArcFace ResNet-50 (`w600k_r50.onnx`, 512-D L2-normalized embeddings)

All detection, embedding extraction, and cosine-similarity matching run locally
using cached model weights in `~/.insightface/models/buffalo_l/` and the local
persistent recognition database (`core.face_registry.LocalFaceRegistry`).
"""

import io
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

# When True (e.g. Render 512MB free tier), the backend never loads ONNX/InsightFace/OpenCV into RAM
# and expects 512-D embeddings extracted in the user's browser.
CLIENT_SIDE_INFERENCE_ONLY = os.getenv("CLIENT_SIDE_INFERENCE_ONLY", "False").lower() in (
    "true",
    "1",
    "t",
    "yes",
)

if CLIENT_SIDE_INFERENCE_ONLY:
    cv2 = None
else:
    try:
        import cv2  # Optional on slim Render server when CLIENT_SIDE_INFERENCE_ONLY=True
    except ImportError:
        cv2 = None

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

if not CLIENT_SIDE_INFERENCE_ONLY:
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except Exception:
        pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configurable InsightFace & Matching Parameters (via environment variables)
# ---------------------------------------------------------------------------
FACE_MODEL_NAME = os.getenv("FACE_MODEL_NAME", "buffalo_l").strip() or "buffalo_l"
INSIGHTFACE_ROOT = os.path.expanduser(os.getenv("INSIGHTFACE_ROOT", "~/.insightface"))
REQUIRED_MODEL_FILES = ("det_10g.onnx", "w600k_r50.onnx")

FACE_EMBEDDING_DIM = 512
FACE_DET_SIZE = int(os.getenv("FACE_DET_SIZE", "640"))
FACE_DETECTION_THRESHOLD = float(os.getenv("FACE_DETECTION_THRESHOLD", "0.50"))
FACE_MIN_SIZE = int(os.getenv("FACE_MIN_SIZE", "40"))
FACE_MIN_BLUR_VARIANCE = float(os.getenv("FACE_MIN_BLUR_VARIANCE", "25.0"))
FACE_MIN_LUMINANCE = float(os.getenv("FACE_MIN_LUMINANCE", "18.0"))
FACE_MAX_LUMINANCE = float(os.getenv("FACE_MAX_LUMINANCE", "245.0"))

# Cosine similarity thresholds for InsightFace buffalo_l (range [-1, 1], higher = closer)
MATCH_THRESHOLD = float(os.getenv("FACE_MATCH_THRESHOLD", "0.42"))
MATCH_MARGIN = float(os.getenv("FACE_MATCH_MARGIN", "0.08"))
MAX_EMBEDDINGS_PER_STUDENT = int(os.getenv("FACE_MAX_EMBEDDINGS_PER_STUDENT", "10"))
DUPLICATE_SIMILARITY_THRESHOLD = float(os.getenv("FACE_DUPLICATE_SIMILARITY_THRESHOLD", "0.96"))

INSIGHTFACE_ALLOW_DOWNLOAD = os.getenv("INSIGHTFACE_ALLOW_DOWNLOAD", "True").lower() in (
    "true",
    "1",
    "t",
    "yes",
)

_app_lock = threading.RLock()
_face_app = None
_active_providers: List[str] = []


def get_model_dir() -> Path:
    return Path(INSIGHTFACE_ROOT) / "models" / FACE_MODEL_NAME


def verify_model_cache(allow_download: bool = INSIGHTFACE_ALLOW_DOWNLOAD) -> Dict[str, Any]:
    """
    Verifies whether the pretrained `buffalo_l` ONNX weights exist locally.
    Never triggers network download if the expected files are already cached.
    """
    model_dir = get_model_dir()
    found_files = sorted(p.name for p in model_dir.glob("*.onnx")) if model_dir.is_dir() else []
    missing = [req for req in REQUIRED_MODEL_FILES if not (model_dir / req).is_file()]
    cached = model_dir.is_dir() and len(missing) == 0
    if not cached and not allow_download:
        raise FileNotFoundError(
            f"InsightFace model '{FACE_MODEL_NAME}' is not cached in '{model_dir}'. "
            f"Missing: {missing}. Download the model once with internet access before running offline."
        )
    return {
        "model_name": FACE_MODEL_NAME,
        "model_dir": str(model_dir),
        "cached": cached,
        "onnx_files": found_files,
        "missing_required": missing,
    }


def select_execution_providers() -> List[str]:
    """
    Selects the best supported ONNX Runtime execution provider on this host,
    always including CPUExecutionProvider as fallback.
    """
    if CLIENT_SIDE_INFERENCE_ONLY:
        return ["BrowserWebGPU/WASM"]
    import onnxruntime as ort
    available = ort.get_available_providers()
    override = os.getenv("INSIGHTFACE_PROVIDERS", "").strip()
    if override:
        requested = [p.strip() for p in override.split(",") if p.strip()]
        selected = [p for p in requested if p in available]
        if "CPUExecutionProvider" not in selected and "CPUExecutionProvider" in available:
            selected.append("CPUExecutionProvider")
        if selected:
            return selected

    priority = [
        "CUDAExecutionProvider",
        "CoreMLExecutionProvider",
        "CPUExecutionProvider",
    ]
    selected = [p for p in priority if p in available]
    if not selected:
        selected = ["CPUExecutionProvider"]
    return selected


def get_face_analysis():
    """
    Returns the process-wide singleton InsightFace FaceAnalysis (`buffalo_l`) instance.
    Loads directly from `~/.insightface/models/buffalo_l/` once cached.
    Refuses to allocate ONNX sessions when CLIENT_SIDE_INFERENCE_ONLY=True.
    """
    global _face_app, _active_providers
    if CLIENT_SIDE_INFERENCE_ONLY:
        raise RuntimeError(
            "Server-side ONNX inference is disabled (CLIENT_SIDE_INFERENCE_ONLY=True). "
            "Extract 512-D buffalo_l embeddings in the browser."
        )
    with _app_lock:
        if _face_app is not None:
            return _face_app

        from insightface.app import FaceAnalysis

        cache_info = verify_model_cache(allow_download=INSIGHTFACE_ALLOW_DOWNLOAD)
        model_dir = Path(cache_info["model_dir"])
        providers = select_execution_providers()
        det_size = (FACE_DET_SIZE, FACE_DET_SIZE)

        # Pass direct local directory when already cached so InsightFace performs zero network checks.
        model_arg = str(model_dir) if cache_info["cached"] else FACE_MODEL_NAME
        init_kwargs: Dict[str, Any] = {
            "name": model_arg,
            "allowed_modules": ["detection", "recognition"],
            "providers": providers,
        }
        if not cache_info["cached"]:
            init_kwargs["root"] = INSIGHTFACE_ROOT

        try:
            app = FaceAnalysis(**init_kwargs)
            app.prepare(ctx_id=0, det_size=det_size, det_thresh=FACE_DETECTION_THRESHOLD)
            _active_providers = providers
        except Exception as exc:
            if providers != ["CPUExecutionProvider"]:
                logger.warning(
                    "InsightFace init failed with providers %s (%s); falling back to CPUExecutionProvider.",
                    providers,
                    exc,
                )
                fallback_kwargs = dict(init_kwargs, providers=["CPUExecutionProvider"])
                app = FaceAnalysis(**fallback_kwargs)
                app.prepare(ctx_id=-1, det_size=det_size, det_thresh=FACE_DETECTION_THRESHOLD)
                _active_providers = ["CPUExecutionProvider"]
            else:
                raise

        post_cache = verify_model_cache(allow_download=False)
        logger.info(
            "InsightFace '%s' initialized from '%s' using providers=%s (files=%s)",
            FACE_MODEL_NAME,
            post_cache["model_dir"],
            _active_providers,
            post_cache["onnx_files"],
        )
        _face_app = app
        return _face_app


def get_engine_diagnostics() -> Dict[str, Any]:
    """Returns non-sensitive engine configuration and status metadata."""
    if CLIENT_SIDE_INFERENCE_ONLY:
        avail_providers = ["onnxruntime-web (browser)"]
    else:
        try:
            import onnxruntime as ort
            avail_providers = ort.get_available_providers()
        except ImportError:
            avail_providers = []
    cache_info = (
        verify_model_cache(allow_download=False)
        if (not CLIENT_SIDE_INFERENCE_ONLY and get_model_dir().exists())
        else {
            "model_name": FACE_MODEL_NAME,
            "model_dir": str(get_model_dir()),
            "cached": False,
            "onnx_files": [],
            "missing_required": list(REQUIRED_MODEL_FILES),
        }
    )
    return {
        "engine": "insightface-browser" if CLIENT_SIDE_INFERENCE_ONLY else "insightface",
        "client_side_inference_only": CLIENT_SIDE_INFERENCE_ONLY,
        "model_name": FACE_MODEL_NAME,
        "embedding_dim": FACE_EMBEDDING_DIM,
        "model_cache": cache_info,
        "available_providers": avail_providers,
        "active_providers": list(_active_providers) if _active_providers else select_execution_providers(),
        "det_size": [FACE_DET_SIZE, FACE_DET_SIZE],
        "det_threshold": FACE_DETECTION_THRESHOLD,
        "min_face_size": FACE_MIN_SIZE,
        "min_blur_variance": FACE_MIN_BLUR_VARIANCE,
        "match_threshold": MATCH_THRESHOLD,
        "match_margin": MATCH_MARGIN,
        "max_embeddings_per_student": MAX_EMBEDDINGS_PER_STUDENT,
        "duplicate_similarity_threshold": DUPLICATE_SIMILARITY_THRESHOLD,
    }


def ensure_8bit_bgr(img: Any) -> Optional[np.ndarray]:
    """Ensures input is a C-contiguous uint8 3-channel BGR numpy array (H, W, 3)."""
    if img is None:
        return None
    if not isinstance(img, np.ndarray):
        img = np.array(img)
    if img.size == 0:
        return None

    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.ndim == 3 and img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    elif img.ndim == 3 and img.shape[2] == 1:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.ndim == 3 and img.shape[2] > 3:
        img = img[:, :, :3]

    if img.dtype != np.uint8:
        if img.dtype in (np.float32, np.float64):
            if float(img.max()) <= 1.0:
                img = (img * 255.0).clip(0, 255).astype(np.uint8)
            else:
                img = img.clip(0, 255).astype(np.uint8)
        else:
            img = img.astype(np.uint8)

    if not img.flags["C_CONTIGUOUS"]:
        img = np.ascontiguousarray(img, dtype=np.uint8)
    return img


# Backward-compatible alias name for external callers that pass BGR/image arrays
ensure_8bit_rgb = ensure_8bit_bgr


def decode_image_with_exif(photo_bytes: bytes, max_dim: int = 1280) -> Optional[np.ndarray]:
    """
    Decodes image bytes, applies EXIF orientation correction, and converts to
    C-contiguous 8-bit BGR numpy array suitable for InsightFace.
    """
    if not photo_bytes:
        return None

    try:
        pil_img = Image.open(io.BytesIO(photo_bytes))
        try:
            pil_img = ImageOps.exif_transpose(pil_img)
        except Exception as exc:
            logger.debug("EXIF transpose skipped: %s", exc)

        if pil_img.mode != "RGB":
            pil_img = pil_img.convert("RGB")

        w, h = pil_img.size
        if max_dim and max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            pil_img = pil_img.resize(
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                Image.Resampling.LANCZOS,
            )

        rgb = np.array(pil_img, dtype=np.uint8)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        return ensure_8bit_bgr(bgr)
    except Exception as exc:
        logger.debug("PIL decode fallback to OpenCV: %s", exc)
        try:
            nparr = np.frombuffer(photo_bytes, np.uint8)
            bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            if bgr is not None:
                h, w = bgr.shape[:2]
                if max_dim and max(w, h) > max_dim:
                    scale = max_dim / float(max(w, h))
                    bgr = cv2.resize(
                        bgr,
                        (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                        interpolation=cv2.INTER_AREA,
                    )
                return ensure_8bit_bgr(bgr)
        except Exception as exc2:
            logger.warning("Failed to decode image bytes: %s", exc2)
    return None


def l2_normalize(vec: Any) -> Optional[np.ndarray]:
    """L2-normalizes a 1-D embedding vector; returns None if empty or non-finite."""
    if vec is None:
        return None
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-8:
        return None
    return (arr / norm).astype(np.float32)


def assess_face_quality(
    img_bgr: np.ndarray,
    face_obj: Any,
    min_det_score: float = FACE_DETECTION_THRESHOLD,
    min_size: int = FACE_MIN_SIZE,
    min_blur_variance: float = FACE_MIN_BLUR_VARIANCE,
    strict_blur: bool = True,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Validates a detected InsightFace Face object using detection confidence,
    bounding-box dimensions, crop illumination, and normalized 112x112 sharpness.
    """
    h_img, w_img = img_bgr.shape[:2]
    x1, y1, x2, y2 = [int(round(float(v))) for v in face_obj.bbox[:4]]
    cx1 = max(0, min(w_img, x1))
    cy1 = max(0, min(h_img, y1))
    cx2 = max(cx1, min(w_img, x2))
    cy2 = max(cy1, min(h_img, y2))
    bw = cx2 - cx1
    bh = cy2 - cy1
    det_score = float(getattr(face_obj, "det_score", 0.0) or 0.0)

    metrics: Dict[str, Any] = {
        "bbox": (cx1, cy1, bw, bh),
        "det_score": round(det_score, 4),
        "face_width": bw,
        "face_height": bh,
        "blur_score": 0.0,
        "luminance": 0.0,
        "quality_score": 0.0,
    }

    if det_score < min_det_score:
        return False, f"low_detection_confidence ({det_score:.3f} < {min_det_score:.2f})", metrics

    if bw < min_size or bh < min_size:
        return False, f"face_too_small ({bw}x{bh} < {min_size}px)", metrics

    crop = img_bgr[cy1:cy2, cx1:cx2]
    if crop.size == 0:
        return False, "empty_face_crop", metrics

    gray_112 = cv2.cvtColor(
        cv2.resize(crop, (112, 112), interpolation=cv2.INTER_AREA),
        cv2.COLOR_BGR2GRAY,
    )
    blur_var = float(cv2.Laplacian(gray_112, cv2.CV_64F).var())
    luminance = float(np.mean(gray_112))
    metrics["blur_score"] = round(blur_var, 2)
    metrics["luminance"] = round(luminance, 2)

    if luminance < FACE_MIN_LUMINANCE:
        return False, f"too_dark (luminance={luminance:.1f})", metrics
    if luminance > FACE_MAX_LUMINANCE:
        return False, f"overexposed (luminance={luminance:.1f})", metrics
    if strict_blur and blur_var < min_blur_variance:
        return False, f"too_blurry (blur_var={blur_var:.1f} < {min_blur_variance:.1f})", metrics

    emb = getattr(face_obj, "normed_embedding", None)
    if emb is None:
        emb = getattr(face_obj, "embedding", None)
    normed = l2_normalize(emb)
    if normed is None or normed.shape[0] != FACE_EMBEDDING_DIM:
        return False, "invalid_embedding", metrics

    # Composite quality score used for ranking diverse templates during enrollment
    size_term = min(1.0, min(bw, bh) / 220.0)
    blur_term = min(1.0, blur_var / 300.0)
    quality_score = round(0.50 * det_score + 0.30 * size_term + 0.20 * blur_term, 4)
    metrics["quality_score"] = quality_score
    return True, "ok", metrics


def _detect_upright_rotation_from_kps(faces: List[Any]) -> Optional[int]:
    """
    Checks 5-point landmarks (`kps`: left_eye, right_eye, nose, left_mouth, right_mouth)
    to see if the dominant face in the frame is rotated ~90, ~180, or ~270 degrees.
    Returns an OpenCV cv2.ROTATE_* constant to make the frame upright, or None if already upright.
    """
    best_face = None
    best_area = -1.0
    for f in faces:
        kps = getattr(f, "kps", None)
        if kps is None or len(kps) < 5:
            continue
        x1, y1, x2, y2 = f.bbox[:4]
        area = float(max(0.0, x2 - x1) * max(0.0, y2 - y1))
        if area > best_area:
            best_area = area
            best_face = f

    if best_face is None:
        return None

    kps = best_face.kps
    eye_mid = (kps[0] + kps[1]) * 0.5
    mouth_mid = (kps[3] + kps[4]) * 0.5
    dx = float(mouth_mid[0] - eye_mid[0])
    dy = float(mouth_mid[1] - eye_mid[1])

    # Within +/-45 degrees of upright: mouth is below eyes (dy > 0 and dy >= |dx|)
    if dy > 0 and dy >= abs(dx):
        return None
    if dy < 0 and abs(dy) >= abs(dx):
        return cv2.ROTATE_180
    if dx < 0 and abs(dx) > abs(dy):
        return cv2.ROTATE_90_COUNTERCLOCKWISE
    if dx > 0 and abs(dx) > abs(dy):
        return cv2.ROTATE_90_CLOCKWISE
    return None


def analyze_faces(
    img_bgr: np.ndarray,
    fast_mode: bool = False,
    check_rotation: bool = True,
    strict_quality: bool = False,
) -> List[Dict[str, Any]]:
    """
    Runs InsightFace (`buffalo_l`) detection + embedding extraction on an image.
    Handles upright orientation, auto-corrects 90/180/270 rotated images via landmark
    geometry, and falls back across rotations if no upright faces are detected.
    """
    frame = ensure_8bit_bgr(img_bgr)
    if frame is None or frame.shape[0] < 20 or frame.shape[1] < 20:
        return []

    max_limit = 800 if fast_mode else 1280
    h, w = frame.shape[:2]
    if max(h, w) > max_limit:
        scale = max_limit / float(max(h, w))
        frame = cv2.resize(
            frame,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
        frame = ensure_8bit_bgr(frame)

    app = get_face_analysis()

    def _run_on_frame(target_bgr: np.ndarray, allow_kps_reorient: bool = False) -> List[Dict[str, Any]]:
        faces = app.get(target_bgr)
        if not faces:
            return []
        if allow_kps_reorient:
            rot_code = _detect_upright_rotation_from_kps(faces)
            if rot_code is not None:
                reoriented = ensure_8bit_bgr(cv2.rotate(target_bgr, rot_code))
                if reoriented is not None:
                    re_faces = _run_on_frame(reoriented, allow_kps_reorient=False)
                    if re_faces:
                        logger.info("Re-oriented rotated image (%s) for accurate embedding extraction.", rot_code)
                        return re_faces
        parsed: List[Dict[str, Any]] = []
        for f in faces:
            ok, reason, metrics = assess_face_quality(
                target_bgr,
                f,
                strict_blur=strict_quality,
            )
            if not ok:
                logger.debug("Filtered face detection: %s", reason)
                continue
            raw_emb = getattr(f, "normed_embedding", None)
            if raw_emb is None:
                raw_emb = getattr(f, "embedding", None)
            normed = l2_normalize(raw_emb)
            if normed is None or normed.shape[0] != FACE_EMBEDDING_DIM:
                continue
            parsed.append(
                {
                    "bbox": metrics["bbox"],
                    "embedding": normed.tolist(),
                    "det_score": metrics["det_score"],
                    "blur_score": metrics["blur_score"],
                    "luminance": metrics["luminance"],
                    "quality_score": metrics["quality_score"],
                    "face_width": metrics["face_width"],
                    "face_height": metrics["face_height"],
                }
            )
        return parsed

    results = _run_on_frame(frame, allow_kps_reorient=check_rotation)
    if results or not check_rotation:
        return results

    for rot in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_180):
        rotated = ensure_8bit_bgr(cv2.rotate(frame, rot))
        if rotated is None:
            continue
        rot_results = _run_on_frame(rotated, allow_kps_reorient=False)
        if rot_results:
            logger.info("InsightFace detected %d face(s) after rotation correction.", len(rot_results))
            return rot_results

    return []


def generate_image_encodings(img_bgr: np.ndarray, fast_mode: bool = False) -> List[Tuple[Tuple[int, int, int, int], List[float]]]:
    """
    Detects faces and extracts normalized 512-D InsightFace embeddings.
    Returns list of `((x, y, w, h), embedding_512_list)` tuples.
    """
    analyzed = analyze_faces(img_bgr, fast_mode=fast_mode, check_rotation=True, strict_quality=False)
    return [(item["bbox"], item["embedding"]) for item in analyzed]


def detect_all_faces(img_bgr: np.ndarray) -> List[Tuple[int, int, int, int]]:
    """
    Detects faces using InsightFace SCRFD (`det_10g.onnx`).
    Returns list of `(x, y, w, h)` integer bounding boxes.
    """
    frame = ensure_8bit_bgr(img_bgr)
    if frame is None or frame.shape[0] < 20 or frame.shape[1] < 20:
        return []
    app = get_face_analysis()
    faces = app.get(frame)
    bboxes: List[Tuple[int, int, int, int]] = []
    fh, fw = frame.shape[:2]
    for f in faces or []:
        if float(getattr(f, "det_score", 0.0) or 0.0) < FACE_DETECTION_THRESHOLD:
            continue
        x1, y1, x2, y2 = [int(round(float(v))) for v in f.bbox[:4]]
        left = max(0, x1)
        top = max(0, y1)
        right = min(fw, x2)
        bottom = min(fh, y2)
        bw = right - left
        bh = bottom - top
        if bw >= FACE_MIN_SIZE and bh >= FACE_MIN_SIZE:
            bboxes.append((left, top, bw, bh))
    return bboxes


def crop_and_preprocess_face(img_bgr: np.ndarray, bbox: Tuple[int, int, int, int]) -> Optional[np.ndarray]:
    """Crops face region with 25% outer padding so SCRFD landmarks stay cleanly inside the crop."""
    frame = ensure_8bit_bgr(img_bgr)
    if frame is None:
        return None
    img_h, img_w = frame.shape[:2]
    x, y, w, h = bbox
    pad_w = int(w * 0.25)
    pad_h = int(h * 0.25)
    left = max(0, min(img_w - 1, x - pad_w))
    top = max(0, min(img_h - 1, y - pad_h))
    right = max(left + 10, min(img_w, x + w + pad_w))
    bottom = max(top + 10, min(img_h, y + h + pad_h))
    crop = frame[top:bottom, left:right]
    if crop.size == 0 or crop.shape[0] < 10 or crop.shape[1] < 10:
        return None
    return ensure_8bit_bgr(crop)


def generate_embedding(face_bgr: np.ndarray) -> List[float]:
    """
    Extracts a normalized 512-D InsightFace embedding from a face crop or image.
    Pads tight crops if needed so SCRFD can locate facial landmarks reliably.
    """
    frame = ensure_8bit_bgr(face_bgr)
    if frame is None or frame.shape[0] < 20 or frame.shape[1] < 20:
        return []

    analyzed = analyze_faces(frame, fast_mode=True, check_rotation=False, strict_quality=False)
    if not analyzed:
        # Tight face crop may need outer border padding for SCRFD anchor detection
        h, w = frame.shape[:2]
        pad_y, pad_x = max(24, int(h * 0.35)), max(24, int(w * 0.35))
        padded = cv2.copyMakeBorder(frame, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_REFLECT_101)
        analyzed = analyze_faces(padded, fast_mode=True, check_rotation=False, strict_quality=False)

    if not analyzed:
        return []
    best = max(analyzed, key=lambda item: item["face_width"] * item["face_height"])
    return best["embedding"]


def _parse_embedding_bank(raw_emb: Any) -> List[np.ndarray]:
    """
    Parses stored embedding JSON/list into valid 512-D L2-normalized numpy vectors.
    Automatically rejects legacy 128-D dlib vectors or malformed arrays.
    """
    if not raw_emb:
        return []
    if isinstance(raw_emb, str):
        try:
            raw_emb = json.loads(raw_emb)
        except Exception:
            return []

    vectors: List[np.ndarray] = []
    if isinstance(raw_emb, list) and len(raw_emb) > 0:
        if isinstance(raw_emb[0], list):
            for item in raw_emb:
                vec = l2_normalize(item)
                if vec is not None and vec.shape[0] == FACE_EMBEDDING_DIM:
                    vectors.append(vec)
        elif isinstance(raw_emb[0], (int, float)):
            vec = l2_normalize(raw_emb)
            if vec is not None and vec.shape[0] == FACE_EMBEDDING_DIM:
                vectors.append(vec)
    elif isinstance(raw_emb, np.ndarray):
        if raw_emb.ndim == 2 and raw_emb.shape[1] == FACE_EMBEDDING_DIM:
            for row in raw_emb:
                vec = l2_normalize(row)
                if vec is not None:
                    vectors.append(vec)
        else:
            vec = l2_normalize(raw_emb)
            if vec is not None and vec.shape[0] == FACE_EMBEDDING_DIM:
                vectors.append(vec)
    return vectors


def cosine_similarity(emb1: Any, emb2: Any) -> float:
    """
    Computes cosine similarity in [-1.0, 1.0] between two 512-D embeddings.
    If emb2 is a multi-template bank, returns the maximum similarity across templates.
    Returns -1.0 if either input is empty or incompatible dimension (e.g. legacy 128-D).
    """
    q = l2_normalize(emb1 if not isinstance(emb1, str) else json.loads(emb1))
    if q is None or q.shape[0] != FACE_EMBEDDING_DIM:
        return -1.0
    bank = _parse_embedding_bank(emb2)
    if not bank:
        return -1.0
    mat = np.vstack(bank)
    sims = mat @ q
    return float(np.max(sims))


def cosine_distance(emb1: Any, emb2: Any) -> float:
    """Returns cosine distance (1 - cosine_similarity); 999.0 for invalid/incompatible vectors."""
    sim = cosine_similarity(emb1, emb2)
    if sim < -0.999 and not _parse_embedding_bank(emb2):
        return 999.0
    return round(float(1.0 - sim), 4)


def select_diverse_embeddings(
    candidates: List[Dict[str, Any]],
    max_count: int = MAX_EMBEDDINGS_PER_STUDENT,
    dup_threshold: float = DUPLICATE_SIMILARITY_THRESHOLD,
) -> List[Dict[str, Any]]:
    """
    Selects up to `max_count` high-quality, diverse face templates from candidate records.
    Filters out near-identical duplicates (`cosine_similarity >= dup_threshold`) while
    preserving pose/expression/lighting diversity via farthest-point + quality selection.
    """
    valid: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    for c in candidates:
        vec = l2_normalize(c.get("embedding"))
        if vec is None or vec.shape[0] != FACE_EMBEDDING_DIM:
            continue
        valid.append((vec, c))

    if not valid:
        return []

    # Sort highest quality first so anchor template is always the crispest face
    valid.sort(key=lambda pair: float(pair[1].get("quality_score", 0.0)), reverse=True)

    selected: List[Tuple[np.ndarray, Dict[str, Any]]] = []
    remaining: List[Tuple[np.ndarray, Dict[str, Any]]] = []

    for vec, meta in valid:
        is_dup = False
        for sel_vec, _ in selected:
            if float(np.dot(vec, sel_vec)) >= dup_threshold:
                is_dup = True
                break
        if not is_dup:
            remaining.append((vec, meta))
            if len(selected) == 0:
                selected.append((vec, meta))

    # Remove the initial anchor from remaining
    if remaining:
        remaining = remaining[1:]

    # Greedily pick diverse templates that balance novelty (low max similarity to selected) & quality
    while remaining and len(selected) < max_count:
        sel_mat = np.vstack([s[0] for s in selected])
        best_idx = 0
        best_score = -999.0
        for idx, (vec, meta) in enumerate(remaining):
            max_sim = float(np.max(sel_mat @ vec))
            if max_sim >= dup_threshold:
                continue
            diversity = 1.0 - max_sim
            q_score = float(meta.get("quality_score", 0.5))
            combined = 0.65 * diversity + 0.35 * q_score
            if combined > best_score:
                best_score = combined
                best_idx = idx

        chosen_vec, chosen_meta = remaining.pop(best_idx)
        max_sim_to_sel = float(np.max(sel_mat @ chosen_vec))
        if max_sim_to_sel < dup_threshold:
            selected.append((chosen_vec, chosen_meta))

    return [dict(meta, embedding=vec.tolist()) for vec, meta in selected]


def _build_student_records_for_matching(
    class_students: Optional[Sequence[Any]] = None,
    class_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Resolves student candidate records and their 512-D template banks.
    Uses `LocalFaceRegistry` by default for offline speed, and incorporates
    explicit 512-D embeddings on Django `CustomUser` objects when supplied.
    """
    from .face_registry import get_local_registry

    registry = get_local_registry()
    if class_students is None:
        reg_students, _, _ = registry.get_students_for_matching(class_id=class_id)
        return [
            {
                "obj": s,
                "id": s["id"],
                "username": s["username"],
                "name": s["name"],
                "roll_number": s.get("roll_number"),
                "profile_picture": s.get("profile_picture"),
                "vectors": s["embeddings"],
            }
            for s in reg_students
        ]

    student_ids = [int(s.id) for s in class_students if getattr(s, "id", None) is not None]
    reg_students, _, _ = registry.get_students_for_matching(student_ids=student_ids) if student_ids else ([], None, [])
    reg_by_id = {s["id"]: s for s in reg_students}

    records: List[Dict[str, Any]] = []
    for stu in class_students:
        vectors = _parse_embedding_bank(getattr(stu, "face_embedding", None))
        if not vectors and getattr(stu, "id", None) in reg_by_id:
            vectors = reg_by_id[stu.id]["embeddings"]
        st_name = f"{getattr(stu, 'first_name', '')} {getattr(stu, 'last_name', '')}".strip() or getattr(
            stu, "username", str(getattr(stu, "id", ""))
        )
        records.append(
            {
                "obj": stu,
                "id": stu.id,
                "username": stu.username,
                "name": st_name,
                "roll_number": getattr(stu, "roll_number", None),
                "profile_picture": getattr(stu, "profile_picture", None),
                "vectors": vectors,
            }
        )
    return records


def match_face_to_students_detailed(
    query_embedding: Any,
    class_students: Optional[Sequence[Any]] = None,
    class_id: Optional[int] = None,
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Matches a query 512-D face embedding against enrolled students using vectorized
    cosine similarity, acceptance threshold, and nearest-neighbour margin rejection.

    Returns dict with:
      status: 'MATCHED' | 'UNKNOWN' | 'AMBIGUOUS'
      matched_student: CustomUser or student dict when MATCHED, else None
      closest_student: top-1 candidate (even if rejected), or None
      similarity: float in [-1, 1]
      distance: cosine distance (1 - similarity), or 999.0 if no candidates
      confidence: float in [0, 1] (0.0 when not matched)
      margin: top1_similarity - top2_similarity (when >= 2 candidates)
      candidate_scores: sorted list of per-student diagnostics
    """
    eff_threshold = MATCH_THRESHOLD if threshold is None else float(threshold)
    eff_margin = MATCH_MARGIN if margin is None else float(margin)

    q = l2_normalize(query_embedding)
    if q is None or q.shape[0] != FACE_EMBEDDING_DIM:
        return {
            "status": "UNKNOWN",
            "matched_student": None,
            "closest_student": None,
            "similarity": -1.0,
            "distance": 999.0,
            "confidence": 0.0,
            "margin": 0.0,
            "candidate_scores": [],
        }

    records = _build_student_records_for_matching(class_students=class_students, class_id=class_id)
    all_vecs: List[np.ndarray] = []
    vec_owner_idx: List[int] = []
    for idx, rec in enumerate(records):
        for v in rec["vectors"]:
            all_vecs.append(v)
            vec_owner_idx.append(idx)

    best_sim_by_idx: Dict[int, float] = {}
    if all_vecs:
        mat = np.vstack(all_vecs).astype(np.float32)
        sims = mat @ q
        for pos, owner_idx in enumerate(vec_owner_idx):
            val = float(sims[pos])
            if owner_idx not in best_sim_by_idx or val > best_sim_by_idx[owner_idx]:
                best_sim_by_idx[owner_idx] = val

    candidate_scores: List[Dict[str, Any]] = []
    scored_records: List[Tuple[float, Dict[str, Any]]] = []
    for idx, rec in enumerate(records):
        if idx in best_sim_by_idx:
            sim = best_sim_by_idx[idx]
            dist = round(float(1.0 - sim), 4)
            candidate_scores.append(
                {
                    "student_id": rec["id"],
                    "username": rec["username"],
                    "name": rec["name"],
                    "similarity": round(sim, 4),
                    "distance": dist,
                    "has_embedding": True,
                }
            )
            scored_records.append((sim, rec))
        else:
            candidate_scores.append(
                {
                    "student_id": rec["id"],
                    "username": rec["username"],
                    "name": rec["name"],
                    "similarity": -1.0,
                    "distance": 999.0,
                    "has_embedding": False,
                }
            )

    candidate_scores.sort(key=lambda c: (-c["similarity"], c["distance"]))
    scored_records.sort(key=lambda pair: pair[0], reverse=True)

    if not scored_records:
        return {
            "status": "UNKNOWN",
            "matched_student": None,
            "closest_student": None,
            "similarity": -1.0,
            "distance": 999.0,
            "confidence": 0.0,
            "margin": 0.0,
            "candidate_scores": candidate_scores,
        }

    top1_sim, top1_rec = scored_records[0]
    top2_sim = scored_records[1][0] if len(scored_records) >= 2 else None
    actual_margin = float(top1_sim - top2_sim) if top2_sim is not None else 1.0
    top1_dist = round(float(1.0 - top1_sim), 4)

    if top1_sim < eff_threshold:
        status_label = "UNKNOWN"
        matched_obj = None
        confidence = 0.0
    elif top2_sim is not None and actual_margin < eff_margin:
        status_label = "AMBIGUOUS"
        matched_obj = None
        confidence = 0.0
    else:
        status_label = "MATCHED"
        matched_obj = top1_rec["obj"]
        confidence = round(float(max(0.0, min(1.0, top1_sim))), 4)

    return {
        "status": status_label,
        "matched_student": matched_obj,
        "closest_student": top1_rec["obj"],
        "similarity": round(float(top1_sim), 4),
        "distance": top1_dist,
        "confidence": confidence,
        "margin": round(actual_margin, 4),
        "candidate_scores": candidate_scores,
    }


def match_face_to_students(
    query_embedding: Any,
    class_students: Optional[Sequence[Any]] = None,
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
    class_id: Optional[int] = None,
) -> Tuple[Any, float, float, Any, List[Dict[str, Any]]]:
    """
    Backward-compatible wrapper returning:
    `(matched_student, distance, confidence, closest_student, candidate_scores)`.
    """
    res = match_face_to_students_detailed(
        query_embedding=query_embedding,
        class_students=class_students,
        class_id=class_id,
        threshold=threshold,
        margin=margin,
    )
    return (
        res["matched_student"],
        res["distance"],
        res["confidence"],
        res["closest_student"],
        res["candidate_scores"],
    )


def _extract_student_info(st: Any) -> Dict[str, Any]:
    if isinstance(st, dict):
        return {
            "id": st["id"],
            "username": st["username"],
            "name": st.get("name") or st["username"],
            "roll_number": st.get("roll_number"),
            "has_registered_face": bool(st.get("embeddings")),
            "profile_picture": st.get("profile_picture") or None,
        }

    name = f"{st.first_name} {st.last_name}".strip() or st.username
    pic_url = None
    try:
        if st.profile_picture and hasattr(st.profile_picture, "url"):
            pic_url = st.profile_picture.url
            if pic_url and not pic_url.startswith("/") and not pic_url.startswith("http"):
                pic_url = "/" + pic_url
    except Exception:
        pic_url = None
    has_512 = len(_parse_embedding_bank(getattr(st, "face_embedding", None))) > 0
    return {
        "id": st.id,
        "username": st.username,
        "name": name,
        "roll_number": st.roll_number,
        "has_registered_face": has_512,
        "profile_picture": pic_url,
    }


def process_classroom_embeddings(
    face_items: Sequence[Dict[str, Any]],
    total_photos_processed: int = 1,
    class_students: Optional[Sequence[Any]] = None,
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
    class_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Matches browser-extracted 512-D InsightFace (buffalo_l) embeddings against enrolled
    students using lightweight NumPy cosine similarity + margin rejection.
    Uses virtually zero RAM on the server (no ONNX model or image decoding).
    """
    present_student_ids = set()
    match_details: List[Dict[str, Any]] = []
    unmatched_faces_count = 0
    ambiguous_faces_count = 0

    roster_records = _build_student_records_for_matching(class_students=class_students, class_id=class_id)
    roster_objects = [r["obj"] for r in roster_records]

    valid_faces: List[Dict[str, Any]] = []
    for item in face_items or []:
        if not isinstance(item, dict):
            continue
        normed = l2_normalize(item.get("embedding"))
        if normed is None or normed.shape[0] != FACE_EMBEDDING_DIM:
            continue
        valid_faces.append(
            {
                "photo_index": int(item.get("photo_index") or 1),
                "embedding": normed.tolist(),
                "det_score": float(item.get("det_score") or 0.9),
            }
        )

    for face_info in valid_faces:
        embedding = face_info["embedding"]
        res = match_face_to_students_detailed(
            embedding,
            class_students=class_students,
            class_id=class_id,
            threshold=threshold,
            margin=margin,
        )

        matched_student = res["matched_student"]
        closest_st = res["closest_student"]

        if res["status"] == "MATCHED" and matched_student is not None:
            st_id = matched_student["id"] if isinstance(matched_student, dict) else matched_student.id
            st_name = (
                matched_student.get("name") or matched_student.get("username")
                if isinstance(matched_student, dict)
                else (f"{matched_student.first_name} {matched_student.last_name}".strip() or matched_student.username)
            )
            st_roll = matched_student.get("roll_number") if isinstance(matched_student, dict) else matched_student.roll_number
            present_student_ids.add(st_id)
            match_details.append(
                {
                    "photo_index": face_info["photo_index"],
                    "status": "MATCHED",
                    "student_id": st_id,
                    "student_name": st_name,
                    "roll_number": st_roll,
                    "similarity": res["similarity"],
                    "distance": res["distance"],
                    "confidence": res["confidence"],
                    "margin": res["margin"],
                    "det_score": face_info["det_score"],
                    "candidate_scores": res["candidate_scores"],
                    "embedding": embedding,
                }
            )
        else:
            unmatched_faces_count += 1
            if res["status"] == "AMBIGUOUS":
                ambiguous_faces_count += 1
            if closest_st is not None:
                closest_name = (
                    closest_st.get("name") or closest_st.get("username")
                    if isinstance(closest_st, dict)
                    else (f"{closest_st.first_name} {closest_st.last_name}".strip() or closest_st.username)
                )
                closest_id = closest_st["id"] if isinstance(closest_st, dict) else closest_st.id
            else:
                closest_name = "None"
                closest_id = None

            match_details.append(
                {
                    "photo_index": face_info["photo_index"],
                    "status": res["status"],
                    "student_id": None,
                    "student_name": "Ambiguous Face" if res["status"] == "AMBIGUOUS" else "Unknown Face",
                    "roll_number": None,
                    "similarity": res["similarity"],
                    "distance": res["distance"],
                    "closest_candidate": closest_name,
                    "closest_candidate_id": closest_id,
                    "confidence": 0.0,
                    "margin": res["margin"],
                    "det_score": face_info["det_score"],
                    "candidate_scores": res["candidate_scores"],
                    "embedding": embedding,
                }
            )

    present_students = []
    absent_students = []
    for st in roster_objects:
        st_info = _extract_student_info(st)
        if st_info["id"] in present_student_ids:
            present_students.append(st_info)
        else:
            absent_students.append(st_info)

    return {
        "total_photos_processed": int(total_photos_processed),
        "total_faces_detected": len(valid_faces),
        "unmatched_faces_count": unmatched_faces_count,
        "ambiguous_faces_count": ambiguous_faces_count,
        "present_count": len(present_students),
        "absent_count": len(absent_students),
        "present_students": present_students,
        "absent_students": absent_students,
        "match_details": match_details,
    }


def process_classroom_photos(
    photo_bytes_list: List[bytes],
    class_students: Optional[Sequence[Any]] = None,
    threshold: Optional[float] = None,
    margin: Optional[float] = None,
    class_id: Optional[int] = None,
    progress_callback: Optional[Callable[[int, int, int], None]] = None,
) -> Dict[str, Any]:
    """
    Processes multiple classroom photos using InsightFace (`buffalo_l`):
    1. Decodes each photo with EXIF orientation correction.
    2. Detects faces and extracts L2-normalized 512-D embeddings.
    3. Matches against class-scoped students using cosine similarity + margin test.
    4. Explicitly labels UNKNOWN and AMBIGUOUS detections.
    5. Deduplicates present students and returns draft attendance results.
    """
    present_student_ids = set()
    match_details: List[Dict[str, Any]] = []
    total_faces_detected = 0
    unmatched_faces_count = 0
    ambiguous_faces_count = 0

    roster_records = _build_student_records_for_matching(class_students=class_students, class_id=class_id)
    roster_objects = [r["obj"] for r in roster_records]

    for idx, photo_bytes in enumerate(photo_bytes_list):
        img = decode_image_with_exif(photo_bytes)
        if img is None:
            if progress_callback:
                try:
                    progress_callback(idx + 1, len(photo_bytes_list), 0)
                except Exception:
                    pass
            continue

        analyzed_faces = analyze_faces(img, fast_mode=False, check_rotation=True, strict_quality=False)
        total_faces_detected += len(analyzed_faces)

        if progress_callback:
            try:
                progress_callback(idx + 1, len(photo_bytes_list), len(analyzed_faces))
            except Exception:
                pass

        for face_info in analyzed_faces:
            embedding = face_info["embedding"]
            res = match_face_to_students_detailed(
                embedding,
                class_students=class_students,
                class_id=class_id,
                threshold=threshold,
                margin=margin,
            )

            matched_student = res["matched_student"]
            closest_st = res["closest_student"]

            if res["status"] == "MATCHED" and matched_student is not None:
                st_id = matched_student["id"] if isinstance(matched_student, dict) else matched_student.id
                st_name = (
                    matched_student.get("name") or matched_student.get("username")
                    if isinstance(matched_student, dict)
                    else (f"{matched_student.first_name} {matched_student.last_name}".strip() or matched_student.username)
                )
                st_roll = matched_student.get("roll_number") if isinstance(matched_student, dict) else matched_student.roll_number
                present_student_ids.add(st_id)
                match_details.append(
                    {
                        "photo_index": idx + 1,
                        "status": "MATCHED",
                        "student_id": st_id,
                        "student_name": st_name,
                        "roll_number": st_roll,
                        "similarity": res["similarity"],
                        "distance": res["distance"],
                        "confidence": res["confidence"],
                        "margin": res["margin"],
                        "det_score": face_info["det_score"],
                        "candidate_scores": res["candidate_scores"],
                        "embedding": embedding,
                    }
                )
            else:
                unmatched_faces_count += 1
                if res["status"] == "AMBIGUOUS":
                    ambiguous_faces_count += 1
                if closest_st is not None:
                    closest_name = (
                        closest_st.get("name") or closest_st.get("username")
                        if isinstance(closest_st, dict)
                        else (f"{closest_st.first_name} {closest_st.last_name}".strip() or closest_st.username)
                    )
                    closest_id = closest_st["id"] if isinstance(closest_st, dict) else closest_st.id
                else:
                    closest_name = "None"
                    closest_id = None

                match_details.append(
                    {
                        "photo_index": idx + 1,
                        "status": res["status"],
                        "student_id": None,
                        "student_name": "Ambiguous Face" if res["status"] == "AMBIGUOUS" else "Unknown Face",
                        "roll_number": None,
                        "similarity": res["similarity"],
                        "distance": res["distance"],
                        "closest_candidate": closest_name,
                        "closest_candidate_id": closest_id,
                        "confidence": 0.0,
                        "margin": res["margin"],
                        "det_score": face_info["det_score"],
                        "candidate_scores": res["candidate_scores"],
                        "embedding": embedding,
                    }
                )

    present_students = []
    absent_students = []
    for st in roster_objects:
        st_info = _extract_student_info(st)
        if st_info["id"] in present_student_ids:
            present_students.append(st_info)
        else:
            absent_students.append(st_info)

    return {
        "total_photos_processed": len(photo_bytes_list),
        "total_faces_detected": total_faces_detected,
        "unmatched_faces_count": unmatched_faces_count,
        "ambiguous_faces_count": ambiguous_faces_count,
        "present_count": len(present_students),
        "absent_count": len(absent_students),
        "present_students": present_students,
        "absent_students": absent_students,
        "match_details": match_details,
    }
