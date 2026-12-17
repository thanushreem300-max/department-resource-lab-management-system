from django.urls import path

from apps.workstations import views

app_name = 'workstations'

urlpatterns = [
    path('', views.WorkstationListView.as_view(), name='workstation_list'),
    path('register/', views.WorkstationCreateView.as_view(), name='workstation_create'),
    path('<uuid:pk>/', views.WorkstationDetailView.as_view(), name='workstation_detail'),
    path('<uuid:pk>/edit/', views.WorkstationUpdateView.as_view(), name='workstation_edit'),
    path('<uuid:pk>/status/', views.WorkstationStatusView.as_view(), name='workstation_status'),
]
