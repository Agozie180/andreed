"""Read-only Android measurements for the symptoms reported to Andreed."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from datetime import date, datetime, time as midnight, timezone


SYMPTOMS = ("overheating", "freezing", "slow", "ram", "storage", "mobile_data")
MIB = 1024 * 1024
SHARED_STORAGE = ("DCIM", "Pictures", "Movies", "Music", "Download", "Documents", "Android/media")


def scan_options(args):
    symptoms = args.get("symptoms", [])
    if not isinstance(symptoms, list) or len(symptoms) > len(SYMPTOMS) or any(symptom not in SYMPTOMS for symptom in symptoms):
        raise ValueError("symptoms must be a list of supported symptom names.")
    recent_hours = args.get("recent_hours", 24)
    if type(recent_hours) is not int or not 1 <= recent_hours <= 168:
        raise ValueError("recent_hours must be an integer from 1 to 168.")
    billing_date = args.get("billing_cycle_start")
    limit = args.get("mobile_plan_limit_mb")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 10_000_000):
        raise ValueError("mobile_plan_limit_mb must be a positive integer in decimal MB.")
    start = None
    if limit is not None or billing_date is not None:
        if "mobile_data" not in symptoms or not isinstance(billing_date, str):
            raise ValueError("A mobile plan estimate requires mobile_data and billing_cycle_start (YYYY-MM-DD, UTC).")
        day = date.fromisoformat(billing_date)
        if day.isoformat() != billing_date:
            raise ValueError("Use YYYY-MM-DD for billing_cycle_start.")
        start = int(datetime.combine(day, midnight.min, tzinfo=timezone.utc).timestamp())
        if not 0 < time.time() - start <= 35 * 86400:
            raise ValueError("billing_cycle_start must be within the last 35 days and precede this scan.")
    return list(dict.fromkeys(symptoms)), recent_hours, start, limit


def _thermal(output):
    status = re.search(r"(?im)^\s*Thermal Status:\s*([0-6])\s*$", output)
    sensors = {}
    for celsius, kind, name, level in re.findall(
        r"Temperature\{mValue=(-?\d+(?:\.\d+)?), mType=(\d+), mName=([^,}]+), mStatus=([0-6])\}", output
    ):
        # Android lists the HAL readings after the cached readings.
        if int(kind) <= 3:
            sensors[kind, name] = {
                "type": ("cpu", "gpu", "battery", "skin")[int(kind)],
                "sensor": name[:80], "celsius": float(celsius), "status": int(level),
            }
    if status is None and not sensors:
        return None
    return {
        "status": int(status[1]) if status else None,
        "sensors": sorted(sensors.values(), key=lambda item: item["status"], reverse=True)[:12],
    }


def _battery(output):
    temperature = re.search(r"(?im)^\s*temperature:\s*(-?\d+)\s*$", output)
    powered = re.findall(r"(?im)^\s*(?:AC|USB|Wireless|Dock) powered:\s*(true|false)\s*$", output)
    if temperature is None and not powered:
        return None
    celsius = float(temperature[1]) / 10 if temperature else None
    return {
        "celsius": celsius if celsius is not None and -40 <= celsius <= 100 else None,
        "external_power": "true" in [value.lower() for value in powered] if powered else None,
    }


def _cpu(output):
    total = re.search(r"(?m)^\s*([\d.]+)% TOTAL:", output)
    if total is None:
        return None
    processes = [
        {"process": name, "cpu_percent": float(percent)}
        for percent, name in re.findall(r"(?m)^\s*\+?([\d.]+)% \d+/([\w.:-]+):", output)
    ]
    period = re.search(r"(?m)^\s*CPU usage from (\d+)ms to (\d+)ms ago", output)
    return {
        "total_percent": float(total[1]),
        "sample_start_age_ms": int(period[1]) if period else None,
        "sample_end_age_ms": int(period[2]) if period else None,
        "top_processes": sorted(processes, key=lambda row: row["cpu_percent"], reverse=True)[:5],
    }


def _memory(output):
    fields = {name: int(kib) * 1024 for name, kib in re.findall(
        r"(?m)^(MemTotal|MemAvailable|SwapTotal|SwapFree):\s*(\d+) kB\s*$", output
    )}
    if not fields.get("MemTotal") or "MemAvailable" not in fields:
        return None
    return {
        "total_bytes": fields["MemTotal"],
        "available_bytes": fields["MemAvailable"],
        "available_percent": round(100 * fields["MemAvailable"] / fields["MemTotal"], 1),
        "swap_total_bytes": fields.get("SwapTotal"),
        "swap_free_bytes": fields.get("SwapFree"),
    }


def _pressure(output):
    rows = {kind: float(percent) for kind, percent in re.findall(
        r"(?m)^(some|full) avg10=([\d.]+) ", output
    )}
    return rows or None


def _process_memory(output):
    if "Total PSS by process:" not in output:
        return None
    rows = re.findall(r"(?m)^\s*([\d,]+)K:\s+([\w.:-]+)\s+\(pid \d+", output.split(
        "Total PSS by process:", 1
    )[1].split("Total PSS by", 1)[0])
    return [
        {"process": process, "pss_bytes": int(kib.replace(",", "")) * 1024}
        for kib, process in rows[:5]
    ] or None


def _app_storage(output, packages):
    if not output or packages is None:
        return None
    try:
        cached = json.loads(output)
    except ValueError:
        return None
    if not isinstance(cached, dict):
        return None
    stamp = cached.get("queryTime")
    if type(stamp) is not int or not 0 <= time.time() - stamp / 1000 <= 7 * 86400:
        return None
    fields = [cached.get(key) for key in ("packageNames", "appSizes", "appDataSizes", "cacheSizes")]
    if not all(isinstance(values, list) for values in fields) or len({len(values) for values in fields}) != 1:
        return None
    rows = []
    for package, code, data, cache in zip(*fields):
        if not isinstance(package, str) or package not in packages:
            continue
        if any(type(size) is not int or size < 0 for size in (code, data, cache)):
            continue
        # Android's data size can already include cache; report the breakdown without adding cache twice.
        rows.append({"package": package, "code_bytes": code, "data_bytes": data, "cache_bytes": cache})
    return {
        "android_user": 0, "measured_at_unix": stamp // 1000,
        "top_apps": sorted(rows, key=lambda row: row["code_bytes"] + row["data_bytes"], reverse=True)[:5],
    }


def _events(output, user_id, since):
    events = []
    for stamp, kind, fields in re.findall(
        r"(?m)^\s*(\d+(?:\.\d+)?)\s+[^\n]*?\b(am_anr|am_low_memory)\s*:\s*(.+)$", output
    ):
        if float(stamp) < since:
            continue
        if kind == "am_low_memory":
            events.append({"timestamp": float(stamp), "event": "low_memory"})
            continue
        app = re.match(r"\[(\d+),\s*\d+,\s*([\w.:-]+),", fields)
        if app and int(app[1]) == user_id:
            reason = "Input dispatch timeout" if "Input dispatching timed out" in fields else "App not responding"
            events.append({"timestamp": float(stamp), "event": "anr", "package": app[2], "reason": reason})
    if not events and (not output.strip() or output.lstrip().startswith("---------")):
        return []
    return sorted(events, key=lambda event: event["timestamp"], reverse=True)[:15] if events else None


def _mobile_checkin(output, expected_section, since, now):
    """Read AOSP checkin v1 cellular, untagged buckets wholly inside the requested window."""
    lines = output.splitlines()
    header = re.fullmatch(r"v1,(\d+),(\d+)", lines[0].strip()) if lines else None
    if not header or expected_section not in {line.strip() for line in lines}:
        return None
    if abs(int(header[2]) - now) > 300 or int(header[1]) > since + 300:
        return None
    buckets = defaultdict(int)
    users = defaultdict(lambda: {"bytes": 0, "background_bytes": 0})
    section = ""
    uid = None
    parsed = False
    for raw in lines[1:]:
        line = raw.strip()
        if line in {"xt", "uid", "tag"}:
            section, uid = line, None
            continue
        if section != expected_section:
            continue
        columns = line.split(",")
        if columns[0] == "c":
            uid, duration = None, 0
            if len(columns) == 5 and columns[1] == "cell" and columns[4] == "0":
                if re.fullmatch(r"-?\d+", columns[2]):
                    uid, state = int(columns[2]), columns[3]
        elif uid is not None and columns[0] == "d" and len(columns) == 2 and columns[1].isdigit():
            duration = int(columns[1])
        elif uid is not None and duration > 0 and columns[0] == "b" and len(columns) == 7:
            if not all(columns[index].isdigit() for index in (1, 2, 4)):
                continue
            start, rx, tx = (int(columns[index]) for index in (1, 2, 4))
            if not since <= start or start + duration > now:
                continue
            parsed = True
            buckets[start, duration] += rx + tx
            users[uid]["bytes"] += rx + tx
            if state == "def":
                users[uid]["background_bytes"] += rx + tx
    return (buckets, users) if parsed else None


def _mobile(read, packages, recent_hours, billing_start, plan_limit):
    now = int(time.time())
    since = now - recent_hours * 3600
    # The device-wide dump stays small even when the UID histories are large.
    total = _mobile_checkin(
        read("mobile_total", "dumpsys", "netstats", "--checkin", f"--duration={recent_hours * 3600000}"),
        "xt", since, now,
    )
    apps = _mobile_checkin(
        read("mobile_apps", "dumpsys", "netstats", "--checkin", "--uid", f"--duration={recent_hours * 3600000}"),
        "uid", since, now,
    )
    data = {
        "window_start_unix": since, "window_end_unix": now,
        "scope": "Recorded complete buckets for metered cellular traffic across subscriptions. Android may lag.",
        "recorded_bytes": sum(total[0].values()) if total else None,
        "peak_bucket": None,
        "top_apps": None,
    }
    if total:
        (start, duration), peak = max(total[0].items(), key=lambda item: item[1])
        data["peak_bucket"] = {"start_unix": start, "duration_seconds": duration, "bytes": peak}
    if apps and packages is not None:
        by_uid = defaultdict(list)
        for package, uid in packages.items():
            by_uid[uid].append(package)
        data["top_apps"] = [
            {"uid": uid, "packages": sorted(by_uid[uid]), **traffic}
            for uid, traffic in sorted(apps[1].items(), key=lambda item: item[1]["bytes"], reverse=True)
            if uid in by_uid and traffic["bytes"] > 0
        ][:5]
    if billing_start is not None:
        billing = _mobile_checkin(
            read("billing_usage", "dumpsys", "netstats", "--checkin", f"--duration={(now - billing_start) * 1000}"),
            "xt", billing_start, now,
        )
        recorded = sum(billing[0].values()) if billing else None
        limit = plan_limit * 1_000_000 if plan_limit is not None else None
        data["billing_estimate"] = {
            "cycle_start_unix": billing_start, "recorded_bytes": recorded, "provided_allowance_bytes": limit,
            "allowance_reached_in_recorded_data": recorded >= limit if recorded is not None and limit else None,
            "scope": "Partial Android estimate across SIMs. Consult the carrier for confirmed usage and remaining allowance.",
        }
    return data


def diagnose(symptoms, user_id, storage, packages, recent_hours, billing_start, plan_limit, read, shared_sizes):
    requested = set(symptoms)
    evidence = {}
    if requested & {"overheating", "slow", "freezing"}:
        evidence["thermal"] = _thermal(read("thermal", "dumpsys", "thermalservice"))
    if "overheating" in requested:
        evidence["battery"] = _battery(read("battery", "dumpsys", "battery"))
    if requested & {"overheating", "slow", "freezing"}:
        evidence["cpu"] = _cpu(read("cpu", "dumpsys", "cpuinfo"))
    if requested & {"slow", "freezing", "ram"}:
        evidence["memory"] = _memory(read("memory", "cat", "/proc/meminfo"))
        evidence["memory_pressure"] = _pressure(read("memory_pressure", "cat", "/proc/pressure/memory"))
        evidence["top_process_memory"] = _process_memory(read("process_memory", "dumpsys", "meminfo"))
        evidence["recent_events"] = _events(
            read("events", "logcat", "-b", "events", "-d", "-t", "500", "-v", "epoch", "-s", "am_anr:I", "am_low_memory:I"),
            user_id, time.time() - recent_hours * 3600,
        )
    if requested & {"slow", "freezing"}:
        evidence["io_pressure"] = _pressure(read("io_pressure", "cat", "/proc/pressure/io"))
    if requested & {"storage", "slow", "freezing"}:
        evidence["storage"] = storage
    if "storage" in requested:
        evidence["shared_storage_categories"] = shared_sizes()
        # AOSP caches app sizes for user 0. Read the snapshot when permitted.
        # dumpsys diskstats can create a latency-test file on the phone.
        evidence["cached_app_storage"] = _app_storage(
            read("cached_app_storage", "cat", "/data/system/diskstats_cache.json"), packages
        ) if user_id == 0 else None
    if "mobile_data" in requested:
        evidence["mobile_data"] = _mobile(read, packages, recent_hours, billing_start, plan_limit)

    findings = [{
        "symptom": symptom, "assessment": "inconclusive", "clues": [],
    } for symptom in symptoms]
    thermal = evidence.get("thermal") or {}
    battery = evidence.get("battery") or {}
    cpu = evidence.get("cpu") or {}
    memory = evidence.get("memory") or {}
    memory_pressure = evidence.get("memory_pressure") or {}
    io_pressure = evidence.get("io_pressure") or {}
    events = evidence.get("recent_events") or []
    mobile = evidence.get("mobile_data") or {}
    for finding in findings:
        symptom = finding["symptom"]
        clues = finding["clues"]
        if symptom in {"overheating", "slow", "freezing"}:
            if (thermal.get("status") or 0) >= 2 or any(sensor["status"] >= 2 for sensor in thermal.get("sensors", [])):
                clues.append("Android reports moderate or greater thermal stress. Heat can throttle performance.")
            if (cpu.get("sample_end_age_ms") is not None and cpu["sample_end_age_ms"] <= 120_000
                    and cpu.get("total_percent", 0) >= 85):
                clues.append("A recent Android CPU sample shows high device-wide CPU use. Review the listed processes.")
        if symptom == "overheating" and (battery.get("celsius") or 0) >= 45:
            clues.append("Battery temperature reached 45 °C or more. Check the external-power reading and charging conditions.")
        if symptom in {"ram", "slow", "freezing"}:
            if memory_pressure.get("full", 0) >= 1 or memory_pressure.get("some", 0) >= 5:
                clues.append("Kernel memory pressure shows tasks stalled during the last 10 seconds.")
            elif memory.get("available_percent", 100) <= 10:
                clues.append("At most 10% of RAM was available in this snapshot. Check whether pressure persists during the symptom.")
            if any(event["event"] == "low_memory" for event in events):
                clues.append("Android logged a low-memory event in the requested time window.")
        if symptom in {"slow", "freezing"} and io_pressure.get("full", 0) >= 1:
            clues.append("Kernel I/O pressure shows tasks recently stalled waiting for I/O.")
        if symptom == "freezing" and any(event["event"] == "anr" for event in events):
            clues.append("Android logged an app-not-responding event for this user. Match its app and time to the reported freeze.")
        if symptom in {"storage", "slow", "freezing"} and storage and storage["total_bytes"]:
            free = storage["free_bytes"]
            remaining = free / storage["total_bytes"]
            if remaining <= 0.10 or (remaining <= 0.20 and free <= MIB * 1024):
                clues.append("Internal storage is low. Review measured shared-storage categories when available.")
                if symptom == "storage":
                    shares = evidence.get("shared_storage_categories") or {}
                    largest = max((name for name in shares if shares[name] is not None), key=shares.get, default=None)
                    if largest and shares[largest] >= storage["used_bytes"] * 0.15:
                        clues.append(f"{largest} takes up substantial space among the measured shared folders.")
        if symptom == "mobile_data":
            if (mobile.get("billing_estimate") or {}).get("allowance_reached_in_recorded_data"):
                clues.append("Recorded cellular usage reached the supplied allowance. Check your carrier for the authoritative value.")
            if mobile.get("top_apps"):
                leading = mobile["top_apps"][0]
                names = ", ".join(leading["packages"])
                clues.append(f"{names} used the most recorded cellular data among the identified third-party app UIDs.")
                if leading["background_bytes"] > leading["bytes"] / 2:
                    clues.append("Android attributed most of that UID's recorded cellular traffic to its background bucket.")
        if clues:
            finding["assessment"] = "contributors_found"
        else:
            clues.append("The available measurements do not establish a cause. Rescan while the symptom is happening or close to its onset.")
    return {"findings": findings, "evidence": evidence}
