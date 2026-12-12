from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserCreationForm, UserChangeForm
from django import forms
from .models import CustomUser, AttendanceLog, Task, Submission, StudentClass, Subject


@admin.register(StudentClass)
class StudentClassAdmin(admin.ModelAdmin):
    list_display = ('name', 'department')
    search_fields = ('name', 'department')


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ('name', 'code', 'student_class', 'teacher')
    list_filter = ('student_class', 'teacher')
    search_fields = ('name', 'code', 'teacher__username')


class MultipleFileInput(forms.FileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_clean = super().clean
        if isinstance(data, (list, tuple)):
            return [single_clean(d, initial) for d in data]
        return single_clean(data, initial)


class CustomUserCreationForm(UserCreationForm):
    face_photos = MultipleFileField(
        required=False,
        label="Multi-Angle Face Photos (1-5 photos)",
        help_text="Optional: Upload 1 to 5 photos from different angles (front, left, right). InsightFace (buffalo_l) will extract 512-D embeddings."
    )

    class Meta(UserCreationForm.Meta):
        model = CustomUser
        fields = (
            'username', 'first_name', 'last_name', 'email', 
            'role', 'department', 'roll_number', 'student_class', 'profile_picture'
        )


class CustomUserChangeForm(UserChangeForm):
    face_photos = MultipleFileField(
        required=False,
        label="Multi-Angle Face Photos (1-5 photos)",
        help_text="Upload 1 to 5 photos from different angles. InsightFace (buffalo_l) will extract 512-D embeddings."
    )

    class Meta(UserChangeForm.Meta):
        model = CustomUser
        fields = '__all__'


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    form = CustomUserChangeForm
    add_form = CustomUserCreationForm
    add_fieldsets = (
        ('Account Credentials', {
            'classes': ('wide',),
            'fields': ('username', 'password1', 'password2'),
        }),
        ('Personal Info', {
            'classes': ('wide',),
            'fields': ('first_name', 'last_name', 'email'),
        }),
        ('Smart Attendance Profile', {
            'classes': ('wide',),
            'fields': ('role', 'department', 'roll_number', 'student_class', 'profile_picture', 'face_photos'),
        }),
    )
    fieldsets = UserAdmin.fieldsets + (
        ('Smart Attendance Profile', {'fields': ('role', 'department', 'roll_number', 'student_class', 'profile_picture', 'face_photos', 'face_embedding')}),
    )
    readonly_fields = ('face_embedding',)
    list_display = ('username', 'first_name', 'last_name', 'role', 'department', 'roll_number', 'student_class', 'has_face_indexed', 'is_staff')
    list_filter = ('role', 'department', 'student_class', 'is_staff', 'is_active')
    search_fields = ('username', 'email', 'roll_number', 'first_name', 'last_name')

    @admin.display(boolean=True, description='Face 512-D Indexed')
    def has_face_indexed(self, obj):
        from .ai_engine import _parse_embedding_bank
        return bool(_parse_embedding_bank(obj.face_embedding))

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)

        import hashlib
        from .ai_engine import (
            DUPLICATE_SIMILARITY_THRESHOLD,
            FACE_EMBEDDING_DIM,
            MAX_EMBEDDINGS_PER_STUDENT,
            analyze_faces,
            decode_image_with_exif,
            select_diverse_embeddings,
        )
        from .face_registry import get_local_registry

        # 1. Process multiple face photos if uploaded
        uploaded_face_photos = request.FILES.getlist('face_photos')
        if uploaded_face_photos:
            try:
                candidate_templates = []
                for idx, p_file in enumerate(uploaded_face_photos):
                    if hasattr(p_file, 'seek'):
                        p_file.seek(0)
                    raw_bytes = p_file.read()
                    img = decode_image_with_exif(raw_bytes)
                    if img is not None:
                        faces = analyze_faces(img, strict_quality=True)
                        if len(faces) == 1:
                            f = faces[0]
                            candidate_templates.append({
                                'embedding': f['embedding'],
                                'det_score': f['det_score'],
                                'blur_score': f['blur_score'],
                                'face_width': f['face_width'],
                                'face_height': f['face_height'],
                                'quality_score': f['quality_score'],
                                'source_path': getattr(p_file, 'name', f'admin_{idx}.jpg'),
                                'image_sha256': hashlib.sha256(raw_bytes).hexdigest(),
                            })
                    if hasattr(p_file, 'seek'):
                        p_file.seek(0)

                if candidate_templates:
                    selected = select_diverse_embeddings(
                        candidate_templates,
                        max_count=MAX_EMBEDDINGS_PER_STUDENT,
                        dup_threshold=DUPLICATE_SIMILARITY_THRESHOLD,
                    )
                    obj.face_embedding = [t['embedding'] for t in selected]
                    if not obj.profile_picture:
                        obj.profile_picture = uploaded_face_photos[-1]
                    obj.save()
                    if obj.role == 'STUDENT':
                        reg = get_local_registry()
                        reg.upsert_student(
                            student_id=obj.id,
                            username=obj.username,
                            full_name=f"{obj.first_name} {obj.last_name}".strip() or obj.username,
                            roll_number=obj.roll_number,
                            class_id=obj.student_class_id,
                            profile_picture=getattr(obj.profile_picture, 'name', '') or '',
                            is_active=obj.is_active,
                        )
                        reg.replace_student_embeddings(obj.id, selected, expected_dim=FACE_EMBEDDING_DIM)
                    self.message_user(
                        request,
                        f"Extracted and indexed {len(selected)} InsightFace 512-D template(s) for {obj.username}."
                    )
                else:
                    self.message_user(
                        request,
                        "Note: No clear single face detected in the uploaded face photos.",
                        level=messages.WARNING
                    )
            except Exception as e:
                self.message_user(request, f"Face biometric processing notice: {e}", level=messages.WARNING)

        # 2. Re-extract from single profile_picture if uploaded/changed or missing valid 512-D embedding
        elif obj.profile_picture and (
            not self.has_face_indexed(obj) or 'profile_picture' in getattr(form, 'changed_data', [])
        ):
            try:
                img_bytes = None
                if 'profile_picture' in request.FILES:
                    f_obj = request.FILES['profile_picture']
                    if hasattr(f_obj, 'seek'):
                        f_obj.seek(0)
                    img_bytes = f_obj.read()
                    if hasattr(f_obj, 'seek'):
                        f_obj.seek(0)
                else:
                    with obj.profile_picture.open('rb') as f:
                        img_bytes = f.read()

                if img_bytes:
                    img = decode_image_with_exif(img_bytes)
                    if img is not None:
                        faces = analyze_faces(img, strict_quality=True)
                        if len(faces) == 1:
                            f = faces[0]
                            tpl = {
                                'embedding': f['embedding'],
                                'det_score': f['det_score'],
                                'blur_score': f['blur_score'],
                                'face_width': f['face_width'],
                                'face_height': f['face_height'],
                                'quality_score': f['quality_score'],
                                'source_path': getattr(obj.profile_picture, 'name', 'profile_picture'),
                                'image_sha256': hashlib.sha256(img_bytes).hexdigest(),
                            }
                            obj.face_embedding = [f['embedding']]
                            obj.save(update_fields=['face_embedding'])
                            if obj.role == 'STUDENT':
                                reg = get_local_registry()
                                reg.upsert_student(
                                    student_id=obj.id,
                                    username=obj.username,
                                    full_name=f"{obj.first_name} {obj.last_name}".strip() or obj.username,
                                    roll_number=obj.roll_number,
                                    class_id=obj.student_class_id,
                                    profile_picture=getattr(obj.profile_picture, 'name', '') or '',
                                    is_active=obj.is_active,
                                )
                                reg.replace_student_embeddings(obj.id, [tpl], expected_dim=FACE_EMBEDDING_DIM)
                            self.message_user(request, f"Extracted 512-D InsightFace biometrics from {obj.username}'s profile photo.")
                        else:
                            self.message_user(request, f"Note: No clear single face detected in {obj.username}'s profile photo. Face biometrics not indexed.", level=messages.WARNING)
            except Exception as e:
                self.message_user(request, f"Biometric processing notice: {e}", level=messages.WARNING)


@admin.register(AttendanceLog)
class AttendanceLogAdmin(admin.ModelAdmin):
    list_display = ('student', 'student_class', 'subject', 'session_slot', 'status', 'verification_method', 'confidence_score', 'date', 'timestamp')
    list_filter = ('status', 'verification_method', 'session_slot', 'student_class', 'subject', 'date')
    search_fields = ('student__username', 'student__roll_number')


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ('title', 'subject', 'student_class', 'assigned_by', 'assigned_to', 'max_marks', 'priority', 'status', 'deadline', 'created_at')
    list_filter = ('priority', 'status', 'subject', 'student_class', 'deadline')
    search_fields = ('title', 'description', 'assigned_by__username', 'assigned_to__username')


@admin.register(Submission)
class SubmissionAdmin(admin.ModelAdmin):
    list_display = ('task', 'student', 'status', 'score', 'allow_resubmission', 'submitted_at', 'evaluated_at')
    list_filter = ('status', 'allow_resubmission', 'submitted_at')
    search_fields = ('task__title', 'student__username', 'feedback')
