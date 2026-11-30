from django.urls import path

from ..views import thunder

urlpatterns = [
    path("thunder/search/", thunder.thunder_search, name="thunder_search"),
    path("thunder/ask/", thunder.thunder_ask, name="thunder_ask"),
    # The Android app's Thunder AI screen: same view, under the app API prefix.
    path("api/app/thunder/ask/", thunder.thunder_ask, name="app_thunder_ask"),
    path("thunder/act/", thunder.thunder_act, name="thunder_act"),
    path("api/app/thunder/act/", thunder.thunder_act, name="app_thunder_act"),
]
