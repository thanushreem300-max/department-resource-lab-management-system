from django.urls import path

from apps.inventory import views

app_name = 'inventory'

urlpatterns = [
    path('', views.InventoryCatalogView.as_view(), name='resource_list'),
    path('category/<slug:slug>/', views.InventoryCategoryDetailView.as_view(), name='category_detail'),
    path('<uuid:pk>/manage/', views.ResourceManageView.as_view(), name='resource_manage'),
]
