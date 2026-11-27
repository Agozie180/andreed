---
name: andreed
description: Diagnose overheating, freezing, slowness, low RAM, full storage or excessive cellular usage on an authorized Android phone.
---

# Andreed Skill

Andreed gives Hermes deterministic Android device-care tools. It can inspect an
authorized phone, identify high-data third-party apps, restrict their metered background
network access, force-stop them, and ask Android to trim disposable caches. It
does not expose a raw ADB shell, mutate system packages, clear app user data, or
silently delete personal files.

## When to Use

Use Andreed when the user describes an Android phone that gets hot, hangs,
runs slowly, runs out of RAM or storage, or uses too much mobile data. It can
also inspect data usage and prepare an app or cache action for approval.
Do not use it for surveillance, lock-screen bypasses, credentials,
factory resets, uninstalling apps, or a phone the user did not authorize.

## Prerequisites

1. Hermes runs on Windows, macOS, or Linux.
2. Android platform-tools (`adb`) is installed and on `PATH`.
3. The owner enabled Developer options and USB or wireless debugging.
4. The phone is unlocked and the owner accepted debugging authorization.

Run `andreed_doctor` first. If multiple devices are attached, pass the exact
`serial` returned by that tool to every later call.

## Procedure

1. Call `andreed_doctor`; stop if the device is unauthorized or ambiguous.
2. Translate the description into all relevant `andreed_scan` symptoms:
   `overheating`, `freezing`, `slow`, `ram`, `storage`, and `mobile_data`.
   Use `recent_hours` to cover when it happened if the user provided a time.
   For a mobile plan estimate use the cycle start and allowance the user supplied.
3. Summarize the evidence, timing, and likely contributors. Link a named app
   to the symptom only when the measurements support it. Explain which checks
   were unavailable or inconclusive. Cellular history is approximate and can
   lag. A carrier provides the authoritative remaining allowance.
4. Present the proposed action and its effects after the diagnosis. Wait for the
   user to choose it. Pass the scanned phone's exact `serial` to the action.
5. Prefer `andreed_set_background_data` for durable data control on metered
   networks. Shared UIDs are refused.
6. Use `andreed_force_stop` only to interrupt current work; it is temporary.
7. Use `andreed_trim_caches` for safe storage recovery. It is device-wide and
   may trim caches for system apps or other users. Never fall back to `pm clear`.
8. Scan again and report the verified after-state. If the user denies or the
   prompt is unavailable, leave the phone unchanged. If the measurements are
   inconclusive, say so before proposing a change.

Every mutation requires an affirmative human response in the Hermes approval
flow for that particular action. Chat agreement, silence, automatic approval,
and prior approvals do not authorize it.

## Quick Reference

- `andreed_doctor(serial?)`
- `andreed_scan(serial?, limit=15, symptoms?, recent_hours=24, billing_cycle_start?, mobile_plan_limit_mb?)`
- `andreed_force_stop(package, serial?)`
- `andreed_set_background_data(package, restricted, serial?)`
- `andreed_trim_caches(requested_mb=256, serial?)`

## Pitfalls

- Android vendors vary and may expose different ADB output or policy support.
- `dumpsys netstats` is approximate and may span a long historical window.
- Private app storage may be unavailable. Use measured shared folders and any
  Android-provided cached app sizes. Show the age of cached measurements.
- Background restriction operates on UIDs, not marketing app names.
- Force-stop is not permanent and cache trimming may recover zero bytes.
- Work-managed phones may disable ADB or network-policy operations.

## Verification

Run `andreed_doctor`, then `andreed_scan`. A successful scan shows one exact
device serial, the active user, storage totals, and third-party app count.
