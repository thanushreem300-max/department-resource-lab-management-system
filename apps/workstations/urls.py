from django.urls import path

from apps.workstations import views

app_name = 'workstations'

urlpatterns = [
    path('', views.WorkstationListView.as_view(), name='workstation_list'),
    path('register/', views.WorkstationCreateView.as_view(), name='workstation_create'),
    path('<uuid:pk>/', views.WorkstationDetailView.as_view(), name='workstation_detail'),
    path('<uuid:pk>/edit/', views.WorkstationUpdateView.as_view(), name='workstation_edit'),
    path('<uuid:pk>/status/', views.WorkstationStatusView.as_view(), name='workstation_status'),
    path('<uuid:pk>/verify/', views.WorkstationVerifyView.as_view(), name='workstation_verify'),
    path(
        '<uuid:pk>/verifications/<uuid:verif_pk>/',
        views.WorkstationVerificationDetailView.as_view(),
        name='verification_detail',
    ),
    path('requirements/', views.SoftwareRequirementListView.as_view(), name='requirement_list'),
    path('requirements/create/', views.SoftwareRequirementCreateView.as_view(), name='requirement_create'),
    path('requirements/<uuid:pk>/', views.SoftwareRequirementDetailView.as_view(), name='requirement_detail'),
    path('requirements/<uuid:pk>/notes/', views.SoftwareRequirementNotesView.as_view(), name='requirement_notes'),
    path('requirements/<uuid:pk>/retire/', views.SoftwareRequirementRetireView.as_view(), name='requirement_retire'),
    path('requirements/<uuid:pk>/reactivate/', views.SoftwareRequirementReactivateView.as_view(), name='requirement_reactivate'),
    path('requirements/<uuid:pk>/replace/', views.SoftwareRequirementReplaceView.as_view(), name='requirement_replace'),
]
