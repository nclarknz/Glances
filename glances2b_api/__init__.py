"""Client to interact with the Glances API."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from . import exceptions

_LOGGER = logging.getLogger(__name__)

RUNNING_STATES = ("running", "healthy", "unhealthy", "starting")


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

    def _rows(self, key: str) -> list[Any] | None:
        """Return the records of a list section.

        Glances 5 wraps list sections as {"data": [...], "time_since_update": ...};
        older versions return the list directly. Anything else gives None.
        """
        section = self.data.get(key)
        if isinstance(section, dict):
            section = section.get("data")
        return section if isinstance(section, list) else None

    def _dict(self, key: str) -> dict[str, Any] | None:
        """Return a dict section, unwrapping a {"data": {...}} wrapper if present."""
        section = self.data.get(key)
        if isinstance(section, dict) and isinstance(section.get("data"), dict):
            return section["data"]
        return section if isinstance(section, dict) else None

    @staticmethod
    def _container_fields(container: dict[str, Any]) -> dict[str, Any]:
        """Return the fields used for a container.

        Glances 5 uses flat keys; older versions nested them under "cpu" and "memory".
        """
        cpu_info = container.get("cpu") if isinstance(container.get("cpu"), dict) else {}
        mem_info = container.get("memory") if isinstance(container.get("memory"), dict) else {}
        cpu = container.get("cpu_percent", cpu_info.get("total", 0))
        mem = container.get("memory_usage", mem_info.get("usage", 0))
        return {
            "name": container.get("name"),
            "status": container.get("status", container.get("Status")),
            "cpu": float(cpu or 0),
            "mem": float(mem or 0),
            "started_at": container.get("started_at"),
            "uptime": container.get("uptime"),
            "id": container.get("id") or "",
            "engine": container.get("engine"),
        }

    async def get_ha_sensor_data(self) -> dict[str, Any]:
        """Create a dictionary with data for Home Assistant sensors."""
        await self.get_data("all")

        if not isinstance(self.data, dict):
            raise exceptions.GlancesApiError("Unexpected Glances 'all' payload format")

        sensor_data: dict[str, Any] = {}

        disks = self._rows("fs")
        if disks is not None:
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

        sensors = self._rows("sensors")
        if sensors is not None:
            sensor_data["sensors"] = {}
            for sensor in sensors:
                if not isinstance(sensor, dict):
                    continue
                label = sensor.get("label")
                sensor_type = sensor.get("type")
                if label is None or sensor_type is None:
                    continue
                sensor_data["sensors"].setdefault(label, {})[sensor_type] = sensor.get("value")

        mem = self._dict("mem")
        if mem is not None:
            sensor_data["mem"] = {
                "memory_use_percent": mem.get("percent"),
                "memory_use": round((mem.get("used") or 0) / 1024**2, 1),
                "memory_free": round((mem.get("free") or 0) / 1024**2, 1),
            }

        memswap = self._dict("memswap")
        if memswap is not None:
            sensor_data["memswap"] = {
                "swap_use_percent": memswap.get("percent"),
                "swap_use": round((memswap.get("used") or 0) / 1024**3, 1),
                "swap_free": round((memswap.get("free") or 0) / 1024**3, 1),
            }

        load = self._dict("load")
        if load is not None:
            sensor_data["load"] = {
                "processor_load": load.get("min15"),
                "processor_load_1m": load.get("min1"),
                "processor_load_5m": load.get("min5"),
            }

        processcount = self._dict("processcount")
        if processcount is not None:
            sensor_data["processcount"] = {
                "process_running": processcount.get("running"),
                "process_total": processcount.get("total"),
                "process_thread": processcount.get("thread"),
                "process_sleeping": processcount.get("sleeping"),
            }

        amps = self._rows("amps")
        if amps is not None:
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
                    if match:
                        rescount = int(match.group(0))
                    else:
                        count = amp.get("count")
                        rescount = int(count) if isinstance(count, (int, float)) else 0
                sensor_data["amps"][name] = {
                    "result": restext,
                    "resultcount": rescount,
                }

        quicklook = self._dict("quicklook")
        if quicklook is not None:
            sensor_data["cpu"] = {"cpu_use_percent": quicklook.get("cpu")}

        percpu = self._rows("percpu")
        if percpu is not None:
            sensor_data["percpu"] = {}
            for cpu in percpu:
                if not isinstance(cpu, dict) or "cpu_number" not in cpu:
                    continue
                sensor_data["percpu"][str(cpu["cpu_number"])] = {
                    "cpu_use_percent": cpu.get("total")
                }

        networks = self._rows("network")
        if networks is not None:
            sensor_data["network"] = {}
            for network in networks:
                if not isinstance(network, dict):
                    continue
                interface_name = network.get("interface_name")
                if not interface_name:
                    continue
                # Glances 5 reports rates in bytes per second directly.
                rx = network.get("bytes_recv")
                tx = network.get("bytes_sent")
                speed = network.get("bytes_speed_rate_per_sec") or 0
                sensor_data["network"][interface_name] = {
                    "is_up": network.get("is_up"),
                    "rx": rx,
                    "tx": tx,
                    "speed": round(speed / 1024**3, 1),
                }

        containers = self._rows("containers")
        if containers is not None:
            fields = [self._container_fields(c) for c in containers if isinstance(c, dict)]
            active = [f for f in fields if f["status"] in RUNNING_STATES]
            sensor_data["docker"] = {
                "docker_active": len(active),
                "docker_cpu_use": round(sum(f["cpu"] for f in active), 1),
                "docker_memory_use": round(sum(f["mem"] for f in active) / 1024**2, 1),
            }
            container_list: list[str] = []
            for f in fields:
                if f["started_at"]:
                    uptime_txt = str(int(time.time() - float(f["started_at"])))
                else:
                    uptime_txt = "None" if f["uptime"] is None else str(f["uptime"])
                container_list.append(
                    json.dumps(
                        {
                            "n": f["name"],
                            "c": round(f["cpu"], 1),
                            "m": round(f["mem"] / 1024**2, 1),
                            "u": uptime_txt,
                            "s": f["status"],
                            "i": f["id"][:8],
                            "e": f["engine"],
                        }
                    )
                )
            sensor_data["containers"] = {"containerslist": json.dumps(container_list)}

        raid_rows = self._rows("raid")
        if raid_rows is not None:
            sensor_data["raid"] = {
                r["name"]: r for r in raid_rows if isinstance(r, dict) and r.get("name")
            }

        uptime = self.data.get("uptime")
        if isinstance(uptime, str):
            sensor_data["uptime"] = uptime
        elif isinstance(uptime, dict):
            # Normalise to an ISO 8601 duration string, which the coordinator parses.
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

        gpu = self._rows("gpu")
        if gpu is not None:
            sensor_data["gpu"] = {}
            for sensor in gpu:
                if not isinstance(sensor, dict):
                    continue
                name = sensor.get("name", "gpu")
                gpu_id = sensor.get("gpu_id", "unknown")
                sensor_data["gpu"][f"{name} (GPU {gpu_id})"] = {
                    "temperature": sensor.get("temperature") or 0,
                    "mem": sensor.get("mem") or 0,
                    "proc": sensor.get("proc") or 0,
                    "fan_speed": sensor.get("fan_speed") or 0,
                }

        diskio = self._rows("diskio")
        if diskio is not None:
            sensor_data["diskio"] = {}
            for disk in diskio:
                if not isinstance(disk, dict):
                    continue
                disk_name = disk.get("disk_name")
                if not disk_name:
                    continue
                # Glances 5 reports read and write rates in bytes per second directly.
                sensor_data["diskio"][disk_name] = {
                    "read": round(disk.get("read_bytes") or 0),
                    "write": round(disk.get("write_bytes") or 0),
                }

        return sensor_data
