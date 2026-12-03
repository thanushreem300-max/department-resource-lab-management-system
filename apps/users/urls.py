from django.urls import path

from apps.users import views
from apps.users.models import User

app_name = 'users'

urlpatterns = [
    path('login/', views.DRLMSLoginView.as_view(), name='login'),
    path(
        'login/student/',
        views.DRLMSLoginView.as_view(
            portal_role=User.Role.STUDENT,
            portal_title='Student / Research Scholar Portal',
            portal_subtitle='Sign in with your College USN to browse lab resources and report or track lab problems.',
            portal_icon='bi-mortarboard-fill',
        ),
        name='login_student',
    ),
    path(
        'login/faculty/',
        views.DRLMSLoginView.as_view(
            portal_role=User.Role.FACULTY,
            portal_title='Faculty Portal',
            portal_subtitle='Sign in with your Faculty ID to view department laboratories and lab problem reports.',
            portal_icon='bi-person-workspace',
        ),
        name='login_faculty',
    ),
    path(
        'login/lab-incharge/',
        views.DRLMSLoginView.as_view(
            portal_role=User.Role.LAB_INCHARGE,
            portal_title='Lab In-Charge Portal',
            portal_subtitle='Sign in with your Staff ID to manage assigned laboratories, inventory, and lab complaints.',
            portal_icon='bi-tools',
        ),
        name='login_lab_incharge',
    ),
    path(
        'login/admin/',
        views.DRLMSLoginView.as_view(
            portal_role=User.Role.ADMIN,
            portal_title='Admin Portal',
            portal_subtitle='Sign in with your Administrator ID to manage users, inventory, labs, and monitor complaints.',
            portal_icon='bi-shield-lock-fill',
        ),
        name='login_admin',
    ),
    path('logout/', views.DRLMSLogoutView.as_view(), name='logout'),
    path('password-change/', views.DRLMSPasswordChangeView.as_view(), name='password_change'),
    path('password-change/done/', views.DRLMSPasswordChangeDoneView.as_view(), name='password_change_done'),
    path('profile/', views.ProfileView.as_view(), name='profile'),
    path('manage/', views.UserDirectoryView.as_view(), name='user_list'),
    path('manage/create/', views.AdminUserCreateView.as_view(), name='user_create'),
    path('manage/<uuid:pk>/edit/', views.AdminUserUpdateView.as_view(), name='user_edit'),
]
