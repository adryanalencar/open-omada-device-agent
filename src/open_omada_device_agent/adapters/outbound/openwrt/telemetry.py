"""Platform telemetry mapped to Omada AP inform keys."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ....contexts.clients.domain import ClientRadioBand, WirelessClientState
from ....contexts.wireless.domain import RadioBand
from ....shared.domain import MacAddress
from ....util.mac_format import to_omada
from .uci import CommandRunner, SubprocessRunner
from ....application.contracts import PlatformCapabilities
from .capabilities import detect_platform_capabilities

INFORM_SUFFIX_BY_BAND = {
    RadioBand.TWO_G: "2G",
    RadioBand.FIVE_G: "5G",
    RadioBand.FIVE_G2: "5G2",
    RadioBand.SIX_G: "6G",
}


@dataclass(frozen=True)
class OpenWrtWirelessInterface:
    ifname: str
    ssid: str | None
    band: RadioBand | None


class OpenWrtWirelessTelemetry:
    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner = runner or SubprocessRunner()

    def collect(self) -> dict[str, object]:
        try:
            result = self._runner.run(["ubus", "call", "network.wireless", "status"])
        except OSError:
            return {}
        if result.returncode != 0 or not result.stdout.strip():
            return {}
        try:
            status = json.loads(result.stdout)
        except json.JSONDecodeError:
            return {}
        if not isinstance(status, Mapping):
            return {}
        return _augment_with_hostapd_ssid_stats(
            openwrt_wireless_inform_from_status(status),
            status,
            self._runner,
        )


class OpenWrtHostapdClientTelemetry:
    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner = runner or SubprocessRunner()

    def collect(self) -> tuple[WirelessClientState, ...]:
        try:
            result = self._runner.run(["ubus", "call", "network.wireless", "status"])
        except OSError:
            return ()
        if result.returncode != 0 or not result.stdout.strip():
            return ()
        try:
            status = json.loads(result.stdout)
        except json.JSONDecodeError:
            return ()
        if not isinstance(status, Mapping):
            return ()

        clients: list[WirelessClientState] = []
        for interface in openwrt_wireless_interfaces_from_status(status):
            hostapd = self._runner.run(
                ["ubus", "call", f"hostapd.{interface.ifname}", "get_clients"]
            )
            if hostapd.returncode != 0 or not hostapd.stdout.strip():
                continue
            try:
                hostapd_status = json.loads(hostapd.stdout)
            except json.JSONDecodeError:
                continue
            if isinstance(hostapd_status, Mapping):
                clients.extend(hostapd_client_states(interface, hostapd_status))
        return tuple(sorted(clients, key=lambda client: client.mac))


def collect_openwrt_wireless_inform(
    *,
    capabilities: PlatformCapabilities | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, object]:
    detected = capabilities or detect_platform_capabilities()
    if detected.platform != "openwrt" or not detected.has_ubus:
        return {}
    return OpenWrtWirelessTelemetry(runner).collect()


def collect_openwrt_wireless_clients(
    *,
    capabilities: PlatformCapabilities | None = None,
    runner: CommandRunner | None = None,
) -> tuple[WirelessClientState, ...]:
    detected = capabilities or detect_platform_capabilities()
    if detected.platform != "openwrt" or not detected.has_ubus:
        return ()
    return OpenWrtHostapdClientTelemetry(runner).collect()


def openwrt_wireless_inform_from_status(status: Mapping[str, Any]) -> dict[str, object]:
    payload: dict[str, object] = {}
    for radio_name, raw_radio in status.items():
        if not isinstance(raw_radio, Mapping):
            continue
        band = _band_from_radio_name(str(radio_name))
        if band is None:
            continue
        suffix = INFORM_SUFFIX_BY_BAND[band]
        interfaces = _interfaces(raw_radio.get("interfaces"))
        wireless_info = _wireless_info(raw_radio, interfaces)
        if wireless_info:
            payload[f"wSettings_{suffix}"] = wireless_info
        ssid_stats = tuple(
            stats
            for interface in interfaces
            if (stats := _ssid_stats(interface)) is not None
        )
        if ssid_stats:
            payload[f"ssidStats_{suffix}"] = list(ssid_stats)
    return payload


def openwrt_wireless_interfaces_from_status(
    status: Mapping[str, Any],
) -> tuple[OpenWrtWirelessInterface, ...]:
    interfaces: list[OpenWrtWirelessInterface] = []
    for radio_name, raw_radio in status.items():
        if not isinstance(raw_radio, Mapping):
            continue
        band = _band_from_radio_name(str(radio_name))
        for interface in _interfaces(raw_radio.get("interfaces")):
            ifname = _interface_ifname(interface)
            if not ifname:
                continue
            config = _mapping(interface.get("config"))
            ssid = interface.get("ssid") or config.get("ssid")
            interfaces.append(
                OpenWrtWirelessInterface(
                    ifname=str(ifname),
                    ssid=str(ssid) if ssid else None,
                    band=band,
                )
            )
    return tuple(interfaces)


def hostapd_client_states(
    interface: OpenWrtWirelessInterface,
    hostapd_status: Mapping[str, Any],
) -> tuple[WirelessClientState, ...]:
    raw_clients = hostapd_status.get("clients")
    if not isinstance(raw_clients, Mapping):
        return ()
    clients: list[WirelessClientState] = []
    for raw_mac, raw_client in raw_clients.items():
        if not isinstance(raw_client, Mapping):
            continue
        try:
            mac = MacAddress(str(raw_mac)).value
        except ValueError:
            continue
        bytes_info = _mapping(raw_client.get("bytes"))
        packet_info = _mapping(raw_client.get("packets"))
        rate_info = _mapping(raw_client.get("rate"))
        clients.append(
            WirelessClientState(
                mac=mac,
                ssid=interface.ssid,
                radio=(ClientRadioBand(interface.band.value) if interface.band is not None else None),
                rssi=_optional_int(raw_client.get("signal"), raw_client.get("rssi")),
                snr=_optional_int(raw_client.get("snr")),
                # Domain names are historical: rx_bytes is serialized as Omada
                # "down"; hostapd tx is AP -> station downlink traffic.
                rx_bytes=_counter(bytes_info, "tx", "tx_bytes"),
                tx_bytes=_counter(bytes_info, "rx", "rx_bytes"),
                rx_packets=_optional_int(packet_info.get("rx"), packet_info.get("rx_packets")),
                tx_packets=_optional_int(packet_info.get("tx"), packet_info.get("tx_packets")),
                rx_rate=_optional_int(rate_info.get("rx"), raw_client.get("rx_rate")),
                tx_rate=_optional_int(rate_info.get("tx"), raw_client.get("tx_rate")),
                association_time=_optional_int(
                    raw_client.get("connected_time"),
                    raw_client.get("association_time"),
                    raw_client.get("aTime"),
                ),
            )
        )
    return tuple(clients)


def _augment_with_hostapd_ssid_stats(
    payload: dict[str, object],
    status: Mapping[str, Any],
    runner: CommandRunner,
) -> dict[str, object]:
    for interface in openwrt_wireless_interfaces_from_status(status):
        if interface.band is None or not interface.ssid:
            continue
        hostapd = runner.run(
            ["ubus", "call", f"hostapd.{interface.ifname}", "get_clients"]
        )
        if hostapd.returncode != 0 or not hostapd.stdout.strip():
            continue
        try:
            hostapd_status = json.loads(hostapd.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(hostapd_status, Mapping):
            continue
        stats = _hostapd_ssid_stats(interface.ssid, hostapd_status)
        if stats is None:
            continue
        suffix = INFORM_SUFFIX_BY_BAND[interface.band]
        _upsert_ssid_stats(payload, suffix, stats)
        _merge_radio_traffic(payload, suffix, stats)
        _merge_radio_station_count(payload, suffix, int(stats["clntNum"]))
    return payload


def _hostapd_ssid_stats(
    ssid: str,
    hostapd_status: Mapping[str, Any],
) -> dict[str, object] | None:
    raw_clients = hostapd_status.get("clients")
    if not isinstance(raw_clients, Mapping):
        return None
    clients = tuple(
        raw_client
        for raw_client in raw_clients.values()
        if isinstance(raw_client, Mapping)
    )
    stats: dict[str, object] = {"ssid": ssid, "clntNum": len(clients)}
    down = sum(_counter(_mapping(client.get("bytes")), "tx", "tx_bytes") for client in clients)
    up = sum(_counter(_mapping(client.get("bytes")), "rx", "rx_bytes") for client in clients)
    down_packets = sum(
        _counter(_mapping(client.get("packets")), "tx", "tx_packets")
        for client in clients
    )
    up_packets = sum(
        _counter(_mapping(client.get("packets")), "rx", "rx_packets")
        for client in clients
    )
    if down:
        stats["down"] = down
    if up:
        stats["up"] = up
    if down_packets:
        stats["downPkts"] = down_packets
    if up_packets:
        stats["upPkts"] = up_packets
    return stats


def _upsert_ssid_stats(
    payload: dict[str, object],
    suffix: str,
    stats: dict[str, object],
) -> None:
    key = f"ssidStats_{suffix}"
    existing = payload.get(key)
    if isinstance(existing, list):
        for index, item in enumerate(existing):
            if isinstance(item, dict) and item.get("ssid") == stats.get("ssid"):
                merged = dict(item)
                merged.update(stats)
                existing[index] = merged
                return
        existing.append(stats)
        return
    payload[key] = [stats]


def _merge_radio_station_count(
    payload: dict[str, object],
    suffix: str,
    station_count: int,
) -> None:
    if station_count <= 0:
        return
    key = f"wSettings_{suffix}"
    raw = payload.get(key)
    info = raw if isinstance(raw, dict) else {}
    current = _optional_int(info.get("staNum")) or 0
    if raw is not info:
        payload[key] = info
    info["staNum"] = max(current, station_count)


def _merge_radio_traffic(
    payload: dict[str, object],
    suffix: str,
    ssid_stats: Mapping[str, object],
) -> None:
    key = f"radioTraffic_{suffix}"
    raw = payload.get(key)
    traffic = raw if isinstance(raw, dict) else {}
    if raw is not traffic:
        payload[key] = traffic
    _add_counter(traffic, "tx", ssid_stats.get("down"))
    _add_counter(traffic, "rx", ssid_stats.get("up"))
    _add_counter(traffic, "txP", ssid_stats.get("downPkts"))
    _add_counter(traffic, "rxP", ssid_stats.get("upPkts"))
    for required_key in ("tx", "rx", "txP", "rxP", "txDP", "rxDP", "txEP", "rxEP", "txRP", "rxRP"):
        traffic.setdefault(required_key, 0)


def _wireless_info(
    radio: Mapping[str, Any],
    interfaces: tuple[Mapping[str, Any], ...],
) -> dict[str, object]:
    config = _mapping(radio.get("config"))
    info: dict[str, object] = {}
    channel = config.get("channel") or radio.get("channel")
    if channel not in (None, ""):
        info["ch"] = str(channel)
    band_width = config.get("htmode") or config.get("bandwidth") or radio.get("htmode")
    if band_width not in (None, ""):
        info["bw"] = str(band_width)
    radio_mode = config.get("hwmode") or config.get("mode") or radio.get("hwmode")
    if radio_mode not in (None, ""):
        info["rdMode"] = str(radio_mode)
    tx_power = _optional_int(config.get("txpower"), radio.get("txpower"))
    if tx_power is not None:
        # Omada 6.4 drops the last three characters before parsing the number.
        info["txPower"] = f"{tx_power}dBm"
    station_total = sum(_station_count(interface) for interface in interfaces)
    if station_total:
        info["staNum"] = station_total
    return info


def _ssid_stats(interface: Mapping[str, Any]) -> dict[str, object] | None:
    config = _mapping(interface.get("config"))
    ssid = config.get("ssid") or interface.get("ssid")
    if not ssid:
        return None
    stats: dict[str, object] = {
        "ssid": str(ssid),
        "clntNum": _station_count(interface),
    }
    bssid = interface.get("bssid") or config.get("bssid") or config.get("macaddr")
    if bssid:
        try:
            stats["bssid"] = to_omada(str(bssid))
        except ValueError:
            stats["bssid"] = str(bssid)
    counters = _mapping(interface.get("statistics") or interface.get("stats"))
    if counters:
        # Omada names traffic from AP perspective: tx is downlink to the client,
        # rx is uplink from the client.
        _copy_counter(stats, "down", counters, "tx_bytes", "txByte", "tx")
        _copy_counter(stats, "up", counters, "rx_bytes", "rxByte", "rx")
        _copy_counter(stats, "downPkts", counters, "tx_packets", "txPackets", "txP")
        _copy_counter(stats, "upPkts", counters, "rx_packets", "rxPackets", "rxP")
    return stats


def _interfaces(raw: Any) -> tuple[Mapping[str, Any], ...]:
    if isinstance(raw, Mapping):
        values = raw.values()
    elif isinstance(raw, list | tuple):
        values = raw
    else:
        return ()
    return tuple(item for item in values if isinstance(item, Mapping))


def _station_count(interface: Mapping[str, Any]) -> int:
    for key in ("stations", "assoclist", "clients"):
        raw = interface.get(key)
        if isinstance(raw, Mapping | list | tuple):
            return len(raw)
    for key in ("num_sta", "staNum"):
        raw = interface.get(key)
        if raw is not None:
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                return 0
    return 0


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _interface_ifname(interface: Mapping[str, Any]) -> str | None:
    config = _mapping(interface.get("config"))
    for value in (
        interface.get("ifname"),
        interface.get("ifname_current"),
        interface.get("section"),
        config.get("ifname"),
    ):
        if value:
            return str(value)
    return None


def _copy_counter(
    target: dict[str, object],
    target_key: str,
    source: Mapping[str, Any],
    *source_keys: str,
) -> None:
    for key in source_keys:
        value = source.get(key)
        if value is None:
            continue
        try:
            target[target_key] = max(0, int(value))
        except (TypeError, ValueError):
            continue
        return


def _add_counter(target: dict[str, object], target_key: str, value: object) -> None:
    try:
        parsed = max(0, int(value)) if value is not None else 0
    except (TypeError, ValueError):
        parsed = 0
    if parsed or target_key in target:
        target[target_key] = int(target.get(target_key, 0)) + parsed


def _counter(source: Mapping[str, Any], *source_keys: str) -> int:
    return _optional_int(*(source.get(key) for key in source_keys)) or 0


def _optional_int(*values: Any) -> int | None:
    for value in values:
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _band_from_radio_name(name: str) -> RadioBand | None:
    normalized = name.strip().lower()
    if normalized in {"radio0", "2g", "2g4"}:
        return RadioBand.TWO_G
    if normalized in {"radio1", "5g"}:
        return RadioBand.FIVE_G
    if normalized in {"radio2", "5g2"}:
        return RadioBand.FIVE_G2
    if normalized in {"radio3", "6g"}:
        return RadioBand.SIX_G
    return None
