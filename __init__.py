"""Andreed: bounded Android device-care tools for Hermes Agent.

The plugin exposes fixed ADB operations. Inspection runs directly. Every
mutation requires a human response from the Hermes approval system.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from .diagnostics import SHARED_STORAGE, SYMPTOMS, diagnose, scan_options


PLUGIN_NAME = "andreed"
DEFAULT_TIMEOUT_S = 20
OUTPUT_LIMIT = 200_000
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_MUTATIONS = {"andreed_force_stop", "andreed_set_background_data", "andreed_trim_caches"}
_CallID = tuple[str, str, str]
_APPROVAL_ARG = "_andreed_approval"
_APPROVAL_LOCK = Lock()
_APPROVAL_TTL = 1800
_MAX_PENDING_APPROVALS = 128


class AndreedError(RuntimeError):
    """A safe, user-facing Andreed failure."""


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    details: dict[str, str]


@dataclass(frozen=True)
class AppAction:
    device: Device
    user_id: int
    package: str
    uid: int
    restricted: bool | None = None


@dataclass(frozen=True)
class CacheAction:
    device: Device
    requested_bytes: int
    target_free: int


@dataclass
class PendingApproval:
    tool_name: str
    args: dict
    rule_key: str
    execution_token: str
    action: AppAction | CacheAction
    message: str
    expires_at: float
    confirmed: bool = False


_PENDING_APPROVALS: dict[_CallID, PendingApproval] = {}


def _result(success: bool, **fields: Any) -> str:
    payload = {"success": success}
    payload.update({key: value for key, value in fields.items() if value is not None})
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _run(argv: list[str], timeout: int = DEFAULT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    """Run an argv-only child process with bounded output and no shell."""
    completed = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        shell=False,
    )
    if len(completed.stdout or "") > OUTPUT_LIMIT or len(completed.stderr or "") > OUTPUT_LIMIT:
        raise AndreedError("ADB returned too much output; refusing to process it.")
    return completed


def _adb() -> str:
    path = shutil.which("adb")
    if not path:
        raise AndreedError(
            "adb was not found on PATH. Install Android platform-tools, then run andreed_doctor."
        )
    return path


def _parse_devices(output: str) -> list[Device]:
    devices: list[Device] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices attached") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        details: dict[str, str] = {}
        for item in parts[2:]:
            if ":" in item:
                key, value = item.split(":", 1)
                details[key] = value
        devices.append(Device(serial=serial, state=state, details=details))
    return devices


def _devices() -> list[Device]:
    completed = _run([_adb(), "devices", "-l"])
    if completed.returncode != 0:
        raise AndreedError((completed.stderr or completed.stdout or "adb devices failed").strip())
    return _parse_devices(completed.stdout)


def _select_device(serial: str | None = None) -> Device:
    if serial:
        serial = str(serial).strip()
        if not SERIAL_RE.fullmatch(serial):
            raise AndreedError("Invalid Android device serial.")
    devices = _devices()
    if serial:
        matches = [device for device in devices if device.serial == serial]
        if not matches:
            raise AndreedError(f"Android device {serial!r} was not returned by adb.")
        device = matches[0]
        if device.state != "device":
            raise AndreedError(f"Android device {serial!r} is {device.state!r}, not authorized and ready.")
        return device

    ready = [device for device in devices if device.state == "device"]
    if not ready:
        states = {device.serial: device.state for device in devices}
        raise AndreedError(f"No authorized Android device is ready. adb states: {states or 'none'}")
    if len(ready) > 1:
        raise AndreedError(
            "More than one Android device is ready. Pass serial explicitly: "
            + ", ".join(device.serial for device in ready)
        )
    return ready[0]


def _shell(
    device: Device, *args: str, timeout: int = DEFAULT_TIMEOUT_S, pin_transport: bool = False
) -> str:
    target = ["-s", device.serial]
    if pin_transport:
        target = ["-t", _transport_id(device)]
    completed = _run([_adb(), *target, "shell", *args], timeout=timeout)
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "ADB shell command failed").strip()
        raise AndreedError(message)
    return completed.stdout or ""


def _current_user(device: Device, *, pin_transport: bool = False) -> int:
    output = _shell(device, "am", "get-current-user", pin_transport=pin_transport).strip()
    if not output.isascii() or not output.isdecimal():
        raise AndreedError(f"Could not determine the active Android user from: {output!r}")
    return int(output)


def _parse_packages(output: str) -> dict[str, int]:
    packages: dict[str, int] = {}
    for line in output.splitlines():
        package_match = re.search(r"package:([^\s]+)", line)
        uid_match = re.search(r"(?:uid:|uid=)(\d+)", line)
        if not package_match or not uid_match:
            continue
        package = package_match.group(1).strip()
        if PACKAGE_RE.fullmatch(package):
            packages[package] = int(uid_match.group(1))
    return packages


def _third_party_packages(device: Device, user_id: int, *, pin_transport: bool = False) -> dict[str, int]:
    output = _shell(
        device,
        "cmd",
        "package",
        "list",
        "packages",
        "-3",
        "-U",
        "--user",
        str(user_id),
        pin_transport=pin_transport,
    )
    return _parse_packages(output)


def _validated_package(value: Any) -> str:
    package = str(value or "").strip()
    if not PACKAGE_RE.fullmatch(package):
        raise AndreedError("package must be a valid Android package name such as com.example.app")
    return package


def _package_uid(device: Device, user_id: int, package: str) -> int:
    packages = _third_party_packages(device, user_id, pin_transport=True)
    if package not in packages:
        raise AndreedError(
            f"{package!r} is not an installed third-party app for Android user {user_id}. "
            "Andreed refuses to mutate system packages."
        )
    return packages[package]


def _unshared_package_uid(device: Device, user_id: int, package: str) -> int:
    uid = _package_uid(device, user_id, package)
    output = _shell(
        device, "cmd", "package", "list", "packages", "-U", "--user", str(user_id), "--uid", str(uid),
        pin_transport=True,
    )
    # Count every matching UID, including system packages and names outside Andreed's action allowlist.
    packages = set(re.findall(rf"(?m)^package:(\S+)\s+(?:uid:|uid=){uid}\s*$", output))
    if packages != {package}:
        raise AndreedError(f"Could not confirm that UID {uid} belongs only to {package}. The UID may be shared.")
    return uid


def _transport_id(device: Device) -> str:
    transport = device.details.get("transport_id", "")
    if not re.fullmatch(r"[1-9][0-9]*", transport) or not SERIAL_RE.fullmatch(device.serial):
        raise AndreedError("ADB did not report a transport ID and serial that Andreed can pin to this action.")
    return transport


def _prepare_action(tool_name: str, args: dict) -> tuple[AppAction | CacheAction, str]:
    if tool_name == "andreed_trim_caches":
        requested_mb = args.get("requested_mb", 256)
        if type(requested_mb) is not int or not 16 <= requested_mb <= 4096:
            raise AndreedError("requested_mb must be between 16 and 4096")
        device = _select_device(args.get("serial"))
        if "trim-caches" not in _shell(device, "pm", "help", pin_transport=True):
            raise AndreedError("This Android build does not advertise pm trim-caches support.")
        before = _storage(device, pin_transport=True)
        requested_bytes = requested_mb * 1024 * 1024
        target_free = int(before["free_bytes"]) + requested_bytes
        if target_free > int(before["total_bytes"]):
            raise AndreedError("The requested target exceeds total storage.")
        return CacheAction(device, requested_bytes, target_free), (
            f"Trim disposable caches device-wide toward {target_free} bytes free "
            f"({requested_mb} MiB above the current measurement). Android decides which caches to trim."
        )

    package = _validated_package(args.get("package"))
    restricted = args.get("restricted")
    if tool_name == "andreed_set_background_data" and not isinstance(restricted, bool):
        raise AndreedError("restricted must be true or false")
    device = _select_device(args.get("serial"))
    user_id = _current_user(device, pin_transport=True)
    if tool_name == "andreed_set_background_data":
        uid = _unshared_package_uid(device, user_id, package)
        verb = "Restrict" if restricted else "Restore"
        return AppAction(device, user_id, package, uid, restricted), (
            f"{verb} metered background data for {package} (UID {uid})."
        )
    uid = _package_uid(device, user_id, package)
    return AppAction(device, user_id, package, uid), (
        f"Force-stop {package}. This interrupts the app, including its background work."
    )


def _record_approval_response(
    pattern_key: str = "", choice: str = "", surface: str = "", decided_by: str | None = None,
    session_id: str = "", turn_id: str = "", tool_call_id: str = "", **kwargs: Any,
) -> None:
    del kwargs
    if surface not in {"cli", "gateway"} or decided_by not in {"", "human", "user", None}:
        return
    if not pattern_key:
        return
    rule_key = pattern_key.removeprefix("plugin_rule:")
    with _APPROVAL_LOCK:
        for call, pending in _PENDING_APPROVALS.items():
            if pending.rule_key != rule_key:
                continue
            if (session_id and session_id != call[0]) or (turn_id and turn_id != call[1]) or (
                tool_call_id and tool_call_id != call[2]
            ):
                return
            pending.confirmed = choice in {"once", "session", "always"} and pending.expires_at > monotonic()
            return


def _prepare_tool_approval(
    tool_name: str, args: dict, session_id: str = "", turn_id: str = "", tool_call_id: str = "", **kwargs: Any
) -> dict | None:
    del kwargs
    if tool_name not in _MUTATIONS:
        return None
    if not session_id or not tool_call_id:
        return {"action": "block", "message": "Andreed requires an identified Hermes session and tool call for approval."}
    try:
        args = dict(args or {})
        if _APPROVAL_ARG in args:
            raise AndreedError("Hermes supplies Andreed's approval identifier.")
        action, description = _prepare_action(tool_name, args)
    except (AndreedError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        return {"action": "block", "message": str(exc)}

    call = (session_id, turn_id, tool_call_id)
    now = monotonic()
    target = f"device {action.device.serial}"
    if isinstance(action, AppAction):
        target += f", Android user {action.user_id}"
    message = f"Andreed requests permission on {target}. {description}"
    rule_key = f"andreed:{tool_name}:{uuid4().hex}"
    pending = PendingApproval(tool_name, args, rule_key, uuid4().hex, action, message, now + _APPROVAL_TTL)
    with _APPROVAL_LOCK:
        for key in [key for key, existing in _PENDING_APPROVALS.items() if existing.expires_at <= now]:
            del _PENDING_APPROVALS[key]
        if call in _PENDING_APPROVALS or len(_PENDING_APPROVALS) >= _MAX_PENDING_APPROVALS:
            return {"action": "block", "message": "Andreed cannot start another approval for this call. Try again."}
        _PENDING_APPROVALS[call] = pending
    # Hermes accepts one directive per hook. A separate hook requests approval,
    # while this one binds the eventual handler to this pending request.
    return {"action": "modify", "args": {_APPROVAL_ARG: pending.execution_token}}


def _approval_request(
    tool_name: str, session_id: str = "", turn_id: str = "", tool_call_id: str = "", **kwargs: Any
) -> dict | None:
    del kwargs
    if tool_name not in _MUTATIONS:
        return None
    with _APPROVAL_LOCK:
        pending = _PENDING_APPROVALS.get((session_id, turn_id, tool_call_id))
    if pending is None or pending.tool_name != tool_name:
        return {"action": "block", "message": "Andreed could not prepare this phone action for approval."}
    return {"action": "approve", "rule_key": pending.rule_key, "message": pending.message}


def _discard_approval(
    tool_name: str, session_id: str = "", turn_id: str = "", tool_call_id: str = "", **kwargs: Any
) -> None:
    del kwargs
    if tool_name not in _MUTATIONS:
        return
    with _APPROVAL_LOCK:
        _PENDING_APPROVALS.pop((session_id, turn_id, tool_call_id), None)


def _confirmed_action(tool_name: str, args: dict, session_id: str | None) -> AppAction | CacheAction:
    values = dict(args or {})
    token = values.pop(_APPROVAL_ARG, None)
    pending = None
    with _APPROVAL_LOCK:
        if session_id and token:
            for call, match in _PENDING_APPROVALS.items():
                if call[0] == session_id and match.execution_token == token:
                    pending = _PENDING_APPROVALS.pop(call)
                    break
    if not pending or not pending.confirmed or pending.tool_name != tool_name or pending.args != values:
        raise AndreedError("Andreed needs a human approval for this exact tool call. No phone changes were made.")
    if pending.expires_at <= monotonic():
        raise AndreedError("The Andreed approval expired. Run a fresh scan and request approval again.")
    action = pending.action
    current = _select_device(action.device.serial)
    if _transport_id(current) != _transport_id(action.device) or (
        isinstance(action, AppAction) and _current_user(current, pin_transport=True) != action.user_id
    ):
        raise AndreedError("The Android device or active user changed during approval. Run a fresh scan.")
    return action


def _parse_df(output: str) -> dict[str, int | str]:
    rows = [line.split() for line in output.splitlines() if line.strip()]
    for columns in reversed(rows):
        if len(columns) < 6 or not columns[1].isdigit() or not columns[3].isdigit():
            continue
        return {
            "filesystem": columns[0],
            "total_bytes": int(columns[1]) * 1024,
            "used_bytes": int(columns[2]) * 1024,
            "free_bytes": int(columns[3]) * 1024,
            "use_percent": columns[4],
            "mount": columns[5],
        }
    raise AndreedError("Could not parse Android storage information from df output.")


def _storage(device: Device, *, pin_transport: bool = False) -> dict[str, int | str]:
    return _parse_df(_shell(device, "df", "-k", "/data", pin_transport=pin_transport))


def _shared_storage_sizes(device: Device, user_id: int) -> dict[str, int | None]:
    paths = {f"/storage/emulated/{user_id}/{name}": name for name in SHARED_STORAGE}
    result = _run([_adb(), "-s", device.serial, "shell", "du", "-sk", *paths], timeout=20)
    sizes = dict.fromkeys(SHARED_STORAGE)
    for line in result.stdout.splitlines():
        columns = line.split(maxsplit=1)
        if len(columns) == 2 and columns[0].isdigit() and columns[1] in paths:
            sizes[paths[columns[1]]] = int(columns[0]) * 1024
    return sizes


def _parse_restricted_uids(output: str) -> set[int]:
    match = re.search(r"(?mi)^Restrict background blacklisted UIDs:[ \t]*(none|[0-9 \t]*)$", output.strip())
    if not match:
        raise AndreedError("Android did not return a recognizable background data policy.")
    return {int(value) for value in re.findall(r"\d+", match[1])}


def _restricted_uids(device: Device, *, pin_transport: bool = False) -> set[int]:
    return _parse_restricted_uids(
        _shell(device, "cmd", "netpolicy", "list", "restrict-background-blacklist", pin_transport=pin_transport)
    )


def _parse_netstats(output: str) -> dict[int, dict[str, int | None]]:
    """Parse common Android netstats detail formats.

    AOSP commonly prints a UID/identity header followed by history buckets using
    ``rb``/``tb`` abbreviations. Some builds print ``rxBytes``/``txBytes`` on
    the UID line instead. Non-zero tagged traffic is skipped to avoid counting
    the same app traffic again under per-socket tags.
    """
    totals: dict[int, dict[str, int | None]] = defaultdict(
        lambda: {
            "rx_bytes": 0,
            "tx_bytes": 0,
            "metered_rx_bytes": 0,
            "metered_tx_bytes": 0,
        }
    )
    current_uid: int | None = None
    identity_metered = None
    current_metered = None
    current_allowed = False
    for line in output.splitlines():
        upper = line.upper()
        if "IDENT=" in upper or "NETWORKIDENTITYSET" in upper:
            current_uid = None
            metered = set(re.findall(r"\bMETERED=(YES|NO|TRUE|FALSE)\b", upper))
            identity_metered = (
                True if metered and metered <= {"YES", "TRUE"} else
                False if metered and metered <= {"NO", "FALSE"} else None
            )
        uid_match = re.search(r"\buid=(\d+)\b", line)
        if uid_match:
            current_uid = int(uid_match.group(1))
            tag_match = re.search(r"\btag=([^\s,}\]]+)", line)
            current_allowed = not tag_match or tag_match.group(1).lower() in {"0", "0x0"}
            current_metered = identity_metered
        if current_uid is None or not current_allowed:
            continue
        rx_match = re.search(r"\b(?:rxBytes|rb)=(\d+)\b", line)
        tx_match = re.search(r"\b(?:txBytes|tb)=(\d+)\b", line)
        if not rx_match or not tx_match:
            continue
        rx_bytes = int(rx_match.group(1))
        tx_bytes = int(tx_match.group(1))
        row = totals[current_uid]
        row["rx_bytes"] = (row["rx_bytes"] or 0) + rx_bytes
        row["tx_bytes"] = (row["tx_bytes"] or 0) + tx_bytes
        if current_metered is None:
            row["metered_rx_bytes"] = row["metered_tx_bytes"] = None
        elif current_metered and row["metered_rx_bytes"] is not None:
            row["metered_rx_bytes"] += rx_bytes
            row["metered_tx_bytes"] = (row["metered_tx_bytes"] or 0) + tx_bytes
    return dict(totals)


def _parse_netstats_summary(output: str) -> dict[int, dict[str, int | None]]:
    """Parse Android's compact since-boot BPF UID totals.

    Recent Android builds can emit megabytes of historical buckets for
    ``dumpsys netstats detail``. The compact map stays within Andreed's parsing
    cap on supported builds, but it cannot separate metered traffic, so those
    fields remain explicitly unknown.
    """
    totals: dict[int, dict[str, int | None]] = {}
    in_app_uid_stats = False
    for raw in output.splitlines():
        line = raw.strip()
        if line == "mAppUidStatsMap:":
            in_app_uid_stats = True
            continue
        if not in_app_uid_stats:
            continue
        if line.endswith(":") and line != "mAppUidStatsMap:":
            break
        columns = line.split()
        if len(columns) != 5 or not all(value.isdigit() for value in columns):
            continue
        uid, rx_bytes, _, tx_bytes, _ = map(int, columns)
        totals[uid] = {
            "rx_bytes": rx_bytes,
            "tx_bytes": tx_bytes,
            "metered_rx_bytes": None,
            "metered_tx_bytes": None,
        }
    return totals


def _network_usage(device: Device) -> tuple[dict[int, dict[str, int | None]], str]:
    try:
        output = _shell(device, "dumpsys", "netstats", "detail", timeout=35)
        return _parse_netstats(output), "historical_detail"
    except AndreedError as exc:
        if "too much output" not in str(exc):
            raise
    output = _shell(device, "dumpsys", "netstats", timeout=35)
    return _parse_netstats_summary(output), "since_boot_summary"


def _is_running(device: Device, package: str) -> bool | None:
    completed = _run([_adb(), "-s", device.serial, "shell", "pidof", package])
    if completed.returncode == 0:
        return bool((completed.stdout or "").strip())
    if completed.returncode == 1 and not (completed.stdout or completed.stderr):
        return False
    return None


def andreed_doctor(args: dict, **kwargs: Any) -> str:
    del kwargs
    try:
        adb_path = _adb()
        version = _run([adb_path, "version"])
        devices = _devices()
        payload: dict[str, Any] = {
            "adb_path": adb_path,
            "adb_version": (version.stdout or version.stderr).strip().splitlines()[:2],
            "devices": [asdict(device) for device in devices],
        }
        serial = str((args or {}).get("serial") or "").strip() or None
        if serial or len([item for item in devices if item.state == "device"]) == 1:
            device = _select_device(serial)
            payload["selected_device"] = asdict(device)
            payload["android_sdk"] = _shell(device, "getprop", "ro.build.version.sdk").strip()
            payload["android_release"] = _shell(device, "getprop", "ro.build.version.release").strip()
            help_text = _shell(device, "pm", "help")
            payload["supports_trim_caches"] = "trim-caches" in help_text
        return _result(True, **payload)
    except (AndreedError, subprocess.TimeoutExpired, OSError) as exc:
        return _result(False, error=str(exc))


def andreed_scan(args: dict, **kwargs: Any) -> str:
    del kwargs
    try:
        args = args or {}
        device = _select_device(args.get("serial"))
        user_id = _current_user(device)
        symptoms, recent_hours, billing_start, plan_limit = scan_options(args)
        limit = max(1, min(int(args.get("limit") or 15), 50))
        errors = {}

        def collect(section, collector, fallback=None):
            try:
                return collector()
            except (AndreedError, subprocess.TimeoutExpired, OSError, ValueError):
                errors[section] = "Android did not return usable data for this check."
                return fallback

        def read(section, *command):
            return collect(section, lambda: _shell(device, *command), "")

        storage = collect("storage", lambda: _storage(device))
        packages = collect("third_party_packages", lambda: _third_party_packages(device, user_id))
        by_uid: dict[int, list[str]] = defaultdict(list)
        for package, uid in (packages or {}).items():
            by_uid[uid].append(package)
        restricted = collect("network_policy", lambda: _restricted_uids(device))
        if symptoms and "mobile_data" not in symptoms:
            usage, usage_scope = {}, "not_requested"
        else:
            usage, usage_scope = collect("network_usage", lambda: _network_usage(device), ({}, "unavailable"))
        relevant_usage = {uid: traffic for uid, traffic in usage.items() if uid in by_uid}
        usage_available = bool(relevant_usage)
        rows = []
        for uid, package_names in by_uid.items():
            traffic = relevant_usage.get(uid)
            rx_bytes = None if traffic is None else traffic["rx_bytes"]
            tx_bytes = None if traffic is None else traffic["tx_bytes"]
            total = None if rx_bytes is None or tx_bytes is None else rx_bytes + tx_bytes
            metered_rx = None if traffic is None else traffic["metered_rx_bytes"]
            metered_tx = None if traffic is None else traffic["metered_tx_bytes"]
            metered_total = (
                None if metered_rx is None or metered_tx is None else metered_rx + metered_tx
            )
            rows.append(
                {
                    "uid": uid,
                    "packages": sorted(package_names),
                    "rx_bytes": rx_bytes,
                    "tx_bytes": tx_bytes,
                    "total_bytes": total,
                    "metered_rx_bytes": metered_rx,
                    "metered_tx_bytes": metered_tx,
                    "metered_total_bytes": metered_total,
                    "metered_background_data_restricted": uid in restricted if restricted is not None else None,
                }
            )
        if usage_available:
            rows.sort(key=lambda row: int(row["total_bytes"] or 0), reverse=True)
        else:
            rows.sort(key=lambda row: row["packages"])
        selected = rows[:limit]
        for row in selected:
            states = []
            for package in row["packages"]:
                state = collect("process_state", lambda: _is_running(device, package))
                states.append(state)
                if state:
                    break
            row["main_process_running"] = True if any(states) else None if None in states else False
        diagnosis = None
        if symptoms:
            diagnosis = diagnose(
                symptoms, user_id, storage, packages, recent_hours, billing_start, plan_limit, read,
                lambda: collect("shared_storage", lambda: _shared_storage_sizes(device, user_id)),
            )
        usage_notes = {
            "historical_detail": "Approximate Android historical counters. Availability varies by Android build.",
            "since_boot_summary": "Approximate Android since-boot totals. The metered split is unavailable.",
            "unavailable": "Android network history was unavailable.",
            "not_requested": "The scan skipped historical network totals for the selected symptoms.",
        }
        return _result(
            True,
            device=asdict(device),
            android_user=user_id,
            storage=storage,
            third_party_app_count=len(packages) if packages is not None else None,
            unavailable_checks=errors or None,
            diagnosis=diagnosis,
            data_usage_available=usage_available,
            data_usage_scope=usage_scope,
            metered_data_usage_available=any(
                traffic["metered_rx_bytes"] is not None for traffic in relevant_usage.values()
            ),
            top_data_apps=selected,
            data_usage_note=usage_notes[usage_scope],
        )
    except (AndreedError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        return _result(False, error=str(exc))


def andreed_force_stop(args: dict, *, session_id: str | None = None, **kwargs: Any) -> str:
    del kwargs
    try:
        action = _confirmed_action("andreed_force_stop", args, session_id)
        assert isinstance(action, AppAction)
        device, user_id, package = action.device, action.user_id, action.package
        if _package_uid(device, user_id, package) != action.uid:
            raise AndreedError("The installed package changed during approval. Run a fresh scan.")
        _shell(device, "am", "force-stop", "--user", str(user_id), package, pin_transport=True)
        return _result(
            True,
            device=device.serial,
            package=package,
            uid=action.uid,
            note="Force-stop is temporary; Android or the user may start the app again later.",
        )
    except (AndreedError, subprocess.TimeoutExpired, OSError) as exc:
        return _result(False, error=str(exc))


def andreed_set_background_data(args: dict, *, session_id: str | None = None, **kwargs: Any) -> str:
    del kwargs
    try:
        action = _confirmed_action("andreed_set_background_data", args, session_id)
        assert isinstance(action, AppAction)
        device, user_id, package = action.device, action.user_id, action.package
        uid, restricted = action.uid, action.restricted
        if _unshared_package_uid(device, user_id, package) != uid:
            raise AndreedError("The installed package changed during approval. Run a fresh scan.")
        operation = "add" if restricted else "remove"
        _shell(device, "cmd", "netpolicy", operation, "restrict-background-blacklist", str(uid), pin_transport=True)
        verified = uid in _restricted_uids(device, pin_transport=True)
        if verified != restricted:
            raise AndreedError("Android did not report the requested background-data policy after the change.")
        return _result(
            True,
            device=device.serial,
            package=package,
            uid=uid,
            metered_background_data_restricted=verified,
        )
    except (AndreedError, subprocess.TimeoutExpired, OSError) as exc:
        return _result(False, error=str(exc))


def andreed_trim_caches(args: dict, *, session_id: str | None = None, **kwargs: Any) -> str:
    del kwargs
    try:
        action = _confirmed_action("andreed_trim_caches", args, session_id)
        assert isinstance(action, CacheAction)
        device, requested_bytes, target_free = action.device, action.requested_bytes, action.target_free
        before = _storage(device, pin_transport=True)
        current_free = int(before["free_bytes"])
        if target_free > int(before["total_bytes"]) or target_free - current_free > requested_bytes:
            raise AndreedError("Free storage fell during approval. Run a fresh scan and approve the updated target.")
        if current_free >= target_free:
            return _result(
                True, device=device.serial, requested_bytes=requested_bytes, target_free_bytes=target_free,
                recovered_bytes=0, storage_before=before, storage_after=before,
                note="Android already had the approved amount of free space.",
            )
        _shell(device, "pm", "trim-caches", str(target_free), timeout=60, pin_transport=True)
        after = _storage(device, pin_transport=True)
        recovered = max(0, int(after["free_bytes"]) - int(before["free_bytes"]))
        return _result(
            True,
            device=device.serial,
            requested_bytes=requested_bytes,
            target_free_bytes=target_free,
            recovered_bytes=recovered,
            storage_before=before,
            storage_after=after,
            note=(
                "Android decides which disposable caches, if any, can be trimmed. This is a "
                "device-wide request and may trim caches belonging to other apps, users or system packages."
            ),
        )
    except (AndreedError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        return _result(False, error=str(exc))


DOCTOR_SCHEMA = {
    "name": "andreed_doctor",
    "description": "Check whether adb and an authorized Android device are ready for Andreed.",
    "parameters": {
        "type": "object",
        "properties": {"serial": {"type": "string", "description": "Optional adb device serial."}},
    },
}

SCAN_SCHEMA = {
    "name": "andreed_scan",
    "description": (
        "Read Android storage, third-party packages, approximate per-UID network usage and "
        "metered background-data restrictions and whether selected apps are running. Supply symptoms "
        "to assess reported overheating, freezing, slowness, RAM, storage or mobile data. This is read-only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "serial": {"type": "string", "description": "Optional adb device serial."},
            "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
            "symptoms": {"type": "array", "items": {"type": "string", "enum": list(SYMPTOMS)}, "maxItems": 6},
            "recent_hours": {
                "type": "integer", "default": 24, "minimum": 1, "maximum": 168,
                "description": "Lookback for Android app freeze events and recorded cellular traffic.",
            },
            "billing_cycle_start": {
                "type": "string", "description": "Optional current billing cycle start in YYYY-MM-DD (UTC).",
            },
            "mobile_plan_limit_mb": {
                "type": "integer", "minimum": 1, "maximum": 10_000_000,
                "description": "Optional known allowance in decimal MB. Requires a billing cycle start.",
            },
        },
    },
}

FORCE_STOP_SCHEMA = {
    "name": "andreed_force_stop",
    "description": (
        "Force-stop one installed third-party Android app after user approval. "
        "The effect is temporary and system packages are refused."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "package": {"type": "string", "description": "Exact Android package name."},
            "serial": {"type": "string", "description": "Optional adb device serial."},
        },
        "required": ["package"],
    },
}

BACKGROUND_DATA_SCHEMA = {
    "name": "andreed_set_background_data",
    "description": (
        "Restrict or restore background network access on metered networks for one third-party Android app UID "
        "after user approval. Shared UIDs are refused."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "package": {"type": "string", "description": "Exact Android package name."},
            "restricted": {"type": "boolean", "description": "true to restrict, false to restore."},
            "serial": {"type": "string", "description": "Optional adb device serial."},
        },
        "required": ["package", "restricted"],
    },
}

TRIM_CACHES_SCHEMA = {
    "name": "andreed_trim_caches",
    "description": (
        "Ask Android to trim disposable app caches device-wide until a target amount of additional free "
        "space is available. Requires user approval and never clears app user data."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "requested_mb": {
                "type": "integer",
                "default": 256,
                "minimum": 16,
                "maximum": 4096,
                "description": "Additional free-space target in MiB.",
            },
            "serial": {"type": "string", "description": "Optional adb device serial."},
        },
    },
}


def _available() -> bool:
    return shutil.which("adb") is not None


def register(ctx: Any) -> None:
    ctx.register_tool(name="andreed_doctor", toolset=PLUGIN_NAME, schema=DOCTOR_SCHEMA, handler=andreed_doctor, emoji="🩺")
    ctx.register_tool(name="andreed_scan", toolset=PLUGIN_NAME, schema=SCAN_SCHEMA, handler=andreed_scan, check_fn=_available, emoji="📊")
    ctx.register_tool(name="andreed_force_stop", toolset=PLUGIN_NAME, schema=FORCE_STOP_SCHEMA, handler=andreed_force_stop, check_fn=_available, emoji="⏹️")
    ctx.register_tool(name="andreed_set_background_data", toolset=PLUGIN_NAME, schema=BACKGROUND_DATA_SCHEMA, handler=andreed_set_background_data, check_fn=_available, emoji="📵")
    ctx.register_tool(name="andreed_trim_caches", toolset=PLUGIN_NAME, schema=TRIM_CACHES_SCHEMA, handler=andreed_trim_caches, check_fn=_available, emoji="🧹")
    ctx.register_hook("pre_tool_call", _prepare_tool_approval)
    ctx.register_hook("pre_tool_call", _approval_request)
    ctx.register_hook("post_approval_response", _record_approval_response)
    ctx.register_hook("post_tool_call", _discard_approval)
    skill_path = Path(__file__).parent / "skills" / "andreed" / "SKILL.md"
    try:
        ctx.register_skill(
            "andreed",
            skill_path,
            description=(
                "Diagnose an authorized Android phone's overheating, freezes, slowness, RAM, storage and cellular data. "
                "Ask for explicit approval before restricting background data, force-stopping apps or trimming caches."
            ),
        )
    except TypeError:
        ctx.register_skill("andreed", skill_path)
