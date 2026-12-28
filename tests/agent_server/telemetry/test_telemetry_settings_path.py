"""Consent is written through ``PATCH /api/settings``.

There is no dedicated telemetry consent endpoint. Canvas writes
``misc_settings.telemetry.consent`` like any other frontend preference, and the
settings-update path re-resolves the telemetry decision before returning.
"""

import errno

import pytest
from fastapi.testclient import TestClient

import openhands.agent_server.telemetry.service as service_mod
from openhands.agent_server.api import create_app
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.telemetry.factory import (
    DiagnosticEventFactory,
    build_runtime_properties,
)
from openhands.agent_server.telemetry.policy import TelemetryDecision, resolve


SETTINGS_URL = "/api/settings"


def diff(consent: str) -> dict:
    return {"misc_settings_diff": {"telemetry": {"consent": consent}}}


@pytest.fixture
def client(config_factory):
    return TestClient(create_app(config_factory()))


class RecordingSink:
    """Stands in for the live sink to observe propagation."""

    def __init__(self, enabled: bool = True):
        self._enabled = enabled
        self.events: list = []
        self.decisions: list[TelemetryDecision] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    def emit(self, event):
        self.events.append(event)

    def on_decision_changed(self, decision: TelemetryDecision) -> None:
        self.decisions.append(decision)
        self._enabled = decision.enabled
        if not decision.enabled:
            self.events.clear()

    async def aclose(self):
        pass


# ── persistence ───────────────────────────────────────────────────────────


def test_consent_is_written_and_read_through_misc_settings(client, config_factory):
    with client as c:
        assert c.patch(SETTINGS_URL, json=diff("granted")).status_code == 200
        body = c.get(SETTINGS_URL).json()

    assert body["misc_settings"]["telemetry"]["consent"] == "granted"

    settings = ServerStores.from_config(config_factory()).settings.load()
    assert settings is not None
    assert resolve(settings.misc_settings, env={}).enabled is True


def test_consent_survives_a_server_restart(
    client, config_factory, temp_persistence_dir
):
    with client as c:
        c.patch(SETTINGS_URL, json=diff("granted"))

    # Freshly built stores, as the next server process would have.
    settings = ServerStores.from_config(config_factory()).settings.load()
    assert settings is not None
    assert resolve(settings.misc_settings, env={}).enabled is True


def test_unrelated_misc_settings_are_preserved(client):
    with client as c:
        c.patch(SETTINGS_URL, json={"misc_settings_diff": {"theme": "dark"}})
        c.patch(SETTINGS_URL, json=diff("granted"))
        body = c.get(SETTINGS_URL).json()

    assert body["misc_settings"]["theme"] == "dark"
    assert body["misc_settings"]["telemetry"]["consent"] == "granted"


def test_consent_does_not_appear_as_a_typed_settings_field(client):
    with client as c:
        body = c.patch(SETTINGS_URL, json=diff("granted")).json()
    assert "telemetry_consent" not in body


# ── propagation to the live sink ──────────────────────────────────────────


def test_granting_consent_notifies_the_sink(client, monkeypatch):
    import openhands.agent_server.telemetry.service as service_mod

    sink = RecordingSink(enabled=False)
    with client as c:
        # After startup: the lifespan builds its own sink and would clobber this.
        monkeypatch.setattr(service_mod, "_telemetry_sink", sink)
        assert c.patch(SETTINGS_URL, json=diff("granted")).status_code == 200

    assert sink.decisions, "settings write did not re-resolve the decision"
    assert sink.decisions[-1].enabled is True
    assert sink.enabled is True


def test_revoking_consent_discards_queued_events(client, monkeypatch):
    """The unchanged acceptance criterion, now via the settings path."""
    import openhands.agent_server.telemetry.service as service_mod

    sink = RecordingSink(enabled=True)
    sink.events.extend(["queued-1", "queued-2", "queued-3"])
    with client as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", sink)
        assert c.patch(SETTINGS_URL, json=diff("denied")).status_code == 200

    assert sink.decisions[-1].enabled is False
    assert sink.enabled is False
    assert sink.events == [], "revocation did not discard the queue"


def test_an_unrelated_settings_write_still_re_resolves(client, monkeypatch):
    """A misc write that does not touch telemetry is harmless but re-resolved."""
    import openhands.agent_server.telemetry.service as service_mod

    sink = RecordingSink(enabled=False)
    with client as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", sink)
        c.patch(SETTINGS_URL, json={"misc_settings_diff": {"theme": "dark"}})

    assert sink.decisions[-1].enabled is False


def test_a_non_misc_settings_write_does_not_touch_telemetry(client, monkeypatch):
    import openhands.agent_server.telemetry.service as service_mod

    sink = RecordingSink(enabled=True)
    with client as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", sink)
        c.patch(
            SETTINGS_URL,
            json={"conversation_settings_diff": {"max_iterations": 42}},
        )

    assert sink.decisions == []
    assert sink.enabled is True


def test_there_is_no_dedicated_consent_endpoint(client):
    with client as c:
        assert c.get("/api/telemetry/consent").status_code == 404


# ── request-scoped attribution via header ─────────────────────────────────


def test_request_failed_uses_the_distinct_id_header(client, monkeypatch):
    """A 500 attributes to the frontend's PostHog identity when supplied."""
    import openhands.agent_server.telemetry.service as service_mod
    from openhands.agent_server.api import create_app
    from openhands.agent_server.telemetry.factory import (
        DISTINCT_ID_HEADER,
        DiagnosticEventFactory,
        build_runtime_properties,
    )

    captured: list = []

    class _Sink:
        enabled = True

        def emit(self, event):
            captured.append(event)

        def on_decision_changed(self, decision):
            pass

        async def aclose(self):
            pass

    app = create_app()

    @app.get("/api/_boom_header")
    async def _boom():
        raise ValueError("kaboom")

    with TestClient(app, raise_server_exceptions=False) as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", _Sink())
        monkeypatch.setattr(
            service_mod,
            "_event_factory",
            DiagnosticEventFactory(
                runtime=build_runtime_properties(deferred_init=False)
            ),
        )
        r = c.get(
            "/api/_boom_header",
            headers={DISTINCT_ID_HEADER: "phc_frontend_user"},
        )
        assert r.status_code == 500

    assert captured, "request_failed was not emitted"
    assert captured[-1].distinct_id == "phc_frontend_user"


def test_request_failed_without_the_header_is_anonymous(client, monkeypatch):
    import openhands.agent_server.telemetry.service as service_mod
    from openhands.agent_server.api import create_app
    from openhands.agent_server.telemetry.factory import (
        ANONYMOUS_PREFIX,
        DiagnosticEventFactory,
        build_runtime_properties,
    )

    captured: list = []

    class _Sink:
        enabled = True

        def emit(self, event):
            captured.append(event)

        def on_decision_changed(self, decision):
            pass

        async def aclose(self):
            pass

    app = create_app()

    @app.get("/api/_boom_noheader")
    async def _boom():
        raise ValueError("kaboom")

    with TestClient(app, raise_server_exceptions=False) as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", _Sink())
        monkeypatch.setattr(
            service_mod,
            "_event_factory",
            DiagnosticEventFactory(
                runtime=build_runtime_properties(deferred_init=False)
            ),
        )
        assert c.get("/api/_boom_noheader").status_code == 500

    assert captured
    assert captured[-1].distinct_id.startswith(ANONYMOUS_PREFIX)


def test_request_failed_is_emitted_for_an_exception_group(client, monkeypatch):
    """Regression: a BaseExceptionGroup with no HTTPException returned a 500 but
    skipped request_failed telemetry."""
    import openhands.agent_server.telemetry.service as service_mod
    from openhands.agent_server.api import create_app
    from openhands.agent_server.telemetry import models as m
    from openhands.agent_server.telemetry.factory import (
        DiagnosticEventFactory,
        build_runtime_properties,
    )

    captured: list = []

    class _Sink:
        enabled = True

        def emit(self, event):
            captured.append(event)

        def on_decision_changed(self, decision):
            pass

        async def aclose(self):
            pass

    app = create_app()

    @app.get("/api/_boom_group")
    async def _boom():
        raise BaseExceptionGroup("grouped", [ValueError("x"), RuntimeError("y")])

    with TestClient(app, raise_server_exceptions=False) as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", _Sink())
        monkeypatch.setattr(
            service_mod,
            "_event_factory",
            DiagnosticEventFactory(
                runtime=build_runtime_properties(deferred_init=False)
            ),
        )
        assert c.get("/api/_boom_group").status_code == 500

    assert captured, "request_failed not emitted for an exception group"
    assert captured[-1].event_name == m.EventName.REQUEST_FAILED


def test_request_failed_reports_insufficient_storage(monkeypatch):
    sink = RecordingSink()
    app = create_app()

    @app.post("/api/_boom_full")
    async def _boom():
        raise OSError(errno.ENOSPC, "No space left on device")

    with TestClient(app, raise_server_exceptions=False) as c:
        monkeypatch.setattr(service_mod, "_telemetry_sink", sink)
        monkeypatch.setattr(
            service_mod,
            "_event_factory",
            DiagnosticEventFactory(
                runtime=build_runtime_properties(deferred_init=False)
            ),
        )
        assert c.post("/api/_boom_full").status_code == 507

    assert sink.events, "request_failed not emitted for insufficient storage"
    assert sink.events[-1].properties.status_code == 507
