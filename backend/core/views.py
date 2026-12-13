import json
import hashlib
import numpy as np
from django.db.models import Q
from rest_framework import viewsets, permissions, status
from rest_framework.authtoken.models import Token
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.throttling import AnonRateThrottle
from django.utils import timezone
from .models import CustomUser, AttendanceLog, Task, Submission, StudentClass, Subject
from .permissions import (
    IsAdminRole, IsTeacherOrAdmin, IsAdminOrReadOnly,
    is_admin_user, is_teacher_or_admin,
)
from .serializers import (
    UserSerializer, AttendanceLogSerializer, TaskSerializer,
    SubmissionSerializer, StudentClassSerializer, SubjectSerializer
)
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .ai_engine import (
    CLIENT_SIDE_INFERENCE_ONLY,
    FACE_EMBEDDING_DIM,
    MATCH_MARGIN,
    MATCH_THRESHOLD,
    MAX_EMBEDDINGS_PER_STUDENT,
    DUPLICATE_SIMILARITY_THRESHOLD,
    _parse_embedding_bank,
    analyze_faces,
    cosine_similarity,
    crop_and_preprocess_face,
    decode_image_with_exif,
    detect_all_faces,
    ensure_8bit_bgr,
    generate_embedding,
    generate_image_encodings,
    get_engine_diagnostics,
    l2_normalize,
    match_face_to_students,
    match_face_to_students_detailed,
    process_classroom_embeddings,
    process_classroom_photos,
    select_diverse_embeddings,
)
from .face_registry import get_local_registry


def _parse_json_field(raw_val):
    if raw_val is None or raw_val == '':
        return None
    if isinstance(raw_val, (list, dict)):
        return raw_val
    if isinstance(raw_val, str):
        try:
            return json.loads(raw_val)
        except Exception:
            return None
    return None


def _extract_client_face_items(request):
    """
    Parses client-extracted 512-D embeddings from `embeddings` or `embedding`.
    Returns a list of normalized face dicts: [{'embedding': [...], 'photo_index': ..., 'det_score': ...}].
    """
    raw_items = _parse_json_field(request.data.get('embeddings'))
    if raw_items is None:
        single = _parse_json_field(request.data.get('embedding'))
        if single is not None:
            raw_items = [single]

    if not isinstance(raw_items, list):
        return []

    parsed = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, list):
            normed = l2_normalize(item)
            if normed is not None and normed.shape[0] == FACE_EMBEDDING_DIM:
                parsed.append({
                    'photo_index': idx + 1,
                    'embedding': normed.tolist(),
                    'det_score': 0.9,
                    'blur_score': 100.0,
                    'face_width': 112,
                    'face_height': 112,
                    'quality_score': 0.9,
                    'image_sha256': hashlib.sha256(normed.tobytes()).hexdigest(),
                    'source_path': f'browser_{idx}.json',
                })
        elif isinstance(item, dict):
            normed = l2_normalize(item.get('embedding'))
            if normed is not None and normed.shape[0] == FACE_EMBEDDING_DIM:
                parsed.append({
                    'photo_index': int(item.get('photo_index') or 1),
                    'embedding': normed.tolist(),
                    'det_score': float(item.get('det_score') or 0.9),
                    'blur_score': float(item.get('blur_score') or 100.0),
                    'face_width': int(item.get('face_width') or 112),
                    'face_height': int(item.get('face_height') or 112),
                    'quality_score': float(item.get('quality_score') or item.get('det_score') or 0.9),
                    'image_sha256': str(item.get('image_sha256') or hashlib.sha256(normed.tobytes()).hexdigest()),
                    'source_path': str(item.get('source_path') or f'browser_{idx}.json'),
                })
    return parsed


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'


class BiometricKioskRateThrottle(AnonRateThrottle):
    scope = 'biometric_kiosk'


class StudentClassViewSet(viewsets.ModelViewSet):
    queryset = StudentClass.objects.all()
    serializer_class = StudentClassSerializer
    permission_classes = [IsAdminOrReadOnly]


class SubjectViewSet(viewsets.ModelViewSet):
    queryset = Subject.objects.all()
    serializer_class = SubjectSerializer
    permission_classes = [IsAdminOrReadOnly]

    def get_queryset(self):
        queryset = Subject.objects.select_related('student_class', 'teacher').all()
        user = self.request.user
        if user.is_authenticated and not is_admin_user(user):
            if getattr(user, 'role', '') == 'TEACHER':
                queryset = queryset.filter(teacher=user)
            elif getattr(user, 'role', '') == 'STUDENT' and user.student_class_id:
                queryset = queryset.filter(student_class_id=user.student_class_id)
        class_id = self.request.query_params.get('class_id')
        if class_id:
            queryset = queryset.filter(student_class_id=class_id)
        return queryset


class UserViewSet(viewsets.ModelViewSet):
    queryset = CustomUser.objects.all()
    serializer_class = UserSerializer

    def get_permissions(self):
        if self.action in ('login', 'student_biometric_login'):
            return [permissions.AllowAny()]
        if self.action in ('create', 'update', 'partial_update', 'destroy', 'admin_create_user', 'admin_update_user'):
            return [IsAdminRole()]
        if self.action in ('register_face', 'sync_enrollments', 'registry_status'):
            return [IsTeacherOrAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            return CustomUser.objects.none()
        if is_teacher_or_admin(user):
            return CustomUser.objects.all()
        return CustomUser.objects.filter(id=user.id)

    @action(detail=False, methods=['post'], throttle_classes=[LoginRateThrottle])
    def login(self, request):
        username = request.data.get('username', '').strip()
        password = request.data.get('password', '')

        if not username or not password:
            return Response({'error': 'Invalid username or password.'}, status=status.HTTP_401_UNAUTHORIZED)

        user = CustomUser.objects.filter(username__iexact=username).first()
        if not user or not user.is_active or not user.has_usable_password() or not user.check_password(password):
            return Response({'error': 'Invalid username or password.'}, status=status.HTTP_401_UNAUTHORIZED)

        token, _ = Token.objects.get_or_create(user=user)
        serializer = self.get_serializer(user)
        return Response({
            'message': 'Login successful',
            'token': token.key,
            'user': serializer.data,
            'role': user.role
        }, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['post'],
        url_path='student-biometric-login',
        throttle_classes=[BiometricKioskRateThrottle],
    )
    def student_biometric_login(self, request):
        roll_number = (request.data.get('roll_number') or '').strip()
        username = (request.data.get('username') or '').strip()
        client_faces = _extract_client_face_items(request)
        photo = request.FILES.get('photo') or (request.FILES.getlist('photos')[:1] or [None])[0]

        if (not roll_number and not username) or (not client_faces and not photo):
            return Response({'error': 'Biometric verification failed.'}, status=status.HTTP_401_UNAUTHORIZED)

        student = None
        if roll_number:
            student = CustomUser.objects.filter(
                roll_number__iexact=roll_number,
                role='STUDENT',
                is_active=True,
            ).first()
        if not student and username:
            student = CustomUser.objects.filter(
                username__iexact=username,
                role='STUDENT',
                is_active=True,
            ).first()
        if not student:
            return Response({'error': 'Biometric verification failed.'}, status=status.HTTP_401_UNAUTHORIZED)

        stored_vectors = _parse_embedding_bank(student.face_embedding)
        if not stored_vectors:
            reg_vecs = get_local_registry().get_student_vectors(student.id)
            stored_vectors = _parse_embedding_bank(reg_vecs)
        if not stored_vectors:
            return Response({'error': 'Biometric verification failed.'}, status=status.HTTP_401_UNAUTHORIZED)

        if client_faces:
            probe_vec = client_faces[0]['embedding']
        else:
            if CLIENT_SIDE_INFERENCE_ONLY:
                return Response(
                    {'error': 'Browser face inference is required; please reload to initialize the model.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            img = decode_image_with_exif(photo.read(), max_dim=800)
            if img is None:
                return Response({'error': 'Biometric verification failed.', 'reason': 'invalid_image'}, status=status.HTTP_401_UNAUTHORIZED)
            encs = generate_image_encodings(img, fast_mode=True)
            if not encs:
                return Response({'error': 'Biometric verification failed.', 'reason': 'no_face'}, status=status.HTTP_401_UNAUTHORIZED)
            probe_vec = max(encs, key=lambda e: e[0][2] * e[0][3])[1]

        best_sim = cosine_similarity(probe_vec, [v.tolist() for v in stored_vectors])

        if best_sim < MATCH_THRESHOLD:
            return Response({'error': 'Biometric verification failed.'}, status=status.HTTP_401_UNAUTHORIZED)

        token, _ = Token.objects.get_or_create(user=student)
        serializer = self.get_serializer(student)
        return Response({
            'message': 'Biometric login successful',
            'token': token.key,
            'user': serializer.data,
            'role': student.role
        }, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.username.lower() == 'admin':
            return Response({'error': "The master administrator account cannot be deleted."}, status=status.HTTP_400_BAD_REQUEST)
        u_name = instance.username
        u_role = instance.role
        self.perform_destroy(instance)
        return Response({'message': f"Successfully deleted {u_role.lower()} '{u_name}'."}, status=status.HTTP_200_OK)

    @staticmethod
    def _sync_user_to_local_registry(user, templates=None):
        """Updates LocalFaceRegistry after student creation/update/face registration."""
        if not user or getattr(user, 'role', '') != 'STUDENT':
            return
        reg = get_local_registry()
        full_name = f"{user.first_name} {user.last_name}".strip() or user.username
        pic_name = getattr(getattr(user, 'profile_picture', None), 'name', '') or ''
        reg.upsert_student(
            student_id=user.id,
            username=user.username,
            full_name=full_name,
            roll_number=user.roll_number,
            class_id=user.student_class_id,
            profile_picture=pic_name,
            is_active=user.is_active,
        )
        if templates is not None:
            reg.replace_student_embeddings(user.id, templates, expected_dim=FACE_EMBEDDING_DIM)

    @staticmethod
    def _apply_student_face_embeddings(user, client_faces, photos=None, photo_source='upload'):
        """Stores browser-extracted 512-D embeddings and optional profile avatar without running ML on server."""
        if not client_faces:
            return None

        source = (photo_source or 'upload').strip().lower()
        max_photos = 3 if source == 'camera' else 5
        if len(client_faces) > max_photos:
            mode_label = 'live camera snap mode' if source == 'camera' else 'file upload mode'
            return Response(
                {'error': f"Maximum {max_photos} face photos allowed in {mode_label}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selected = select_diverse_embeddings(
            client_faces,
            max_count=MAX_EMBEDDINGS_PER_STUDENT,
            dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
        )
        if not selected:
            return Response({'error': 'No valid 512-D embeddings received.'}, status=status.HTTP_400_BAD_REQUEST)

        if photos:
            pic = photos[-1]
            if hasattr(pic, 'seek'):
                pic.seek(0)
            user.profile_picture = pic
        user._pending_registry_templates = selected
        user.face_embedding = [t['embedding'] for t in selected]
        return None

    @staticmethod
    def _apply_student_face_photos(user, photos, photo_source='upload'):
        """
        Extracts 512-D InsightFace (buffalo_l) multi-angle face embeddings and assigns profile_picture.
        Enforces max 3 photos for live camera snaps and max 5 for file uploads.
        """
        if not photos:
            return None
        if CLIENT_SIDE_INFERENCE_ONLY:
            return Response(
                {'error': 'Server-side AI inference is disabled to stay within 512MB RAM. Extract embeddings in the browser.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        source = (photo_source or 'upload').strip().lower()
        max_photos = 3 if source == 'camera' else 5
        if len(photos) > max_photos:
            mode_label = 'live camera snap mode' if source == 'camera' else 'file upload mode'
            return Response(
                {'error': f"Maximum {max_photos} face photos allowed in {mode_label}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        candidate_templates = []
        best_pic_file = None
        last_rejection = 'No clear face detected in the provided photo(s).'
        for idx, p_file in enumerate(photos):
            try:
                p_bytes = p_file.read()
                img = decode_image_with_exif(p_bytes)
                if img is None:
                    last_rejection = 'Uploaded image could not be decoded.'
                    continue
                faces = analyze_faces(img, strict_quality=True)
                if not faces:
                    last_rejection = 'No clear, high-quality face detected in the provided photo(s).'
                    continue
                if len(faces) > 1:
                    last_rejection = 'Multiple faces detected in enrollment photo. Please upload a clear single-person photo.'
                    continue
                face = faces[0]
                candidate_templates.append({
                    'embedding': face['embedding'],
                    'det_score': face['det_score'],
                    'blur_score': face['blur_score'],
                    'face_width': face['face_width'],
                    'face_height': face['face_height'],
                    'quality_score': face['quality_score'],
                    'source_path': getattr(p_file, 'name', f'upload_{idx}.jpg'),
                    'image_sha256': hashlib.sha256(p_bytes).hexdigest(),
                })
                best_pic_file = p_file
            except Exception as e:
                print(f"[AI Admin] Photo processing note: {e}")

        if not candidate_templates:
            return Response(
                {'error': f'{last_rejection} Please capture or upload clear, well-lit face photos.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if best_pic_file is not None and hasattr(best_pic_file, 'seek'):
            best_pic_file.seek(0)
        user.profile_picture = best_pic_file

        selected = select_diverse_embeddings(
            candidate_templates,
            max_count=MAX_EMBEDDINGS_PER_STUDENT,
            dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
        )
        user._pending_registry_templates = selected
        user.face_embedding = [t['embedding'] for t in selected]
        return None

    @staticmethod
    def _assign_teacher_subject(user, request):
        """
        Optionally binds an existing or newly created Subject to a TEACHER user
        from admin-create-user / admin-update-user payloads. Returns error Response or None.
        """
        if getattr(user, 'role', '') != 'TEACHER':
            return None

        raw_subj_id = request.data.get('subject_id')
        new_code = (request.data.get('new_subject_code') or '').strip().upper()
        new_name = (request.data.get('new_subject_name') or '').strip()
        raw_cls_id = request.data.get('subject_class_id') or request.data.get('student_class_id')

        if new_code and new_name:
            target_cls = None
            if raw_cls_id and str(raw_cls_id).lower() not in ('undefined', 'null', '', 'none'):
                try:
                    target_cls = StudentClass.objects.filter(id=int(raw_cls_id)).first()
                except (ValueError, TypeError):
                    target_cls = None
            if not target_cls:
                target_cls = StudentClass.objects.filter(department__icontains=user.department or '').first() or StudentClass.objects.first()
            if not target_cls:
                return Response({'error': 'A valid cohort/class is required to create a subject.'}, status=status.HTTP_400_BAD_REQUEST)
            subj = Subject.objects.filter(code__iexact=new_code).first()
            if subj:
                subj.name = new_name
                subj.student_class = target_cls
                subj.teacher = user
                subj.save()
            else:
                Subject.objects.create(code=new_code, name=new_name, student_class=target_cls, teacher=user)
            return None

        if raw_subj_id is not None:
            raw_str = str(raw_subj_id).strip().lower()
            if raw_str in ('none', 'unassign'):
                Subject.objects.filter(teacher=user).update(teacher=None)
                return None
            if raw_str not in ('', 'undefined', 'null'):
                try:
                    sid = int(raw_subj_id)
                except (ValueError, TypeError):
                    return Response({'error': 'Invalid subject_id specified.'}, status=status.HTTP_400_BAD_REQUEST)
                subj = Subject.objects.filter(id=sid).first()
                if not subj:
                    return Response({'error': f'Subject id {sid} not found.'}, status=status.HTTP_400_BAD_REQUEST)
                subj.teacher = user
                subj.save()
        return None

    @action(detail=False, methods=['post'], url_path='admin-create-user')
    def admin_create_user(self, request):
        role = request.data.get('role', 'STUDENT').upper()
        if role not in ('ADMIN', 'TEACHER', 'STUDENT'):
            return Response({'error': "Invalid role. Must be 'ADMIN', 'TEACHER', or 'STUDENT'."}, status=status.HTTP_400_BAD_REQUEST)

        username = request.data.get('username', '').strip()
        first_name = request.data.get('first_name', '').strip()
        last_name = request.data.get('last_name', '').strip()
        email = request.data.get('email', '').strip()
        department = request.data.get('department', 'Information Technology').strip()
        roll_number = request.data.get('roll_number', '').strip() or None
        student_class_id = request.data.get('student_class_id')
        password = request.data.get('password', '').strip()
        photos = request.FILES.getlist('photos') or request.FILES.getlist('photo')
        photo_source = request.data.get('photo_source', 'upload')

        if not username:
            return Response({'error': 'Username is required.'}, status=status.HTTP_400_BAD_REQUEST)

        if CustomUser.objects.filter(username__iexact=username).exists():
            return Response({'error': f"User with username '{username}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        if role == 'STUDENT' and not roll_number:
            return Response({'error': 'Roll number is required for student accounts.'}, status=status.HTTP_400_BAD_REQUEST)

        if roll_number and CustomUser.objects.filter(roll_number__iexact=roll_number).exists():
            return Response({'error': f"Student with roll number '{roll_number}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        user = CustomUser(
            username=username,
            first_name=first_name,
            last_name=last_name,
            email=email,
            role=role,
            department=department,
            roll_number=roll_number if role == 'STUDENT' else None,
        )

        if role in ('TEACHER', 'ADMIN') and not password:
            return Response({'error': f"A secure password is required when creating a {role.lower()}."}, status=status.HTTP_400_BAD_REQUEST)

        if role == 'TEACHER':
            user.is_staff = True
            user.set_password(password)
        elif role == 'ADMIN':
            user.is_staff = True
            user.is_superuser = True
            user.set_password(password)
        else:  # STUDENT
            user.set_unusable_password()
            if student_class_id and str(student_class_id).lower() not in ('undefined', 'null', '', 'none'):
                try:
                    cls_obj = StudentClass.objects.filter(id=int(student_class_id)).first()
                except (ValueError, TypeError):
                    cls_obj = None
                if not cls_obj:
                    return Response({'error': 'Selected cohort/class does not exist.'}, status=status.HTTP_400_BAD_REQUEST)
                user.student_class = cls_obj
            if not user.student_class:
                default_class = StudentClass.objects.filter(name__icontains='B.Tech IT').first() or StudentClass.objects.first()
                user.student_class = default_class

        if role == 'STUDENT':
            client_faces = _extract_client_face_items(request)
            if client_faces:
                photo_err = self._apply_student_face_embeddings(user, client_faces, photos=photos, photo_source=photo_source)
            else:
                photo_err = self._apply_student_face_photos(user, photos, photo_source=photo_source)
            if photo_err is not None:
                return photo_err
        elif photos:
            pic = photos[-1]
            if hasattr(pic, 'seek'):
                pic.seek(0)
            user.profile_picture = pic

        user.save()
        subj_err = self._assign_teacher_subject(user, request)
        if subj_err is not None:
            return subj_err

        self._sync_user_to_local_registry(user, getattr(user, '_pending_registry_templates', None))
        try:
            from .supabase_sync import push_user_to_supabase
            push_user_to_supabase(user)
        except Exception as e:
            print(f"[Supabase Sync admin_create_user]: {e}")
        serializer = self.get_serializer(user)
        return Response({
            'message': f"Successfully created {role.lower()} '{user.username}'!",
            'user': serializer.data
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post', 'patch'], url_path='admin-update-user')
    def admin_update_user(self, request, pk=None):
        user = None
        if pk is not None:
            user = self.get_object()
        else:
            username = request.data.get('username', '').strip()
            roll_number = request.data.get('roll_number', '').strip()
            if username:
                user = CustomUser.objects.filter(username__iexact=username).first()
            if not user and roll_number:
                user = CustomUser.objects.filter(roll_number__iexact=roll_number).first()
        if not user:
            return Response({'error': 'Target user not found.'}, status=status.HTTP_404_NOT_FOUND)

        photos = request.FILES.getlist('photos') or request.FILES.getlist('photo')
        photo_source = request.data.get('photo_source', 'upload')

        first_name = request.data.get('first_name')
        last_name = request.data.get('last_name')
        email = request.data.get('email')
        department = request.data.get('department')
        roll_number = request.data.get('roll_number')
        student_class_id = request.data.get('student_class_id')
        password = request.data.get('password')

        if first_name is not None:
            user.first_name = first_name.strip()
        if last_name is not None:
            user.last_name = last_name.strip()
        if email is not None:
            user.email = email.strip()
        if department is not None:
            user.department = department.strip()
        if roll_number is not None and user.role == 'STUDENT':
            clean_roll = roll_number.strip() or None
            if not clean_roll:
                return Response({'error': 'Roll number cannot be empty for a student.'}, status=status.HTTP_400_BAD_REQUEST)
            if CustomUser.objects.filter(roll_number__iexact=clean_roll).exclude(id=user.id).exists():
                return Response({'error': f"Student with roll number '{clean_roll}' already exists."}, status=status.HTTP_400_BAD_REQUEST)
            user.roll_number = clean_roll
        if student_class_id is not None and user.role == 'STUDENT' and str(student_class_id).lower() not in ('undefined', 'null', '', 'none'):
            try:
                cls_obj = StudentClass.objects.filter(id=int(student_class_id)).first()
            except (ValueError, TypeError):
                cls_obj = None
            if not cls_obj:
                return Response({'error': 'Selected cohort/class does not exist.'}, status=status.HTTP_400_BAD_REQUEST)
            user.student_class = cls_obj

        if password and str(password).strip() and user.role in ('TEACHER', 'ADMIN'):
            user.set_password(str(password).strip())

        if user.role == 'STUDENT':
            client_faces = _extract_client_face_items(request)
            if client_faces:
                photo_err = self._apply_student_face_embeddings(user, client_faces, photos=photos, photo_source=photo_source)
            else:
                photo_err = self._apply_student_face_photos(user, photos, photo_source=photo_source)
            if photo_err is not None:
                return photo_err
        elif photos:
            pic = photos[-1]
            if hasattr(pic, 'seek'):
                pic.seek(0)
            user.profile_picture = pic

        user.save()
        subj_err = self._assign_teacher_subject(user, request)
        if subj_err is not None:
            return subj_err

        self._sync_user_to_local_registry(user, getattr(user, '_pending_registry_templates', None))
        try:
            from .supabase_sync import push_user_to_supabase
            push_user_to_supabase(user)
        except Exception as e:
            print(f"[Supabase Sync admin_update_user]: {e}")
        serializer = self.get_serializer(user)
        return Response({
            'message': f"Successfully updated '{user.username}'!",
            'user': serializer.data
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'])
    def students(self, request):
        class_id = request.query_params.get('class_id')
        subject_id = request.query_params.get('subject_id')
        user = request.user
        if not is_teacher_or_admin(user):
            students = CustomUser.objects.filter(id=user.id, role='STUDENT')
        else:
            students = CustomUser.objects.filter(role='STUDENT', is_active=True).order_by('first_name', 'last_name', 'id')
            if not is_admin_user(user):
                # Enforce course/cohort isolation for teachers based on assigned Subject.student_class
                teacher_subjects = Subject.objects.filter(teacher=user)
                if subject_id and str(subject_id).lower() not in ('undefined', 'null', '', 'none'):
                    try:
                        teacher_subjects = teacher_subjects.filter(id=int(subject_id))
                    except (ValueError, TypeError):
                        teacher_subjects = teacher_subjects.none()
                allowed_class_ids = list(
                    teacher_subjects.filter(student_class__isnull=False)
                    .values_list('student_class_id', flat=True)
                    .distinct()
                )
                students = students.filter(student_class_id__in=allowed_class_ids)
            if class_id and str(class_id).lower() not in ('undefined', 'null', '', 'none'):
                try:
                    students = students.filter(student_class_id=int(class_id))
                except (ValueError, TypeError):
                    pass
        serializer = self.get_serializer(students, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def teachers(self, request):
        teachers = CustomUser.objects.filter(role='TEACHER')
        serializer = self.get_serializer(teachers, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='register-face')
    def register_face(self, request, pk=None):
        student = None
        username = request.data.get('username', '').strip()
        if username:
            student = CustomUser.objects.filter(username__iexact=username).first()
            if not student:
                parts = username.split()
                if len(parts) >= 2:
                    student = CustomUser.objects.filter(first_name__iexact=parts[0], last_name__iexact=parts[1]).first()
                elif len(parts) == 1:
                    student = CustomUser.objects.filter(first_name__iexact=parts[0]).first()
        if not student:
            student = self.get_object()
        if student.role != 'STUDENT':
            return Response({'error': 'Face biometrics can only be linked to STUDENT accounts.'}, status=status.HTTP_400_BAD_REQUEST)

        raw_embedding = request.data.get('embedding')
        raw_embeddings = _parse_json_field(request.data.get('embeddings'))
        photos = request.FILES.getlist('photos') or request.FILES.getlist('photo')

        if raw_embeddings and isinstance(raw_embeddings, list):
            client_faces = _extract_client_face_items(request)
            if not client_faces:
                return Response({'error': f'Expected valid {FACE_EMBEDDING_DIM}-D InsightFace embeddings.'}, status=status.HTTP_400_BAD_REQUEST)
            existing_vectors = _parse_embedding_bank(student.face_embedding)
            candidates = [
                {
                    'embedding': v.tolist(),
                    'quality_score': 0.8,
                    'source_path': 'existing',
                    'image_sha256': hashlib.sha256(v.tobytes()).hexdigest(),
                }
                for v in existing_vectors
            ] + client_faces
            selected = select_diverse_embeddings(
                candidates,
                max_count=MAX_EMBEDDINGS_PER_STUDENT,
                dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
            )
            student.face_embedding = [t['embedding'] for t in selected]
            if photos:
                pic = photos[-1]
                if hasattr(pic, 'seek'):
                    pic.seek(0)
                student.profile_picture = pic
            student.save()
            self._sync_user_to_local_registry(student, selected)
            return Response({
                'message': f'InsightFace 512-D face embeddings registered for {student.username}!',
                'student_id': student.id,
                'has_registered_face': True,
                'user': self.get_serializer(student).data,
                'photos_processed': len(client_faces),
                'angles_enrolled': len(selected)
            }, status=status.HTTP_200_OK)

        if raw_embedding:
            try:
                if isinstance(raw_embedding, str):
                    raw_embedding = json.loads(raw_embedding)
            except Exception:
                return Response({'error': 'Invalid embedding format.'}, status=status.HTTP_400_BAD_REQUEST)

            normed = l2_normalize(raw_embedding)
            if normed is None or normed.shape[0] != FACE_EMBEDDING_DIM:
                return Response(
                    {'error': f'Expected a valid {FACE_EMBEDDING_DIM}-D InsightFace embedding vector.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            existing_vectors = _parse_embedding_bank(student.face_embedding)
            candidates = [
                {
                    'embedding': v.tolist(),
                    'quality_score': 0.8,
                    'source_path': 'existing',
                    'image_sha256': hashlib.sha256(v.tobytes()).hexdigest(),
                }
                for v in existing_vectors
            ]
            candidates.append({
                'embedding': normed.tolist(),
                'quality_score': 0.9,
                'source_path': 'camera_link',
                'image_sha256': hashlib.sha256(normed.tobytes()).hexdigest(),
            })
            selected = select_diverse_embeddings(
                candidates,
                max_count=MAX_EMBEDDINGS_PER_STUDENT,
                dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
            )
            student.face_embedding = [t['embedding'] for t in selected]
            student.save(update_fields=['face_embedding'])
            self._sync_user_to_local_registry(student, selected)
            return Response({
                'message': f"Successfully linked 512-D InsightFace vector to {student.username}!",
                'student_id': student.id,
                'has_registered_face': True,
                'user': self.get_serializer(student).data,
                'angles_enrolled': len(selected)
            }, status=status.HTTP_200_OK)

        if not photos:
            return Response({'error': 'No photo uploaded. Please provide photo file(s) or embedding.'}, status=status.HTTP_400_BAD_REQUEST)

        if CLIENT_SIDE_INFERENCE_ONLY:
            return Response(
                {'error': 'Server-side AI inference is disabled to stay within 512MB RAM. Extract embeddings in the browser.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        candidate_templates = []
        last_photo_file = None
        last_reason = 'No valid face detected in any of the uploaded registration photos.'

        for idx, p_file in enumerate(photos):
            photo_bytes = p_file.read()
            img = decode_image_with_exif(photo_bytes)
            if img is None:
                last_reason = 'Uploaded photo could not be decoded.'
                continue

            faces = analyze_faces(img, strict_quality=True)
            if not faces:
                last_reason = 'No clear, well-lit face detected in the uploaded photo(s).'
                continue
            if len(faces) > 1:
                last_reason = 'Multiple faces detected in registration photo. Upload a single-person photo.'
                continue

            face = faces[0]
            candidate_templates.append({
                'embedding': face['embedding'],
                'det_score': face['det_score'],
                'blur_score': face['blur_score'],
                'face_width': face['face_width'],
                'face_height': face['face_height'],
                'quality_score': face['quality_score'],
                'source_path': getattr(p_file, 'name', f'register_{idx}.jpg'),
                'image_sha256': hashlib.sha256(photo_bytes).hexdigest(),
            })
            last_photo_file = p_file

        if not candidate_templates:
            return Response({'error': last_reason}, status=status.HTTP_400_BAD_REQUEST)

        selected = select_diverse_embeddings(
            candidate_templates,
            max_count=MAX_EMBEDDINGS_PER_STUDENT,
            dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
        )
        student.face_embedding = [t['embedding'] for t in selected]
        if last_photo_file is not None:
            if hasattr(last_photo_file, 'seek'):
                last_photo_file.seek(0)
            student.profile_picture = last_photo_file
        student.save()
        self._sync_user_to_local_registry(student, selected)

        return Response({
            'message': f'InsightFace 512-D face embedding successfully registered for {student.username} using {len(candidate_templates)} photo(s)!',
            'student_id': student.id,
            'has_registered_face': True,
            'user': self.get_serializer(student).data,
            'photos_processed': len(candidate_templates),
            'angles_enrolled': len(selected)
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='sync-enrollments')
    def sync_enrollments(self, request):
        """Retrieves enrolled student photos from Supabase and updates the local InsightFace registry."""
        from .supabase_enrollment import sync_enrollments_from_supabase
        class_id = request.data.get('class_id')
        force = str(request.data.get('force', 'false')).lower() in ('true', '1', 'yes')
        try:
            clean_class_id = int(class_id) if class_id not in (None, '', 'null', 'undefined') else None
        except (ValueError, TypeError):
            clean_class_id = None
        try:
            report = sync_enrollments_from_supabase(class_id=clean_class_id, force=force)
            return Response(report, status=status.HTTP_200_OK)
        except Exception as exc:
            return Response({'error': f'Enrollment sync failed: {exc}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'], url_path='registry-status')
    def registry_status(self, request):
        """Returns local InsightFace model cache and persistent student registry stats."""
        return Response({
            'engine': get_engine_diagnostics(),
            'registry': get_local_registry().get_stats(),
        }, status=status.HTTP_200_OK)


class AttendanceLogViewSet(viewsets.ModelViewSet):
    queryset = AttendanceLog.objects.all().order_by('-timestamp')
    serializer_class = AttendanceLogSerializer

    def get_permissions(self):
        if self.action in ('process_photos', 'kiosk_check_in', 'confirm_attendance', 'create', 'update', 'partial_update', 'destroy'):
            return [IsTeacherOrAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        qs = AttendanceLog.objects.select_related('student', 'student_class', 'subject').order_by('-timestamp')
        if not user or not user.is_authenticated:
            return qs.none()
        if is_admin_user(user):
            return qs
        if getattr(user, 'role', '') == 'TEACHER':
            return qs.filter(subject__teacher=user)
        return qs.filter(student=user)

    @staticmethod
    def _parse_optional_int(raw_val):
        if raw_val and str(raw_val).lower() not in ('undefined', 'null', '', 'none'):
            try:
                return int(raw_val)
            except (ValueError, TypeError):
                return None
        return None

    def _resolve_attendance_scope(self, request):
        """
        Validates session_slot, parses class_id & subject_id, and enforces Subject.teacher RBAC.
        Returns (clean_class_id, clean_subject_id, session_slot, error_response).
        """
        session_slot = (request.data.get('session_slot') or '').strip()
        if not session_slot:
            return None, None, '', Response(
                {'error': 'session_slot is required (e.g. SESSION_1, SESSION_2).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        clean_class_id = self._parse_optional_int(request.data.get('class_id'))
        clean_subject_id = self._parse_optional_int(request.data.get('subject_id'))

        if clean_subject_id and not is_admin_user(request.user):
            subj = Subject.objects.filter(id=clean_subject_id).first()
            if subj and subj.teacher_id and subj.teacher_id != request.user.id:
                return None, None, session_slot, Response(
                    {'error': 'You are not assigned to teach this subject.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
        return clean_class_id, clean_subject_id, session_slot, None

    @action(detail=False, methods=['post'], url_path='kiosk-check-in')
    def kiosk_check_in(self, request):
        """
        Lightweight single-frame 1-by-1 walk-up attendance check-in.
        Detects face(s) in the live camera frame, matches strictly within the selected class
        using InsightFace cosine similarity + margin validation, upserts PRESENT AttendanceLog
        for the active session_slot, and returns immediate feedback.
        """
        clean_class_id, clean_subject_id, session_slot, err_resp = self._resolve_attendance_scope(request)
        if err_resp is not None:
            return err_resp

        client_faces = _extract_client_face_items(request)
        photo = request.FILES.get('photo') or (request.FILES.getlist('photos')[0] if request.FILES.getlist('photos') else None)
        if not client_faces and not photo:
            return Response({'error': 'A camera frame image or 512-D face embedding is required.'}, status=status.HTTP_400_BAD_REQUEST)

        students_qs = CustomUser.objects.filter(role='STUDENT', is_active=True)
        match_candidates = list(students_qs.filter(student_class_id=clean_class_id) if clean_class_id else students_qs)

        if client_faces:
            encs = [([0, 0, 112, 112], item['embedding']) for item in client_faces]
        else:
            if CLIENT_SIDE_INFERENCE_ONLY:
                return Response(
                    {'error': 'Browser face inference is required; please reload to initialize the model.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            img = decode_image_with_exif(photo.read(), max_dim=800)
            if img is None:
                return Response({'matched': False, 'faces_detected': 0, 'matches': [], 'message': 'Invalid image frame.'}, status=status.HTTP_200_OK)

            encs = generate_image_encodings(img, fast_mode=True)
            if not encs:
                return Response({
                    'matched': False,
                    'faces_detected': 0,
                    'matches': [],
                    'message': 'No face in frame yet — ready for next student.',
                }, status=status.HTTP_200_OK)

        today = timezone.now().date()
        matches = []
        seen_ids = set()
        closest_hint = None
        rejected_statuses = []

        for bbox, vec in encs:
            res = match_face_to_students_detailed(vec, match_candidates, class_id=clean_class_id)
            best_stu = res['matched_student']
            closest_stu = res['closest_student']
            if res['status'] == 'MATCHED' and best_stu and best_stu.id not in seen_ids:
                seen_ids.add(best_stu.id)
                eff_class_id = clean_class_id or best_stu.student_class_id or 1
                filter_kwargs = {
                    'student_id': best_stu.id,
                    'student_class_id': eff_class_id,
                    'subject_id': clean_subject_id,
                    'date': today,
                    'session_slot': session_slot,
                }
                existing_log = AttendanceLog.objects.filter(**filter_kwargs).first()
                already_marked = bool(existing_log and existing_log.status == 'PRESENT')
                if existing_log:
                    existing_log.status = 'PRESENT'
                    existing_log.verification_method = 'FACE_RECOGNITION'
                    existing_log.confidence_score = max(float(existing_log.confidence_score or 0.0), float(res['confidence']))
                    existing_log.save(update_fields=['status', 'verification_method', 'confidence_score'])
                else:
                    AttendanceLog.objects.create(
                        student=best_stu,
                        student_class_id=eff_class_id,
                        subject_id=clean_subject_id,
                        session_slot=session_slot,
                        date=today,
                        status='PRESENT',
                        verification_method='FACE_RECOGNITION',
                        confidence_score=float(res['confidence']),
                    )
                full_name = best_stu.get_full_name() or best_stu.username
                matches.append({
                    'student_id': best_stu.id,
                    'username': best_stu.username,
                    'name': full_name,
                    'roll_number': best_stu.roll_number or '',
                    'confidence': res['confidence'],
                    'similarity': res['similarity'],
                    'distance': res['distance'],
                    'margin': res['margin'],
                    'already_marked': already_marked,
                })
            else:
                rejected_statuses.append(res['status'])
                if closest_stu and not closest_hint:
                    closest_hint = closest_stu.get_full_name() or closest_stu.username

        return Response({
            'matched': len(matches) > 0,
            'faces_detected': len(encs),
            'matches': matches,
            'closest_hint': closest_hint,
            'rejected_statuses': rejected_statuses,
            'session_slot': session_slot,
            'date': str(today),
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='process-photos')
    def process_photos(self, request):
        try:
            client_faces = _extract_client_face_items(request)
            photos = request.FILES.getlist('photos')
            clean_class_id, clean_subject_id, session_slot, err_resp = self._resolve_attendance_scope(request)
            if err_resp is not None:
                return err_resp

            if not client_faces and not photos:
                return Response({'error': 'At least one photo file or extracted face embedding list is required.'}, status=status.HTTP_400_BAD_REQUEST)

            # 1. Fetch class-scoped enrolled students (falling back to LocalFaceRegistry if DB unreachable)
            match_candidates = None
            try:
                students_qs = CustomUser.objects.filter(role='STUDENT', is_active=True)
                if clean_class_id:
                    match_candidates = list(students_qs.filter(student_class_id=clean_class_id))
                else:
                    match_candidates = list(students_qs)
            except Exception:
                match_candidates = None

            if client_faces or request.data.get('embeddings') is not None:
                try:
                    total_photos = int(request.data.get('total_photos_processed') or max(1, max((f['photo_index'] for f in client_faces), default=1)))
                except (ValueError, TypeError):
                    total_photos = 1
                draft_result = process_classroom_embeddings(
                    client_faces,
                    total_photos_processed=total_photos,
                    class_students=match_candidates,
                    class_id=clean_class_id,
                )
            else:
                if CLIENT_SIDE_INFERENCE_ONLY:
                    return Response(
                        {'error': 'Server-side AI inference is disabled to stay within 512MB RAM. Extract embeddings in the browser.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                total_photos = len(photos)

                # Broadcast live photo-by-photo progress via WebSockets
                channel_layer = get_channel_layer()
                def ws_progress_callback(curr_idx, total_count, faces_in_frame):
                    if channel_layer:
                        pct = int((curr_idx / total_count) * 100)
                        try:
                            async_to_sync(channel_layer.group_send)(
                                'attendance_updates',
                                {
                                    'type': 'scan_progress',
                                    'current': curr_idx,
                                    'total': total_count,
                                    'percentage': pct,
                                    'faces_detected': faces_in_frame,
                                    'message': f"Scanning Photo {curr_idx}/{total_count} ({pct}% complete) — {faces_in_frame} face(s) analyzed"
                                }
                            )
                        except Exception:
                            pass
                        import time
                        time.sleep(0.15)

                photo_bytes_list = [p.read() for p in photos]
                draft_result = process_classroom_photos(
                    photo_bytes_list,
                    class_students=match_candidates,
                    class_id=clean_class_id,
                    progress_callback=ws_progress_callback
                )

            channel_layer = get_channel_layer()

            # Broadcast scan completion event
            if channel_layer:
                try:
                    async_to_sync(channel_layer.group_send)(
                        'attendance_updates',
                        {
                            'type': 'scan_progress',
                            'current': total_photos,
                            'total': total_photos,
                            'percentage': 100,
                            'faces_detected': draft_result.get('total_faces_detected', 0),
                            'message': f"Scan Complete! All {total_photos} photos processed successfully ({draft_result.get('present_count', 0)} present)."
                        }
                    )
                except Exception:
                    pass

            draft_result['class_id'] = clean_class_id or 1
            draft_result['subject_id'] = clean_subject_id
            draft_result['session_slot'] = session_slot
            draft_result['date'] = str(timezone.now().date())

            return Response(draft_result, status=status.HTTP_200_OK)

        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response({
                'error': f"AI Processing Error: {str(e)}"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='confirm')
    def confirm_attendance(self, request):
        class_id = request.data.get('class_id')
        subject_id = request.data.get('subject_id')
        session_slot = (request.data.get('session_slot') or '').strip()
        att_date = request.data.get('date', str(timezone.now().date()))
        records = request.data.get('records', [])

        if not class_id or not session_slot or not records:
            return Response(
                {'error': 'class_id, session_slot, and records are required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if subject_id and not is_admin_user(request.user):
            subj = Subject.objects.filter(id=subject_id).first()
            if subj and subj.teacher_id and subj.teacher_id != request.user.id:
                return Response(
                    {'error': 'You are not assigned to confirm attendance for this subject.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        created_logs = []
        updated_logs = []

        for rec in records:
            student_id = rec.get('student_id')
            att_status = rec.get('status', 'PRESENT')
            confidence = rec.get('confidence', 1.0)

            student_user = CustomUser.objects.filter(id=student_id, role='STUDENT').first()
            if not student_user:
                continue

            filter_kwargs = {
                'student_id': student_id,
                'student_class_id': class_id,
                'subject_id': subject_id,
                'date': att_date,
                'session_slot': session_slot,
            }

            existing_log = AttendanceLog.objects.filter(**filter_kwargs).first()
            if existing_log:
                existing_log.status = att_status
                existing_log.verification_method = 'FACE_RECOGNITION'
                existing_log.confidence_score = confidence
                existing_log.save()
                updated_logs.append(existing_log.id)
            else:
                log = AttendanceLog.objects.create(
                    student=student_user,
                    student_class_id=class_id,
                    subject_id=subject_id,
                    session_slot=session_slot,
                    date=att_date,
                    status=att_status,
                    verification_method='FACE_RECOGNITION',
                    confidence_score=confidence
                )
                created_logs.append(log.id)

        # Broadcast real-time confirmation to connected students and faculty via WebSockets
        channel_layer = get_channel_layer()
        if channel_layer:
            subject = Subject.objects.filter(id=subject_id).first() if subject_id else None
            subject_name = subject.name if subject else "Class Session"
            subject_code = subject.code if subject else ""
            teacher_name = request.user.get_full_name() or request.user.username if request.user.is_authenticated else "Faculty"

            try:
                async_to_sync(channel_layer.group_send)(
                    'attendance_updates',
                    {
                        'type': 'attendance_confirmed',
                        'class_id': int(class_id),
                        'subject_name': subject_name,
                        'subject_code': subject_code,
                        'session_slot': session_slot,
                        'teacher_name': teacher_name,
                        'date': att_date,
                        'records': records
                    }
                )
            except Exception:
                pass

        return Response({
            'message': 'Attendance confirmed and saved successfully to database!',
            'created_records_count': len(created_logs),
            'updated_records_count': len(updated_logs),
            'session_slot': session_slot,
            'date': att_date
        }, status=status.HTTP_200_OK)


class TaskViewSet(viewsets.ModelViewSet):
    queryset = Task.objects.select_related('subject', 'student_class', 'assigned_by', 'assigned_to').prefetch_related('submissions').order_by('-created_at')
    serializer_class = TaskSerializer

    def get_permissions(self):
        if self.action in ('create', 'update', 'partial_update', 'destroy', 'roster'):
            return [IsTeacherOrAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        qs = Task.objects.select_related('subject', 'student_class', 'assigned_by', 'assigned_to').prefetch_related('submissions').order_by('-created_at')
        if not user or not user.is_authenticated:
            return qs.none()
        if is_admin_user(user):
            return qs
        if getattr(user, 'role', '') == 'TEACHER':
            return qs.filter(Q(assigned_by=user) | Q(subject__teacher=user)).distinct()
        class_filter = Q(student_class__isnull=True) & Q(subject__student_class_id=user.student_class_id)
        if user.student_class_id:
            general_scope = (
                Q(student_class__isnull=True)
                & Q(subject__isnull=True)
                & (
                    Q(assigned_by__role='ADMIN')
                    | Q(assigned_by__subjects_taught__student_class_id=user.student_class_id)
                    | Q(assigned_by__subjects_taught__isnull=True)
                )
            )
            class_filter = class_filter | general_scope | Q(student_class_id=user.student_class_id)
        else:
            class_filter = class_filter | (Q(student_class__isnull=True) & Q(subject__isnull=True))
        return qs.filter(Q(assigned_to=user) | (Q(assigned_to__isnull=True) & class_filter)).distinct()

    def perform_create(self, serializer):
        from rest_framework.exceptions import PermissionDenied
        user = self.request.user
        subj = serializer.validated_data.get('subject')
        stu_class = serializer.validated_data.get('student_class')
        if subj and not is_admin_user(user) and subj.teacher_id and subj.teacher_id != user.id:
            raise PermissionDenied('You can only create assignments for your own assigned subject.')
        if subj and not stu_class and subj.student_class_id:
            serializer.save(assigned_by=user, student_class=subj.student_class)
        else:
            serializer.save(assigned_by=user)

    @action(detail=True, methods=['get'], url_path='roster')
    def roster(self, request, pk=None):
        """Returns full target student roster merged with submissions for Teacher grading view."""
        from .serializers import get_target_students_queryset, SubmissionSerializer
        task = self.get_object()
        target_students = list(get_target_students_queryset(task).order_by('roll_number', 'username'))
        subs_by_student = {
            sub.student_id: sub
            for sub in task.submissions.select_related('student').all()
        }

        rows = []
        for stu in target_students:
            sub = subs_by_student.get(stu.id)
            if sub:
                sub_data = SubmissionSerializer(sub, context={'request': request}).data
                sub_data['submitted'] = True
                rows.append(sub_data)
            else:
                avatar_url = None
                if stu.profile_picture:
                    try:
                        avatar_url = stu.profile_picture.url
                    except Exception:
                        avatar_url = None
                rows.append({
                    'id': None,
                    'task': task.id,
                    'task_title': task.title,
                    'task_max_marks': task.max_marks,
                    'student': stu.id,
                    'student_name': stu.username,
                    'student_full_name': f"{stu.first_name} {stu.last_name}".strip() or stu.username,
                    'student_roll': stu.roll_number,
                    'student_avatar': avatar_url,
                    'submission_file': None,
                    'submission_file_url': None,
                    'submission_file_name': '',
                    'notes': '',
                    'submitted_at': None,
                    'evaluated_at': None,
                    'status': 'NOT_SUBMITTED',
                    'feedback': None,
                    'score': None,
                    'allow_resubmission': False,
                    'submitted': False,
                })

        return Response({
            'task': self.get_serializer(task).data,
            'roster': rows,
        }, status=status.HTTP_200_OK)


class SubmissionViewSet(viewsets.ModelViewSet):
    queryset = Submission.objects.select_related('task', 'student').all().order_by('-submitted_at')
    serializer_class = SubmissionSerializer

    def get_permissions(self):
        if self.action in ('update', 'partial_update', 'destroy', 'evaluate'):
            return [IsTeacherOrAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        qs = Submission.objects.select_related('task', 'task__subject', 'student').all().order_by('-submitted_at')
        if not user or not user.is_authenticated:
            return qs.none()
        if is_admin_user(user):
            return qs
        if getattr(user, 'role', '') == 'TEACHER':
            return qs.filter(Q(task__assigned_by=user) | Q(task__subject__teacher=user)).distinct()
        return qs.filter(student=user)

    def create(self, request, *args, **kwargs):
        task_id = request.data.get('task')
        student_user = request.user
        if is_teacher_or_admin(request.user) and request.data.get('student'):
            student_user = CustomUser.objects.filter(id=request.data.get('student')).first() or request.user

        existing = None
        if task_id:
            existing = Submission.objects.filter(task_id=task_id, student=student_user).first()

        if existing:
            if existing.status == 'APPROVED' and not existing.allow_resubmission and not is_teacher_or_admin(request.user):
                return Response(
                    {'error': 'This assignment has already been approved and cannot be overwritten unless resubmission is enabled.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            uploaded_file = request.FILES.get('submission_file')
            if uploaded_file:
                existing.submission_file = uploaded_file
            if 'notes' in request.data:
                existing.notes = (request.data.get('notes') or '').strip()
            existing.status = 'PENDING'
            existing.submitted_at = timezone.now()
            existing.evaluated_at = None
            existing.allow_resubmission = False
            existing.save()
            return Response(self.get_serializer(existing).data, status=status.HTTP_200_OK)

        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        if not is_teacher_or_admin(self.request.user):
            serializer.save(student=self.request.user)
        else:
            serializer.save()

    @action(detail=True, methods=['post', 'patch'], url_path='evaluate')
    def evaluate(self, request, pk=None):
        sub = self.get_object()
        decision = (request.data.get('status') or 'APPROVED').strip().upper()
        if decision not in ('APPROVED', 'REJECTED', 'PENDING'):
            return Response({'error': 'Invalid status decision.'}, status=status.HTTP_400_BAD_REQUEST)

        score_raw = request.data.get('score')
        if score_raw is not None and str(score_raw).strip() != '':
            try:
                score_val = float(score_raw)
                if score_val < 0 or score_val > float(sub.task.max_marks or 100):
                    return Response(
                        {'error': f'Score must be between 0 and {sub.task.max_marks}.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                sub.score = score_val
            except (ValueError, TypeError):
                return Response({'error': 'Invalid numeric score.'}, status=status.HTTP_400_BAD_REQUEST)

        if 'feedback' in request.data:
            sub.feedback = request.data.get('feedback')
        if 'allow_resubmission' in request.data:
            raw_resub = str(request.data.get('allow_resubmission')).lower()
            sub.allow_resubmission = raw_resub in ('true', '1', 'yes')
        elif decision == 'REJECTED':
            sub.allow_resubmission = True

        sub.status = decision
        sub.evaluated_at = timezone.now()
        sub.save()
        return Response(self.get_serializer(sub).data, status=status.HTTP_200_OK)


from django.http import HttpResponse, JsonResponse
from django.conf import settings
import os

def frontend_view(request):
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    frontend_path = os.path.join(base_dir, '..', 'frontend', 'app.html')
    if not os.path.exists(frontend_path):
        frontend_path = os.path.join(base_dir, '..', 'index.html')
    if os.path.exists(frontend_path):
        with open(frontend_path, 'r', encoding='utf-8') as f:
            return HttpResponse(f.read(), content_type='text/html')
    return HttpResponse("VeriFace AI Frontend app.html not found.", status=404)


def debug_engine(request):
    """
    Zero-guesswork AI & Biometric diagnostics endpoint for InsightFace (buffalo_l).
    Exposes runtime versions, ONNX Runtime providers, thresholds, and enrolled 512-D embeddings.
    """
    info = get_engine_diagnostics()
    info["registry"] = get_local_registry().get_stats()

    try:
        info["numpy_version"] = np.__version__
        try:
            import cv2
            info["cv2_version"] = cv2.__version__
        except ImportError:
            info["cv2_version"] = "not-installed (browser-only mode)"
        try:
            import insightface
            import onnxruntime
            info["insightface_version"] = getattr(insightface, '__version__', 'unknown')
            info["onnxruntime_version"] = getattr(onnxruntime, '__version__', 'unknown')
        except ImportError:
            info["insightface_version"] = "browser-only (onnxruntime-web)"
    except Exception as e:
        info["lib_error"] = str(e)

    info["db_engine"] = settings.DATABASES.get('default', {}).get('ENGINE', 'unknown')

    students = list(CustomUser.objects.filter(role__iexact='STUDENT'))
    info["total_students"] = len(students)

    student_rows = []
    student_vecs = {}
    for u in students:
        bank = _parse_embedding_bank(u.face_embedding)
        if not bank:
            bank = _parse_embedding_bank(get_local_registry().get_student_vectors(u.id))
        vec = bank[0] if bank else None
        pic_str = str(u.profile_picture) if u.profile_picture else ""
        student_rows.append({
            "id": u.id,
            "username": u.username,
            "roll": u.roll_number,
            "class_id": u.student_class_id,
            "has_embedding": bool(bank),
            "num_angles": len(bank),
            "dim": int(vec.shape[0]) if vec is not None else 0,
            "first3": [round(float(x), 4) for x in vec[:3]] if vec is not None else None,
            "profile_picture": pic_str,
        })
        if vec is not None and vec.shape[0] == FACE_EMBEDDING_DIM:
            student_vecs[u.username] = vec

    info["students"] = student_rows

    cross_sims = {}
    usernames = list(student_vecs.keys())
    for i in range(len(usernames)):
        for j in range(i + 1, len(usernames)):
            u1, u2 = usernames[i], usernames[j]
            sim = float(np.dot(student_vecs[u1], student_vecs[u2]))
            cross_sims[f"{u1}_vs_{u2}"] = round(sim, 4)
    info["cross_similarities"] = cross_sims

    return JsonResponse(info, json_dumps_params={'indent': 2})


def debug_face_trace(request):
    """
    Diagnostic endpoint tracing InsightFace (buffalo_l) detection on Ayush.jpeg at max_dim 1600 vs 800.
    """
    u = CustomUser.objects.filter(username="ayush_nyas").first()
    if not u:
        return JsonResponse({"error": "User ayush_nyas not found in database"}, status=404)

    candidates = [
        os.path.join(str(settings.MEDIA_ROOT), 'profiles', 'Ayush.jpeg'),
        os.path.join(str(settings.BASE_DIR), 'media', 'profiles', 'Ayush.jpeg'),
    ]
    path = next((c for c in candidates if os.path.exists(c)), None)
    if not path:
        return JsonResponse({"load_error": "Ayush.jpeg not found on disk."})

    raw = open(path, "rb").read()
    out = {
        "path": path,
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest()[:16],
        "numpy_version": np.__version__,
    }
    for max_dim in (1600, 800):
        img = decode_image_with_exif(raw, max_dim=max_dim)
        faces = analyze_faces(img, strict_quality=False) if img is not None else []
        out[f"max{max_dim}"] = {
            "shape": list(img.shape) if img is not None else None,
            "faces_insightface": len(faces),
            "det_score": faces[0]["det_score"] if faces else None,
            "box": faces[0]["bbox"] if faces else None,
        }
    return JsonResponse(out, json_dumps_params={'indent': 2})


def re_enroll_students_view(request):
    """
    Triggers full Supabase enrollment sync using InsightFace (buffalo_l).
    """
    from .supabase_enrollment import sync_enrollments_from_supabase
    report = sync_enrollments_from_supabase(force=True)
    return JsonResponse({"re_enrolled": report}, json_dumps_params={'indent': 2})




