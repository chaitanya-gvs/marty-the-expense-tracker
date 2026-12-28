"""A route class for endpoints that take secrets in the request body."""
from typing import Callable

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute


class NoEchoRoute(APIRoute):
    """
    Keeps the request body out of validation errors.

    FastAPI's 422 response repeats the offending input, which for a missing
    field is the whole body, secrets included.
    """

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def without_input(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                raise RequestValidationError(
                    [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in error.errors()]
                ) from None

        return without_input
