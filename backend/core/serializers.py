import os
from django.utils import timezone
from rest_framework import serializers
from .models import CustomUser, AttendanceLog, Task, Submission, StudentClass, Subject


def _safe_file_url(file_field, request=None):
    if not file_field or not getattr(file_field, 'name', ''):
        return None
    try:
        url = file_field.url
        if request and url and url.startswith('/'):
            return request.build_absolute_uri(url)
        return url
    except Exception:
        return None


def get_target_students_queryset(task):
    """Returns enrolled students targeted by a Task based on assigned_to, student_class, or subject."""
    qs = CustomUser.objects.filter(role='STUDENT', is_active=True)
    if task.assigned_to_id:
        return qs.filter(id=task.assigned_to_id)
    if task.student_class_id:
        return qs.filter(student_class_id=task.student_class_id)
    if task.subject_id and getattr(task.subject, 'student_class_id', None):
        return qs.filter(student_class_id=task.subject.student_class_id)
    return qs

class StudentClassSerializer(serializers.ModelSerializer):
    class Meta:
        model = StudentClass
        fields = ['id', 'name', 'department']


class SubjectSerializer(serializers.ModelSerializer):
    student_class_name = serializers.ReadOnlyField(source='student_class.name')
    teacher_name = serializers.SerializerMethodField()

    class Meta:
        model = Subject
        fields = ['id', 'name', 'code', 'student_class', 'student_class_name', 'teacher', 'teacher_name']

    def get_teacher_name(self, obj):
        if not obj.teacher:
            return None
        full = f"{obj.teacher.first_name} {obj.teacher.last_name}".strip()
        return full or obj.teacher.username


class UserSerializer(serializers.ModelSerializer):
    student_class_name = serializers.ReadOnlyField(source='student_class.name')
    has_registered_face = serializers.SerializerMethodField()
    attendance_stats = serializers.SerializerMethodField()
    assigned_subjects = serializers.SerializerMethodField()

    class Meta:
        model = CustomUser
        fields = [
            'id', 'username', 'email', 'first_name', 'last_name', 'role',
            'department', 'roll_number', 'student_class', 'student_class_name',
            'assigned_subjects', 'has_registered_face', 'face_embedding',
            'profile_picture', 'attendance_stats', 'password'
        ]
        extra_kwargs = {
            'password': {'write_only': True, 'required': False},
            'face_embedding': {'write_only': True, 'required': False}
        }

    def create(self, validated_data):
        password = validated_data.pop('password', None)
        user = super().create(validated_data)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        user = super().update(instance, validated_data)
        if password:
            user.set_password(password)
            user.save()
        return user

    def get_assigned_subjects(self, obj):
        if getattr(obj, 'role', '') != 'TEACHER':
            return []
        return [
            {
                'id': s.id,
                'code': s.code,
                'name': s.name,
                'student_class': s.student_class_id,
                'student_class_name': s.student_class.name if s.student_class else None,
            }
            for s in obj.subjects_taught.select_related('student_class').all().order_by('code', 'id')
        ]

    def get_has_registered_face(self, obj):
        from .ai_engine import _parse_embedding_bank
        if _parse_embedding_bank(obj.face_embedding):
            return True
        from .face_registry import get_local_registry
        return bool(get_local_registry().get_student_vectors(obj.id))

    def get_attendance_stats(self, obj):
        if obj.role != 'STUDENT':
            return None

        all_logs = list(obj.attendance_logs.select_related('subject').all())
        overall_total = len(all_logs)
        overall_present = sum(1 for log in all_logs if log.status == 'PRESENT')
        overall_absent = overall_total - overall_present
        overall_pct = round((overall_present / overall_total) * 100.0, 1) if overall_total > 0 else 0.0

        # Subject-wise breakdown for each professor's course
        by_subject = {}
        if obj.student_class:
            for subj in obj.student_class.subjects.all():
                key = f"{subj.code} - {subj.name}"
                by_subject[key] = {
                    'subject_id': subj.id,
                    'code': subj.code,
                    'name': subj.name,
                    'total': 0,
                    'present': 0,
                    'percentage': 0.0
                }

        for log in all_logs:
            subj_name = log.subject.name if log.subject else 'General Lecture'
            subj_code = log.subject.code if log.subject else 'GEN'
            key = f"{subj_code} - {subj_name}"
            if key not in by_subject:
                by_subject[key] = {
                    'subject_id': log.subject_id,
                    'code': subj_code,
                    'name': subj_name,
                    'total': 0,
                    'present': 0,
                    'percentage': 0.0
                }
            by_subject[key]['total'] += 1
            if log.status == 'PRESENT':
                by_subject[key]['present'] += 1
            by_subject[key]['percentage'] = round(
                (by_subject[key]['present'] / by_subject[key]['total']) * 100.0, 1
            ) if by_subject[key]['total'] > 0 else 0.0

        # If ?subject_id= is supplied in the request (or serializer context), return course-scoped top-level counts
        scoped_subj_id = self.context.get('subject_id')
        if scoped_subj_id is None:
            request = self.context.get('request')
            raw_subj = request.query_params.get('subject_id') if request else None
            if raw_subj and str(raw_subj).lower() not in ('undefined', 'null', '', 'none'):
                try:
                    scoped_subj_id = int(raw_subj)
                except (ValueError, TypeError):
                    scoped_subj_id = None

        if scoped_subj_id is not None:
            scoped_logs = [log for log in all_logs if log.subject_id == scoped_subj_id]
            total_sessions = len(scoped_logs)
            present_sessions = sum(1 for log in scoped_logs if log.status == 'PRESENT')
            absent_sessions = total_sessions - present_sessions
            percentage = round((present_sessions / total_sessions) * 100.0, 1) if total_sessions > 0 else 0.0
        else:
            total_sessions = overall_total
            present_sessions = overall_present
            absent_sessions = overall_absent
            percentage = overall_pct

        return {
            'total_days': total_sessions,
            'present_days': present_sessions,
            'absent_days': absent_sessions,
            'percentage': percentage,
            'overall_total_days': overall_total,
            'overall_present_days': overall_present,
            'overall_percentage': overall_pct,
            'scoped_subject_id': scoped_subj_id,
            'by_subject': by_subject
        }


class AttendanceLogSerializer(serializers.ModelSerializer):
    student_name = serializers.ReadOnlyField(source='student.username')
    student_full_name = serializers.SerializerMethodField()
    student_roll = serializers.ReadOnlyField(source='student.roll_number')
    class_name = serializers.ReadOnlyField(source='student_class.name')
    subject_name = serializers.ReadOnlyField(source='subject.name')
    subject_code = serializers.ReadOnlyField(source='subject.code')

    class Meta:
        model = AttendanceLog
        fields = [
            'id', 'student', 'student_name', 'student_full_name', 'student_roll',
            'student_class', 'class_name', 'subject', 'subject_name', 'subject_code',
            'session_slot', 'date', 'timestamp', 'status', 'verification_method',
            'confidence_score', 'snapshot'
        ]

    def get_student_full_name(self, obj):
        return f"{obj.student.first_name} {obj.student.last_name}".strip() or obj.student.username


class SubmissionSerializer(serializers.ModelSerializer):
    student_name = serializers.ReadOnlyField(source='student.username')
    student_full_name = serializers.SerializerMethodField()
    student_roll = serializers.ReadOnlyField(source='student.roll_number')
    student_avatar = serializers.SerializerMethodField()
    task_title = serializers.ReadOnlyField(source='task.title')
    task_max_marks = serializers.ReadOnlyField(source='task.max_marks')
    submission_file_url = serializers.SerializerMethodField()
    submission_file_name = serializers.SerializerMethodField()

    class Meta:
        model = Submission
        fields = [
            'id', 'task', 'task_title', 'task_max_marks',
            'student', 'student_name', 'student_full_name', 'student_roll', 'student_avatar',
            'submission_file', 'submission_file_url', 'submission_file_name',
            'notes', 'submitted_at', 'evaluated_at', 'status', 'feedback', 'score', 'allow_resubmission',
        ]
        extra_kwargs = {
            'student': {'required': False},
        }
        read_only_fields = ('submitted_at', 'evaluated_at')

    def get_student_full_name(self, obj):
        return f"{obj.student.first_name} {obj.student.last_name}".strip() or obj.student.username

    def get_student_avatar(self, obj):
        return _safe_file_url(obj.student.profile_picture, self.context.get('request'))

    def get_submission_file_url(self, obj):
        return _safe_file_url(obj.submission_file, self.context.get('request'))

    def get_submission_file_name(self, obj):
        return os.path.basename(obj.submission_file.name) if (obj.submission_file and obj.submission_file.name) else ''


class TaskSerializer(serializers.ModelSerializer):
    assigned_by_name = serializers.ReadOnlyField(source='assigned_by.username')
    assigned_by_full_name = serializers.SerializerMethodField()
    assigned_to_name = serializers.ReadOnlyField(source='assigned_to.username', default="All Students")
    assigned_to_full_name = serializers.SerializerMethodField()
    subject_code = serializers.ReadOnlyField(source='subject.code')
    subject_name = serializers.ReadOnlyField(source='subject.name')
    student_class_name = serializers.ReadOnlyField(source='student_class.name')
    question_paper_url = serializers.SerializerMethodField()
    question_paper_name = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    stats = serializers.SerializerMethodField()
    my_submission = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            'id', 'title', 'description',
            'subject', 'subject_code', 'subject_name',
            'student_class', 'student_class_name',
            'assigned_by', 'assigned_by_name', 'assigned_by_full_name',
            'assigned_to', 'assigned_to_name', 'assigned_to_full_name',
            'question_paper', 'question_paper_url', 'question_paper_name',
            'max_marks', 'deadline', 'priority', 'status', 'created_at',
            'is_overdue', 'stats', 'my_submission',
        ]
        extra_kwargs = {
            'assigned_by': {'required': False},
        }

    def get_assigned_by_full_name(self, obj):
        if not obj.assigned_by:
            return ''
        return f"{obj.assigned_by.first_name} {obj.assigned_by.last_name}".strip() or obj.assigned_by.username

    def get_assigned_to_full_name(self, obj):
        if not obj.assigned_to:
            return obj.student_class.name if obj.student_class else 'All Students'
        return f"{obj.assigned_to.first_name} {obj.assigned_to.last_name}".strip() or obj.assigned_to.username

    def get_question_paper_url(self, obj):
        return _safe_file_url(obj.question_paper, self.context.get('request'))

    def get_question_paper_name(self, obj):
        return os.path.basename(obj.question_paper.name) if (obj.question_paper and obj.question_paper.name) else ''

    def get_is_overdue(self, obj):
        return bool(obj.deadline and obj.deadline < timezone.now() and obj.status != 'COMPLETED')

    def get_stats(self, obj):
        target_ids = set(get_target_students_queryset(obj).values_list('id', flat=True))
        subs = list(obj.submissions.all())
        sub_map = {s.student_id: s for s in subs if s.student_id in target_ids or not target_ids}
        total_assigned = len(target_ids)
        submitted_count = len(sub_map)
        pending_eval_count = sum(1 for s in sub_map.values() if s.status == 'PENDING')
        evaluated_count = sum(1 for s in sub_map.values() if s.status in ('APPROVED', 'REJECTED'))
        scored = [s.score for s in sub_map.values() if s.score is not None]
        avg_score = round(sum(scored) / len(scored), 1) if scored else None
        return {
            'total_assigned': total_assigned,
            'submitted': submitted_count,
            'not_submitted': max(0, total_assigned - submitted_count),
            'pending_eval': pending_eval_count,
            'evaluated': evaluated_count,
            'avg_score': avg_score,
        }

    def get_my_submission(self, obj):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or getattr(user, 'role', '') != 'STUDENT':
            return None
        sub = obj.submissions.filter(student_id=user.id).first()
        if not sub:
            return None
        return SubmissionSerializer(sub, context={'request': request}).data
