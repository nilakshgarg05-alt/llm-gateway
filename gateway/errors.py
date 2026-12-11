"""One error shape for every gateway response: {"error": {"type": ..., "message": ...}}."""
from fastapi import Request
from fastapi.responses import JSONResponse


class GatewayError(Exception):
    def __init__(self, status_code: int, type_: str, message: str, headers: dict | None = None, **extra):
        super().__init__(message)
        self.status_code = status_code
        self.type = type_
        self.message = message
        self.headers = headers
        self.extra = extra

    def to_response(self) -> JSONResponse:
        body = {"error": {"type": self.type, "message": self.message, **self.extra}}
        return JSONResponse(body, status_code=self.status_code, headers=self.headers)


async def gateway_error_handler(_: Request, exc: GatewayError) -> JSONResponse:
    from gateway.observability.metrics import ERRORS  # local import: avoid an import cycle
    ERRORS.labels(str(exc.status_code), exc.type).inc()
    return exc.to_response()
