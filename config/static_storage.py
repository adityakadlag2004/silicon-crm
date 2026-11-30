"""Static URLs that change when the file does: /static/css/ki-shell.css?v=1764487218.

nginx serves /static/ straight from the git checkout (static/), not from
collectstatic's STATIC_ROOT, so fingerprinted file names (ManifestStaticFilesStorage)
404 in production — tried 2026-11-30, every page lost its CSS until rolled back.
A query string needs no renamed file: nginx ignores it, and the browser treats a
new value as a new URL. Without it, nginx sends no cache headers, browsers guess
freshness, and a deploy shows new HTML with last release's stylesheet.

The version is the file's mtime: `git pull` rewrites only the files that changed,
so unchanged assets keep their cached copy.
"""
import os

from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import StaticFilesStorage


class VersionedStaticFilesStorage(StaticFilesStorage):
    def url(self, name):
        url = super().url(name)
        path = finders.find(name)
        if path and os.path.isfile(path):
            url += f"?v={int(os.stat(path).st_mtime)}"
        return url
