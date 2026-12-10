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
        help_text="Optional: Upload 1 to 5 photos from different angles (front, left, right). AI will compute the optimal 128-D centroid vector."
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
        help_text="Upload 1 to 5 photos from different angles. AI will calculate the optimal 128-D centroid vector."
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

    @admin.display(boolean=True, description='Face 128-D Indexed')
    def has_face_indexed(self, obj):
        return bool(obj.face_embedding)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)

        # 1. Process multiple face photos if uploaded
        uploaded_face_photos = request.FILES.getlist('face_photos')
        if uploaded_face_photos:
            try:
                import numpy as np
                from .ai_engine import decode_image_with_exif, generate_image_encodings
                valid_embeddings = []
                for p_file in uploaded_face_photos:
                    if hasattr(p_file, 'seek'):
                        p_file.seek(0)
                    img = decode_image_with_exif(p_file.read())
                    if img is not None:
                        encs = generate_image_encodings(img)
                        if encs:
                            primary_enc = max(encs, key=lambda e: e[0][2] * e[0][3])[1]
                            valid_embeddings.append(primary_enc)
                    if hasattr(p_file, 'seek'):
                        p_file.seek(0)

                if valid_embeddings:
                    avg_emb = np.mean(np.array(valid_embeddings, dtype=np.float32), axis=0)
                    norm = np.linalg.norm(avg_emb)
                    if norm > 0:
                        avg_emb = avg_emb / norm
                    all_embs = [e for e in valid_embeddings]
                    all_embs.append(avg_emb.tolist())
                    obj.face_embedding = all_embs
                    if not obj.profile_picture:
                        obj.profile_picture = uploaded_face_photos[-1]
                    obj.save()
                    self.message_user(
                        request,
                        f"Extracted and indexed {len(valid_embeddings)}-angle 128-D face biometrics for {obj.username}."
                    )
                else:
                    self.message_user(
                        request,
                        "Note: No clear face detected in the uploaded face photos.",
                        level=messages.WARNING
                    )
            except Exception as e:
                self.message_user(request, f"Face biometric processing notice: {e}", level=messages.WARNING)

        # 2. Re-extract from single profile_picture if uploaded/changed or missing face_embedding
        elif obj.profile_picture and (not obj.face_embedding or 'profile_picture' in getattr(form, 'changed_data', [])):
            try:
                from .ai_engine import decode_image_with_exif, generate_image_encodings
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
                        encs = generate_image_encodings(img)
                        if encs:
                            primary_enc = max(encs, key=lambda e: e[0][2] * e[0][3])[1]
                            obj.face_embedding = [primary_enc]
                            obj.save(update_fields=['face_embedding'])
                            self.message_user(request, f"Extracted 128-D face biometrics from {obj.username}'s profile photo.")
                        else:
                            self.message_user(request, f"Note: No clear face detected in {obj.username}'s profile photo. Face biometrics not indexed.", level=messages.WARNING)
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
