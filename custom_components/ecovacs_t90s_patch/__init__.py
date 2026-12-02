"""Temporary patch: teach the built-in Ecovacs integration the DEEBOT T90S PRO OMNI.

deebot-client (the library behind Home Assistant's Ecovacs integration) does not
know the device class "298z64" yet. Upstream support is pending in
https://github.com/DeebotUniverse/client.py/pull/2012, which defines the T90S
as the T90 PRO OMNI ("twunby") with the V2 clean commands.

This integration registers exactly that definition at runtime and then reloads
the Ecovacs config entries so the device is picked up. As soon as the installed
deebot-client ships its own definition, the patch does nothing and raises a
notification saying it can be removed.
"""

from __future__ import annotations

import dataclasses
import importlib
import logging

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, callback

from .const import BASE_CLASS, DOMAIN, ECOVACS_DOMAIN, PATCHED_CLASSES, UPSTREAM_PR

_LOGGER = logging.getLogger(__name__)

NOTIFICATION_ID = f"{DOMAIN}_status"


def _official_support_available() -> bool:
    """Return True if the installed deebot-client already knows our classes."""
    for class_ in PATCHED_CLASSES:
        try:
            importlib.import_module(f"deebot_client.hardware.{class_}")
        except ModuleNotFoundError:
            return False
    return True


def _room_clean_command():  # noqa: ANN202 - types live in deebot_client
    """Return a CleanAreaV2 variant that cleans rooms the way the Ecovacs app does.

    Home Assistant cleans rooms with CleanMode.SPOT_AREA. The T90S rejects
    clean_V2 type "spotArea" with error 20011 ("unknown type"); the app sends
    type "freeClean" with value "<cleanings>,<room id>[,<room id>...]" instead
    (verified on the device: value "1,6" cleans room 6 once).
    """
    from deebot_client.commands.json.clean import CleanAreaV2
    from deebot_client.models import CleanMode

    class CleanAreaFreeClean(CleanAreaV2):
        """Clean area command using freeClean for rooms."""

        def __init__(
            self, mode: CleanMode, area: list[int | float] | str, cleanings: int = 1
        ) -> None:
            if isinstance(area, str):
                # vacuum.send_command spot_area passes the rooms as a string
                area = [a.strip() for a in area.split(",") if a.strip()]
            if mode == CleanMode.SPOT_AREA:
                mode = CleanMode.FREE_CLEAN
            super().__init__(mode, area, cleanings)

    return CleanAreaFreeClean


def _build_device_info():  # noqa: ANN202 - types live in deebot_client
    """Build the T90S device info: T90 PRO OMNI capabilities with V2 clean commands."""
    from deebot_client.capabilities import CapabilityCleanAction
    from deebot_client.commands.json.clean import CleanV2

    base = importlib.import_module(f"deebot_client.hardware.{BASE_CLASS}")
    info = base.get_device_info()
    caps = info.capabilities
    clean = dataclasses.replace(
        caps.clean,
        action=CapabilityCleanAction(command=CleanV2, area=_room_clean_command()),
    )
    return dataclasses.replace(
        info, capabilities=dataclasses.replace(caps, clean=clean)
    )


def _apply_patch() -> list[str]:
    """Register the device info in deebot-client's hardware registry.

    Runs in the executor because it imports modules.
    """
    from deebot_client import hardware

    info = _build_device_info()
    patched: list[str] = []
    for class_ in PATCHED_CLASSES:
        hardware._DEVICES[class_] = info  # noqa: SLF001
        hardware._NOT_FOUND.discard(class_)  # noqa: SLF001
        patched.append(class_)
    return patched


def _map_outline_v2_native() -> bool:
    """Return True if deebot-client already accepts map outlines with outlineVer 2."""
    from deebot_client.message import HandlingState
    from deebot_client.messages.json.map import OnMapInfoV2

    class _Bus:
        def notify(self, *args: object, **kwargs: object) -> None:
            pass

    try:
        result = OnMapInfoV2._handle_body_data_dict(  # noqa: SLF001
            _Bus(), {"outlineVer": "2", "mid": "0", "info": ""}
        )
    except Exception:  # noqa: BLE001
        return False
    return result.state == HandlingState.SUCCESS


def _apply_map_fix() -> str:
    """Accept map outlines with outlineVer 2.

    The T90S sends getMapInfo_V2 / onMapInfo_V2 with outlineVer "2". The payload
    has the same layout as version 1 (outline, rooms, block lines), but
    deebot-client only accepts "1" and drops everything else, so no map image is
    ever generated. Treat "2" like "1".
    """
    from deebot_client.messages.json.map import OnMapInfoV2

    if getattr(OnMapInfoV2, "_t90s_outline_v2", False):
        return "already"
    if _map_outline_v2_native():
        return "native"

    original = OnMapInfoV2.__dict__["_handle_body_data_dict"].__func__

    def _handle_body_data_dict(cls, event_bus, data):  # noqa: ANN001, ANN202
        if isinstance(data, dict) and data.get("outlineVer") == "2":
            data = {**data, "outlineVer": "1"}
        return original(cls, event_bus, data)

    OnMapInfoV2._handle_body_data_dict = classmethod(_handle_body_data_dict)  # noqa: SLF001
    OnMapInfoV2._t90s_outline_v2 = True  # noqa: SLF001
    return "patched"


def _job_status(stop_reason: str):  # noqa: ANN202 - types live in deebot_client
    """Map the T90S stopReason ("0-0-0", "7-2-0", ...) to a CleanJobStatus."""
    from deebot_client.events import CleanJobStatus

    first = stop_reason.split("-", 1)[0].strip()
    if first == "0":
        return CleanJobStatus.FINISHED
    if first == "7":
        return CleanJobStatus.MANUALLY_STOPPED
    return CleanJobStatus.FINISHED_WITH_WARNINGS


def _apply_job_end_fix() -> str:
    """Report the end of a clean job.

    The T90S never sends reportStats. It reports the end of a job in onStats with
    a filled stopReason ("0-0-0" after a finished job, "7-2-0" after a stop from
    the app); while cleaning, stopReason is empty. deebot-client only turns
    onStats into a StatsEvent, so the "last job" event entity never fires. Also
    notify a ReportStatsEvent when a job that was seen running gets a stopReason.
    """
    from deebot_client.events import ReportStatsEvent
    from deebot_client.messages.json.stats import OnStats

    if getattr(OnStats, "_t90s_job_end", False):
        return "already"

    original = OnStats.__dict__["_handle_body_data_dict"].__func__
    # Jobs seen running (empty stopReason). When a new job starts, the T90S first
    # repeats the end of the previous job (old cid, filled stopReason); only
    # report the end of a job that was seen running, so that repeat is ignored.
    running: set[str] = set()

    def _handle_body_data_dict(cls, event_bus, data):  # noqa: ANN001, ANN202
        result = original(cls, event_bus, data)
        if not isinstance(data, dict) or not data.get("cid"):
            return result
        cid = str(data["cid"])
        stop_reason = data.get("stopReason")
        if stop_reason == "":
            running.add(cid)
        elif isinstance(stop_reason, str) and stop_reason and cid in running:
            running.discard(cid)
            event_bus.notify(
                ReportStatsEvent(
                    area=data.get("area"),
                    time=data.get("time"),
                    type=data.get("type"),
                    cleaning_id=str(data["cid"]),
                    status=_job_status(stop_reason),
                    content=[],
                )
            )
        return result

    OnStats._handle_body_data_dict = classmethod(_handle_body_data_dict)  # noqa: SLF001
    OnStats._t90s_job_end = True  # noqa: SLF001
    return "patched"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the patch."""
    try:
        map_fix = await hass.async_add_executor_job(_apply_map_fix)
    except Exception:
        _LOGGER.exception("Could not patch the map outline handling of deebot-client")
        map_fix = "failed"
    if map_fix == "patched":
        _LOGGER.warning("Map outlines with outlineVer 2 are now accepted (temporary patch)")
    try:
        job_fix = await hass.async_add_executor_job(_apply_job_end_fix)
    except Exception:
        _LOGGER.exception("Could not patch the job end handling of deebot-client")
        job_fix = "failed"
    if job_fix == "patched":
        _LOGGER.warning("Job end from onStats is now reported (temporary patch)")

    if await hass.async_add_executor_job(_official_support_available):
        if map_fix != "native":
            # Device class is known now, but the map still needs the fix: keep running.
            _LOGGER.warning(
                "deebot-client supports %s natively now; the patch still fixes the map (%s)",
                ", ".join(PATCHED_CLASSES),
                map_fix,
            )
            return True
        _LOGGER.warning(
            "deebot-client supports %s natively now; this patch is no longer "
            "needed and can be removed",
            ", ".join(PATCHED_CLASSES),
        )
        persistent_notification.async_create(
            hass,
            "Die eingebaute Ecovacs-Integration unterstützt den DEEBOT T90S PRO "
            "OMNI jetzt selbst, inklusive Karte. Der Patch macht nichts mehr und "
            "kann entfernt werden: Integration „Ecovacs T90S Patch“ löschen und im "
            "Marketplace deinstallieren.",
            title="Ecovacs T90S Patch nicht mehr nötig",
            notification_id=NOTIFICATION_ID,
        )
        return True

    try:
        patched = await hass.async_add_executor_job(_apply_patch)
    except Exception:
        _LOGGER.exception(
            "Could not patch deebot-client; the library layout may have changed. "
            "See %s",
            UPSTREAM_PR,
        )
        return False

    _LOGGER.warning(
        "Registered device classes %s in deebot-client (temporary patch, see %s)",
        ", ".join(patched),
        UPSTREAM_PR,
    )

    @callback
    def _reload_ecovacs(_: Event | None = None) -> None:
        for ecovacs_entry in hass.config_entries.async_entries(ECOVACS_DOMAIN):
            if ecovacs_entry.state is ConfigEntryState.LOADED:
                _LOGGER.info("Reloading Ecovacs entry %s", ecovacs_entry.title)
                hass.config_entries.async_schedule_reload(ecovacs_entry.entry_id)

    # The Ecovacs entries may already have asked the cloud for their devices
    # before the patch was in place; a reload makes them ask again.
    if hass.state is CoreState.running:
        _reload_ecovacs()
    else:
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _reload_ecovacs)
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the patch.

    The registry entry stays until the next restart; nothing else to undo.
    """
    return True
