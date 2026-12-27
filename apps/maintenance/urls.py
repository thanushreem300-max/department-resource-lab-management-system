from django.urls import path

from apps.maintenance import views

app_name = 'maintenance'

urlpatterns = [
    path('', views.MaintenanceTicketListView.as_view(), name='ticket_list'),
    path('<uuid:pk>/', views.MaintenanceTicketManageView.as_view(), name='ticket_detail'),
    path('<uuid:pk>/repairs/add/', views.RepairHistoryCreateView.as_view(), name='repair_add'),
    path('report/', views.StudentProblemReportCreateView.as_view(), name='report_problem'),
    path('my-complaints/', views.StudentComplaintListView.as_view(), name='student_list'),
    path('my-complaints/<uuid:pk>/', views.StudentComplaintDetailView.as_view(), name='student_detail'),
    path('faculty/reports/', views.FacultyComplaintListView.as_view(), name='faculty_reports'),
]
