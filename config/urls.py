from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.http import HttpResponseRedirect
from django.templatetags.static import static
from django.urls import include, path

handler403 = "core.error_views.permission_denied_view"


def favicon(request):
    # URL checks run during migrate, before collectstatic builds the manifest.
    return HttpResponseRedirect(static("images/baison-itsm.svg"))


urlpatterns = [
    path("favicon.ico", favicon),
    path("admin/", admin.site.urls),
    path("", include("core.urls")),
    path("accounts/", include("accounts.urls")),
    path("assets/", include("assets.urls")),
    path("mappings/", include("mappings.urls")),
    path("bsecp/", include("bsecp.urls")),
    path("cloudops/", include("cloudops.urls")),
    path("monitoring/", include("monitoring.urls")),
    path("logs/", include("logs.urls")),
    path("api/v1/", include("core.api_urls")),
]

urlpatterns += staticfiles_urlpatterns()
