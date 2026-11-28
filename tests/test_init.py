"""Tests for setting up and unloading the integration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xcel_itron import _async_update_listener, async_remove_entry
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
    CREDENTIAL_MODE_EXISTING,
    CREDENTIAL_MODE_GENERATE,
    DOMAIN,
)
from custom_components.xcel_itron.meter import (
    HardwareInfo,
    MeterAuthError,
    MeterConnectionError,
    MeterProtocolError,
)

READING_XML = (
    '<Reading xmlns="urn:ieee:std:2030.5:ns">'
    "<timePeriod><start>2024-01-01T00:00:00Z</start></timePeriod>"
    "<value>1234</value></Reading>"
)


def _entry(hass) -> MockConfigEntry:
    cert_pem, key_pem, _ = generate_client_certificate()
    cert_path = Path(hass.config.path("xcel_itron/cert.pem"))
    key_path = Path(hass.config.path("xcel_itron/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)

    return MockConfigEntry(
        domain=DOMAIN,
        title="Test Meter",
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "xcel_itron/cert.pem",
            CONF_KEY_PATH: "xcel_itron/key.pem",
        },
    )


@pytest.mark.asyncio
async def test_setup_and_unload(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    hardware = HardwareInfo(lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50")
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(return_value=hardware),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_endpoint",
            new=AsyncMock(return_value=READING_XML),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_close",
            new=close,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.hardware.lfdi == "METERLFDI"
        assert len(entry.runtime_data.specs) == 37

        state = hass.states.get("sensor.test_meter_instantaneous_demand_value")
        assert state is not None
        assert state.state == "1234.0"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_retries_when_meter_is_unreachable(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
        new=AsyncMock(side_effect=MeterConnectionError("boom")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
async def test_setup_failure_closes_client_when_sensor_specs_fail(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    hardware = HardwareInfo(lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50")
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(return_value=hardware),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_close",
            new=close,
        ),
        patch(
            "custom_components.xcel_itron.build_sensor_specs",
            side_effect=RuntimeError("boom"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    close.assert_awaited_once()
    assert entry.state is ConfigEntryState.SETUP_ERROR


@pytest.mark.asyncio
async def test_setup_failure_closes_client_when_platform_forward_fails(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    hardware = HardwareInfo(lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50")
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(return_value=hardware),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_endpoint",
            new=AsyncMock(return_value=READING_XML),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_close",
            new=close,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=RuntimeError("boom"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    close.assert_awaited_once()
    assert entry.state is ConfigEntryState.SETUP_ERROR


def _credential_entry(
    hass,
    *,
    lfdi: str,
    mode: str,
    directory: str = "xcel_itron",
) -> tuple[MockConfigEntry, Path, Path]:
    cert_path = Path(hass.config.path(f"{directory}/{lfdi}/cert.pem"))
    key_path = Path(hass.config.path(f"{directory}/{lfdi}/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text("cert")
    key_path.write_text("key")

    return (
        MockConfigEntry(
            domain=DOMAIN,
            data={
                CONF_HOST: "192.168.1.50",
                CONF_PORT: 8081,
                CONF_NAME: "Test Meter",
                CONF_CERT_PATH: f"{directory}/{lfdi}/cert.pem",
                CONF_KEY_PATH: f"{directory}/{lfdi}/key.pem",
                CONF_CREDENTIAL_MODE: mode,
            },
        ),
        cert_path,
        key_path,
    )


@pytest.mark.asyncio
async def test_remove_entry_deletes_generated_credentials(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="A" * 40,
        mode=CREDENTIAL_MODE_GENERATE,
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert not cert_path.exists()
    assert not key_path.exists()
    assert not cert_path.parent.exists()


@pytest.mark.asyncio
async def test_remove_entry_keeps_imported_credentials(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="B" * 40,
        mode=CREDENTIAL_MODE_EXISTING,
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_keeps_credentials_outside_generated_dir(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="C" * 40,
        mode=CREDENTIAL_MODE_GENERATE,
        directory="custom",
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_without_credential_paths(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_GENERATE,
        },
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_remove_entry_keeps_credentials_in_different_directories(hass) -> None:
    cert_path = Path(hass.config.path(f"xcel_itron/{'D' * 40}/cert.pem"))
    key_path = Path(hass.config.path(f"xcel_itron/{'E' * 40}/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text("cert")
    key_path.write_text("key")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: f"xcel_itron/{'D' * 40}/cert.pem",
            CONF_KEY_PATH: f"xcel_itron/{'E' * 40}/key.pem",
            CONF_CREDENTIAL_MODE: CREDENTIAL_MODE_GENERATE,
        },
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_keeps_credentials_in_nested_directory(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="F" * 40,
        mode=CREDENTIAL_MODE_GENERATE,
        directory="xcel_itron/nested",
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_keeps_credentials_with_invalid_directory_name(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="not-a-valid-lfdi",
        mode=CREDENTIAL_MODE_GENERATE,
    )

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_tolerates_unlink_failure(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="1" * 40,
        mode=CREDENTIAL_MODE_GENERATE,
    )

    with patch.object(Path, "unlink", side_effect=OSError("boom")):
        await async_remove_entry(hass, entry)
        await hass.async_block_till_done()

    assert cert_path.exists()
    assert key_path.exists()


@pytest.mark.asyncio
async def test_remove_entry_tolerates_rmdir_failure(hass) -> None:
    entry, cert_path, key_path = _credential_entry(
        hass,
        lfdi="2" * 40,
        mode=CREDENTIAL_MODE_GENERATE,
    )
    extra_file = cert_path.parent / "extra.txt"
    extra_file.write_text("keep me")

    await async_remove_entry(hass, entry)
    await hass.async_block_till_done()

    assert not cert_path.exists()
    assert not key_path.exists()
    assert extra_file.exists()


@pytest.mark.asyncio
async def test_update_listener_reloads_entry(hass) -> None:
    entry = _entry(hass)

    with patch.object(
        hass.config_entries,
        "async_reload",
        new=AsyncMock(return_value=True),
    ) as reload:
        await _async_update_listener(hass, entry)

    reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_setup_retries_when_credentials_missing(hass) -> None:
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

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
async def test_setup_retries_when_certificate_unreadable(hass) -> None:
    cert_path = Path(hass.config.path("invalid/cert.pem"))
    key_path = Path(hass.config.path("invalid/key.pem"))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_text("not a certificate")
    key_path.write_text("not a key")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "192.168.1.50",
            CONF_PORT: 8081,
            CONF_NAME: "Test Meter",
            CONF_CERT_PATH: "invalid/cert.pem",
            CONF_KEY_PATH: "invalid/key.pem",
        },
    )
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
async def test_setup_retries_when_client_creation_fails(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    with patch(
        "custom_components.xcel_itron.XcelMeterClient",
        side_effect=OSError("boom"),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.asyncio
async def test_setup_auth_error_creates_issue_and_closes_client(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(side_effect=MeterAuthError("rejected")),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_close",
            new=close,
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    close.assert_awaited_once()

    registry = ir.async_get(hass)
    issue_id = f"credentials_rejected_{entry.entry_id}"
    assert registry.async_get_issue(DOMAIN, issue_id) is not None


@pytest.mark.asyncio
async def test_setup_retries_when_endpoint_config_invalid(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)

    hardware = HardwareInfo(lfdi="METERLFDI", manufacturer="Itron", sw_version="3.2.50")
    close = AsyncMock()

    with (
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_get_hardware_info",
            new=AsyncMock(return_value=hardware),
        ),
        patch(
            "custom_components.xcel_itron.XcelMeterClient.async_close",
            new=close,
        ),
        patch(
            "custom_components.xcel_itron.select_config_version",
            side_effect=MeterProtocolError("boom"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    close.assert_awaited_once()
