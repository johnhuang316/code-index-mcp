"""
Project Context Middleware - Extract project path from HTTP header.

This middleware reads the `Mcp-Project-Path` header from incoming requests
and sets the request context for per-project index manager isolation.
Requests naming a directory outside the allowed roots are refused.
"""

from __future__ import annotations

import logging
from typing import Optional, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp

from ..path_containment import ROOT_NOT_ALLOWED, is_allowed_root
from ..request_context import reset_request_project_path, set_request_project_path

logger = logging.getLogger(__name__)


class ProjectContextMiddleware(BaseHTTPMiddleware):
    """Middleware to extract and set project context from HTTP headers.

    The proxy sends the project path via the `Mcp-Project-Path` header,
    allowing this middleware to set the request-scoped context before
    the request is processed.
    """

    def __init__(self, app: ASGIApp, allowed_roots: Optional[Tuple[str, ...]] = None):
        super().__init__(app)
        self._allowed_roots = allowed_roots

    async def dispatch(self, request: Request, call_next) -> Response:
        # Extract project path from header (case-insensitive)
        project_path = request.headers.get("mcp-project-path")

        if project_path:
            logger.debug(f"[Middleware] Project path from header: {project_path}")
            if not is_allowed_root(project_path, self._allowed_roots):
                return PlainTextResponse(ROOT_NOT_ALLOWED, status_code=403)

        token = set_request_project_path(project_path)

        try:
            return await call_next(request)
        finally:
            # Restore any previous context after request completes
            reset_request_project_path(token)
