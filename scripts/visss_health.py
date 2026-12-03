#!/usr/bin/env python3
"""VISSS health check: camera visible, DHCP server, camera-NIC link speed, PTP.

Runs as a systemd oneshot as user visss (visss_health.timer fires it every 60 s; no root needed,
the systemd-journal group gives read access to the PTP journal) and writes the result to
/run/visss/health.json - the only interface to the GUI (which colours four status fields with
it) and to anything else that wants to react (statusReport.sh, notifications, ...). It must not
import anything from the launcher and must never crash: every external command runs through
run_cmd() with a timeout, every check is wrapped in try/except, and an unexpected exception
becomes a "fail" detail instead of a traceback.

The written contract (state is exactly one of "ok", "warn", "fail", "na"; readers treat the file as
stale, i.e. checker broken, if "timestamp" is older than 180 s):

    {
      "version": 2,
      "timestamp": 1764500000.0,
      "hostname": "visss3-leader",
      "checks": {
        "camera":    {"state": "ok",   "message": "leader (enp4s0): Teledyne DALSA M2050 S1234567, IP 192.168.100.10"},
        "dhcp":      {"state": "ok",   "message": "isc-dhcp-server: active, listening on UDP 67"},
        "nic_speed": {"state": "fail", "message": "visss3_leader (enp4s0): 1000 Mb/s, expected 5000"},
        "ptp":       {"state": "na",   "message": "no visss_ptp_*/visss_sync_* units enabled"}
      },
      "details": [
        {"check": "nic_speed", "name": "visss3_leader (enp4s0)", "state": "fail",
         "message": "1000 Mb/s, expected 5000"}
      ]
    }

Several details are combined into one check: any fail -> fail (the check's message lists all
failing items, "; "-separated), else any warn -> warn, else any ok -> ok, else na. Each check
entry also carries "ok" and "total": the number of ok details and of ok+warn+fail details
(na details are not counted), e.g. {"state": "fail", "message": "...", "ok": 1, "total": 2} for
two cameras of which one fails. The GUI shows them as "CAMERA 1/2" when total > 1.

The camera check sends a GigE Vision discovery broadcast (GVCP, UDP port 3956) out of each
camera NIC - the same request lsgev and the vendor SDKs use, but without depending on either SDK,
so it works for Teledyne and Emergent alike. Cameras answer discovery at any time, also while
another application is streaming from them. It also catches a camera that fell back to a
link-local address because DHCP failed: it still answers, but its IP is outside the NIC's subnet.

Configuration sources - each value is set in exactly one place:
- NIC names: only in the env file (VISSS_INTERFACES.env); the PTP systemd units need them there,
  and resolve_interface() maps a camera's "interface" value (a variable name from that file -
  preferred - or a plain NIC name, which is used unchanged) to the actual NIC.
- Which cameras to look for (per camera "interface" and optional "serialnumber") and the
  expected NIC speed (per camera "nicSpeed") and the PTP offset limit (top-level
  "ptpMaxOffsetNs", default 10000): only in the deployment YAML - the file "configFile" in the
  settings file (--settings) points to, i.e. the same YAML the GUI has loaded (re-read on every
  run, so the checks follow whichever YAML the GUI currently has). The PTP checks themselves
  keep using the systemd units, which read the env file.

Usage:
    visss_health.py [--settings /home/visss/.visss.yaml]
                    [--env /home/visss/VISSS_INTERFACES.env] [--out /run/visss/health.json]
                    [--print]
"""

import argparse
import ipaddress
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import time
from typing import Dict, List, NamedTuple, Optional, Tuple

try:
    import yaml
except ImportError:  # keep the rest of the checks alive, see load_yaml_file()
    yaml = None

DEFAULT_ENV_FILE = "/home/visss/VISSS_INTERFACES.env"
DEFAULT_SETTINGS_FILE = "/home/visss/.visss.yaml"
DEFAULT_OUT_FILE = "/run/visss/health.json"
HEALTH_VERSION = 2
COMMAND_TIMEOUT = 10
# The PTP units log an rms/max offset summary every 60 s (phc2sys -u 60) or 64 s (ptp4l
# --summary_interval 6), older units an offset line every second; a last line much older than
# that means the daemon stopped reporting.
OFFSET_MAX_AGE = 150.0
DEFAULT_PTP_MAX_OFFSET_NS = 10000
DHCP_UNITS = ("isc-dhcp-server", "dnsmasq", "kea-dhcp4-server")
# All checks, in the order the GUI shows them (left to right).
CHECK_NAMES = ("camera", "dhcp", "nic_speed", "ptp")
# GigE Vision Control Protocol (GVCP) discovery, GigE Vision spec section "DISCOVERY":
# request = 8-byte header (key 0x42, flags, command 0x0002, length 0, request id); flags 0x11 =
# acknowledge required (0x01) + allow broadcast acknowledge (0x10), so a camera with an IP outside
# the NIC's subnet (e.g. link-local after a DHCP failure) still gets its answer through.
# ack = 8-byte header (status, answer 0x0003, length, ack id) + 248-byte payload laid out like
# the device's bootstrap registers 0x0000-0x00F7.
GVCP_PORT = 3956
GVCP_DISCOVERY_CMD = 0x0002
GVCP_DISCOVERY_ACK = 0x0003
GVCP_DISCOVERY_FLAGS = 0x11
GVCP_DISCOVERY_PAYLOAD = 0xF8
DISCOVERY_TIMEOUT = 1.0
# Matches the port state changes ptp4l logs in its -m output, e.g. (real line from visss01,
# journald -o short-unix; without -q in the unit every message is logged twice, with and without
# ptp4l's own prefix):
#   1795756827.911055 visss01 ptp4l[1367]: ptp4l[4290073.935]: port 1: LISTENING to MASTER on ANNOUNCE_RECEIPT_TIMEOUT_EXPIRES
PTP_STATE_PATTERN = re.compile(
    r" to (MASTER|SLAVE|PASSIVE|LISTENING|UNCALIBRATED|FAULTY|DISABLED|INITIALIZING)\b"
)
GRAND_MASTER_PATTERN = re.compile(r"assuming the grand master role")
# Matches the per-second offset report of phc2sys -m and of a ptp4l slave, e.g. (real line from
# visss01):
#   1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: enp6s0 sys offset        73 s2 freq  -18265 delay  15920
OFFSET_PATTERN = re.compile(r"offset\s+(-?\d+)\s+s(\d)")
# Matches the summary that replaces those lines with phc2sys -u N / ptp4l --summary_interval N:
# rms and max of |offset| over the summary window, e.g. (standard linuxptp output):
#   ... phc2sys[4579025.241]: enp6s0 rms   12 max   30 freq -18265 +/-   5 delay 15920 +/-  10
#   ... ptp4l[4579026.017]: rms   15 max   41 freq  -9940 +/-   7 delay  6487 +/-   3
SUMMARY_PATTERN = re.compile(r"\brms\s+(\d+)\s+max\s+(\d+)\s+freq\b")
# Port state each ptp4l unit type must be in.
EXPECTED_PORT_STATE = {"visss_ptp_master@": "MASTER", "visss_ptp_slave@": "SLAVE"}


def run_cmd(command: List[str]) -> Tuple[Optional[int], str, str]:
    """Run `command` (a list) with a timeout and captured output. Never raises.

    Returns (returncode, stdout, error): returncode is None when the command could not be run at
    all (missing binary, timeout, ...), in which case error says why.
    """
    try:
        proc = subprocess.run(
            command, timeout=COMMAND_TIMEOUT, capture_output=True, text=True
        )
    except FileNotFoundError:
        return None, "", "%s: command not found" % command[0]
    except subprocess.TimeoutExpired:
        return (
            None,
            "",
            "timed out after %d s: %s" % (COMMAND_TIMEOUT, " ".join(command)),
        )
    except Exception as exception:  # defensive: the script must never crash
        return None, "", "%s: %s" % (" ".join(command), exception)
    return proc.returncode, proc.stdout, proc.stderr


def parse_env_file(text: str) -> Dict[str, str]:
    """Parse simple KEY=VALUE lines, ignoring blank lines and # comments."""
    result: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def _warn(message: str) -> None:
    """One warning line to stderr (goes to the journal when run by systemd)."""
    print("visss_health: warning: %s" % message, file=sys.stderr)


def _load_env(env_path: str) -> Tuple[Dict[str, str], Optional[str]]:
    """Read and parse the env file: (env, None) on success, ({}, error) otherwise - with a
    warning printed, never an exception (the checks must survive a missing env file)."""
    try:
        with open(env_path) as handle:
            return parse_env_file(handle.read()), None
    except OSError as exception:
        _warn("cannot read %s: %s" % (env_path, exception))
        return {}, str(exception)


def resolve_interface(value: str, env_path: str = DEFAULT_ENV_FILE) -> str:
    """Return the NIC name to use for `value`: if `value` names a key in the env file, that
    key's value, otherwise `value` unchanged - so deployment YAMLs with plain NIC names
    (enp4s0) keep working. A missing env file or an unknown key is a warning, never an error.

    NOTE: a copy of this function lives in
    data-acquisition-emergent/launch_visss_data_acquisition.py (runCpp uses it when building
    the Teledyne --INTERFACE= argument). The two must not import each other (this script runs
    as root with the system python, the GUI as the user) - keep them in sync.
    """
    env, error = _load_env(env_path)
    if error is not None:
        return value  # _load_env() already warned about the unreadable file
    if value in env:
        return env[value]
    _warn("%r is not a variable in %s, using it as a NIC name" % (value, env_path))
    return value


def load_yaml_file(path: str) -> Tuple[Optional[object], Optional[str]]:
    """Load a YAML file: (data, None) on success, (None, error) otherwise. Needs PyYAML
    (python3-yaml); without it every YAML-dependent check degrades to na, see
    load_deployment()."""
    if yaml is None:
        return None, "PyYAML is not installed for the system python (python3-yaml)"
    try:
        with open(path) as handle:
            return yaml.safe_load(handle), None
    except (OSError, yaml.YAMLError) as exception:
        return None, str(exception)


def load_deployment_yaml(
    settings_path: str,
) -> Tuple[dict, str, Optional[Tuple[str, str]]]:
    """Load the settings file and the deployment YAML its configFile points to.

    Returns (deployment, config_path, problem); problem is None on success, otherwise a
    (state, message) tuple: ("na", ...) when there is no configuration to follow (settings file
    missing/unreadable/invalid, no configFile key in it) and ("fail", <the error>) when the
    configured deployment YAML cannot be read or is not a mapping.
    """
    settings, error = load_yaml_file(settings_path)
    if error is not None or not isinstance(settings, dict):
        return (
            {},
            "",
            (
                "na",
                "settings file %s missing, unreadable or invalid%s"
                % (settings_path, ": %s" % error if error else ""),
            ),
        )
    config_path = settings.get("configFile")
    if not config_path:
        return {}, "", ("na", "no configFile in %s" % settings_path)
    deployment, error = load_yaml_file(config_path)
    if error is not None:
        return {}, config_path, ("fail", "%s: %s" % (config_path, error))
    if not isinstance(deployment, dict):
        return {}, config_path, ("fail", "%s: not a YAML mapping" % config_path)
    return deployment, config_path, None


def load_camera_entries(
    settings_path: str,
) -> Tuple[List[dict], Optional[Tuple[str, str]]]:
    """Return (cameras, problem) for the camera check: every camera entry of the deployment
    YAML that has an `interface` key (nicSpeed is not needed here). problem is None, or a
    (state, message) tuple like load_deployment_yaml()'s, with ("na", ...) also when no camera
    has an interface key."""
    deployment, config_path, problem = load_deployment_yaml(settings_path)
    if problem is not None:
        return [], problem
    raw_cameras = deployment.get("camera")
    cameras = []
    if isinstance(raw_cameras, list):
        cameras = [
            camera
            for camera in raw_cameras
            if isinstance(camera, dict) and camera.get("interface") is not None
        ]
    if not cameras:
        return [], ("na", "no camera in %s has an interface key" % config_path)
    return cameras, None


def load_deployment(
    settings_path: str,
) -> Tuple[List[dict], int, Optional[Tuple[str, str]]]:
    """Load the settings file and the deployment YAML its configFile points to.

    Returns (cameras, ptp_max_offset_ns, problem):
    - cameras: every entry of the deployment YAML's camera list that has BOTH an `interface`
      and a `nicSpeed` key - the only ones the nic_speed check looks at;
    - ptp_max_offset_ns: the deployment YAML's top-level ptpMaxOffsetNs, or the default (also
      the fallback whenever the deployment YAML is not loadable);
    - problem: None, or a (state, message) tuple for the nic_speed check:
      ("na", ...) when there is no configuration to follow at all (settings file
      missing/unreadable/invalid, no configFile key in it) or no camera has both keys, and
      ("fail", <the error>) when the configured deployment YAML cannot be read or parsed.
    """
    cameras: List[dict] = []
    max_offset_ns = DEFAULT_PTP_MAX_OFFSET_NS
    deployment, config_path, problem = load_deployment_yaml(settings_path)
    if problem is not None:
        return cameras, max_offset_ns, problem
    try:
        max_offset_ns = int(deployment["ptpMaxOffsetNs"])
    except (KeyError, TypeError, ValueError):
        pass  # absent or invalid: keep the default
    raw_cameras = deployment.get("camera")
    if isinstance(raw_cameras, list):
        cameras = [
            camera
            for camera in raw_cameras
            if isinstance(camera, dict)
            and camera.get("interface") is not None
            and camera.get("nicSpeed") is not None
        ]
    if not cameras:
        return (
            cameras,
            max_offset_ns,
            (
                "na",
                "no camera in %s has both an interface and a nicSpeed key"
                % config_path,
            ),
        )
    return cameras, max_offset_ns, None


def parse_ptp4l_state(lines: List[str]) -> Optional[str]:
    """Return the last port state ptp4l logged, or None if it logged none.

    "assuming the grand master role" counts as MASTER (ptp4l logs it after e.g.
    "port 1: LISTENING to MASTER ...", but also on its own in some configs).
    """
    state = None
    for line in lines:
        match = PTP_STATE_PATTERN.search(line)
        if match:
            state = match.group(1)
        elif GRAND_MASTER_PATTERN.search(line):
            state = "MASTER"
    return state


class OffsetReport(NamedTuple):
    """Last offset report of a phc2sys or ptp4l-slave unit.

    offset_ns: the offset of a per-second line, or max |offset| of a summary line.
    servo_state: "s0"/"s1"/"s2" for a per-second line, None for a summary line (no state there).
    age: seconds since the line was written.
    rms_ns: rms of |offset| for a summary line, None for a per-second line.
    """

    offset_ns: int
    servo_state: Optional[str]
    age: float
    rms_ns: Optional[int] = None


def parse_offset(lines: List[str], now: float) -> Optional[OffsetReport]:
    """Return the last offset report (per-second line or summary line), or None.

    The first field of a journald "-o short-unix" line is the Unix timestamp; age is how long
    ago that line was written. Returns None if no line has both a parsable timestamp and an
    offset report.
    """
    for line in reversed(lines):
        summary = SUMMARY_PATTERN.search(line)
        single = None if summary else OFFSET_PATTERN.search(line)
        if not summary and not single:
            continue
        try:
            timestamp = float(line.split(None, 1)[0])
        except (ValueError, IndexError):
            continue
        age = max(0.0, now - timestamp)
        if summary:
            return OffsetReport(int(summary.group(2)), None, age, int(summary.group(1)))
        assert single is not None
        return OffsetReport(int(single.group(1)), "s%s" % single.group(2), age)
    return None


def make_detail(check: str, name: str, state: str, message: str) -> Dict[str, str]:
    """Build one details entry; state must be "ok", "warn", "fail" or "na"."""
    if state not in ("ok", "warn", "fail", "na"):
        raise ValueError("invalid state %r" % state)
    return {"check": check, "name": name, "state": state, "message": message}


def combine_check(details: List[Dict[str, str]]) -> Dict[str, object]:
    """Combine one check's details into its checks entry: any fail -> fail, else any warn ->
    warn, else any ok -> ok, else na. The message lists the failing items first ("; "-separated).
    "ok"/"total" count the ok and the ok+warn+fail details (na details are not counted).
    """
    failures = [detail for detail in details if detail["state"] == "fail"]
    warnings = [detail for detail in details if detail["state"] == "warn"]
    successes = [detail for detail in details if detail["state"] == "ok"]
    counts = {
        "ok": len(successes),
        "total": len(successes) + len(warnings) + len(failures),
    }
    if failures:
        return {
            "state": "fail",
            "message": "; ".join(
                "%s: %s" % (detail["name"], detail["message"]) for detail in failures
            ),
            **counts,
        }
    if warnings:
        return {
            "state": "warn",
            "message": "; ".join(
                "%s: %s" % (detail["name"], detail["message"]) for detail in warnings
            ),
            **counts,
        }
    if successes:
        return {
            "state": "ok",
            "message": "; ".join(
                "%s: %s" % (detail["name"], detail["message"]) for detail in successes
            ),
            **counts,
        }
    return {
        "state": "na",
        "message": "; ".join(detail["message"] for detail in details),
        **counts,
    }


def check_dhcp() -> List[Dict[str, str]]:
    """One detail per enabled DHCP server unit: active and actually listening on UDP 67?"""
    configured = []
    for unit in DHCP_UNITS:
        returncode, stdout, _ = run_cmd(["systemctl", "is-enabled", unit])
        if returncode == 0 and stdout.strip() == "enabled":
            configured.append(unit)
    if not configured:
        return [
            make_detail(
                "dhcp",
                "dhcp",
                "na",
                "no dhcp server unit enabled (%s)" % ", ".join(DHCP_UNITS),
            )
        ]
    details = []
    for unit in configured:
        returncode, stdout, stderr = run_cmd(["systemctl", "is-active", unit])
        active = returncode == 0 and stdout.strip() == "active"
        ss_code, ss_stdout, ss_error = run_cmd(["ss", "-Hlun", "sport = :67"])
        if ss_code is None:
            listening = False
            listening_problem = ss_error
        else:
            listening = ss_stdout.strip() != ""
            listening_problem = "nothing listens on UDP port 67"
        if active and listening:
            details.append(
                make_detail("dhcp", unit, "ok", "active, listening on UDP 67")
            )
        elif not active:
            details.append(
                make_detail(
                    "dhcp",
                    unit,
                    "fail",
                    "not active (systemctl is-active: %s)"
                    % (stdout.strip() or stderr.strip() or "unknown"),
                )
            )
        else:
            details.append(
                make_detail("dhcp", unit, "fail", "active but %s" % listening_problem)
            )
    return details


def read_sysfs(path: str) -> Optional[str]:
    """Return the stripped content of a sysfs file, or None if it cannot be read."""
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


# Standard NIC link rates in Mb/s, ascending. If a camera's expected speed ("nicSpeed") is in
# this list, exactly one step down is a "warn" (the GUI shows yellow) - e.g. 2500 Mb/s while
# 5000 is desired - and anything lower is a "fail". An expected speed outside the list keeps the
# old behaviour: anything below it is a "fail".
NIC_SPEED_STEPS = (1000, 2500, 5000, 10000)


def one_step_down(expected: int) -> Optional[int]:
    """Return the next lower standard NIC speed below `expected` (see NIC_SPEED_STEPS), or None
    if `expected` is not a standard speed (then every lower speed is a plain "fail")."""
    if expected in NIC_SPEED_STEPS:
        index = NIC_SPEED_STEPS.index(expected)
        return NIC_SPEED_STEPS[index - 1] if index else None
    return None


def check_nic_speed(
    cameras: List[dict], env_path: str = DEFAULT_ENV_FILE
) -> List[Dict[str, str]]:
    """One detail per camera that has both `interface` and `nicSpeed` in the deployment YAML:
    the resolved NIC exists, is up, and negotiated at least nicSpeed. `interface` may be a
    variable name from the env file (preferred) or a plain NIC name (see
    resolve_interface()). One standard step below nicSpeed (see NIC_SPEED_STEPS) is a "warn",
    anything lower a "fail"."""
    env, _ = _load_env(env_path)
    details = []
    for camera in cameras:
        value = str(camera.get("interface", ""))
        try:
            expected = int(camera["nicSpeed"])
        except (TypeError, ValueError):
            details.append(
                make_detail(
                    "nic_speed",
                    str(camera.get("name") or value),
                    "fail",
                    "nicSpeed=%r is not an integer" % (camera.get("nicSpeed"),),
                )
            )
            continue
        from_variable = value in env
        nic = resolve_interface(value, env_path)
        label = str(camera.get("name") or value)
        name = label if label == nic else "%s (%s)" % (label, nic)
        operstate = read_sysfs("/sys/class/net/%s/operstate" % nic)
        if operstate is None:
            if from_variable:
                message = "interface %s (from %s) not found" % (nic, value)
            else:
                message = "interface %s not found" % nic
            details.append(make_detail("nic_speed", name, "fail", message))
            continue
        if operstate != "up":
            details.append(
                make_detail(
                    "nic_speed",
                    name,
                    "fail",
                    "%s is %s, expected up" % (nic, operstate or "unknown"),
                )
            )
            continue
        speed_text = read_sysfs("/sys/class/net/%s/speed" % nic)
        try:
            speed = int(speed_text)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            details.append(
                make_detail(
                    "nic_speed",
                    name,
                    "fail",
                    "%s: speed unreadable (%s)" % (nic, speed_text or "no value"),
                )
            )
            continue
        step_down = one_step_down(expected)
        if speed >= expected:
            details.append(make_detail("nic_speed", name, "ok", "%d Mb/s" % speed))
        elif step_down is not None and speed >= step_down:
            details.append(
                make_detail(
                    "nic_speed",
                    name,
                    "warn",
                    "%d Mb/s, expected %d (one step down)" % (speed, expected),
                )
            )
        else:
            details.append(
                make_detail(
                    "nic_speed",
                    name,
                    "fail",
                    "%d Mb/s, expected %d" % (speed, expected),
                )
            )
    return details


def build_discovery_packet(request_id: int) -> bytes:
    """Return a GVCP DISCOVERY_CMD packet (see the GVCP_* constants)."""
    return struct.pack(
        ">BBHHH", 0x42, GVCP_DISCOVERY_FLAGS, GVCP_DISCOVERY_CMD, 0, request_id & 0xFFFF
    )


def _gvcp_string(raw: bytes) -> str:
    """Decode a zero-padded ASCII field of a discovery ack."""
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def parse_discovery_ack(data: bytes) -> Optional[Dict[str, str]]:
    """Parse a GVCP DISCOVERY_ACK. Returns None if `data` is not a successful discovery ack,
    else a dict with ip, mac, manufacturer, model, serial and user_name."""
    if len(data) < 8 + GVCP_DISCOVERY_PAYLOAD:
        return None
    status, answer, _, _ = struct.unpack(">HHHH", data[:8])
    if status != 0 or answer != GVCP_DISCOVERY_ACK:
        return None
    payload = data[8 : 8 + GVCP_DISCOVERY_PAYLOAD]
    return {
        "ip": socket.inet_ntoa(payload[0x24:0x28]),
        "mac": ":".join("%02x" % byte for byte in payload[0x0A:0x10]),
        "manufacturer": _gvcp_string(payload[0x48:0x68]),
        "model": _gvcp_string(payload[0x68:0x88]),
        "serial": _gvcp_string(payload[0xD8:0xE8]),
        "user_name": _gvcp_string(payload[0xE8:0xF8]),
    }


def discover_cameras(
    nic: str, timeout: float = DISCOVERY_TIMEOUT
) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """Broadcast one GVCP discovery request out of `nic` and collect the answers for `timeout`
    seconds. Returns (devices, error); error is None on success (devices may still be empty).
    Needs root (SO_BINDTODEVICE)."""
    devices: List[Dict[str, str]] = []
    request_id = int(time.time()) & 0xFFFF or 1
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, nic.encode())
            sock.bind(("", 0))
            sock.sendto(
                build_discovery_packet(request_id), ("255.255.255.255", GVCP_PORT)
            )
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                readable, _, _ = select.select([sock], [], [], remaining)
                if not readable:
                    break
                data, _ = sock.recvfrom(2048)
                device = parse_discovery_ack(data)
                if device is not None and device not in devices:
                    devices.append(device)
    except OSError as exception:
        return devices, "discovery on %s failed: %s" % (nic, exception)
    return devices, None


def parse_ip_addr(text: str) -> List[ipaddress.IPv4Interface]:
    """Parse `ip -4 -o addr show dev NIC` output into the NIC's IPv4 interfaces."""
    interfaces = []
    for match in re.finditer(r"\binet (\d+\.\d+\.\d+\.\d+/\d+)", text):
        interfaces.append(ipaddress.IPv4Interface(match.group(1)))
    return interfaces


def _same_serial(expected: object, seen: str) -> bool:
    """Compare serial numbers case-insensitively and ignoring leading zeros."""
    a = str(expected).strip().lower().lstrip("0")
    b = seen.strip().lower().lstrip("0")
    return a != "" and a == b


def _describe(device: Dict[str, str]) -> str:
    return " ".join(
        part
        for part in (device["manufacturer"], device["model"], device["serial"])
        if part
    )


def evaluate_cameras(
    cameras: List[dict],
    nic: str,
    name_suffix: str,
    devices: List[Dict[str, str]],
    networks: List[ipaddress.IPv4Interface],
) -> List[Dict[str, str]]:
    """One camera detail per camera entry on `nic`, given the discovery answers on that NIC and
    the NIC's IPv4 addresses. A camera with a serialnumber must be among the answers; one
    without needs at least one answer. Its IP must be inside one of the NIC's subnets.
    """
    details = []
    seen = ", ".join(
        "%s (%s)" % (device["serial"] or "?", device["ip"]) for device in devices
    )
    for camera in cameras:
        label = str(camera.get("name") or camera.get("interface"))
        name = "%s%s" % (label, name_suffix)
        expected = camera.get("serialnumber")
        if expected is not None and str(expected).strip():
            matches = [d for d in devices if _same_serial(expected, d["serial"])]
        else:
            matches = devices[:1]
        if not matches:
            if not devices:
                message = "no camera answered GigE Vision discovery on %s" % nic
            else:
                message = "serial %s not found on %s (seen: %s)" % (expected, nic, seen)
            details.append(make_detail("camera", name, "fail", message))
            continue
        device = matches[0]
        address = ipaddress.IPv4Address(device["ip"])
        if not any(address in network.network for network in networks):
            subnets = ", ".join(str(network.network) for network in networks) or "none"
            details.append(
                make_detail(
                    "camera",
                    name,
                    "fail",
                    "%s visible but its IP %s is outside %s's subnet (%s), DHCP problem?"
                    % (_describe(device), device["ip"], nic, subnets),
                )
            )
            continue
        details.append(
            make_detail(
                "camera",
                name,
                "ok",
                "%s, IP %s" % (_describe(device), device["ip"]),
            )
        )
    return details


def check_camera(
    cameras: List[dict], env_path: str = DEFAULT_ENV_FILE
) -> List[Dict[str, str]]:
    """Camera details for every camera entry with an `interface` key: one discovery per NIC,
    then evaluate_cameras() per NIC. A camera whose serialnumber answers on a different camera
    NIC than the one configured for it is downgraded from fail to warn (see
    _downgrade_misplaced_cameras())."""
    env, _ = _load_env(env_path)
    by_nic: Dict[str, List[dict]] = {}
    labels: Dict[str, str] = {}
    for camera in cameras:
        value = str(camera.get("interface"))
        nic = resolve_interface(value, env_path)
        by_nic.setdefault(nic, []).append(camera)
        labels[nic] = value if value in env else ""
    devices_by_nic: Dict[str, List[dict]] = {}
    details = []
    for nic, nic_cameras in by_nic.items():
        suffix = " (%s)" % nic
        if read_sysfs("/sys/class/net/%s/operstate" % nic) is None:
            source = " (from %s)" % labels[nic] if labels[nic] else ""
            for camera in nic_cameras:
                details.append(
                    make_detail(
                        "camera",
                        "%s%s" % (camera.get("name") or nic, suffix),
                        "fail",
                        "interface %s%s not found" % (nic, source),
                    )
                )
            continue
        returncode, stdout, error = run_cmd(
            ["ip", "-4", "-o", "addr", "show", "dev", nic]
        )
        networks = parse_ip_addr(stdout) if returncode == 0 else []
        devices, error = discover_cameras(nic)
        devices_by_nic[nic] = devices
        if error is not None and not devices:
            for camera in nic_cameras:
                details.append(
                    make_detail(
                        "camera",
                        "%s%s" % (camera.get("name") or nic, suffix),
                        "fail",
                        error,
                    )
                )
            continue
        details.extend(evaluate_cameras(nic_cameras, nic, suffix, devices, networks))
    return _downgrade_misplaced_cameras(details, by_nic, devices_by_nic)


def _downgrade_misplaced_cameras(
    details: List[Dict[str, str]],
    cameras_by_nic: Dict[str, List[dict]],
    devices_by_nic: Dict[str, List[dict]],
) -> List[Dict[str, str]]:
    """Downgrade a camera's fail to warn when its serialnumber answers on a different camera
    NIC than the one configured for it: the acquisition opens cameras by serial on any camera
    NIC, so swapped cables keep recording - the red 'camera lost' would be a false alarm. The
    warn points at the fix (put the cable back or update the YAML). Cameras without a
    serialnumber cannot be told apart and keep their fail."""
    for nic, nic_cameras in cameras_by_nic.items():
        for camera in nic_cameras:
            expected = str(camera.get("serialnumber") or "").strip()
            if not expected:
                continue
            elsewhere = sorted(
                other
                for other, devices in devices_by_nic.items()
                if other != nic
                and any(_same_serial(expected, device["serial"]) for device in devices)
            )
            if not elsewhere:
                continue
            name = "%s (%s)" % (
                str(camera.get("name") or camera.get("interface")),
                nic,
            )
            message = (
                "found on %s, expected on %s - swap the cable back or update this camera's"
                " interface in the deployment YAML (recording is not affected)"
                % (", ".join(elsewhere), nic)
            )
            for index, detail in enumerate(details):
                if detail["name"] == name and detail["state"] == "fail":
                    details[index] = make_detail("camera", name, "warn", message)
                    break
    return details


UNIT_PROPERTIES = ("Id", "UnitFileState", "ActiveState", "InvocationID")


def parse_systemctl_show(text: str) -> Dict[str, Dict[str, str]]:
    """Parse `systemctl show -p ... unit...` output (one Key=Value block per unit, blocks
    separated by empty lines) into {unit Id: {key: value}}."""
    units: Dict[str, Dict[str, str]] = {}
    for block in text.split("\n\n"):
        properties = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                properties[key.strip()] = value.strip()
        if properties.get("Id"):
            units[properties["Id"]] = properties
    return units


def enabled_ptp_units() -> Dict[str, Dict[str, str]]:
    """Return {unit: properties} of the enabled visss_ptp_*/visss_sync_* service units - two
    systemctl calls in total, however many units there are."""
    returncode, stdout, _ = run_cmd(
        [
            "systemctl",
            "list-units",
            "visss_ptp_*",
            "visss_sync_*",
            "--all",
            "--no-legend",
            "--plain",
        ]
    )
    if returncode != 0:
        return {}
    names = []
    for line in stdout.splitlines():
        fields = line.split()
        if fields and fields[0].endswith(".service"):
            names.append(fields[0])
    if not names:
        return {}
    returncode, stdout, _ = run_cmd(
        ["systemctl", "show", "-p", ",".join(UNIT_PROPERTIES), "--no-pager"] + names
    )
    if returncode != 0:
        return {}
    return {
        unit: properties
        for unit, properties in parse_systemctl_show(stdout).items()
        if properties.get("UnitFileState") == "enabled"
    }


def unit_journal_lines(
    unit: str, invocation: Optional[str] = None
) -> Optional[List[str]]:
    """Return journald lines of one run of the unit (its InvocationID) or, with invocation None,
    of its whole retained journal; None if unreadable."""
    if invocation is not None:
        command = ["journalctl", "_SYSTEMD_INVOCATION_ID=%s" % invocation]
    else:
        command = ["journalctl", "-u", unit]
    command += ["-o", "short-unix", "-n", "300", "--no-pager"]
    returncode, journal, _ = run_cmd(command)
    if returncode != 0:
        return None
    return journal.splitlines()


def expected_port_state(unit: str) -> Optional[str]:
    """Port state a ptp4l unit must be in, or None for a phc2sys unit."""
    for prefix, state in EXPECTED_PORT_STATE.items():
        if unit.startswith(prefix):
            return state
    return None


def check_port_state(unit: str, lines: List[str], expected: str) -> Dict[str, str]:
    """Detail for a ptp4l unit's last logged port state."""
    state = parse_ptp4l_state(lines)
    from_current_run = state is not None
    if state is None:
        # The current run's startup lines may have been rotated out of the journal (these units
        # run for months; a stable ptp4l logs no new state lines). Fall back to the last state
        # line the unit ever logged: any later state change would be more recent - and thus
        # retained.
        state = parse_ptp4l_state(unit_journal_lines(unit) or [])
    if state == expected:
        message = "port state %s" % state
        if not from_current_run:
            message += " (last logged state, current run's lines rotated away)"
        return make_detail("ptp", unit, "ok", message)
    if state is None:
        # A port that changed state logs it, so within journal retention a broken port always
        # leaves a line. No line at all means the unit has been in the same (unverifiable) state
        # since before the journal's retention window - report na rather than a permanent false
        # alarm on a healthy unit.
        return make_detail(
            "ptp",
            unit,
            "na",
            "active, but no port state line in the retained journal "
            "(cannot verify the port state)",
        )
    return make_detail(
        "ptp",
        unit,
        "fail",
        "last port state is %s, not %s (line: %s)"
        % (state, expected, last_line_matching(lines, PTP_STATE_PATTERN)),
    )


def check_offset(
    unit: str, lines: List[str], now: float, max_offset_ns: int
) -> Dict[str, str]:
    """Detail for the last offset report of a phc2sys or ptp4l-slave unit."""
    report = parse_offset(lines, now)
    if report is None:
        return make_detail(
            "ptp",
            unit,
            "fail",
            "active but no offset line in its current run's journal",
        )
    if report.servo_state is None:
        what = "max offset %d ns (rms %d ns) over the last summary window" % (
            report.offset_ns,
            report.rms_ns or 0,
        )
    else:
        what = "offset %d ns, state %s" % (report.offset_ns, report.servo_state)
    if report.age > OFFSET_MAX_AGE:
        return make_detail(
            "ptp",
            unit,
            "fail",
            "last offset report is %.0f s old (%s)" % (report.age, what),
        )
    if report.servo_state is not None and report.servo_state != "s2":
        return make_detail("ptp", unit, "fail", "%s: servo not locked (s2)" % what)
    if abs(report.offset_ns) > max_offset_ns:
        return make_detail(
            "ptp", unit, "fail", "%s exceeds the limit of %d ns" % (what, max_offset_ns)
        )
    return make_detail("ptp", unit, "ok", what)


def check_ptp(max_offset_ns: int) -> List[Dict[str, str]]:
    """One or two details per enabled visss_ptp_*/visss_sync_* unit: active, and its current
    run's journal shows the expected port state (ptp4l) and/or a small enough offset (phc2sys
    and ptp4l slave)."""
    units = enabled_ptp_units()
    if not units:
        return [
            make_detail("ptp", "ptp", "na", "no visss_ptp_*/visss_sync_* units enabled")
        ]
    details = []
    now = time.time()
    for unit in sorted(units):
        properties = units[unit]
        active_state = properties.get("ActiveState") or "unknown"
        if active_state != "active":
            details.append(
                make_detail(
                    "ptp", unit, "fail", "not active (ActiveState: %s)" % active_state
                )
            )
            continue
        invocation = properties.get("InvocationID", "")
        lines = unit_journal_lines(unit, invocation) if invocation else None
        if lines is None:
            details.append(
                make_detail(
                    "ptp",
                    unit,
                    "fail",
                    "active but its current run's journal is unreadable",
                )
            )
            continue
        expected = expected_port_state(unit)
        if expected is not None:
            details.append(check_port_state(unit, lines, expected))
        if not unit.startswith("visss_ptp_master@"):
            # visss_ptp_slave@* and the phc2sys visss_sync_* units report offsets.
            details.append(check_offset(unit, lines, now, max_offset_ns))
    return details


def last_line_matching(lines: List[str], pattern: "re.Pattern[str]") -> str:
    """Return the last line matching `pattern`, or an empty string."""
    for line in reversed(lines):
        if pattern.search(line):
            return line
    return ""


def collect(
    cameras: List[dict],
    nic_problem: Optional[Tuple[str, str]],
    max_offset_ns: int,
    env_path: str,
    discovery_cameras: Optional[List[dict]] = None,
    camera_problem: Optional[Tuple[str, str]] = ("na", "not configured"),
) -> Tuple[float, List[Dict[str, str]]]:
    """Run all checks, returning (timestamp, details). An exception in a check becomes a fail
    detail instead of a crash. nic_problem is load_deployment()'s (state, message) for the
    nic_speed check when the configuration itself is the problem (na/fail), else None;
    discovery_cameras/camera_problem are the same from load_camera_entries() for the camera
    check.
    """
    now = time.time()

    def _camera():
        if camera_problem is not None:
            state, message = camera_problem
            return [make_detail("camera", "camera", state, message)]
        return check_camera(discovery_cameras or [], env_path)

    def _nic():
        if nic_problem is not None:
            state, message = nic_problem
            return [make_detail("nic_speed", "nic_speed", state, message)]
        return check_nic_speed(cameras, env_path)

    checks = (
        ("camera", _camera),
        ("dhcp", check_dhcp),
        ("nic_speed", _nic),
        ("ptp", lambda: check_ptp(max_offset_ns)),
    )
    details: List[Dict[str, str]] = []
    for check, function in checks:
        try:
            details.extend(function())
        except Exception as exception:  # the script must never crash
            details.append(
                make_detail(check, check, "fail", "unexpected error: %s" % exception)
            )
    return now, details


def build_result(now: float, details: List[Dict[str, str]]) -> Dict[str, object]:
    """Group the details into the final document (see the module docstring)."""
    checks = {}
    for check in CHECK_NAMES:
        check_details = [detail for detail in details if detail["check"] == check]
        if check_details:
            checks[check] = combine_check(check_details)
        else:
            checks[check] = {
                "state": "na",
                "message": "not checked",
                "ok": 0,
                "total": 0,
            }
    return {
        "version": HEALTH_VERSION,
        "timestamp": now,
        "hostname": socket.gethostname(),
        "checks": checks,
        "details": details,
    }


def load_previous(path: str) -> Optional[Dict[str, object]]:
    """Return the previously written document, or None if missing/unparsable."""
    try:
        with open(path) as handle:
            previous = json.load(handle)
    except (OSError, ValueError):
        return None
    return previous if isinstance(previous, dict) else None


def write_result(path: str, result: Dict[str, object]) -> None:
    """Write the document atomically (tmp file in the same directory, then os.replace), 0644."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(result, handle, indent=2)
        handle.write("\n")
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def print_state_changes(
    previous: Optional[Dict[str, object]], result: Dict[str, object]
) -> None:
    """Print one line per check whose state changed since the previous run (goes to the
    journal). Prints nothing if there is no previous file, and nothing else ever."""
    if previous is None:
        return
    previous_checks = previous.get("checks")
    if not isinstance(previous_checks, dict):
        return
    for check in CHECK_NAMES:
        old = previous_checks.get(check)
        new = result["checks"].get(check)
        if not isinstance(old, dict) or not isinstance(new, dict):
            continue
        if old.get("state") != new["state"]:
            print(
                "visss_health: %s %s -> %s: %s"
                % (check, old.get("state"), new["state"], new["message"])
            )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="VISSS health check: camera visible, DHCP server, NIC link speed, PTP."
    )
    parser.add_argument(
        "--settings",
        default=DEFAULT_SETTINGS_FILE,
        help=(
            "GUI settings file whose configFile key points at the deployment YAML"
            " (default: %(default)s)"
        ),
    )
    parser.add_argument(
        "--env",
        default=DEFAULT_ENV_FILE,
        help="interface env file (default: %(default)s)",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUT_FILE,
        help="output JSON file (default: %(default)s)",
    )
    parser.add_argument(
        "--print",
        dest="print_json",
        action="store_true",
        help="print the JSON to stdout instead of writing the file",
    )
    args = parser.parse_args(argv)

    cameras, max_offset_ns, nic_problem = load_deployment(args.settings)
    discovery_cameras, camera_problem = load_camera_entries(args.settings)
    now, details = collect(
        cameras,
        nic_problem,
        max_offset_ns,
        args.env,
        discovery_cameras,
        camera_problem,
    )
    result = build_result(now, details)

    if args.print_json:
        print(json.dumps(result, indent=2))
        return 0

    previous = load_previous(args.out)
    try:
        write_result(args.out, result)
    except OSError as exception:
        print(
            "visss_health: cannot write %s: %s" % (args.out, exception), file=sys.stderr
        )
        return 1
    print_state_changes(previous, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
