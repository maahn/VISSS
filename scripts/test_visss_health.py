#!/usr/bin/env python3
"""Tests for the pure parsing/combination helpers of visss_health.py (no hardware needed).

Sample lines are copied from visss01's journal where noted; the ptp4l *slave* lines and the
rms/max summary lines are synthetic standard linuxptp -m output (visss01 runs only ptp4l masters,
and its units predate the summary options).

Run with: python3 scripts/test_visss_health.py
"""

import os
import tempfile
import unittest
from unittest import mock

import visss_health

# Real lines from visss01 (journalctl -u 'visss_ptp_*' -o short-unix; every ptp4l message is
# logged twice, with and without ptp4l's own "ptp4l[...]: " prefix - the parser has to cope with
# both):
PTP4L_MASTER_TO_FAULTY = (
    "1795756816.056677 visss01 ptp4l[1367]: ptp4l[4290062.080]: "
    "port 1: MASTER to FAULTY on FAULT_DETECTED (FT_UNSPECIFIED)"
)
PTP4L_FAULTY_TO_LISTENING = (
    "1795756820.784642 visss01 ptp4l[1367]: [4290066.808] "
    "port 1: FAULTY to LISTENING on INIT_COMPLETE"
)
PTP4L_LISTENING_TO_MASTER = (
    "1795756827.911055 visss01 ptp4l[1367]: ptp4l[4290073.935]: "
    "port 1: LISTENING to MASTER on ANNOUNCE_RECEIPT_TIMEOUT_EXPIRES"
)
PTP4L_GRAND_MASTER = "1795756817.673619 visss01 ptp4l[1367]: ptp4l[4290063.697]: assuming the grand master role"
# Real visss01 line, but noise that must NOT match either parser:
PTP4L_NOISE = (
    "1795782283.541277 visss01 ptp4l[1364]: ptp4l[4315529.565]: "
    "port 1: received DELAY_REQ without timestamp"
)

# Real phc2sys lines from visss01 (journalctl -u 'visss_sync_*' -o short-unix):
PHC2SYS_OFFSET_POSITIVE = (
    "1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: "
    "enp6s0 sys offset        73 s2 freq  -18265 delay  15920"
)
PHC2SYS_OFFSET_NEGATIVE = (
    "1796045779.993134 visss01 phc2sys[2776]: [4579026.017] "
    "enp4s0 sys offset       -28 s2 freq   -9940 delay   6487"
)
PHC2SYS_OFFSET_UNLOCKED = (
    "1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: "
    "enp6s0 sys offset   1500000 s0 freq      0 delay  15920"
)

# Synthetic standard linuxptp slave output (no ptp4l slave runs on visss01):
PTP4L_SLAVE_OFFSET = (
    "1796045779.993134 visss01 ptp4l[2776]: ptp4l[4579026.017]: "
    "master offset       -42 s2 freq   -9940 delay   6487"
)
# Synthetic standard linuxptp summary output (phc2sys -u 60, ptp4l --summary_interval 6, both
# with -q, i.e. only the stdout copy with the daemon's own prefix):
PHC2SYS_SUMMARY = (
    "1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: "
    "enp6s0 rms   12 max   30 freq -18265 +/-   5 delay 15920 +/-  10"
)
PHC2SYS_SUMMARY_NO_DELAY = (
    "1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: "
    "enp6s0 rms   12 max   30 freq -18265 +/-   5"
)
PTP4L_SLAVE_SUMMARY_BAD = (
    "1796045779.993134 visss01 ptp4l[2776]: ptp4l[4579026.017]: "
    "rms 4100 max 2500000 freq  -9940 +/- 900 delay  6487 +/-   3"
)
PTP4L_LISTENING_TO_SLAVE = (
    "1796045700.000000 visss01 ptp4l[2776]: ptp4l[4578946.000]: "
    "port 1: UNCALIBRATED to SLAVE on MASTER_CLOCK_SELECTED"
)
PTP4L_SLAVE_TO_FAULTY = (
    "1796045760.000000 visss01 ptp4l[2776]: ptp4l[4579006.000]: "
    "port 1: SLAVE to FAULTY on FAULT_DETECTED (FT_UNSPECIFIED)"
)


class ParseEnvFileTest(unittest.TestCase):
    def test_parses_keys_and_ignores_comments_and_blanks(self):
        text = (
            "# comment\n"
            "LEADER_NIC_INTERNET=enp6s0\n"
            "\n"
            "   \n"
            "LEADER_NIC_VISSS = enp4s0 \n"
            "# another comment\n"
            "garbage line without equals sign\n"
            "VISSS_PTP_MAX_OFFSET_NS=25000\n"
        )
        self.assertEqual(
            visss_health.parse_env_file(text),
            {
                "LEADER_NIC_INTERNET": "enp6s0",
                "LEADER_NIC_VISSS": "enp4s0",
                "VISSS_PTP_MAX_OFFSET_NS": "25000",
            },
        )

    def test_empty_input(self):
        self.assertEqual(visss_health.parse_env_file(""), {})


class ParsePtp4lStateTest(unittest.TestCase):
    def test_healthy_master_sequence_returns_master(self):
        lines = [
            PTP4L_MASTER_TO_FAULTY,
            PTP4L_FAULTY_TO_LISTENING,
            PTP4L_LISTENING_TO_MASTER,
        ]
        self.assertEqual(visss_health.parse_ptp4l_state(lines), "MASTER")

    def test_last_state_wins(self):
        lines = [PTP4L_LISTENING_TO_MASTER, PTP4L_MASTER_TO_FAULTY]
        self.assertEqual(visss_health.parse_ptp4l_state(lines), "FAULTY")

    def test_grand_master_line_counts_as_master(self):
        lines = [PTP4L_FAULTY_TO_LISTENING, PTP4L_GRAND_MASTER]
        self.assertEqual(visss_health.parse_ptp4l_state(lines), "MASTER")

    def test_noise_only_returns_none(self):
        self.assertIsNone(visss_health.parse_ptp4l_state([PTP4L_NOISE]))

    def test_empty_lines_return_none(self):
        self.assertIsNone(visss_health.parse_ptp4l_state([]))


class ParseOffsetTest(unittest.TestCase):
    NOW = 1796045780.0

    def test_positive_offset_with_age(self):
        offset_ns, servo, age, _ = visss_health.parse_offset(
            [PHC2SYS_OFFSET_POSITIVE], self.NOW
        )
        self.assertEqual((offset_ns, servo), (73, "s2"))
        self.assertAlmostEqual(age, self.NOW - 1796045779.216915)

    def test_negative_offset(self):
        offset_ns, servo, age, _ = visss_health.parse_offset(
            [PHC2SYS_OFFSET_NEGATIVE], self.NOW
        )
        self.assertEqual((offset_ns, servo), (-28, "s2"))
        self.assertAlmostEqual(age, self.NOW - 1796045779.993134)

    def test_ptp4l_slave_offset_line(self):
        offset_ns, servo, age, _ = visss_health.parse_offset(
            [PTP4L_SLAVE_OFFSET], self.NOW
        )
        self.assertEqual((offset_ns, servo), (-42, "s2"))
        self.assertAlmostEqual(age, self.NOW - 1796045779.993134)

    def test_last_offset_line_wins(self):
        lines = [PHC2SYS_OFFSET_POSITIVE, PHC2SYS_OFFSET_NEGATIVE]
        self.assertEqual(visss_health.parse_offset(lines, self.NOW)[0], -28)

    def test_unlocked_servo_state_is_reported_verbatim(self):
        self.assertEqual(
            visss_health.parse_offset([PHC2SYS_OFFSET_UNLOCKED], self.NOW)[1], "s0"
        )

    def test_stale_line_gets_positive_age(self):
        result = visss_health.parse_offset([PHC2SYS_OFFSET_POSITIVE], self.NOW + 120)
        self.assertAlmostEqual(
            result[2], 120 + (self.NOW - 1796045779.216915), places=5
        )

    def test_future_timestamp_is_clamped_to_zero_age(self):
        result = visss_health.parse_offset([PHC2SYS_OFFSET_POSITIVE], self.NOW - 120)
        self.assertEqual(result[2], 0.0)

    def test_no_offset_line_returns_none(self):
        self.assertIsNone(visss_health.parse_offset([PTP4L_NOISE], self.NOW))
        self.assertIsNone(visss_health.parse_offset([], self.NOW))

    def test_line_without_parsable_timestamp_is_skipped(self):
        self.assertIsNone(
            visss_health.parse_offset(["nonsense offset 12 s2"], self.NOW)
        )

    def test_phc2sys_summary_line(self):
        report = visss_health.parse_offset([PHC2SYS_SUMMARY], self.NOW)
        self.assertEqual((report.offset_ns, report.rms_ns), (30, 12))
        self.assertIsNone(report.servo_state)

    def test_phc2sys_summary_line_without_delay(self):
        report = visss_health.parse_offset([PHC2SYS_SUMMARY_NO_DELAY], self.NOW)
        self.assertEqual((report.offset_ns, report.rms_ns), (30, 12))

    def test_ptp4l_summary_line(self):
        report = visss_health.parse_offset([PTP4L_SLAVE_SUMMARY_BAD], self.NOW)
        self.assertEqual((report.offset_ns, report.rms_ns), (2500000, 4100))

    def test_last_line_wins_across_formats(self):
        lines = [PHC2SYS_OFFSET_NEGATIVE, PHC2SYS_SUMMARY]
        self.assertIsNone(visss_health.parse_offset(lines, self.NOW).servo_state)
        lines = [PHC2SYS_SUMMARY, PHC2SYS_OFFSET_NEGATIVE]
        self.assertEqual(visss_health.parse_offset(lines, self.NOW).servo_state, "s2")


class CheckOffsetTest(unittest.TestCase):
    NOW = 1796045780.0

    def test_summary_within_limit_is_ok(self):
        detail = visss_health.check_offset("u", [PHC2SYS_SUMMARY], self.NOW, 10000)
        self.assertEqual(detail["state"], "ok")
        self.assertIn("max offset 30 ns", detail["message"])

    def test_summary_max_over_limit_fails(self):
        detail = visss_health.check_offset(
            "u", [PTP4L_SLAVE_SUMMARY_BAD], self.NOW, 10000
        )
        self.assertEqual(detail["state"], "fail")
        self.assertIn("exceeds the limit", detail["message"])

    def test_old_summary_fails(self):
        detail = visss_health.check_offset(
            "u", [PHC2SYS_SUMMARY], self.NOW + 200, 10000
        )
        self.assertEqual(detail["state"], "fail")
        self.assertIn("s old", detail["message"])

    def test_summary_within_its_interval_is_not_stale(self):
        detail = visss_health.check_offset(
            "u", [PHC2SYS_SUMMARY], self.NOW + 100, 10000
        )
        self.assertEqual(detail["state"], "ok")

    def test_unlocked_per_second_line_fails(self):
        detail = visss_health.check_offset(
            "u", [PHC2SYS_OFFSET_UNLOCKED], self.NOW, 10000
        )
        self.assertEqual(detail["state"], "fail")
        self.assertIn("not locked", detail["message"])


class SystemctlShowTest(unittest.TestCase):
    OUTPUT = (
        "Id=visss_ptp_master@LEADER_NIC_VISSS.service\n"
        "ActiveState=active\n"
        "UnitFileState=enabled\n"
        "InvocationID=abc\n"
        "\n"
        "Id=visss_sync_systemclock_to@LEADER_NIC_VISSS.service\n"
        "ActiveState=failed\n"
        "UnitFileState=disabled\n"
        "InvocationID=\n"
    )

    def test_blocks_are_keyed_by_id(self):
        units = visss_health.parse_systemctl_show(self.OUTPUT)
        self.assertEqual(
            units["visss_ptp_master@LEADER_NIC_VISSS.service"]["InvocationID"], "abc"
        )
        self.assertEqual(
            units["visss_sync_systemclock_to@LEADER_NIC_VISSS.service"]["ActiveState"],
            "failed",
        )

    def test_enabled_units_use_two_systemctl_calls(self):
        calls = []

        def fake_run(command):
            calls.append(command)
            if command[1] == "list-units":
                return (
                    0,
                    "visss_ptp_master@LEADER_NIC_VISSS.service loaded active running x\n"
                    "visss_sync_systemclock_to@LEADER_NIC_VISSS.service loaded failed x\n",
                    "",
                )
            return 0, self.OUTPUT, ""

        with mock.patch.object(visss_health, "run_cmd", fake_run):
            units = visss_health.enabled_ptp_units()
        self.assertEqual(list(units), ["visss_ptp_master@LEADER_NIC_VISSS.service"])
        self.assertEqual(len(calls), 2)


class CheckPtpSlaveTest(unittest.TestCase):
    UNIT = "visss_ptp_slave@FOLLOWER_NIC_INTERNET.service"

    def run_check(self, lines):
        units = {
            self.UNIT: {"Id": self.UNIT, "ActiveState": "active", "InvocationID": "abc"}
        }
        with mock.patch.object(
            visss_health, "enabled_ptp_units", return_value=units
        ), mock.patch.object(
            visss_health, "unit_journal_lines", return_value=lines
        ), mock.patch.object(
            visss_health.time, "time", return_value=1796045780.0
        ):
            return visss_health.check_ptp(10000)

    def test_slave_checks_port_state_and_offset(self):
        details = self.run_check(
            [PTP4L_LISTENING_TO_SLAVE, PTP4L_SLAVE_OFFSET, PHC2SYS_SUMMARY]
        )
        self.assertEqual([d["state"] for d in details], ["ok", "ok"])
        self.assertEqual(details[0]["message"], "port state SLAVE")

    def test_faulty_slave_fails(self):
        details = self.run_check(
            [PTP4L_LISTENING_TO_SLAVE, PTP4L_SLAVE_TO_FAULTY, PHC2SYS_SUMMARY]
        )
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("FAULTY, not SLAVE", details[0]["message"])


class CombineCheckTest(unittest.TestCase):
    def detail(self, name, state, message):
        return visss_health.make_detail("nic_speed", name, state, message)

    def test_all_ok_combines_to_ok(self):
        combined = visss_health.combine_check(
            [self.detail("a", "ok", "fine"), self.detail("b", "ok", "also fine")]
        )
        self.assertEqual(combined["state"], "ok")
        self.assertEqual(combined["message"], "a: fine; b: also fine")
        self.assertEqual((combined["ok"], combined["total"]), (2, 2))

    def test_any_fail_combines_to_fail_listing_all_failures(self):
        combined = visss_health.combine_check(
            [
                self.detail("a", "fail", "first problem"),
                self.detail("b", "ok", "fine"),
                self.detail("c", "fail", "second problem"),
            ]
        )
        self.assertEqual(combined["state"], "fail")
        self.assertEqual(combined["message"], "a: first problem; c: second problem")
        self.assertEqual((combined["ok"], combined["total"]), (1, 3))

    def test_na_when_nothing_ok_or_failed(self):
        combined = visss_health.combine_check(
            [self.detail("a", "na", "nothing to check")]
        )
        self.assertEqual(combined["state"], "na")
        self.assertEqual(combined["message"], "nothing to check")
        self.assertEqual((combined["ok"], combined["total"]), (0, 0))

    def test_warn_beats_ok_but_not_fail(self):
        combined = visss_health.combine_check(
            [self.detail("a", "warn", "one step down"), self.detail("b", "ok", "fine")]
        )
        self.assertEqual(combined["state"], "warn")
        self.assertEqual(combined["message"], "a: one step down")
        self.assertEqual((combined["ok"], combined["total"]), (1, 2))
        combined = visss_health.combine_check(
            [
                self.detail("a", "warn", "one step down"),
                self.detail("b", "fail", "down"),
            ]
        )
        self.assertEqual(combined["state"], "fail")
        self.assertEqual((combined["ok"], combined["total"]), (0, 2))

    def test_na_details_are_not_counted(self):
        combined = visss_health.combine_check(
            [self.detail("a", "ok", "fine"), self.detail("b", "na", "not configured")]
        )
        self.assertEqual(combined["state"], "ok")
        self.assertEqual((combined["ok"], combined["total"]), (1, 1))

    def test_single_fail_matches_the_contract_example(self):
        detail = visss_health.make_detail(
            "nic_speed", "LEADER_NIC_VISSS (enp4s0)", "fail", "1000 Mb/s, expected 5000"
        )
        combined = visss_health.combine_check([detail])
        self.assertEqual(combined["state"], "fail")
        self.assertEqual(
            combined["message"], "LEADER_NIC_VISSS (enp4s0): 1000 Mb/s, expected 5000"
        )


class BuildResultTest(unittest.TestCase):
    def test_details_are_grouped_per_check(self):
        details = [
            visss_health.make_detail(
                "dhcp", "isc-dhcp-server", "ok", "active, listening on UDP 67"
            ),
            visss_health.make_detail("nic_speed", "n (nic0)", "fail", "down"),
            visss_health.make_detail(
                "ptp", "visss_ptp_master@x", "fail", "port state FAULTY"
            ),
        ]
        result = visss_health.build_result(123.0, details)
        self.assertEqual(result["version"], visss_health.HEALTH_VERSION)
        self.assertEqual(result["timestamp"], 123.0)
        self.assertEqual(result["checks"]["dhcp"]["state"], "ok")
        self.assertEqual(result["checks"]["nic_speed"]["state"], "fail")
        self.assertEqual(result["checks"]["ptp"]["state"], "fail")
        self.assertEqual(len(result["details"]), 3)

    def test_check_without_details_is_na(self):
        result = visss_health.build_result(123.0, [])
        for check in ("dhcp", "nic_speed", "ptp"):
            self.assertEqual(result["checks"][check]["state"], "na")


class ResolveInterfaceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env_path = os.path.join(self._tmp.name, "VISSS_INTERFACES.env")
        with open(self.env_path, "w") as handle:
            handle.write(
                "# comment\nLEADER_NIC_VISSS=enp4s0\nFOLLOWER_NIC_VISSS = enp8s0\n"
            )

    def test_variable_name_resolves_through_the_env_file(self):
        with mock.patch.object(visss_health, "_warn") as warn:
            self.assertEqual(
                visss_health.resolve_interface("LEADER_NIC_VISSS", self.env_path),
                "enp4s0",
            )
        warn.assert_not_called()

    def test_plain_nic_name_is_used_unchanged(self):
        # A plain NIC name is not a key in the env file: used unchanged, but with a warning
        # (the docs recommend variable names so NIC names live only in the env file).
        with mock.patch.object(visss_health, "_warn") as warn:
            self.assertEqual(
                visss_health.resolve_interface("enp4s0", self.env_path), "enp4s0"
            )
        (message,), _ = warn.call_args
        self.assertIn("enp4s0", message)

    def test_unknown_variable_warns_and_is_used_unchanged(self):
        with mock.patch.object(visss_health, "_warn") as warn:
            self.assertEqual(
                visss_health.resolve_interface("NO_SUCH_VAR", self.env_path),
                "NO_SUCH_VAR",
            )
        (message,), _ = warn.call_args
        self.assertIn("NO_SUCH_VAR", message)

    def test_missing_env_file_warns_and_is_used_unchanged(self):
        missing = os.path.join(self._tmp.name, "does-not-exist.env")
        with mock.patch.object(visss_health, "_warn") as warn:
            self.assertEqual(
                visss_health.resolve_interface("LEADER_NIC_VISSS", missing),
                "LEADER_NIC_VISSS",
            )
        (message,), _ = warn.call_args
        self.assertIn("cannot read", message)


class LoadDeploymentTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.settings_path = os.path.join(self._tmp.name, ".visss.yaml")

    def _write(self, name, text):
        path = os.path.join(self._tmp.name, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def test_missing_settings_file_gives_na(self):
        cameras, max_offset, problem = visss_health.load_deployment(
            os.path.join(self._tmp.name, "nope.yaml")
        )
        self.assertEqual(
            (cameras, max_offset), ([], visss_health.DEFAULT_PTP_MAX_OFFSET_NS)
        )
        self.assertEqual(problem[0], "na")

    def test_settings_without_configfile_gives_na(self):
        self._write(self.settings_path, "other: thing\n")
        _, _, problem = visss_health.load_deployment(self.settings_path)
        self.assertEqual(problem[0], "na")
        self.assertIn("no configFile", problem[1])

    def test_unreadable_deployment_yaml_gives_fail_with_the_error(self):
        config_path = self._write("deploy.yaml", "camera: [unclosed\n")
        self._write(self.settings_path, "configFile: %s\n" % config_path)
        _, _, problem = visss_health.load_deployment(self.settings_path)
        self.assertEqual(problem[0], "fail")
        self.assertIn(config_path, problem[1])

    def test_camera_without_nicspeed_is_not_checked(self):
        config_path = self._write(
            "deploy.yaml",
            "ptpMaxOffsetNs: 25000\n"
            "camera:\n"
            "- name: a\n"
            "  interface: enp4s0\n"
            "- name: b\n"
            "  interface: enp8s0\n"
            "  nicSpeed: 1000\n",
        )
        self._write(self.settings_path, "configFile: %s\n" % config_path)
        cameras, max_offset, problem = visss_health.load_deployment(self.settings_path)
        self.assertIsNone(problem)
        self.assertEqual(max_offset, 25000)
        self.assertEqual([camera["name"] for camera in cameras], ["b"])

    def test_no_camera_with_both_keys_gives_na(self):
        config_path = self._write(
            "deploy.yaml", "camera:\n- name: a\n  interface: enp4s0\n"
        )
        self._write(self.settings_path, "configFile: %s\n" % config_path)
        cameras, _, problem = visss_health.load_deployment(self.settings_path)
        self.assertEqual(cameras, [])
        self.assertEqual(problem[0], "na")
        self.assertIn("no camera", problem[1])

    def test_one_camera_at_5000_and_one_at_1000(self):
        config_path = self._write(
            "deploy.yaml",
            "camera:\n"
            "- name: leader\n"
            "  interface: LEADER_NIC_VISSS\n"
            "  nicSpeed: 5000\n"
            "- name: follower\n"
            "  interface: enp7s0\n"
            "  nicSpeed: 1000\n",
        )
        self._write(self.settings_path, "configFile: %s\n" % config_path)
        cameras, max_offset, problem = visss_health.load_deployment(self.settings_path)
        self.assertIsNone(problem)
        self.assertEqual(max_offset, visss_health.DEFAULT_PTP_MAX_OFFSET_NS)
        self.assertEqual([camera["nicSpeed"] for camera in cameras], [5000, 1000])

    def test_invalid_ptpmaxoffsetns_falls_back_to_the_default(self):
        config_path = self._write(
            "deploy.yaml",
            "ptpMaxOffsetNs: fast\n"
            "camera:\n"
            "- name: a\n"
            "  interface: enp4s0\n"
            "  nicSpeed: 5000\n",
        )
        self._write(self.settings_path, "configFile: %s\n" % config_path)
        _, max_offset, problem = visss_health.load_deployment(self.settings_path)
        self.assertEqual(max_offset, visss_health.DEFAULT_PTP_MAX_OFFSET_NS)
        self.assertIsNone(problem)


class CheckNicSpeedTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env_path = os.path.join(self._tmp.name, "VISSS_INTERFACES.env")
        with open(self.env_path, "w") as handle:
            handle.write("LEADER_NIC_VISSS=enp4s0\nFOLLOWER_NIC_VISSS=enp8s0\n")

    def _with_sysfs(self, cameras, states):
        """Run check_nic_speed with stubbed sysfs: states is {nic: (operstate, speed)}."""

        def fake_read_sysfs(path):
            for nic, (operstate, speed) in states.items():
                if path == "/sys/class/net/%s/operstate" % nic:
                    return operstate
                if path == "/sys/class/net/%s/speed" % nic:
                    return speed
            return None

        with mock.patch.object(
            visss_health, "read_sysfs", side_effect=fake_read_sysfs
        ), mock.patch.object(visss_health, "_warn"):
            return visss_health.check_nic_speed(cameras, self.env_path)

    def test_healthy_nics_at_different_speeds_are_ok(self):
        cameras = [
            {"name": "leader", "interface": "LEADER_NIC_VISSS", "nicSpeed": 5000},
            {"name": "follower", "interface": "enp7s0", "nicSpeed": 1000},
        ]
        details = self._with_sysfs(
            cameras, {"enp4s0": ("up", "5000"), "enp7s0": ("up", "1000")}
        )
        self.assertEqual([detail["state"] for detail in details], ["ok", "ok"])
        self.assertEqual(details[0]["name"], "leader (enp4s0)")
        self.assertEqual(details[0]["message"], "5000 Mb/s")
        self.assertEqual(details[1]["name"], "follower (enp7s0)")

    def test_resolved_variable_nic_not_found_names_the_variable(self):
        cameras = [
            {"name": "leader", "interface": "LEADER_NIC_VISSS", "nicSpeed": 5000}
        ]
        details = self._with_sysfs(cameras, {})
        self.assertEqual(details[0]["state"], "fail")
        self.assertEqual(
            details[0]["message"], "interface enp4s0 (from LEADER_NIC_VISSS) not found"
        )

    def test_plain_nic_not_found(self):
        cameras = [{"name": "leader", "interface": "enp99", "nicSpeed": 5000}]
        details = self._with_sysfs(cameras, {})
        self.assertEqual(details[0]["message"], "interface enp99 not found")

    def test_degraded_speed_fails_with_the_contract_message(self):
        cameras = [{"name": "visss2_leader", "interface": "enp4s0", "nicSpeed": 5000}]
        combined = visss_health.combine_check(
            self._with_sysfs(cameras, {"enp4s0": ("up", "1000")})
        )
        self.assertEqual(combined["state"], "fail")
        self.assertEqual(
            combined["message"], "visss2_leader (enp4s0): 1000 Mb/s, expected 5000"
        )

    def test_one_step_below_warns_with_the_contract_message(self):
        cameras = [{"name": "visss3_leader", "interface": "enp4s0", "nicSpeed": 5000}]
        details = self._with_sysfs(cameras, {"enp4s0": ("up", "2500")})
        self.assertEqual([detail["state"] for detail in details], ["warn"])
        combined = visss_health.combine_check(details)
        self.assertEqual(combined["state"], "warn")
        self.assertEqual(
            combined["message"],
            "visss3_leader (enp4s0): 2500 Mb/s, expected 5000 (one step down)",
        )

    def test_one_step_below_a_lower_expected_speed_also_warns(self):
        cameras = [{"name": "a", "interface": "enp4s0", "nicSpeed": 2500}]
        details = self._with_sysfs(cameras, {"enp4s0": ("up", "1000")})
        self.assertEqual(details[0]["state"], "warn")
        self.assertEqual(
            details[0]["message"], "1000 Mb/s, expected 2500 (one step down)"
        )

    def test_non_standard_expected_speed_has_no_warn_step(self):
        cameras = [{"name": "a", "interface": "enp4s0", "nicSpeed": 100}]
        details = self._with_sysfs(cameras, {"enp4s0": ("up", "10")})
        self.assertEqual(details[0]["state"], "fail")

    def test_down_nic_fails(self):
        cameras = [{"name": "a", "interface": "enp4s0", "nicSpeed": 5000}]
        details = self._with_sysfs(cameras, {"enp4s0": ("down", "-1")})
        self.assertIn("is down, expected up", details[0]["message"])

    def test_unreadable_speed_fails(self):
        cameras = [{"name": "a", "interface": "enp4s0", "nicSpeed": 5000}]
        details = self._with_sysfs(cameras, {"enp4s0": ("up", "Invalid argument")})
        self.assertIn("speed unreadable", details[0]["message"])

    def test_non_integer_nicspeed_fails(self):
        cameras = [{"name": "a", "interface": "enp4s0", "nicSpeed": "fast"}]
        details = self._with_sysfs(cameras, {"enp4s0": ("up", "5000")})
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("not an integer", details[0]["message"])


class PrintStateChangesTest(unittest.TestCase):
    def result(self, dhcp="ok", nic="ok", ptp="ok"):
        return {
            "checks": {
                "dhcp": {"state": dhcp, "message": "dhcp message"},
                "nic_speed": {"state": nic, "message": "nic message"},
                "ptp": {"state": ptp, "message": "ptp message"},
            }
        }

    def test_no_previous_prints_nothing(self):
        with mock.patch("builtins.print") as fake_print:
            visss_health.print_state_changes(None, self.result())
        fake_print.assert_not_called()

    def test_only_changed_checks_are_printed(self):
        with mock.patch("builtins.print") as fake_print:
            visss_health.print_state_changes(self.result(), self.result(nic="fail"))
        (line,), _ = fake_print.call_args
        self.assertEqual(line, "visss_health: nic_speed ok -> fail: nic message")


def make_discovery_ack(
    ip="192.168.100.10",
    serial="S1234567",
    model="M2050",
    manufacturer="Teledyne DALSA",
    status=0,
    answer=0x0003,
):
    """Build a GVCP DISCOVERY_ACK the way a camera sends it (header + 248-byte payload)."""
    import socket
    import struct

    payload = bytearray(0xF8)
    payload[0x0A:0x10] = bytes([0x00, 0x01, 0xEC, 0x12, 0x34, 0x56])
    payload[0x24:0x28] = socket.inet_aton(ip)
    payload[0x48 : 0x48 + len(manufacturer)] = manufacturer.encode()
    payload[0x68 : 0x68 + len(model)] = model.encode()
    payload[0xD8 : 0xD8 + len(serial)] = serial.encode()
    return struct.pack(">HHHH", status, answer, 0xF8, 1) + bytes(payload)


class DiscoveryPacketTest(unittest.TestCase):
    def test_request_layout(self):
        packet = visss_health.build_discovery_packet(0x1234)
        self.assertEqual(
            packet, bytes([0x42, 0x11, 0x00, 0x02, 0x00, 0x00, 0x12, 0x34])
        )

    def test_ack_is_parsed(self):
        device = visss_health.parse_discovery_ack(make_discovery_ack())
        self.assertEqual(device["ip"], "192.168.100.10")
        self.assertEqual(device["serial"], "S1234567")
        self.assertEqual(device["model"], "M2050")
        self.assertEqual(device["manufacturer"], "Teledyne DALSA")
        self.assertEqual(device["mac"], "00:01:ec:12:34:56")

    def test_short_packet_is_ignored(self):
        self.assertIsNone(visss_health.parse_discovery_ack(make_discovery_ack()[:100]))

    def test_error_status_is_ignored(self):
        self.assertIsNone(
            visss_health.parse_discovery_ack(make_discovery_ack(status=0x8001))
        )

    def test_other_answer_is_ignored(self):
        self.assertIsNone(
            visss_health.parse_discovery_ack(make_discovery_ack(answer=0x0081))
        )


class ParseIpAddrTest(unittest.TestCase):
    def test_parses_ipv4_addresses(self):
        text = (
            "3: enp4s0    inet 192.168.100.1/24 brd 192.168.100.255 scope global enp4s0\\"
            "       valid_lft forever preferred_lft forever\n"
        )
        networks = visss_health.parse_ip_addr(text)
        self.assertEqual([str(n) for n in networks], ["192.168.100.1/24"])

    def test_no_address(self):
        self.assertEqual(visss_health.parse_ip_addr(""), [])


class EvaluateCamerasTest(unittest.TestCase):
    def setUp(self):
        import ipaddress

        self.networks = [ipaddress.IPv4Interface("192.168.100.1/24")]
        self.device = visss_health.parse_discovery_ack(make_discovery_ack())

    def evaluate(self, cameras, devices):
        return visss_health.evaluate_cameras(
            cameras, "enp4s0", " (enp4s0)", devices, self.networks
        )

    def test_expected_serial_found_in_subnet_is_ok(self):
        details = self.evaluate(
            [{"name": "leader", "interface": "X", "serialnumber": "S1234567"}],
            [self.device],
        )
        self.assertEqual(details[0]["state"], "ok")
        self.assertEqual(details[0]["name"], "leader (enp4s0)")
        self.assertIn("192.168.100.10", details[0]["message"])

    def test_serial_match_ignores_case_and_leading_zeros(self):
        device = visss_health.parse_discovery_ack(make_discovery_ack(serial="0042"))
        details = self.evaluate(
            [{"name": "a", "interface": "X", "serialnumber": 42}], [device]
        )
        self.assertEqual(details[0]["state"], "ok")

    def test_wrong_serial_fails_and_lists_what_was_seen(self):
        details = self.evaluate(
            [{"name": "a", "interface": "X", "serialnumber": "S7654321"}],
            [self.device],
        )
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("S7654321 not found", details[0]["message"])
        self.assertIn("S1234567 (192.168.100.10)", details[0]["message"])

    def test_no_answer_fails(self):
        details = self.evaluate([{"name": "a", "interface": "X"}], [])
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("no camera answered", details[0]["message"])

    def test_without_serial_any_answer_is_ok(self):
        details = self.evaluate([{"name": "a", "interface": "X"}], [self.device])
        self.assertEqual(details[0]["state"], "ok")

    def test_link_local_ip_fails_with_dhcp_hint(self):
        device = visss_health.parse_discovery_ack(
            make_discovery_ack(ip="169.254.10.20")
        )
        details = self.evaluate(
            [{"name": "a", "interface": "X", "serialnumber": "S1234567"}], [device]
        )
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("169.254.10.20", details[0]["message"])
        self.assertIn("DHCP", details[0]["message"])


class CheckCameraTest(unittest.TestCase):
    def test_missing_nic_fails_without_discovery(self):
        with mock.patch.object(
            visss_health, "read_sysfs", return_value=None
        ), mock.patch.object(
            visss_health, "resolve_interface", return_value="enpX"
        ), mock.patch.object(
            visss_health, "discover_cameras"
        ) as fake_discover:
            details = visss_health.check_camera(
                [{"name": "a", "interface": "enpX"}], "/nonexistent.env"
            )
        fake_discover.assert_not_called()
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("interface enpX not found", details[0]["message"])

    def test_one_discovery_per_nic(self):
        device = visss_health.parse_discovery_ack(make_discovery_ack())
        cameras = [
            {"name": "a", "interface": "enp4s0", "serialnumber": "S1234567"},
            {"name": "b", "interface": "enp4s0", "serialnumber": "S9999999"},
        ]
        with mock.patch.object(
            visss_health, "read_sysfs", return_value="up"
        ), mock.patch.object(
            visss_health, "resolve_interface", side_effect=lambda v, e: v
        ), mock.patch.object(
            visss_health,
            "run_cmd",
            return_value=(0, "inet 192.168.100.1/24 brd x", ""),
        ), mock.patch.object(
            visss_health, "discover_cameras", return_value=([device], None)
        ) as fake_discover:
            details = visss_health.check_camera(cameras, "/nonexistent.env")
        fake_discover.assert_called_once_with("enp4s0")
        self.assertEqual([d["state"] for d in details], ["ok", "fail"])

    def test_swapped_cables_warn_instead_of_fail(self):
        leader = visss_health.parse_discovery_ack(make_discovery_ack())
        follower = visss_health.parse_discovery_ack(
            make_discovery_ack(serial="S7654321", ip="192.168.200.10")
        )
        cameras = [
            {"name": "leader", "interface": "enp4s0", "serialnumber": "S1234567"},
            {"name": "follower", "interface": "enp4s1", "serialnumber": "S7654321"},
        ]
        discoveries = {
            # Cables swapped: each camera answers on the other's NIC.
            "enp4s0": [follower],
            "enp4s1": [leader],
        }
        with mock.patch.object(
            visss_health, "read_sysfs", return_value="up"
        ), mock.patch.object(
            visss_health, "resolve_interface", side_effect=lambda v, e: v
        ), mock.patch.object(
            visss_health,
            "run_cmd",
            side_effect=lambda cmd: (
                (0, "inet 192.168.100.1/24", "")
                if cmd[-1] == "enp4s0"
                else (0, "inet 192.168.200.1/24", "")
            ),
        ), mock.patch.object(
            visss_health,
            "discover_cameras",
            side_effect=lambda nic: (discoveries[nic], None),
        ):
            details = visss_health.check_camera(cameras, "/nonexistent.env")
        self.assertEqual([d["state"] for d in details], ["warn", "warn"])
        self.assertIn("found on enp4s1", details[0]["message"])
        self.assertIn("found on enp4s0", details[1]["message"])
        self.assertIn("recording is not affected", details[0]["message"])

    def test_camera_seen_nowhere_still_fails(self):
        leader = visss_health.parse_discovery_ack(make_discovery_ack())
        cameras = [
            {"name": "leader", "interface": "enp4s0", "serialnumber": "S1234567"},
            {"name": "follower", "interface": "enp4s1", "serialnumber": "S7654321"},
        ]
        discoveries = {"enp4s0": [leader], "enp4s1": []}
        with mock.patch.object(
            visss_health, "read_sysfs", return_value="up"
        ), mock.patch.object(
            visss_health, "resolve_interface", side_effect=lambda v, e: v
        ), mock.patch.object(
            visss_health,
            "run_cmd",
            side_effect=lambda cmd: (
                (0, "inet 192.168.100.1/24", "")
                if cmd[-1] == "enp4s0"
                else (0, "inet 192.168.200.1/24", "")
            ),
        ), mock.patch.object(
            visss_health,
            "discover_cameras",
            side_effect=lambda nic: (discoveries[nic], None),
        ):
            details = visss_health.check_camera(cameras, "/nonexistent.env")
        self.assertEqual([d["state"] for d in details], ["ok", "fail"])
        self.assertIn("no camera answered", details[1]["message"])


class LoadCameraEntriesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.settings_path = os.path.join(self._tmp.name, ".visss.yaml")

    def _write(self, name, text):
        path = os.path.join(self._tmp.name, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def test_missing_settings_gives_na(self):
        cameras, problem = visss_health.load_camera_entries(self.settings_path)
        self.assertEqual(cameras, [])
        self.assertEqual(problem[0], "na")

    def test_cameras_with_interface_are_returned_without_nicspeed(self):
        deployment = self._write(
            "deploy.yaml",
            "camera:\n"
            "  - {name: a, interface: LEADER_NIC_VISSS}\n"
            "  - {name: b}\n",
        )
        self._write(".visss.yaml", "configFile: %s\n" % deployment)
        cameras, problem = visss_health.load_camera_entries(self.settings_path)
        self.assertIsNone(problem)
        self.assertEqual([c["name"] for c in cameras], ["a"])

    def test_no_interface_gives_na(self):
        deployment = self._write("deploy.yaml", "camera:\n  - {name: a}\n")
        self._write(".visss.yaml", "configFile: %s\n" % deployment)
        cameras, problem = visss_health.load_camera_entries(self.settings_path)
        self.assertEqual(problem[0], "na")


class CameraCheckInResultTest(unittest.TestCase):
    def test_camera_is_a_check_and_na_by_default(self):
        result = visss_health.build_result(1.0, [])
        self.assertEqual(list(result["checks"]), ["camera", "dhcp", "nic_speed", "ptp"])
        self.assertEqual(result["checks"]["camera"]["state"], "na")


if __name__ == "__main__":
    unittest.main()
