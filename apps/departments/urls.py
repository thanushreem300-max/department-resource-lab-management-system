from django.urls import path

from apps.departments import views

app_name = 'departments'

urlpatterns = [
    path('my-labs/', views.ManagedLabListView.as_view(), name='managed_labs'),
    path('my-labs/<uuid:pk>/manage/', views.ManagedLabUpdateView.as_view(), name='manage_lab'),
    path('overview/', views.DepartmentAdminListView.as_view(), name='department_overview'),
    path('reservations/', views.LabReservationListView.as_view(), name='reservation_list'),
    path('reservations/request/', views.LabReservationCreateView.as_view(), name='reservation_create'),
    path('reservations/schedule/', views.LabReservationScheduleView.as_view(), name='reservation_schedule'),
    path('reservations/<uuid:pk>/', views.LabReservationDetailView.as_view(), name='reservation_detail'),
    path('reservations/<uuid:pk>/approve/', views.LabReservationApproveView.as_view(), name='reservation_approve'),
    path('reservations/<uuid:pk>/reject/', views.LabReservationRejectView.as_view(), name='reservation_reject'),
    path('reservations/<uuid:pk>/cancel/', views.LabReservationCancelView.as_view(), name='reservation_cancel'),
]
