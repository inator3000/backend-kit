"""``sslmode`` and the other libpq TLS options in the API's database URL.

Hosted PostgreSQL hands out ``postgresql://...?sslmode=require``. The API's
driver (asyncpg) must read such a URL as the migrations' (psycopg2) does, and
a mode that checks the server's certificate must keep checking it. A stand-in
server answers the TLS request and notes how the client went on.
"""

from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from inator_backend_kit.database import EngineConfig, create_async_session_bundle

SSL_REQUEST = 80877103


@pytest.fixture(autouse=True)
def no_ambient_tls_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("PGSSLMODE", "PGSSLROOTCERT", "PGSSLCRL", "PGSSLCERT", "PGSSLKEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nobody"))


def certificate(directory: Path, name: str) -> tuple[Path, Path]:
    """A self-signed certificate for the host name ``localhost``."""

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    signed = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / f"{name}.crt", directory / f"{name}.key"
    cert_path.write_bytes(signed.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@asynccontextmanager
async def server(cert: Path, key: Path, *, tls: bool = True) -> AsyncIterator[tuple[int, list[str]]]:
    """Its port, and how each client that got as far sent its credentials."""

    seen: list[str] = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            packet = await reader.readexactly(8)
            if int.from_bytes(packet[4:]) != SSL_REQUEST:
                seen.append("plain")
                return
            writer.write(b"S" if tls else b"N")
            await writer.drain()
            if tls:
                await writer.start_tls(context)
            await reader.readexactly(8)
            seen.append("tls" if tls else "plain")
        except (OSError, EOFError, ssl.SSLError):
            pass
        finally:
            writer.close()

    listening = await asyncio.start_server(answer, "127.0.0.1", 0)
    try:
        yield listening.sockets[0].getsockname()[1], seen
    finally:
        listening.close()


async def connects(host: str, port: int, query: str) -> None:
    bundle = create_async_session_bundle(
        f"postgresql+asyncpg://app:secret@{host}:{port}/app?{query}",
        config=EngineConfig(pool_size=1),
    )
    try:
        # The stand-in hangs up after the first packet: it never succeeds.
        with pytest.raises(Exception):
            async with asyncio.timeout(10), bundle.engine.connect():
                pass
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "host", "seen"),
    [
        ("sslmode=disable", "localhost", "plain"),
        ("sslmode=require", "localhost", "tls"),
        ("sslmode=verify-ca&sslrootcert={own}", "127.0.0.1", "tls"),
        ("sslmode=verify-ca&sslrootcert={other}", "localhost", None),
        ("sslmode=verify-full&sslrootcert={own}", "localhost", "tls"),
        ("sslmode=verify-full&sslrootcert={own}", "127.0.0.1", None),
        ("sslmode=verify-full&sslrootcert={other}", "localhost", None),
        # asyncpg's own spelling of the mode takes the file too.
        ("ssl=verify-full&sslrootcert={other}", "localhost", None),
        # Nothing to check the certificate with: refused, not skipped.
        ("sslmode=verify-ca", "localhost", None),
        ("sslmode=verify-full", "localhost", None),
        # A root certificate makes libpq's require check it.
        ("sslmode=require&sslrootcert={other}", "localhost", None),
        # The system's authorities do not know the stand-in.
        ("sslmode=verify-full&sslrootcert=system", "localhost", None),
        ("sslrootcert=system", "localhost", None),
        # Neither offers what asyncpg lacks, so both may be left out.
        ("sslmode=require&channel_binding=prefer", "localhost", "tls"),
    ],
)
async def test_the_mode_means_what_it_means_to_libpq(
    tmp_path: Path, query: str, host: str, seen: str | None
) -> None:
    own, own_key = certificate(tmp_path, "own")
    other, _other_key = certificate(tmp_path, "other")
    async with server(own, own_key) as (port, credentials):
        await connects(host, port, query.format(own=own, other=other))

    assert set(credentials) == ({seen} if seen else set())


@pytest.mark.asyncio
async def test_the_systems_authorities_check_name_and_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own, own_key = certificate(tmp_path, "own")
    monkeypatch.setenv("SSL_CERT_FILE", str(own))
    async with server(own, own_key) as (port, credentials):
        await connects("127.0.0.1", port, "sslmode=verify-full&sslrootcert=system")
        assert credentials == []
        await connects("localhost", port, "sslmode=verify-full&sslrootcert=system")
        assert set(credentials) == {"tls"}


@pytest.mark.asyncio
async def test_a_server_without_tls_gets_no_credentials_when_it_is_required(
    tmp_path: Path,
) -> None:
    async with server(*certificate(tmp_path, "own"), tls=False) as (port, credentials):
        await connects("localhost", port, "sslmode=require")

    assert credentials == []


@pytest.mark.parametrize(
    ("query", "named"),
    [
        ("sslmode=verify", "sslmode"),
        ("sslmode=require&sslmode=disable", "sslmode"),
        ("sslmode=disable&ssl=verify-full", "sslmode"),
        ("sslmode=require&sslrootcert=system", "sslrootcert"),
        ("sslmode=require&channel_binding=require", "channel_binding"),
    ],
)
def test_an_option_it_cannot_honour_stops_the_start_and_is_named(query: str, named: str) -> None:
    with pytest.raises(ValueError, match=named) as refused:
        create_async_session_bundle(f"postgresql+asyncpg://app:secret@db.test/app?{query}")

    assert "secret" not in str(refused.value)
