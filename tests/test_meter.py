"""Tests for the meter client and endpoint configuration."""

from __future__ import annotations

import ssl
import stat
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from cryptography import x509
from packaging.version import Version

from custom_components.xcel_itron.certificates import (
    CLIENT_CERT_POLICY,
    compute_lfdi_from_certificate,
    generate_client_certificate,
    resolve_path,
    write_credentials,
)
from custom_components.xcel_itron.meter import (
    MeterAuthError,
    MeterConnectionError,
    MeterProtocolError,
    XcelMeterClient,
    _format_host,
    _is_tls_error,
    create_ssl_context,
    endpoint_data_key,
    load_endpoints,
    normalize_endpoints,
    parse_endpoint_response,
    select_config_version,
    supported_config_versions,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _write_cert(tmp_path: Path) -> tuple[Path, Path, str]:
    cert_pem, key_pem, lfdi = generate_client_certificate()
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    return cert_path, key_path, lfdi


def test_generate_client_certificate() -> None:
    cert_pem, key_pem, lfdi = generate_client_certificate()

    assert key_pem.startswith(b"-----BEGIN PRIVATE KEY-----")
    assert len(lfdi) == 40
    assert lfdi == lfdi.upper()
    assert all(character in "0123456789ABCDEF" for character in lfdi)

    certificate = x509.load_pem_x509_certificate(cert_pem)
    policies = certificate.extensions.get_extension_for_class(x509.CertificatePolicies)
    assert policies.critical is True
    assert policies.value[0].policy_identifier == CLIENT_CERT_POLICY

    key_usage = certificate.extensions.get_extension_for_class(x509.KeyUsage)
    assert key_usage.critical is True
    assert key_usage.value.digital_signature is True

    assert certificate.not_valid_after_utc > datetime.now(UTC)


def test_write_credentials(tmp_path: Path) -> None:
    cert_pem, key_pem, lfdi = generate_client_certificate()
    cert_path, key_path = write_credentials(tmp_path, lfdi, cert_pem, key_pem)

    assert cert_path == f"xcel_itron/{lfdi}/cert.pem"
    assert key_path == f"xcel_itron/{lfdi}/key.pem"
    assert (tmp_path / cert_path).is_file()
    assert (tmp_path / key_path).is_file()
    assert stat.S_IMODE((tmp_path / key_path).stat().st_mode) == 0o600
    assert compute_lfdi_from_certificate(tmp_path / cert_path) == lfdi


def test_create_ssl_context(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    context = create_ssl_context(cert_path, key_path)

    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.maximum_version == ssl.TLSVersion.TLSv1_2


def test_supported_config_versions() -> None:
    assert supported_config_versions() == [
        Version("3.2.39"),
        Version("3.2.50"),
    ]


@pytest.mark.parametrize(
    ("meter_version", "expected"),
    [
        ("3.2.50", "3.2.50"),
        ("3.2.51", "3.2.50"),
        ("3.2.39", "3.2.39"),
        ("3.2.38", "3.2.39"),
        ("3.3.0", "3.2.50"),
        ("not-a-version", "3.2.50"),
    ],
)
def test_select_config_version(meter_version: str, expected: str) -> None:
    selected = select_config_version(
        [Version("3.2.39"), Version("3.2.50")], meter_version
    )
    assert selected == Version(expected)


def test_select_config_version_without_configs() -> None:
    with pytest.raises(MeterProtocolError):
        select_config_version([], "3.2.50")


def test_parse_current_summation_response() -> None:
    endpoints = normalize_endpoints(load_endpoints(Version("3.2.50")))
    endpoint = next(
        item for item in endpoints if item.name == "Current Summation Delivered"
    )

    readings = parse_endpoint_response(
        (FIXTURES / "current_summation.xml").read_text(), endpoint
    )

    assert readings == {
        "timePeriod_start": "2024-01-01T00:00:00Z",
        "value": "123456",
    }


def test_parse_instantaneous_demand_response() -> None:
    endpoints = normalize_endpoints(load_endpoints(Version("3.2.50")))
    endpoint = next(item for item in endpoints if item.name == "Instantaneous Demand")

    readings = parse_endpoint_response(
        (FIXTURES / "instantaneous_demand.xml").read_text(), endpoint
    )

    assert readings == {"value": "1234"}


def test_parse_invalid_xml() -> None:
    endpoints = normalize_endpoints(load_endpoints(Version("3.2.50")))
    endpoint = next(item for item in endpoints if item.name == "Instantaneous Demand")

    with pytest.raises(ET.ParseError):
        parse_endpoint_response("<not-xml", endpoint)


def test_endpoint_data_key() -> None:
    assert endpoint_data_key("/upt/1/mr/1/r", "value") == ("/upt/1/mr/1/r#value")


@pytest.mark.asyncio
async def test_hardware_info(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    client._async_get = AsyncMock(  # type: ignore[method-assign]
        return_value=(FIXTURES / "sdi.xml").read_text()
    )

    hardware = await client.async_get_hardware_info()

    assert hardware.lfdi == "METERLFDI0123456789ABCDEF"
    assert hardware.manufacturer == "Itron"
    assert hardware.sw_version == "3.2.50"


@pytest.mark.asyncio
async def test_hardware_info_missing_field(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    client._async_get = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            '<DeviceCapability xmlns="urn:ieee:std:2030.5:ns">'
            "<lFDI>abc</lFDI><swVer>3.2.50</swVer>"
            "</DeviceCapability>"
        )
    )

    with pytest.raises(MeterProtocolError):
        await client.async_get_hardware_info()


def test_tls_error_classification() -> None:
    assert _is_tls_error(ssl.SSLError("bad certificate"))
    assert not _is_tls_error(ConnectionRefusedError("Connection refused"))


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("192.168.1.50", "192.168.1.50"),
        ("meter.local", "meter.local"),
        ("fe80::1", "[fe80::1]"),
        ("[fe80::1]", "[fe80::1]"),
        ("fe80::1%eth0", "[fe80::1%eth0]"),
    ],
)
def test_format_host(host: str, expected: str) -> None:
    assert _format_host(host) == expected


class _FakeResponse:
    """Minimal aiohttp response used to capture the requested URL."""

    def __init__(self, text: str) -> None:
        self._text = text

    def raise_for_status(self) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeSession:
    """Minimal aiohttp session used to capture the requested URL."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str) -> _FakeResponse:
        self.urls.append(url)
        return _FakeResponse("ok")


@pytest.mark.asyncio
async def test_async_get_brackets_ipv6_host(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("fe80::1", 8081, cert_path, key_path)
    session = _FakeSession()
    client._session = session  # type: ignore[assignment]

    assert await client.async_get_endpoint("/sdev/sdi") == "ok"
    assert session.urls == ["https://[fe80::1]:8081/sdev/sdi"]


def test_supported_config_versions_ignores_invalid_files(tmp_path: Path) -> None:
    (tmp_path / "endpoints_3_2_50.yaml").write_text("[]")
    (tmp_path / "endpoints_invalid.yaml").write_text("[]")

    assert supported_config_versions(tmp_path) == [Version("3.2.50")]


def test_load_endpoints_invalid_structure(tmp_path: Path) -> None:
    (tmp_path / "endpoints_1_0.yaml").write_text("not: a list\n")

    with pytest.raises(MeterProtocolError):
        load_endpoints(Version("1.0"), tmp_path)


def test_tls_error_classification_from_message() -> None:
    assert _is_tls_error(RuntimeError("sslv3 alert handshake failure"))


def test_client_host_property(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)

    assert client.host == "192.168.1.50"


@pytest.mark.asyncio
async def test_async_open_and_close(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)

    await client.async_open()
    assert client._session is not None

    await client.async_open()
    await client.async_close()
    assert client._session is None

    await client.async_close()


class _RaisingSession:
    """Session whose get() raises before a response is created."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    def get(self, url: str) -> None:
        self.calls += 1
        raise self.error


class _RaisingResponse:
    """Response context manager that raises on entry."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def __aenter__(self) -> None:
        raise self.error

    async def __aexit__(self, *args: object) -> None:
        return None


class _ResponseSession:
    """Session that returns a response raising on entry."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def get(self, url: str) -> _RaisingResponse:
        return _RaisingResponse(self.error)


@pytest.mark.asyncio
async def test_async_get_retries_connection_error(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    session = _RaisingSession(aiohttp.ClientConnectionError("boom"))
    client._session = session  # type: ignore[assignment]

    with (
        patch(
            "custom_components.xcel_itron.meter.asyncio.sleep",
            new=AsyncMock(),
        ),
        pytest.raises(MeterConnectionError),
    ):
        await client.async_get_endpoint("/sdev/sdi")

    assert session.calls == 3


@pytest.mark.asyncio
async def test_async_get_raises_auth_error_on_tls_failure(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    client._session = _RaisingSession(ssl.SSLError("bad certificate"))  # type: ignore[assignment]

    with pytest.raises(MeterAuthError):
        await client.async_get_endpoint("/sdev/sdi")


@pytest.mark.asyncio
async def test_async_get_raises_protocol_error_for_http_error(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    error = aiohttp.ClientResponseError(
        request_info=Mock(),
        history=(),
        status=404,
    )
    client._session = _ResponseSession(error)  # type: ignore[assignment]

    with pytest.raises(MeterProtocolError):
        await client.async_get_endpoint("/sdev/sdi")


@pytest.mark.asyncio
async def test_hardware_info_invalid_xml(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    client._async_get = AsyncMock(return_value="<not-xml")  # type: ignore[method-assign]

    with pytest.raises(MeterProtocolError):
        await client.async_get_hardware_info()


def test_resolve_path_absolute() -> None:
    assert resolve_path("/config", "/tmp/cert.pem") == Path("/tmp/cert.pem")


def test_select_config_version_skips_other_major() -> None:
    selected = select_config_version(
        [Version("2.9.9"), Version("3.2.50")], "3.2.50"
    )

    assert selected == Version("3.2.50")


class _StatusResponse:
    """Response whose raise_for_status can raise a chosen HTTP error."""

    def __init__(self, status: int | None) -> None:
        self._status = status

    def raise_for_status(self) -> None:
        if self._status is not None:
            raise aiohttp.ClientResponseError(
                request_info=Mock(),
                history=(),
                status=self._status,
            )

    async def text(self) -> str:
        return "ok"

    async def __aenter__(self) -> "_StatusResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _SequenceSession:
    """Session returning responses from a fixed status sequence."""

    def __init__(self, statuses: list[int | None]) -> None:
        self.statuses = statuses
        self.calls = 0

    def get(self, url: str) -> _StatusResponse:
        self.calls += 1
        return _StatusResponse(self.statuses.pop(0))


@pytest.mark.asyncio
async def test_async_get_retries_server_error(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    session = _SequenceSession([503, None])
    client._session = session  # type: ignore[assignment]

    with patch(
        "custom_components.xcel_itron.meter.asyncio.sleep",
        new=AsyncMock(),
    ):
        assert await client.async_get_endpoint("/sdev/sdi") == "ok"

    assert session.calls == 2


@pytest.mark.asyncio
async def test_async_get_retries_timeout(tmp_path: Path) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    session = _RaisingSession(TimeoutError("timed out"))
    client._session = session  # type: ignore[assignment]

    with (
        patch(
            "custom_components.xcel_itron.meter.asyncio.sleep",
            new=AsyncMock(),
        ),
        pytest.raises(MeterConnectionError),
    ):
        await client.async_get_endpoint("/sdev/sdi")

    assert session.calls == 3


@pytest.mark.asyncio
async def test_async_get_raises_auth_error_on_tls_client_error(
    tmp_path: Path,
) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    client._session = _RaisingSession(  # type: ignore[assignment]
        aiohttp.ClientConnectionError("sslv3 alert handshake failure")
    )

    with pytest.raises(MeterAuthError):
        await client.async_get_endpoint("/sdev/sdi")


@pytest.mark.asyncio
async def test_async_get_raises_auth_error_for_tls_last_error(
    tmp_path: Path,
) -> None:
    cert_path, key_path, _ = _write_cert(tmp_path)
    client = XcelMeterClient("192.168.1.50", 8081, cert_path, key_path)
    session = _RaisingSession(TimeoutError("sslv3 alert handshake failure"))
    client._session = session  # type: ignore[assignment]

    with (
        patch(
            "custom_components.xcel_itron.meter.asyncio.sleep",
            new=AsyncMock(),
        ),
        pytest.raises(MeterAuthError),
    ):
        await client.async_get_endpoint("/sdev/sdi")

    assert session.calls == 3
