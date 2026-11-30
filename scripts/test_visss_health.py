#!/usr/bin/env python3
"""Tests for the pure parsing/combination helpers of visss_health.py (no hardware needed).

Sample lines are copied from visss01's journal where noted; the ptp4l *slave* offset line is
synthetic standard linuxptp -m output (visss01 runs only ptp4l masters, so no real slave line
exists there - the format is the same "master offset <ns> s<n> ..." report).

Run with: python3 scripts/test_visss_health.py
"""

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
        offset_ns, servo, age = visss_health.parse_offset(
            [PHC2SYS_OFFSET_POSITIVE], self.NOW
        )
        self.assertEqual((offset_ns, servo), (73, "s2"))
        self.assertAlmostEqual(age, self.NOW - 1796045779.216915)

    def test_negative_offset(self):
        offset_ns, servo, age = visss_health.parse_offset(
            [PHC2SYS_OFFSET_NEGATIVE], self.NOW
        )
        self.assertEqual((offset_ns, servo), (-28, "s2"))
        self.assertAlmostEqual(age, self.NOW - 1796045779.993134)

    def test_ptp4l_slave_offset_line(self):
        offset_ns, servo, age = visss_health.parse_offset(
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


class CombineCheckTest(unittest.TestCase):
    def detail(self, name, state, message):
        return visss_health.make_detail("nic_speed", name, state, message)

    def test_all_ok_combines_to_ok(self):
        combined = visss_health.combine_check(
            [self.detail("a", "ok", "fine"), self.detail("b", "ok", "also fine")]
        )
        self.assertEqual(combined["state"], "ok")
        self.assertEqual(combined["message"], "a: fine; b: also fine")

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

    def test_na_when_nothing_ok_or_failed(self):
        combined = visss_health.combine_check(
            [self.detail("a", "na", "nothing to check")]
        )
        self.assertEqual(combined["state"], "na")
        self.assertEqual(combined["message"], "nothing to check")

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
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["timestamp"], 123.0)
        self.assertEqual(result["checks"]["dhcp"]["state"], "ok")
        self.assertEqual(result["checks"]["nic_speed"]["state"], "fail")
        self.assertEqual(result["checks"]["ptp"]["state"], "fail")
        self.assertEqual(len(result["details"]), 3)

    def test_check_without_details_is_na(self):
        result = visss_health.build_result(123.0, [])
        for check in ("dhcp", "nic_speed", "ptp"):
            self.assertEqual(result["checks"][check]["state"], "na")


class CheckNicSpeedTest(unittest.TestCase):
    def test_env_error_gives_na(self):
        details = visss_health.check_nic_speed({}, env_error="permission denied")
        self.assertEqual(details[0]["state"], "na")

    def test_no_speed_keys_gives_na(self):
        details = visss_health.check_nic_speed({"LEADER_NIC_VISSS": "enp4s0"})
        self.assertEqual(details[0]["state"], "na")

    def test_speed_key_without_nic_fails(self):
        details = visss_health.check_nic_speed({"LEADER_NIC_VISSS_SPEED": "5000"})
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("LEADER_NIC_VISSS is not defined", details[0]["message"])

    def test_non_integer_speed_fails(self):
        details = visss_health.check_nic_speed(
            {"LEADER_NIC_VISSS": "enp4s0", "LEADER_NIC_VISSS_SPEED": "fast"}
        )
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("not an integer", details[0]["message"])

    def _with_sysfs(self, operstate, speed):
        def fake_read_sysfs(path):
            if path.endswith("/operstate"):
                return operstate
            if path.endswith("/speed"):
                return speed
            return None

        with mock.patch.object(visss_health, "read_sysfs", side_effect=fake_read_sysfs):
            return visss_health.check_nic_speed(
                {"LEADER_NIC_VISSS": "enp4s0", "LEADER_NIC_VISSS_SPEED": "5000"}
            )

    def test_healthy_nic_is_ok(self):
        details = self._with_sysfs("up", "5000")
        self.assertEqual(details[0]["state"], "ok")
        self.assertEqual(details[0]["name"], "LEADER_NIC_VISSS (enp4s0)")
        self.assertEqual(details[0]["message"], "5000 Mb/s")

    def test_degraded_speed_fails_with_the_contract_message(self):
        combined = visss_health.combine_check(self._with_sysfs("up", "1000"))
        self.assertEqual(combined["state"], "fail")
        self.assertEqual(
            combined["message"], "LEADER_NIC_VISSS (enp4s0): 1000 Mb/s, expected 5000"
        )

    def test_missing_nic_fails(self):
        details = self._with_sysfs(None, None)
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("does not exist", details[0]["message"])

    def test_down_nic_fails(self):
        details = self._with_sysfs("down", "-1")
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("is down, expected up", details[0]["message"])

    def test_unreadable_speed_fails(self):
        details = self._with_sysfs("up", "Invalid argument")
        self.assertEqual(details[0]["state"], "fail")
        self.assertIn("speed unreadable", details[0]["message"])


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


if __name__ == "__main__":
    unittest.main()
