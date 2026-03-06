from django.contrib import admin
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from django.http import JsonResponse

def health(request):
    return JsonResponse({"status": "ok", "service": "crm_django"})

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/health/", health),
]
