"""Hand a new password or API key to the identity it belongs to (issue #471).

The secret is emailed to the identity's address through `services.mail`:
SMTP through the instance's own sender (`system.mail`, from the app settings
or the env), else the Google Workspace integration's Gmail. Without an
address, a way to send, or a successful send, the admin is asked whether to
show the credentials in the console instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import typer
from rich.markup import escape

from pincer.cli._shared import console

logger = logging.getLogger(__name__)

_SUBJECT = "Your Pincer sign-in"

#: Exit code of a command whose new secret was neither emailed nor shown.
UNDELIVERED_EXIT = 3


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
    """Email the credentials to the one address `email` holds; True when they were sent."""
    from pincer.services.mail import SMTP_FIELDS, outgoing_mail, single_address, smtp_env, smtp_missing, system_mail

    address = single_address(email)
    if address is None:
        console.print(
            f"[yellow]'{escape(email)}' is not a single email address, so the credentials were not emailed.[/yellow]"
        )
        return False

    try:
        system = await system_mail()
    except Exception as e:
        # A broken settings schema (e.g. an env var the field refuses): the
        # credential is already saved, so go on to the console fallback.
        logger.debug("Reading system.mail failed", exc_info=True)
        console.print(
            f"[yellow]The mail settings cannot be read ({escape(str(e))}), "
            "so the credentials were not emailed.[/yellow]"
        )
        return False
    missing = smtp_missing(system)
    if missing and len(missing) < len(SMTP_FIELDS):
        console.print(
            f"[yellow]SMTP is only partly configured, so it is not used: {', '.join(missing)} unset.[/yellow]"
        )

    transport = outgoing_mail(system)
    if transport is None:
        names = ", ".join(smtp_env(field) for field in SMTP_FIELDS)
        console.print(
            f"[yellow]No mail is configured (system.mail in the app settings, {names}, or Google Workspace), "
            f"so the credentials were not emailed to {escape(address)}.[/yellow]"
        )
        return False
    try:
        await transport.send(address, _SUBJECT, _body(name, kind, secret))
    except Exception as e:
        # An expected failure (refused connection, bad login): the line below says
        # what went wrong. The CLI sets up no logging, so anything above DEBUG
        # would reach the terminal as a traceback through logging's last resort.
        logger.debug("Emailing the credentials of '%s' via %s failed", name, transport.name, exc_info=True)
        console.print(
            f"[yellow]Could not email the credentials to {escape(address)} via {transport.name}: "
            f"{escape(str(e))}[/yellow]"
        )
        return False
    console.print(f"[green]Username and {kind.noun} emailed to {escape(address)} via {transport.name}.[/green]")
    return True


def _confirmed(question: str) -> bool:
    """The admin's answer; no when nobody can answer (no terminal, EOF, Ctrl-C)."""
    try:
        return typer.confirm(question, default=False)
    except typer.Abort:
        console.print()
        console.print("[yellow]No answer, so nothing is shown.[/yellow]")
        return False


async def deliver(name: str, email: str | None, kind: SecretKind, secret: str, *, admin_knows: bool = False) -> bool:
    """Email `name`'s credentials to `email`, or offer to show them in the console.

    The command has already stored the secret. When it is neither emailed nor
    shown, nobody has it: this says so on stderr and returns False, and the
    command exits with UNDELIVERED_EXIT so a script can tell.

    Args:
        name: The identity, which is also the username.
        email: The identity's address, or None when it has none.
        kind: Whether `secret` is a password or an API key.
        secret: The new password or API key, in clear.
        admin_knows: The admin typed `secret`, so it is never offered in the console.

    Returns:
        True when someone has the secret: emailed, shown, or typed by the admin.
    """
    if not email:
        console.print(f"[yellow]'{name}' has no email, so the credentials were not emailed.[/yellow]")
    elif await _emailed(name, email, kind, secret):
        return True

    if admin_knows:
        console.print(f"[yellow]Pass the {kind.noun} you set on to '{name}' yourself.[/yellow]")
        return True
    if _confirmed(f"Show the username and {kind.noun} in the console?"):
        # Not through rich: it would wrap a long secret and garble a copy-paste.
        typer.echo(f"Username: {name}")
        typer.echo(f"{kind.label}: {secret}")
        console.print("[yellow]Store it now — it is not shown again.[/yellow]")
        return True
    typer.echo(
        f"The new {kind.noun} for '{name}' was neither emailed nor shown, so nobody has it. "
        f"To issue another, run: {kind.reissue.format(name=name)}",
        err=True,
    )
    return False
