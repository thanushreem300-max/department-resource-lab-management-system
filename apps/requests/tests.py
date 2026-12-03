from django.apps import apps
from django.test import TestCase

from apps.maintenance.models import MaintenanceTicket
from apps.users.models import User


class BorrowingRemovalVerificationTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            username='rem_student',
            email='rem_student@college.edu',
            university_id='1BI22AI099',
            password='Password123!',
            role=User.Role.STUDENT,
            must_change_password=False,
        )

    def test_borrowing_models_and_fk_removed(self):
        requests_models = list(apps.get_app_config('requests').get_models())
        self.assertEqual(requests_models, [])
        field_names = {f.name for f in MaintenanceTicket._meta.get_fields()}
        self.assertNotIn('origin_return_record', field_names)

    def test_borrowing_routes_are_inaccessible(self):
        self.client.force_login(self.student)
        for path in ('/requests/', '/requests/new/', '/requests/my/', '/requests/admin/queue/'):
            self.assertEqual(self.client.get(path).status_code, 404)
