"""Sensors for trains hours."""

from datetime import datetime
import re
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import SncfDataConfigEntry
from .const import (
    ATTRIBUTION,
    CONF_ARRIVAL_NAME,
    CONF_DEPARTURE_NAME,
    CONF_FROM,
    CONF_TO,
    CONF_TRAIN_COUNT,
    DOMAIN,
)
from .coordinator import SncfUpdateCoordinator
from .helpers import (
    disruption_summary,
    format_time,
    get_duration,
    get_train_num,
    parse_datetime,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SncfDataConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SNCF entities from a config entry."""

    coordinator: SncfUpdateCoordinator = entry.runtime_data

    # Capteur global "Trajets"
    async_add_entities(
        [SncfJourneySensor(coordinator)],
    )

    for subentry in entry.subentries.values():
        journeys = coordinator.data.get(subentry.subentry_id, [])

        # Create a stable entity for every configured train slot, even when
        # the first API response is empty. Sensors become populated as soon
        # as the coordinator receives journeys on a later refresh.
        display_count = max(0, int(subentry.data.get("train_count", 0)))

        sensors = []

        # Capteurs individuels pour chaque train
        for idx in range(display_count):
            sensors.append(
                SncfTrainSensor(
                    coordinator,
                    subentry.subentry_id,
                    idx,
                )
            )

        # Capteur résumé ligne par ligne
        sensors.append(
            SncfAllTrainsLineSensor(
                coordinator,
                subentry.subentry_id,
            )
        )

        async_add_entities(
            sensors,
            config_subentry_id=subentry.subentry_id,
        )


# -------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------


def get_transport_section(journey: dict[str, Any]) -> dict[str, Any]:
    """Return the public transport section of a journey.

    Newer SNCF/Navitia responses can contain several sections for a direct
    journey, for example:

        crow_fly
        public_transport
        crow_fly

    Older responses may contain the public transport section directly as
    the first section.

    We therefore search explicitly for the public_transport section and
    fall back to the first section for compatibility.
    """
    sections = journey.get("sections", [])

    if not isinstance(sections, list):
        return {}

    for section in sections:
        if not isinstance(section, dict):
            continue

        if section.get("type") == "public_transport":
            return section

    # Compatibility with the previous API format.
    for section in sections:
        if isinstance(section, dict):
            return section

    return {}


def get_stops(
    section: dict[str, Any],
    journey: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Return the stop list, including platforms when the live source provides them."""
    stop_date_times = section.get("stop_date_times", [])

    if not isinstance(stop_date_times, list):
        return []

    journey = journey or {}
    platforms_by_uic = journey.get("platforms_by_uic", {})
    if not isinstance(platforms_by_uic, dict):
        platforms_by_uic = {}

    stops = []
    valid_stops = [stop for stop in stop_date_times if isinstance(stop, dict)]

    for index, stop in enumerate(valid_stops):
        stop_point = stop.get("stop_point", {})
        if not isinstance(stop_point, dict):
            stop_point = {}

        identifiers = [
            stop_point.get("id"),
            (stop_point.get("stop_area") or {}).get("id")
            if isinstance(stop_point.get("stop_area"), dict) else None,
        ]
        uic = None
        for identifier in identifiers:
            if not isinstance(identifier, str):
                continue
            match = re.search(
                r"(?<![0-9])([0-9]{8}|00[0-9]{8})(?![0-9])",
                identifier,
            )
            if match:
                uic = match.group(1).zfill(10)
                break

        platform = platforms_by_uic.get(uic, "") if uic else ""
        # Keep the already-known boarding and arrival platforms even when
        # the live course response does not expose a complete stop list.
        if index == 0:
            platform = platform or journey.get("platform_track", "")
        if index == len(valid_stops) - 1:
            platform = platform or journey.get("arrival_platform_track", "")

        item = {
            "name": stop_point.get("name") or stop.get("name") or "Inconnu",
            "arrival_time": format_time(stop.get("arrival_date_time", "")),
            "departure_time": format_time(stop.get("departure_date_time", "")),
            "base_arrival_time": format_time(
                stop.get("base_arrival_date_time", "")
            ),
            "base_departure_time": format_time(
                stop.get("base_departure_date_time", "")
            ),
        }
        if platform:
            item["platform"] = str(platform)
        # Coordonnées de la gare : permettent de placer le train sur la
        # timeline à partir de la position GPS d'un voyageur.
        coord = stop_point.get("coord")
        if isinstance(coord, dict):
            try:
                item["lat"] = round(float(coord["lat"]), 6)
                item["lon"] = round(float(coord["lon"]), 6)
            except (KeyError, TypeError, ValueError):
                pass
        stops.append(item)

    return stops


# -------------------------------------------------------------------------
# Sensor Classes
# -------------------------------------------------------------------------


class SncfJourneySensor(
    CoordinatorEntity[SncfUpdateCoordinator],
    SensorEntity,
):
    """Main SNCF sensor: number of direct journeys & summary."""

    _attr_has_entity_name = True
    _attr_name = "Trajets"
    _attr_icon = "mdi:train"
    _attr_native_unit_of_measurement = "trajets"

    def __init__(
        self,
        coordinator: SncfUpdateCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)

        self._attr_unique_id = f"sncf_trains_{coordinator.entry.entry_id}"

        self._attr_device_info = {
            "identifiers": {
                (DOMAIN, coordinator.entry.entry_id),
            },
            "name": "SNCF",
            "manufacturer": "Master13011",
            "model": "API",
            "entry_type": DeviceEntryType.SERVICE,
        }

        self._attr_native_value = len(coordinator.data)

        self._attr_extra_state_attributes = {
            "update_interval": coordinator.update_interval_minutes,
            "outside_interval": coordinator.outside_interval_minutes,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        self._attr_native_value = len(self.coordinator.data)

        self._attr_extra_state_attributes = {
            "update_interval": self.coordinator.update_interval_minutes,
            "outside_interval": self.coordinator.outside_interval_minutes,
        }

        self.async_write_ha_state()


class SncfTrainSensor(
    CoordinatorEntity[SncfUpdateCoordinator],
    SensorEntity,
):
    """Sensor for an individual train."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:train"
    _attr_attribution = ATTRIBUTION
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(
        self,
        coordinator: SncfUpdateCoordinator,
        train_id: str,
        journey_id: int,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)

        self.tid = train_id
        self.jid = journey_id

        entry = self.coordinator.entry.subentries[train_id]
        journeys = coordinator.data.get(train_id, [])
        journey = journeys[journey_id] if journey_id < len(journeys) else {}

        section = get_transport_section(journey)

        departure_time = parse_datetime(section.get("base_departure_date_time", ""))

        dep_name = entry.data[CONF_DEPARTURE_NAME]
        arr_name = entry.data[CONF_ARRIVAL_NAME]

        self.departure = entry.data[CONF_FROM]
        self.arrival = entry.data[CONF_TO]

        self._attr_name = f"Train {journey_id + 1}"

        self._attr_unique_id = f"{entry.subentry_id}_{journey_id}"

        self._attr_extra_state_attributes = self._extra_attributes(journey)

        self._attr_device_info = {
            "identifiers": {
                (DOMAIN, entry.subentry_id),
            },
            "name": f"SNCF {dep_name} → {arr_name}",
            "manufacturer": "Master13011",
            "model": "API",
            "entry_type": DeviceEntryType.SERVICE,
        }

        self._attr_native_value = departure_time

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        journeys = self.coordinator.data.get(
            self.tid,
            [],
        )

        if self.jid >= len(journeys):
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
            self.async_write_ha_state()
            return

        journey = journeys[self.jid]

        section = get_transport_section(journey)

        self._attr_native_value = parse_datetime(
            section.get(
                "base_departure_date_time",
                "",
            )
        )

        self._attr_extra_state_attributes = self._extra_attributes(journey)

        self.async_write_ha_state()

    def _extra_attributes(
        self,
        journey: dict[str, Any],
    ) -> dict[str, Any]:
        """Return extra attributes for a journey."""

        section = get_transport_section(journey)

        arr_dt = parse_datetime(
            journey.get(
                "arrival_date_time",
                "",
            )
        )

        base_arr_dt = parse_datetime(
            section.get(
                "base_arrival_date_time",
                "",
            )
        )

        nav_delay = (
            int((arr_dt - base_arr_dt).total_seconds() / 60)
            if arr_dt and base_arr_dt
            else 0
        )
        # Station boards (Gares & Connexions) often know a delay before the
        # SNCF API does: keep the larger of the two.
        delay = max(nav_delay, journey.get("station_delay_minutes") or 0)

        display_informations = section.get(
            "display_informations",
            {},
        )

        if not isinstance(display_informations, dict):
            display_informations = {}

        return {
            "departure_time": format_time(
                journey.get("station_actual_departure")
                if journey.get("station_delay_minutes", 0) > nav_delay
                else journey.get(
                    "departure_date_time",
                    "",
                )
            ),
            "arrival_time": format_time(
                journey.get(
                    "arrival_date_time",
                    "",
                )
            ),
            "base_departure_time": format_time(
                section.get(
                    "base_departure_date_time",
                    "",
                )
            ),
            "base_arrival_time": format_time(
                section.get(
                    "base_arrival_date_time",
                    "",
                )
            ),
            "delay_minutes": delay,
            "duration_minutes": get_duration(journey),
            "has_delay": delay > 0,
            "station_status": journey.get("station_status"),
            "station_delay_minutes": journey.get("station_delay_minutes"),
            "departure_stop_id": self.departure,
            "arrival_stop_id": self.arrival,
            "direction": display_informations.get(
                "direction",
                "",
            ),
            "physical_mode": display_informations.get(
                "physical_mode",
                "",
            ),
            "commercial_mode": display_informations.get(
                "commercial_mode",
                "",
            ),
            "data_updated_at": (
                self.coordinator.last_successful_update.isoformat()
                if self.coordinator.last_successful_update
                else None
            ),
            "train_num": get_train_num(journey),
            "platform": journey.get("platform_track", "N/A"),
            "arrival_platform": journey.get("arrival_platform_track", "N/A"),
            "train_units": journey.get("train_units"),
            "train_composition": journey.get("train_composition", []),
            "train_length": journey.get("train_length"),
            "train_family": journey.get("train_family"),
            "train_type": journey.get("train_type"),
            "train_cars": journey.get("train_cars"),
            "train_cars_source": journey.get("train_cars_source", "inconnue"),
            **disruption_summary(journey),
            "stops": get_stops(section, journey),
        }


class SncfAllTrainsLineSensor(
    CoordinatorEntity[SncfUpdateCoordinator],
    SensorEntity,
):
    """Sensor that aggregates all trains on a single line per attribute."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:train"
    _attr_attribution = ATTRIBUTION

    def __init__(
        self,
        coordinator: SncfUpdateCoordinator,
        train_id: str,
    ) -> None:
        """Initialize the line sensor."""
        super().__init__(coordinator)

        self.tid = train_id
        subentry = coordinator.entry.subentries[train_id]
        self.train_count = int(subentry.data.get(CONF_TRAIN_COUNT, 0))
        departure_name = subentry.data.get(CONF_DEPARTURE_NAME, "Départ")
        arrival_name = subentry.data.get(CONF_ARRIVAL_NAME, "Arrivée")
        self._attr_name = "Tous les trains (ligne)"

        self._attr_unique_id = f"{train_id}_all_trains_line"

        self._attr_device_info = {
            "identifiers": {
                (DOMAIN, train_id),
            },
            "name": f"SNCF {departure_name} → {arrival_name}",
            "manufacturer": "Master13011",
            "model": "API",
            "entry_type": DeviceEntryType.SERVICE,
        }

        self._update_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update all trains values on a single line."""
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        """Compute state and attributes from the coordinator data."""

        journeys = self.coordinator.data.get(
            self.tid,
            [],
        )

        departure_times = []
        base_departure_times = []
        delays = []

        overall_has_delay = False

        for journey in journeys:
            if not isinstance(journey, dict):
                continue

            section = get_transport_section(journey)

            arr_dt = parse_datetime(
                journey.get(
                    "arrival_date_time",
                    "",
                )
            )

            base_arr_dt = parse_datetime(
                section.get(
                    "base_arrival_date_time",
                    "",
                )
            )

            nav_delay = (
                int((arr_dt - base_arr_dt).total_seconds() / 60)
                if arr_dt and base_arr_dt
                else 0
            )
            station_delay = journey.get("station_delay_minutes") or 0
            delay = max(nav_delay, station_delay)

            departure_times.append(
                format_time(
                    journey.get("station_actual_departure")
                    if station_delay > nav_delay
                    else journey.get(
                        "departure_date_time",
                        "",
                    )
                )
            )

            base_departure_times.append(
                format_time(
                    section.get(
                        "base_departure_date_time",
                        "",
                    )
                )
            )

            delays.append(str(delay))

            if delay > 0:
                overall_has_delay = True

        self._attr_extra_state_attributes = {
            "train_count": self.train_count,
            "departure_time": "; ".join(departure_times),
            "base_departure_time": "; ".join(base_departure_times),
            "delay_minutes": "; ".join(delays),
            "has_delay": overall_has_delay,
        }

        self._attr_native_value = len(journeys)