#!/usr/bin/env python3
"""VISSS health check: DHCP server, camera-NIC link speed, PTP.

Runs as a root systemd oneshot (visss_health.timer fires it every 60 s) and writes the result to
/run/visss/health.json - the only interface to the GUI (which colours three status fields with
it) and to anything else that wants to react (statusReport.sh, notifications, ...). It must not
import anything from the launcher and must never crash: every external command runs through
run_cmd() with a timeout, every check is wrapped in try/except, and an unexpected exception
becomes a "fail" detail instead of a traceback.

The written contract (state is exactly one of "ok", "fail", "na"; readers treat the file as
stale, i.e. checker broken, if "timestamp" is older than 180 s):

    {
      "version": 1,
      "timestamp": 1764500000.0,
      "hostname": "visss3-leader",
      "checks": {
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
failing items, "; "-separated), else any ok -> ok, else na.

Configuration sources - each value is set in exactly one place:
- NIC names: only in the env file (VISSS_INTERFACES.env); the PTP systemd units need them there,
  and resolve_interface() maps a camera's "interface" value (a variable name from that file -
  preferred - or a plain NIC name, which is used unchanged) to the actual NIC.
- Expected NIC speed (per camera "nicSpeed") and the PTP offset limit (top-level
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
import json
import os
import re
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

try:
    import yaml
except ImportError:  # keep the rest of the checks alive, see load_yaml_file()
    yaml = None

DEFAULT_ENV_FILE = "/home/visss/VISSS_INTERFACES.env"
DEFAULT_SETTINGS_FILE = "/home/visss/.visss.yaml"
DEFAULT_OUT_FILE = "/run/visss/health.json"
HEALTH_VERSION = 1
COMMAND_TIMEOUT = 10
# phc2sys/ptp4l print their offset line about once a second; a much older last line means the
# daemon stopped reporting.
OFFSET_MAX_AGE = 30.0
DEFAULT_PTP_MAX_OFFSET_NS = 10000
DHCP_UNITS = ("isc-dhcp-server", "dnsmasq", "kea-dhcp4-server")
# Matches the port state changes ptp4l logs in its -m output, e.g. (real line from visss01,
# journald -o short-unix; every message is logged twice, with and without ptp4l's own prefix):
#   1795756827.911055 visss01 ptp4l[1367]: ptp4l[4290073.935]: port 1: LISTENING to MASTER on ANNOUNCE_RECEIPT_TIMEOUT_EXPIRES
PTP_STATE_PATTERN = re.compile(
    r" to (MASTER|SLAVE|PASSIVE|LISTENING|UNCALIBRATED|FAULTY|DISABLED|INITIALIZING)\b"
)
GRAND_MASTER_PATTERN = re.compile(r"assuming the grand master role")
# Matches the per-second offset report of phc2sys -m and of a ptp4l slave, e.g. (real line from
# visss01):
#   1796045779.216915 visss01 phc2sys[1377]: phc2sys[4579025.241]: enp6s0 sys offset        73 s2 freq  -18265 delay  15920
OFFSET_PATTERN = re.compile(r"offset\s+(-?\d+)\s+s(\d)")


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
    settings, error = load_yaml_file(settings_path)
    if error is not None or not isinstance(settings, dict):
        return (
            cameras,
            max_offset_ns,
            (
                "na",
                "settings file %s missing, unreadable or invalid%s"
                % (settings_path, ": %s" % error if error else ""),
            ),
        )
    config_path = settings.get("configFile")
    if not config_path:
        return cameras, max_offset_ns, ("na", "no configFile in %s" % settings_path)
    deployment, error = load_yaml_file(config_path)
    if error is not None:
        return cameras, max_offset_ns, ("fail", "%s: %s" % (config_path, error))
    if not isinstance(deployment, dict):
        return cameras, max_offset_ns, ("fail", "%s: not a YAML mapping" % config_path)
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


def parse_offset(lines: List[str], now: float) -> Optional[Tuple[int, str, float]]:
    """Return (offset_ns, servo_state, age_s) from the last offset line, or None.

    The first field of a journald "-o short-unix" line is the Unix timestamp; age_s is how long
    ago that line was written. Returns None if no line has both a parsable timestamp and an
    offset report.
    """
    for line in reversed(lines):
        match = OFFSET_PATTERN.search(line)
        if not match:
            continue
        try:
            timestamp = float(line.split(None, 1)[0])
        except (ValueError, IndexError):
            continue
        offset_ns = int(match.group(1))
        servo_state = "s%s" % match.group(2)
        return offset_ns, servo_state, max(0.0, now - timestamp)
    return None


def make_detail(check: str, name: str, state: str, message: str) -> Dict[str, str]:
    """Build one details entry; state must be "ok", "fail" or "na"."""
    if state not in ("ok", "fail", "na"):
        raise ValueError("invalid state %r" % state)
    return {"check": check, "name": name, "state": state, "message": message}


def combine_check(details: List[Dict[str, str]]) -> Dict[str, str]:
    """Combine one check's details into its checks entry: any fail -> fail, else any ok -> ok,
    else na. The message lists the failing items first ("; "-separated)."""
    failures = [detail for detail in details if detail["state"] == "fail"]
    if failures:
        return {
            "state": "fail",
            "message": "; ".join(
                "%s: %s" % (detail["name"], detail["message"]) for detail in failures
            ),
        }
    successes = [detail for detail in details if detail["state"] == "ok"]
    if successes:
        return {
            "state": "ok",
            "message": "; ".join(
                "%s: %s" % (detail["name"], detail["message"]) for detail in successes
            ),
        }
    return {
        "state": "na",
        "message": "; ".join(detail["message"] for detail in details),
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


def check_nic_speed(
    cameras: List[dict], env_path: str = DEFAULT_ENV_FILE
) -> List[Dict[str, str]]:
    """One detail per camera that has both `interface` and `nicSpeed` in the deployment YAML:
    the resolved NIC exists, is up, and negotiated at least nicSpeed. `interface` may be a
    variable name from the env file (preferred) or a plain NIC name (see
    resolve_interface())."""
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
        if speed < expected:
            details.append(
                make_detail(
                    "nic_speed",
                    name,
                    "fail",
                    "%d Mb/s, expected %d" % (speed, expected),
                )
            )
        else:
            details.append(make_detail("nic_speed", name, "ok", "%d Mb/s" % speed))
    return details


def enabled_ptp_units() -> List[str]:
    """Return the enabled visss_ptp_*/visss_sync_* service units."""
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
        return []
    units = []
    for line in stdout.splitlines():
        fields = line.split()
        if not fields or not fields[0].endswith(".service"):
            continue
        unit = fields[0]
        unit_code, unit_stdout, _ = run_cmd(["systemctl", "is-enabled", unit])
        if unit_code == 0 and unit_stdout.strip() == "enabled":
            units.append(unit)
    return units


def unit_journal_lines(unit: str, current_run_only: bool = True) -> Optional[List[str]]:
    """Return journald lines of the unit's current run only (default), or of its whole retained
    journal; None if unreadable."""
    if current_run_only:
        returncode, invocation, _ = run_cmd(
            ["systemctl", "show", "-p", "InvocationID", "--value", unit]
        )
        if returncode != 0 or not invocation.strip():
            return None
        command = ["journalctl", "_SYSTEMD_INVOCATION_ID=%s" % invocation.strip()]
    else:
        command = ["journalctl", "-u", unit]
    command += ["-o", "short-unix", "-n", "300", "--no-pager"]
    returncode, journal, _ = run_cmd(command)
    if returncode != 0:
        return None
    return journal.splitlines()


def check_ptp(max_offset_ns: int) -> List[Dict[str, str]]:
    """One detail per enabled visss_ptp_*/visss_sync_* unit: active, and its current run's
    journal shows a healthy PTP state."""
    units = enabled_ptp_units()
    if not units:
        return [
            make_detail("ptp", "ptp", "na", "no visss_ptp_*/visss_sync_* units enabled")
        ]
    details = []
    now = time.time()
    for unit in units:
        returncode, stdout, stderr = run_cmd(["systemctl", "is-active", unit])
        active_state = stdout.strip() or stderr.strip() or "unknown"
        active = returncode == 0 and active_state == "active"
        lines = unit_journal_lines(unit)
        if not active:
            details.append(
                make_detail(
                    "ptp",
                    unit,
                    "fail",
                    "not active (systemctl is-active: %s)" % active_state,
                )
            )
            continue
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
        if unit.startswith("visss_ptp_master@"):
            state = parse_ptp4l_state(lines)
            from_current_run = state is not None
            if state is None:
                # The current run's startup lines may have been rotated out of the journal
                # (these units run for months; a stable master logs no new state lines). Fall
                # back to the last state line the unit ever logged: any later state change
                # would be more recent - and thus retained.
                fallback = unit_journal_lines(unit, current_run_only=False)
                state = parse_ptp4l_state(fallback or [])
            if state == "MASTER":
                message = "port state MASTER"
                if not from_current_run:
                    message += " (last logged state, current run's lines rotated away)"
                details.append(make_detail("ptp", unit, "ok", message))
            elif state is None:
                # A master that lost its role logs a state change, so within journal retention a
                # broken master always leaves a line. No line at all means the unit has been in
                # the same (unverifiable) state since before the journal's retention window -
                # report na rather than a permanent false alarm on a healthy unit.
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "na",
                        "active, but no port state line in the retained journal "
                        "(cannot verify the port state)",
                    )
                )
            else:
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "fail",
                        "last port state is %s, not MASTER (line: %s)"
                        % (state, last_line_matching(lines, PTP_STATE_PATTERN)),
                    )
                )
        else:
            # visss_ptp_slave@* and the phc2sys visss_sync_* units all report per-second offset
            # lines.
            offset = parse_offset(lines, now)
            if offset is None:
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "fail",
                        "active but no offset line in its current run's journal",
                    )
                )
                continue
            offset_ns, servo_state, age = offset
            if age > OFFSET_MAX_AGE:
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "fail",
                        "last offset report is %.0f s old (offset %d ns, state %s)"
                        % (age, offset_ns, servo_state),
                    )
                )
            elif servo_state != "s2":
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "fail",
                        "offset %d ns but servo state %s, not locked (s2)"
                        % (offset_ns, servo_state),
                    )
                )
            elif abs(offset_ns) > max_offset_ns:
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "fail",
                        "offset %d ns exceeds the limit of %d ns (state %s)"
                        % (offset_ns, max_offset_ns, servo_state),
                    )
                )
            else:
                details.append(
                    make_detail(
                        "ptp",
                        unit,
                        "ok",
                        "offset %d ns, state %s" % (offset_ns, servo_state),
                    )
                )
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
) -> Tuple[float, List[Dict[str, str]]]:
    """Run all checks, returning (timestamp, details). An exception in a check becomes a fail
    detail instead of a crash. nic_problem is load_deployment()'s (state, message) for the
    nic_speed check when the configuration itself is the problem (na/fail), else None.
    """
    now = time.time()

    def _nic():
        if nic_problem is not None:
            state, message = nic_problem
            return [make_detail("nic_speed", "nic_speed", state, message)]
        return check_nic_speed(cameras, env_path)

    checks = (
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
    for check in ("dhcp", "nic_speed", "ptp"):
        check_details = [detail for detail in details if detail["check"] == check]
        if check_details:
            checks[check] = combine_check(check_details)
        else:
            checks[check] = {"state": "na", "message": "not checked"}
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
    for check in ("dhcp", "nic_speed", "ptp"):
        old = previous_checks.get(check)
        new = result["checks"][check]
        if not isinstance(old, dict):
            continue
        if old.get("state") != new["state"]:
            print(
                "visss_health: %s %s -> %s: %s"
                % (check, old.get("state"), new["state"], new["message"])
            )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="VISSS health check: DHCP server, NIC link speed, PTP."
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
    now, details = collect(cameras, nic_problem, max_offset_ns, args.env)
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
