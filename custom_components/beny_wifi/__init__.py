"""Initialize integration."""
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from .const import (
    CONF_ANTI_OVERLOAD,
    CONF_ANTI_OVERLOAD_VALUE,
    DEFAULT_ANTI_OVERLOAD,
    DEFAULT_ANTI_OVERLOAD_VALUE,
    DLB,
    DOMAIN, 
    IP_ADDRESS, 
    PLATFORMS, 
    PORT, 
    DEFAULT_PORT,
    SCAN_INTERVAL, 
    CONF_MAX_CURRENT_MIN, 
    CONF_MAX_CURRENT_MAX, 
    DEFAULT_MAX_CURRENT_MIN, 
    DEFAULT_MAX_CURRENT_MAX,
    SERIAL,
    CONF_SERIAL,
    CONF_PIN,
    DEFAULT_SCAN_INTERVAL,
    SECTION_CONNECTION,
    SECTION_DEVICE,
    SECTION_CURRENT_LIMITS,
    SECTION_DLB,
    get_config_parameter
)
from .coordinator import BenyWifiUpdateCoordinator, BenyWifiLiveCoordinator
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

def _recover_serial_from_entity_registry(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Recover a lost serial from this entry's entity unique_ids.

    Entities are registered as ``<serial>_<key>``. If the serial was erased
    from the config entry (older reconfigure flow bug), the prefix can be
    recovered from a known entity key.
    """
    ent_reg = er.async_get(hass)
    known_keys = (
        "charger_state",
        "max_current_control",
        "send_max_current",
        "start_charging",
        "stop_charging",
    )
    for registry_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        for key in known_keys:
            suffix = f"_{key}"
            if registry_entry.unique_id and registry_entry.unique_id.endswith(suffix):
                serial = registry_entry.unique_id[: -len(suffix)]
                if serial:
                    return serial
    return None


def _ensure_valid_serial(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Ensure the entry has a string serial and a matching unique_id.

    Fixes two historical bugs:
    - serial stored as int (the device registry requires a string)
    - serial erased by the old reconfigure flow (shallow data merge)
    """
    serial = get_config_parameter(entry, SECTION_DEVICE, SERIAL) or get_config_parameter(
        entry, SECTION_DEVICE, CONF_SERIAL
    )

    if not serial:
        # Older broken entries may still have the serial as unique_id.
        if entry.unique_id:
            serial = entry.unique_id
        else:
            serial = _recover_serial_from_entity_registry(hass, entry)
            if serial:
                _LOGGER.warning(
                    "Recovered missing serial '%s' from the entity registry for config entry %s",
                    serial,
                    entry.entry_id,
                )

    if not serial:
        _LOGGER.warning(
            "No serial found in config entry %s; leaving unique_id unchanged. "
            "Entity lookups will use the registry fallback.",
            entry.entry_id,
        )
        return

    serial_str = str(serial)

    updates = {}
    if entry.unique_id != serial_str:
        updates["unique_id"] = serial_str

    section_device = entry.data.get(SECTION_DEVICE)
    existing_serial = section_device.get(SERIAL) if isinstance(section_device, dict) else None
    # Repair the config entry when the serial is missing or stored as a non-string
    if existing_serial != serial_str:
        new_data = {**entry.data}
        new_section = dict(section_device) if isinstance(section_device, dict) else {}
        new_section[SERIAL] = serial_str
        new_data[SECTION_DEVICE] = new_section
        updates["data"] = new_data

    if updates:
        _LOGGER.warning(
            "Repairing beny_wifi config entry %s: updating %s",
            entry.entry_id,
            sorted(updates),
        )
        hass.config_entries.async_update_entry(entry, **updates)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Beny Wifi from a config entry."""
    _LOGGER.info("Setting up Beny WiFi integration")

    _ensure_valid_serial(hass, entry)

    ip_address = get_config_parameter(entry, SECTION_CONNECTION, IP_ADDRESS)
    port = get_config_parameter(entry, SECTION_CONNECTION, PORT)
    # Use DEFAULT_SCAN_INTERVAL if not configured
    scan_interval = get_config_parameter(
        entry, SECTION_CONNECTION, SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
    )
    _LOGGER.info(f"Using scan interval: {scan_interval} seconds for main coordinator")

    # Main coordinator — charger state, energy, faults, timers, DLB config
    coordinator = BenyWifiUpdateCoordinator(hass, entry, ip_address, port, scan_interval)

    # Perform the first update to ensure connection works
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as ex:
        _LOGGER.error(f"Error setting up coordinator: {ex}")
        raise ConfigEntryNotReady from ex

    # Live coordinator — power, current, and DLB power at 5-second intervals
    live_coordinator = BenyWifiLiveCoordinator(hass, entry, ip_address, port, coordinator)
    try:
        await live_coordinator.async_config_entry_first_refresh()
    except Exception as ex:
        # Non-fatal: live data will catch up on the next poll cycle.
        # The integration can still function with slower data from the main coordinator.
        _LOGGER.warning(f"Live coordinator first refresh failed (non-fatal): {ex}")

    # Store both coordinators for use by platforms
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "live_coordinator": live_coordinator,
    }
    
    # Forward entry setup to supported platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    
    # Setup services
    await async_setup_services(hass)
    
    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading Beny WiFi integration")
    
    # Unload platforms
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    
    # Clean up resources
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    
    return unload_ok

async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old entry.

    Also fixes bug where serial_number was stored as int instead of string,
    which caused "Device registry field serial_number must be a string" errors.
    """
    _LOGGER.debug("Migrating from version %s", config_entry.version)

    if config_entry.version == 1 or config_entry.version == 2:
        new_data = {**config_entry.data}
        
        # FIX: Ensure serial_number is stored as string (fixes unique_id type error)
        # The charger returns serial as integer from the handshake response,
        # but Home Assistant requires it to be a string for the device registry.
        if SERIAL in new_data and isinstance(new_data[SERIAL], int):
            _LOGGER.warning(
                f"Fixing existing entry: converting serial_number from int {new_data[SERIAL]} "
                f"to string '{str(new_data[SERIAL])}' (previous bug in integration)"
            )
            new_data[SERIAL] = str(new_data[SERIAL])

        new_data[SECTION_CONNECTION] = {
            PORT: config_entry.data.get(PORT, DEFAULT_PORT),
            IP_ADDRESS: config_entry.data.get(IP_ADDRESS, ""),
            SCAN_INTERVAL: config_entry.data.get(SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        }
        new_data[SECTION_DEVICE] = {
            CONF_SERIAL: config_entry.data.get(CONF_SERIAL, ""),
            CONF_PIN: config_entry.data.get(CONF_PIN, ""),
            DLB: config_entry.data.get(DLB, False),
        }
        new_data[SECTION_CURRENT_LIMITS] = {
            CONF_MAX_CURRENT_MIN: config_entry.data.get(CONF_MAX_CURRENT_MIN, DEFAULT_MAX_CURRENT_MIN),
            CONF_MAX_CURRENT_MAX: config_entry.data.get(CONF_MAX_CURRENT_MAX, DEFAULT_MAX_CURRENT_MAX),  
        }
        # Seed DLB section with defaults — Anti Overload was not configurable in v1/v2
        new_data[SECTION_DLB] = {
            DLB: config_entry.data.get(DLB, False),
            CONF_ANTI_OVERLOAD: DEFAULT_ANTI_OVERLOAD,
            CONF_ANTI_OVERLOAD_VALUE: 15,
        }
        
        # Update the entry with new sectioned data and version
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=3)

    _LOGGER.info("Migration to version %s successful", config_entry.version)
    return True