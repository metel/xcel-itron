"""The Xcel Itron smart meter integration."""

from __future__ import annotations

import logging
import ssl
from datetime import timedelta
from pathlib import Path

import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .certificates import compute_lfdi_from_certificate, resolve_path
from .const import (
    CERT_DIR,
    CONF_CERT_PATH,
    CONF_CREDENTIAL_MODE,
    CONF_HOST,
    CONF_KEY_PATH,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    CREDENTIAL_MODE_GENERATE,
    DEFAULT_SCAN_INTERVAL,
)
from .coordinator import XcelItronCoordinator
from .meter import (
    MeterAuthError,
    MeterError,
    MeterProtocolError,
    XcelMeterClient,
    load_endpoints,
    normalize_endpoints,
    select_config_version,
    supported_config_versions,
)
from .models import XcelItronRuntimeData
from .repairs import (
    async_create_credentials_issue,
    async_delete_credentials_issue,
)
from .sensor import build_sensor_specs

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

XcelItronConfigEntry = ConfigEntry[XcelItronRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: XcelItronConfigEntry) -> bool:
    """Set up the Xcel Itron integration from a config entry."""
    host: str = entry.data[CONF_HOST]
    port: int = entry.data[CONF_PORT]
    cert_path = resolve_path(hass.config.path(), entry.data[CONF_CERT_PATH])
    key_path = resolve_path(hass.config.path(), entry.data[CONF_KEY_PATH])

    if not cert_path.is_file() or not key_path.is_file():
        raise ConfigEntryNotReady(
            "The configured certificate or private key file does not exist"
        )

    try:
        client_lfdi = await hass.async_add_executor_job(
            compute_lfdi_from_certificate, cert_path
        )
    except (OSError, ValueError, TypeError) as err:
        raise ConfigEntryNotReady(
            "Unable to read the configured client certificate"
        ) from err

    try:
        client = XcelMeterClient(host, port, cert_path, key_path)
    except (OSError, ValueError, ssl.SSLError) as err:
        raise ConfigEntryNotReady(
            f"Unable to load the client certificate: {err}"
        ) from err

    # Ensure the HTTP session is closed even if a later setup step fails.
    entry.async_on_unload(client.async_close)

    try:
        hardware = await client.async_get_hardware_info()
    except MeterAuthError as err:
        async_create_credentials_issue(hass, entry.entry_id, host, client_lfdi)
        raise ConfigEntryNotReady(
            "The meter rejected the client certificate. Verify that the LFDI "
            "is registered on the Xcel Launchpad"
        ) from err
    except MeterError as err:
        raise ConfigEntryNotReady(f"Unable to connect to the meter: {err}") from err

    try:
        supported_versions = await hass.async_add_executor_job(
            supported_config_versions
        )
        config_version = select_config_version(supported_versions, hardware.sw_version)
        endpoint_definitions = await hass.async_add_executor_job(
            load_endpoints, config_version
        )
        endpoints = normalize_endpoints(endpoint_definitions)
    except (
        MeterProtocolError,
        OSError,
        yaml.YAMLError,
        KeyError,
        TypeError,
    ) as err:
        raise ConfigEntryNotReady(
            f"Unable to load endpoint configuration: {err}"
        ) from err

    specs = build_sensor_specs(endpoints)
    scan_interval: int = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

    coordinator = XcelItronCoordinator(
        hass,
        client,
        endpoints,
        specs,
        timedelta(seconds=scan_interval),
        entry,
        client_lfdi,
    )

    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = XcelItronRuntimeData(
        client=client,
        coordinator=coordinator,
        hardware=hardware,
        specs=specs,
        endpoints=endpoints,
        client_lfdi=client_lfdi,
    )

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: XcelItronConfigEntry) -> bool:
    """Unload an Xcel Itron config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        async_delete_credentials_issue(hass, entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: XcelItronConfigEntry) -> None:
    """Clean up when a config entry is removed."""
    async_delete_credentials_issue(hass, entry.entry_id)
    await _async_remove_generated_credentials(hass, entry)


async def _async_remove_generated_credentials(
    hass: HomeAssistant, entry: XcelItronConfigEntry
) -> None:
    """Delete credentials that were generated by the config flow."""
    if entry.data.get(CONF_CREDENTIAL_MODE) != CREDENTIAL_MODE_GENERATE:
        return

    cert_value = entry.data.get(CONF_CERT_PATH)
    key_value = entry.data.get(CONF_KEY_PATH)
    if not cert_value or not key_value:
        return

    cert_path = resolve_path(hass.config.path(), cert_value)
    key_path = resolve_path(hass.config.path(), key_value)
    credential_dir = cert_path.parent
    if key_path.parent != credential_dir:
        return

    generated_root = (Path(hass.config.path()) / CERT_DIR).resolve()
    try:
        resolved_dir = credential_dir.resolve()
        resolved_dir.relative_to(generated_root)
    except (OSError, RuntimeError, ValueError):
        return

    # Only remove the exact directory shape produced by write_credentials():
    # <config>/xcel_itron/<40 character LFDI>/cert.pem and key.pem.
    if resolved_dir.parent != generated_root:
        return
    if len(resolved_dir.name) != 40 or any(
        character not in "0123456789ABCDEF" for character in resolved_dir.name
    ):
        return

    def _remove_files() -> None:
        for path in (cert_path, key_path):
            try:
                path.unlink()
            except OSError:
                pass
        try:
            credential_dir.rmdir()
        except OSError:
            pass

    await hass.async_add_executor_job(_remove_files)


async def _async_update_listener(
    hass: HomeAssistant, entry: XcelItronConfigEntry
) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
