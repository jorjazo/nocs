"""The web app's files."""

from __future__ import annotations

import os

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope


class WebFiles(StaticFiles):
    """Browsers keep what Vite names after its contents, and ask about the rest (the page
    above all) each time: else they guess how long a page lasts, and show an old one after
    an update, or the plain HTTP one once the box's name leads to HTTPS."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        hashed = scope["path"].startswith("/assets/")
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if hashed else "no-cache"
        )
        return response
