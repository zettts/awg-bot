import asyncio
import logging
import os
import re
import aiohttp
from config import config

logger = logging.getLogger(__name__)

IHOR_HOST = os.getenv("TOPVPN_MONITOR_IHOR_HOST", "95.81.76.197")
IHOR_USER = os.getenv("TOPVPN_MONITOR_IHOR_USER", "root")
IHOR_SSH_KEY = os.getenv("TOPVPN_MONITOR_SSH_KEY", "/home/ubuntu/.ssh/ihor_monitor_ed25519")
IHOR_KNOWN_HOSTS = os.getenv("TOPVPN_MONITOR_KNOWN_HOSTS", "/home/ubuntu/.ssh/known_hosts")

COMBINED_CMD = "top -bn2 -d 0.2 | grep 'Cpu(s)' | tail -n 1; free -m; df -h /"
NETWORK_CMD = (
    "cat /sys/class/net/ens3/statistics/rx_bytes; "
    "cat /sys/class/net/ens3/statistics/tx_bytes"
)


async def _run_process(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "LC_ALL": "C"},
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()
        raise
    if proc.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip()[:300] or
                           f"Monitoring command exited {proc.returncode}")
    if not stdout.strip():
        raise RuntimeError("Monitoring command returned no data")
    return stdout.decode(errors="replace")


async def _run_local(cmd: str) -> str:
    return await _run_process("/bin/sh", "-c", cmd)


async def _run_remote(cmd: str) -> str:
    commands = {COMBINED_CMD: "stats", NETWORK_CMD: "network"}
    if cmd not in commands:
        raise ValueError("Unsupported monitoring command")
    return await _run_process(
        "ssh", "-i", IHOR_SSH_KEY,
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={IHOR_KNOWN_HOSTS}",
        f"{IHOR_USER}@{IHOR_HOST}", commands[cmd],
    )


def _parse_stats(raw: str) -> dict:
    result = {"cpu": "н/д", "ram": "н/д", "swap": "н/д", "disk": "н/д"}

    cpu_match = re.search(r"([\d.]+)\s+id(?:,|\s|$)", raw)
    if cpu_match:
        result["cpu"] = f"{100 - float(cpu_match.group(1)):.1f}%"

    mem_match = re.search(r"Mem:\s+(\d+)\s+(\d+)", raw)
    if mem_match:
        total, used = int(mem_match.group(1)), int(mem_match.group(2))
        pct = (used / total * 100) if total else 0
        result["ram"] = f"{used} / {total} МБ ({pct:.0f}%)"

    swap_match = re.search(r"Swap:\s+(\d+)\s+(\d+)", raw)
    if swap_match:
        total, used = int(swap_match.group(1)), int(swap_match.group(2))
        if total:
            pct = used / total * 100
            result["swap"] = f"{used} / {total} МБ ({pct:.0f}%)"
        else:
            result["swap"] = "нет"

    disk_match = re.search(r"(\S+)\s+(\S+)\s+(\S+)\s+(\d+)%\s+/", raw)
    if disk_match:
        size, used, avail, pct = disk_match.groups()
        result["disk"] = f"{used} / {size} ({pct}%), свободно {avail}"

    if any(value == "н/д" for value in result.values()):
        raise ValueError("Incomplete server metrics")
    return result


async def get_ovh_stats() -> dict:
    try:
        raw = await _run_local(COMBINED_CMD)
        return _parse_stats(raw)
    except Exception as error:
        logger.warning("Server monitoring unavailable: %s", error)
        return {"cpu": "ошибка", "ram": "ошибка", "swap": "ошибка", "disk": "ошибка"}


# Compatibility for bot handlers predating the move to OVH.
get_oracle_stats = get_ovh_stats


async def get_ihor_stats() -> dict:
    try:
        raw = await _run_remote(COMBINED_CMD)
        return _parse_stats(raw)
    except Exception as error:
        logger.warning("Server monitoring unavailable: %s", error)
        return {"cpu": "ошибка", "ram": "ошибка", "swap": "ошибка", "disk": "ошибка"}


def _parse_network_counters(raw: str) -> tuple[int, int]:
    values = [int(value) for value in raw.split() if value.isdigit()]
    if len(values) < 2:
        raise ValueError("network counters are unavailable")
    return values[0], values[1]


async def _network_counters(remote: bool) -> tuple[int, int]:
    raw = await (_run_remote(NETWORK_CMD) if remote else _run_local(NETWORK_CMD))
    return _parse_network_counters(raw)


async def get_network_stats() -> dict:
    """Current and boot-total traffic for OVH and Ihor public interfaces."""
    try:
        first_ovh, first_ihor = await asyncio.gather(
            _network_counters(False),
            _network_counters(True),
        )
        started = asyncio.get_running_loop().time()
        await asyncio.sleep(1)
        second_ovh, second_ihor = await asyncio.gather(
            _network_counters(False),
            _network_counters(True),
        )
        elapsed = max(asyncio.get_running_loop().time() - started, 0.001)

        def node(first: tuple[int, int], second: tuple[int, int]) -> dict:
            return {
                "rx_total": second[0],
                "tx_total": second[1],
                "rx_bps": max(0, second[0] - first[0]) * 8 / elapsed,
                "tx_bps": max(0, second[1] - first[1]) * 8 / elapsed,
            }

        ovh = node(first_ovh, second_ovh)
        ihor = node(first_ihor, second_ihor)
        return {
            "ovh": ovh,
            "oracle": ovh,  # Legacy handler key; excluded from totals.
            "ihor": ihor,
            "total": {
                "rx_total": ovh["rx_total"] + ihor["rx_total"],
                "tx_total": ovh["tx_total"] + ihor["tx_total"],
                "rx_bps": ovh["rx_bps"] + ihor["rx_bps"],
                "tx_bps": ovh["tx_bps"] + ihor["tx_bps"],
            },
        }
    except Exception as error:
        logger.warning("Network monitoring unavailable: %s", error)
        empty = {"rx_total": 0, "tx_total": 0, "rx_bps": 0, "tx_bps": 0}
        return {"oracle": empty.copy(), "ovh": empty.copy(), "ihor": empty.copy(), "total": empty.copy(), "error": True}


async def get_email_usage():
    """Read aggregate email attempt counters from the account API."""
    if not config.TOPVPN_EMAIL_STATS_URL or not config.TOPVPN_EMAIL_STATS_TOKEN:
        return None
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                config.TOPVPN_EMAIL_STATS_URL,
                headers={"Authorization": f"Bearer {config.TOPVPN_EMAIL_STATS_TOKEN}"},
            ) as response:
                response.raise_for_status()
                return await response.json()
    except Exception as error:
        logger.warning("Email usage stats unavailable: %s", type(error).__name__)
        return None
