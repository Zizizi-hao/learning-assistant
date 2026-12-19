from starlette.datastructures import Headers, MutableHeaders

from app.config import HOST, ORIGIN, PORT
from .contracts import APIError, problem_response


class LocalOnly:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        scope_type = scope["type"]
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.getlist("origin")
        host_ok = headers.getlist("host") == [f"{HOST}:{PORT}"]
        same_origin = origin == [ORIGIN]
        fetch_site = headers.get("sec-fetch-site")
        writing = scope_type == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS")
        accepted = host_ok and (
            same_origin if scope_type == "websocket"
            else not writing or ((same_origin or not origin) and fetch_site in (None, "same-origin"))
        )
        if scope_type == "websocket":
            if not accepted:
                await send({"type": "websocket.close", "code": 4403})
            else:
                await self.app(scope, receive, send)
            return

        async def secure_headers(message):
            if message["type"] == "http.response.start":
                outgoing = MutableHeaders(scope=message)
                outgoing["Cache-Control"] = "no-store"
                outgoing["Cross-Origin-Resource-Policy"] = "same-origin"
                outgoing["X-Content-Type-Options"] = "nosniff"
            await send(message)

        if not accepted:
            error = APIError(403, "ORIGIN_DENIED", "请从本机伴学页面访问服务。")
            await problem_response(error)(scope, receive, secure_headers)
            return
        await self.app(scope, receive, secure_headers)
