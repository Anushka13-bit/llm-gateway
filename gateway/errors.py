"""Every error leaves the gateway in the shape the OpenAI SDK parses: {"error": {message, type, code}}."""

import asyncpg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


class GatewayError(Exception):
    def __init__(self, status: int, message: str, code: str, headers: dict | None = None):
        super().__init__(message)
        self.status, self.message, self.code, self.headers = status, message, code, headers or {}

    def body(self) -> dict:
        kind = "invalid_request_error" if self.status < 500 else "server_error"
        return {"error": {"message": self.message, "type": kind, "param": None, "code": self.code}}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def gateway_error(_: Request, exc: GatewayError):
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        body = GatewayError(exc.status_code, str(exc.detail), "http_error").body()
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        first = exc.errors()[0]
        message = f"Invalid request at {'.'.join(str(p) for p in first['loc'])}: {first['msg']}"
        return JSONResponse(GatewayError(400, message, "invalid_request").body(), status_code=400)

    @app.exception_handler(asyncpg.DataError)
    async def unstorable(_: Request, exc: asyncpg.DataError):
        # For example an id that does not fit the column. The message could repeat the value.
        message = "A value is out of range or has invalid characters"
        return JSONResponse(GatewayError(400, message, "invalid_request").body(), status_code=400)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception):
        # The traceback goes to the server log; the client never sees internals.
        return JSONResponse(GatewayError(500, "Internal error", "internal_error").body(), status_code=500)
