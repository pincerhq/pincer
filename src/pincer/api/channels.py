"""Channel settings API.

- `GET /api/settings/channels/whatsapp`: whether a WhatsApp account is linked
  and, if not, the QR code to scan. For admins, signed in (not an API key):
  whoever scans the code links their account to the bot.
"""

from __future__ import annotations

import base64
import io
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from pincer.api.auth import AdminIdentity
from pincer.config import get_settings_relaxed

if TYPE_CHECKING:
    from pincer.channels.whatsapp import PairingCode
    from pincer.channels.whatsapp_lifecycle import WhatsAppLifecycle

_NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(prefix="/api/settings/channels", tags=["settings"])


class WhatsAppAuthorizationOut(BaseModel):
    """The HTTP status is 200 in every state: `status` is about the WhatsApp account."""

    status: int = Field(description="200 when WhatsApp is connected, 202 while it connects, 404 with no account")
    message: str = Field(description='"ok", "Connecting" or "Not authorized"')
    code: str | None = Field(default=None, description="The QR code as a PNG data URI, for an `<img src>`")
    ttl: int | None = Field(default=None, description="Seconds until the QR code expires and a new one follows")


def _qr_data_uri(code: PairingCode) -> str:
    png = io.BytesIO()
    code.qr(box_size=8, border=4).make_image().save(png)
    return "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()


@router.get("/whatsapp", response_model=WhatsAppAuthorizationOut)
async def whatsapp_authorization(
    identity: AdminIdentity, request: Request, response: Response
) -> WhatsAppAuthorizationOut:
    """The state of the WhatsApp account link. Without one, starts a pairing
    (or joins the running one) and returns its current QR code."""
    lifecycle: WhatsAppLifecycle | None = getattr(request.app.state, "whatsapp", None)
    if lifecycle is None:
        detail = "This process does not run WhatsApp: start it with `pincer run`"
        if not get_settings_relaxed().whatsapp_enabled:
            detail = "WhatsApp is not enabled (PINCER_WHATSAPP_ENABLED)"
        raise HTTPException(status_code=409, detail=detail, headers=_NO_STORE)

    # Here, not at the top: it loads neonize's native library, which the rest of the API can do without.
    from pincer.channels.whatsapp_lifecycle import LinkState, WhatsAppUnavailableError

    response.headers.update(_NO_STORE)
    try:
        state = await lifecycle.authorization()
    except WhatsAppUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e), headers=_NO_STORE) from e
    if not isinstance(state, LinkState):
        return WhatsAppAuthorizationOut(status=404, message="Not authorized", code=_qr_data_uri(state), ttl=state.ttl)
    if state is LinkState.CONNECTING:
        return WhatsAppAuthorizationOut(status=202, message="Connecting")
    return WhatsAppAuthorizationOut(status=200, message="ok")
