import os

import pytest

from openhands.sdk.utils.internal_credential import (
    internal_credential_headers,
    is_internal_credential,
)


def test_credential_is_recognized_only_when_presented_exactly():
    credential = internal_credential_headers()["X-Session-API-Key"]

    assert is_internal_credential(credential)
    assert not is_internal_credential(credential + "x")
    assert not is_internal_credential(credential[:-1])


@pytest.mark.parametrize("candidate", [None, "", "wrong"])
def test_missing_or_wrong_credential_is_not_internal(candidate):
    assert not is_internal_credential(candidate)


def test_credential_never_reaches_the_environment():
    credential = internal_credential_headers()["X-Session-API-Key"]

    assert all(credential not in value for value in os.environ.values())
