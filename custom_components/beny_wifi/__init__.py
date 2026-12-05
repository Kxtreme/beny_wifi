"""Initialize integration."""
import logging
import re
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from .const import (
    CHARGER_TYPE,
    CONF_ANTI_OVERLOAD,
    CONF_ANTI_OVERLOAD_VALUE,
    DEFAULT_ANTI_OVERLOAD,
    DEFAULT_ANTI_OVERLOAD_VALUE,
    DLB,
    DOMAIN, 
    IP_ADDRESS, 
    MODEL,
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
    get_charger_type,
    get_config_parameter
)
from .coordinator import BenyWifiUpdateCoordinator, BenyWifiLiveCoordinator
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

_SERIAL_PREFIX_RE = re.compile(r"^(\d{6,})_")


def _is_plausible_serial(value) -> bool:
    """Return True when value looks like a charger serial (decimal digits)."""
    if value is None:
        return False
    value = str(value).strip()
    return value.isdigit() and 6 <= len(value) <= 12


def _recover_serial_from_entity_registry(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Recover a lost serial from this entry's entity unique_ids.

    Entities are registered as ``<serial>_<key>``. If the serial was erased
    from the config entry (older reconfigure flow bug), the prefix can be
    recovered from any entity unique_id that still carries it.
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
        unique_id = registry_entry.unique_id
        if not unique_id:
            continue

        match = _SERIAL_PREFIX_RE.match(unique_id)
        if match:
            return match.group(1)

        for key in known_keys:
            suffix = f"_{key}"
            if unique_id.endswith(suffix):
                serial = unique_id[: -len(suffix)]
                if _is_plausible_serial(serial):
                    return serial
    return None


def _recover_serial_from_device_registry(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """Recover a lost serial from devices already linked to this config entry."""
    dev_reg = dr.async_get(hass)

    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        candidates = []
        if device.serial_number:
            candidates.append(str(device.serial_number))
        for domain, identifier in device.identifiers:
            if domain == DOMAIN and identifier:
                candidates.append(str(identifier))

        for candidate in candidates:
            if _is_plausible_serial(candidate):
                return candidate.strip()
    return None


def _migrate_entity_unique_ids(
    hass: HomeAssistant, entry: ConfigEntry, serial: str
) -> None:
    """Restore ``<serial>_<key>`` unique_ids for entities created without a serial.

    Older versions of the integration created entities with unique_ids like
    ``_charger_state`` when the serial was missing. Renaming them in place
    preserves entity ids, history and dashboard references.
    """
    ent_reg = er.async_get(hass)

    for registry_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        unique_id = registry_entry.unique_id
        if not unique_id or not unique_id.startswith("_"):
            continue

        new_unique_id = f"{serial}{unique_id}"
        if ent_reg.async_get_entity_id(
            registry_entry.domain, registry_entry.platform or DOMAIN, new_unique_id
        ):
            # An entity with the corrected unique_id already exists; leave this
            # one alone instead of overwriting the good registration.
            continue

        try:
            ent_reg.async_update_entity(
                registry_entry.entity_id, new_unique_id=new_unique_id
            )
        except ValueError as err:
            _LOGGER.warning(
                "Could not restore unique_id for %s: %s",
                registry_entry.entity_id,
                err,
            )
            continue

        _LOGGER.warning(
            "Restored entity unique_id '%s' -> '%s' for config entry %s",
            unique_id,
            new_unique_id,
            entry.entry_id,
        )


def _ensure_valid_serial(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Ensure the entry has a string serial and a matching unique_id.

    Fixes two historical bugs:
    - serial stored as int (the device registry requires a string)
    - serial erased by the old reconfigure flow (shallow data merge)
    """
    serial = get_config_parameter(entry, SECTION_DEVICE, SERIAL) or get_config_parameter(
        entry, SECTION_DEVICE, CONF_SERIAL
    )

    if not _is_plausible_serial(serial) and _is_plausible_serial(entry.unique_id):
        serial = entry.unique_id

    if not _is_plausible_serial(serial):
        serial = _recover_serial_from_entity_registry(hass, entry)
        if serial:
            _LOGGER.warning(
                "Recovered missing serial '%s' from the entity registry for config entry %s",
                serial,
                entry.entry_id,
            )

    if not _is_plausible_serial(serial):
        serial = _recover_serial_from_device_registry(hass, entry)
        if serial:
            _LOGGER.warning(
                "Recovered missing serial '%s' from the device registry for config entry %s",
                serial,
                entry.entry_id,
            )

    if not _is_plausible_serial(serial):
        # Never let a None/non-string serial reach the platforms: DeviceInfo
        # identifiers must be strings, otherwise entity creation can fail and
        # all entities appear to disappear.
        section_device = entry.data.get(SECTION_DEVICE)
        if isinstance(section_device, dict) and section_device.get(SERIAL) is not None:
            invalid_serial = section_device.get(SERIAL)
            new_data = {**entry.data}
            new_section = dict(section_device)
            new_section[SERIAL] = "" if invalid_serial is None else str(invalid_serial)
            new_data[SECTION_DEVICE] = new_section
            hass.config_entries.async_update_entry(entry, data=new_data)

        _LOGGER.warning(
            "No serial found in config entry %s; leaving unique_id unchanged. "
            "Open the integration's Reconfigure dialog and enter the serial number. "
            "Entity lookups will use the registry fallback meanwhile.",
            entry.entry_id,
        )
        return

    serial_str = str(serial).strip()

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

    # Repair entity unique_ids created while the serial was missing.
    _migrate_entity_unique_ids(hass, entry, serial_str)


def _find_device_for_metadata(hass: HomeAssistant, entry: ConfigEntry, serial: str):
    """Find the device registry entry that holds this charger's model."""
    dev_reg = dr.async_get(hass)
    fallback = None

    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        device_serial = str(device.serial_number or "").strip()
        device_model = str(device.model or "").strip()

        if serial and device_serial == serial:
            return device
        if fallback is None and get_charger_type(device_model):
            fallback = device

    if fallback is not None:
        return fallback

    if serial:
        # The device may exist in the registry without being linked to this
        # entry anymore after the old reconfigure bug.
        if hasattr(dev_reg, "async_get_devices"):
            devices = dev_reg.async_get_devices(identifiers={(DOMAIN, serial)})
            return devices[0] if devices else None
        return dev_reg.async_get_device(identifiers={(DOMAIN, serial)})
    return None


def _ensure_device_metadata(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Restore ``model``/``charger_type`` erased by the old reconfigure flow.

    ``sensor.py`` only creates its entities when ``charger_type`` is ``1P`` or
    ``3P``. When that key is missing, every state/power/voltage/temperature
    sensor silently disappears while the other platforms keep working.
    """
    section_device = entry.data.get(SECTION_DEVICE)
    if not isinstance(section_device, dict):
        section_device = {}

    model = str(section_device.get(MODEL) or "").strip()
    charger_type = str(section_device.get(CHARGER_TYPE) or "").strip()

    # "Charger" is the placeholder used when the initial handshake did not
    # return a model; treat invalid charger_type values as missing.
    if model == "Charger":
        model = ""
    if charger_type not in ("1P", "3P"):
        charger_type = ""

    if model and charger_type:
        return

    serial = str(
        get_config_parameter(entry, SECTION_DEVICE, SERIAL) or ""
    ).strip()

    device = _find_device_for_metadata(hass, entry, serial)
    if device is not None:
        if not model and device.model:
            model = str(device.model).strip()
        if not charger_type and model:
            charger_type = get_charger_type(model)

    if not model:
        # The entry title is the model chosen during the initial setup.
        title = str(entry.title or "").strip()
        if title.lower().startswith("beny "):
            title = title[5:].strip()
        if get_charger_type(title):
            model = title
    if not charger_type and model:
        charger_type = get_charger_type(model)

    if not model and not charger_type:
        _LOGGER.warning(
            "Could not recover model/charger_type for config entry %s. "
            "Sensors will stay missing until the integration is removed and "
            "added again.",
            entry.entry_id,
        )
        return

    new_section = dict(section_device)
    changed = False
    if model and new_section.get(MODEL) != model:
        new_section[MODEL] = model
        changed = True
    if charger_type and new_section.get(CHARGER_TYPE) != charger_type:
        new_section[CHARGER_TYPE] = charger_type
        changed = True

    if not changed:
        return

    new_data = {**entry.data}
    new_data[SECTION_DEVICE] = new_section
    hass.config_entries.async_update_entry(entry, data=new_data)
    _LOGGER.warning(
        "Repaired missing device metadata for config entry %s: model=%s charger_type=%s",
        entry.entry_id,
        model or "unknown",
        charger_type or "unknown",
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Beny Wifi from a config entry."""
    _LOGGER.info("Setting up Beny WiFi integration")

    _ensure_valid_serial(hass, entry)
    _ensure_device_metadata(hass, entry)

    ip_address = get_config_parameter(entry, SECTION_CONNECTION, IP_ADDRESS)
    port = get_config_parameter(entry, SECTION_CONNECTION, PORT)
    # Use DEFAULT_SCAN_INTERVAL if not configured
    scan_interval = get_config_parameter(
        entry, SECTION_CONNECTION, SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
    )
    _LOGGER.info(f"Using scan interval: {scan_interval} seconds for main coordinator")
    _LOGGER.info(
        "Charger endpoint: %s:%s (serial: %s)",
        ip_address,
        port,
        get_config_parameter(entry, SECTION_DEVICE, SERIAL) or "unknown",
    )

    # Main coordinator — charger state, energy, faults, timers, DLB config
    coordinator = BenyWifiUpdateCoordinator(hass, entry, ip_address, port, scan_interval)

    # Try the first poll, but do not abort setup when the charger is temporarily
    # unreachable. Aborting here removes every entity until the next retry, which
    # makes it look like the whole integration disappeared. Entities will be
    # created as unavailable and the coordinator keeps polling in the background.
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as ex:
        _LOGGER.warning(
            "Initial charger poll failed (%s). Creating entities anyway; "
            "the coordinator will keep retrying. Check the charger IP/port, "
            "network connectivity, or use Reconfigure.",
            ex,
        )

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