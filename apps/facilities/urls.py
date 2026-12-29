from django.urls import path

from apps.facilities import views

app_name = 'facilities'

urlpatterns = [
    path('', views.FacilityRequesterDashboardView.as_view(), name='requester_dashboard'),
    path('request/', views.FacilityRequestCreateView.as_view(), name='request_create'),
    path('manage/', views.FacilityAdminDashboardView.as_view(), name='admin_dashboard'),
    path('<uuid:pk>/', views.FacilityRequestDetailView.as_view(), name='request_detail'),
    path('<uuid:pk>/approve/', views.FacilityApproveView.as_view(), name='request_approve'),
    path('<uuid:pk>/reject/', views.FacilityRejectView.as_view(), name='request_reject'),
    path('<uuid:pk>/in-progress/', views.FacilityInProgressView.as_view(), name='request_in_progress'),
    path('<uuid:pk>/fulfill/', views.FacilityFulfillView.as_view(), name='request_fulfill'),
    path('<uuid:pk>/remarks/', views.FacilityRemarksView.as_view(), name='request_remarks'),
]
