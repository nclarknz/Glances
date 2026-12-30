"""Client to interact with the Glances API."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from . import exceptions

_LOGGER = logging.getLogger(__name__)


class Glances:
    """A class for handling the data retrieval."""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 61208,
        version: int = 5,
        ssl: bool = False,
        verify_ssl: bool = True,
        username: str | None = None,
        password: str | None = None,
        httpx_client: httpx.AsyncClient | None = None,
    ):
        """Initialize the connection."""
        if version == 2:
            _LOGGER.warning(
                "Glances api older than v3 will not be supported in the next release."
            )

        scheme = "https" if ssl else "http"
        self.url = f"{scheme}://{host}:{port}/api/{version}"
        self.data: dict[str, Any] = {}
        self.plugins: list[str] = []
        self.values: Any = None
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl
        self.httpx_client = httpx_client
        self.version = version

    async def get_data(self, endpoint: str) -> None:
        """Retrieve data from a Glances API endpoint and store it on the instance."""
        url = f"{self.url}/{endpoint}"

        # Use the provided client if available; otherwise create a short-lived client.
        owns_client = self.httpx_client is None
        client = self.httpx_client or httpx.AsyncClient(verify=self.verify_ssl)

        try:
            try:
                if self.password is None:
                    response = await client.get(url)
                elif self.username is not None:
                    response = await client.get(url, auth=(self.username, self.password))
                else:
                    raise ValueError("Password was provided without a username.")
            except (httpx.ConnectError, httpx.TimeoutException) as err:
                raise exceptions.GlancesApiConnectionError(
                    f"Connection to {url} failed"
                ) from err
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code == httpx.codes.UNAUTHORIZED:
            raise exceptions.GlancesApiAuthorizationError("Please check your credentials")

        if response.status_code != httpx.codes.OK:
            raise exceptions.GlancesApiNoDataAvailable(
                f"endpoint: '{endpoint}' is not valid"
            )

        try:
            payload = response.json()
        except (ValueError, TypeError) as err:
            _LOGGER.error("Can not load data from Glances")
            raise exceptions.GlancesApiConnectionError(
                "Unable to get the data from Glances"
            ) from err

        _LOGGER.debug("Glances %s payload: %s", endpoint, payload)

        if endpoint == "all":
            if not isinstance(payload, dict):
                raise exceptions.GlancesApiError("Unexpected Glances 'all' payload format")
            self.data = payload
        elif endpoint == "pluginslist":
            if not isinstance(payload, list):
                raise exceptions.GlancesApiError(
                    "Unexpected Glances 'pluginslist' payload format"
                )
            self.plugins = payload

    async def get_metrics(self, element: str) -> None:
        """Get all the metrics for a monitored element."""
        await self.get_data("all")
        await self.get_data("pluginslist")

        if not isinstance(self.data, dict):
            raise exceptions.GlancesApiError("Unexpected Glances 'all' payload format")
        if not isinstance(self.plugins, list):
            raise exceptions.GlancesApiError("Unexpected Glances 'pluginslist' payload format")

        if element in self.plugins and element in self.data:
            self.values = self.data[element]
        else:
            raise exceptions.GlancesApiError(f"Element data not available: {element}")

    async def get_ha_sensor_data(self) -> dict[str, Any]:
        """Create a dictionary with data for Home Assistant sensors."""
        await self.get_data("all")

        if not isinstance(self.data, dict):
            raise exceptions.GlancesApiError("Unexpected Glances 'all' payload format")

        sensor_data: dict[str, Any] = {}

        disks = self.data.get("fs")
        if isinstance(disks, list):
            sensor_data["fs"] = {}
            for disk in disks:
                if not isinstance(disk, dict):
                    continue
                mnt_point = disk.get("mnt_point")
                if not mnt_point:
                    continue
                size = disk.get("size") or 0
                used = disk.get("used") or 0
                free = disk.get("free")
                if free is None:
                    free = max(size - used, 0)
                sensor_data["fs"][mnt_point] = {
                    "disk_use": round(used / 1024**3, 1),
                    "disk_use_percent": disk.get("percent"),
                    "disk_free": round(free / 1024**3, 1),
                }

        sensors = self.data.get("sensors")
        if isinstance(sensors, list):
            sensor_data["sensors"] = {}
            for sensor in sensors:
                if not isinstance(sensor, dict):
                    continue
                label = sensor.get("label")
                sensor_type = sensor.get("type")
                if label is None or sensor_type is None:
                    continue
                sensor_data["sensors"].setdefault(label, {})[sensor_type] = sensor.get("value")

        mem = self.data.get("mem")
        if isinstance(mem, dict):
            sensor_data["mem"] = {
                "memory_use_percent": mem.get("percent"),
                "memory_use": round((mem.get("used") or 0) / 1024**2, 1),
                "memory_free": round((mem.get("free") or 0) / 1024**2, 1),
            }

        memswap = self.data.get("memswap")
        if isinstance(memswap, dict):
            sensor_data["memswap"] = {
                "swap_use_percent": memswap.get("percent"),
                "swap_use": round((memswap.get("used") or 0) / 1024**3, 1),
                "swap_free": round((memswap.get("free") or 0) / 1024**3, 1),
            }

        load = self.data.get("load")
        if isinstance(load, dict):
            sensor_data["load"] = {
                "processor_load": load.get("min15"),
                "processor_load_1m": load.get("min1"),
                "processor_load_5m": load.get("min5"),
            }

        processcount = self.data.get("processcount")
        if isinstance(processcount, dict):
            sensor_data["processcount"] = {
                "process_running": processcount.get("running"),
                "process_total": processcount.get("total"),
                "process_thread": processcount.get("thread"),
                "process_sleeping": processcount.get("sleeping"),
            }

        amps = self.data.get("amps")
        if isinstance(amps, list):
            sensor_data["amps"] = {}
            for amp in amps:
                if not isinstance(amp, dict):
                    continue
                name = amp.get("name")
                if not name:
                    continue
                result = amp.get("result")
                if result is None:
                    restext = "None"
                    rescount = 0
                else:
                    restext = str(result)
                    match = re.search(r"^\d+", restext)
                    rescount = int(match.group(0)) if match else 0
                sensor_data["amps"][name] = {
                    "result": restext,
                    "resultcount": rescount,
                }

        quicklook = self.data.get("quicklook")
        if isinstance(quicklook, dict):
            sensor_data["cpu"] = {"cpu_use_percent": quicklook.get("cpu")}

        percpu = self.data.get("percpu")
        if isinstance(percpu, list):
            sensor_data["percpu"] = {}
            for cpu in percpu:
                if not isinstance(cpu, dict) or "cpu_number" not in cpu:
                    continue
                sensor_data["percpu"][str(cpu["cpu_number"])] = {
                    "cpu_use_percent": cpu.get("total")
                }

        networks = self.data.get("network")
        if isinstance(networks, list):
            sensor_data["network"] = {}
            for network in networks:
                if not isinstance(network, dict):
                    continue
                interface_name = network.get("interface_name")
                if not interface_name:
                    continue

                rx = tx = None
                time_since_update = network.get("time_since_update") or 0
                if self.version <= 3:
                    rx_bytes = network.get("rx")
                    tx_bytes = network.get("tx")
                    if rx_bytes is not None and time_since_update:
                        rx = round(rx_bytes / time_since_update)
                    if tx_bytes is not None and time_since_update:
                        tx = round(tx_bytes / time_since_update)
                else:
                    rx = network.get("bytes_recv_rate_per_sec")
                    tx = network.get("bytes_sent_rate_per_sec")

                speed = network.get("speed") or 0
                sensor_data["network"][interface_name] = {
                    "is_up": network.get("is_up"),
                    "rx": rx,
                    "tx": tx,
                    "speed": round(speed / 1024**3, 1),
                }

        containers_data: list[Any] | None = None
        if self.version <= 3:
            docker_section = self.data.get("dockers") or self.data.get("containers")
            if isinstance(docker_section, dict):
                raw_containers = docker_section.get("containers")
                if isinstance(raw_containers, list):
                    containers_data = raw_containers
        else:
            raw_containers = self.data.get("containers")
            if isinstance(raw_containers, list):
                containers_data = raw_containers

        if containers_data:
            active_containers = [
                container
                for container in containers_data
                if isinstance(container, dict)
                and (
                    container.get("status") == "running"
                    or container.get("Status") == "running"
                )
            ]

            sensor_data["docker"] = {"docker_active": len(active_containers)}

            cpu_use = 0.0
            mem_use = 0.0
            for container in active_containers:
                cpu_info = container.get("cpu") if isinstance(container.get("cpu"), dict) else {}
                mem_info = (
                    container.get("memory")
                    if isinstance(container.get("memory"), dict)
                    else {}
                )
                cpu_use += float(cpu_info.get("total", 0) or 0)
                mem_use += float(mem_info.get("usage", 0) or 0)

            sensor_data["docker"]["docker_cpu_use"] = round(cpu_use, 1)
            sensor_data["docker"]["docker_memory_use"] = round(mem_use / 1024**2, 1)

            container_list: list[str] = []
            for container in containers_data:
                if not isinstance(container, dict):
                    continue
                cpu_info = container.get("cpu") if isinstance(container.get("cpu"), dict) else {}
                mem_info = (
                    container.get("memory")
                    if isinstance(container.get("memory"), dict)
                    else {}
                )
                uptime = container.get("uptime")
                uptime_txt = "None" if uptime is None else str(uptime)
                container_dict = {
                    "n": container.get("name"),
                    "c": round(float(cpu_info.get("total", 0) or 0), 1),
                    "m": round(float(mem_info.get("usage", 0) or 0) / 1024**2, 1),
                    "u": uptime_txt,
                    "s": container.get("status", container.get("Status")),
                    "i": (container.get("id") or "")[:8],
                    "e": container.get("engine"),
                }
                container_list.append(json.dumps(container_dict))

            sensor_data["containers"] = {"containerslist": json.dumps(container_list)}

        raid = self.data.get("raid")
        if isinstance(raid, dict):
            # HA glances2 sensor.py expects raid as {label: {param: value}}.
            # Some Glances versions return a flat dict of params for a single RAID array.
            if raid and all(not isinstance(value, dict) for value in raid.values()):
                label = str(raid.get("name") or raid.get("array") or "raid")
                sensor_data["raid"] = {label: raid}
            else:
                sensor_data["raid"] = raid
        elif isinstance(raid, list):
            normalized_raid: dict[str, Any] = {}
            for idx, item in enumerate(raid):
                if not isinstance(item, dict):
                    continue
                label = str(item.get("name") or item.get("array") or f"raid{idx}")
                normalized_raid[label] = item
            if normalized_raid:
                sensor_data["raid"] = normalized_raid
        elif raid is not None:
            sensor_data["raid"] = raid

        uptime = self.data.get("uptime")
        if isinstance(uptime, str):
            sensor_data["uptime"] = uptime
        elif isinstance(uptime, dict):
            # Some Glances versions return uptime as a dict; normalize to an ISO 8601
            # duration string because the HA coordinator parses it with parse_duration().
            seconds = uptime.get("seconds")
            days_val = uptime.get("days")
            hours_val = uptime.get("hours")
            minutes_val = uptime.get("minutes")
            if any(isinstance(v, (int, float)) for v in (days_val, hours_val, minutes_val)):
                total = (
                    int(days_val or 0) * 86400
                    + int(hours_val or 0) * 3600
                    + int(minutes_val or 0) * 60
                    + int(seconds or 0)
                )
            elif isinstance(seconds, (int, float)):
                total = int(seconds)
            else:
                total = None
                for key in ("uptime_seconds", "value"):
                    val = uptime.get(key)
                    if isinstance(val, (int, float)):
                        total = int(val)
                        break
            if total is not None:
                total = max(total, 0)
                days, rem = divmod(total, 86400)
                hours, rem = divmod(rem, 3600)
                minutes, secs = divmod(rem, 60)
                sensor_data["uptime"] = f"P{days}DT{hours}H{minutes}M{secs}S"
            else:
                for key in ("uptime", "text"):
                    val = uptime.get(key)
                    if isinstance(val, str) and val:
                        sensor_data["uptime"] = val
                        break
        elif isinstance(uptime, (int, float)):
            total = max(int(uptime), 0)
            days, rem = divmod(total, 86400)
            hours, rem = divmod(rem, 3600)
            minutes, secs = divmod(rem, 60)
            sensor_data["uptime"] = f"P{days}DT{hours}H{minutes}M{secs}S"

        gpu = self.data.get("gpu")
        if isinstance(gpu, list):
            sensor_data["gpu"] = {}
            for sensor in gpu:
                if not isinstance(sensor, dict):
                    continue
                name = sensor.get("name", "gpu")
                gpu_id = sensor.get("gpu_id", "unknown")
                sensor_data["gpu"][f"{name} (GPU {gpu_id})"] = {
                    "temperature": sensor.get("temperature", 0),
                    "mem": sensor.get("mem", 0),
                    "proc": sensor.get("proc", 0),
                    "fan_speed": sensor.get("fan_speed", 0),
                }

        diskio = self.data.get("diskio")
        if isinstance(diskio, list):
            sensor_data["diskio"] = {}
            for disk in diskio:
                if not isinstance(disk, dict):
                    continue
                disk_name = disk.get("disk_name")
                if not disk_name:
                    continue
                time_since_update = disk.get("time_since_update") or 0
                read_bytes = disk.get("read_bytes") or 0
                write_bytes = disk.get("write_bytes") or 0
                if time_since_update:
                    read_rate = round(read_bytes / time_since_update)
                    write_rate = round(write_bytes / time_since_update)
                else:
                    read_rate = 0
                    write_rate = 0
                sensor_data["diskio"][disk_name] = {
                    "read": read_rate,
                    "write": write_rate,
                }

        return sensor_data
