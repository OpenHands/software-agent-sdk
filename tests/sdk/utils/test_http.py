import httpx
import pytest

from openhands.sdk.utils.http import _raise_for_status_with_server_reason


@pytest.mark.parametrize(
    ("body", "expected_reason"),
    [
        (
            {"detail": "Plugin fetch failed", "code": "plugin_fetch_failed"},
            "plugin_fetch_failed: Plugin fetch failed",
        ),
        (
            {
                "detail": "Internal Server Error",
                "exception": "Failed to fetch plugin from GitHub",
                "error_id": "correlation-id",
            },
            "Failed to fetch plugin from GitHub",
        ),
        (None, None),
    ],
    ids=["structured-error", "unhandled-500", "non-json-error"],
)
def test_raise_for_status_includes_server_reason(body, expected_reason):
    request = httpx.Request("GET", "http://localhost:60000/api/example")
    response = (
        httpx.Response(500, request=request, json=body)
        if body is not None
        else httpx.Response(
            500,
            request=request,
            text="Authorization: Bearer secret-token",
        )
    )

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _raise_for_status_with_server_reason(response)

    assert raised.value.request is request
    assert raised.value.response is response
    if expected_reason is None:
        assert "secret-token" not in str(raised.value)
        assert "500 Internal Server Error" in str(raised.value)
    else:
        assert expected_reason in str(raised.value)
    assert "correlation-id" not in str(raised.value)
