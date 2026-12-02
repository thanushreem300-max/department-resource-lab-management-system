from django.urls import path

from apps.departments import views

app_name = 'departments'

urlpatterns = [
    path('my-labs/', views.ManagedLabListView.as_view(), name='managed_labs'),
    path('my-labs/<uuid:pk>/manage/', views.ManagedLabUpdateView.as_view(), name='manage_lab'),
    path('overview/', views.DepartmentAdminListView.as_view(), name='department_overview'),
]
