"""HTTP helpers used by the SDK's remote clients."""

import httpx


def _raise_for_status_with_server_reason(response: httpx.Response) -> None:
    """Raise an HTTP status error with a useful reason from the server body.

    Only the server's ``detail``, ``code``, and (for generic 500 responses)
    ``exception`` fields are included. The response body is never copied into
    the error message wholesale.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        try:
            body = response.json()
        except ValueError:
            body = None

        if not isinstance(body, dict):
            raise

        detail = body.get("detail")
        exception = body.get("exception")
        detail_is_missing_or_generic = detail is None or (
            isinstance(detail, str)
            and detail.strip().casefold() in {"", "internal server error"}
        )
        if (
            isinstance(exception, str)
            and exception.strip()
            and detail_is_missing_or_generic
        ):
            detail = exception

        if not isinstance(detail, str) or not detail.strip():
            raise

        code = body.get("code")
        reason = f"{code}: {detail}" if isinstance(code, str) and code else detail
        raise httpx.HTTPStatusError(
            f"{error}\nServer reason: {reason}",
            request=error.request,
            response=error.response,
        ) from error
