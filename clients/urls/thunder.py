from django.urls import path

from ..views import thunder

urlpatterns = [
    path("thunder/search/", thunder.thunder_search, name="thunder_search"),
    path("thunder/ask/", thunder.thunder_ask, name="thunder_ask"),
]
