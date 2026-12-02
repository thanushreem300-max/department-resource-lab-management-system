from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.core.exceptions import MultipleObjectsReturned

UserModel = get_user_model()


class UniversityIDBackend(ModelBackend):
    """Authenticate users using their College USN / Employee ID (university_id) and password."""

    def authenticate(self, request, username=None, password=None, university_id=None, **kwargs):
        if university_id is None or password is None:
            return None

        lookup = university_id.strip()
        if not lookup:
            return None

        user = None
        try:
            user = UserModel.objects.get(university_id=lookup)
        except UserModel.DoesNotExist:
            try:
                user = UserModel.objects.get(university_id__iexact=lookup)
            except (UserModel.DoesNotExist, MultipleObjectsReturned):
                # Mitigate timing attacks when user is not found
                UserModel().set_password(password)
                return None

        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None
