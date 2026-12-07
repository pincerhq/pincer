"""Hand a new password or API key to the identity it belongs to (issue #471).

The secret is emailed to the identity's address through `services.mail`:
SMTP from the env, else the Google Workspace integration's Gmail. Without an
address, a way to send, or a successful send, the admin is asked whether to
show the credentials in the console instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import typer

from pincer.cli._shared import console

logger = logging.getLogger(__name__)

_SUBJECT = "Your Pincer sign-in"


@dataclass(frozen=True)
class SecretKind:
    """What is being handed over, and how a lost one is replaced.

    Attributes:
        label: Its name at the start of a line, e.g. "Password".
        noun: Its name inside a sentence, e.g. "password".
        reissue: The command that issues a new one, with ``{name}`` for the identity.
    """

    label: str
    noun: str
    reissue: str


PASSWORD = SecretKind("Password", "password", "pincer identity set-password {name}")
API_KEY = SecretKind("API key", "API key", "pincer identity api-key {name} --force")


def _body(name: str, kind: SecretKind, secret: str) -> str:
    return "\n".join(
        [
            "Hello,",
            "",
            "Here are your credentials for Pincer:",
            "",
            f"Username: {name}",
            f"{kind.label}: {secret}",
            "",
            "Keep them private. If you did not expect this email, tell your Pincer administrator.",
        ]
    )


async def _emailed(name: str, email: str, kind: SecretKind, secret: str) -> bool:
    """Email the credentials; True when they were sent."""
    from pincer.config import get_settings_relaxed
    from pincer.services.mail import SMTP_ENV, outgoing_mail, smtp_missing

    # Relaxed: the CLI runs without the LLM keys the full settings demand.
    settings = get_settings_relaxed()
    missing = smtp_missing(settings)
    if missing and len(missing) < len(SMTP_ENV):
        console.print(
            f"[yellow]SMTP is only partly configured, so it is not used: {', '.join(missing)} unset.[/yellow]"
        )

    transport = outgoing_mail(settings)
    if transport is None:
        console.print(
            f"[yellow]No mail is configured ({', '.join(SMTP_ENV.values())}, or Google Workspace), "
            f"so the credentials were not emailed to {email}.[/yellow]"
        )
        return False
    try:
        await transport.send(email, _SUBJECT, _body(name, kind, secret))
    except Exception as e:
        # The message is the transport's; the secret is only in the body, never in it.
        logger.exception("Emailing the credentials of '%s' via %s failed", name, transport.name)
        console.print(f"[yellow]Could not email the credentials to {email} via {transport.name}: {e}[/yellow]")
        return False
    console.print(f"[green]Username and {kind.noun} emailed to {email} via {transport.name}.[/green]")
    return True


def _confirmed(question: str) -> bool:
    """The admin's answer; no when nobody can answer (no terminal, EOF, Ctrl-C)."""
    try:
        return typer.confirm(question, default=False)
    except typer.Abort:
        console.print()
        console.print("[yellow]No answer, so nothing is shown.[/yellow]")
        return False


async def deliver(name: str, email: str | None, kind: SecretKind, secret: str) -> None:
    """Email `name`'s credentials to `email`, or offer to show them in the console.

    The command has already stored the secret, so this never fails it: a
    declined or unanswerable prompt prints how to issue a new one.

    Args:
        name: The identity, which is also the username.
        email: The identity's address, or None when it has none.
        kind: Whether `secret` is a password or an API key.
        secret: The new password or API key, in clear.
    """
    if not email:
        console.print(f"[yellow]'{name}' has no email, so the credentials were not emailed.[/yellow]")
    elif await _emailed(name, email, kind, secret):
        return

    if _confirmed(f"Show the username and {kind.noun} in the console?"):
        # Not through rich: it would wrap a long secret and garble a copy-paste.
        typer.echo(f"Username: {name}")
        typer.echo(f"{kind.label}: {secret}")
        console.print("[yellow]Store it now — it is not shown again.[/yellow]")
    else:
        console.print(f"[yellow]Not shown. To issue a new {kind.noun}, run: {kind.reissue.format(name=name)}[/yellow]")
