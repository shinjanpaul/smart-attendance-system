import cv2
import numpy as np
import io
from PIL import Image
from django.test import TestCase
from django.utils import timezone
from datetime import timedelta
from rest_framework.test import APIClient
from rest_framework import status
from .models import CustomUser, AttendanceLog, Task, Submission, StudentClass, Subject
from .ai_engine import (
    detect_all_faces, crop_and_preprocess_face, generate_embedding,
    euclidean_distance, match_face_to_students, process_classroom_photos
)


def create_synthetic_face_image(num_faces=1):
    """Utility helper to generate synthetic image with faces for unit testing"""
    img = np.zeros((480, 640, 3), dtype=np.uint8)
    img[:] = (30, 30, 45)

    centers = [(200, 240), (440, 240)] if num_faces == 2 else [(320, 240)]
    for i in range(min(num_faces, 2)):
        cx, cy = centers[i]
        # Draw face oval
        cv2.ellipse(img, (cx, cy), (80, 110), 0, 0, 360, (220, 220, 220), -1)
        # Eyes
        cv2.circle(img, (cx - 30, cy - 25), 10, (50, 50, 50), -1)
        cv2.circle(img, (cx + 30, cy - 25), 10, (50, 50, 50), -1)
        # Mouth
        cv2.ellipse(img, (cx, cy + 35), (30, 15), 0, 0, 180, (50, 50, 50), 3)

    _, encoded = cv2.imencode('.jpg', img)
    return encoded.tobytes()


class FaceRecognitionAIEngineTestCase(TestCase):
    def test_01_face_detection_single_face(self):
        img_bytes = create_synthetic_face_image(num_faces=1)
        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        faces = detect_all_faces(img)
        self.assertGreaterEqual(len(faces), 1)

    def test_02_face_detection_multiple_faces(self):
        img_bytes = create_synthetic_face_image(num_faces=2)
        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        faces = detect_all_faces(img)
        self.assertGreaterEqual(len(faces), 1)

    def test_03_no_face_image(self):
        blank = np.zeros((480, 640, 3), dtype=np.uint8)
        faces = detect_all_faces(blank)
        self.assertEqual(len(faces), 0)

    def test_04_invalid_image_handling(self):
        nparr = np.frombuffer(b"invalid_corrupt_data", np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        self.assertIsNone(img)

    def test_05_and_06_embedding_generation_dimension_and_format(self):
        img = np.zeros((160, 160, 3), dtype=np.uint8)
        emb = generate_embedding(img)
        self.assertEqual(len(emb), 128)
        self.assertIsInstance(emb[0], float)

    def test_07_same_person_matching(self):
        emb1 = [0.1] * 128
        emb2 = [0.1] * 128
        dist = euclidean_distance(emb1, emb2)
        self.assertAlmostEqual(dist, 0.0)

    def test_08_different_person_rejection(self):
        emb1 = [0.5] * 128
        emb2 = [-0.5] * 128
        dist = euclidean_distance(emb1, emb2)
        self.assertGreater(dist, 0.9)


from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.authtoken.models import Token


class AttendanceAPITestCase(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()

        # Create class and subjects
        self.class_csea = StudentClass.objects.create(name='CSE-A', department='Computer Science')
        self.class_it3 = StudentClass.objects.create(name='IT-3rd-Year', department='Information Technology')

        self.admin = CustomUser.objects.create_user(
            username='admin_test', password='StrongAdminPassword!1',
            role='ADMIN', is_staff=True, is_superuser=True,
        )
        self.teacher = CustomUser.objects.create_user(
            username='prof_test', password='StrongTeacherPassword!1',
            role='TEACHER', department='Computer Science', is_staff=True,
        )
        self.other_teacher = CustomUser.objects.create_user(
            username='prof_other', password='StrongTeacherPassword!2',
            role='TEACHER', department='Information Technology', is_staff=True,
        )

        self.subject = Subject.objects.create(
            name='Data Structures', code='CS301',
            student_class=self.class_csea, teacher=self.teacher,
        )
        self.other_subject = Subject.objects.create(
            name='Networks', code='IT501',
            student_class=self.class_it3, teacher=self.other_teacher,
        )

        # Create students in CSE-A
        dummy_emb = generate_embedding(np.zeros((160, 160, 3), dtype=np.uint8))
        self.student1 = CustomUser.objects.create_user(
            username='student1', role='STUDENT',
            roll_number='ROLL01', student_class=self.class_csea, face_embedding=dummy_emb
        )
        self.student1.set_unusable_password()
        self.student1.save()

        self.student2 = CustomUser.objects.create_user(
            username='student2', role='STUDENT',
            roll_number='ROLL02', student_class=self.class_csea, face_embedding=dummy_emb
        )
        self.student2.set_unusable_password()
        self.student2.save()

        # Student in another class (IT-3rd-Year)
        self.student_other = CustomUser.objects.create_user(
            username='student_other', role='STUDENT',
            roll_number='ROLL99', student_class=self.class_it3, face_embedding=dummy_emb
        )
        self.student_other.set_unusable_password()
        self.student_other.save()

        self.admin_token = Token.objects.create(user=self.admin)
        self.teacher_token = Token.objects.create(user=self.teacher)
        self.student_token = Token.objects.create(user=self.student1)

    def test_09_class_scoped_matching_api(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        res = self.client.get(f'/api/users/students/?class_id={self.class_csea.id}')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        student_ids = [s['id'] for s in res.data]
        self.assertIn(self.student1.id, student_ids)
        self.assertIn(self.student2.id, student_ids)
        self.assertNotIn(self.student_other.id, student_ids)
        # Ensure biometric embedding vector is never exposed on GET
        self.assertNotIn('face_embedding', res.data[0])
        self.assertIn('has_registered_face', res.data[0])

    def test_10_11_12_process_photos_multi_photo_and_session_slot(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        photo1 = io.BytesIO(create_synthetic_face_image(1))
        photo1.name = 'photo1.jpg'
        photo2 = io.BytesIO(create_synthetic_face_image(1))
        photo2.name = 'photo2.jpg'

        # Missing session_slot should fail with 400
        res_bad = self.client.post('/api/attendance/process-photos/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'photos': [photo1],
        }, format='multipart')
        self.assertEqual(res_bad.status_code, status.HTTP_400_BAD_REQUEST)

        photo1.seek(0)
        res = self.client.post('/api/attendance/process-photos/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_1',
            'photos': [photo1, photo2],
        }, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['total_photos_processed'], 2)
        self.assertEqual(res.data['session_slot'], 'SESSION_1')
        # Strict class scope: only CSE-A students appear in present/absent roster
        roster_ids = {s['id'] for s in res.data['present_students']} | {s['id'] for s in res.data['absent_students']}
        self.assertNotIn(self.student_other.id, roster_ids)

    def test_13_14_15_attendance_confirmation_and_multi_session_slots(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        today = str(timezone.now().date())
        payload_s1 = {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_1',
            'date': today,
            'records': [
                {'student_id': self.student1.id, 'status': 'PRESENT', 'confidence': 0.95},
                {'student_id': self.student2.id, 'status': 'ABSENT', 'confidence': 0.0},
            ]
        }
        res = self.client.post('/api/attendance/confirm/', payload_s1, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(AttendanceLog.objects.count(), 2)

        # Re-confirming same SESSION_1 updates existing records (no duplicates)
        res2 = self.client.post('/api/attendance/confirm/', payload_s1, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(AttendanceLog.objects.count(), 2)

        # Confirming SESSION_2 on same date preserves SESSION_1 and adds new slot
        payload_s2 = dict(payload_s1, session_slot='SESSION_2')
        res3 = self.client.post('/api/attendance/confirm/', payload_s2, format='json')
        self.assertEqual(res3.status_code, status.HTTP_200_OK)
        self.assertEqual(AttendanceLog.objects.count(), 4)

    def test_17_api_permissions_and_uniform_login(self):
        # 1. Unauthenticated requests rejected
        self.client.credentials()
        self.assertEqual(self.client.get('/api/users/').status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get('/api/attendance/').status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.post('/api/users/admin-create-user/', {}).status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Uniform login error for unknown user vs wrong password
        r_missing = self.client.post('/api/users/login/', {'username': 'nobody', 'password': 'x'}, format='json')
        r_wrong = self.client.post('/api/users/login/', {'username': 'prof_test', 'password': 'wrong'}, format='json')
        self.assertEqual(r_missing.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(r_wrong.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(r_missing.data['error'], r_wrong.data['error'])

        # 3. Valid teacher login returns Token
        r_ok = self.client.post('/api/users/login/', {'username': 'prof_test', 'password': 'StrongTeacherPassword!1'}, format='json')
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)
        self.assertIn('token', r_ok.data)

        # 4. Student can only see self in /api/users/ and cannot access admin/teacher endpoints
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.student_token.key}')
        r_stu_users = self.client.get('/api/users/')
        self.assertEqual(r_stu_users.status_code, status.HTTP_200_OK)
        self.assertEqual([u['id'] for u in r_stu_users.data], [self.student1.id])
        self.assertEqual(self.client.post('/api/users/admin-create-user/', {'username': 'x'}).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post('/api/attendance/confirm/', {}).status_code, status.HTTP_403_FORBIDDEN)

        # 5. Teacher cannot scan/confirm another teacher's subject or call admin-create-user
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        self.assertEqual(self.client.post('/api/users/admin-create-user/', {'username': 'x'}).status_code, status.HTTP_403_FORBIDDEN)
        r_forbidden_subj = self.client.post('/api/attendance/confirm/', {
            'class_id': self.class_it3.id,
            'subject_id': self.other_subject.id,
            'session_slot': 'SESSION_1',
            'records': [{'student_id': self.student_other.id, 'status': 'PRESENT'}],
        }, format='json')
        self.assertEqual(r_forbidden_subj.status_code, status.HTTP_403_FORBIDDEN)

        # 6. Admin can create & update students cleanly (and UnboundLocalError bug is gone)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.admin_token.key}')
        r_create = self.client.post('/api/users/admin-create-user/', {
            'role': 'STUDENT',
            'username': 'new_student_1',
            'first_name': 'New',
            'last_name': 'Student',
            'roll_number': 'IT999',
            'student_class_id': self.class_csea.id,
        })
        self.assertEqual(r_create.status_code, status.HTTP_201_CREATED)
        created_stu = CustomUser.objects.get(username='new_student_1')
        self.assertFalse(created_stu.has_usable_password())

        r_upd_admin = self.client.post(f'/api/users/{self.admin.id}/admin-update-user/', {
            'username': self.admin.username,
            'first_name': 'Master',
        })
        self.assertEqual(r_upd_admin.status_code, status.HTTP_200_OK)

    @override_settings(DEBUG=False)
    def test_18_debug_routes_blocked_when_debug_false(self):
        from django.urls import clear_url_caches
        import importlib
        import core.urls
        import smart_attendance.urls
        importlib.reload(core.urls)
        importlib.reload(smart_attendance.urls)
        clear_url_caches()
        res = self.client.get('/api/debug/engine/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_19_real_classroom_photo_class_scoped_matching_and_biometric_login(self):
        from pathlib import Path
        from .ai_engine import decode_image_with_exif, generate_image_encodings

        ayush_path = Path(__file__).resolve().parent.parent / 'media' / 'profiles' / 'Ayush.jpeg'
        if not ayush_path.exists():
            self.skipTest('Sample student photo Ayush.jpeg not present on disk')

        raw_bytes = ayush_path.read_bytes()
        img = decode_image_with_exif(raw_bytes)
        encs = generate_image_encodings(img)
        self.assertTrue(encs, 'Expected at least 1 real face encoding in Ayush.jpeg')
        ayush_vec = encs[0][1]
        self.assertEqual(len(ayush_vec), 128)

        # Enroll Ayush in CSE-A and also test a clone vector placed in IT-3rd-Year (different class)
        self.student1.face_embedding = [ayush_vec]
        self.student1.save(update_fields=['face_embedding'])
        self.student_other.face_embedding = [ayush_vec]
        self.student_other.save(update_fields=['face_embedding'])

        # 1. Class-scoped scan for CSE-A matches student1 ONLY (never student_other)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        photo_file = SimpleUploadedFile('classroom.jpg', raw_bytes, content_type='image/jpeg')
        res = self.client.post('/api/attendance/process-photos/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_1',
            'photos': [photo_file],
        }, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        present_ids = [s['id'] for s in res.data['present_students']]
        self.assertIn(self.student1.id, present_ids)
        self.assertNotIn(self.student_other.id, present_ids)

        # 2. Student biometric login succeeds with roll_number + matching photo and rejects mismatched student
        self.client.credentials()
        selfie = SimpleUploadedFile('selfie.jpg', raw_bytes, content_type='image/jpeg')
        r_bio_ok = self.client.post('/api/users/student-biometric-login/', {
            'roll_number': self.student1.roll_number,
            'photo': selfie,
        }, format='multipart')
        self.assertEqual(r_bio_ok.status_code, status.HTTP_200_OK)
        self.assertIn('token', r_bio_ok.data)

        selfie2 = SimpleUploadedFile('selfie2.jpg', raw_bytes, content_type='image/jpeg')
        r_bio_fail = self.client.post('/api/users/student-biometric-login/', {
            'roll_number': self.student2.roll_number,
            'photo': selfie2,
        }, format='multipart')
        self.assertEqual(r_bio_fail.status_code, status.HTTP_401_UNAUTHORIZED)

        selfie3 = SimpleUploadedFile('selfie3.jpg', raw_bytes, content_type='image/jpeg')
        r_bio_missing = self.client.post('/api/users/student-biometric-login/', {
            'roll_number': 'NONEXISTENT_ROLL',
            'photo': selfie3,
        }, format='multipart')
        self.assertEqual(r_bio_missing.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_20_admin_photo_upload_and_supabase_storage_backend(self):
        import json
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from .admin import CustomUserAdmin, CustomUserChangeForm
        from .supabase_storage import SupabasePrivateStorage

        ayush_path = Path(__file__).resolve().parent.parent / 'media' / 'profiles' / 'Ayush.jpeg'
        if not ayush_path.exists():
            self.skipTest('Sample student photo Ayush.jpeg not present on disk')
        raw_bytes = ayush_path.read_bytes()

        # Verify SupabasePrivateStorage uploads privately and generates signed URLs without exposing key
        called_requests = []

        def fake_urlopen(req, timeout=15):
            called_requests.append((req.get_method(), req.full_url, dict(req.header_items())))
            mock_resp = MagicMock()
            mock_resp.status = 200
            if '/object/sign/' in req.full_url:
                mock_resp.read.return_value = json.dumps({
                    'signedURL': '/object/sign/student-profiles/profiles/Ayush.jpeg?token=signed-demo-ttl'
                }).encode('utf-8')
            else:
                mock_resp.read.return_value = b'{}'
            mock_resp.__enter__ = MagicMock(return_value=mock_resp)
            mock_resp.__exit__ = MagicMock(return_value=False)
            return mock_resp

        with override_settings(
            SUPABASE_URL='https://demo.supabase.co',
            SUPABASE_SERVICE_ROLE_KEY='test-service-role-secret',
            SUPABASE_STORAGE_BUCKET='student-profiles',
            SUPABASE_SIGNED_URL_TTL=300,
        ):
            storage = SupabasePrivateStorage()
            with patch('urllib.request.urlopen', side_effect=fake_urlopen):
                saved_name = storage._save('profiles/Ayush.jpeg', SimpleUploadedFile('Ayush.jpeg', raw_bytes))
                signed_url = storage.url(saved_name)

            self.assertEqual(saved_name, 'profiles/Ayush.jpeg')
            self.assertIn('/storage/v1/object/sign/student-profiles/profiles/Ayush.jpeg?token=signed-demo-ttl', signed_url)
            self.assertNotIn('test-service-role-secret', signed_url)
            self.assertEqual(called_requests[0][0], 'POST')
            self.assertIn('/storage/v1/object/student-profiles/profiles/Ayush.jpeg', called_requests[0][1])

        # Verify CustomUserAdmin.save_model updates student profile_picture and face_embedding
        rf = RequestFactory()
        upload = SimpleUploadedFile('Ayush.jpeg', raw_bytes, content_type='image/jpeg')
        req = rf.post('/admin/core/customuser/')
        req.user = self.admin
        req._messages = MagicMock()
        req.FILES.setlist('face_photos', [upload])

        stu = CustomUser.objects.create_user(
            username='admin_upload_stu',
            role='STUDENT',
            roll_number='IT888',
            student_class=self.class_csea,
        )
        stu.set_unusable_password()
        stu.save()

        user_admin = CustomUserAdmin(CustomUser, AdminSite())
        form = CustomUserChangeForm(instance=stu)
        user_admin.save_model(req, stu, form, change=True)
        stu.refresh_from_db()
        self.assertTrue(bool(stu.profile_picture))
        self.assertIsInstance(stu.face_embedding, list)
        self.assertGreaterEqual(len(stu.face_embedding), 2)  # raw angle + normalized centroid

    def test_21_student_photo_source_camera_max3_and_upload_embeddings(self):
        from pathlib import Path
        ayush_path = Path(__file__).resolve().parent.parent / 'media' / 'profiles' / 'Ayush.jpeg'
        if not ayush_path.exists():
            self.skipTest("Sample real face image Ayush.jpeg not found.")
        raw_bytes = ayush_path.read_bytes()

        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.admin_token.key}')

        # 1. Camera snap mode with 4 photos MUST fail cleanly (max 3 allowed)
        four_snaps = [SimpleUploadedFile(f'snap_{i}.jpg', raw_bytes, content_type='image/jpeg') for i in range(4)]
        r_over = self.client.post('/api/users/admin-create-user/', {
            'role': 'STUDENT',
            'username': 'cam_over_limit',
            'roll_number': 'IT901',
            'student_class_id': self.class_csea.id,
            'photo_source': 'camera',
            'photos': four_snaps,
        })
        self.assertEqual(r_over.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(CustomUser.objects.filter(username='cam_over_limit').exists())

        # 2. Camera snap mode with 3 real face snaps succeeds & builds 3 angles + centroid (4 vectors)
        three_snaps = [SimpleUploadedFile(f'snap_{i}.jpg', raw_bytes, content_type='image/jpeg') for i in range(3)]
        r_cam_ok = self.client.post('/api/users/admin-create-user/', {
            'role': 'STUDENT',
            'username': 'cam_3_snaps',
            'roll_number': 'IT902',
            'student_class_id': self.class_csea.id,
            'photo_source': 'camera',
            'photos': three_snaps,
        })
        self.assertEqual(r_cam_ok.status_code, status.HTTP_201_CREATED)
        cam_stu = CustomUser.objects.get(username='cam_3_snaps')
        self.assertEqual(len(cam_stu.face_embedding), 4)

        # 3. Upload from storage mode still allows up to 5 photos via admin-update-user
        five_uploads = [SimpleUploadedFile(f'up_{i}.jpg', raw_bytes, content_type='image/jpeg') for i in range(5)]
        r_up_ok = self.client.post(f'/api/users/{cam_stu.id}/admin-update-user/', {
            'photo_source': 'upload',
            'photos': five_uploads,
        })
        self.assertEqual(r_up_ok.status_code, status.HTTP_200_OK)
        cam_stu.refresh_from_db()
        self.assertEqual(len(cam_stu.face_embedding), 6)  # 5 angles + 1 centroid

        # 4. Faceless blank image returns 400 cleanly instead of silently saving empty embedding
        buf = io.BytesIO()
        Image.new('RGB', (200, 200), (240, 240, 240)).save(buf, format='JPEG')
        blank_file = SimpleUploadedFile('blank.jpg', buf.getvalue(), content_type='image/jpeg')
        r_blank = self.client.post('/api/users/admin-create-user/', {
            'role': 'STUDENT',
            'username': 'faceless_stu',
            'roll_number': 'IT903',
            'student_class_id': self.class_csea.id,
            'photo_source': 'camera',
            'photos': [blank_file],
        })
        self.assertEqual(r_blank.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(CustomUser.objects.filter(username='faceless_stu').exists())

    def test_22_kiosk_1by1_check_in_and_deduplication(self):
        from pathlib import Path
        ayush_path = Path(__file__).resolve().parent.parent / 'media' / 'profiles' / 'Ayush.jpeg'
        if not ayush_path.exists():
            self.skipTest("Sample real face image Ayush.jpeg not found.")
        raw_bytes = ayush_path.read_bytes()

        # Enroll student1 with real face Ayush.jpeg
        from .ai_engine import decode_image_with_exif, generate_image_encodings
        img = decode_image_with_exif(raw_bytes)
        encs = generate_image_encodings(img)
        if not encs:
            self.skipTest("No face detected in Ayush.jpeg.")
        self.student1.face_embedding = [encs[0][1]]
        self.student1.save(update_fields=['face_embedding'])

        # 1. Student cannot call kiosk-check-in (403)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.student_token.key}')
        r_stu_denied = self.client.post('/api/attendance/kiosk-check-in/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_2',
            'photo': SimpleUploadedFile('kiosk.jpg', raw_bytes, content_type='image/jpeg'),
        })
        self.assertEqual(r_stu_denied.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Assigned teacher checks in student via 1-by-1 kiosk frame
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        r1 = self.client.post('/api/attendance/kiosk-check-in/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_2',
            'photo': SimpleUploadedFile('kiosk1.jpg', raw_bytes, content_type='image/jpeg'),
        })
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertTrue(r1.data['matched'])
        self.assertFalse(r1.data['matches'][0]['already_marked'])
        self.assertEqual(r1.data['matches'][0]['student_id'], self.student1.id)

        # 3. Same student walks past again -> already_marked=True and still 1 DB row
        r2 = self.client.post('/api/attendance/kiosk-check-in/', {
            'class_id': self.class_csea.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_2',
            'photo': SimpleUploadedFile('kiosk2.jpg', raw_bytes, content_type='image/jpeg'),
        })
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertTrue(r2.data['matched'])
        self.assertTrue(r2.data['matches'][0]['already_marked'])
        self.assertEqual(
            AttendanceLog.objects.filter(
                student=self.student1, subject=self.subject, session_slot='SESSION_2'
            ).count(),
            1,
        )

        # 4. Wrong class scope does NOT match student1 from class_csea
        self.student_other.face_embedding = None
        self.student_other.save(update_fields=['face_embedding'])
        r_wrong_cls = self.client.post('/api/attendance/kiosk-check-in/', {
            'class_id': self.class_it3.id,
            'subject_id': self.subject.id,
            'session_slot': 'SESSION_2',
            'photo': SimpleUploadedFile('kiosk3.jpg', raw_bytes, content_type='image/jpeg'),
        })
        self.assertEqual(r_wrong_cls.status_code, status.HTTP_200_OK)
        self.assertFalse(r_wrong_cls.data['matched'])

    def test_23_productivity_tasks_submissions_and_evaluation(self):
        from django.utils import timezone
        from datetime import timedelta

        # 1. Student cannot create assignment (403)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.student_token.key}')
        r_stu_create = self.client.post('/api/tasks/', {
            'title': 'Unauthorized Task',
            'description': 'Should fail',
            'deadline': (timezone.now() + timedelta(days=3)).isoformat(),
        })
        self.assertEqual(r_stu_create.status_code, status.HTTP_403_FORBIDDEN)

        # 2. Teacher creates cohort assignment with Question Paper PDF
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        qpaper = SimpleUploadedFile('raft_questions.pdf', b'%PDF-1.4 sample paper', content_type='application/pdf')
        r_task = self.client.post('/api/tasks/', {
            'title': 'Consensus Protocols & Raft',
            'description': 'Implement leader election and log replication.',
            'subject': self.subject.id,
            'student_class': self.class_csea.id,
            'max_marks': 20,
            'priority': 'HIGH',
            'deadline': (timezone.now() + timedelta(days=5)).isoformat(),
            'question_paper': qpaper,
        }, format='multipart')
        self.assertEqual(r_task.status_code, status.HTTP_201_CREATED)
        task_id = r_task.data['id']
        self.assertEqual(r_task.data['assigned_by'], self.teacher.id)
        self.assertEqual(r_task.data['stats']['total_assigned'], 2)  # student1 + student2 in CSE-A

        # 3. Other-class student does NOT see CSE-A cohort task
        other_token, _ = Token.objects.get_or_create(user=self.student_other)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {other_token.key}')
        r_other_list = self.client.get('/api/tasks/')
        self.assertEqual(r_other_list.status_code, status.HTTP_200_OK)
        self.assertNotIn(task_id, [t['id'] for t in r_other_list.data])

        # 4. Target student sees task and uploads submission (+ notes)
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.student_token.key}')
        r_stu_list = self.client.get('/api/tasks/')
        self.assertIn(task_id, [t['id'] for t in r_stu_list.data])

        ans1 = SimpleUploadedFile('student1_raft.pdf', b'%PDF-1.4 answer v1', content_type='application/pdf')
        r_sub = self.client.post('/api/submissions/', {
            'task': task_id,
            'submission_file': ans1,
            'notes': 'Included state machine diagram.',
        }, format='multipart')
        self.assertEqual(r_sub.status_code, status.HTTP_201_CREATED)
        sub_id = r_sub.data['id']

        # Student cannot call teacher roster or evaluate (403)
        self.assertEqual(self.client.get(f'/api/tasks/{task_id}/roster/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(f'/api/submissions/{sub_id}/evaluate/', {'status': 'APPROVED', 'score': 20}).status_code, status.HTTP_403_FORBIDDEN)

        # 5. Teacher fetches full roster (1 submitted, 1 not submitted) and grades submission
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.teacher_token.key}')
        r_roster = self.client.get(f'/api/tasks/{task_id}/roster/')
        self.assertEqual(r_roster.status_code, status.HTTP_200_OK)
        self.assertEqual(len(r_roster.data['roster']), 2)
        statuses = {row['student']: row['status'] for row in r_roster.data['roster']}
        self.assertEqual(statuses[self.student1.id], 'PENDING')
        self.assertEqual(statuses[self.student2.id], 'NOT_SUBMITTED')

        r_eval = self.client.post(f'/api/submissions/{sub_id}/evaluate/', {
            'status': 'APPROVED',
            'score': 18,
            'feedback': 'Clear Raft safety proof.',
            'allow_resubmission': False,
        }, format='json')
        self.assertEqual(r_eval.status_code, status.HTTP_200_OK)
        self.assertEqual(r_eval.data['status'], 'APPROVED')
        self.assertEqual(r_eval.data['score'], 18.0)

        # 6. Approved submission rejects overwrite when allow_resubmission=False
        self.client.credentials(HTTP_AUTHORIZATION=f'Token {self.student_token.key}')
        ans2 = SimpleUploadedFile('student1_raft_v2.pdf', b'%PDF-1.4 answer v2', content_type='application/pdf')
        r_sub_locked = self.client.post('/api/submissions/', {
            'task': task_id,
            'submission_file': ans2,
        }, format='multipart')
        self.assertEqual(r_sub_locked.status_code, status.HTTP_400_BAD_REQUEST)

        # Student sees evaluated score inside my_submission
        r_stu_after = self.client.get(f'/api/tasks/{task_id}/')
        self.assertEqual(r_stu_after.status_code, status.HTTP_200_OK)
        self.assertEqual(r_stu_after.data['my_submission']['score'], 18.0)
        self.assertEqual(r_stu_after.data['my_submission']['feedback'], 'Clear Raft safety proof.')

    def test_24_student_biometric_kiosk_throttle_allows_continuous_retries(self):
        from django.core.cache import cache
        cache.clear()
        self.client.credentials()

        # 8 rapid biometric kiosk attempts must NOT hit the 5/min password throttle (HTTP 429)
        for _ in range(8):
            r = self.client.post('/api/users/student-biometric-login/', {
                'roll_number': 'UNKNOWN_ROLL',
            })
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)

        # Meanwhile password login stays protected at 5/minute and throttles on the 6th attempt
        for i in range(6):
            r_pwd = self.client.post('/api/users/login/', {
                'username': 'teacher1',
                'password': 'wrong-password',
            }, format='json')
            if i < 5:
                self.assertEqual(r_pwd.status_code, status.HTTP_401_UNAUTHORIZED)
            else:
                self.assertEqual(r_pwd.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_25_yunet_libfacedetection_replaces_dlib_hog_with_no_fallback(self):
        from pathlib import Path
        from unittest.mock import patch
        from core.ai_engine import (
            YUNET_MODEL_PATH,
            decode_image_with_exif,
            detect_all_faces,
            generate_image_encodings,
        )

        self.assertTrue(Path(YUNET_MODEL_PATH).exists())
        ayush_path = Path(__file__).resolve().parent.parent / 'media' / 'profiles' / 'Ayush.jpeg'
        if not ayush_path.exists():
            self.skipTest("Sample real face image Ayush.jpeg not found.")

        img = decode_image_with_exif(ayush_path.read_bytes(), max_dim=640)
        with patch('face_recognition.face_locations', side_effect=AssertionError("dlib HOG fallback must not be called")), \
             patch('cv2.CascadeClassifier', create=True, side_effect=AssertionError("Haar fallback must not be called")):
            bboxes = detect_all_faces(img)
            self.assertEqual(len(bboxes), 1)
            encs = generate_image_encodings(img, fast_mode=True)
            self.assertEqual(len(encs), 1)
            self.assertEqual(len(encs[0][1]), 128)


from channels.testing import WebsocketCommunicator
from core.consumers import AttendanceConsumer
from channels.layers import get_channel_layer

class AttendanceWebSocketTestCase(TestCase):
    async def test_16_websocket_connection_and_scan_progress_broadcast(self):
        communicator = WebsocketCommunicator(AttendanceConsumer.as_asgi(), "/ws/attendance/")
        connected, _ = await communicator.connect()
        self.assertTrue(connected)

        # 1. Connection established message received
        init_msg = await communicator.receive_json_from()
        self.assertEqual(init_msg['type'], 'connection_established')

        # 2. Simulate broadcast to attendance_updates group
        channel_layer = get_channel_layer()
        await channel_layer.group_send(
            'attendance_updates',
            {
                'type': 'scan_progress',
                'current': 2,
                'total': 4,
                'percentage': 50,
                'faces_detected': 3,
                'message': 'Scanning Photo 2/4 (50%) — 3 faces detected'
            }
        )
        progress_msg = await communicator.receive_json_from()
        self.assertEqual(progress_msg['type'], 'scan_progress')
        self.assertEqual(progress_msg['current'], 2)
        self.assertEqual(progress_msg['percentage'], 50)

        # 3. Simulate attendance confirmed broadcast
        await channel_layer.group_send(
            'attendance_updates',
            {
                'type': 'attendance_confirmed',
                'class_id': 1,
                'subject_name': 'Data Structures',
                'subject_code': 'CS301',
                'teacher_name': 'Prof. Test',
                'date': '2026-10-19',
                'records': [{'student_id': 10, 'status': 'PRESENT', 'confidence': 0.98}]
            }
        )
        conf_msg = await communicator.receive_json_from()
        self.assertEqual(conf_msg['type'], 'attendance_confirmed')
        self.assertEqual(conf_msg['subject_name'], 'Data Structures')

        await communicator.disconnect()

