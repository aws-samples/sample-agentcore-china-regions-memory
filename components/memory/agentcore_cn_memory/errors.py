"""AWS restJson1-style errors that botocore maps to the same ClientError codes as native AgentCore."""

from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    code = "ServiceException"
    status = 500

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ValidationException(ApiError):
    code, status = "ValidationException", 400


class ResourceNotFoundException(ApiError):
    code, status = "ResourceNotFoundException", 404


class AccessDeniedException(ApiError):
    code, status = "AccessDeniedException", 403


class ConflictException(ApiError):
    code, status = "ConflictException", 409


class ServiceQuotaExceededException(ApiError):
    code, status = "ServiceQuotaExceededException", 400


def error_response(code: str, status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"message": message, "__type": code},
        headers={"x-amzn-ErrorType": code},
    )


async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc.code, exc.status, exc.message)
