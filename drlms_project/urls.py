"""
URL configuration for drlms_project.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from apps.core import views as core_views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', core_views.home_view, name='home'),
    path('dashboard/', core_views.dashboard_router, name='dashboard'),
    path('', include('apps.core.urls')),
    path('users/', include('apps.users.urls')),
    path('departments/', include('apps.departments.urls')),
    path('inventory/', include('apps.inventory.urls')),
    path('maintenance/', include('apps.maintenance.urls')),
    path('workstations/', include('apps.workstations.urls')),
    path('facilities/', include('apps.facilities.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
