from rest_framework import permissions


def is_admin_user(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or getattr(user, 'role', '') == 'ADMIN')
    )


def is_teacher_or_admin(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or getattr(user, 'role', '') in ('ADMIN', 'TEACHER'))
    )


class IsAdminRole(permissions.BasePermission):
    """Allows access strictly to ADMIN / superuser accounts."""

    def has_permission(self, request, view):
        return is_admin_user(request.user)


class IsTeacherOrAdmin(permissions.BasePermission):
    """Allows access strictly to TEACHER or ADMIN accounts."""

    def has_permission(self, request, view):
        return is_teacher_or_admin(request.user)


class IsAdminOrReadOnly(permissions.BasePermission):
    """Authenticated read-only access; ADMIN required for writes."""

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return is_admin_user(request.user)
