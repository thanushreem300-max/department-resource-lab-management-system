from django.urls import path

from apps.users import views

app_name = 'users'

urlpatterns = [
    path('login/', views.DRLMSLoginView.as_view(), name='login'),
    path('logout/', views.DRLMSLogoutView.as_view(), name='logout'),
    path('password-change/', views.DRLMSPasswordChangeView.as_view(), name='password_change'),
    path('password-change/done/', views.DRLMSPasswordChangeDoneView.as_view(), name='password_change_done'),
    path('profile/', views.ProfileView.as_view(), name='profile'),
    path('manage/', views.UserDirectoryView.as_view(), name='user_list'),
    path('manage/create/', views.AdminUserCreateView.as_view(), name='user_create'),
    path('manage/<uuid:pk>/edit/', views.AdminUserUpdateView.as_view(), name='user_edit'),
]
