from django.urls import path

from apps.inventory import views

app_name = 'inventory'

urlpatterns = [
    path('', views.InventoryCatalogView.as_view(), name='resource_list'),
    path('<uuid:pk>/manage/', views.ResourceManageView.as_view(), name='resource_manage'),
]
