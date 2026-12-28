"""`GET /api/settings/channels/whatsapp`, with real authentication."""

from __future__ import annotations

import base64
import io
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from pincer.channels.whatsapp import PairingCode
from pincer.channels.whatsapp_lifecycle import LinkState, WhatsAppUnavailableError
from pincer.config import get_settings_relaxed

if TYPE_CHECKING:
    from tests.conftest import AuthedApp

URL = "/api/settings/channels/whatsapp"


@pytest.fixture
def api(authed_app: AuthedApp) -> AuthedApp:
    authed_app.run(lambda: authed_app.identities.update_profile(authed_app.user_id, {"is_admin": True}))
    return authed_app


def _authorization(api: AuthedApp, **kwargs: object) -> None:
    api.client.app.state.whatsapp = MagicMock(authorization=AsyncMock(**kwargs))


def test_without_an_account_it_returns_a_qr_code_and_its_ttl(api: AuthedApp) -> None:
    from PIL import Image

    _authorization(api, return_value=PairingCode(b"2@pairing", time.monotonic() + 57.5))

    response = api.client.get(URL, headers=api.jwt_headers)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["status"], body["message"]) == (404, "Not authorized")
    assert body["ttl"] in (56, 57)
    prefix, _, data = body["code"].partition(",")
    assert prefix == "data:image/png;base64"
    image = Image.open(io.BytesIO(base64.b64decode(data)))
    assert image.format == "PNG"
    assert image.width == image.height > 100


@pytest.mark.parametrize(("state", "status", "message"), [("connected", 200, "ok"), ("connecting", 202, "Connecting")])
def test_with_an_account_it_says_whether_whatsapp_is_connected(
    api: AuthedApp, state: str, status: int, message: str
) -> None:
    _authorization(api, return_value=LinkState(state))

    response = api.client.get(URL, headers=api.jwt_headers)

    assert response.status_code == 200
    assert response.json() == {"status": status, "message": message, "code": None, "ttl": None}


def test_without_a_code_to_show_it_says_why(api: AuthedApp) -> None:
    _authorization(api, side_effect=WhatsAppUnavailableError("client_outdated: upgrade"))

    response = api.client.get(URL, headers=api.jwt_headers)

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["detail"] == "client_outdated: upgrade"


@pytest.mark.parametrize(("enabled", "reason"), [("false", "not enabled"), ("true", "pincer run")])
def test_without_a_running_channel_it_is_a_conflict(
    api: AuthedApp, monkeypatch: pytest.MonkeyPatch, enabled: str, reason: str
) -> None:
    monkeypatch.setenv("PINCER_WHATSAPP_ENABLED", enabled)
    get_settings_relaxed.cache_clear()

    response = api.client.get(URL, headers=api.jwt_headers)

    assert response.status_code == 409
    assert response.headers["cache-control"] == "no-store"
    assert reason in response.json()["detail"]


def test_only_a_signed_in_admin_may_link_an_account(authed_app: AuthedApp) -> None:
    _authorization(authed_app, return_value=None)
    client = authed_app.client

    assert client.get(URL).status_code == 401
    assert client.get(URL, headers=authed_app.jwt_headers).status_code == 403
    authed_app.run(lambda: authed_app.identities.update_profile(authed_app.user_id, {"is_admin": True}))
    assert client.get(URL, headers=authed_app.api_key_headers).status_code == 403
    client.app.state.whatsapp.authorization.assert_not_awaited()
