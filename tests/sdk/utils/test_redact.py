"""Tests for redact utility functions."""

import pytest

from openhands.sdk.utils.redact import (
    SENSITIVE_URL_PARAMS,
    ApiKeySpan,
    iter_provider_key_spans,
    redact_api_key_literals,
    redact_text_secrets,
    redact_url_credentials,
    redact_url_credentials_in_text,
    redact_url_params,
)


# ---------------------------------------------------------------------------
# SENSITIVE_URL_PARAMS constant
# ---------------------------------------------------------------------------


class TestSensitiveUrlParams:
    """Verify the SENSITIVE_URL_PARAMS constant."""

    def test_is_frozenset(self):
        assert isinstance(SENSITIVE_URL_PARAMS, frozenset)

    def test_contains_expected_entries(self):
        expected = {
            "tavilyapikey",
            "apikey",
            "api_key",
            "token",
            "access_token",
            "secret",
            "key",
        }
        assert SENSITIVE_URL_PARAMS == expected


# ---------------------------------------------------------------------------
# redact_url_params
# ---------------------------------------------------------------------------


class TestRedactUrlParams:
    """Tests for redact_url_params()."""

    # -- basic redaction ---------------------------------------------------

    def test_redacts_apikey_param(self):
        url = "https://example.com/search?q=hello&apikey=secret123"
        result = redact_url_params(url)
        assert "secret123" not in result
        assert "apikey=" in result
        assert "q=hello" in result

    @pytest.mark.parametrize(
        ("url", "secret", "kept"),
        [
            pytest.param(
                "https://api.example.com/v1/data?api_key=sk-abc123&format=json",
                "sk-abc123",
                "format=json",
                id="api_key",
            ),
            pytest.param(
                "https://example.com/callback?token=jwt_xyz&state=abc",
                "jwt_xyz",
                "state=abc",
                id="token",
            ),
            pytest.param(
                "https://example.com?secret=mysecret&other=value",
                "mysecret",
                "other=value",
                id="secret",
            ),
            pytest.param(
                "https://api.tavily.com/search?tavilyApiKey=tvly-abc123&query=test",
                "tvly-abc123",
                "query=test",
                id="tavilyapikey",
            ),
            # 'x-api-key' contains 'KEY' so is_secret_key matches.
            pytest.param(
                "https://example.com?x-api-key=abc123&limit=10",
                "abc123",
                "limit=10",
                id="x_api_key_via_pattern",
            ),
            pytest.param(
                "https://example.com/page?apikey=secret#section",
                "secret",
                "#section",
                id="url_with_fragment",
            ),
            # The non-sensitive value may be re-encoded, so only "hello" is checked.
            pytest.param(
                "https://example.com/path?q=hello%20world&apikey=secret%20value",
                "secret",
                "hello",
                id="url_with_encoded_characters",
            ),
        ],
    )
    def test_redacts_sensitive_param(self, url: str, secret: str, kept: str):
        result = redact_url_params(url)
        assert secret not in result
        assert kept in result

    def test_redacts_access_token_param(self):
        url = "https://example.com/api?access_token=ghp_xxxx"
        result = redact_url_params(url)
        assert "ghp_xxxx" not in result

    def test_redacts_key_param(self):
        url = "https://example.com?key=12345"
        result = redact_url_params(url)
        assert "12345" not in result

    # -- case-insensitive matching -----------------------------------------

    def test_case_insensitive_exact_match(self):
        """SENSITIVE_URL_PARAMS matching is case-insensitive."""
        url = "https://example.com?ApiKey=val1&TOKEN=val2&Secret=val3"
        result = redact_url_params(url)
        assert "val1" not in result
        assert "val2" not in result
        assert "val3" not in result

    # -- is_secret_key pattern matching ------------------------------------

    def test_redacts_via_is_secret_key_pattern(self):
        """Params matching SECRET_KEY_PATTERNS via is_secret_key() get redacted."""
        url = "https://example.com?Authorization=Bearer+xyz&page=1"
        result = redact_url_params(url)
        assert "Bearer" not in result
        assert "xyz" not in result
        assert "page=1" in result

    # -- edge cases --------------------------------------------------------

    def test_no_query_params(self):
        url = "https://example.com/path"
        assert redact_url_params(url) == url

    def test_empty_query_string(self):
        url = "https://example.com/path?"
        # urlparse treats trailing '?' as empty query; should return unchanged
        result = redact_url_params(url)
        assert result == "https://example.com/path?"

    def test_empty_string(self):
        assert redact_url_params("") == ""

    def test_non_url_string(self):
        """Non-URL strings should be returned as-is (no crash)."""
        text = "not a url at all"
        assert redact_url_params(text) == text

    def test_url_with_port_and_path(self):
        url = "http://localhost:8080/api/v1?token=abc&debug=true"
        result = redact_url_params(url)
        assert "abc" not in result
        assert "debug=true" in result
        assert "localhost:8080" in result

    def test_preserves_non_sensitive_params(self):
        url = "https://example.com?page=1&limit=50&sort=asc"
        assert redact_url_params(url) == url

    def test_multiple_sensitive_params(self):
        url = "https://example.com?apikey=k1&token=t1&secret=s1&q=hello"
        result = redact_url_params(url)
        assert "k1" not in result
        assert "t1" not in result
        assert "s1" not in result
        assert "q=hello" in result

    def test_param_with_empty_value(self):
        url = "https://example.com?apikey=&other=value"
        result = redact_url_params(url)
        # Even empty values should be replaced with <redacted>
        assert "other=value" in result

    def test_param_with_multiple_values(self):
        """When a param appears multiple times, all values are redacted."""
        url = "https://example.com?token=FIRSTVAL&token=SECONDVAL&page=1"
        result = redact_url_params(url)
        assert "token=" in result
        assert "FIRSTVAL" not in result
        assert "SECONDVAL" not in result
        assert "page=1" in result


# ---------------------------------------------------------------------------
# redact_url_credentials_in_text
# ---------------------------------------------------------------------------


class TestRedactUrlCredentialsInText:
    """Tests for redact_url_credentials_in_text() (substring-capable)."""

    def test_redacts_credentials_embedded_in_larger_string(self):
        """The key limitation of the anchored helper: creds inside a message."""
        s = "fatal: unable to access 'https://oauth2:SECRET@github.com/o/r.git/': 403"
        result = redact_url_credentials_in_text(s)
        assert "SECRET" not in result
        assert "oauth2" not in result
        assert result == (
            "fatal: unable to access 'https://****@github.com/o/r.git/': 403"
        )

    @pytest.mark.parametrize(
        ("s", "secret", "redacted_url"),
        [
            pytest.param(
                "Cloning https://ghp_supersecrettoken@github.com/o/r.git failed",
                "ghp_supersecrettoken",
                "https://****@github.com/o/r.git",
                id="token_only_credential",
            ),
            pytest.param(
                "warn http://user:pw@internal.example.com/x done",
                "user:pw",
                "http://****@internal.example.com/x",
                id="http_scheme",
            ),
        ],
    )
    def test_redacts_embedded_credentials(self, s: str, secret: str, redacted_url: str):
        result = redact_url_credentials_in_text(s)
        assert secret not in result
        assert redacted_url in result

    def test_redacts_mixed_case_scheme(self):
        s = "HTTPS://user:token@github.com/o/r.git"
        assert redact_url_credentials_in_text(s) == ("HTTPS://****@github.com/o/r.git")

    def test_redacts_multiple_embedded_urls(self):
        s = "a https://t1@github.com/o/r.git b https://user:t2@gitlab.com/o/r.git c"
        result = redact_url_credentials_in_text(s)
        assert "t1" not in result
        assert "t2" not in result
        assert result.count("****@") == 2

    def test_redacts_url_encoded_credentials(self):
        s = "url 'https://user%40domain:p%40ss@github.com/repo.git'"
        result = redact_url_credentials_in_text(s)
        assert "user%40domain" not in result
        assert "p%40ss" not in result
        assert "https://****@github.com/repo.git" in result

    @pytest.mark.parametrize(
        "s",
        [
            pytest.param(
                "Cloning https://github.com/owner/repo.git into ./repo",
                id="credential_free_url",
            ),
            # An '@' after a path segment is not userinfo.
            pytest.param(
                "see https://github.com/owner/repo/blob/main/x@v1.txt",
                id="at_sign_in_path",
            ),
            pytest.param("remote git@github.com:owner/repo.git fetched", id="ssh_url"),
            pytest.param("", id="empty_string"),
            pytest.param("nothing to redact here", id="no_url_string"),
        ],
    )
    def test_leaves_text_untouched(self, s: str):
        assert redact_url_credentials_in_text(s) == s

    def test_matches_whole_url_like_anchored_helper(self):
        """For a bare whole-URL string both helpers agree."""
        url = "https://oauth2:SECRET@gitlab.com/org/repo.git"
        assert redact_url_credentials_in_text(url) == redact_url_credentials(url)


# ---------------------------------------------------------------------------
# redact_text_secrets
# ---------------------------------------------------------------------------


class TestRedactTextSecretsDictKeys:
    """Dict-entry redaction is case-insensitive, like is_secret_key.

    Regression tests for https://github.com/OpenHands/software-agent-sdk/issues/4505
    """

    def test_redacts_lowercase_and_mixed_case_dict_keys(self):
        text = (
            "{'api_key': 's3cr3t', \"token\": \"tok-XYZ\", "
            "'UserPassword': 'p@ssw0rd', 'normal': 'keep-me'}"
        )
        assert redact_text_secrets(text) == (
            "{'api_key': '<redacted>', \"token\": \"<redacted>\", "
            "'UserPassword': '<redacted>', 'normal': 'keep-me'}"
        )

    def test_uppercase_dict_keys_still_redacted(self):
        text = "{'API_KEY': 'abc', \"MY_SECRET\": \"def\"}"
        assert redact_text_secrets(text) == (
            "{'API_KEY': '<redacted>', \"MY_SECRET\": \"<redacted>\"}"
        )

    def test_non_sensitive_entries_unchanged(self):
        text = "{'name': 'alice', 'path': '/tmp/x'}"
        assert redact_text_secrets(text) == text


@pytest.mark.parametrize(
    ("key", "key_quote", "value_quote"),
    [
        ("private_key", "'", "'"),
        ("token", '"', '"'),
        ("authorization", "'", '"'),
        ("password", '\\"', '\\"'),
    ],
    ids=["pem", "double-quotes", "mixed-quotes", "escaped-quotes"],
)
def test_redact_text_secrets_redacts_multiline_values(key, key_quote, value_quote):
    head = f"{{{key_quote}{key}{key_quote}: {value_quote}"
    secret = "-----BEGIN PRIVATE KEY-----\nsecret-content\n-----END PRIVATE KEY-----"
    tail = f"{value_quote}, 'note': 'first public line\nsecond public line'}}"

    assert redact_text_secrets(f"{head}{secret}{tail}") == f"{head}<redacted>{tail}"


class TestRedactTextSecretsHeaders:
    """Header entries as provider errors echo them: any case, either quote
    style, hyphenated names, and JSON embedded with escaped quotes."""

    @pytest.mark.parametrize(
        "text",
        [
            "{'authorization': 'Bearer hdr-secret-1'}",
            '{"Authorization": "Bearer hdr-secret-1"}',
            '{"authorization": "Bearer hdr-secret-1"}',
            '{"api-key": "hdr-secret-1"}',
            "{'x-api-key': \"hdr-secret-1\"}",
            "{'X-Session-API-Key': 'hdr-secret-1'}",
            'Error: {\\"Authorization\\": \\"Bearer hdr-secret-1\\"}',
        ],
    )
    def test_redacts_credential_headers(self, text):
        redacted = redact_text_secrets(text)
        assert "hdr-secret-1" not in redacted
        assert "<redacted>" in redacted

    def test_keeps_other_headers(self):
        text = "{'content-type': 'application/json', 'x-title': 'OpenHands'}"
        assert redact_text_secrets(text) == text


# ---------------------------------------------------------------------------
# redact_api_key_literals
# ---------------------------------------------------------------------------


class TestRedactApiKeyLiterals:
    """Tests for redact_api_key_literals() — bare API key pattern matching."""

    def test_redacts_sk_oh_api_key(self):
        """sk-oh-* OpenHands API keys are redacted."""
        text = "key is sk-oh-abcdef1234567890 here"
        result = redact_api_key_literals(text)
        assert "sk-oh-abcdef1234567890" not in result
        assert result == "key is <redacted> here"

    def test_redacts_sk_oh_key_with_hyphens_and_underscores(self):
        """sk-oh-* keys containing hyphens and underscores are redacted."""
        text = "export KEY=sk-oh-abc_def-123_XYZ-456"
        result = redact_api_key_literals(text)
        assert "sk-oh-abc_def-123_XYZ-456" not in result
        assert "export KEY=<redacted>" == result

    def test_does_not_redact_short_sk_oh_key(self):
        """sk-oh- followed by fewer than 10 characters should NOT match."""
        text = "sk-oh-short"
        result = redact_api_key_literals(text)
        assert result == text

    def test_redacts_sk_oh_key_in_log_line(self):
        """Realistic log line with an sk-oh-* key is redacted."""
        text = (
            'ERROR runtime stderr: api_key="sk-oh-Xk9mP2vL4nR7wQ1y" connection refused'
        )
        result = redact_api_key_literals(text)
        assert "sk-oh-Xk9mP2vL4nR7wQ1y" not in result
        assert "ERROR runtime stderr:" in result


_KEY_BODY = "q7Fe3Ht9P5mN8Rc2K4Vj"


@pytest.mark.parametrize(
    ("prefix", "length", "suffix", "kind"),
    [
        ("glpat-", 20, "", "gitlab_token"),
        ("gldt-", 20, "", "gitlab_token"),
        ("glrt-t1_", 20, "", "gitlab_token"),
        ("glpat-", 32, ".0w00jos6f", "gitlab_token"),
        ("glpat-", 32, ".01.0w0ebhf8i", "gitlab_token"),
        ("glrt-", 32, ".01.0w11j825i", "gitlab_token"),
        ("glrt-t1_", 32, ".01.0w1f3b6fu", "gitlab_token"),
        ("AIza", 35, "", "google_api_key"),
        ("GOCSPX-", 28, "", "google_oauth_client_secret"),
        ("sk_live_", 24, "", "stripe_api_key"),
        ("rk_test_", 120, "", "stripe_api_key"),
        ("sk_org_live_", 24, "", "stripe_api_key"),
    ],
)
def test_finds_and_redacts_provider_key_literals(
    prefix: str, length: int, suffix: str, kind: str
) -> None:
    key = prefix + (_KEY_BODY * 6)[:length] + suffix
    before = "⚠ copied ["
    text = before + key + "] for debugging"
    (span,) = iter_provider_key_spans(text)
    assert span == ApiKeySpan(len(before), len(before) + len(key), kind)
    assert redact_api_key_literals(text) == before + "<redacted>] for debugging"
    assert redact_text_secrets(text) == before + "<redacted>] for debugging"


@pytest.mark.parametrize(
    "value",
    [
        "glpat-" + _KEY_BODY[:-1],
        "glpat-" + _KEY_BODY + "x",
        "glpat-" + (_KEY_BODY * 2)[:32] + ".01.0w0ebhf8j",
        "glpat-" + (_KEY_BODY * 2)[:32] + ".01.0v0j1c6wk",
        "AIza" + (_KEY_BODY * 2)[:34],
        "AIza" + (_KEY_BODY * 2)[:36],
        "prefix-AIza" + (_KEY_BODY * 2)[:35],
        "GOCSPX-" + (_KEY_BODY * 2)[:27],
        "GOCSPX-" + (_KEY_BODY * 2)[:29],
        "pk_live_" + _KEY_BODY,
        "pk_test_" + _KEY_BODY,
        "sk_test_" + "Xx" * 12,
        "sk_live_" + _KEY_BODY + "_variable",
        "sk_org_live_" + _KEY_BODY[:-1],
    ],
)
def test_preserves_provider_key_lookalikes(value: str) -> None:
    text = f"copied [{value}] for debugging"
    assert list(iter_provider_key_spans(text)) == []
    assert redact_api_key_literals(text) == text


def test_masks_overlapping_bearer_and_provider_matches_once() -> None:
    key = "AIza" + (_KEY_BODY * 2)[:35]
    text = f"Authorization: Bearer {key}; bare key [{key}]."
    spans = list(iter_provider_key_spans(text))
    assert [text[span.start : span.end] for span in spans] == [key, key]
    assert (
        redact_api_key_literals(text)
        == "Authorization: <redacted>; bare key [<redacted>]."
    )
