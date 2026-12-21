"""What "Allow insecure connection" (`imap_allow_insecure`,
`smtp_allow_insecure`; off by default) permits, shared by the SMTP sender and
the email tools' IMAP client.

Connecting goes in steps: as without the setting (verified), then encrypted
without checking the certificate, then unencrypted. Only a TLS failure
(`is_tls_failure`) or, for SMTP, a server that does not offer the STARTTLS it
is required to use moves to the next step, and no credentials are sent until a
step has connected. When the unencrypted step fails too, the TLS failure
before it is what gets reported: it says what is wrong with the server.
"""

from __future__ import annotations

import logging
import ssl

from pincer.core.log_once import LogOncePerKey

logger = logging.getLogger(__name__)

#: Seconds to wait for the greeting of an unencrypted connection. A TLS port
#: never sends one (it waits for the client's handshake), so do not wait long.
PLAIN_GREETING_TIMEOUT = 10.0

# Warned once per server and mode, not on every message.
_INSECURE_LOG = LogOncePerKey(logger)


# `ssl.SSLError`s about the connection, not about TLS: it ended mid-handshake.
_CONNECTION_LOST = (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError)


def is_tls_failure(exc: BaseException) -> bool:
    """Whether connecting failed on TLS itself: a certificate or handshake
    error, also when a library wrapped it (`raise … from`). A refused
    connection, a failed DNS lookup, a reset or a timeout is not one, and
    neither is a connection that ended during the handshake: a passing fault
    (a load balancer dropping it) must not weaken a server whose TLS is fine.

    Args:
        exc: What connecting raised.

    Returns:
        True when it is such an `ssl.SSLError`, or was raised from one.
    """
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ssl.SSLError):
            return not isinstance(current, _CONNECTION_LOST)
        current = current.__cause__
    return False


def unverified_context() -> ssl.SSLContext:
    """TLS that accepts any certificate.

    Returns:
        A client context that encrypts, but checks neither the certificate
        nor the host name.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def warn_insecure(protocol: str, host: str, port: int, *, encrypted: bool) -> None:
    """Log that a connection fell back to a less secure mode, once per server and mode.

    Args:
        protocol: "IMAP" or "SMTP".
        host: The server's host.
        port: The server's port.
        encrypted: Whether the connection is still encrypted (its certificate
            unchecked), or not at all.
    """
    mode = "encrypted, but the certificate was not verified" if encrypted else "UNENCRYPTED"
    _INSECURE_LOG.log(
        f"{protocol} {host}:{port} {encrypted}",
        "Insecure %s connection to %s:%s: %s. The secure connection failed and "
        '"Allow insecure connection" is on; turn it off once the server has a valid certificate.',
        protocol,
        host,
        port,
        mode,
    )
