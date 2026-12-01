# Handoff: health monitoring for DHCP, NIC link speed and PTP

> **Done and partly changed since** (see `install_commands_bullseye.md` for the current state):
> configuration moved to the deployment YAML (`interface`, `nicSpeed`, `ptpMaxOffsetNs`), a fourth
> CAMERA field was added, the health service runs as user `visss` instead of root, and
> `check_5gbit.sh` keeps its rate-limit files in `/run/visss-5gbit`. Task 5 (Emergent client stops
> on lost camera PTP) is still open.

Audience: a coding agent working **on the instrument PC** (camera, NICs and systemd services are
available there). Read `AI.md` first. Work through the tasks **in order**, one commit per task.
After each task, run its acceptance test and report the real output to the user.

## 1. Problem

Three failures happen in the field and nobody notices them:

1. The DHCP server for the cameras crashes or never starts.
2. The camera NIC link drops from 5 Gbit/s to 1 Gbit/s.
3. PTP synchronisation fails (host daemons or camera).

Goal: detect each one and show it as a status field in the GUI: **green = ok, red = failed,
gray = not configured on this machine**.

## 2. Design decision (already made, do not change)

These are **system** checks. DHCP and PTP must work even when no data is being recorded, and a
GUI that is closed must not hide a failure. So:

```
systemd timer (every 60 s)
  └─ scripts/visss_health.py   (root, stdlib only, no GUI)
        └─ writes /run/visss/health.json   (the contract, see section 4)
              ├─ GUI reads it every 10 s and shows 3 coloured labels   (Task 4)
              └─ anything else may read it later (statusReport.sh, notification, ...)

Data acquisition program (C++)
  └─ only checks what needs the camera: camera PTP status   (Task 5)
```

Rules that follow from this:

- The health script must **not** import anything from the launcher, and the launcher must **not**
  run the checks itself. The JSON file is the only interface.
- The data acquisition program must **not** refuse to start because of DHCP or link speed.
- The GUI must keep working if `/run/visss/health.json` is missing (all fields gray).

## 3. What exists today (verified by reading the code)

| Item | File | Facts |
|---|---|---|
| Interface names | `/home/visss/VISSS_INTERFACES.env` (symlink into `visss_config`), template `scripts/VISSS_INTERFACES.visss3.template` | `LEADER_NIC_INTERNET=…`, `LEADER_NIC_VISSS=…`, `FOLLOWER_NIC_INTERNET=…`, `FOLLOWER_NIC_VISSS=…` |
| PTP services | `scripts/services/visss_ptp_master@.service`, `visss_ptp_slave@.service`, `visss_sync_systemclock_to@.service`, `visss_sync_nic_clock_to@.service`, `visss_sync_nic_clock_to_systemclock.service` | `ptp4l -m` / `phc2sys -m` log to the journal. All have `Restart=always`. Which instances are enabled depends on the machine role (`install_commands_bullseye.md`, section "PTP Clock and NIC Configuration", 3a/3b/3c). |
| 5G check | `scripts/check_5gbit.sh` + `scripts/services/visss_check-5gbit@.{service,timer}` | **Bug:** only checks the *advertised* modes. If 5G is advertised but the link negotiated 1G, it prints "already advertises" and exits 0. Never reads the actual speed. |
| DHCP | `install_commands_bullseye.md`, section "DHCP Server" | `isc-dhcp-server`, configured by hand, no `Restart=`, nothing monitors it. Not mentioned at all in `data-acquisition-emergent/install_commands_evt.md`; find out on the machine what is used there (Task 0). |
| GUI | `data-acquisition-emergent/launch_visss_data_acquisition.py` (`data-acquisition/launch_visss_data_acquisition.py` is a symlink to it) | Class `GUI`. `__init__` builds a top frame `config` (stored as `self.appsConfigFrame`) with the "Configuration File" button. External trigger labels are packed there with `side=tk.RIGHT`. Periodic work uses `self.root.after(ms, func)`. `writeHTML(file, status, color)` writes a small status HTML page. |
| Camera PTP, Emergent | `data-acquisition-emergent/visss-data-acquisition-EVT/src/main.cpp` | `setPtp()` waits up to 30 s for `PtpStatus == "Slave"` at startup and throws otherwise. `PrintStatusHeartbeat()` (~1 s) reads `PtpStatus` and prints `STATUS-<serial> | … | PTP <status>` but **does nothing if it is not "Slave"**. |
| Camera PTP, Teledyne | `data-acquisition/src/visss-data-acquisition.cpp` ~line 539 | Already prints `FATAL ERROR … Lost PTP clock synchronization` and sets `global_error` (process exits, launcher restarts it). Leave as is. |

## 4. The contract: `/run/visss/health.json`

Written atomically (write to `health.json.tmp` in the same directory, then `os.replace`). Mode 0644.

```json
{
  "version": 1,
  "timestamp": 1764500000.0,
  "hostname": "visss3-leader",
  "checks": {
    "dhcp":      {"state": "ok",   "message": "isc-dhcp-server active, listening on UDP 67"},
    "nic_speed": {"state": "fail", "message": "LEADER_NIC_VISSS (enp4s0): 1000 Mb/s, expected 5000"},
    "ptp":       {"state": "na",   "message": "no visss_ptp_*/visss_sync_* units enabled"}
  },
  "details": [
    {"check": "nic_speed", "name": "LEADER_NIC_VISSS (enp4s0)", "state": "fail",
     "message": "1000 Mb/s, expected 5000"}
  ]
}
```

- `state` is exactly one of `"ok"`, `"fail"`, `"na"`.
- Combining several details into one check: any `fail` → `fail`; else any `ok` → `ok`; else `na`.
  The check's `message` lists the failing items first (all of them, `"; "`-separated).
- Readers must treat the file as **stale** if `timestamp` is older than 180 s. Stale means the
  checker itself is broken: show all fields **red** with the text "health check not running".

## 5. Tasks

### Task 0: inspect the machine (no code changes)

Run and save the output, it decides details below:

```bash
cat /home/visss/VISSS_INTERFACES.env
systemctl list-unit-files 'visss_*' 'isc-dhcp-server*' 'dnsmasq*' 'kea*' --no-pager
systemctl list-units 'visss_*' --all --no-pager
for n in $(grep -o '=.*' /home/visss/VISSS_INTERFACES.env | tr -d '='); do echo "$n $(cat /sys/class/net/$n/speed 2>/dev/null) $(cat /sys/class/net/$n/operstate 2>/dev/null)"; done
journalctl -u 'visss_ptp_*' -n 20 -o short-unix --no-pager
journalctl -u 'visss_sync_*' -n 20 -o short-unix --no-pager
journalctl -u isc-dhcp-server -n 50 --no-pager
ls -l /var/run/ptp4l* 2>/dev/null
```

From that, write down: machine role (leader / follower / combined), which DHCP server is used,
the expected speed of each camera NIC, and the **exact** log line formats of `ptp4l` and
`phc2sys` (needed for the regexes in Task 3). If the DHCP journal shows the server exiting at
boot with "No subnet declaration for …" or "Not configured to listen on any interfaces", that is
the known cause: it started before the camera NIC had its IP address.

### Task 1: fix `scripts/check_5gbit.sh`

Keep the existing behaviour (make sure 5G is advertised) and add:

1. Read the actual speed from `/sys/class/net/$NIC/speed` (Mb/s; `-1` or unreadable when the link
   is down) and `/sys/class/net/$NIC/operstate`.
2. If `operstate` is `up` **and** 5G is advertised **and** speed < 5000: log
   `"$(date): $NIC link is at ${SPEED} Mb/s, expected 5000, renegotiating"` and run
   `ethtool -r "$NIC"`. Exit with status 2.
3. Rate limit the renegotiation: at most once per 10 minutes per NIC. Store the last attempt time
   in `/run/visss/check_5gbit_$NIC.last` (create `/run/visss` with `mkdir -p`). Renegotiation
   drops the link for a few seconds and interrupts capture, so it must never loop every minute.
   When rate-limited, still log the low speed and exit 2.
4. If the link is down: log it and exit 1. Do not renegotiate.
5. Speed OK: log `"… $NIC link at ${SPEED} Mb/s"` and exit 0.

Non-zero exit makes the oneshot service show as failed in `systemctl`, which is what we want.

Acceptance test (on the machine, **only when the user allows interrupting capture**):

```bash
sudo ethtool -s <NIC> advertise 0x020   # 1000baseT/Full only, forces 1G
sudo systemctl start visss_check-5gbit@<VAR>.service
journalctl -u visss_check-5gbit@<VAR>.service -n 20 --no-pager
cat /sys/class/net/<NIC>/speed           # must be 5000 again after ~10 s
```

Check the advertise mask for 1G with `ethtool <NIC>` first; it differs between drivers.

### Task 2: harden the DHCP server

Assuming `isc-dhcp-server` (adapt if Task 0 found something else):

1. Add `scripts/services/isc-dhcp-server.service.d/visss.conf`:

   ```ini
   [Unit]
   After=network-online.target
   Wants=network-online.target

   [Service]
   Restart=on-failure
   RestartSec=10
   ```

   Check first with `systemctl cat isc-dhcp-server` whether the unit is a real unit or generated
   from `/etc/init.d` (Debian/Ubuntu ship an init script). A drop-in works for both, but with a
   generated unit, `Restart=` only works if the service type tracks the main PID. Verify by killing
   the process (`sudo pkill dhcpd`) and checking that it comes back within ~10 s. If it does not
   come back, report it to the user instead of rewriting the unit.
2. In `/etc/dhcp/dhcpd.conf`, recommend long leases so a short outage does no harm, and optionally
   fixed addresses per camera MAC. Do **not** change the machine's config without asking; add it
   to the install doc (Task 6) as a recommendation:

   ```
   default-lease-time 604800;   # 7 days
   max-lease-time 2592000;      # 30 days
   ```
3. Do not switch to `dnsmasq` in this round. Mention it as an option in Task 6.

Acceptance test: `sudo pkill dhcpd`, wait 15 s, `systemctl is-active isc-dhcp-server` prints
`active`. Reboot test if the user allows: after reboot the service is active.

### Task 3: health check script, service and timer

Create `scripts/visss_health.py` (Python 3, **standard library only**, formatted with `black`).

CLI:

```
visss_health.py [--env /home/visss/VISSS_INTERFACES.env] [--out /run/visss/health.json] [--print]
```

`--print` prints the JSON to stdout and does not write the file (for testing as a normal user).

Configuration: read the env file (simple `KEY=VALUE` lines, ignore blank lines and `#`). New
optional keys, document them in the template `scripts/VISSS_INTERFACES.visss3.template`:

```
# expected link speed in Mb/s; NICs without this key are not checked
LEADER_NIC_VISSS_SPEED=5000
FOLLOWER_NIC_VISSS_SPEED=5000
# PTP offset limit in ns (default 10000)
VISSS_PTP_MAX_OFFSET_NS=10000
```

Checks (each produces one or more `details` entries):

**dhcp**
- Candidate units: `isc-dhcp-server`, `dnsmasq`, `kea-dhcp4-server`. A unit counts as configured if
  `systemctl is-enabled <unit>` prints `enabled`.
- None configured → `na`.
- Configured: `ok` if `systemctl is-active <unit>` prints `active` **and** something listens on
  UDP port 67 (`ss -Hlun 'sport = :67'` has output). Otherwise `fail` with the reason.

**nic_speed**
- For every key `<VAR>_SPEED` in the env file, the NIC name is the value of `<VAR>`.
- Read `/sys/class/net/<nic>/operstate` and `/sys/class/net/<nic>/speed`.
- `fail` if the NIC does not exist, is not `up`, or speed < expected. Otherwise `ok`.
- No `*_SPEED` keys → `na`.

**ptp**
- Find enabled units: `systemctl list-units 'visss_ptp_*' 'visss_sync_*' --all --no-legend --plain`
  plus `systemctl is-enabled` for each. None enabled → `na`.
- For each enabled unit: `fail` if not `active`.
- Read only the log lines of the **current run** of the unit:

  ```bash
  ID=$(systemctl show -p InvocationID --value <unit>)
  journalctl _SYSTEMD_INVOCATION_ID=$ID -o short-unix -n 300 --no-pager
  ```

  The first field of each line is the Unix time.
- `visss_ptp_master@*`: take the last line matching a port state change
  (`r" to (MASTER|SLAVE|PASSIVE|LISTENING|UNCALIBRATED|FAULTY|DISABLED|INITIALIZING)\b"`).
  `ok` if the last state is `MASTER`, `fail` otherwise (include the line in the message). A line
  "assuming the grand master role" also counts as MASTER.
- `visss_ptp_slave@*` and all `visss_sync_*` (phc2sys): take the last line matching
  `r"offset\s+(-?\d+)\s+s(\d)"`. `ok` if that line is younger than 30 s **and** the servo state is
  `s2` **and** `abs(offset) <= VISSS_PTP_MAX_OFFSET_NS`. Otherwise `fail` with offset, state and
  age in the message.
- **Verify the regexes against the real lines from Task 0** before relying on them. The formats
  above come from linuxptp's usual `-m` output, not from this machine.
- The camera side of PTP is not visible from the host; that is Task 5.

General rules for the script:
- Every external command runs through one helper with `subprocess.run(..., timeout=10,
  capture_output=True, text=True)`. A timeout or a missing command makes that detail `fail` with
  the error text; the script must never crash. Wrap each check in `try/except Exception` and turn
  an exception into a `fail` detail.
- Put the parsing into pure functions that take strings (e.g.
  `parse_ptp4l_state(lines) -> str | None`, `parse_offset(lines, now) -> (offset, state, age)`) so
  they can be tested without hardware.
- On every run, compare with the previous file (if present). For each check whose `state` changed,
  print one line to stdout: `visss_health: <check> <old> -> <new>: <message>` (goes to the
  journal). Print nothing else in normal operation.
- Exit code 0 even when checks fail (the result is in the file); non-zero only if the file cannot
  be written.

Also create `scripts/test_visss_health.py` (`unittest`, no hardware) with tests for the parsing
functions and the combination rule, using sample lines copied from the machine's journal.

systemd files in `scripts/services/`:

`visss_health.service`
```ini
[Unit]
Description=VISSS health check (DHCP, NIC speed, PTP)

[Service]
Type=oneshot
RuntimeDirectory=visss
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStart=/usr/bin/python3 /home/visss/VISSS/scripts/visss_health.py
```

`visss_health.timer`
```ini
[Unit]
Description=Run VISSS health check every minute

[Timer]
OnBootSec=60
OnUnitActiveSec=60
AccuracySec=5

[Install]
WantedBy=timers.target
```

Note: `scripts/check_5gbit.sh` (Task 1) also uses `/run/visss`; with `RuntimeDirectoryPreserve=yes`
it is not deleted between runs. `check_5gbit.sh` creates it with `mkdir -p` anyway.

Acceptance tests:

```bash
python3 scripts/test_visss_health.py
sudo python3 scripts/visss_health.py --print
sudo cp scripts/services/visss_health.* /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now visss_health.timer
cat /run/visss/health.json
```

Then provoke each failure and check that the field turns `fail` within ~60 s and back to `ok`
afterwards (ask the user first, these interrupt recording):

- `sudo systemctl stop isc-dhcp-server` → `dhcp` fail. Start it again.
- Force 1G as in Task 1 → `nic_speed` fail (Task 1's timer repairs it later; to see the fail,
  stop `visss_check-5gbit@<VAR>.timer` during the test and start it afterwards).
- `sudo systemctl stop visss_ptp_master@<VAR>` → `ptp` fail. Start it again.

### Task 4: GUI status fields

File: `data-acquisition-emergent/launch_visss_data_acquisition.py`, class `GUI`.

1. In `GUI.__init__`, **after** the "Configuration File" label is packed and **before**
   `self.buildApps()`, create three `ttk.Label`s in `config` (the top frame) with
   `side=tk.RIGHT`, texts `"DHCP"`, `"NIC"`, `"PTP"`, initial background `"gray"`. Store them in a
   dict `self.healthWidgets = {"dhcp": …, "nic_speed": …, "ptp": …}`. Create them in `__init__`,
   not in `buildApps()`: they do not depend on the deployment YAML, so `destroyApps()` must not
   touch them.
2. Add a module constant `HEALTHFILE = "/run/visss/health.json"` and
   `HEALTHMAXAGE = 180` (seconds).
3. Add method `GUI._pollHealth(self)`, started from `__init__` with `self.root.after(1000,
   self._pollHealth)` and rescheduling itself every 10 000 ms. It:
   - reads and parses `HEALTHFILE` (it is on tmpfs and tiny, so reading it on the Tk main thread is
     fine);
   - file missing or unparsable → all labels gray, tooltip text "no health data";
   - `time.time() - timestamp > HEALTHMAXAGE` → all labels red, text "<NAME>: stale";
   - otherwise colour per check: `ok` → `"green"`, `fail` → `"red"`, `na` → `"gray"`, and set the
     label text to `"<NAME>"` (keep it short; the full message goes to the log, see next point);
   - when a check's state changes compared with the previous poll, log it with
     `self.loggerRoot.warning(...)` for `fail` and `self.loggerRoot.info(...)` otherwise, including
     the message;
   - writes `{outdir}/health.html` with the existing `writeHTML()` (green if all ok/na, red if any
     fail, gray if no data), only if `self.configuration` has `"outdir"`. This makes the state
     visible on the same web status pages as the existing `status.html` files.
   - must never raise: wrap the body in `try/except Exception` and log the exception.
4. **Camera PTP for Emergent:** in `EmergentInstrument.update()`, the `STATUS` lines end with
   `PTP <status>`. If a STATUS line contains `"| PTP "` and the value after it is not `Slave`,
   colour that instrument's status widget red instead of green. Do not change anything else in
   `update()`.
5. Format with `black`.

Acceptance test: start the GUI on the machine; with the health timer running the three fields are
coloured; `sudo rm /run/visss/health.json` → gray within 10 s; stop the timer for >3 min → red
"stale". Start/stop of cameras still works as before.

### Task 5: Emergent client: react to lost camera PTP

File: `data-acquisition-emergent/visss-data-acquisition-EVT/src/main.cpp`, function
`PrintStatusHeartbeat()`.

Goal: same behaviour as the Teledyne program. If a camera reports `PtpStatus != "Slave"` for
`c_ptpLossThreshold = 10` consecutive heartbeats (~10 s), print
`LogLine("ERROR", serial, "lost PTP synchronisation: " + ptpStatus)` and throw
`std::runtime_error(...)`. `main()` already catches it and exits; the launcher restarts the process
after 5 s, and `setPtp()` then blocks the start until PTP is back (or throws after 30 s, which
gives another restart).

Implementation: copy the pattern of `heartbeatFailureCounts` / `c_heartbeatFailureThreshold`
exactly (a `std::vector<std::pair<std::string, int>>` keyed by serial, passed by reference,
initialised where `heartbeatFailureCounts` is initialised in `main()`). Reset the counter to 0 on
every `"Slave"` reading. Do not add any blocking call or lock to this function.

Build and install with `data-acquisition-emergent/build_and_install.sh` on the machine. Report the
real build output. Test: start recording, then `sudo systemctl stop visss_ptp_master@<VAR>` →
within ~10–30 s an ERROR line appears in the GUI log and the process restarts; start the service
again → recording resumes.

Ask the user before doing Task 5 if anything is unclear: it changes recording behaviour.

### Task 6: documentation

- `install_commands_bullseye.md`:
  - section "DHCP Server": add the drop-in install
    (`sudo mkdir -p /etc/systemd/system/isc-dhcp-server.service.d && sudo cp ~/VISSS/scripts/services/isc-dhcp-server.service.d/visss.conf /etc/systemd/system/isc-dhcp-server.service.d/ && sudo systemctl daemon-reload`),
    the lease time recommendation, and `dnsmasq` as a possible future replacement.
  - section "PTP Clock and NIC Configuration": add enabling `visss_health.timer` for **every**
    role, and the new `*_SPEED` / `VISSS_PTP_MAX_OFFSET_NS` keys.
  - Note: step 2 there copies `scripts/services/*` with `cp`, which does not copy the
    `isc-dhcp-server.service.d` directory; use the separate command above.
- `data-acquisition-emergent/install_commands_evt.md`: add a short "Health monitoring" section that
  points to the bullseye doc, plus what Task 0 found about DHCP on this machine.
- `scripts/statusReport.sh`: append `cat /run/visss/health.json` in the same style as the other
  sections.

## 6. Open questions (report findings, do not guess)

1. Several `ptp4l` instances on one machine all use the default control socket
   `/var/run/ptp4l`, so the last one started wins. `phc2sys -w` talks to that socket and may wait
   for the wrong instance. Check `ls -l /var/run/ptp4l*` and the `phc2sys` journal. If it is a real
   problem, propose (do not apply) `--uds_address /var/run/ptp4l_%i` for `ptp4l` and `-z` for
   `phc2sys`.
2. Expected link speed on the Emergent/Mellanox machine (not 5G). `check_5gbit.sh` is for the 5G
   Teledyne setup only; do not enable its timer on NICs that do not support 5000baseT.
3. Whether the PTP offset limit of 10 µs fits; adjust `VISSS_PTP_MAX_OFFSET_NS` after looking at
   normal offsets in the journal over a few hours.
4. Optional later: a notification command (email, ntfy) on state change. Not part of this round.

## 7. Definition of done

- [ ] Task 0 findings reported to the user.
- [ ] Tasks 1–6 each committed separately with a clear message.
- [ ] `python3 scripts/test_visss_health.py` passes; Python files formatted with `black`.
- [ ] Each failure (DHCP stopped, NIC at 1G, PTP stopped) was provoked once and the GUI field
      turned red, then green again. Report which tests were **not** run and why.
- [ ] Emergent client built on the machine; build output reported.
- [ ] No change to the real-time capture/storage loops other than Task 5.
