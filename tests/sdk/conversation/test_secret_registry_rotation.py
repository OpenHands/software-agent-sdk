"""Tests for SecretRegistry credential rotation masking (#7002)."""

from openhands.sdk import Message, TextContent
from openhands.sdk.conversation.secret_registry import SecretRegistry
from openhands.sdk.secret import SecretSource


class RotatingSecretSource(SecretSource):
    """Returns a fresh secret value on each get_value() call."""

    prefix: str = "dyn_oauth"
    calls: int = 0

    def get_value(self) -> str:
        self.calls += 1
        return f"{self.prefix}_v{self.calls}_secret_token"


class AlwaysFailingSecretSource(SecretSource):
    """Raises an OSError on lookup to exercise _failed_lookups backoff."""

    calls: int = 0

    def get_value(self) -> str:
        self.calls += 1
        raise OSError("vault temporarily unavailable")


def test_update_secrets_masks_both_new_and_previous_values_immediately() -> None:
    """After update_secrets() rotates an existing key, mask_secrets_in_output
    masks the newly updated secret immediately (without requiring a terminal
    command to reference $KEY) AND retains masking of the previous value even
    after $KEY is re-exported.
    """
    reg = SecretRegistry()
    reg.update_secrets({"DEPLOY_TOKEN": "static_tok_v1_secret"})

    assert (
        reg.mask_secrets_in_output("init static_tok_v1_secret")
        == "init <secret-hidden>"
    )

    # Rotate via update_secrets (e.g. POST /api/conversations/{id}/secrets)
    reg.update_secrets({"DEPLOY_TOKEN": "static_tok_v2_secret"})

    # 1. Active v2 value is masked immediately without any command referencing it
    masked_both = reg.mask_secrets_in_output(
        "old=static_tok_v1_secret new=static_tok_v2_secret"
    )
    assert masked_both == "old=<secret-hidden> new=<secret-hidden>"
    masked_msg = reg.mask_secrets_in_model(
        Message(
            role="assistant",
            content=[
                TextContent(
                    text="model old=static_tok_v1_secret new=static_tok_v2_secret"
                )
            ],
        )
    )
    assert isinstance(masked_msg.content[0], TextContent)
    assert masked_msg.content[0].text == "model old=<secret-hidden> new=<secret-hidden>"

    # 2. Exporting $DEPLOY_TOKEN returns v2 and STILL masks v1 afterwards
    env = reg.get_secrets_as_env_vars("deploy --token $DEPLOY_TOKEN")
    assert env == {"DEPLOY_TOKEN": "static_tok_v2_secret"}
    assert (
        reg.mask_secrets_in_output(
            "remote=static_tok_v1_secret env=static_tok_v2_secret"
        )
        == "remote=<secret-hidden> env=<secret-hidden>"
    )

    # 3. Streaming masker also masks both historical and active values
    stream = reg.compile_stream_mask()
    chunked = (
        stream.feed("a=static_tok_v1_")
        + stream.feed("secret b=static_tok_v2_secret")
        + stream.flush()
    )
    assert chunked == "a=<secret-hidden> b=<secret-hidden>"


def test_rotating_secret_source_retains_all_previously_exported_values() -> None:
    """When a dynamic SecretSource / LookupSecret rotates across exports,
    every previously exported token remains masked alongside the latest token.
    """
    source = RotatingSecretSource(prefix="ghs_install")
    reg = SecretRegistry()
    reg.update_secrets({"GITHUB_TOKEN": source})

    # Initial output masking resolves v1
    assert (
        reg.mask_secrets_in_output("first=ghs_install_v1_secret_token")
        == "first=<secret-hidden>"
    )

    # Two subsequent terminal exports issue v2 and v3
    env2 = reg.get_secrets_as_env_vars("git push # $GITHUB_TOKEN")
    env3 = reg.get_secrets_as_env_vars("gh pr list # $GITHUB_TOKEN")
    assert env2["GITHUB_TOKEN"] == "ghs_install_v2_secret_token"
    assert env3["GITHUB_TOKEN"] == "ghs_install_v3_secret_token"

    text = (
        "v1=ghs_install_v1_secret_token "
        "v2=ghs_install_v2_secret_token "
        "v3=ghs_install_v3_secret_token"
    )
    assert (
        reg.mask_secrets_in_output(text)
        == "v1=<secret-hidden> v2=<secret-hidden> v3=<secret-hidden>"
    )

    stream = reg.compile_stream_mask()
    assert (
        stream.feed(text) + stream.flush()
        == "v1=<secret-hidden> v2=<secret-hidden> v3=<secret-hidden>"
    )


def test_update_secrets_clears_stale_failed_lookup_backoff() -> None:
    """Replacing a failing secret via update_secrets clears _failed_lookups so
    the replacement secret is masked immediately instead of waiting 60s.
    """
    failing = AlwaysFailingSecretSource()
    reg = SecretRegistry()
    reg.update_secrets({"VAULT_TOKEN": failing})

    assert reg.mask_secrets_in_output("probe") == "probe"
    assert "VAULT_TOKEN" in reg._failed_lookups
    assert failing.calls == 1

    reg.update_secrets({"VAULT_TOKEN": "recovered_vault_secret_999"})
    assert "VAULT_TOKEN" not in reg._failed_lookups
    assert (
        reg.mask_secrets_in_output("value=recovered_vault_secret_999")
        == "value=<secret-hidden>"
    )


def test_rotated_overlapping_secret_values_masked_in_full() -> None:
    """Overlapping occurrences between a rotated previous value and the new
    value are merged and masked without leaking cleartext fragments (#7002, #7340).
    """
    reg = SecretRegistry()
    reg.update_secrets({"TOKEN": "ovlA1234"})
    assert reg.mask_secrets_in_output("init=ovlA1234") == "init=<secret-hidden>"

    reg.update_secrets({"TOKEN": "1234ovlB"})
    assert reg.mask_secrets_in_output("joined=ovlA1234ovlB") == "joined=<secret-hidden>"


def test_reposting_identical_secret_preserves_cache_without_extra_lookup() -> None:
    """Re-POSTing an unchanged SecretSource must not invalidate _exported_values,
    so the agent's unlocked resolve-then-recheck loop never leaves a cache miss
    that triggers get_value() under the state lock (#6642).
    """
    calls = {"n": 0}

    class CountingSecret(SecretSource):
        value: str

        def get_value(self) -> str:
            calls["n"] += 1
            return self.value

    reg = SecretRegistry()
    reg.update_secrets({"TOKEN": CountingSecret(value="tok-123")})
    snapshot = dict(reg.secret_sources)

    reg.resolve_uncached_values()
    assert calls["n"] == 1

    # Client re-POSTs the identical secret while the lock is released
    reg.update_secrets({"TOKEN": CountingSecret(value="tok-123")})
    assert snapshot == reg.secret_sources

    # Subsequent masking under the state lock must hit the warm cache
    assert reg.mask_secrets_in_output("leak=tok-123") == "leak=<secret-hidden>"
    assert calls["n"] == 1


def test_in_flight_lookup_during_rotation_does_not_shadow_new_secret() -> None:
    """If a lookup of the old source finishes after update_secrets() installs a
    new source, the stale value must stay in _masked_values without populating
    _exported_values so the new source is still resolved and masked immediately.
    """
    reg = SecretRegistry()

    class RotatingMidLookupSecret(SecretSource):
        tag: str = "old"

        def get_value(self) -> str:
            # Simulate concurrent update_secrets() replacing this source mid-lookup
            reg.update_secrets({"TOKEN": "new_secret_v2_xyz"})
            return "old_secret_v1_abc"

    reg.update_secrets({"TOKEN": RotatingMidLookupSecret()})
    reg.resolve_uncached_values()

    # Cache must NOT hold the stale v1 value under the rotated key, yet v1 is masked
    assert "TOKEN" not in reg._exported_values
    assert "old_secret_v1_abc" in reg.get_masked_values()

    # Next resolve/mask picks up v2 and masks BOTH v1 and v2
    assert (
        reg.mask_secrets_in_output("a=old_secret_v1_abc b=new_secret_v2_xyz")
        == "a=<secret-hidden> b=<secret-hidden>"
    )


def test_in_flight_failed_lookup_during_rotation_does_not_backoff_new_secret() -> None:
    """If an in-flight lookup of the old source fails after update_secrets()
    replaces it, _failed_lookups must not record a backoff against the new source.
    """
    reg = SecretRegistry()

    class FailingMidLookupSecret(SecretSource):
        tag: str = "failing"

        def get_value(self) -> str:
            reg.update_secrets({"TOKEN": "fresh_after_fail_999"})
            raise OSError("old source failed")

    reg.update_secrets({"TOKEN": FailingMidLookupSecret()})
    reg.resolve_uncached_values()

    assert "TOKEN" not in reg._failed_lookups
    assert (
        reg.mask_secrets_in_output("val=fresh_after_fail_999") == "val=<secret-hidden>"
    )
