"""Tests for the Xcel Itron config flow."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.data_entry_flow import InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xcel_itron.certificates import (
    generate_client_certificate,
)
from custom_components.xcel_itron.const import (
    CONF_CERT_PATH,
    CONF_CREDENTIAL_MODE,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_NAME,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CREDENTIAL_MODE_EXISTING,
    CREDENTIAL_MODE_GENERATE,
    DOMAIN,
)
from custom_components.xcel_itron.meter import (
    HardwareInfo,
    MeterAuthError,
    MeterConnectionError,
    MeterError,
)

USER_INPUT = {
    CONF_HOST: "192.168.1.50",
    CONF_PORT: 8081,
    CONF_NAME: "Test Meter",
    CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_GENERATE,
}


def _write_cert_files(hass) -> tuple[Path, Path, str]:
    cert_pem, key_pem, lfdi = generate_client_certificate()
    cert_path = Path(hass.config.path("xcel_itron/cert.pem"))
    key_path = Path(hass.config.path("xcel_itron/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    return cert_path, key_path, lfdi


def _reconfigure_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.asyncio
async def test_user_form(hass) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"


@pytest.mark.asyncio
async def test_generate_flow(hass) -> None:
    cert_pem, key_pem, lfdi = generate_client_certificate()

    with (
        patch(
            "custom_components.xcel_itron.config_flow.generate_client_certificate",
            return_value=(cert_pem, key_pem, lfdi),
        ),
        patch(
            "custom_components.xcel_itron.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

        assert result["type"] == "form"
        assert result["step_id"] == "lfdi"

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == "create_entry"
    assert result["data"][CONF_CERT_PATH] == f"xcel_itron/{lfdi}/cert.pem"
    assert result["data"][CONF_KEY_PATH] == f"xcel_itron/{lfdi}/key.pem"
    assert Path(hass.config.path(result["data"][CONF_CERT_PATH])).is_file()


@pytest.mark.asyncio
async def test_existing_certificate_flow(hass) -> None:
    _write_cert_files(hass)
    hardware = HardwareInfo(lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50")

    with (
        patch(
            "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(return_value=hardware),
        ),
        patch(
            "custom_components.xcel_itron.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )

        assert result["step_id"] == "existing"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_CERT_PATH] == "xcel_itron/cert.pem"
    assert result["result"].unique_id == "METERLFDI"


@pytest.mark.asyncio
async def test_existing_certificate_invalid_path(hass) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            **USER_INPUT,
            CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CERT_PATH: "xcel_itron/missing.pem",
            CONF_KEY_PATH: "xcel_itron/missing-key.pem",
        },
    )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "invalid_certificate"


@pytest.mark.asyncio
async def test_existing_certificate_cannot_connect(hass) -> None:
    _write_cert_files(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterConnectionError("boom")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "cannot_connect"


@pytest.mark.asyncio
async def test_duplicate_lfdi(hass) -> None:
    cert_pem, key_pem, lfdi = generate_client_certificate()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=lfdi,
        data={
            CONF_HOST: "192.168.1.51",
            CONF_PORT: 8082,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.generate_client_certificate",
        return_value=(cert_pem, key_pem, lfdi),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_duplicate_host_port(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_duplicate_meter_lfdi_different_address(hass) -> None:
    _write_cert_files(hass)
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="METERLFDI",
        data={
            CONF_HOST: "192.168.1.51",
            CONF_PORT: 8082,
            CONF_NAME: "Existing Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    existing.add_to_hass(hass)

    hardware = HardwareInfo(
        lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50"
    )

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(return_value=hardware),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_reconfigure_duplicate_host_port(hass) -> None:
    first = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "First Meter",
            CONF_CERT_PATH: "xcel_itron/first/cert.pem",
            CONF_KEY_PATH: "xcel_itron/first/key.pem",
        },
    )
    first.add_to_hass(hass)

    second = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.51",
            CONF_PORT: 8082,
            CONF_NAME: "Second Meter",
            CONF_CERT_PATH: "xcel_itron/second/cert.pem",
            CONF_KEY_PATH: "xcel_itron/second/key.pem",
        },
    )
    second.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": second.entry_id},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.168.1.50", CONF_PORT: 8081},
    )

    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_zeroconf_discovery(hass) -> None:
    discovery = Mock()
    discovery.ip_address = "192.168.1.50"
    discovery.port = 8081
    discovery.name = "Xcel Meter._smartenergy._tcp.local."

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "zeroconf"},
        data=discovery,
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"

    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == "192.168.1.50"
    assert defaults[CONF_PORT] == 8081


@pytest.mark.asyncio
async def test_options_flow(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 60}
    )

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_SCAN_INTERVAL: 60}


@pytest.mark.asyncio
async def test_reconfigure_form(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"

    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == "192.168.1.50"
    assert defaults[CONF_PORT] == 8081


@pytest.mark.asyncio
async def test_whitespace_host_rejected(hass) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )

    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {**USER_INPUT, CONF_HOST: "   "}
        )

    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.asyncio
async def test_reconfigure_whitespace_host_rejected(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )

    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "   ", CONF_PORT: 8081}
        )

    assert entry.data[CONF_HOST] == "192.168.1.50"


@pytest.mark.asyncio
async def test_generate_flow_certificate_failure(hass) -> None:
    with patch(
        "custom_components.xcel_itron.config_flow.generate_client_certificate",
        side_effect=RuntimeError("boom"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )

    assert result["type"] == "abort"
    assert result["reason"] == "certificate_generation_failed"


@pytest.mark.asyncio
async def test_generate_flow_write_failure(hass) -> None:
    with patch(
        "custom_components.xcel_itron.config_flow.write_credentials",
        side_effect=OSError("boom"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == "abort"
    assert result["reason"] == "certificate_generation_failed"


@pytest.mark.asyncio
async def test_existing_certificate_invalid_auth(hass) -> None:
    _write_cert_files(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterAuthError("rejected")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "invalid_auth"


@pytest.mark.asyncio
async def test_existing_certificate_invalid_content(hass) -> None:
    cert_path = Path(hass.config.path("invalid/cert.pem"))
    key_path = Path(hass.config.path("invalid/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text("not a certificate")
    key_path.write_text("not a key")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            **USER_INPUT,
            CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CERT_PATH: "invalid/cert.pem",
            CONF_KEY_PATH: "invalid/key.pem",
        },
    )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "invalid_certificate"


@pytest.mark.asyncio
async def test_existing_certificate_client_creation_fails(hass) -> None:
    _write_cert_files(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient",
        side_effect=OSError("boom"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "invalid_certificate"


@pytest.mark.asyncio
async def test_existing_certificate_unknown_error(hass) -> None:
    _write_cert_files(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterError("boom")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_EXISTING,
            },
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_CERT_PATH: "xcel_itron/cert.pem",
                CONF_KEY_PATH: "xcel_itron/key.pem",
            },
        )

    assert result["type"] == "form"
    assert result["errors"]["base"] == "unknown"


@pytest.mark.asyncio
async def test_zeroconf_uses_ip_addresses_fallback(hass) -> None:
    discovery = Mock()
    discovery.ip_address = None
    discovery.ip_addresses = ["192.168.1.50"]
    discovery.port = 8081
    discovery.name = "Xcel Meter._smartenergy._tcp.local."

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "zeroconf"},
        data=discovery,
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == "192.168.1.50"


@pytest.mark.asyncio
async def test_zeroconf_without_address_aborts(hass) -> None:
    discovery = Mock()
    discovery.ip_address = None
    discovery.ip_addresses = []
    discovery.hostname = None
    discovery.host = None
    discovery.port = 8081
    discovery.name = "Xcel Meter._smartenergy._tcp.local."

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "zeroconf"},
        data=discovery,
    )

    assert result["type"] == "abort"
    assert result["reason"] == "cannot_connect"


@pytest.mark.asyncio
async def test_reconfigure_updates_entry(hass) -> None:
    _write_cert_files(hass)
    entry = _reconfigure_entry(hass)
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.xcel_itron.config_flow.XcelMeterClient.async_close",
            new=close,
        ),
        patch(
            "custom_components.xcel_itron.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.1.60", CONF_PORT: 8082},
        )
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.60"
    assert entry.data[CONF_PORT] == 8082
    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconfigure_allows_same_address(hass) -> None:
    _write_cert_files(hass)
    entry = _reconfigure_entry(hass)

    with (
        patch(
            "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.xcel_itron.config_flow.XcelMeterClient.async_close",
            new=AsyncMock(),
        ),
        patch(
            "custom_components.xcel_itron.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.1.50", CONF_PORT: 8081},
        )
        await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.asyncio
async def test_reconfigure_cannot_connect(hass) -> None:
    _write_cert_files(hass)
    entry = _reconfigure_entry(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterConnectionError("boom")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.1.60", CONF_PORT: 8082},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_HOST] == "192.168.1.50"


@pytest.mark.asyncio
async def test_reconfigure_invalid_auth(hass) -> None:
    _write_cert_files(hass)
    entry = _reconfigure_entry(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterAuthError("rejected")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.1.60", CONF_PORT: 8082},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.asyncio
async def test_reconfigure_unknown_error(hass) -> None:
    _write_cert_files(hass)
    entry = _reconfigure_entry(hass)

    with patch(
        "custom_components.xcel_itron.config_flow.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterError("boom")),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "reconfigure", "entry_id": entry.entry_id},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "192.168.1.60", CONF_PORT: 8082},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "unknown"}


@pytest.mark.asyncio
async def test_reconfigure_invalid_certificate(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/missing/cert.pem",
            CONF_KEY_PATH: "xcel_itron/missing/key.pem",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "192.168.1.60", CONF_PORT: 8082},
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_certificate"}
