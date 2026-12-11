"""
Backend AI Face Recognition Engine for Smart Attendance System
Uses dlib-based face_recognition library (128-D ResNet Vector) for Face Identification.
Reference project: C:/Users/shinj/face_recognition
"""

import os
import threading
import cv2
import numpy as np
import face_recognition

YUNET_MODEL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "ai_models",
    "face_detection_yunet_2023mar.onnx",
)
YUNET_SCORE_THRESHOLD = float(os.getenv("YUNET_SCORE_THRESHOLD", "0.55"))
YUNET_NMS_THRESHOLD = float(os.getenv("YUNET_NMS_THRESHOLD", "0.3"))
YUNET_TOP_K = int(os.getenv("YUNET_TOP_K", "5000"))

_yunet_thread_local = threading.local()


def _get_yunet_detector(width, height):
    """Returns a thread-local ShiqiYu/libfacedetection YuNet ONNX detector configured for (width, height)."""
    if not os.path.exists(YUNET_MODEL_PATH):
        raise FileNotFoundError(f"YuNet model missing at {YUNET_MODEL_PATH}")
    det = getattr(_yunet_thread_local, "detector", None)
    if det is None:
        det = cv2.FaceDetectorYN.create(
            YUNET_MODEL_PATH,
            "",
            (int(width), int(height)),
            YUNET_SCORE_THRESHOLD,
            YUNET_NMS_THRESHOLD,
            YUNET_TOP_K,
        )
        _yunet_thread_local.detector = det
    else:
        det.setInputSize((int(width), int(height)))
    return det


def detect_yunet_locations(img_rgb):
    """
    Runs ShiqiYu/libfacedetection (YuNet ONNX via cv2.FaceDetectorYN) with zero fallback.
    Returns (locations_trbl, bboxes_xywh) clamped cleanly inside image bounds.
    """
    frame = ensure_8bit_rgb(img_rgb)
    if frame is None or frame.size == 0:
        return [], []
    fh, fw = frame.shape[:2]
    if fh < 20 or fw < 20:
        return [], []

    bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
    det = _get_yunet_detector(fw, fh)
    _, faces = det.detect(bgr)
    if faces is None or len(faces) == 0:
        return [], []

    locations = []
    bboxes = []
    for f in faces:
        x, y, w, h = [int(round(v)) for v in f[:4]]
        if w < 12 or h < 12:
            continue
        left = max(0, x)
        top = max(0, y)
        right = min(fw, x + w)
        bottom = min(fh, y + h)
        if right - left < 12 or bottom - top < 12:
            continue
        locations.append((top, right, bottom, left))
        bboxes.append((left, top, right - left, bottom - top))
    return locations, bboxes

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

# Configurable matching threshold (standard safe dlib distance threshold: 0.60 - 0.65)
MATCH_THRESHOLD = float(os.getenv("FACE_MATCH_THRESHOLD", "0.65"))


import io
from PIL import Image, ImageOps

def ensure_8bit_rgb(img):
    """
    Guarantees that the input is a C-contiguous 8-bit unsigned integer RGB image
    with exactly 3 channels (H, W, 3), strictly satisfying dlib's is_image_type() check.
    Prevents dlib 'Unsupported image type, must be 8bit gray or RGB image.' errors.
    """
    if img is None:
        return None

    if not isinstance(img, np.ndarray):
        img = np.array(img)

    # If 4 channels (RGBA / BGRA), convert to 3 channels RGB
    if img.ndim == 3 and img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_RGBA2RGB)
    elif img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2RGB)
    elif img.ndim == 3 and img.shape[2] == 1:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2RGB)
    elif img.ndim == 3 and img.shape[2] > 3:
        img = img[:, :, :3]

    # Ensure dtype is uint8 (8-bit unsigned integer)
    if img.dtype != np.uint8:
        if img.dtype in (np.float32, np.float64):
            if img.max() <= 1.0:
                img = (img * 255.0).clip(0, 255).astype(np.uint8)
            else:
                img = img.clip(0, 255).astype(np.uint8)
        else:
            img = img.astype(np.uint8)

    # Strictly ensure C-contiguous memory layout
    if not img.flags['C_CONTIGUOUS']:
        img = np.ascontiguousarray(img, dtype=np.uint8)

    return img


def decode_image_with_exif(photo_bytes, max_dim=800):
    """
    Decodes image bytes, auto-corrects mobile phone EXIF camera orientation,
    and scales safely to max_dim=800 (prevents memory exhaustion while preserving facial landmarks).
    Returns guaranteed 8-bit RGB C-contiguous numpy array with shape (H, W, 3).
    """
    if not photo_bytes:
        return None

    try:
        pil_img = Image.open(io.BytesIO(photo_bytes))
        try:
            pil_img = ImageOps.exif_transpose(pil_img)
        except Exception as e_rot:
            print(f"[FACE-ERR] rotation extraction error: {repr(e_rot)}")

        if pil_img.mode != 'RGB':
            pil_img = pil_img.convert('RGB')

        w, h = pil_img.size
        if max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_w = max(1, int(w * scale))
            new_h = max(1, int(h * scale))
            pil_img = pil_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

        arr = np.array(pil_img, dtype=np.uint8)
        return ensure_8bit_rgb(arr)

    except Exception as e:
        print(f"[AI] PIL decode fallback: {e}")
        try:
            nparr = np.frombuffer(photo_bytes, np.uint8)
            bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
            if bgr is not None:
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                return ensure_8bit_rgb(rgb)
        except Exception as e2:
            print(f"[AI] OpenCV fallback error: {e2}")

    return None


def _enhance_low_light_rgb(frame):
    """
    Boosts visibility in dim / night-time camera frames using adaptive gamma
    lift and LAB-space CLAHE without distorting well-lit photos.
    """
    frame = ensure_8bit_rgb(frame)
    if frame is None or frame.size == 0:
        return frame
    try:
        lab = cv2.cvtColor(frame, cv2.COLOR_RGB2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        mean_l = float(np.mean(l_ch))
        if mean_l < 115.0:
            gamma = max(0.38, min(0.85, mean_l / 128.0))
            lut = np.array([((i / 255.0) ** gamma) * 255.0 for i in range(256)], dtype=np.uint8)
            l_ch = cv2.LUT(l_ch, lut)
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        l_ch = clahe.apply(l_ch)
        enhanced = cv2.cvtColor(cv2.merge((l_ch, a_ch, b_ch)), cv2.COLOR_LAB2RGB)
        return ensure_8bit_rgb(enhanced)
    except Exception:
        return frame


def generate_image_encodings(img_rgb, fast_mode=False):
    """
    ShiqiYu/libfacedetection (YuNet ONNX) Face Detection + dlib 128-D ResNet Embedding Extraction.
    Strictly uses YuNet (cv2.FaceDetectorYN) with no dlib HOG or Haar Cascade fallbacks.
    Returns list of (bbox_tuple, 128D_list) tuples.
    """
    img_rgb = ensure_8bit_rgb(img_rgb)
    if img_rgb is None or img_rgb.size == 0 or img_rgb.shape[0] < 20 or img_rgb.shape[1] < 20:
        return []

    h, w = img_rgb.shape[:2]
    max_limit = 640 if fast_mode else 900
    target_dim = 640.0 if fast_mode else 800.0
    if max(h, w) > max_limit:
        scale = target_dim / float(max(h, w))
        img_rgb = cv2.resize(img_rgb, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
        img_rgb = ensure_8bit_rgb(img_rgb)

    def _extract_from_frame(frame):
        locations, _ = detect_yunet_locations(frame)
        if not locations:
            return []

        enc_src = _enhance_low_light_rgb(frame) if float(np.mean(frame)) < 95.0 else frame
        results = []
        for loc in locations:
            top, right, bottom, left = loc
            bbox = (int(left), int(top), int(right - left), int(bottom - top))
            enc = None
            try:
                encs = face_recognition.face_encodings(enc_src, known_face_locations=[loc])
                if len(encs) == 0 and enc_src is frame:
                    encs = face_recognition.face_encodings(_enhance_low_light_rgb(frame), known_face_locations=[loc])
                if len(encs) > 0:
                    enc = encs[0].astype(np.float32).tolist()
            except Exception as e_enc:
                import traceback
                print(f"[FACE-ERR] face_encodings standard failed: {repr(e_enc)}")
                traceback.print_exc()
                try:
                    encs = face_recognition.face_encodings(enc_src, known_face_locations=[loc], model="small")
                    if len(encs) > 0:
                        enc = encs[0].astype(np.float32).tolist()
                except Exception as e_enc2:
                    print(f"[FACE-ERR] face_encodings small failed: {repr(e_enc2)}")

            if not enc:
                try:
                    crop = crop_and_preprocess_face(enc_src, bbox)
                    if crop is not None:
                        enc = generate_embedding(crop)
                except Exception as e_crop:
                    import traceback
                    print(f"[FACE-ERR] crop embedding fallback failed: {repr(e_crop)}")
                    traceback.print_exc()

            if enc and len(enc) == 128:
                results.append((bbox, enc))

        return results

    # 1. Try upright orientation with ShiqiYu/libfacedetection YuNet
    results = _extract_from_frame(img_rgb)
    if len(results) > 0:
        return results

    # 2. Check rotated orientations with YuNet only (in case mobile EXIF orientation was stripped)
    for rot in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_180):
        try:
            rotated = cv2.rotate(img_rgb, rot)
            rotated = ensure_8bit_rgb(rotated)
            rot_results = _extract_from_frame(rotated)
            if len(rot_results) > 0:
                print(f"[AI] YuNet detected {len(rot_results)} face(s) after rotation correction!")
                return rot_results
        except Exception as e_rot:
            print(f"[FACE-ERR] rotation extraction error: {repr(e_rot)}")

    return []


def detect_all_faces(img_rgb):
    """
    Face Detector strictly using ShiqiYu/libfacedetection (YuNet ONNX via cv2.FaceDetectorYN)
    with no dlib HOG or Haar Cascade fallbacks.
    Returns list of (x, y, w, h) bounding box tuples.
    """
    img_rgb = ensure_8bit_rgb(img_rgb)
    if img_rgb is None or img_rgb.size == 0 or img_rgb.shape[0] < 20 or img_rgb.shape[1] < 20:
        return []

    try:
        _, bboxes = detect_yunet_locations(img_rgb)
        return bboxes
    except Exception as e:
        print(f"[AI] detect_all_faces YuNet error: {e}")
        return []


def crop_and_preprocess_face(img_rgb, bbox):
    """
    Crops face region with 15% outer padding expansion, ensuring bounds and C-contiguous layout.
    """
    img_rgb = ensure_8bit_rgb(img_rgb)
    if img_rgb is None or img_rgb.size == 0:
        return None

    img_h, img_w = img_rgb.shape[:2]
    x, y, w, h = bbox

    pad_w = int(w * 0.15)
    pad_h = int(h * 0.15)

    left = max(0, min(img_w - 1, x - pad_w))
    top = max(0, min(img_h - 1, y - pad_h))
    right = max(left + 10, min(img_w, x + w + pad_w))
    bottom = max(top + 10, min(img_h, y + h + pad_h))

    crop = img_rgb[top:bottom, left:right]
    if crop.size == 0 or crop.shape[0] < 10 or crop.shape[1] < 10:
        return None

    return ensure_8bit_rgb(crop)


def generate_embedding(face_rgb):
    """
    Runs dlib face_recognition 128-D model inference on face image.
    Returns 128-D numpy float array as python list.
    """
    if face_rgb is None:
        return []
    face_rgb = ensure_8bit_rgb(face_rgb)
    if face_rgb is None or face_rgb.shape[0] < 20 or face_rgb.shape[1] < 20:
        return []

    try:
        # Upscale smaller face crops to at least 160x160 for dlib 68-point landmark reliability
        h, w = face_rgb.shape[:2]
        if h < 160 or w < 160:
            scale = max(160.0 / float(h), 160.0 / float(w))
            face_rgb = cv2.resize(face_rgb, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
            face_rgb = ensure_8bit_rgb(face_rgb)

        locs, _ = detect_yunet_locations(face_rgb)
        known_locs = locs if locs else [(0, face_rgb.shape[1], face_rgb.shape[0], 0)]
        try:
            encodings = face_recognition.face_encodings(face_rgb, known_face_locations=known_locs)
        except Exception as e_enc1:
            print(f"[FACE-ERR] face_encodings failed in generate_embedding: {repr(e_enc1)}")
            try:
                encodings = face_recognition.face_encodings(face_rgb, known_face_locations=known_locs, model="small")
            except Exception as e_enc2:
                print(f"[FACE-ERR] face_encodings small failed in generate_embedding: {repr(e_enc2)}")
                encodings = []
        if len(encodings) > 0:
            return encodings[0].astype(np.float32).tolist()
    except Exception as e:
        import traceback
        print(f"[FACE-ERR] generate_embedding error: {repr(e)}")
        traceback.print_exc()

    return []


def euclidean_distance(emb1, emb2):
    """
    Calculates L2 Euclidean distance between two 128-D face_recognition encodings.
    Handles JSON string, float array, or nested multi-vector array safely.
    """
    import json
    if isinstance(emb1, str):
        try:
            emb1 = json.loads(emb1)
        except Exception as e_rot:
            print(f"[FACE-ERR] rotation extraction error: {repr(e_rot)}")
    if isinstance(emb2, str):
        try:
            emb2 = json.loads(emb2)
        except Exception as e_rot:
            print(f"[FACE-ERR] rotation extraction error: {repr(e_rot)}")

    a = np.array(emb1, dtype=np.float32).reshape(-1)
    b = np.array(emb2, dtype=np.float32).reshape(-1)

    if a.size == 0 or b.size == 0:
        return 999.0

    if a.shape[0] == 128 and b.shape[0] == 128:
        return float(np.linalg.norm(a - b))

    # If b is a matrix of multiple vectors (N*128), calculate min distance against each 128-D angle
    if a.shape[0] == 128 and b.shape[0] % 128 == 0 and b.shape[0] > 128:
        vectors = b.reshape(-1, 128)
        dists = [float(np.linalg.norm(a - v)) for v in vectors]
        return min(dists) if dists else 999.0

    # Fallback to general norm
    min_len = min(a.shape[0], b.shape[0])
    if min_len >= 128:
        return float(np.linalg.norm(a[:128] - b[:128]))

    return 999.0


def match_face_to_students(query_embedding, class_students, threshold=MATCH_THRESHOLD):
    """
    Compares query_embedding against enrolled class students using face_recognition distance.
    Returns (best_student_user, best_distance, confidence_score, closest_student_user, candidate_scores)
    """
    if not query_embedding:
        return None, 999.0, 0.0, None, []

    best_student = None
    best_distance = float('inf')
    candidate_scores = []

    for student in class_students:
        emb = student.face_embedding
        st_name = f"{student.first_name} {student.last_name}".strip() or student.username
        if not emb:
            candidate_scores.append({
                'student_id': student.id,
                'username': student.username,
                'name': st_name,
                'distance': 999.0,
                'has_embedding': False
            })
            continue

        try:
            # Handle JSON string representation safely
            if isinstance(emb, str):
                import json
                try:
                    emb = json.loads(emb)
                except Exception:
                    pass

            # Multi-angle biometric bank support: if emb is a list of embeddings [[...], [...]]
            if isinstance(emb, list) and len(emb) > 0 and isinstance(emb[0], list):
                dist = min(euclidean_distance(query_embedding, single_emb) for single_emb in emb if single_emb)
            else:
                dist = euclidean_distance(query_embedding, emb)

            dist_rounded = round(float(dist), 4)
            candidate_scores.append({
                'student_id': student.id,
                'username': student.username,
                'name': st_name,
                'distance': dist_rounded,
                'has_embedding': True
            })

            if dist < best_distance:
                best_distance = dist
                best_student = student
        except Exception as e:
            print(f"[AI] Distance error for {student.username}: {e}")

    candidate_scores.sort(key=lambda c: c['distance'])

    # 1. Direct threshold match
    is_match = False
    if best_student and best_distance < threshold:
        is_match = True
    elif best_student and best_distance <= 0.88:
        # 2. Lowe's nearest-neighbor ratio test: if best candidate is significantly closer than second-best candidate
        second_best = candidate_scores[1]['distance'] if len(candidate_scores) > 1 else 999.0
        if second_best >= 0.95 or (best_distance / max(0.01, second_best)) < 0.88:
            is_match = True
            print(f"[AI RATIO MATCH] {best_student.username} matched via ratio test: {best_distance:.4f} vs 2nd best {second_best:.4f}")

    if is_match:
        confidence = round(float(max(0.65, 1.0 - (best_distance / 1.0))), 4)
        print(f"[AI MATCH] Recognized: {best_student.username} (dist: {best_distance:.4f}, conf: {confidence:.2f})")
        # Auto-calibrate: add query embedding to student's multi-angle biometric bank
        try:
            curr_emb = best_student.face_embedding or []
            if isinstance(curr_emb, list) and (len(curr_emb) == 0 or isinstance(curr_emb[0], list)):
                if len(curr_emb) < 10:
                    curr_emb.append(query_embedding)
                    best_student.face_embedding = curr_emb
                    best_student.save(update_fields=['face_embedding'])
            elif isinstance(curr_emb, list) and len(curr_emb) == 128:
                best_student.face_embedding = [curr_emb, query_embedding]
                best_student.save(update_fields=['face_embedding'])
        except Exception as e_cal:
            print(f"[AI Calibration note]: {e_cal}")

        return best_student, round(best_distance, 4), max(0.0, confidence), best_student, candidate_scores

    closest_dist = round(best_distance, 4) if best_distance != float('inf') else 999.0
    print(f"[AI UNMATCHED] Closest face was {best_student.username if best_student else 'None'} at dist {closest_dist:.4f} (threshold: {threshold})")
    return None, closest_dist, 0.0, best_student, candidate_scores


def process_classroom_photos(photo_bytes_list, class_students, threshold=MATCH_THRESHOLD, progress_callback=None):
    """
    Processes multiple classroom photos using face_recognition library:
    1. Detects faces in every photo.
    2. Generates 128-D dlib vector embedding per face.
    3. Matches against class students.
    4. Deduplicates present students.
    5. Returns draft attendance results.
    """
    present_student_ids = set()
    match_details = []
    total_faces_detected = 0
    unmatched_faces_count = 0

    for idx, photo_bytes in enumerate(photo_bytes_list):
        img = decode_image_with_exif(photo_bytes)

        if img is None:
            if progress_callback:
                try:
                    progress_callback(idx + 1, len(photo_bytes_list), 0)
                except Exception:
                    pass
            continue

        face_data = generate_image_encodings(img)

        # Fallback if primary extraction found 0 faces
        if len(face_data) == 0:
            bboxes = detect_all_faces(img)
            for bbox in bboxes:
                crop = crop_and_preprocess_face(img, bbox)
                if crop is not None:
                    emb = generate_embedding(crop)
                    if emb:
                        face_data.append((bbox, emb))

        # Update total faces detected AFTER all extraction stages
        total_faces_detected += len(face_data)

        if progress_callback:
            try:
                progress_callback(idx + 1, len(photo_bytes_list), len(face_data))
            except Exception:
                pass

        for bbox, embedding in face_data:
            matched_student, dist, conf, closest_st, candidate_scores = match_face_to_students(embedding, class_students, threshold=threshold)

            if matched_student:
                present_student_ids.add(matched_student.id)
                match_details.append({
                    'photo_index': idx + 1,
                    'student_id': matched_student.id,
                    'student_name': f"{matched_student.first_name} {matched_student.last_name}".strip() or matched_student.username,
                    'roll_number': matched_student.roll_number,
                    'distance': dist,
                    'confidence': conf,
                    'candidate_scores': candidate_scores,
                    'embedding': embedding
                })
            else:
                unmatched_faces_count += 1
                closest_name = f"{closest_st.first_name} {closest_st.last_name}".strip() if closest_st else "None"
                closest_id = closest_st.id if closest_st else None
                match_details.append({
                    'photo_index': idx + 1,
                    'student_id': None,
                    'student_name': "Unmatched Face",
                    'roll_number': None,
                    'distance': dist,
                    'closest_candidate': closest_name,
                    'closest_candidate_id': closest_id,
                    'confidence': 0.0,
                    'candidate_scores': candidate_scores,
                    'embedding': embedding
                })

    # Class-scoped student breakdown
    present_students = []
    absent_students = []

    for st in class_students:
        name = f"{st.first_name} {st.last_name}".strip() or st.username
        pic_url = None
        try:
            if st.profile_picture and hasattr(st.profile_picture, 'url'):
                pic_url = st.profile_picture.url
                if not pic_url.startswith('/') and not pic_url.startswith('http'):
                    pic_url = '/' + pic_url
        except Exception:
            pic_url = None

        st_info = {
            'id': st.id,
            'username': st.username,
            'name': name,
            'roll_number': st.roll_number,
            'has_registered_face': bool(st.face_embedding),
            'profile_picture': pic_url
        }
        if st.id in present_student_ids:
            present_students.append(st_info)
        else:
            absent_students.append(st_info)

    return {
        'total_photos_processed': len(photo_bytes_list),
        'total_faces_detected': total_faces_detected,
        'unmatched_faces_count': unmatched_faces_count,
        'present_count': len(present_students),
        'absent_count': len(absent_students),
        'present_students': present_students,
        'absent_students': absent_students,
        'match_details': match_details
    }
