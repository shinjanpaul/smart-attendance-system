import cv2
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
    detect_all_faces, crop_and_preprocess_face, generate_embedding,
    generate_image_encodings, process_classroom_photos,
    decode_image_with_exif, ensure_8bit_rgb, euclidean_distance, MATCH_THRESHOLD
)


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
        if self.action == 'register_face':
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
        photo = request.FILES.get('photo') or (request.FILES.getlist('photos')[:1] or [None])[0]

        if (not roll_number and not username) or not photo:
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
        if not student or not student.face_embedding:
            return Response({'error': 'Biometric verification failed.'}, status=status.HTTP_401_UNAUTHORIZED)

        img = decode_image_with_exif(photo.read(), max_dim=640)
        if img is None:
            return Response({'error': 'Biometric verification failed.', 'reason': 'invalid_image'}, status=status.HTTP_401_UNAUTHORIZED)

        encs = generate_image_encodings(img, fast_mode=True)
        if not encs:
            return Response({'error': 'Biometric verification failed.', 'reason': 'no_face'}, status=status.HTTP_401_UNAUTHORIZED)

        probe_vec = max(encs, key=lambda e: e[0][2] * e[0][3])[1]
        stored = student.face_embedding
        vectors = stored if (isinstance(stored, list) and stored and isinstance(stored[0], list)) else [stored]
        best_dist = min(euclidean_distance(probe_vec, v) for v in vectors if isinstance(v, list) and len(v) == len(probe_vec))

        if best_dist >= MATCH_THRESHOLD:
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
    def _apply_student_face_photos(user, photos, photo_source='upload'):
        """
        Extracts 128-D multi-angle face embeddings and assigns profile_picture.
        Enforces max 3 photos for live camera snaps and max 5 for file uploads.
        """
        if not photos:
            return None

        source = (photo_source or 'upload').strip().lower()
        max_photos = 3 if source == 'camera' else 5
        if len(photos) > max_photos:
            mode_label = 'live camera snap mode' if source == 'camera' else 'file upload mode'
            return Response(
                {'error': f"Maximum {max_photos} face photos allowed in {mode_label}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_embeddings = []
        best_pic_file = None
        for p_file in photos:
            try:
                p_bytes = p_file.read()
                img = decode_image_with_exif(p_bytes)
                if img is None:
                    continue
                encs = generate_image_encodings(img)
                if encs and len(encs) > 0:
                    primary_enc = max(encs, key=lambda e: e[0][2] * e[0][3])[1]
                    valid_embeddings.append(primary_enc)
                    best_pic_file = p_file
            except Exception as e:
                print(f"[AI Admin] Photo processing note: {e}")

        if not valid_embeddings:
            return Response(
                {'error': 'No clear face detected in the provided photo(s). Please capture or upload clear, well-lit face photos.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if best_pic_file is not None and hasattr(best_pic_file, 'seek'):
            best_pic_file.seek(0)
        user.profile_picture = best_pic_file

        avg_emb = np.mean(np.array(valid_embeddings, dtype=np.float32), axis=0)
        norm = np.linalg.norm(avg_emb)
        if norm > 0:
            avg_emb = avg_emb / norm
        # Multi-angle biometric bank: store all individual angles + centroid
        all_embs = [e for e in valid_embeddings]
        all_embs.append(avg_emb.tolist())
        user.face_embedding = all_embs
        return None

    @action(detail=False, methods=['post'], url_path='admin-create-user')
    def admin_create_user(self, request):
        role = request.data.get('role', 'STUDENT').upper()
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

        if roll_number and CustomUser.objects.filter(roll_number__iexact=roll_number).exists():
            return Response({'error': f"Student with roll number '{roll_number}' already exists."}, status=status.HTTP_400_BAD_REQUEST)

        user = CustomUser(
            username=username,
            first_name=first_name,
            last_name=last_name,
            email=email,
            role=role,
            department=department,
            roll_number=roll_number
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
        else: # STUDENT
            user.set_unusable_password()
            if student_class_id:
                try:
                    user.student_class_id = int(student_class_id)
                except (ValueError, TypeError):
                    pass
            if not user.student_class:
                default_class = StudentClass.objects.filter(name__icontains='B.Tech IT').first()
                user.student_class = default_class

        photo_err = self._apply_student_face_photos(user, photos, photo_source=photo_source)
        if photo_err is not None:
            return photo_err

        user.save()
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
        username = request.data.get('username', '').strip()
        roll_number = request.data.get('roll_number', '').strip()
        photos = request.FILES.getlist('photos') or request.FILES.getlist('photo')
        photo_source = request.data.get('photo_source', 'upload')

        if username:
            user = CustomUser.objects.filter(username__iexact=username).first()
        if not user and roll_number:
            user = CustomUser.objects.filter(roll_number__iexact=roll_number).first()
        if not user:
            user = self.get_object()

        role = request.data.get('role', '').upper()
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
            user.roll_number = roll_number.strip() or None
        if student_class_id is not None and user.role == 'STUDENT':
            try:
                user.student_class_id = int(student_class_id)
            except (ValueError, TypeError):
                pass

        if password and str(password).strip():
            user.set_password(str(password).strip())

        photo_err = self._apply_student_face_photos(user, photos, photo_source=photo_source)
        if photo_err is not None:
            return photo_err

        user.save()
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
        user = request.user
        if not is_teacher_or_admin(user):
            students = CustomUser.objects.filter(id=user.id, role='STUDENT')
        else:
            students = CustomUser.objects.filter(role='STUDENT')
            if class_id:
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
        photos = request.FILES.getlist('photos') or request.FILES.getlist('photo')

        if raw_embedding:
            try:
                if isinstance(raw_embedding, str):
                    import json
                    raw_embedding = json.loads(raw_embedding)
            except Exception:
                pass

            existing = student.face_embedding or []
            if isinstance(existing, list) and len(existing) > 0 and isinstance(existing[0], list):
                existing.append(raw_embedding)
            elif isinstance(existing, list) and len(existing) == 128:
                existing = [existing, raw_embedding]
            else:
                existing = [raw_embedding]

            student.face_embedding = existing
            student.save()
            return Response({
                'message': f"Successfully linked camera face vector to {student.username}!",
                'student_id': student.id,
                'has_registered_face': True,
                'user': self.get_serializer(student).data,
                'angles_enrolled': len(existing)
            }, status=status.HTTP_200_OK)

        if not photos:
            return Response({'error': 'No photo uploaded. Please provide photo file(s) or embedding.'}, status=status.HTTP_400_BAD_REQUEST)

        valid_embeddings = []
        last_photo_file = photos[-1]

        for p_file in photos:
            photo_bytes = p_file.read()
            img = decode_image_with_exif(photo_bytes)
            if img is None:
                continue

            encs = generate_image_encodings(img)
            if encs and len(encs) > 0:
                primary_enc = max(encs, key=lambda e: e[0][2] * e[0][3])[1]
                valid_embeddings.append(primary_enc)

        if not valid_embeddings:
            return Response({'error': 'No valid face detected in any of the uploaded registration photos.'}, status=status.HTTP_400_BAD_REQUEST)

        # Compute L2-normalized master centroid embedding across all registration photos
        avg_emb = np.mean(np.array(valid_embeddings, dtype=np.float32), axis=0)
        norm = np.linalg.norm(avg_emb)
        if norm > 0:
            avg_emb = avg_emb / norm

        # Multi-angle biometric bank: store all individual angles + centroid
        all_embs = [e for e in valid_embeddings]
        all_embs.append(avg_emb.tolist())
        student.face_embedding = all_embs
        student.profile_picture = last_photo_file
        student.save()

        return Response({
            'message': f'Face embedding successfully registered for {student.username} using {len(valid_embeddings)} photo(s)!',
            'student_id': student.id,
            'has_registered_face': True,
            'user': self.get_serializer(student).data,
            'photos_processed': len(valid_embeddings),
            'angles_enrolled': len(all_embs)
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
        Detects face(s) in the live camera frame, matches strictly within the selected class,
        upserts PRESENT AttendanceLog for the active session_slot, and returns immediate feedback.
        """
        from .ai_engine import decode_image_with_exif, generate_image_encodings, match_face_to_students

        clean_class_id, clean_subject_id, session_slot, err_resp = self._resolve_attendance_scope(request)
        if err_resp is not None:
            return err_resp

        photo = request.FILES.get('photo') or (request.FILES.getlist('photos')[0] if request.FILES.getlist('photos') else None)
        if not photo:
            return Response({'error': 'A camera frame image is required.'}, status=status.HTTP_400_BAD_REQUEST)

        students_qs = CustomUser.objects.filter(role='STUDENT')
        match_candidates = list(students_qs.filter(student_class_id=clean_class_id) if clean_class_id else students_qs)

        img = decode_image_with_exif(photo.read(), max_dim=640)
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

        for bbox, vec in encs:
            best_stu, dist, conf, closest_stu, _ = match_face_to_students(vec, match_candidates)
            if best_stu and best_stu.id not in seen_ids:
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
                    existing_log.confidence_score = max(float(existing_log.confidence_score or 0.0), float(conf))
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
                        confidence_score=float(conf),
                    )
                full_name = best_stu.get_full_name() or best_stu.username
                matches.append({
                    'student_id': best_stu.id,
                    'username': best_stu.username,
                    'name': full_name,
                    'roll_number': best_stu.roll_number or '',
                    'confidence': round(float(conf), 4),
                    'distance': dist,
                    'already_marked': already_marked,
                })
            elif closest_stu and not closest_hint:
                closest_hint = closest_stu.get_full_name() or closest_stu.username

        return Response({
            'matched': len(matches) > 0,
            'faces_detected': len(encs),
            'matches': matches,
            'closest_hint': closest_hint,
            'session_slot': session_slot,
            'date': str(today),
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='process-photos')
    def process_photos(self, request):
        try:
            photos = request.FILES.getlist('photos')
            clean_class_id, clean_subject_id, session_slot, err_resp = self._resolve_attendance_scope(request)
            if err_resp is not None:
                return err_resp

            if not photos:
                return Response({'error': 'At least one photo file is required for AI attendance scanning.'}, status=status.HTTP_400_BAD_REQUEST)

            # 1. Fetch class-scoped enrolled students strictly from the unified database
            students_qs = CustomUser.objects.filter(role='STUDENT')
            if clean_class_id:
                match_candidates = list(students_qs.filter(student_class_id=clean_class_id))
            else:
                match_candidates = list(students_qs)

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
                    time.sleep(0.3)

            photo_bytes_list = [p.read() for p in photos]
            draft_result = process_classroom_photos(
                photo_bytes_list,
                match_candidates,
                progress_callback=ws_progress_callback
            )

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
        if is_teacher_or_admin(user):
            return qs
        class_filter = Q(student_class__isnull=True) & (Q(subject__isnull=True) | Q(subject__student_class_id=user.student_class_id))
        if user.student_class_id:
            class_filter = class_filter | Q(student_class_id=user.student_class_id)
        return qs.filter(Q(assigned_to=user) | (Q(assigned_to__isnull=True) & class_filter))

    def perform_create(self, serializer):
        serializer.save(assigned_by=self.request.user)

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
        qs = Submission.objects.select_related('task', 'student').all().order_by('-submitted_at')
        if not user or not user.is_authenticated:
            return qs.none()
        if is_teacher_or_admin(user):
            return qs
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
    Zero-guesswork AI & Biometric diagnostics endpoint.
    Exposes live versions of dlib, face_recognition, threshold, and enrolled embeddings.
    """
    info = {
        "threshold_env": os.getenv("FACE_MATCH_THRESHOLD"),
        "active_threshold": MATCH_THRESHOLD,
    }

    # 1. Check AI Libraries
    try:
        import numpy as np
        info["numpy_version"] = np.__version__
    except Exception as e:
        info["numpy_error"] = str(e)

    try:
        import dlib
        info["dlib_version"] = dlib.__version__
    except Exception as e:
        info["dlib_error"] = str(e)

    try:
        import face_recognition
        info["face_recognition_status"] = "ok"
        info["face_recognition_version"] = getattr(face_recognition, '__version__', 'unknown')
    except Exception as e:
        info["face_recognition_error"] = str(e)

    try:
        import cv2
        info["cv2_version"] = cv2.__version__
    except Exception as e:
        info["cv2_error"] = str(e)

    # 2. Check Database Engine & Users
    info["db_engine"] = settings.DATABASES.get('default', {}).get('ENGINE', 'unknown')

    from .models import CustomUser
    students = list(CustomUser.objects.filter(role__iexact='STUDENT'))
    info["total_students"] = len(students)

    def _get_primary_vec(emb):
        if not emb:
            return None
        if isinstance(emb, list) and len(emb) > 0:
            if isinstance(emb[0], list):
                return emb[0]
            return emb
        return None

    student_rows = []
    student_vecs = {}
    for u in students:
        emb = u.face_embedding
        vec = _get_primary_vec(emb)
        num_angles = len(emb) if (isinstance(emb, list) and len(emb) > 0 and isinstance(emb[0], list)) else (1 if emb else 0)

        # Check profile pic on disk
        pic_str = str(u.profile_picture) if u.profile_picture else ""
        pic_exists = False
        if pic_str:
            clean_pic = pic_str.replace('\\', '/').lstrip('/')
            cand_paths = [
                os.path.join(str(settings.MEDIA_ROOT), clean_pic),
                os.path.join(str(settings.MEDIA_ROOT), 'profiles', os.path.basename(clean_pic)),
                os.path.join(str(settings.BASE_DIR), 'media', clean_pic),
                os.path.join(str(settings.BASE_DIR), 'media', 'profiles', os.path.basename(clean_pic)),
                os.path.join('/app', 'media', clean_pic),
                os.path.join('/app', 'media', 'profiles', os.path.basename(clean_pic)),
            ]
            pic_exists = any(os.path.exists(p) for p in cand_paths)

        student_rows.append({
            "id": u.id,
            "username": u.username,
            "roll": u.roll_number,
            "class_id": u.student_class_id,
            "has_embedding": bool(emb),
            "num_angles": num_angles,
            "dim": len(vec) if vec else 0,
            "first3": [round(float(x), 4) for x in vec[:3]] if vec else None,
            "profile_picture": pic_str,
            "profile_picture_exists": pic_exists,
        })
        if vec and len(vec) == 128:
            student_vecs[u.username] = np.array(vec, dtype=np.float32)

    info["students"] = student_rows

    # 3. Cross-distances between enrolled students
    cross_dists = {}
    usernames = list(student_vecs.keys())
    for i in range(len(usernames)):
        for j in range(i + 1, len(usernames)):
            u1, u2 = usernames[i], usernames[j]
            d = float(np.linalg.norm(student_vecs[u1] - student_vecs[u2]))
            cross_dists[f"{u1}_vs_{u2}"] = round(d, 4)
    info["cross_distances"] = cross_dists

    # 4. In-depth on-the-fly extraction test & trace for Ayush.jpeg
    ayush_trace = {}
    try:
        cand_paths = [
            os.path.join(str(settings.MEDIA_ROOT), 'profiles', 'Ayush.jpeg'),
            os.path.join(str(settings.MEDIA_ROOT), 'profiles', 'ayush.jpeg'),
            os.path.join(str(settings.MEDIA_ROOT), 'Ayush.jpeg'),
            os.path.join(str(settings.BASE_DIR), 'media', 'profiles', 'Ayush.jpeg'),
            os.path.join('/app', 'media', 'profiles', 'Ayush.jpeg'),
        ]
        found_cand = None
        for p in cand_paths:
            if os.path.exists(p):
                found_cand = p
                break
        ayush_trace["checked_paths"] = cand_paths
        ayush_trace["found_cand_path"] = found_cand

        if found_cand:
            ayush_trace["file_size_bytes"] = os.path.getsize(found_cand)
            with open(found_cand, 'rb') as f:
                b = f.read()

            from .ai_engine import decode_image_with_exif
            img = decode_image_with_exif(b, max_dim=800)
            ayush_trace["decoded_img_shape"] = list(img.shape) if img is not None else None
            ayush_trace["decoded_img_dtype"] = str(img.dtype) if img is not None else None
            ayush_trace["decoded_img_c_contiguous"] = bool(img.flags['C_CONTIGUOUS']) if img is not None else None

            import face_recognition
            locs0 = face_recognition.face_locations(img, number_of_times_to_upsample=0)
            ayush_trace["dlib_locs_upsample_0"] = locs0
            locs1 = face_recognition.face_locations(img, number_of_times_to_upsample=1)
            ayush_trace["dlib_locs_upsample_1"] = locs1

            target_locs = locs0 if locs0 else locs1
            if target_locs:
                encs = face_recognition.face_encodings(img, known_face_locations=target_locs)
                ayush_trace["encodings_len"] = len(encs)
                if encs:
                    fresh_ayush_vec = encs[0].astype(np.float32).tolist()
                    info["ayush_file_extraction"] = "SUCCESS"
                    info["ayush_file_first3"] = [round(float(x), 4) for x in fresh_ayush_vec[:3]]
                    if "ayush_nyas" in student_vecs:
                        d = float(np.linalg.norm(student_vecs["ayush_nyas"] - np.array(fresh_ayush_vec, dtype=np.float32)))
                        info["ayush_stored_vs_file_distance"] = round(d, 4)
                        info["ayush_matches_self"] = (d < MATCH_THRESHOLD)
            else:
                info["ayush_file_extraction"] = "FAILED (no face detected by dlib)"
        else:
            info["ayush_file_extraction"] = "FAILED (file not found on disk)"
    except Exception as e_tr:
        ayush_trace["trace_exception"] = str(e_tr)
        import traceback
        ayush_trace["traceback"] = traceback.format_exc()
        info["ayush_file_extraction"] = f"EXCEPTION: {e_tr}"

    info["ayush_trace"] = ayush_trace

    return JsonResponse(info, json_dumps_params={'indent': 2})


import hashlib
from PIL import Image, ImageOps

try:
    import resource
    def rss_mb(): return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
except ImportError:  # Windows
    def rss_mb(): return None

def debug_face_trace(request):
    """
    Claude diagnostic: inspects exact file on disk, sha256 hash, PIL decode,
    and face_locations at max_dim 1600 vs 800 with peak RSS memory usage.
    """
    from .models import CustomUser
    u = CustomUser.objects.filter(username="ayush_nyas").first()
    if not u:
        return JsonResponse({"error": "User ayush_nyas not found in database"}, status=404)
    out = {}
    path = None
    try:
        try:
            path = u.profile_picture.path
        except Exception:
            path = None
        if not path or not os.path.exists(path):
            candidates = [
                os.path.join(str(settings.MEDIA_ROOT), 'profiles', 'Ayush.jpeg'),
                os.path.join(str(settings.MEDIA_ROOT), 'profiles', 'ayush.jpeg'),
                os.path.join(str(settings.BASE_DIR), 'media', 'profiles', 'Ayush.jpeg'),
                os.path.join('/app', 'media', 'profiles', 'Ayush.jpeg'),
            ]
            for c in candidates:
                if os.path.exists(c):
                    path = c
                    break
        if not path or not os.path.exists(path):
            out["load_error"] = "File not found on disk."
            return JsonResponse(out)

        raw = open(path, "rb").read()
        out.update(path=path, size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()[:16])
        out["numpy_version"] = np.__version__
        img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
        out["pil_size"] = img.size
    except Exception as e:
        out["load_error"] = repr(e)
        return JsonResponse(out)

    import face_recognition
    for max_dim in (1600, 800):
        try:
            im = img.copy()
            im.thumbnail((max_dim, max_dim))
            arr = np.ascontiguousarray(np.array(im), dtype=np.uint8)
            arr = ensure_8bit_rgb(arr)
            boxes1 = face_recognition.face_locations(arr, number_of_times_to_upsample=1)
            boxes0 = face_recognition.face_locations(arr, number_of_times_to_upsample=0)
            out[f"max{max_dim}"] = {
                "shape": list(arr.shape),
                "faces_upsample1": len(boxes1),
                "faces_upsample0": len(boxes0),
                "box": boxes1[0] if boxes1 else (boxes0[0] if boxes0 else None)
            }
        except Exception as e:
            out[f"max{max_dim}"] = {"error": repr(e)}
        out[f"max{max_dim}_peak_rss_mb"] = rss_mb()
    return JsonResponse(out, json_dumps_params={'indent': 2})


def re_enroll_students_view(request):
    """
    Re-extracts pure 128-D face embeddings from original on-disk profile photos
    for all students, replacing collapsed/synthetic baseline embeddings.
    """
    from .models import CustomUser
    import face_recognition
    from PIL import Image, ImageOps

    results = {}
    students_config = [
        ('shinjan_paul', ['profiles/ShinjanPaul.jpeg', 'ShinjanPaul.jpeg']),
        ('ayush_nyas', ['profiles/Ayush.jpeg', 'Ayush.jpeg']),
        ('biswajit_sinha', ['profiles/4.jpeg', '4.jpeg']),
        ('Sourjya_Saha', ['profiles/Sourjya4_AoHEmsE.jpeg', 'Sourjya4_AoHEmsE.jpeg']),
    ]

    for uname, rel_candidates in students_config:
        st = CustomUser.objects.filter(username__iexact=uname).first()
        if not st:
            continue

        found_file = None
        for rel in rel_candidates:
            cand_paths = [
                os.path.join(str(settings.MEDIA_ROOT), rel),
                os.path.join(str(settings.MEDIA_ROOT), 'profiles', os.path.basename(rel)),
                os.path.join(str(settings.BASE_DIR), 'media', rel),
                os.path.join(str(settings.BASE_DIR), 'media', 'profiles', os.path.basename(rel)),
                os.path.join('/app', 'media', rel),
                os.path.join('/app', 'media', 'profiles', os.path.basename(rel)),
            ]
            for c in cand_paths:
                if os.path.exists(c):
                    found_file = c
                    break
            if found_file:
                break

        if not found_file:
            results[uname] = "File not found on disk"
            continue

        try:
            pil_img = ImageOps.exif_transpose(Image.open(found_file)).convert("RGB")
            pil_img.thumbnail((800, 800))
            arr = np.ascontiguousarray(np.array(pil_img), dtype=np.uint8)
            arr = ensure_8bit_rgb(arr)
            locs = face_recognition.face_locations(arr, number_of_times_to_upsample=0)
            if not locs:
                locs = face_recognition.face_locations(arr, number_of_times_to_upsample=1)
            if locs:
                encs = face_recognition.face_encodings(arr, known_face_locations=locs)
                if encs:
                    clean_vec = encs[0].astype(np.float32).tolist()
                    st.face_embedding = [clean_vec]
                    st.save(update_fields=['face_embedding'])
                    results[uname] = {
                        "status": "SUCCESS",
                        "first3": [round(float(x), 4) for x in clean_vec[:3]],
                        "file": os.path.basename(found_file)
                    }
                else:
                    results[uname] = "No encoding generated"
            else:
                results[uname] = "No face located in photo"
        except Exception as e:
            results[uname] = f"Error: {e}"

    # Hammad has no profile picture: clear embedding so it doesn't falsely mirror Shinjan
    st_hammad = CustomUser.objects.filter(username__iexact='hammad_akhter').first()
    if st_hammad:
        st_hammad.face_embedding = None
        st_hammad.save(update_fields=['face_embedding'])
        results['hammad_akhter'] = "Cleared collapsed embedding (no photo registered)"

    return JsonResponse({"re_enrolled": results}, json_dumps_params={'indent': 2})




