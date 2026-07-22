"""EcoFlow OCEAN 2 / OCEAN 2 Plus home battery.

This device is NOT the same product as "PowerOcean" (``devices/public/powerocean.py``,
EcoFlow's public-API-only whole-home solar/backup system) - OCEAN 2 is a newer,
separate product line, currently absent from EcoFlow's Developer API entirely.

See ``ocean2_protocol.py`` in this package for the full write-up of what is and
is not confirmed about the wire protocol, and ``docs/devices/OCEAN_2.md`` for
the human-readable version plus how to help confirm the remaining fields.

Status: EXPERIMENTAL. Telemetry decoding works and has been validated against
real captured MQTT frames. Home Load / Grid / Solar / Battery power (group 87,
sub-fields 1/2/3/4) are CONFIRMED by correlating live captures
against the EcoFlow dashboard at a moment where they were no longer
coincidentally equal (energy balance closed exactly: Solar 562 W + Battery
163 W discharging + Grid 0 W == Home 725 W). Grid import was confirmed on
2026-07-22 across multiple non-zero portal samples. The Grid export sign and
the sibling "group 7" block are still unconfirmed - see
the diagnostic raw telemetry sensor's attributes for the full picture in the
meantime.

Battery SoC in particular did not show up in any of ~8 captured
(cmd_func=254, cmd_id=39) "displayPropertyUpload" messages, across a
100%->99% transition - it turned out to arrive via a completely different
message type, (cmd_func=254, cmd_id=46), a much richer BMS/battery-pack
report (its own serial number, cell voltages, temperatures, capacity
counters, ...) that this integration would otherwise have silently
discarded. ``_prepare_data`` now generically decodes and records *every*
message type it sees (not just 254/39) under the diagnostic sensor's
``other_message_types_seen`` attribute, which is exactly how 254/46 was
found.

Within 254/46's payload, ``f5.f2`` (an integer, observed value 99) matches
the EcoFlow app's displayed SoC (99%) exactly, and is corroborated by a
cluster of nearby float fields (``f5.f38``/``f55``/``f57``/``f58`` all
~99.43, ``f5.f60``/``f61`` ~99.9) that look like alternate BMS-internal SoC
estimation methods converging on roughly the same value - strong
circumstantial support. Promoted to a real "OCEAN 2 Battery SoC" sensor. A
second, independent capture (SoC now 50/48%, see below) is consistent (small
gap plausibly explained by capture-timing skew while charging at ~2 kW,
which moves SoC noticeably faster than the earlier idle-at-100% samples).
The same payload also contains promising unconfirmed leads for later: a
battery pack serial number (``f5.f16``), cell voltages in mV
(``f5.f6``/``f7``/``f69``, ~3370-3390), temperatures in °C
(``f5.f21``-``f5.f25``), and capacity counters in mAh (``f5.f28``/``f29``,
~314000/313839) that could eventually yield an actual Wh/Ah capacity
sensor - see docs/devices/OCEAN_2.md.

CONFIRMED 2026-07-10 (later still): the battery charging sign. A capture
during active charging (portal: Solar 2.5 kW, Home 0.44 kW, Grid 0 kW,
Battery 2.06 kW *charging*) gave ``group_87.f1=441`` (Home) and
``group_87.f4=2060`` - positive, while charging. Energy balance checks out
(441 + 2060 = 2501, matching Solar's ~2.5 kW). Combined with the earlier
discharging sample (negative), the sign convention is now fully confirmed:
negative = discharging, positive = charging.

Speculative per-phase / BMS-detail sensors (2026-07-11): the same 254/39
payload's top-level ``f4`` field turned out to hold a nested, three-phase
breakdown, and 254/46's BMS report has more than just SoC. None of this is
confirmed - see docs/devices/OCEAN_2.md for the full reasoning - but the
value ranges and internal consistency are promising enough to expose as
disabled-by-default diagnostic sensors rather than leaving them buried in
the raw JSON dump:
  * ``f4.f3.f1[]`` - repeated, one item per AC phase (index sub-field
    ``f6`` = 1/2/3). Sub-fields ``f3``/``f4``/``f5`` are hypothesised as
    reactive/real/apparent power per phase (``f5 >= f4`` holds in every
    sample so far, consistent with apparent power >= real power; S² = P² +
    Q² is the textbook relationship). Exposed as Watts, best guess.
  * ``f4.f4.f1[]`` - repeated, one item per AC phase (index sub-field
    ``f5`` = 1/2/3), single value ``f4``. Stays in the same ~200-290 range
    regardless of total load level across every sample so far, unlike the
    power-like fields above which scale with load - more consistent with
    per-phase voltage than with a power quantity. Exposed as Volts, best
    guess.
  * ``f118.f2`` - single scalar, ~3200-3400 across samples; divided by 100
    lands at a very plausible device-temperature range (~32-34°C). Exposed
    via ``MilliCelsiusSensorEntity`` (this project's existing "divide raw
    integer by 100" temperature sensor, despite the class name).
  * 254/46's ``f5.f6``/``f7``/``f69`` (~3370 mV, plausible LFP cell
    voltages), ``f5.f21``-``f5.f25`` (~26-49, plausible per-sensor pack
    temperatures in °C), and ``f5.f28``/``f29`` (~314000 mAh, plausible
    full/remaining pack capacity) are exposed the same way.

Repeated groups are merged into ``params`` keyed by each item's own index
sub-field (``f6``/``f5`` above), NOT by list position - list position is
unstable across partial-update messages (only changed items are included,
so a message covering only phase 2 and 3 would put phase 2 at list index 0).
See ``_merge_indexed_items``.
"""

import enum
import logging
from collections.abc import Sequence
from typing import Any, NamedTuple, cast, override

from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt

from custom_components.ecoflow_cloud.api import EcoflowApiClient
from custom_components.ecoflow_cloud.api.message import JSONDict, Message, PrivateAPIMessageProtocol
from custom_components.ecoflow_cloud.devices import BaseInternalDevice
from custom_components.ecoflow_cloud.devices.internal import ocean2_protocol as proto
from custom_components.ecoflow_cloud.entities import EcoFlowAbstractDataEntity
from custom_components.ecoflow_cloud.sensor import (
    CapacitySensorEntity,
    CelsiusSensorEntity,
    LevelSensorEntity,
    MilliCelsiusSensorEntity,
    MilliVoltSensorEntity,
    QuotaStatusSensorEntity,
    StatusSensorEntity,
    VoltSensorEntity,
    WattsSensorEntity,
)

_LOGGER = logging.getLogger(__name__)


class CommandFuncAndId(NamedTuple):
    func: int
    id: int


class Command(enum.Enum):
    @enum.property
    def func(self) -> int:
        return self.value.func

    @enum.property
    def id(self) -> int:
        return self.value.id

    # Same (func=20, id=1) convention used by PowerStream/SmartMeter in this
    # project for "please send your current state". NOT CONFIRMED to do
    # anything for OCEAN 2 - worst case it is silently ignored, same as any
    # other cmd_func/cmd_id the firmware doesn't recognise (observed in the
    # portal's own message handler, which just no-ops on unknown commands).
    HEARTBEAT = CommandFuncAndId(func=20, id=1)

    DISPLAY_PROPERTY_UPLOAD = CommandFuncAndId(
        func=proto.DISPLAY_PROPERTY_UPLOAD_CMD_FUNC,
        id=proto.DISPLAY_PROPERTY_UPLOAD_CMD_ID,
    )

    # Discovered 2026-07-10 via the generic "other_message_types_seen" catch-all
    # (see module docstring) - a richer BMS/battery-pack report containing the
    # SoC field, cell voltages, temperatures, capacity counters and a pack
    # serial number. Not a "command" this integration sends, just an incoming
    # report type it now recognises, same as DISPLAY_PROPERTY_UPLOAD.
    BMS_REPORT = CommandFuncAndId(func=254, id=46)


# Confirmed 2026-07-10 by correlating two live captures against the raw
# decode - see the detailed write-up in ocean2_protocol.py. Discharging:
# Solar 562 W / Home 725 W / Grid 0 W / Battery 163 W discharging
# (group_87.f4 = -163). Charging: Solar 2.5 kW / Home 441 W / Grid 0 W /
# Battery 2.06 kW charging (group_87.f4 = +2060). Both energy balances close
# exactly (562+163==725, 441+2060≈2501≈2500), and together they fully confirm
# the sign convention: negative == discharging, positive == charging.
_CONFIRMED_GROUP_87_POWER_SENSORS: tuple[tuple[int, str], ...] = (
    (1, "OCEAN 2 Home Load Power"),
    (2, "OCEAN 2 Grid Power"),
    (3, "OCEAN 2 Solar Power"),
    (4, "OCEAN 2 Battery Power"),
)

# Sub-field slots observed so far within the two "experimental power group"
# top-level fields (see ocean2_protocol.py) that are NOT yet confirmed.
# Declared as fixed (disabled-by-default, diagnostic) sensors since Home
# Assistant entities must be defined up front; the full, unrestricted decode
# is always available via the diagnostic raw-telemetry sensor's attributes
# regardless of what shows up here.
_EXPERIMENTAL_GROUP_SLOTS: dict[int, tuple[int, ...]] = {
    7: (1, 3, 4, 6),
    87: (6,),
}

# Speculative per-phase groups nested under top-level field "f4" - see the
# module docstring for the reasoning behind the unit/entity-class guesses.
# Each entry: (path from f4 to the repeated item list, index sub-field name,
# param-key path segment, sub-fields to expose per item).
_PHASES = (1, 2, 3)
_F4_F3_SUBFIELDS = ("f3", "f4", "f5")  # hypothesised reactive/real/apparent power
_F4_F4_SUBFIELDS = ("f4",)  # hypothesised voltage

# 254/46 (BMS report) flat sub-fields under "f5" that look promising but are
# not yet confirmed - see module docstring.
_BMS_CELL_VOLTAGE_FIELDS = ("f6", "f7", "f69")
_BMS_TEMPERATURE_FIELDS = ("f21", "f22", "f23", "f24", "f25")
_BMS_CAPACITY_FIELDS = ("f28", "f29")


def _merge_indexed_items(params: JSONDict, prefix: str, container: Any, index_key: str) -> None:
    """Merge a repeated protobuf group (decoded generically, so either a
    single dict or a list of dicts depending on how many items were present
    in this particular partial-update message) into ``params``, keyed by
    each item's own index sub-field rather than its position in the list.

    List position is NOT a stable phase/item identity across messages,
    because partial updates only include items that changed - e.g. a
    message might contain only phase 2 and phase 3, in which case list
    position 0 would be phase 2, not phase 1. Reading the explicit index
    field avoids that trap.
    """
    if container is None:
        return
    items = container if isinstance(container, list) else [container]
    for item in items:
        if not isinstance(item, dict):
            continue
        idx = item.get(index_key)
        if idx is None:
            continue
        for key, value in item.items():
            if key == index_key:
                continue
            params[f"{prefix}.{idx}.{key}"] = value


class Ocean2CommandMessage(PrivateAPIMessageProtocol):
    """Outgoing command wrapper, hand-encoded (see ocean2_protocol.py) since
    no compiled protobuf schema exists for this product yet."""

    def __init__(self, device_sn: str, command: Command):
        self._device_sn = device_sn
        self._command = command
        self._seq = Message.gen_seq()

    @override
    def to_mqtt_payload(self):
        header = proto.encode_header_message(
            device_sn=self._device_sn,
            cmd_func=self._command.func,
            cmd_id=self._command.id,
            seq=self._seq,
            src=32,
            dest=32,
            from_="HomeAssistant",
        )
        return proto.encode_send_header_msg(header)

    @override
    def to_dict(self) -> dict:
        return {
            "Ocean2SendHeaderMsg": {
                "cmd_func": self._command.func,
                "cmd_id": self._command.id,
                "seq": self._seq,
                "device_sn": self._device_sn,
            }
        }


_OTHER_MESSAGE_TYPES_PREFIX = "254_39.other_message_types."


class Ocean2RawTelemetrySensorEntity(SensorEntity, EcoFlowAbstractDataEntity):
    """Diagnostic sensor exposing the fully generic decode of the latest
    (cmd_func=254, cmd_id=39) "displayPropertyUpload" message as attributes.

    The field-number -> meaning mapping is not fully reverse engineered yet
    (see ocean2_protocol.py), so rather than guessing wrong and shipping
    misleading named sensors, everything that could be decoded is exposed
    here so it can be correlated against the EcoFlow app/portal over time.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:code-json"

    def __init__(self, client: EcoflowApiClient, device: "Ocean2"):
        super().__init__(client, device, "OCEAN 2 Raw Telemetry (Diagnostic)", "254_39.seq")
        self._attr_native_value = None

    def _handle_coordinator_update(self) -> None:
        params = self._device.data.params
        seq = params.get("254_39.seq")
        if seq is not None and seq != self._attr_native_value:
            self._attr_native_value = seq
            self.schedule_update_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        params = self._device.data.params
        other_message_types = {
            key[len(_OTHER_MESSAGE_TYPES_PREFIX) :]: value
            for key, value in params.items()
            if key.startswith(_OTHER_MESSAGE_TYPES_PREFIX)
        }
        return {
            "cmd_func": params.get("254_39.cmd_func"),
            "cmd_id": params.get("254_39.cmd_id"),
            "enc_type": params.get("254_39.enc_type"),
            "raw_decoded": params.get("254_39.raw_decoded"),
            # Keyed by "<cmd_func>_<cmd_id>" for every distinct message type
            # seen so far (accumulates over time) - see the module docstring
            # for why this exists (hunting for e.g. bpSoc outside of 254/39).
            "other_message_types_seen": other_message_types,
        }


class Ocean2(BaseInternalDevice):
    @override
    def sensors(self, client: EcoflowApiClient) -> Sequence[SensorEntity]:
        result: list[SensorEntity] = [Ocean2RawTelemetrySensorEntity(client, self)]
        for slot, title in _CONFIRMED_GROUP_87_POWER_SENSORS:
            result.append(
                WattsSensorEntity(
                    client,
                    self,
                    f"254_39.group_87.f{slot}",
                    title,
                )
            )
        for group, slots in _EXPERIMENTAL_GROUP_SLOTS.items():
            for slot in slots:
                result.append(
                    WattsSensorEntity(
                        client,
                        self,
                        f"254_39.group_{group}.f{slot}",
                        f"Experimental Power (field {group}.{slot}, unconfirmed)",
                        enabled=False,
                        diagnostic=True,
                    )
                )
        # Discovered via (cmd_func=254, cmd_id=46), a separate BMS/battery-pack
        # report - see module docstring and docs/devices/OCEAN_2.md.
        bms_prefix = f"{Command.BMS_REPORT.func}_{Command.BMS_REPORT.id}"
        result.append(
            LevelSensorEntity(
                client,
                self,
                f"{bms_prefix}.soc",
                "OCEAN 2 Battery SoC",
            )
        )

        # Speculative per-phase power (f4.f3) and voltage (f4.f4) sensors -
        # see module docstring for why these units/entity classes are a best
        # guess, not a confirmed mapping.
        for phase in _PHASES:
            for sub in _F4_F3_SUBFIELDS:
                result.append(
                    WattsSensorEntity(
                        client,
                        self,
                        f"254_39.f4_f3.phase.{phase}.{sub}",
                        f"Experimental Phase {phase} Power (field f4.f3.{sub}, unconfirmed)",
                        enabled=False,
                        diagnostic=True,
                    )
                )
            for sub in _F4_F4_SUBFIELDS:
                result.append(
                    VoltSensorEntity(
                        client,
                        self,
                        f"254_39.f4_f4.phase.{phase}.{sub}",
                        f"Experimental Phase {phase} Voltage (field f4.f4.{sub}, unconfirmed)",
                        enabled=False,
                        diagnostic=True,
                    )
                )

        # Speculative device temperature (top-level f118.f2).
        result.append(
            MilliCelsiusSensorEntity(
                client,
                self,
                "254_39.f118.f2",
                "Experimental Device Temperature (field 118.2, unconfirmed)",
                enabled=False,
                diagnostic=True,
            )
        )

        # Speculative BMS-pack details (254/46) - cell voltages, per-sensor
        # pack temperatures, and full/remaining capacity.
        for sub in _BMS_CELL_VOLTAGE_FIELDS:
            result.append(
                MilliVoltSensorEntity(
                    client,
                    self,
                    f"{bms_prefix}.{sub}",
                    f"Experimental Cell Voltage (field 46.{sub[1:]}, unconfirmed)",
                    enabled=False,
                    diagnostic=True,
                )
            )
        for sub in _BMS_TEMPERATURE_FIELDS:
            result.append(
                CelsiusSensorEntity(
                    client,
                    self,
                    f"{bms_prefix}.{sub}",
                    f"Experimental Pack Temperature (field 46.{sub[1:]}, unconfirmed)",
                    enabled=False,
                    diagnostic=True,
                )
            )
        for sub in _BMS_CAPACITY_FIELDS:
            result.append(
                CapacitySensorEntity(
                    client,
                    self,
                    f"{bms_prefix}.{sub}",
                    f"Experimental Pack Capacity (field 46.{sub[1:]}, unconfirmed)",
                    enabled=False,
                    diagnostic=True,
                )
            )

        result.append(self._status_sensor(client))
        return result

    @override
    def numbers(self, client: EcoflowApiClient) -> Sequence[NumberEntity]:
        return []

    @override
    def switches(self, client: EcoflowApiClient) -> Sequence[SwitchEntity]:
        return []

    @override
    def selects(self, client: EcoflowApiClient) -> Sequence[SelectEntity]:
        return []

    @override
    def _prepare_data(self, raw_data: bytes) -> dict[str, Any]:
        res: dict[str, Any] = {"params": {}}
        params = cast(JSONDict, res["params"])

        try:
            headers = proto.parse_send_header_msg(raw_data)
        except proto.ProtoParseError as error:
            _LOGGER.warning("Failed to parse OCEAN 2 envelope: %s. Raw: %s", error, raw_data.hex())
            return res

        for header in headers:
            if header.device_sn is not None and header.device_sn != self.device_data.sn:
                _LOGGER.info(
                    "Ignoring EcoPacket for SN %s on topic for SN %s",
                    header.device_sn,
                    self.device_data.sn,
                )
                continue

            _LOGGER.debug(
                "OCEAN 2 message cmd_func=%s cmd_id=%s seq=%s enc_type=%s pdata=%s",
                header.cmd_func,
                header.cmd_id,
                header.seq,
                header.enc_type,
                header.pdata.hex() if header.pdata else None,
            )

            if header.pdata is None:
                continue

            try:
                pdata = proto.maybe_decrypt_pdata(header.pdata, header.seq, header.enc_type)
            except Exception as error:  # pylint: disable=broad-except
                _LOGGER.warning("Failed to decrypt OCEAN 2 pdata: %s. Raw: %s", error, header.pdata.hex())
                continue

            # Record a generic decode of EVERY message type we see, keyed by
            # (cmd_func, cmd_id) - not just the confirmed 254/39
            # "displayPropertyUpload". Quantities like bpSoc (battery SoC)
            # have not shown up in any 254/39 capture so far; they may well
            # arrive via a message type this integration would otherwise
            # silently ignore. See Ocean2RawTelemetrySensorEntity's
            # ``other_message_types_seen`` attribute.
            try:
                generic = proto.generic_decode(pdata)
            except proto.ProtoParseError:
                generic = None
            if generic is not None:
                cmd_key = f"{header.cmd_func}_{header.cmd_id}"
                params[f"{_OTHER_MESSAGE_TYPES_PREFIX}{cmd_key}"] = generic

            if header.cmd_func == Command.BMS_REPORT.func and header.cmd_id == Command.BMS_REPORT.id:
                bms_prefix = f"{Command.BMS_REPORT.func}_{Command.BMS_REPORT.id}"
                pack = generic.get("f5") if isinstance(generic, dict) else None
                if isinstance(pack, dict):
                    soc = pack.get("f2")
                    if soc is not None:
                        params[f"{bms_prefix}.soc"] = soc
                    # Speculative BMS-pack details - see module docstring.
                    for sub in (*_BMS_CELL_VOLTAGE_FIELDS, *_BMS_TEMPERATURE_FIELDS, *_BMS_CAPACITY_FIELDS):
                        val = pack.get(sub)
                        if val is not None:
                            params[f"{bms_prefix}.{sub}"] = val

            if header.cmd_func != Command.DISPLAY_PROPERTY_UPLOAD.func or header.cmd_id != Command.DISPLAY_PROPERTY_UPLOAD.id:
                continue

            try:
                decoded = proto.decode_display_property_upload(pdata)
            except proto.ProtoParseError as error:
                _LOGGER.warning("Failed to parse OCEAN 2 payload: %s. Raw: %s", error, header.pdata.hex())
                continue

            prefix = f"{Command.DISPLAY_PROPERTY_UPLOAD.func}_{Command.DISPLAY_PROPERTY_UPLOAD.id}"
            params[f"{prefix}.seq"] = header.seq
            params[f"{prefix}.cmd_func"] = header.cmd_func
            params[f"{prefix}.cmd_id"] = header.cmd_id
            params[f"{prefix}.enc_type"] = header.enc_type
            params[f"{prefix}.raw_decoded"] = decoded["raw"]
            for group, values in decoded["experimental_power_groups"].items():
                for slot, value in values.items():
                    params[f"{prefix}.{group}.{slot}"] = value

            # group_87.f2 is signed Grid power (positive import). EcoFlow's
            # sparse proto3 updates sometimes omit it even during import and
            # always omit a zero. Home/Solar and Battery are also delivered
            # in separate sparse frames, so carry the latest Battery value
            # into the balance instead of treating an omitted f4 as zero.
            group_87 = decoded["experimental_power_groups"].get("group_87")
            if isinstance(group_87, dict):
                battery_key = f"{prefix}.group_87.f4"
                previous_battery_power = params.get(
                    battery_key,
                    self.data.params.get(battery_key),
                )
                grid_power = proto.derive_group_87_grid_power(
                    group_87,
                    previous_battery_power=(
                        float(previous_battery_power)
                        if isinstance(previous_battery_power, (int, float))
                        else None
                    ),
                )
                if grid_power is not None:
                    params[f"{prefix}.group_87.f2"] = grid_power

            # Speculative per-phase power/voltage groups and device
            # temperature, nested under top-level "f4"/"f118" - see module
            # docstring. Merged by each item's own index sub-field, not list
            # position (see _merge_indexed_items).
            raw = decoded["raw"] if isinstance(decoded["raw"], dict) else {}
            f4_data = raw.get("f4") if isinstance(raw.get("f4"), dict) else None
            if f4_data is not None:
                power_group = f4_data.get("f3")
                power_items = power_group.get("f1") if isinstance(power_group, dict) else None
                _merge_indexed_items(params, f"{prefix}.f4_f3.phase", power_items, "f6")

                voltage_group = f4_data.get("f4")
                voltage_items = voltage_group.get("f1") if isinstance(voltage_group, dict) else None
                _merge_indexed_items(params, f"{prefix}.f4_f4.phase", voltage_items, "f5")

            f118_data = raw.get("f118") if isinstance(raw.get("f118"), dict) else None
            if f118_data is not None:
                temp_val = f118_data.get("f2")
                if temp_val is not None:
                    params[f"{prefix}.f118.f2"] = temp_val

            res["cmdFunc"] = header.cmd_func
            res["cmdId"] = header.cmd_id
            res["timestamp"] = dt.utcnow()

        return res

    @override
    def get_quota_message(self) -> Message:
        # NOT CONFIRMED to trigger anything for OCEAN 2 - see Command.HEARTBEAT.
        # Harmless if ignored; telemetry otherwise arrives passively via the
        # data topic subscription regardless of this message.
        return Ocean2CommandMessage(device_sn=self.device_info.sn, command=Command.HEARTBEAT)

    def _status_sensor(self, client: EcoflowApiClient) -> StatusSensorEntity:
        return QuotaStatusSensorEntity(client, self)
