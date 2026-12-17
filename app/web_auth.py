"""Browser HTTP Basic auth, including media elements and EventSource."""
import asyncio
import base64
import binascii

from starlette.requests import Request
from starlette.responses import JSONResponse

from .subsonic.auth import _authenticate, local_client


class WebAuth:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith("/rest/"):
            return await self.app(scope, receive, send)
        request = Request(scope)
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        user = password = ""
        if scheme.lower() == "basic":
            try:
                raw = base64.b64decode(token, validate=True).decode("utf8")
                user, password = raw.split(":", 1)
            except (ValueError, binascii.Error):
                pass
        if not user or not await asyncio.to_thread(
                _authenticate, user, password, None, None, local_client(request), subsonic=False):
            response = JSONResponse({"detail": "Authentication required"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="Reki", charset="UTF-8"'})
            return await response(scope, receive, send)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if (request.headers.get("sec-fetch-site") == "cross-site"
                    or (origin and origin != str(request.base_url).rstrip("/"))):
                return await JSONResponse({"detail": "Invalid origin"}, 403)(scope, receive, send)
        request.state.user = user
        return await self.app(scope, receive, send)
