from django.urls import path

from apps.core import views

app_name = 'core'

urlpatterns = [
    path('dashboard/student/', views.StudentDashboardView.as_view(), name='student_dashboard'),
    path('dashboard/faculty/', views.FacultyDashboardView.as_view(), name='faculty_dashboard'),
    path('dashboard/lab-incharge/', views.LabInChargeDashboardView.as_view(), name='lab_incharge_dashboard'),
    path('dashboard/admin/', views.AdminDashboardView.as_view(), name='admin_dashboard'),
]
