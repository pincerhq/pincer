""" "Allow insecure connection" for IMAP and SMTP (issue #516), against local
servers with a trusted certificate, a self-signed one, or no TLS."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import logging
import ssl
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import aiosmtplib
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pincer.core.log_once import LogOncePerKey
from pincer.services.mail import SystemMailSettings, mail, send_smtp, tls
from pincer.tools.builtin.email_tools import EmailAccount
from pincer.tools.builtin.email_tools.tools import _get_imap_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

HOST = "127.0.0.1"
PASSWORD = "s3cret-pw"


@pytest.fixture(scope="module")
def cert(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A self-signed certificate for 127.0.0.1, with its key, in one PEM file."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mail.test")])
    now = datetime.datetime.now(datetime.UTC)
    built = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, True, False, False, False),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("cert") / "server.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + built.public_bytes(serialization.Encoding.PEM)
    )
    return path


@pytest.fixture
def trusted(cert: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The system trusts the test certificate."""
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "_INSECURE_LOG", LogOncePerKey(tls.logger))


@dataclass
class Server:
    port: int = 0
    connections: int = 0
    #: Whether each login arrived encrypted.
    logins: list[bool] = field(default_factory=list)
    messages: int = 0
    reject_login: bool = False
    drop_on_data: bool = False
    #: SMTP: offer STARTTLS only on the first this many connections.
    starttls_connections: int = 99
    #: IMAP: more capabilities to list.
    capabilities: str = ""
    #: IMAP: never answer CAPABILITY after this many.
    capability_answers: int = 99
    open: int = 0


def _encrypted(writer: asyncio.StreamWriter) -> bool:
    return writer.get_extra_info("ssl_object") is not None


@pytest.fixture
async def serve(cert: Path) -> AsyncIterator[Callable[..., Awaitable[Server]]]:
    """Start a fake IMAP or SMTP server: `implicit` TLS, `starttls`, or neither."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert)
    running: list[asyncio.Server] = []

    async def smtp(server: Server, starttls: bool, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(b"220 mail.test\r\n")
        offered = server.connections <= server.starttls_connections
        while line := (await r.readline()).decode(errors="replace").strip():
            verb = line.split()[0].upper()
            if verb == "EHLO":
                offer = b"250-STARTTLS\r\n" if starttls and offered and not _encrypted(w) else b""
                w.write(b"250-mail.test\r\n" + offer + b"250 AUTH PLAIN\r\n")
            elif verb == "STARTTLS":
                w.write(b"220 go\r\n")
                await w.drain()
                await w.start_tls(context)
            elif verb == "AUTH":
                server.logins.append(_encrypted(w))
                w.write(b"535 no\r\n" if server.reject_login else b"235 ok\r\n")
            elif verb == "DATA":
                server.messages += 1
                w.write(b"354 go\r\n")
                await r.readuntil(b"\r\n.\r\n")
                if server.drop_on_data:
                    return
                w.write(b"250 ok\r\n")
            elif verb == "QUIT":
                w.write(b"221 bye\r\n")
                return
            else:
                w.write(b"250 ok\r\n")

    async def imap(server: Server, _starttls: bool, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(b"* OK ready\r\n")
        while line := (await r.readline()).decode(errors="replace").strip():
            tag, verb, *_ = [*line.split(), "", ""]
            if verb == "CAPABILITY":
                server.capability_answers -= 1
                if server.capability_answers < 0:
                    continue
                w.write(f"* CAPABILITY IMAP4rev1 {server.capabilities}\r\n".encode())
            elif verb == "LOGIN":
                server.logins.append(_encrypted(w))
                if server.reject_login:
                    w.write(f"{tag} NO bad\r\n".encode())
                    continue
            elif verb == "LOGOUT":
                w.write(b"* BYE\r\n")
            w.write(f"{tag} OK done\r\n".encode())

    async def broken(server: Server, _starttls: bool, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        """A TLS port whose handshake always fails: silent until the client speaks."""
        if await r.read(1024):
            w.write(b"\x15\x03\x03\x00\x02\x02\x28")  # alert: fatal, handshake_failure

    async def start(protocol: str, *, implicit: bool = False, starttls: bool = False, **options: Any) -> Server:
        server = Server(**options)
        talk = {"smtp": smtp, "imap": imap, "broken": broken}[protocol]

        async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            server.connections += 1
            server.open += 1
            try:
                with contextlib.suppress(OSError, asyncio.IncompleteReadError):
                    await talk(server, starttls, r, w)
                    await w.drain()
            finally:
                server.open -= 1
                w.close()

        listener = await asyncio.start_server(handle, HOST, 0, ssl=context if implicit else None)
        running.append(listener)
        server.port = listener.sockets[0].getsockname()[1]
        return server

    yield start
    for listener in running:
        listener.close()


def _account(port: int, **fields: Any) -> EmailAccount:
    return EmailAccount(
        imap_host=HOST,
        imap_port=port,
        smtp_host=HOST,
        smtp_port=port,
        username="me@test.org",
        password=PASSWORD,
        **fields,
    )


def _like_port(monkeypatch: pytest.MonkeyPatch, port: int) -> None:
    """Treat the server's random port as 465 or 587."""
    real = mail._smtp_tls
    monkeypatch.setattr(mail, "_smtp_tls", lambda _port: real(port))


async def _send(account: EmailAccount) -> None:
    await send_smtp("you@test.org", "Hi", "Hello", account=account)


async def _until_closed(server: Server) -> None:
    async with asyncio.timeout(2):
        while server.open:
            await asyncio.sleep(0.01)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == tls.logger.name]


# ── SMTP ─────────────────────────────────────────────────────────────

SMTP_SERVERS = [(465, {"implicit": True}), (587, {"starttls": True})]


@pytest.mark.parametrize(("port", "server_tls"), SMTP_SERVERS)
async def test_smtp_with_a_valid_certificate_stays_verified(
    port: int, server_tls: dict[str, bool], serve: Any, trusted: None, monkeypatch: Any, caplog: Any
) -> None:
    _like_port(monkeypatch, port)
    server = await serve("smtp", **server_tls)
    account = _account(server.port, smtp_allow_insecure=True)
    assert (await mail._working_smtp_tls(account)).validate_certs is True
    await _send(account)
    assert (server.logins, server.messages) == ([True], 1)
    assert _warnings(caplog) == []


@pytest.mark.parametrize(("port", "server_tls"), SMTP_SERVERS)
async def test_smtp_self_signed(
    port: int, server_tls: dict[str, bool], serve: Any, monkeypatch: Any, caplog: Any
) -> None:
    _like_port(monkeypatch, port)
    server = await serve("smtp", **server_tls)
    # Off, also when IMAP's setting is on.
    with pytest.raises((aiosmtplib.SMTPException, ssl.SSLError)):
        await _send(_account(server.port, imap_allow_insecure=True))
    assert server.logins == []

    for _ in range(2):
        await _send(_account(server.port, smtp_allow_insecure=True))
    assert (server.logins, server.messages) == ([True, True], 2)
    [warning] = _warnings(caplog)  # once per server and mode
    assert f"SMTP connection to {HOST}:{server.port}" in warning
    assert "not verified" in warning
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize("port", [465, 587])
async def test_smtp_without_tls(port: int, serve: Any, monkeypatch: Any, caplog: Any) -> None:
    _like_port(monkeypatch, port)
    server = await serve("smtp")
    with pytest.raises(aiosmtplib.SMTPException):
        await _send(_account(server.port))
    assert server.logins == []

    await _send(_account(server.port, smtp_allow_insecure=True))
    assert (server.logins, server.messages) == ([False], 1)
    [warning] = _warnings(caplog)
    assert "UNENCRYPTED" in warning


async def test_smtp_starttls_on_a_tls_port_is_still_encrypted(serve: Any, monkeypatch: Any, caplog: Any) -> None:
    _like_port(monkeypatch, 465)
    server = await serve("smtp", starttls=True)
    await _send(_account(server.port, smtp_allow_insecure=True))
    assert server.logins == [True]
    [warning] = _warnings(caplog)
    assert "UNENCRYPTED" not in warning


async def test_smtp_is_held_to_the_encryption_it_found(serve: Any, monkeypatch: Any) -> None:
    """The third connection finds STARTTLS; the one that sends is not offered it."""
    _like_port(monkeypatch, 465)
    server = await serve("smtp", starttls=True, starttls_connections=3)
    with pytest.raises(aiosmtplib.SMTPException, match="STARTTLS"):
        await _send(_account(server.port, smtp_allow_insecure=True))
    assert (server.connections, server.logins, server.messages) == (4, [], 0)


async def test_smtp_reports_the_tls_failure_when_nothing_works(serve: Any, monkeypatch: Any) -> None:
    _like_port(monkeypatch, 465)
    monkeypatch.setattr(mail, "PLAIN_GREETING_TIMEOUT", 0.2)
    server = await serve("broken")
    with pytest.raises(aiosmtplib.SMTPConnectError, match="(?i)handshake"):
        await _send(_account(server.port, smtp_allow_insecure=True))
    await _until_closed(server)


async def test_smtp_closes_the_probe_when_quit_fails(serve: Any, monkeypatch: Any) -> None:
    _like_port(monkeypatch, 465)
    server = await serve("smtp", implicit=True)
    with patch("aiosmtplib.SMTP.quit", AsyncMock(side_effect=TimeoutError())):
        await mail._working_smtp_tls(_account(server.port, smtp_allow_insecure=True))
    await _until_closed(server)


@pytest.mark.parametrize("error", [ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError])
def test_a_connection_lost_during_the_handshake_is_not_a_tls_failure(error: type[ssl.SSLError]) -> None:
    lost = error(8, "EOF occurred in violation of protocol")
    wrapped = aiosmtplib.SMTPConnectError("Error connecting")
    wrapped.__cause__ = lost
    assert not tls.is_tls_failure(lost)
    assert not tls.is_tls_failure(wrapped)
    assert tls.is_tls_failure(ssl.SSLCertVerificationError(1, "certificate verify failed"))
    assert tls.is_tls_failure(ssl.SSLError(1, "WRONG_VERSION_NUMBER"))


async def test_smtp_does_not_fall_back_when_the_handshake_is_cut_short() -> None:
    error = aiosmtplib.SMTPConnectError("Error connecting")
    error.__cause__ = ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
    with (
        patch("aiosmtplib.SMTP.connect", AsyncMock(side_effect=error)) as connect,
        pytest.raises(aiosmtplib.SMTPConnectError),
    ):
        await _send(_account(465, smtp_allow_insecure=True))
    connect.assert_awaited_once()


async def test_transactional_mail_follows_the_system_mail_setting(serve: Any, monkeypatch: Any) -> None:
    """Invitations (`outgoing_mail`) and alerts (`alerts._send`)."""
    from pincer.observability import alerts
    from pincer.services import mail as mail_package

    _like_port(monkeypatch, 465)
    server = await serve("smtp", implicit=True)
    system = SystemMailSettings.model_validate(
        {"smtp_host": HOST, "smtp_port": server.port, "username": "pincer@test.org", "password": PASSWORD}
    )
    settings = SimpleNamespace(ops_alert_email="ops@test.org")

    for allowed, sent in ((False, 0), (True, 2)):
        current = system.model_copy(update={"smtp_allow_insecure": allowed})
        monkeypatch.setattr(mail_package, "system_mail", AsyncMock(return_value=current))
        transport = mail_package.outgoing_mail(current)
        assert transport is not None
        with contextlib.nullcontext() if allowed else pytest.raises(aiosmtplib.SMTPException):
            await transport.send("new@test.org", "Welcome", "Hello")
        await alerts._send(settings, "Disk full", "critical")
        assert server.messages == sent


async def test_smtp_rejected_login_is_tried_once(serve: Any, monkeypatch: Any) -> None:
    _like_port(monkeypatch, 465)
    server = await serve("smtp", implicit=True, reject_login=True)
    with pytest.raises(aiosmtplib.SMTPAuthenticationError):
        await _send(_account(server.port, smtp_allow_insecure=True))
    assert server.logins == [True]


async def test_smtp_never_sends_twice(serve: Any, monkeypatch: Any) -> None:
    _like_port(monkeypatch, 465)
    server = await serve("smtp", implicit=True, drop_on_data=True)
    with pytest.raises(aiosmtplib.SMTPException):
        await _send(_account(server.port, smtp_allow_insecure=True))
    assert server.messages == 1


@pytest.mark.parametrize("error", [ConnectionRefusedError("no"), TimeoutError(), ConnectionResetError("reset")])
async def test_smtp_only_a_tls_failure_falls_back(error: Exception) -> None:
    with (
        patch("aiosmtplib.SMTP.connect", AsyncMock(side_effect=error)) as connect,
        pytest.raises(type(error)),
    ):
        await _send(_account(465, smtp_allow_insecure=True))
    connect.assert_awaited_once()


# ── IMAP ─────────────────────────────────────────────────────────────


async def test_imap_with_a_valid_certificate_stays_verified(serve: Any, trusted: None, caplog: Any) -> None:
    server = await serve("imap", implicit=True)
    client = await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    await client.logout()
    assert (server.connections, server.logins) == (1, [True])
    assert _warnings(caplog) == []


async def test_imap_self_signed(serve: Any, caplog: Any) -> None:
    server = await serve("imap", implicit=True)
    # Off, also when SMTP's setting is on.
    with pytest.raises(ssl.SSLError):
        await _get_imap_client(_account(server.port, smtp_allow_insecure=True))

    client = await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    await client.logout()
    assert server.logins == [True]
    [warning] = _warnings(caplog)
    assert "IMAP" in warning
    assert "not verified" in warning
    assert PASSWORD not in caplog.text


async def test_imap_without_tls(serve: Any, caplog: Any) -> None:
    server = await serve("imap")
    with pytest.raises(ssl.SSLError):
        await _get_imap_client(_account(server.port))

    client = await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    await client.logout()
    assert server.logins == [False]
    [warning] = _warnings(caplog)
    assert "UNENCRYPTED" in warning


@pytest.mark.parametrize("capability", ["STARTTLS", "StartTLS", "LOGINDISABLED", "LoginDisabled"])
async def test_imap_does_not_log_in_unencrypted_when_the_server_says_not_to(
    capability: str, serve: Any, caplog: Any
) -> None:
    server = await serve("imap", capabilities=capability)
    with pytest.raises(RuntimeError, match="usually 993"):
        await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    assert server.logins == []
    assert _warnings(caplog) == []


async def test_imap_reports_the_tls_failure_when_nothing_works_and_closes(serve: Any, monkeypatch: Any) -> None:
    from pincer.services import mail as mail_package

    monkeypatch.setattr(mail_package, "PLAIN_GREETING_TIMEOUT", 0.2)
    server = await serve("broken")
    with pytest.raises(ssl.SSLError, match="(?i)handshake"):
        await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    assert server.connections == 3
    await _until_closed(server)


async def test_imap_closes_when_cancelled_while_asking_for_the_capabilities(serve: Any) -> None:
    # The library asks once on the greeting; our own question is left unanswered.
    server = await serve("imap", capability_answers=1)
    task = asyncio.create_task(_get_imap_client(_account(server.port, imap_allow_insecure=True)))
    async with asyncio.timeout(5):
        while server.capability_answers >= 0:
            await asyncio.sleep(0.01)
    assert server.open == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _until_closed(server)
    assert server.logins == []


async def test_imap_rejected_login_is_tried_once(serve: Any) -> None:
    server = await serve("imap", implicit=True, reject_login=True)
    with pytest.raises(RuntimeError, match="IMAP login failed"):
        await _get_imap_client(_account(server.port, imap_allow_insecure=True))
    assert server.logins == [True]


def _no_connection(client: Any, *_args: Any, **_kwargs: Any) -> None:
    client.protocol = SimpleNamespace(transport=None)


@pytest.mark.parametrize("error", [ConnectionRefusedError("no"), TimeoutError(), ConnectionResetError("reset")])
async def test_imap_only_a_tls_failure_falls_back(error: Exception) -> None:
    with (
        patch("aioimaplib.IMAP4.create_client", _no_connection),
        patch("aioimaplib.IMAP4.wait_hello_from_server", AsyncMock(side_effect=error)) as hello,
        pytest.raises(type(error)),
    ):
        await _get_imap_client(_account(993, imap_allow_insecure=True))
    hello.assert_awaited_once()
