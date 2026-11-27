from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("andreed_plugin", ROOT / "__init__.py")
assert SPEC and SPEC.loader
plugin = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = plugin
SPEC.loader.exec_module(plugin)

DEVICES = "List of devices attached\nSERIAL123 device product:pixel model:Pixel_8 device:shiba transport_id:1\n"
PACKAGES = "package:com.chat.app uid:10123\npackage:com.video.app uid:10124\n"
DF = "Filesystem 1K-blocks Used Available Use% Mounted on\n/dev/block/dm-8 1000000 700000 300000 70% /data\n"
NETSTATS = """ident=[{type=MOBILE, metered=YES}]
uid=10123 set=DEFAULT tag=0x0
st=1700000000 rb=1000 rp=2 tb=500 tp=1 op=0
ident=[{type=WIFI, metered=NO}]
uid=10124 set=DEFAULT tag=0x0
st=1700000000 rb=9000 rp=9 tb=1000 tp=2 op=0
uid=10124 set=DEFAULT tag=0xf00
st=1700000000 rb=99999 rp=1 tb=99999 tp=1 op=0
"""
NETSTATS_SUMMARY = """mAppUidStatsMap:
    uid rxBytes rxPackets txBytes txPackets
    10123 4000 4 2000 2
    10124 12000 12 3000 3
  mStatsMapA:
"""


class FakeADB:
    def __init__(self):
        self.calls = []
        self.restricted = {10123}
        self.df_calls = 0

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        assert kwargs.get("shell") is False
        assert kwargs.get("capture_output") is True
        assert kwargs.get("timeout") is not None
        tail = argv[1:]
        stdout = ""
        if tail == ["devices", "-l"]:
            stdout = DEVICES
        elif tail == ["version"]:
            stdout = "Android Debug Bridge version 1.0.41\nVersion 35.0.2\n"
        elif tail[-2:] == ["am", "get-current-user"]:
            stdout = "0\n"
        elif "--uid" in tail and "packages" in tail:
            stdout = "\n".join(line for line in PACKAGES.splitlines() if line.endswith(f"uid:{tail[-1]}"))
        elif "list" in tail and "packages" in tail:
            stdout = PACKAGES
        elif tail[-3:] == ["df", "-k", "/data"]:
            self.df_calls += 1
            stdout = DF.replace("300000", str(300000 if self.df_calls <= 2 else 301000))
        elif tail[-3:] == ["dumpsys", "netstats", "detail"]:
            stdout = NETSTATS
        elif tail[-2:] == ["dumpsys", "netstats"]:
            stdout = NETSTATS_SUMMARY
        elif len(tail) >= 2 and tail[-2] == "pidof":
            if tail[-1] == "com.video.app":
                stdout = "4242\n"
            else:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        elif tail[-3:] == ["netpolicy", "list", "restrict-background-blacklist"]:
            stdout = "Restrict background blacklisted UIDs: " + " ".join(map(str, sorted(self.restricted)))
        elif "netpolicy" in tail and "restrict-background-blacklist" in tail:
            uid = int(tail[-1])
            self.restricted.add(uid) if "add" in tail else self.restricted.discard(uid)
        elif tail[-2:] == ["pm", "help"]:
            stdout = "trim-caches DESIRED_FREE_SPACE\nclear [--cache-only] PACKAGE\n"
        elif tail[-2:] == ["getprop", "ro.build.version.sdk"]:
            stdout = "35\n"
        elif tail[-2:] == ["getprop", "ro.build.version.release"]:
            stdout = "15\n"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")


class AndreedTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeADB()
        self.which = patch.object(plugin.shutil, "which", return_value="adb")
        self.runner = patch.object(plugin.subprocess, "run", side_effect=self.fake)
        self.approvals = []
        self.call_count = 0
        self.which.start()
        self.runner.start()

    def tearDown(self):
        self.runner.stop()
        self.which.stop()

    def invoke_action(self, handler, args, *, choice="once", final_args=None, event_scope=None):
        self.call_count += 1
        scope = {"session_id": "test", "turn_id": "turn", "tool_call_id": f"call-{self.call_count}"}
        tool_name = handler.__name__
        preparation = plugin._prepare_tool_approval(tool_name, args, **scope)
        if preparation["action"] == "block":
            return {"success": False, "error": preparation["message"]}
        decision = plugin._approval_request(tool_name, **scope)
        self.approvals.append((tool_name, decision["message"], decision["rule_key"]))
        if choice is not None:
            plugin._record_approval_response(
                pattern_key=f"plugin_rule:{decision['rule_key']}", choice=choice, surface="cli",
                **{**scope, **(event_scope or {})},
            )
        effective_args = {**(args if final_args is None else final_args), **preparation["args"]}
        return self.payload(handler(effective_args, session_id=scope["session_id"]))

    @staticmethod
    def payload(text):
        return json.loads(text)

    def test_parse_devices(self):
        devices = plugin._parse_devices(DEVICES)
        self.assertEqual(devices[0].serial, "SERIAL123")
        self.assertEqual(devices[0].details["model"], "Pixel_8")

    def test_multiple_ready_devices_require_an_explicit_serial(self):
        multiple = DEVICES + "SERIAL456 device product:pixel model:Pixel_7\n"

        def multiple_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if argv[1:] == ["devices", "-l"]:
                completed.stdout = multiple
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=multiple_runner):
            with self.assertRaisesRegex(plugin.AndreedError, "More than one"):
                plugin._select_device()

    def test_unauthorized_device_is_not_selected(self):
        unauthorized = "List of devices attached\nSERIAL123 unauthorized transport_id:1\n"

        def unauthorized_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if argv[1:] == ["devices", "-l"]:
                completed.stdout = unauthorized
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=unauthorized_runner):
            with self.assertRaisesRegex(plugin.AndreedError, "No authorized"):
                plugin._select_device()

    def test_invalid_serial_is_rejected_before_adb(self):
        with self.assertRaisesRegex(plugin.AndreedError, "Invalid Android device serial"):
            plugin._select_device("SERIAL123;whoami")

    def test_package_injection_is_rejected_before_mutation(self):
        result = self.invoke_action(plugin.andreed_force_stop, {"package": "com.ok;rm -rf /"})
        self.assertFalse(result["success"])
        self.assertFalse(any("force-stop" in call[0] for call in self.fake.calls))

    def test_scan_ranks_apps_and_ignores_tagged_rows(self):
        result = self.payload(plugin.andreed_scan({"limit": 2}))
        self.assertTrue(result["success"])
        self.assertEqual(result["top_data_apps"][0]["packages"], ["com.video.app"])
        self.assertEqual(result["top_data_apps"][0]["total_bytes"], 10000)
        self.assertEqual(result["top_data_apps"][0]["metered_total_bytes"], 0)
        self.assertTrue(result["top_data_apps"][0]["main_process_running"])
        self.assertTrue(result["top_data_apps"][1]["metered_background_data_restricted"])
        self.assertEqual(result["top_data_apps"][1]["metered_total_bytes"], 1500)

    def test_unparseable_netstats_is_reported_as_unavailable_not_zero(self):
        def no_usage_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if argv[-3:] == ["dumpsys", "netstats", "detail"]:
                completed.stdout = "OEM format not understood\n"
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=no_usage_runner):
            result = self.payload(plugin.andreed_scan({"limit": 1}))
        self.assertTrue(result["success"])
        self.assertFalse(result["data_usage_available"])
        self.assertIsNone(result["top_data_apps"][0]["total_bytes"])

    def test_system_only_netstats_is_not_reported_as_app_usage(self):
        def system_usage_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if argv[-3:] == ["dumpsys", "netstats", "detail"]:
                completed.stdout = "uid=1000 set=DEFAULT tag=0x0 rxBytes=99 txBytes=1\n"
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=system_usage_runner):
            result = self.payload(plugin.andreed_scan({"limit": 1}))
        self.assertTrue(result["success"])
        self.assertFalse(result["data_usage_available"])

    def test_oversized_detail_falls_back_to_bounded_since_boot_totals(self):
        def oversized_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if argv[-3:] == ["dumpsys", "netstats", "detail"]:
                completed.stdout = "x" * (plugin.OUTPUT_LIMIT + 1)
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=oversized_runner):
            result = self.payload(plugin.andreed_scan({"limit": 1}))
        self.assertTrue(result["success"])
        self.assertEqual(result["data_usage_scope"], "since_boot_summary")
        self.assertFalse(result["metered_data_usage_available"])
        self.assertEqual(result["top_data_apps"][0]["total_bytes"], 15000)
        self.assertIsNone(result["top_data_apps"][0]["metered_total_bytes"])

    def test_force_stop_uses_bounded_argv(self):
        result = self.invoke_action(plugin.andreed_force_stop, {"package": "com.chat.app"})
        self.assertTrue(result["success"])
        commands = [call[0] for call in self.fake.calls]
        self.assertIn(["adb", "-t", "1", "shell", "am", "force-stop", "--user", "0", "com.chat.app"], commands)

    def test_background_policy_is_changed_and_verified(self):
        result = self.invoke_action(plugin.andreed_set_background_data, {"package": "com.video.app", "restricted": True})
        self.assertTrue(result["success"])
        self.assertTrue(result["metered_background_data_restricted"])

    def test_shared_uid_is_refused(self):
        def shared_runner(argv, **kwargs):
            completed = self.fake(argv, **kwargs)
            if "packages" in argv and "--uid" in argv:
                completed.stdout += "\npackage:com.system.helper uid:10124\n"
            return completed

        with patch.object(plugin.subprocess, "run", side_effect=shared_runner):
            result = self.invoke_action(plugin.andreed_set_background_data, {"package": "com.video.app", "restricted": True})
        self.assertFalse(result["success"])
        self.assertIn("shared", result["error"])

    def test_trim_caches_never_uses_pm_clear(self):
        result = self.invoke_action(plugin.andreed_trim_caches, {"requested_mb": 64})
        self.assertTrue(result["success"])
        commands = [" ".join(call[0]) for call in self.fake.calls]
        self.assertTrue(any("pm trim-caches" in command for command in commands))
        self.assertFalse(any("pm clear " in command for command in commands))

    def test_impossible_trim_target_is_refused(self):
        result = self.invoke_action(plugin.andreed_trim_caches, {"requested_mb": 4096})
        self.assertFalse(result["success"])
        self.assertIn("exceeds total storage", result["error"])
        self.assertFalse(any("pm trim-caches" in " ".join(call[0]) for call in self.fake.calls))

    def test_mutations_request_approval_but_reads_do_not(self):
        plugin.andreed_scan({})
        self.assertEqual(self.approvals, [])
        self.invoke_action(plugin.andreed_force_stop, {"package": "com.chat.app"})
        self.invoke_action(plugin.andreed_set_background_data, {"package": "com.chat.app", "restricted": True})
        self.invoke_action(plugin.andreed_trim_caches, {"requested_mb": 128})
        self.invoke_action(plugin.andreed_force_stop, {"package": "com.chat.app"})
        self.assertEqual(len(self.approvals), 4)
        self.assertIn("device SERIAL123, Android user 0", self.approvals[0][1])
        self.assertIn("com.chat.app", self.approvals[0][1])
        self.assertIn("metered", self.approvals[1][1])
        self.assertIn("device-wide", self.approvals[2][1])
        self.assertNotEqual(self.approvals[0][2], self.approvals[3][2])

    def test_each_mutation_requires_a_human_response(self):
        mutations = (
            (plugin.andreed_force_stop, {"package": "com.chat.app"}),
            (plugin.andreed_set_background_data, {"package": "com.video.app", "restricted": True}),
            (plugin.andreed_trim_caches, {"requested_mb": 128}),
        )
        for choice in (None, "deny", "timeout", "cancelled", "smart_approve"):
            for handler, args in mutations:
                with self.subTest(choice=choice, handler=handler.__name__):
                    self.fake.calls.clear()

                    result = self.invoke_action(handler, args, choice=choice)
                    self.assertFalse(result["success"])
                    self.assertFalse(any(
                        "force-stop" in argv or "trim-caches" in argv or "add" in argv
                        for argv, _ in self.fake.calls
                    ))

    def test_action_requires_the_same_transport_and_user_after_approval(self):
        def change_after_approval(argv, **kwargs):
            result = self.fake(argv, **kwargs)
            if self.approvals:
                if change == "device" and argv[-2:] == ["devices", "-l"]:
                    result.stdout = DEVICES.replace("transport_id:1", "transport_id:2")
                if change == "user" and argv[-2:] == ["am", "get-current-user"]:
                    result.stdout = "10\n"
            return result

        for change in ("device", "user"):
            with self.subTest(change=change):
                self.approvals.clear()
                with patch.object(plugin.subprocess, "run", side_effect=change_after_approval):
                    result = self.invoke_action(plugin.andreed_force_stop, {"package": "com.chat.app"})
                self.assertFalse(result["success"])
                self.assertIn("changed during approval", result["error"])
        self.assertFalse(any("force-stop" in argv for argv, _ in self.fake.calls))

    def test_approval_is_bound_to_the_call_and_effective_arguments(self):
        args = {"package": "com.chat.app"}
        for changes in (
            {"event_scope": {"session_id": "wrong-session"}},
            {"event_scope": {"turn_id": "wrong-turn"}},
            {"event_scope": {"tool_call_id": "wrong-call"}},
            {"final_args": {"package": "com.video.app"}},
        ):
            with self.subTest(changes=changes):
                result = self.invoke_action(plugin.andreed_force_stop, args, **changes)
                self.assertFalse(result["success"])
        self.assertFalse(self.payload(plugin.andreed_force_stop(args))["success"])
        self.assertFalse(any("force-stop" in argv for argv, _ in self.fake.calls))

    def test_approval_can_be_consumed_only_once(self):
        args = {"package": "com.chat.app"}
        scope = {"session_id": "test", "turn_id": "turn", "tool_call_id": "replay"}
        preparation = plugin._prepare_tool_approval("andreed_force_stop", args, **scope)
        decision = plugin._approval_request("andreed_force_stop", **scope)
        plugin._record_approval_response(pattern_key=decision["rule_key"], choice="once", surface="cli", **scope)

        approved_args = {**args, **preparation["args"]}
        wrong_session = self.payload(plugin.andreed_force_stop(approved_args, session_id="wrong-session"))
        first, second = [
            self.payload(plugin.andreed_force_stop(approved_args, session_id=scope["session_id"])) for _ in range(2)
        ]
        self.assertFalse(wrong_session["success"])
        self.assertTrue(first["success"])
        self.assertFalse(second["success"])
        self.assertEqual(sum("force-stop" in argv for argv, _ in self.fake.calls), 1)

    def test_network_failures_leave_storage_and_unknown_values(self):
        def unsupported_network(argv, **kwargs):
            if argv[-3:] == ["dumpsys", "netstats", "detail"]:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            result = self.fake(argv, **kwargs)
            if argv[-3:] == ["netpolicy", "list", "restrict-background-blacklist"]:
                result.stdout = "Unsupported command"
            return result

        with patch.object(plugin.subprocess, "run", side_effect=unsupported_network):
            result = self.payload(plugin.andreed_scan({"limit": 1}))
        self.assertTrue(result["success"])
        self.assertEqual(result["storage"]["free_bytes"], 300000 * 1024)
        self.assertEqual(set(result["unavailable_checks"]), {"network_usage", "network_policy"})
        self.assertIsNone(result["top_data_apps"][0]["metered_background_data_restricted"])

    def test_unlabelled_metering_remains_unknown(self):
        result = plugin._parse_netstats("uid=10123 tag=0x0 rxBytes=99 txBytes=1\n")
        self.assertEqual(result[10123]["rx_bytes"], 99)
        self.assertIsNone(result[10123]["metered_rx_bytes"])

    def test_symptom_scan_correlates_evidence_without_asking_to_change_phone(self):
        now = int(time.time())
        start = now - 7200
        cell = (
            f"v1,{now - 86400},{now}\nxt\nc,cell,-1,all,0\nd,3600\nb,{start},600,1,400,1,0\n"
            f"uid\nc,cell,10124,def,0\nd,3600\nb,{start},200,1,300,1,0\n"
            f"c,wifi,10123,def,0\nd,3600\nb,{start},900,1,900,1,0\n"
        )
        outputs = {
            ("dumpsys", "thermalservice"): "Thermal Status: 3\n",
            ("dumpsys", "battery"): "USB powered: true\n temperature: 460\n",
            ("dumpsys", "cpuinfo"): "CPU usage from 1000ms to 100ms ago:\n 95% 42/com.video.app:\n 89% TOTAL:\n",
            ("cat", "/proc/meminfo"): "MemTotal: 1000000 kB\nMemAvailable: 70000 kB\n",
            ("cat", "/proc/pressure/memory"): "some avg10=7.02 avg60=1 avg300=0 total=0\n",
            ("cat", "/proc/pressure/io"): "full avg10=1.23 avg60=0 avg300=0 total=0\n",
            ("dumpsys", "meminfo"): "Total PSS by process:\n  29,000K: com.video.app (pid 42)\n",
            ("df", "-k", "/data"): DF.replace("300000", "5000"),
            ("cat", "/data/system/diskstats_cache.json"): json.dumps({
                "queryTime": now * 1000, "packageNames": ["com.video.app"],
                "appSizes": [1234], "appDataSizes": [5678], "cacheSizes": [456],
            }),
        }

        def diagnostic_runner(argv, **kwargs):
            result = self.fake(argv, **kwargs)
            command = tuple(argv[4:])
            if command in outputs:
                result.stdout = outputs[command]
            elif command[:2] == ("du", "-sk"):
                result.stdout = "1234\t/storage/emulated/0/DCIM\n"
                result.returncode = 1  # Some folders were absent.
            elif command[:1] == ("logcat",):
                result.stdout = f"{now - 120}.123  1  2 I am_anr: [0,42,com.video.app,0,Input dispatching timed out]\n"
            elif "--checkin" in command:
                result.stdout = cell
            return result

        with patch.object(plugin.subprocess, "run", side_effect=diagnostic_runner):
            result = self.payload(plugin.andreed_scan({"limit": 2, "symptoms": list(plugin.SYMPTOMS)}))
        self.assertTrue(result["success"], result)
        self.assertEqual(self.approvals, [])
        diagnosis = result["diagnosis"]
        self.assertEqual({finding["assessment"] for finding in diagnosis["findings"]}, {"contributors_found"})
        evidence = diagnosis["evidence"]
        self.assertEqual(evidence["recent_events"][0]["package"], "com.video.app")
        self.assertEqual(evidence["shared_storage_categories"]["DCIM"], 1234 * 1024)
        self.assertIsNone(evidence["shared_storage_categories"]["Download"])
        self.assertEqual(evidence["mobile_data"]["recorded_bytes"], 1000)
        self.assertEqual(evidence["mobile_data"]["top_apps"][0]["background_bytes"], 500)
        self.assertEqual(evidence["top_process_memory"][0]["pss_bytes"], 29000 * 1024)
        self.assertEqual(evidence["cached_app_storage"]["top_apps"][0]["cache_bytes"], 456)

    def test_absent_symptom_evidence_stays_inconclusive(self):
        result = self.payload(plugin.andreed_scan({"symptoms": ["overheating", "ram", "freezing"]}))
        self.assertTrue(result["success"])
        findings = result["diagnosis"]["findings"]
        self.assertTrue(all(finding["assessment"] == "inconclusive" for finding in findings))
        self.assertEqual(result["data_usage_scope"], "not_requested")

    def test_billing_estimate_uses_recorded_cellular_buckets_only(self):
        now = int(time.time())
        day = (datetime.now(timezone.utc) - timedelta(days=2)).date()
        cycle = int(datetime.fromisoformat(day.isoformat()).replace(tzinfo=timezone.utc).timestamp())

        def netstats_runner(argv, **kwargs):
            result = self.fake(argv, **kwargs)
            if "--checkin" in argv:
                start = now - int(argv[-1].split("=")[1]) // 1000
                result.stdout = (
                    f"v1,{start},{now}\nxt\nc,cell,-1,all,0\nd,3600\n"
                    f"b,{cycle - 1800},9999999,1,100,1,0\n"
                    f"b,{now - 7200},600000,1,500000,1,0\n"
                    f"c,wifi,-1,all,0\nd,3600\nb,{now - 7200},9999999,1,100,1,0\n"
                )
            return result

        with patch.object(plugin.subprocess, "run", side_effect=netstats_runner):
            result = self.payload(plugin.andreed_scan({
                "symptoms": ["mobile_data"], "mobile_plan_limit_mb": 1, "billing_cycle_start": day.isoformat(),
            }))
        billing = result["diagnosis"]["evidence"]["mobile_data"]["billing_estimate"]
        self.assertEqual(billing["recorded_bytes"], 1_100_000)
        self.assertEqual(billing["provided_allowance_bytes"], 1_000_000)
        self.assertTrue(billing["allowance_reached_in_recorded_data"])

    def test_registration_matches_manifest(self):
        class Context:
            def __init__(self):
                self.tools, self.hooks, self.skills = [], [], []

            def register_tool(self, **kwargs):
                self.tools.append(kwargs["name"])

            def register_hook(self, name, callback):
                self.hooks.append(name)

            def register_skill(self, name, path, **kwargs):
                self.skills.append((name, Path(path)))

        ctx = Context()
        plugin.register(ctx)
        self.assertEqual(ctx.tools, ["andreed_doctor", "andreed_scan", "andreed_force_stop", "andreed_set_background_data", "andreed_trim_caches"])
        self.assertEqual(ctx.hooks, ["pre_tool_call", "pre_tool_call", "post_approval_response", "post_tool_call"])
        self.assertTrue(ctx.skills[0][1].is_file())


if __name__ == "__main__":
    unittest.main()
