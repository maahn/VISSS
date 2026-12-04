#!/usr/bin/env python3
"""
VISSS GUI


"""

import argparse
import collections
import datetime
import importlib.util
import json
import logging
import logging.handlers
import operator
import os
import pathlib
import queue
import signal
import string
import sys
import time
import tkinter as tk
import urllib.request
from copy import deepcopy
from functools import partial
from itertools import islice
from pathlib import Path
from queue import Empty, Queue
from socket import gethostname, timeout
from subprocess import DEVNULL, PIPE, STDOUT, Popen, run
from textwrap import dedent
from threading import Thread
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from urllib.error import HTTPError, URLError

import numpy as np
import serial
import yaml
from filelock import FileLock, Timeout
from PIL import Image
from pysolar import solar
from yaml.constructor import SafeConstructor

SETTINGSFILE = "%s/.visss.yaml" % str(Path.home())
DEFAULTGUI = {
    "geometry": "%dx%d" % (300, 300),
    "configFile": None,
    "autopilot": False,
}
DEFAULTGENERAL = {
    "rotateimage": False,
    "noptp": False,
}
DEFAULTCAMERA = {
    "cpunic": -1,
    "cpuserver": -1,
    "cpustream": -1,
    "cpustorage": ["-1", "-1"],
    "cpuother": -1,
    "cpuffmpeg": ["-1", "-1"],
}
# Deployment-YAML keys the apps index directly (i.e. without a .get() default), per sdk -
# validated in GUI.buildApps() so a truncated/unreadable YAML names the missing key instead of
# raising KeyError somewhere inside app construction. Keys covered by DEFAULTGENERAL/
# DEFAULTCAMERA are not listed: those always have a value by the time an app sees them.
REQUIREDCONFIG = {
    "teledyne": [
        "outdir",
        "maxmtu",
        "liveratio",
        "encoding",
        "site",
        "fps",
        "storagethreads",
        "newfileinterval",
        "storeallframes",
        "querygain",
        "minBrightchange",
    ],
    "emergent": [
        "outdir",
        "newfileinterval",
        "liveratio",
        "minBrightchange",
    ],
}


LOGFORMAT = "%(asctime)s: %(levelname)s: %(name)s:%(message)s"

# System health (camera visible, DHCP server, camera-NIC link speed, PTP): /run/visss/health.json is written
# every 60 s by scripts/visss_health.py, run by systemd's visss_health.timer - see that script
# for the exact contract. The GUI only reads it (must keep working when it is missing, i.e. when
# the health timer is not installed on this machine). A file older than HEALTHMAXAGE seconds
# means the checker itself stopped running.
HEALTHFILE = "/run/visss/health.json"
HEALTHMAXAGE = 180
# Seconds between whole-screen screenshots published as {outdir}/{hostname}_screenshot.png (see
# GUI._takeScreenshot). One file, atomically overwritten, so a remote reader always sees a
# complete image at a stable path and disk usage stays constant.
SCREENSHOTINTERVAL = 60
# check key in health.json -> short label shown in the config frame; packed side=tk.RIGHT in
# reversed order so they read "CAMERA DHCP NIC SPEED PTP" left to right.
HEALTHLABELS = (
    ("camera", "CAMERA"),
    ("dhcp", "DHCP"),
    ("nic_speed", "NIC SPEED"),
    ("ptp", "PTP"),
)
# Checks with per-item details: with more than one item, the field shows "<LABEL> <ok>/<total>"
# from health.json's "ok"/"total" counts, so a single failing item is visible without hovering.
# camera/nic_speed are per camera; ptp is per camera NIC as well - each camera NIC runs its own
# ptp4l master plus its own phc2sys sync unit, so 2 cameras mean 4 PTP units.
HEALTHCOUNTED = ("camera", "nic_speed", "ptp")
TRIGGERINTERVALLFACTOR = 2  # data can be factor 2 older than interval

# Crash-restart backoff (see EmergentInstrument.update()): after a crash the process is
# respawned with a delay that grows with the number of consecutive failed attempts, so a
# camera that stays gone for hours doesn't flood the daily log with a full startup banner
# every few seconds. The first 10 attempts keep the old 5s fast path (most failures are
# transient glitches that recover within a minute or two), after that retries get rarer:
# attempts  1-10 : every  5s, 11-20 : every 10s, 21-30 : every 30s, 31+ : every 60s.
# A run that lived at least RETRY_EPISODE_RESET seconds means the cameras actually came
# back, so the next crash starts a fresh episode, backoff included, from 5s again.
RETRY_TIERS = ((10, 5000), (20, 10000), (30, 30000))  # (attempts up to, delay in ms)
RETRY_DELAY_MAX = 60000
RETRY_EPISODE_RESET = 300

# The per-camera "interface" key in the deployment YAML may be a variable name from
# VISSS_INTERFACES.env (preferred: NIC names are then defined in exactly one place, the same
# file the PTP systemd units read) or a plain NIC name (enp4s0), which is used unchanged.
DEFAULT_ENV_FILE = "/home/visss/VISSS_INTERFACES.env"

# Sonic logger (see SonicLogger): only used when the deployment YAML has a "sonic" block with
# at least "port". There is at most one sonic per instrument, however many cameras there are.
# realpath: the scripts live in sonic/, a sibling of this file's true directory.
SONICDIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "sonic"
)
SONICDEFAULTS = {
    "tempdir": "/data/temp/sonic/",  # hourly raw files while they are written
    "errorfile": "/data/sonic_errors.txt",
    "outdir": None,  # gzip target (YYYY/MM/DD tree); None = do not compress
}
SONICTIMEOUT = (
    30  # s without good data, or since the last bad line, until SONIC turns red
)
SONICGZIPINTERVAL = 3600  # s between compression runs
SONICGZIPFIRST = 60  # s after start until the first compression run
SONICGZIPMINAGE = 300  # s - never gzip a file modified more recently than this
SONICUPDATEINTERVAL = (
    5  # s between panel updates; the logger sends a DATA line every 5 s
)
SONICLOGINTERVAL = 600  # s between the logger's STATUS lines in the GUI log
SONICHTMLINTERVAL = 30  # s between sonic.html updates (and on every state change)


def _parse_env_file(text):
    """Parse simple KEY=VALUE lines, ignoring blank lines and # comments."""
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def resolve_interface(value, env_path=DEFAULT_ENV_FILE, log=None):
    """
    Return the NIC name to use for `value`: if `value` names a key in the env file, that key's
    value, otherwise `value` unchanged. A missing env file or an unknown key is a warning
    (through `log`, default stderr), never an error.

    NOTE: a copy of this function lives in scripts/visss_health.py (the systemd health check
    resolves the same per-camera "interface" key). The two must not import each other (the
    health check runs as root with the system python, the GUI as the user) - keep them in sync.
    """

    def _warn(message):
        if log is not None:
            log(message)
        else:
            print("warning: %s" % message, file=sys.stderr)

    try:
        with open(env_path) as handle:
            env = _parse_env_file(handle.read())
    except OSError as exception:
        _warn("cannot read %s, using %r unchanged: %s" % (env_path, value, exception))
        return value
    if value in env:
        return env[value]
    _warn("%r is not a variable in %s, using it as a NIC name" % (value, env_path))
    return value


def add_bool(self, node):
    """
    Add boolean constructor for YAML parsing.

    Parameters
    ----------
    self : SafeConstructor
        The YAML constructor instance.
    node : yaml.Node
        The YAML node to construct.

    Returns
    -------
    bool
        The constructed boolean value.
    """
    return self.construct_scalar(node)


SafeConstructor.add_constructor("tag:yaml.org,2002:bool", add_bool)


def iter_except(function, exception):
    """
    Iterate over a function until an exception occurs.

    This function works like the built-in 2-argument `iter()`, but stops
    when the specified exception is raised.

    Parameters
    ----------
    function : callable
        The function to call repeatedly.
    exception : Exception
        The exception type to catch and stop iteration on.

    Yields
    ------
    Any
        Results from calling the function.
    """
    try:
        while True:
            yield function()
    except exception:
        return


def writeHTML(file, status, color):
    """
    Write HTML status page.

    Parameters
    ----------
    file : str
        Path to the HTML file to write.
    status : str
        Status message to include in the HTML.
    color : str
        Background color for the HTML page.
    """
    html = f"""
    <html>
    <meta http-equiv='refresh' content='60' />
    <body style='background-color:{color}'>
    <pre>{status}</pre>
    </body>
    </html>
    """
    with open(file, "w") as f:
        f.write(html)


class ToolTip:
    """
    Minimal hover tooltip: shows `text` (set via settext()) in a small borderless window below
    the widget while the pointer is over it. Used for the health status fields, where the label
    must stay short ("DHCP") but the operator needs the reason ("nic_speed: enp4s0: 1000 Mb/s,
    expected 5000") on hover.
    """

    def __init__(self, widget):
        self.widget = widget
        self.text = ""
        self.tipwindow = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def settext(self, text):
        self.text = text

    def _show(self, event=None):
        if not self.text or self.tipwindow is not None:
            return
        x = self.widget.winfo_rootx() + 10
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tipwindow = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry("+%d+%d" % (x, y))
        tk.Label(
            tw,
            text=self.text,
            justify=tk.LEFT,
            background="#ffffe0",
            relief=tk.SOLID,
            borderwidth=1,
            font=("tahoma", 8, "normal"),
        ).pack(ipadx=4, ipady=2)

    def _hide(self, event=None):
        tw = self.tipwindow
        self.tipwindow = None
        if tw is not None:
            tw.destroy()


def convert2bool(var):
    """
    Convert various input types to boolean.

    Parameters
    ----------
    var : str, int, bool
        Value to convert to boolean.

    Returns
    -------
    bool
        Converted boolean value.

    Raises
    ------
    ValueError
        If the input cannot be converted to a boolean.
    """
    if var in ["true", "True", 1]:
        var = True
    elif var in ["false", "False", 0]:
        var = False
    else:
        raise ValueError("convert2bool: %s" % var)
    return var


class QueueHandler(logging.Handler):
    """
    A logging handler that sends records to a queue.

    This handler can be used from different threads. The ConsoleUi class
    polls this queue to display records in a ScrolledText widget.

    Attributes
    ----------
    log_queue : queue.Queue
        The queue to send log records to.
    """

    def __init__(self, log_queue):
        """
        Initialize the QueueHandler.

        Parameters
        ----------
        log_queue : queue.Queue
            The queue to send log records to.
        """
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record):
        """
        Emit a log record to the queue.

        Parameters
        ----------
        record : logging.LogRecord
            The log record to emit.
        """
        self.log_queue.put(record)


class runCpp:
    """
    Class to manage a C++ data acquisition process.

    This class handles starting/stopping the C++ process, monitoring its
    output, and managing configuration files.

    Attributes
    ----------
    parent : GUI
        Reference to the parent GUI object.
    cameraConfig : dict
        Configuration dictionary for the camera.
    configuration : dict
        Global configuration dictionary.
    settings : dict
        Application settings.
    hostname : str
        Hostname of the machine.
    rootpath : str
        Root path of the application.
    name : str
        Name of the camera.
    logger : logging.Logger
        Logger for Python components.
    loggerCpp : logging.Logger
        Logger for C++ components.
    logDir : str
        Directory for log files.
    lastImage : str
        Path to the latest image file.
    statusDir : str
        Directory for status files.
    statusHtmlFile : str
        Path to the status HTML file.
    log_queue : queue.Queue
        Queue for log messages.
    queue_handler : QueueHandler
        Handler for queue-based logging.
    log_handler : logging.handlers.TimedRotatingFileHandler
        File handler for logging.
    running : tk.StringVar
        String variable for running status.
    status : tk.StringVar
        String variable for status message.
    configFName : str
        Path to the configuration file.
    command : list
        Command to execute the C++ program.
    statusWidget : ttk.Label
        Widget displaying status.
    startStopButton : ttk.Button
        Button to start/stop the process.
    CleanButton : ttk.Button
        Button to clean the camera.
    runningWidget : ttk.Label
        Widget displaying running status.
    scrolled_text : tk.Text
        Text widget for displaying process output.
    serialPortWiper : str
        Serial port for wiper device.
    cleanThread : threading.Thread
        Thread for checking cleanliness.
    process : subprocess.Popen
        Process object for the C++ program.
    """

    def __init__(self, parent, cameraConfig):
        """
        Initialize the runCpp class.

        Parameters
        ----------
        parent : GUI
            Reference to the parent GUI object.
        cameraConfig : dict
            Configuration dictionary for the camera.
        """
        self.parent = parent
        self.cameraConfig = cameraConfig

        # Pending Tkinter after() callbacks, one entry per self-rescheduling chain (see
        # _after()/destroy()) - so destroyApps() can stop them instead of leaving them firing
        # into destroyed widgets.
        self._alive = True
        self._afterIds = {}

        self.configuration = parent.configuration
        self.settings = parent.settings
        self.hostname = parent.hostname
        self.rootpath = parent.rootpath

        self.name = cameraConfig["name"]
        self.logger = logging.getLogger("Python:runCpp:%s" % self.name)
        self.loggerCpp = logging.getLogger("C++:%s" % self.name)

        self.logDir = (
            f"{self.configuration['outdir']}/{self.hostname}_"
            f"{self.cameraConfig['name']}_"
            f"{self.cameraConfig['serialnumber']}/logs"
        )
        self.lastImage = (
            f"{self.configuration['outdir']}/"
            f"{self.cameraConfig['name']}_latest_0.jpg"
        )
        try:
            pathlib.Path(self.logDir).mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            pass
        except PermissionError:
            messagebox.showerror(title=None, message="Cannot create %s" % self.logDir)
            raise PermissionError
        self.statusDir = (
            f"{self.configuration['outdir']}/{self.hostname}_"
            f"{self.cameraConfig['name']}_"
            f"{self.cameraConfig['serialnumber']}"
            "/data"
        )
        self.statusHtmlFile = (
            f"{self.configuration['outdir']}/{self.hostname}_"
            f"{self.cameraConfig['name']}_"
            f"{self.cameraConfig['serialnumber']}"
            "/status.html"
        )

        # Create a logging handler using a queue
        self.log_queue = queue.Queue()
        self.queue_handler = QueueHandler(self.log_queue)
        formatter = logging.Formatter(LOGFORMAT)
        self.queue_handler.setFormatter(formatter)
        self.log_handler = logging.handlers.TimedRotatingFileHandler(
            "%s/log_%s_%s"
            % (self.logDir, self.name, self.cameraConfig["serialnumber"]),
            when="D",
            interval=1,
            backupCount=0,
        )
        self.log_handler.setFormatter(formatter)

        self.logger.addHandler(self.queue_handler)
        self.loggerCpp.addHandler(self.queue_handler)
        self.logger.addHandler(self.log_handler)
        self.loggerCpp.addHandler(self.log_handler)

        self.running = tk.StringVar()
        self.running.set("Idle: %s" % self.name)

        self.status = tk.StringVar()
        self.status.set("-")

        self.configFName = "/tmp/%s_%s_%s.config" % (
            self.name,
            os.path.basename(self.parent.settings["configFile"]),
            str(datetime.date.today()),
        )

        if self.cameraConfig["follower"] in [True, "true", "True", 1]:
            self.cameraConfig["follower"] = 1
        elif self.cameraConfig["follower"] in [False, "false", "False", 0]:
            self.cameraConfig["follower"] = 0
        else:
            raise ValueError(
                "cameraConfig['follower'] must be True or False,"
                " got %s" % cameraConfig["follower"]
            )

        self.command = [
            #'systemd-run', '--user', '--scope', #'--property=CPUQuota=100%',
            f"{self.rootpath}/launch_visss_data_acquisition.sh",
            f"--SERIAL={self.cameraConfig['serialnumber']}",
            f"--FOLLOWERMODE={self.cameraConfig['follower']}",
            # interface may be a VISSS_INTERFACES.env variable name (preferred) or a plain NIC
            # name - resolve_interface() maps either to the actual NIC for the binary.
            f"--INTERFACE={resolve_interface(self.cameraConfig['interface'], log=self.logger.warning)}",
            f"--MAXMTU={self.configuration['maxmtu']}",
            f"--LIVERATIO={self.configuration['liveratio']}",
            f"--ENCODING={self.configuration['encoding'].replace(' ','@')}",
            f"--CAMERACONFIG={self.configFName}",
            f"--ROOTPATH={self.rootpath}",
            f"--OUTDIR={self.configuration['outdir']}",
            f"--SITE={self.configuration['site']}",
            f"--NAME={self.name}",
            f"--FPS={self.configuration['fps']}",
            f"--NTHREADS={self.configuration['storagethreads']}",
            f"--NEWFILEINTERVAL={self.configuration['newfileinterval']}",
            f"--STOREALLFRAMES={int(self.configuration['storeallframes'])}",
            f"--NOPTP={int(self.configuration['noptp'])}",
            f"--QUERYGAIN={int(self.configuration['querygain'])}",
            f"--ROTATEIMAGE={int(self.configuration['rotateimage'])}",
            f"--MINBRIGHT={self.configuration['minBrightchange']}",
            f"--CPUNIC={self.cameraConfig['cpunic']}",
            f"--CPUSERVER={self.cameraConfig['cpuserver']}",
            f"--CPUSTREAM={self.cameraConfig['cpustream']}",
            f"--CPUSTORAGE={'@'.join(map(str, self.cameraConfig['cpustorage']))}",
            f"--CPUOTHER={self.cameraConfig['cpuother']}",
            f"--CPUFFMPEG={'@'.join(map(str, self.cameraConfig['cpuffmpeg']))}",
        ]
        print(self.command)
        self.frame1 = ttk.Frame(self.parent.mainframe)
        frame1 = self.frame1
        frame1.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.statusWidget = ttk.Label(frame1, textvariable=self.status)
        self.statusWidget.pack(side=tk.BOTTOM, fill=tk.X, pady=6, padx=(6, 6))

        config = ttk.Frame(frame1)
        config.pack(side=tk.TOP, fill=tk.X, pady=6, padx=(6, 6))
        self.startStopButton = ttk.Button(
            config, text="Start/Stop", command=self.clickStartStop
        )

        self.startStopButton.pack(side=tk.RIGHT, anchor=tk.NW)

        self.CleanButton = ttk.Button(config, text="Clean", command=self.clean)
        self.CleanButton.pack(side=tk.RIGHT, anchor=tk.NW, pady=0, padx=(6, 0))
        self.CleanButton.state(["disabled"])
        if "wiper" in self.cameraConfig.keys():
            self.serialPortWiper = self.cameraConfig["wiper"]
        else:
            self.serialPortWiper = None

        self.runningWidget = ttk.Label(config, textvariable=self.running)
        self.runningWidget.pack(side=tk.LEFT, anchor=tk.NW, fill=tk.Y, expand=True)

        # show subprocess' stdout in GUI
        self.scrolled_text = tk.Text(frame1, height=4, width=30)
        self.scrolled_text.pack(
            side=tk.LEFT, fill=tk.BOTH, expand=True, pady=6, padx=(6, 0)
        )

        s = ttk.Scrollbar(frame1, orient=tk.VERTICAL, command=self.scrolled_text.yview)
        s.pack(side=tk.RIGHT, fill=tk.Y, pady=6, padx=(0, 6))
        self.scrolled_text["yscrollcommand"] = s.set
        self.scrolled_text.bind("<Key>", lambda e: "break")

        # Add context menu for copy/paste functionality
        self.scrolled_text.bind("<Button-3>", self.show_context_menu)

        self.scrolled_text.configure(font=("TkFixedFont", 8))
        self.scrolled_text.tag_config("INFO", foreground="black")
        self.scrolled_text.tag_config("DEBUG", foreground="gray")
        self.scrolled_text.tag_config("WARNING", foreground="orange")
        self.scrolled_text.tag_config("ERROR", foreground="red")
        self.scrolled_text.tag_config("CRITICAL", foreground="red", underline=1)
        # Start polling messages from the queue
        self._after("log", 100, self.poll_log_queue)

        if self.settings["autopilot"] in [True, "true", "True", 1]:
            self.clickStartStop(autopilot=True)
            self.startStopButton.state(["disabled"])

        if "wiper" in self.cameraConfig.keys():
            self.cleanThread = Thread(
                target=self.checkCleaniness, args=(), kwargs={}, daemon=True
            )
            self.cleanThread.start()

    def _after(self, chain, delay, func, *args):
        """
        Tkinter after(), remembering the pending id per self-rescheduling chain so destroy()
        can cancel it. Only the newest id per chain is kept: each callback schedules exactly
        one successor, so an older id is either already fired or already cancelled.

        Parameters
        ----------
        chain : str
            Name of the callback chain ("log", "update", ...).
        delay : int
            Delay in milliseconds.
        func : callable
            Callback to schedule.
        """
        self._afterIds[chain] = self.parent.mainframe.after(delay, func, *args)

    def destroy(self):
        """
        Stop this app's after() chains and detach its logging handlers. Called by
        GUI.destroyApps() before the widgets go away: without it, poll_log_queue()/update()
        keep rescheduling themselves every 100ms and eventually write into destroyed widgets
        (TclError inside the Tk mainloop), and the handlers stay attached to loggerRoot
        forever, buffering records nobody will ever display.
        """
        self._alive = False
        for afterId in self._afterIds.values():
            try:
                self.parent.mainframe.after_cancel(afterId)
            except tk.TclError:
                pass
        self._afterIds = {}
        for logger in (self.logger, self.loggerCpp):
            logger.removeHandler(self.queue_handler)
            logger.removeHandler(self.log_handler)
        self.log_handler.close()

    def show_context_menu(self, event):
        """
        Show context menu for copy/paste functionality.

        Parameters
        ----------
        event : tkinter.Event
            The mouse event that triggered the context menu.
        """
        # Create context menu
        context_menu = tk.Menu(self.scrolled_text, tearoff=0)
        context_menu.add_command(label="Copy", command=self.copy_text)
        context_menu.add_command(label="Select All", command=self.select_all_text)

        # Display the context menu
        context_menu.post(event.x_root, event.y_root)

    def copy_text(self):
        """
        Copy selected text to clipboard.
        """
        try:
            selected_text = self.scrolled_text.get("sel.first", "sel.last")
            self.scrolled_text.clipboard_clear()
            self.scrolled_text.clipboard_append(selected_text)
        except tk.TclError:
            # No selection, do nothing
            pass

    def select_all_text(self):
        """
        Select all text in the scrolled_text widget.
        """
        self.scrolled_text.tag_add(tk.SEL, "1.0", tk.END)
        self.scrolled_text.mark_set(tk.INSERT, "1.0")
        self.scrolled_text.see(tk.INSERT)

    def writeToStatusFile(self, status):
        """
        Write status information to a file.

        Parameters
        ----------
        status : str
            Status message to write.
        """
        now = time.time()
        nowD = datetime.datetime.utcfromtimestamp(now)
        statusDir = f"{self.statusDir}/{nowD.year}/" f"{nowD.month:02}/{nowD.day:02}/"

        statusFile = f'{statusDir}/{self.hostname}_{self.cameraConfig["name"]}_'
        statusFile += f'{self.cameraConfig["serialnumber"]}_{nowD.year}'
        statusFile += f"{nowD.month:02}{nowD.day:02}_status.txt"

        try:
            pathlib.Path(statusDir).mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            pass

        if not os.path.isfile(statusFile):
            self.logger.info("Creating status file %s" % statusFile)

        status = f"{nowD}, {int(now*1000)}, {status}\n"
        self.logger.info(status)
        try:
            with open(statusFile, "a") as sf:
                sf.write(status)
        except Exception as e:
            self.logger.error(e, exc_info=True)
        return

    def witeParamFile(self):
        """
        Write parameter configuration file.

        Returns
        -------
        bool
            True if successful, False otherwise.
        """
        file = open(self.configFName, "w")
        self.logger.debug("witeParamFile: opening %s" % self.configFName)
        for k, v in self.cameraConfig["teledyneparameters"].items():
            if k == "IO":
                for ii in range(len(self.cameraConfig["teledyneparameters"][k])):
                    for k1, v1 in self.cameraConfig["teledyneparameters"][k][
                        ii
                    ].items():
                        self.logger.debug("witeParamFile: writing: %s %s" % (k1, v1))
                        file.write("%s %s\n" % (k1, v1))
            else:
                self.logger.debug("witeParamFile: writing %s %s" % (k, v))
                file.write("%s %s\n" % (k, v))
        file.close()

        return True

    def clickStartStop(self, autopilot=False):
        """
        Handle start/stop button clicks.

        Parameters
        ----------
        autopilot : bool, optional
            Whether the action was triggered by autopilot, by default False
        """
        if self.running.get().startswith("Idle"):
            if autopilot:
                self.logger.info("Autopilot starts camera")
                self.writeToStatusFile("launch, autopilot")
            else:
                self.logger.info("User starts camera")
                self.writeToStatusFile("start, user")
            self.start(self.command)
        elif self.running.get().startswith("Running"):
            self.logger.info("User stops camera")
            self.writeToStatusFile("stop, user")
            self.quit()
        else:
            pass

    def statusWatcher(self):
        """
        Watch external trigger status and respond accordingly.
        """
        if np.any(self.parent.externalTriggerStatus):
            if self.running.get().startswith("Idle"):
                self.logger.info("External trigger starts camera")
                self.writeToStatusFile("start, trigger")
                self.start(self.command)
                # line = 'EXTERNAL TRIGGER START: %s \n' % list(
                # map(list, self.parent.externalTriggerStatus))
                # self.text.insert(tk.END, line)
            else:
                self.writeToStatusFile("continue, trigger")
        elif ~np.any(self.parent.externalTriggerStatus):
            if self.running.get().startswith("Running"):
                self.logger.info("External trigger stops camera")
                self.writeToStatusFile("stop, trigger")
                self.quit()
                # line = 'EXTERNAL TRIGGER STOP: %s \n' % list(
                # map(list, self.parent.externalTriggerStatus))
                # self.text.insert(tk.END, line)
                # self.text.see("end")
            else:
                self.writeToStatusFile("sleep, trigger")
        else:
            raise ValueError(
                "do not understand %s"
                % list(map(list, self.parent.externalTriggerStatus))
            )

    def start(self, command):
        """
        Start the C++ data acquisition process.

        Parameters
        ----------
        command : list
            Command to execute the C++ program.
        """
        self.running.set("Running: %s" % self.name)
        self.logger.info("Start camera with %s" % command)

        # start with a clean
        if self.serialPortWiper is not None:
            self.logger.info("Clean camera using port %s" % self.serialPortWiper)
            y = Thread(target=doClean, args=(self.serialPortWiper,), daemon=True)
            y.start()

        self.witeParamFile()
        # myEnv = os.environ.copy()
        # myEnv["TERM"] = "xterm"
        self.process = Popen(
            command, stdout=PIPE, stderr=STDOUT, start_new_session=True
        )
        # launch thread to read the subprocess output
        # (put the subprocess output into the queue in a background thread, # get output from the queue in the GUI thread. # Output chain: process.readline -> queue -> label) # limit output buffering (may stall subprocess)
        q = Queue()
        t = Thread(target=self.reader_thread, args=[q])
        t.daemon = True  # close pipe if GUI process exits
        t.start()
        self.update(q)  # start update loop

    def reader_thread(self, q):
        """
        Read subprocess output and put it into the queue.

        Parameters
        ----------
        q : queue.Queue
            Queue to put output lines into.
        """
        try:
            with self.process.stdout as pipe:
                for line in iter(pipe.readline, b""):
                    q.put(line)
        finally:
            q.put(None)

    def update(self, q):
        """
        Update GUI with items from the queue.

        Parameters
        ----------
        q : queue.Queue
            Queue containing log messages.
        """
        if not self._alive:
            return
        for line in iter_except(q.get_nowait, Empty):  # display all content
            if line is None:
                self.quit()
                return
            else:
                # if self.carReturn:
                #     self.text.delete("insert linestart", "insert lineend")

                # self.label['text'] = line # update GUI
                # if line.endswith(b'\r'):
                line = line.replace(b"\r", b"\n")
                #     self.carReturn = True
                # else:
                #     self.carReturn = False
                string = line.decode().rstrip()

                if line.startswith(b"STATUS"):
                    self.status.set(string)
                    self.statusWidget.config(background="green")
                    writeHTML(self.statusHtmlFile, string, "green")
                    if self.serialPortWiper is not None:
                        self.CleanButton.state(["!disabled"])
                else:
                    if line.startswith(b"ERROR") or line.startswith(b"FATAL"):
                        self.status.set(string)
                        self.statusWidget.config(background="red")
                        writeHTML(self.statusHtmlFile, string, "red")

                        thisLogger = self.loggerCpp.error
                        # self.text.insert(tk.END, line)
                        # self.text.see("end")
                    elif line.startswith(b"DEBUG") or line.startswith(b"OPENCV"):
                        thisLogger = self.loggerCpp.debug
                        # if logging.root.level <= logging.DEBUG:
                        # self.text.insert(tk.END, line)
                        # self.text.see("end")
                    else:
                        thisLogger = self.loggerCpp.info
                        # self.text.insert(tk.END, line)
                        # self.text.see("end")
                    line4Logger = line.decode().rstrip()
                    if not ((line4Logger.startswith("***") or (line4Logger == ""))):
                        threadN = line4Logger.split("|")[0]
                        if line4Logger.startswith("BASH"):
                            pass
                        elif len(threadN.split("-")) > 1:
                            try:
                                threadN = int(threadN.split("-")[1])
                                line4Logger = "StorageThread%i: %s" % (
                                    threadN,
                                    line4Logger.split("|")[-1],
                                )
                            except ValueError:
                                line4Logger = line4Logger.split("|")[-1]
                        else:
                            line4Logger = line4Logger.split("|")[-1]
                        thisLogger(line4Logger)
                        # print(line4Logger)
                # break # display no more than one line per 40 milliseconds

        self._after("update", 100, self.update, q)  # schedule next update

    def display(self, record):
        """
        Display a log record in the GUI.

        Parameters
        ----------
        record : logging.LogRecord
            The log record to display.
        """
        # capture VISSS restarts
        if "Restarting VISSS" in record.getMessage():
            self.writeToStatusFile("start, cpp")

        msg = self.queue_handler.format(record)

        # cut very long text
        text = self.scrolled_text.get("1.0", tk.END)
        if len(text) > 500000:
            self.scrolled_text.delete("1.0", tk.END)
            self.scrolled_text.insert(tk.END, text[-50000:])
            self.scrolled_text.see("end")

        self.scrolled_text.insert(tk.END, msg + "\n", record.levelname)
        # Autoscroll to the bottom
        self.scrolled_text.yview(tk.END)

    def poll_log_queue(self):
        """
        Poll the log queue for new messages to display.
        """
        if not self._alive:
            return
        # Check every 100ms if there is a new message in the queue to display
        while True:
            try:
                record = self.log_queue.get(block=False)
            except queue.Empty:
                break
            else:
                self.display(record)
        self._after("log", 100, self.poll_log_queue)

    def quit(self):
        """
        Gracefully quit the C++ process.
        """
        try:
            # self.process.terminate()
            os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
            self.logger.debug("quitting")
        except AttributeError:
            self.logger.error("tried quitting")
            pass
        self.running.set("Idle: %s" % self.name)
        string = "NOT RUNNING (YET)"
        self.status.set(string)
        self.statusWidget.config(background="yellow")
        writeHTML(self.statusHtmlFile, string, "yellow")
        self.CleanButton.state(["disabled"])

    def kill(self):
        """
        Force kill the C++ process.
        """
        try:
            # self.process.kill() # exit subprocess if GUI is closed (zombie!)
            os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            self.logger.debug("killing")
        except AttributeError:
            self.logger.error("tried killing")
            pass
        self.running.set("Idle: %s" % self.name)
        string = "NOT RUNNING (YET)"
        self.status.set(string)
        self.statusWidget.config(background="yellow")
        writeHTML(self.statusHtmlFile, string, "yellow")
        self.CleanButton.state(["disabled"])

    def checkCleaniness(self):
        """
        Periodically check if the camera needs cleaning.
        """
        revisitTime = 60
        while True:
            time.sleep(revisitTime)
            if not self.running.get().startswith("Running"):
                continue

            if not os.path.isfile(self.lastImage):
                self.logger.error(f"Did not find {self.lastImage}!")
                continue

            # Get modification time of file
            file_mtime = os.path.getmtime(self.lastImage)
            current_time = time.time()
            age = current_time - file_mtime
            if age > self.configuration["newfileinterval"]:
                self.logger.error(f"Last image too old: {age}s!")
                continue

            try:
                img = Image.open(self.lastImage).convert("L")
                height_offset = 64
                brightnessThreshold = 50
                arr = np.array(img)[height_offset:]
                nPixel = arr.shape[0] * arr.shape[1]
                dark_ratio = np.sum(arr < brightnessThreshold) / nPixel
            except Exception as e:
                self.logger.error(
                    f"Failed to analyze {self.lastImage}: {e}", exc_info=True
                )
                continue

            wiperThreshold = self.configuration.get("wiperThreshold")
            if wiperThreshold is None:
                self.logger.error(
                    "wiperThreshold missing from the deployment YAML, cannot decide when to"
                    " clean"
                )
                continue

            if dark_ratio < (wiperThreshold / 100):
                self.logger.info(f"Image is not blocked: {dark_ratio*100}%")
                continue

            self.logger.info(f"Image is blocked: {dark_ratio*100}%. Cleaning!")
            # clean() touches Tkinter widgets, which must only be done from
            # the main thread, so schedule it instead of calling it directly.
            self._after("clean", 0, self.clean)
            # wait longer after cleaning to avoid cleaning too often!
            time.sleep(revisitTime)

        return

    def clean(self):
        """
        Clean the camera using the wiper device.
        """
        self.startStopButton.state(["disabled"])
        self.CleanButton.state(["disabled"])
        self.logger.info("Cleaning camera using port %s" % self.serialPortWiper)

        if self.running.get().startswith("Running"):
            self.quit()
            y = Thread(target=doClean, args=(self.serialPortWiper,), daemon=True)
            y.start()
            self._after("endclean", 5 * 1000, self.endClean)  # schedule restart

    def endClean(self):
        """
        Complete the cleaning process and restart if needed.
        """
        self.logger.info("Done cleaning camera")
        if self.running.get().startswith("Idle"):
            self.start(self.command)
        self.startStopButton.state(["!disabled"])
        self.CleanButton.state(["!disabled"])


def doClean(com_port):
    """
    Send cleaning command to the wiper device.

    Parameters
    ----------
    com_port : str
        Serial port to communicate with the wiper device.
    """
    sendString = "wipe"
    baudrate = 115200
    sendString = sendString + "\r\n"
    sendString = sendString.encode("utf-8")
    with serial.Serial(
        com_port,
        baudrate,
        timeout=10800,
        rtscts=False,
        dsrdtr=False,
        xonxoff=True,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
    ) as serialPort:
        serialPort.write(sendString)
    return


class EmergentInstrument:
    """
    Class to manage the visss-data-acquisition-EVT process (Emergent Vision cameras via eSDK Pro).

    Deliberately a separate class from runCpp rather than a shared base class/subclass: runCpp
    (Teledyne) stays byte-for-byte unchanged so its production behavior can't regress from this
    work, at the cost of duplicating the small amount of per-camera-process scaffolding
    (update/display/quit/kill/wiper) that both classes need. Mirrors runCpp's public shape
    (self.running/self.status/self.statusWidget/self.CleanButton/self.logDir attributes,
    start()/quit()/kill()/display()/poll_log_queue() entry points) so GUI.__init__'s
    widget-creation code and GUI.queryExternalTrigger's app.statusWatcher() fan-out work
    unchanged regardless of which class populates self.apps. Unlike runCpp, there is no single
    self.statusHtmlFile/self.lastImage - those are per-camera now, see self.cameras.

    Real differences from runCpp:
    - No bash wrapper: the new binary already takes real flags (see main.cpp's parseArgs()), so
      there's no --UPPERCASE=value remapping layer to build.
    - No NIC/MTU tuning and no --nopreview: NIC tuning is handled by another program now, and
      omitting --nopreview lets the binary's own cv::imshow live window show, matching the old
      pipeline's real (not JPEG-file) live view.
    - A camera entry's optional "interface" and "nicSpeed" keys are for the system health check
      only (scripts/visss_health.py resolves and checks them): they are never passed to the
      binary here - Emergent cameras are auto-discovered by the server process, there is no
      per-camera interface selection.
    - Python-side crash-restart loop (start()/_spawn()) instead of bash's `sleep 5` for(;;) loop,
      since there's no bash layer to own it anymore.
    - update()'s log-line labeling uses "Camera<serial>" instead of runCpp's "StorageThread<N>":
      the new binary's "LEVEL-N" lines carry a camera serial number, not a small sequential
      storage-thread index, so forcing it through int() and calling it a thread number would be
      wrong.
    - **One instance per deployment/server, not per camera** - the C++ binary auto-discovers and
      manages every camera on the servers it's given, in one process (unlike the old Teledyne
      binary, which is fundamentally one-camera-per-process). Running one EmergentInstrument per
      YAML camera entry would spawn multiple client processes racing to open the *same* physical
      cameras behind one server - confirmed as a real bug (two GUI columns, only one camera ever
      actually got its -c config applied) rather than a hypothetical. Fixed 2026-08-11:
      GUI.__init__ now groups every "emergent" camera entry into one EmergentInstrument
      (self.cameras, a list), which builds one -c <serial> <path> per camera into a single shared
      command line. Per-camera bookkeeping (log dir, latest-image path, status file, wiper) still
      exists per physical camera inside self.cameras; only the process/GUI-column/Start-Stop
      button is shared.
    """

    def __init__(self, parent, cameraConfigs):
        """
        Initialize the EmergentInstrument class.

        Parameters
        ----------
        parent : GUI
            Reference to the parent GUI object.
        cameraConfigs : list of dict
            Configuration dictionaries for every camera this one shared process should manage
            (every "emergent" entry in the deployment YAML's camera: list, in the real
            one-server-per-host topology - see the class doc comment for why this is a list, not
            a single dict).
        """
        self.parent = parent

        # See runCpp's identical comment - pending after() chains, cancelled by destroy().
        self._alive = True
        self._afterIds = {}

        self.configuration = parent.configuration
        self.settings = parent.settings
        self.hostname = parent.hostname
        self.rootpath = parent.emergentRootpath

        # self.name/self.logger/self.loggerCpp/self.logDir/the log file handler are set up once
        # here, from the *initial* load, and deliberately NOT rebuilt by _applyConfig()/
        # reloadFromYaml() below - recreating a TimedRotatingFileHandler on every Start would be
        # wasteful/error-prone, and logger identity doesn't need to track a possibly-renamed
        # camera. self.name itself IS allowed to update on reload (see _applyConfig) since nothing
        # depends on it staying fixed except the log file's path, already resolved by this point.
        self.name = self.configuration.get("name") or cameraConfigs[0]["name"]
        self.logger = logging.getLogger("Python:EmergentInstrument:%s" % self.name)
        self.loggerCpp = logging.getLogger("C++:%s" % self.name)

        # Set (not sent) once, before the process ever starts, so a pipe-close caused by a
        # user/wiper-triggered quit() isn't mistaken for a crash by update()'s retry logic.
        self._stopRequested = False

        # Crash-restart backoff state, see update(): _failCount counts consecutive crashes
        # without a long-lived run in between, _spawnMonotonic timestamps the current run so
        # update() can tell a fresh episode (reset) from a continuing failure streak.
        self._failCount = 0
        self._spawnMonotonic = None

        self._applyConfig(cameraConfigs)

        # Shared Python-side log file for the whole merged process - filed under the first
        # camera's log dir (fixed at the initial load, see above). The C++ output itself already
        # tags every line with "Camera<serial>:", so one shared log file/scrolled_text pane still
        # distinguishes which camera each line is about.
        self.logDir = self.cameras[0]["logDir"]
        self.log_queue = queue.Queue()
        self.queue_handler = QueueHandler(self.log_queue)
        formatter = logging.Formatter(LOGFORMAT)
        self.queue_handler.setFormatter(formatter)
        self.log_handler = logging.handlers.TimedRotatingFileHandler(
            "%s/log_%s" % (self.logDir, self.name),
            when="D",
            interval=1,
            backupCount=0,
        )
        self.log_handler.setFormatter(formatter)

        self.logger.addHandler(self.queue_handler)
        self.loggerCpp.addHandler(self.queue_handler)
        self.logger.addHandler(self.log_handler)
        self.loggerCpp.addHandler(self.log_handler)

        self.running = tk.StringVar()
        self.running.set("Idle: %s" % self.name)

        self.status = tk.StringVar()
        self.status.set("-")

        self.frame1 = ttk.Frame(self.parent.mainframe)
        frame1 = self.frame1
        frame1.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.statusWidget = ttk.Label(frame1, textvariable=self.status)
        self.statusWidget.pack(side=tk.BOTTOM, fill=tk.X, pady=6, padx=(6, 6))

        config = ttk.Frame(frame1)
        config.pack(side=tk.TOP, fill=tk.X, pady=6, padx=(6, 6))
        self.startStopButton = ttk.Button(
            config, text="Start/Stop", command=self.clickStartStop
        )

        self.startStopButton.pack(side=tk.RIGHT, anchor=tk.NW)

        self.CleanButton = ttk.Button(config, text="Clean", command=self.clean)
        self.CleanButton.pack(side=tk.RIGHT, anchor=tk.NW, pady=0, padx=(6, 0))
        self.CleanButton.state(["disabled"])

        self.runningWidget = ttk.Label(config, textvariable=self.running)
        self.runningWidget.pack(side=tk.LEFT, anchor=tk.NW, fill=tk.Y, expand=True)

        # show subprocess' stdout in GUI
        self.scrolled_text = tk.Text(frame1, height=4, width=30)
        self.scrolled_text.pack(
            side=tk.LEFT, fill=tk.BOTH, expand=True, pady=6, padx=(6, 0)
        )

        s = ttk.Scrollbar(frame1, orient=tk.VERTICAL, command=self.scrolled_text.yview)
        s.pack(side=tk.RIGHT, fill=tk.Y, pady=6, padx=(0, 6))
        self.scrolled_text["yscrollcommand"] = s.set
        self.scrolled_text.bind("<Key>", lambda e: "break")

        self.scrolled_text.bind("<Button-3>", self.show_context_menu)

        self.scrolled_text.configure(font=("TkFixedFont", 8))
        self.scrolled_text.tag_config("INFO", foreground="black")
        self.scrolled_text.tag_config("DEBUG", foreground="gray")
        self.scrolled_text.tag_config("WARNING", foreground="orange")
        self.scrolled_text.tag_config("ERROR", foreground="red")
        self.scrolled_text.tag_config("CRITICAL", foreground="red", underline=1)
        # Start polling messages from the queue
        self._after("log", 100, self.poll_log_queue)

        if self.settings["autopilot"] in [True, "true", "True", 1]:
            self.clickStartStop(autopilot=True)
            self.startStopButton.state(["disabled"])

        # One checkCleaniness thread per wiper-equipped camera, not per instance - each watches
        # its own lastImage independently, but all funnel into the same shared clean() (see its
        # doc comment for why cleaning is all-or-nothing across the cameras behind one process).
        self.cleanThreads = []
        self._cleanThreadSerials = set()
        self._ensureCleanThreads()

    def _after(self, chain, delay, func, *args):
        """
        Tkinter after() that remembers its pending id per chain - see runCpp._after().
        """
        self._afterIds[chain] = self.parent.mainframe.after(delay, func, *args)

    def destroy(self):
        """
        Stop this app's after() chains and detach its logging handlers - see runCpp.destroy().
        """
        self._alive = False
        for afterId in self._afterIds.values():
            try:
                self.parent.mainframe.after_cancel(afterId)
            except tk.TclError:
                pass
        self._afterIds = {}
        for logger in (self.logger, self.loggerCpp):
            logger.removeHandler(self.queue_handler)
            logger.removeHandler(self.log_handler)
        self.log_handler.close()

    def _applyConfig(self, cameraConfigs):
        """
        (Re)derive self.name/self.cameras/self.wiperCameras/self.command from cameraConfigs and
        self.configuration. Called once from __init__, and again by reloadFromYaml() every time
        Start is pressed, so editing the deployment YAML and pressing Start picks up the change
        without restarting the GUI. self.logger/self.loggerCpp/self.logDir/the log file handler
        are NOT touched here - see the comment in __init__ for why those stay fixed for the life
        of this instance.

        Parameters
        ----------
        cameraConfigs : list of dict
            Configuration dictionaries for every camera this shared process should manage.

        Raises
        ------
        ValueError
            If two or more cameras in cameraConfigs share the same serialnumber - a copy-paste
            typo in the deployment YAML that would otherwise silently produce duplicate -c flags
            for one serial, ambiguous checkCleaniness/log routing, and only one of the two
            camera's settings actually reaching that physical camera. Raised (not just logged) so
            it can't be missed - callers decide how to handle it: __init__ lets it propagate
            (nothing usable to fall back to on first load), reloadFromYaml() catches it and keeps
            the previously working configuration instead of crashing a running instance.
        """
        self.cameraConfigs = cameraConfigs

        serials = [c["serialnumber"] for c in cameraConfigs]
        duplicateSerials = sorted({s for s in serials if serials.count(s) > 1})
        if duplicateSerials:
            message = (
                "Deployment YAML has more than one camera entry with serialnumber %s - each "
                "camera needs a unique serialnumber. Fix the YAML before continuing."
                % duplicateSerials
            )
            messagebox.showerror(title=None, message=message)
            raise ValueError(message)

        # Shared instrument name for the one CLI process: the C++ side only takes a single -n
        # value. Prefer an explicit top-level "name" key in the deployment YAML (independent of
        # any individual camera's own "name", which stays per-camera - see below). Deployments
        # legitimately give each physical camera its own descriptive name (e.g.
        # "microVISSS_leader"/"microVISSS_follower" for log/status file paths) without that
        # implying anything about which name the merged process itself should report as -n - so
        # falling back to "just use the first camera's name" is inherently ambiguous and worth a
        # warning, but a mismatch is NOT a misconfiguration once a top-level name is given.
        explicitName = self.configuration.get("name")
        self.name = explicitName or cameraConfigs[0]["name"]

        if not explicitName:
            for cc in cameraConfigs[1:]:
                if cc["name"] != self.name:
                    self.logger.warning(
                        "Camera serial %s has name '%s', which differs from the first "
                        "camera's name '%s'. No top-level 'name' key is set in the deployment "
                        "YAML, so the shared -n value for this one process falls back to "
                        "whichever camera happens to be listed first ('%s') - add a top-level "
                        "'name:' key to the deployment YAML to make this explicit and silence "
                        "this warning; each camera's own 'name' can keep differing, it's only "
                        "used for that camera's own log/status file paths."
                        % (cc["serialnumber"], cc["name"], self.name, self.name)
                    )

        # Per-camera bookkeeping - each physical camera still gets its own log dir/latest-image
        # path/status file/config file/wiper port, even though they all share one C++ process.
        self.cameras = []
        for cameraConfig in cameraConfigs:
            serial = cameraConfig["serialnumber"]
            # Final per-camera name is "<shared instrument name>_<this camera's own short
            # name>" (e.g. "microVISSS_leader"), not the raw cameraConfig["name"] value on its
            # own - lets the deployment YAML give each camera just "leader"/"follower" instead of
            # repeating the instrument name in every entry ("microVISSS_leader"/
            # "microVISSS_follower"). This is what actually reaches --name/file paths below; the
            # short cameraConfig["name"] itself is otherwise unused past this point.
            name = f"{self.name}_{cameraConfig['name']}"
            logDir = (
                f"{self.configuration['outdir']}/{self.hostname}_{name}_{serial}/logs"
            )
            try:
                pathlib.Path(logDir).mkdir(parents=True, exist_ok=True)
            except FileExistsError:
                pass
            except PermissionError:
                messagebox.showerror(title=None, message="Cannot create %s" % logDir)
                raise PermissionError

            configFName = None
            if "emergentparameters" in cameraConfig.keys():
                configFName = "/tmp/%s_%s_%s.config" % (
                    name,
                    os.path.basename(self.parent.settings["configFile"]),
                    str(datetime.date.today()),
                )
            else:
                # Critical, not cosmetic: silently running a camera at power-on defaults (no
                # exposure/framerate/etc override) is exactly the kind of gap a human glancing at
                # the console needs to see, not discover later in the recorded data.
                self.logger.warning(
                    "Camera %s (serial %s) has NO emergentparameters section in the deployment "
                    "YAML - it will run at its power-on-default camera settings, no -c flag "
                    "will be passed for it!" % (name, serial)
                )

            self.cameras.append(
                {
                    "config": cameraConfig,
                    "name": name,
                    "serial": serial,
                    "logDir": logDir,
                    # This camera's final derived name (see above, "<self.name>_<short name>") +
                    # serial - matches recordtask.cpp's CreateSymlink calls, which use the Name
                    # TaskParam actually set for THIS camera's RecordTask instance via --name
                    # <serial> <name> (always emitted per camera, see below).
                    "lastImage": f"{self.configuration['outdir']}/{name}_{serial}_latest_0.jpg",
                    "statusDir": f"{self.configuration['outdir']}/{self.hostname}_{name}_{serial}/data",
                    "statusHtmlFile": f"{self.configuration['outdir']}/{self.hostname}_{name}_{serial}/status.html",
                    "configFName": configFName,
                    "serialPortWiper": cameraConfig.get("wiper"),
                }
            )

        self.wiperCameras = [
            c for c in self.cameras if c["serialPortWiper"] is not None
        ]

        binary = f"{self.rootpath}/visss-data-acquisition-EVT/build/visss-data-acquisition-EVT"
        self.command = [
            binary,
            "-s",
            "127.0.0.1",
            self.configuration["outdir"],
            "-n",
            self.name,
            "-i",
            str(self.configuration["newfileinterval"]),
            "-l",
            str(self.configuration["liveratio"]),
            "-m",
            str(self.configuration["minBrightchange"]),
            "-b",
            str(self.configuration.get("bitrateKbps", 10000)),
            "-e",
            str(self.configuration.get("encoding", "p1")),
            "-q",
            str(self.configuration.get("queueDepth", 8)),
        ]
        if self.configuration.get("rotateimage"):
            self.command.append("-r")
        if self.configuration.get("storeallframes"):
            self.command.append("-w")
        if self.configuration.get("site"):
            self.command += ["--site", str(self.configuration["site"])]
        for cam in self.cameras:
            if cam["configFName"] is not None:
                self.command += ["-c", str(cam["serial"]), cam["configFName"]]
        for cam in self.cameras:
            # Each camera's own YAML "name" (e.g. "microVISSS_leader"/"microVISSS_follower"),
            # not self.name (the single shared -n value) - without this, every camera behind
            # this one process would show the same name in its own overlay text/output
            # filenames (_latest_0.jpg, metadata header, ...) regardless of which physical
            # camera actually produced it. main.cpp falls back to -n for any camera not listed
            # here, so this is always safe to include even when every camera's name matches.
            self.command += ["--name", str(cam["serial"]), cam["name"]]
        print(self.command)

    def reloadFromYaml(self):
        """
        Re-read the deployment YAML from disk and re-derive self.configuration/self.cameras/
        self.command from it - called at the top of start() so every Start press picks up
        whatever is currently on disk, without needing a GUI restart.

        If the fresh YAML no longer has "emergent" as this deployment's sdk, or the set of
        camera serials behind this process has changed, the reload is refused (this instance
        would need to be torn down and rebuilt with a different set of cameras entirely, which
        only GUI-level rebuild - see GUI.askopenfile()/buildApps() - can do safely) and the
        previous, already-working self.configuration/self.cameras/self.command are kept as-is.
        """
        freshConfiguration = deepcopy(DEFAULTGENERAL)
        freshConfiguration.update(
            self.parent.read_settings(self.parent.settings["configFile"])
        )

        if freshConfiguration.get("sdk", "teledyne") != "emergent":
            self.logger.warning(
                "reloadFromYaml: deployment YAML no longer has sdk: emergent - keeping the "
                "previously loaded configuration for this running instance. Use the "
                "'Configuration File' button (or restart the GUI) to switch SDKs."
            )
            return

        freshCameraConfigs = []
        for cameraConfig1 in freshConfiguration.get("camera", []):
            cameraConfig = deepcopy(DEFAULTCAMERA)
            cameraConfig.update(cameraConfig1)
            freshCameraConfigs.append(cameraConfig)

        freshSerials = {c["serialnumber"] for c in freshCameraConfigs}
        currentSerials = {c["serial"] for c in self.cameras}
        if freshSerials != currentSerials:
            self.logger.warning(
                "reloadFromYaml: the set of camera serials in the deployment YAML changed "
                "(was %s, now %s) - keeping the previously loaded configuration for this "
                "running instance. Use the 'Configuration File' button (or restart the GUI) "
                "to apply a structurally different camera set."
                % (sorted(currentSerials), sorted(freshSerials))
            )
            return

        # _applyConfig() reads self.configuration internally (outdir/site/etc.), so it has to be
        # in place *before* the call - but roll back to the previous, already-working
        # configuration if _applyConfig() rejects the fresh data, rather than leaving
        # self.configuration pointing at data self.cameras/self.command were never rebuilt from.
        previousConfiguration = self.configuration
        self.configuration = freshConfiguration
        try:
            self._applyConfig(freshCameraConfigs)
        except ValueError:
            # _applyConfig() itself re-validates for duplicate serialnumbers (a genuine typo
            # class the set-equality check above can miss - e.g. [87, 87, 88] vs. a current set
            # of {87, 88} has equal *sets* but a real duplicate) and already showed a messagebox
            # - keep the previously working configuration for this running instance rather than
            # letting a YAML typo crash it mid-run.
            self.configuration = previousConfiguration
            self.logger.warning(
                "reloadFromYaml: rejected (see messagebox) - keeping the previously loaded "
                "configuration for this running instance."
            )
            return
        self.parent.configuration = freshConfiguration
        # Same serial set is guaranteed above, but a camera could have newly gained a "wiper"
        # entry this reload - start a checkCleaniness thread for it now rather than only ever
        # at __init__ time. Cameras that already had one keep their existing thread (which does
        # a fresh self.cameras lookup by serial each iteration, see checkCleaniness) rather than
        # being restarted.
        self._ensureCleanThreads()
        self.logger.info(
            "reloadFromYaml: reloaded deployment YAML and reapplied configuration"
        )

    def _ensureCleanThreads(self):
        """
        Start a checkCleaniness thread for every wiper-equipped camera that doesn't already have
        one running. Safe to call repeatedly (e.g. after every reloadFromYaml()) - tracks which
        serials already have a thread in self._cleanThreadSerials.
        """
        for cam in self.wiperCameras:
            if cam["serial"] in self._cleanThreadSerials:
                continue
            t = Thread(target=self.checkCleaniness, args=(cam["serial"],), daemon=True)
            t.start()
            self.cleanThreads.append(t)
            self._cleanThreadSerials.add(cam["serial"])

    def show_context_menu(self, event):
        """
        Show context menu for copy/paste functionality.

        Parameters
        ----------
        event : tkinter.Event
            The mouse event that triggered the context menu.
        """
        context_menu = tk.Menu(self.scrolled_text, tearoff=0)
        context_menu.add_command(label="Copy", command=self.copy_text)
        context_menu.add_command(label="Select All", command=self.select_all_text)
        context_menu.post(event.x_root, event.y_root)

    def copy_text(self):
        """
        Copy selected text to clipboard.
        """
        try:
            selected_text = self.scrolled_text.get("sel.first", "sel.last")
            self.scrolled_text.clipboard_clear()
            self.scrolled_text.clipboard_append(selected_text)
        except tk.TclError:
            pass

    def select_all_text(self):
        """
        Select all text in the scrolled_text widget.
        """
        self.scrolled_text.tag_add(tk.SEL, "1.0", tk.END)
        self.scrolled_text.mark_set(tk.INSERT, "1.0")
        self.scrolled_text.see(tk.INSERT)

    def writeToStatusFile(self, status):
        """
        Write status information to every camera's own audit-trail status file (one shared
        process behind this instance can still mean several physical cameras, each with their
        own downstream-consumed status.txt - matching the old per-camera-folder convention).

        Parameters
        ----------
        status : str
            Status message to write.
        """
        now = time.time()
        nowD = datetime.datetime.utcfromtimestamp(now)
        statusLine = f"{nowD}, {int(now*1000)}, {status}\n"

        for cam in self.cameras:
            statusDir = (
                f"{cam['statusDir']}/{nowD.year}/" f"{nowD.month:02}/{nowD.day:02}/"
            )
            statusFile = f'{statusDir}/{self.hostname}_{cam["name"]}_'
            statusFile += f'{cam["serial"]}_{nowD.year}'
            statusFile += f"{nowD.month:02}{nowD.day:02}_status.txt"

            try:
                pathlib.Path(statusDir).mkdir(parents=True, exist_ok=True)
            except FileExistsError:
                pass

            if not os.path.isfile(statusFile):
                self.logger.info("Creating status file %s" % statusFile)

            try:
                with open(statusFile, "a") as sf:
                    sf.write(statusLine)
            except Exception as e:
                self.logger.error(e, exc_info=True)

        self.logger.info(status)
        return

    def witeParamFile(self):
        """
        Write every camera's per-camera plain-text "FeatureName value" config file consumed by
        its own -c <serial> <path>, from that camera's config["emergentparameters"] (analogous
        to runCpp's teledyneparameters). Any dict value whose entries are themselves dicts is
        flattened into additional lines (generic version of the old teledyneparameters "IO"
        special case, not tied to that key name). Cameras with no emergentparameters section
        (configFName is None) are skipped - already warned about in __init__.
        """
        for cam in self.cameras:
            if cam["configFName"] is None:
                continue
            self.logger.debug("witeParamFile: opening %s" % cam["configFName"])
            with open(cam["configFName"], "w") as file:
                for k, v in cam["config"]["emergentparameters"].items():
                    if isinstance(v, list):
                        for entry in v:
                            for k1, v1 in entry.items():
                                self.logger.debug(
                                    "witeParamFile: writing: %s %s" % (k1, v1)
                                )
                                file.write("%s %s\n" % (k1, v1))
                    else:
                        self.logger.debug("witeParamFile: writing %s %s" % (k, v))
                        file.write("%s %s\n" % (k, v))

    def clickStartStop(self, autopilot=False):
        """
        Handle start/stop button clicks.

        Parameters
        ----------
        autopilot : bool, optional
            Whether the action was triggered by autopilot, by default False
        """
        if self.running.get().startswith("Idle"):
            if autopilot:
                self.logger.info("Autopilot starts camera")
                self.writeToStatusFile("launch, autopilot")
            else:
                self.logger.info("User starts camera")
                self.writeToStatusFile("start, user")
            self.start(self.command)
        elif self.running.get().startswith("Running"):
            self.logger.info("User stops camera")
            self.writeToStatusFile("stop, user")
            self.quit()
        else:
            pass

    def statusWatcher(self):
        """
        Watch external trigger status and respond accordingly.
        """
        if np.any(self.parent.externalTriggerStatus):
            if self.running.get().startswith("Idle"):
                self.logger.info("External trigger starts camera")
                self.writeToStatusFile("start, trigger")
                self.start(self.command)
            else:
                self.writeToStatusFile("continue, trigger")
        elif ~np.any(self.parent.externalTriggerStatus):
            if self.running.get().startswith("Running"):
                self.logger.info("External trigger stops camera")
                self.writeToStatusFile("stop, trigger")
                self.quit()
            else:
                self.writeToStatusFile("sleep, trigger")
        else:
            raise ValueError(
                "do not understand %s"
                % list(map(list, self.parent.externalTriggerStatus))
            )

    def start(self, command):
        """
        Reload the deployment YAML (see reloadFromYaml()) and start the
        visss-data-acquisition-EVT process (first spawn - see _spawn() for what a
        crash-triggered respawn does differently).

        Parameters
        ----------
        command : list
            Ignored - kept as a parameter for interface parity with runCpp.start(), which
            callers here rely on. self.command is rebuilt fresh by reloadFromYaml() just below
            and used instead, so a value captured before this call (e.g. clickStartStop's
            self.start(self.command)) is intentionally never used.
        """
        self.reloadFromYaml()

        self.running.set("Running: %s" % self.name)
        self.logger.info("Start camera with %s" % self.command)

        for cam in self.wiperCameras:
            self.logger.info(
                "Clean camera %s using port %s" % (cam["name"], cam["serialPortWiper"])
            )
            y = Thread(target=doClean, args=(cam["serialPortWiper"],), daemon=True)
            y.start()

        self.witeParamFile()
        # A genuine (user/autopilot) start is a fresh episode for the crash-restart backoff,
        # see update() - unlike a crash respawn, which goes through _spawn() directly.
        self._failCount = 0
        self._stopRequested = False
        self._spawn()

    def _spawn(self):
        """
        Launch (or relaunch, after an unexpected exit) the C++ process and its output reader.
        Split out from start() since a crash-triggered respawn (see update()) must NOT redo the
        wipe-on-start / witeParamFile() steps - only start() (a genuine user/autopilot/trigger
        start) does those.
        """
        self.process = Popen(
            self.command, stdout=PIPE, stderr=STDOUT, start_new_session=True
        )
        self._spawnMonotonic = time.monotonic()
        q = Queue()
        t = Thread(target=self.reader_thread, args=[q])
        t.daemon = True
        t.start()
        self.update(q)

    def reader_thread(self, q):
        """
        Read subprocess output and put it into the queue.

        Parameters
        ----------
        q : queue.Queue
            Queue to put output lines into.
        """
        try:
            with self.process.stdout as pipe:
                for line in iter(pipe.readline, b""):
                    q.put(line)
        finally:
            q.put(None)

    def update(self, q):
        """
        Update GUI with items from the queue. On the process exiting (line is None): if this was
        a requested stop (quit()/kill() already set self._stopRequested), just finalize idle
        state; otherwise treat it as a crash and respawn after an escalating backoff (the
        Python-side equivalent of the old bash wrapper's `sleep 5` retry loop, now that there's
        no bash layer to own it): attempts 1-10 after 5s each, 11-20 after 10s, 21-30 after
        30s, then 60s - see RETRY_TIERS. The counter resets whenever a run lasted
        RETRY_EPISODE_RESET seconds or longer (cameras were actually back), so a long uptime
        followed by a single crash retries fast again, and a camera that stays gone stops
        flooding the daily log with startup banners.

        Parameters
        ----------
        q : queue.Queue
            Queue containing log messages.
        """
        if not self._alive:
            return
        for line in iter_except(q.get_nowait, Empty):
            if line is None:
                if self._stopRequested:
                    self._resetIdleUI()
                else:
                    # A run that lived RETRY_EPISODE_RESET seconds or longer means the cameras
                    # were actually back - this crash is a new episode, not a continuation of
                    # the previous failure streak (see RETRY_TIERS/RETRY_EPISODE_RESET above).
                    if (
                        self._spawnMonotonic is not None
                        and time.monotonic() - self._spawnMonotonic
                        >= self.RETRY_EPISODE_RESET
                    ):
                        self._failCount = 0
                    self._failCount += 1
                    delay = self.RETRY_DELAY_MAX
                    for maxAttempts, tierDelay in self.RETRY_TIERS:
                        if self._failCount <= maxAttempts:
                            delay = tierDelay
                            break
                    # Keep the literal "Restarting VISSS": display() matches it to write
                    # "start, cpp" into the daily status file.
                    self.logger.info(
                        "Restarting VISSS (crash #%d, next attempt in %.0fs)"
                        % (self._failCount, delay / 1000)
                    )
                    self._after("respawn", delay, self._spawn)
                return
            else:
                line = line.replace(b"\r", b"\n")
                string = line.decode().rstrip()

                # One shared process now speaks for every camera behind it, so every line needs
                # its serial parsed up front (from the "LEVEL-<serial> | ..." prefix) to know
                # which camera's status.html/Clean-button state a STATUS/ERROR line is actually
                # about - a single shared statusHtmlFile doesn't exist anymore, see __init__.
                idField = string.split("|")[0]
                camForLine = None
                if len(idField.split("-")) > 1:
                    serialForLine = idField.split("-")[1].strip()
                    for cam in self.cameras:
                        if str(cam["serial"]) == serialForLine:
                            camForLine = cam
                            break
                # No id (e.g. a general startup ERROR with no specific camera) - affects the
                # whole shared process, so reflect it on every camera's status.html rather than
                # silently dropping it.
                camsForLine = [camForLine] if camForLine is not None else self.cameras

                if line.startswith(b"STATUS"):
                    self.status.set(string)
                    self.statusWidget.config(background="green")
                    # The STATUS line ends with "PTP <status>" (main.cpp's
                    # PrintStatusHeartbeat). Anything but "Slave" means this camera is not
                    # PTP-synced right now - show the widget red even though the pipeline is
                    # otherwise alive.
                    if (
                        "| PTP " in string
                        and string.split("| PTP ", 1)[1].strip() != "Slave"
                    ):
                        self.statusWidget.config(background="red")
                    for cam in camsForLine:
                        writeHTML(cam["statusHtmlFile"], string, "green")
                    if self.wiperCameras:
                        self.CleanButton.state(["!disabled"])
                else:
                    if line.startswith(b"ERROR") or line.startswith(b"FATAL"):
                        self.status.set(string)
                        self.statusWidget.config(background="red")
                        for cam in camsForLine:
                            writeHTML(cam["statusHtmlFile"], string, "red")
                        thisLogger = self.loggerCpp.error
                    elif line.startswith(b"WARNING"):
                        # Without this branch WARNING lines (e.g. "no camera config file given"
                        # from main.cpp) fell through to the plain-INFO branch below and displayed
                        # identically to routine INFO lines - defeating the point of a warning.
                        # scrolled_text's WARNING tag (orange) is already defined, just unused.
                        thisLogger = self.loggerCpp.warning
                    elif line.startswith(b"DEBUG") or line.startswith(b"OPENCV"):
                        thisLogger = self.loggerCpp.debug
                    else:
                        thisLogger = self.loggerCpp.info
                    line4Logger = line.decode().rstrip()
                    if not ((line4Logger.startswith("***") or (line4Logger == ""))):
                        if line4Logger.startswith("BASH"):
                            pass
                        elif camForLine is not None:
                            # "LEVEL-N" here carries a camera serial number, not a small
                            # sequential storage-thread index like the old Teledyne binary - do
                            # not force it through int()/call it a thread number.
                            line4Logger = "Camera%s: %s" % (
                                camForLine["serial"],
                                line4Logger.split("|")[-1],
                            )
                        else:
                            line4Logger = line4Logger.split("|")[-1]
                        thisLogger(line4Logger)

        self._after("update", 100, self.update, q)

    def display(self, record):
        """
        Display a log record in the GUI.

        Parameters
        ----------
        record : logging.LogRecord
            The log record to display.
        """
        # capture VISSS restarts (now logged directly by update(), not relayed from a bash
        # wrapper's stdout - see update()'s comment)
        if "Restarting VISSS" in record.getMessage():
            self.writeToStatusFile("start, cpp")

        msg = self.queue_handler.format(record)

        text = self.scrolled_text.get("1.0", tk.END)
        if len(text) > 500000:
            self.scrolled_text.delete("1.0", tk.END)
            self.scrolled_text.insert(tk.END, text[-50000:])
            self.scrolled_text.see("end")

        self.scrolled_text.insert(tk.END, msg + "\n", record.levelname)
        self.scrolled_text.yview(tk.END)

    def poll_log_queue(self):
        """
        Poll the log queue for new messages to display.
        """
        if not self._alive:
            return
        while True:
            try:
                record = self.log_queue.get(block=False)
            except queue.Empty:
                break
            else:
                self.display(record)
        self._after("log", 100, self.poll_log_queue)

    def _resetIdleUI(self):
        """
        Reset widgets/status to the idle state - the common tail of quit()/kill() and of
        update()'s requested-stop path.
        """
        self.running.set("Idle: %s" % self.name)
        string = "NOT RUNNING (YET)"
        self.status.set(string)
        self.statusWidget.config(background="yellow")
        for cam in self.cameras:
            writeHTML(cam["statusHtmlFile"], string, "yellow")
        self.CleanButton.state(["disabled"])

    def quit(self):
        """
        Gracefully quit the C++ process (SIGTERM - main.cpp's signal handler finalizes whatever
        segment is currently open before exiting).
        """
        self._stopRequested = True
        try:
            os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
            self.logger.debug("quitting")
        except (AttributeError, ProcessLookupError):
            self.logger.error("tried quitting")
        self._resetIdleUI()

    def kill(self):
        """
        Force kill the C++ process.
        """
        self._stopRequested = True
        try:
            os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            self.logger.debug("killing")
        except (AttributeError, ProcessLookupError):
            self.logger.error("tried killing")
        self._resetIdleUI()

    def checkCleaniness(self, serial):
        """
        Periodically check if one camera needs cleaning. One of these runs per wiper-equipped
        camera (see __init__/_ensureCleanThreads), each independently watching its own
        lastImage; whichever one decides a wipe is needed schedules the shared clean() (see its
        doc comment for why cleaning is all-or-nothing across every camera behind this one
        process).

        Looks up its camera dict from self.cameras by serial on every iteration, rather than
        closing over a fixed dict, since reloadFromYaml() replaces self.cameras wholesale on
        every Start - this way an already-running thread keeps watching the right (possibly
        renamed/moved) lastImage path after a reload instead of a stale one.

        Parameters
        ----------
        serial : str
            Serial number of the camera this thread watches (key into self.cameras).
        """
        revisitTime = 60
        while True:
            time.sleep(revisitTime)
            if not self.running.get().startswith("Running"):
                continue

            cam = next((c for c in self.cameras if c["serial"] == serial), None)
            if cam is None:
                self.logger.error(
                    f"checkCleaniness: camera {serial} no longer present, stopping"
                )
                return

            lastImage = cam["lastImage"]
            if not os.path.isfile(lastImage):
                self.logger.error(f"Did not find {lastImage}!")
                continue

            file_mtime = os.path.getmtime(lastImage)
            current_time = time.time()
            age = current_time - file_mtime
            if age > self.configuration["newfileinterval"]:
                self.logger.error(f"Last image too old ({cam['name']}): {age}s!")
                continue

            try:
                img = Image.open(lastImage).convert("L")
                height_offset = 64
                brightnessThreshold = 50
                arr = np.array(img)[height_offset:]
                nPixel = arr.shape[0] * arr.shape[1]
                dark_ratio = np.sum(arr < brightnessThreshold) / nPixel
            except Exception as e:
                self.logger.error(
                    f"Failed to analyze {lastImage} ({cam['name']}): {e}", exc_info=True
                )
                continue

            wiperThreshold = self.configuration.get("wiperThreshold")
            if wiperThreshold is None:
                self.logger.error(
                    "wiperThreshold missing from the deployment YAML, cannot decide when to"
                    " clean"
                )
                continue

            if dark_ratio < (wiperThreshold / 100):
                self.logger.info(
                    f"Image is not blocked ({cam['name']}): {dark_ratio*100}%"
                )
                continue

            self.logger.info(
                f"Image is blocked ({cam['name']}): {dark_ratio*100}%. Cleaning!"
            )
            self._after("clean", 0, self.clean)
            time.sleep(revisitTime)

        return

    def clean(self):
        """
        Clean every wiper-equipped camera behind this process. Stops the shared process first -
        there is only one Start/Stop button for every camera behind this one process (see the
        class doc comment), so cleaning any one camera's lens briefly interrupts recording for
        all of them. That's an inherent trade-off of the merged one-process-per-server design,
        not something this method can avoid on its own; the wipe command itself is just a serial
        write (doClean), independent of whether the C++ binary is running, so if that interruption
        turns out to matter in practice this could be changed to skip the quit()/restart and fire
        doClean() directly instead - not done here since it wasn't asked for.
        """
        self.startStopButton.state(["disabled"])
        self.CleanButton.state(["disabled"])
        for cam in self.wiperCameras:
            self.logger.info(
                "Cleaning camera %s using port %s"
                % (cam["name"], cam["serialPortWiper"])
            )

        if self.running.get().startswith("Running"):
            self.quit()
            for cam in self.wiperCameras:
                y = Thread(target=doClean, args=(cam["serialPortWiper"],), daemon=True)
                y.start()
            self._after("endclean", 5 * 1000, self.endClean)

    def endClean(self):
        """
        Complete the cleaning process and restart if needed.
        """
        self.logger.info("Done cleaning")
        if self.running.get().startswith("Idle"):
            self.start(self.command)
        self.startStopButton.state(["!disabled"])
        self.CleanButton.state(["!disabled"])


def parseSonicLine(data):
    """
    Turn one sonic line "u;v;w;Tv;STAT;CHECK" into display text.

    STAT is a hex byte: bit 0 or bit 5 = sensor error, bit 6 = heating criterion
    exceeded, bit 7 = heating on.

    Returns
    -------
    (str, bool)
        Display text (the raw line if it cannot be parsed) and the sensor error flag.
    """
    fields = data.strip().split(";")
    try:
        u, v, w, tv = (float(f) for f in fields[:4])
        stat = int(fields[4], 16)
    except (ValueError, IndexError):
        return data.strip()[:120], False
    sensorError = bool(stat & 0x21)
    flags = []
    if sensorError:
        flags.append("SENSOR ERROR")
    if stat & 0x80:
        flags.append("heating on")
    if stat & 0x40:
        flags.append("heating criterion")
    text = "u %+.2f  v %+.2f  w %+.2f m/s   Tv %+.2f °C" % (u, v, w, tv)
    if flags:
        text += "   " + ", ".join(flags)
    return text, sensorError


class SonicLogger:
    """
    Runs sonic/sonic_serial_datalogger.py as a subprocess and shows its state in a panel at
    the bottom of the main window: a SONIC field (green = good data in the last SONICTIMEOUT
    s, red = no data, bad data or logger not running, gray = just started), the current file
    name and the latest measurement. The logger is restarted with the same backoff as the
    cameras (RETRY_TIERS) when it stops. If the "sonic" block has an "outdir", the finished
    hourly files are gzipped there every SONICGZIPINTERVAL s in a background thread (this
    replaces the sonic_gzip_files.py cron job).

    Built by GUI.buildApps() and torn down by GUI.destroyApps(), like the camera apps, so
    loading another deployment YAML works without restarting the GUI.
    """

    def __init__(self, parent, sonicConfig):
        """
        Parameters
        ----------
        parent : GUI
            The main GUI (for mainframe, loggerRoot, configuration).
        sonicConfig : dict
            The YAML "sonic" block, must contain "port".
        """
        self.parent = parent
        self.config = deepcopy(SONICDEFAULTS)
        self.config.update(sonicConfig)
        self.logger = parent.loggerRoot.getChild("sonic")

        self._alive = True
        self._afterIds = {}
        self.process = None
        self._spawnMonotonic = None
        self._failCount = 0
        self.lastGood = None  # time.monotonic() of the last DATA line
        self.lastBad = None  # time.monotonic() of the last BAD DATA line
        self.lastBadMessage = ""
        self.sensorError = False  # error bit in STAT of the last measurement
        self.fileName = None
        self.state = None
        self._lastHtml = 0.0
        self._gzipRunning = False

        self.frame = ttk.Frame(parent.mainframe)
        self.frame.pack(side=tk.BOTTOM, fill=tk.X)
        self.stateWidget = ttk.Label(self.frame, text="SONIC", background="gray")
        self.stateWidget.pack(side=tk.LEFT, pady=6, padx=6)
        self.stateTooltip = ToolTip(self.stateWidget)
        self.fileVar = tk.StringVar(value="file: -")
        ttk.Label(self.frame, textvariable=self.fileVar).pack(
            side=tk.LEFT, pady=6, padx=6
        )
        self.dataVar = tk.StringVar(value="last measurement: -")
        ttk.Label(self.frame, textvariable=self.dataVar).pack(
            side=tk.LEFT, pady=6, padx=6, fill=tk.X, expand=True
        )

        self.gzipModule = None
        if self.config["outdir"]:
            try:
                spec = importlib.util.spec_from_file_location(
                    "sonic_gzip_files", os.path.join(SONICDIR, "sonic_gzip_files.py")
                )
                self.gzipModule = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(self.gzipModule)
            except Exception:
                self.gzipModule = None
                self.logger.error(
                    "cannot load sonic_gzip_files.py, no compression", exc_info=True
                )
            else:
                self._after("gzip", SONICGZIPFIRST * 1000, self._startGzip)

        self._spawn()
        self._after("check", SONICUPDATEINTERVAL * 1000, self._check)

    def _after(self, chain, delay, func, *args):
        """Tkinter after() that remembers its pending id per chain - see runCpp._after()."""
        self._afterIds[chain] = self.parent.root.after(delay, func, *args)

    def destroy(self):
        """Stop the logger process, the after() chains and remove the panel."""
        self._alive = False
        for afterId in self._afterIds.values():
            try:
                self.parent.root.after_cancel(afterId)
            except tk.TclError:
                pass
        self._afterIds = {}
        self.stop()
        self.frame.destroy()

    def stop(self):
        """
        Terminate the logger and its comPortSniffer child: both are in their own process
        group (start_new_session), so the sniffer cannot keep the serial port open.
        """
        if self.process is None or self.process.poll() is not None:
            return
        self.logger.info("stopping sonic logger")
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
            self.process.wait(timeout=5)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _spawn(self):
        """Start the logger and the thread reading its output."""
        if not self._alive:
            return
        command = [
            sys.executable,
            "-u",
            # utcnow() warnings on python >= 3.12 would flood the GUI log
            "-W",
            "ignore::DeprecationWarning",
            os.path.join(SONICDIR, "sonic_serial_datalogger.py"),
            "--port",
            str(self.config["port"]),
            "--tempdir",
            str(self.config["tempdir"]),
            "--errorfile",
            str(self.config["errorfile"]),
            "--gui",
            "--statusinterval",
            str(SONICLOGINTERVAL),
        ]
        self.logger.info("starting sonic logger: %s" % " ".join(command))
        self._spawnMonotonic = time.monotonic()
        self.lastGood = None
        try:
            self.process = Popen(
                command, stdout=PIPE, stderr=STDOUT, start_new_session=True
            )
        except OSError:
            self.logger.error("cannot start sonic logger", exc_info=True)
            self.process = None
            self._scheduleRespawn()
            return
        q = Queue()
        Thread(target=self._readerThread, args=(self.process, q), daemon=True).start()
        self._after("read", 100, self._read, q)

    @staticmethod
    def _readerThread(process, q):
        """Put every output line of process into q, then None when it closed stdout."""
        try:
            with process.stdout as pipe:
                for line in iter(pipe.readline, b""):
                    q.put(line)
        finally:
            q.put(None)

    def _scheduleRespawn(self):
        """Respawn with the camera backoff, reset after a run of RETRY_EPISODE_RESET s."""
        if (
            self._spawnMonotonic is not None
            and time.monotonic() - self._spawnMonotonic >= RETRY_EPISODE_RESET
        ):
            self._failCount = 0
        self._failCount += 1
        delay = RETRY_DELAY_MAX
        for maxAttempts, tierDelay in RETRY_TIERS:
            if self._failCount <= maxAttempts:
                delay = tierDelay
                break
        self.logger.warning(
            "sonic logger stopped (#%d), restart in %.0fs"
            % (self._failCount, delay / 1000)
        )
        self._after("respawn", delay, self._spawn)

    def _read(self, q):
        """Handle all queued logger output lines on the Tk main thread."""
        if not self._alive:
            return
        for line in iter_except(q.get_nowait, Empty):
            if line is None:
                returnCode = self.process.wait()
                self.logger.warning("sonic logger exited with code %s" % returnCode)
                self._scheduleRespawn()
                return
            self._parse(line.decode("utf-8", errors="replace").rstrip())
        self._after("read", 100, self._read, q)

    def _parse(self, text):
        """Update the state from one logger line (see the logger's doc string)."""
        if not text.strip():
            return
        now = time.monotonic()
        if " DATA: " in text:
            stamp, data = text.split(" DATA: ", 1)
            self.lastGood = now
            display, self.sensorError = parseSonicLine(data)
            self.dataVar.set("%s UTC: %s" % (stamp, display))
        elif " FILE: " in text:
            self.fileName = text.split(" FILE: ", 1)[1].strip()
            self.fileVar.set("file: %s" % os.path.basename(self.fileName))
            self.logger.info(text)
        elif "BAD DATA" in text:
            self.lastBad = now
            self.lastBadMessage = text
            self.logger.warning(text)
        elif "NO DATA" in text:
            self.logger.warning(text)
        else:
            self.logger.info(text)

    def _check(self):
        """Colour the SONIC field every SONICUPDATEINTERVAL s, log changes, write sonic.html."""
        if not self._alive:
            return
        try:
            now = time.monotonic()
            if self.process is None or self.process.poll() is not None:
                color, state, reason = "red", "fail", "logger not running"
            elif self.lastGood is None:
                if now - self._spawnMonotonic < SONICTIMEOUT:
                    color, state, reason = "gray", "start", "waiting for data"
                else:
                    color, state, reason = (
                        "red",
                        "fail",
                        "no data since start (%ds)" % (now - self._spawnMonotonic),
                    )
            elif now - self.lastGood > SONICTIMEOUT:
                color, state, reason = (
                    "red",
                    "fail",
                    "no data for %ds" % (now - self.lastGood),
                )
            elif self.lastBad is not None and now - self.lastBad < SONICTIMEOUT:
                color, state, reason = (
                    "red",
                    "fail",
                    "bad data %ds ago: %s"
                    % (now - self.lastBad, self.lastBadMessage[:120]),
                )
            elif self.sensorError:
                color, state, reason = "red", "fail", "sensor reports an error (STAT)"
            else:
                color, state, reason = "green", "ok", "receiving data"
            self.stateWidget.config(background=color)
            self.stateTooltip.settext("SONIC on %s: %s" % (self.config["port"], reason))
            changed = state != self.state
            if changed and self.state is not None:
                if state == "fail":
                    self.logger.warning(
                        "SONIC %s -> %s: %s" % (self.state, state, reason)
                    )
                else:
                    self.logger.info("SONIC %s -> %s: %s" % (self.state, state, reason))
            self.state = state
            if changed or time.time() - self._lastHtml > SONICHTMLINTERVAL:
                self._writeHtml(color, reason)
        except tk.TclError:
            return
        except Exception:
            self.logger.error("sonic check failed", exc_info=True)
        self._after("check", SONICUPDATEINTERVAL * 1000, self._check)

    def _writeHtml(self, color, reason):
        """Write {outdir}/sonic.html, next to status.html/health.html."""
        self._lastHtml = time.time()
        outdir = self.parent.configuration.get("outdir")
        if not outdir:
            return
        try:
            lines = [
                "sonic, %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
                "state: %s" % reason,
                self.fileVar.get(),
                self.dataVar.get(),
            ]
            writeHTML("%s/sonic.html" % outdir, "\n".join(lines), color)
        except Exception as exception:
            self.logger.warning("cannot write sonic.html: %s" % exception)

    def _startGzip(self):
        """Start one compression run in a thread, then schedule the next one."""
        if not self._alive:
            return
        if not self._gzipRunning:
            self._gzipRunning = True
            skip = [os.path.basename(self.fileName)] if self.fileName else []
            Thread(target=self._gzipThread, args=(skip,), daemon=True).start()
        self._after("gzip", SONICGZIPINTERVAL * 1000, self._startGzip)

    def _gzipThread(self, skip):
        """
        Gzip every finished hourly file. Runs outside the Tk thread and only uses the
        (thread-safe) logger. The current file is skipped by name - so no lsof is needed -
        plus anything modified in the last SONICGZIPMINAGE s, as a safeguard.
        """
        try:
            done = self.gzipModule.compress_files(
                self.config["tempdir"],
                self.config["outdir"],
                skip=skip,
                minAge=SONICGZIPMINAGE,
                checkOpen=False,
                log=self.logger.debug,
            )
            if done:
                self.logger.info("sonic: gzipped %s" % ", ".join(done))
        except Exception:
            self.logger.error("sonic compression failed", exc_info=True)
        finally:
            self._gzipRunning = False


class GUI(object):
    """
    Main GUI class for VISSS data acquisition.

    This class manages the graphical user interface, handles configuration
    loading, and controls multiple camera processes.

    Attributes
    ----------
    rootpath : str
        Root path of the application.
    loggerRoot : logging.Logger
        Root logger for the application.
    hostname : str
        Hostname of the machine.
    externalTriggerStatus : list
        List of deques tracking external trigger status.
    settings : dict
        Application settings.
    configuration : dict
        Global configuration.
    autopilot : tk.IntVar
        Variable for autopilot state.
    apps : list
        List of runCpp instances.
    root : tkinter.Tk
        Main Tkinter window.
    mainframe : ttk.Frame
        Main frame container.
    """

    def __init__(self, loglevel):
        """
        Initialize the GUI class.

        Parameters
        ----------
        loglevel : str
            Logging level for the application.
        """
        # abspath does NOT follow symlinks: when invoked via the old
        # data-acquisition/launch_visss_data_acquisition.py symlink, this still resolves to
        # data-acquisition/, so runCpp's "{rootpath}/launch_visss_data_acquisition.sh" reference
        # keeps working unchanged.
        self.rootpath = os.path.dirname(os.path.abspath(__file__))
        # realpath DOES follow the symlink back to this file's true location
        # (data-acquisition-emergent/), which is what EmergentInstrument needs to find
        # visss-data-acquisition-EVT/build/visss-data-acquisition-EVT.
        self.emergentRootpath = os.path.dirname(os.path.realpath(__file__))

        logging.basicConfig(level=loglevel, format=LOGFORMAT)
        self.loggerRoot = logging.getLogger("Python")
        self.loggerRoot.info("Launching GUI")
        self.loggerRoot.debug("Rootpath %s" % self.rootpath)
        self.loggerRoot.debug("Emergent rootpath %s" % self.emergentRootpath)

        self.hostname = gethostname()
        # self.getSerialNumbers()
        self.externalTriggerStatus = [[]]

        self.settings = deepcopy(DEFAULTGUI)
        self.settings.update(self.read_settings(SETTINGSFILE))
        # reset geometery if broken

        if self.settings["geometry"].startswith("1x1"):
            self.settings["geometry"] = DEFAULTGUI["geometry"]

        self.sunAltitude = 999
        self.sunOldAltitude = 999

        # className sets WM_CLASS so the GNOME dock can match this window back to
        # visss_gui.desktop's StartupWMClass (plain tk.Tk() leaves WM_CLASS at the Tkinter
        # default ("tk", "Tk") - shared by every Tk app on the system, so the shell has nothing
        # distinctive to match against and never shows the running-indicator dot on the dock icon).
        self.root = tk.Tk(className="visss_gui")

        self.root.title("VISSS data acquisition")
        self.root.bind("<Configure>", self.save_settings)
        self.root.geometry(self.settings["geometry"])

        # mainframe = tttk.Frame(self.root, padding="3 3 12 12")
        # mainframe.grid(column=0, row=0, sticky=(tk.N, tk.W, tk.E, tk.S))

        self.mainframe = ttk.Frame(self.root)
        self.mainframe.pack(fill=tk.BOTH, expand=1)

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)

        config = ttk.Frame(self.mainframe)
        config.pack(side=tk.TOP, fill=tk.X)
        button = ttk.Button(
            config, text="Configuration File", command=lambda: self.askopenfile()
        )

        button.pack(side=tk.LEFT, anchor=tk.NW, pady=6, padx=(6, 0))

        try:
            statusStr = self.settings["configFile"].split("/")[-1]
        except AttributeError:
            statusStr = "None"
        status = ttk.Label(config, text=statusStr)
        status.pack(side=tk.LEFT, pady=6, padx=(6, 0))

        self.appsConfigFrame = config

        # System health fields (CAMERA / DHCP / NIC / PTP), see _pollHealth(). Created here and NOT in
        # buildApps(): they do not depend on the deployment YAML, so destroyApps() must not
        # touch them. Packed in reversed order so the strip reads "CAMERA DHCP NIC PTP" left to
        # right.
        self.healthWidgets = {}
        self.healthTooltips = {}
        self.healthStates = (
            {}
        )  # last seen state per check, for change logging in _pollHealth
        for check, label in reversed(HEALTHLABELS):
            widget = ttk.Label(config, text=label, background="gray")
            widget.pack(side=tk.RIGHT, pady=6, padx=6)
            self.healthWidgets[check] = widget
            self.healthTooltips[check] = ToolTip(widget)
        self.root.after(1000, self._pollHealth)

        # Whole-screen screenshot chain (see _takeScreenshot): like _pollHealth, started once and
        # running for the life of the GUI, independent of buildApps()/destroyApps() cycles.
        self.root.after(1000, self._takeScreenshot)

        self.autopilot = tk.IntVar()
        self.apps = []
        self.triggerWidgets = []
        self._triggerGeneration = 0
        # Results handed back from _fetchExternalTrigger() worker threads (see its comment) -
        # drained on the main thread by _pollTriggerResults(), started once below and running
        # for the life of the GUI, independent of buildApps()/destroyApps() cycles.
        self._triggerResultQueue = Queue()
        self._triggerInFlight = collections.defaultdict(bool)
        self.root.after(100, self._pollTriggerResults)

        self.sonic = None
        self.configuration = deepcopy(DEFAULTGENERAL)
        self.configuration.update(self.read_settings(self.settings["configFile"]))
        self.buildApps()

        return

    def buildApps(self):
        """
        (Re)build every per-camera app (runCpp/EmergentInstrument instance + its GUI widgets)
        and the external-trigger polling loop from self.configuration, which must already be
        set (see __init__ and askopenfile()). Safe to call again after destroyApps() to load a
        genuinely different deployment YAML without restarting the GUI - each call bumps
        self._triggerGeneration so any still-rescheduling queryExternalTrigger loop from a
        previous call stops itself instead of running alongside the new one (see that method's
        doc comment).
        """
        config = self.appsConfigFrame

        sdk = self.configuration.get("sdk", "teledyne")
        if sdk not in ("teledyne", "emergent"):
            raise ValueError(
                "configuration['sdk'] must be 'teledyne' or 'emergent', got %s" % sdk
            )

        # Every key an app is about to index into self.configuration with, checked up front:
        # read_settings() returns {} for a missing/broken YAML (it already reported that), and
        # without this the first KeyError landed deep inside runCpp.__init__/_applyConfig with
        # a traceback instead of a message naming the file and the missing key.
        missingKeys = [k for k in REQUIREDCONFIG[sdk] if k not in self.configuration]

        # Sonic panel first: pack() gives space in packing order, so the bottom panel has to
        # be packed before the camera columns (side=LEFT, full height) take everything.
        sonicConfig = self.configuration.get("sonic")
        if sonicConfig is not None:
            if isinstance(sonicConfig, dict) and sonicConfig.get("port"):
                self.sonic = SonicLogger(self, sonicConfig)
            else:
                message = "Configuration %s: 'sonic' needs a 'port', sonic ignored" % (
                    self.settings["configFile"]
                )
                self.loggerRoot.error(message)
                messagebox.showerror(title=None, message=message)
        if ("camera" in self.configuration.keys()) and missingKeys:
            message = "Configuration %s cannot be used, missing key(s): %s" % (
                self.settings["configFile"],
                ", ".join(missingKeys),
            )
            self.loggerRoot.error(message)
            messagebox.showerror(title=None, message=message)
        elif "camera" in self.configuration.keys():
            cameraConfigs = []
            for cameraConfig1 in self.configuration["camera"]:
                cameraConfig = deepcopy(DEFAULTCAMERA)
                cameraConfig.update(cameraConfig1)
                cameraConfigs.append(cameraConfig)

            if sdk == "teledyne":
                # One runCpp per camera - the old binary is fundamentally one-camera-per-process,
                # unchanged from before this file supported "emergent" too.
                for cameraConfig in cameraConfigs:
                    thisCamera = runCpp(self, cameraConfig)
                    self.apps.append(thisCamera)
                    self.loggerRoot.addHandler(thisCamera.queue_handler)
                    self.loggerRoot.addHandler(thisCamera.log_handler)
                    self.loggerRoot.debug("Adding %s camera " % cameraConfig)
            else:
                # One EmergentInstrument for every "emergent" camera together, not one per
                # camera - the new binary auto-discovers and manages every camera on the servers
                # it's given in a single process. Instantiating one EmergentInstrument per camera
                # entry would spawn multiple client processes racing to open the same physical
                # cameras (confirmed as a real bug, not hypothetical: two GUI columns, only one
                # camera ever actually got its -c config applied) - see the class doc comment.
                thisInstrument = EmergentInstrument(self, cameraConfigs)
                self.apps.append(thisInstrument)
                self.loggerRoot.addHandler(thisInstrument.queue_handler)
                self.loggerRoot.addHandler(thisInstrument.log_handler)
                self.loggerRoot.debug("Adding %s cameras " % cameraConfigs)

        self.autopilotChkBttn = ttk.Checkbutton(
            config,
            text="Autopilot",
            command=self.click_autopilot,
            variable=self.autopilot,
        )
        self.autopilotChkBttn.pack(side=tk.LEFT, pady=6, padx=6)
        if self.settings["autopilot"]:
            self.autopilotChkBttn.invoke()

        if ("externalTrigger" in self.configuration.keys()) and (
            self.configuration["externalTrigger"] is not None
        ):
            self.triggerHtmlFile = (
                f"{self.configuration['outdir']}/externalTrigger.html"
            )

            writeHTML(self.triggerHtmlFile, "no trigger", "gray")

            self.externalTriggerStatus = []
            generation = self._triggerGeneration
            for ee, externalTrigger in enumerate(self.configuration["externalTrigger"]):
                self.externalTriggerStatus.append(
                    collections.deque(maxlen=externalTrigger["nBuffer"])
                )

                trigger = tk.StringVar()
                string = "%s: -" % externalTrigger["name"]
                trigger.set(string)

                triggerWidget = ttk.Label(config, textvariable=trigger, width=40)
                triggerWidget.pack(side=tk.RIGHT, pady=6, padx=6)
                triggerWidget.config(background="yellow")
                self.triggerWidgets.append(triggerWidget)

                writeHTML(self.triggerHtmlFile, string, "yellow")

                self.loggerRoot.info(
                    "STARTING polling for %s trigger" % externalTrigger
                )

                # Scheduled on the Tk main thread rather than started as a Thread:
                # queryExternalTrigger touches Tk widgets (and calls statusWatcher(), which
                # starts/stops camera processes), and Tk may only be used from the thread
                # running the mainloop. Every call after the first was already on the main
                # thread via root.after() - this first one was the odd one out.
                self.root.after(
                    0,
                    partial(
                        self.queryExternalTrigger,
                        ee,
                        trigger,
                        triggerWidget,
                        generation,
                        **externalTrigger,
                    ),
                )
        else:
            self.externalTriggerStatus = [[]]

    def destroyApps(self):
        """
        Tear down every app built by buildApps() - stops any running C++ process, destroys its
        GUI frame, and clears the external-trigger widgets/state - so a subsequent buildApps()
        call (from askopenfile()) starts from a clean slate for a possibly-different deployment
        YAML, without restarting the whole GUI/Tk root.

        Bumps self._triggerGeneration so old queryExternalTrigger self.root.after() chains stop
        rescheduling themselves (see that method's doc comment) rather than continuing to poll
        for a deployment that's no longer loaded.
        """
        for app in self.apps:
            if app.running.get().startswith("Running"):
                app.quit()
            # Detach from the root logger before destroy() closes the handlers - buildApps()
            # is what attached them, so this is where they have to come off again, otherwise
            # every later loggerRoot record is still queued for a GUI that no longer exists.
            self.loggerRoot.removeHandler(app.queue_handler)
            self.loggerRoot.removeHandler(app.log_handler)
            app.destroy()
            app.frame1.destroy()
        self.apps = []

        self._triggerGeneration += 1
        for triggerWidget in self.triggerWidgets:
            triggerWidget.destroy()
        self.triggerWidgets = []
        self.externalTriggerStatus = [[]]

        if hasattr(self, "autopilotChkBttn"):
            self.autopilotChkBttn.destroy()

        if self.sonic is not None:
            self.sonic.destroy()
            self.sonic = None

    def getSerialNumbers(self):
        """
        Get serial numbers of connected cameras.
        """
        self.loggerRoot.debug("getting serial numbers")

        self.serialNumbers = {}
        p = Popen("lsgev -v", shell=True, stdout=PIPE, stderr=STDOUT)
        for line in p.stdout.readlines():
            line = line.decode()
            if line.startswith("0 cameras detected"):
                self.serialNumbers = None
                return
            ip = line.split("]")[1].split("[")[1]
            serial = line.split("]")[-2].split(":")[-1]
            self.serialNumbers[ip] = serial
        retval = p.wait()
        self.loggerRoot.info("got serial numbers: %s" % self.serialNumbers)

    def click_autopilot(self):
        """
        Handle autopilot checkbox toggle.
        """
        self.save_settings(None)
        self.loggerRoot.info("Autopilot set to %s" % bool(self.autopilot.get()))
        for app in self.apps:
            if self.autopilot.get():
                app.startStopButton.state(["disabled"])
            else:
                app.startStopButton.state(["!disabled"])
                if len(self.externalTriggerStatus) > 0:
                    try:
                        self.externalTriggerStatus[0][0] = True
                    except IndexError:
                        self.externalTriggerStatus[0].append(True)

    def askopenfile(self):
        """
        Open file dialog to select a different deployment YAML, tear down every currently
        running app (stopping its C++ process first if needed) and rebuild from the new file -
        no GUI restart needed, even if the new file has a different camera set or SDK than the
        one currently loaded.
        """
        file = filedialog.askopenfilename(filetypes=[("YAML files", ".yaml")])
        if file:
            self.settings["configFile"] = file
            self.save_settings(None)

            self.configuration = deepcopy(DEFAULTGENERAL)
            self.configuration.update(self.read_settings(file))

            self.destroyApps()
            self.buildApps()
        else:
            messagebox.showerror(title=None, message="File not found")

    def read_settings(self, fname):
        """
        Read settings from a YAML file.

        Parameters
        ----------
        fname : str
            Path to the settings file.

        Returns
        -------
        dict
            Dictionary containing the settings.
        """
        self.loggerRoot.info("read_settings: %s" % fname)
        if fname is None:
            return {}

        try:
            with open(fname, "r") as stream:
                settings = yaml.safe_load(stream)
        except (FileNotFoundError, yaml.YAMLError) as e:
            self.loggerRoot.error(e, exc_info=True)
            messagebox.showerror(title=None, message="File %s not found" % fname)
            settings = {}
        else:
            for k in [
                "storeallframes",
                "autopilot",
                "querygain",
                "rotateimage",
                "noptp",
            ]:
                if k in settings.keys():
                    settings[k] = convert2bool(settings[k])

        self.loggerRoot.info("read_settings: %s" % settings)
        return settings

    def save_settings(self, event):
        """
        Save current settings to file.

        Parameters
        ----------
        event : tkinter.Event
            Tkinter event that triggered the save.
        """
        # it is called to often event though window size is not changing
        if event is not None:
            if self.settings["geometry"] == self.root.geometry():
                return
        # gather setings
        self.settings["geometry"] = self.root.geometry()
        self.settings["autopilot"] = bool(self.autopilot.get())

        # write settings
        with open(SETTINGSFILE, "w+") as stream:
            yaml.dump(
                self.settings, stream, default_flow_style=False, allow_unicode=True
            )
        self.loggerRoot.info("save_settings: %s" % self.settings)
        return

    def killall(self):
        """
        Kill all running processes and close the GUI.
        """
        self.loggerRoot.info("Closing GUI")
        for app in self.apps:
            app.writeToStatusFile("terminate, user")
            app.quit()
        if self.sonic is not None:
            self.sonic.destroy()
            self.sonic = None
        self.root.destroy()

    def sunIsUp(self):
        """
        Check if the sun is currently above the horizon.

        Returns
        -------
        bool
            True if sun altitude is >= 0, False otherwise.
        """
        now = datetime.datetime.now(datetime.timezone.utc)
        longitude = self.configuration["longitude"]
        latitude = self.configuration["latitude"]
        self.sunAltitude = int(round(solar.get_altitude(latitude, longitude, now)))

        if (self.sunAltitude >= 0) and (self.sunOldAltitude < 0):
            self.loggerRoot.info("sunIsUp: sunrise detected")

        if (self.sunAltitude < 0) and (self.sunOldAltitude >= 0):
            self.loggerRoot.info("sunIsUp: sunset detected")

        self.sunOldAltitude = deepcopy(self.sunAltitude)

        return self.sunAltitude >= 0

    def queryExternalTrigger(
        self,
        nn,
        trigger,
        triggerWidget,
        generation,
        name,
        address,
        interval,
        threshold,
        minMax,
        stopOnTimeout,
        nBuffer,
        nightOnly,
    ):
        """
        Query external trigger status periodically.

        Parameters
        ----------
        nn : int
            Index of the trigger.
        trigger : tk.StringVar
            Variable to store trigger status.
        triggerWidget : ttk.Label
            Widget to display trigger status.
        generation : int
            Value of self._triggerGeneration when this trigger's polling loop was started - if
            it no longer matches self._triggerGeneration (buildApps() was called again, e.g. a
            new deployment YAML was loaded via askopenfile()), this call is from a superseded
            self.root.after() chain and stops rescheduling itself instead of running forever
            alongside the new deployment's own trigger threads.
        name : str
            Name of the trigger.
        address : str
            Address to query for trigger data.
        interval : int
            Interval between queries in seconds.
        threshold : float
            Threshold value for trigger condition.
        minMax : str
            Comparison operator ('min' or 'max').
        stopOnTimeout : bool
            Whether to stop measurement on timeout.
        nBuffer : int
            Size of the trigger status buffer.
        nightOnly : bool
            Whether to only trigger during nighttime.
        """
        if generation != self._triggerGeneration:
            return

        if not bool(self.autopilot.get()):
            triggerWidget.config(background="gray")
            trigger.set("external trigger disabled")
            writeHTML(self.triggerHtmlFile, "external trigger disabled", "gray")
            self.root.after(
                100,
                lambda: self.queryExternalTrigger(
                    nn,
                    trigger,
                    triggerWidget,
                    generation,
                    name,
                    address,
                    interval,
                    threshold,
                    minMax,
                    stopOnTimeout,
                    nBuffer,
                    nightOnly,
                ),
            )  # schedule next update
            return

        elif nightOnly and self.sunIsUp():
            triggerWidget.config(background="green")
            trigger.set(f"sun is at {self.sunAltitude}° - external trigger disabled")
            writeHTML(
                self.triggerHtmlFile,
                f"sun is at {self.sunAltitude}° - external trigger disabled",
                "gray",
            )
            self.root.after(
                interval * 1000,
                lambda: self.queryExternalTrigger(
                    nn,
                    trigger,
                    triggerWidget,
                    generation,
                    name,
                    address,
                    interval,
                    threshold,
                    minMax,
                    stopOnTimeout,
                    nBuffer,
                    nightOnly,
                ),
            )  # schedule next update

            # start measurements if required:
            self.externalTriggerStatus[nn].append(True)
            for app in self.apps:
                app.statusWatcher()

            return

        self.root.after(
            interval * 1000,
            lambda: self.queryExternalTrigger(
                nn,
                trigger,
                triggerWidget,
                generation,
                name,
                address,
                interval,
                threshold,
                minMax,
                stopOnTimeout,
                nBuffer,
                nightOnly,
            ),
        )  # schedule next update - independent of how long the fetch below takes

        if minMax == "min":
            oper = operator.ge
        elif minMax == "max":
            oper = operator.le
        else:
            raise ValueError("minMax must be min or max")

        stopOnTimeout = convert2bool(stopOnTimeout)
        # Validates nightOnly the same way the pre-split code did (its converted value was never
        # actually used again - the truthy check above uses the raw parameter) - kept as-is
        # rather than silently dropping the validation while splitting this method.
        convert2bool(nightOnly)

        # urllib.request.urlopen()'s 10s timeout used to run inline on the Tk main thread,
        # freezing the whole GUI (every camera's status update, Start/Stop, everything) for up
        # to 10s whenever the trigger server was unreachable or slow. The fetch itself now runs
        # in a worker thread (_fetchExternalTrigger, which must not touch any Tk object) and
        # hands its result back through self._triggerResultQueue, drained on the main thread by
        # _pollTriggerResults().
        if self._triggerInFlight[nn]:
            # The previous fetch for this trigger hasn't come back yet - skip rather than pile
            # up concurrent requests every `interval` seconds against an unresponsive server.
            self.loggerRoot.warning(
                "queryExternalTrigger: previous request for %s still in flight, skipping"
                % name
            )
            return
        self._triggerInFlight[nn] = True

        t = Thread(
            target=self._fetchExternalTrigger,
            args=(
                nn,
                generation,
                trigger,
                triggerWidget,
                name,
                address,
                interval,
                threshold,
                oper,
                stopOnTimeout,
                nBuffer,
            ),
            daemon=True,
        )
        t.start()

    def _fetchExternalTrigger(
        self,
        nn,
        generation,
        trigger,
        triggerWidget,
        name,
        address,
        interval,
        threshold,
        oper,
        stopOnTimeout,
        nBuffer,
    ):
        """
        Worker-thread half of queryExternalTrigger: the network fetch plus pure computation
        (JSON decode, threshold comparison), none of which may touch a Tkinter object - Tkinter
        is not thread-safe, and this runs off the main thread. The result is handed back via
        self._triggerResultQueue for _pollTriggerResults()/_applyTriggerResult() to apply on the
        main thread, mirroring how QueueHandler/log_queue already relay C++ subprocess output
        from a background thread to the GUI elsewhere in this file.

        Parameters mirror queryExternalTrigger's identically named ones, plus `oper` (already
        resolved from minMax) and `generation`, carried through so the result can be dropped if
        it turns out to belong to a deployment that has since been torn down.
        """
        now = np.datetime64("now")
        try:
            response = (
                urllib.request.urlopen(address, timeout=10).read().decode("utf-8")
            )
        except (HTTPError, URLError) as error:
            self.loggerRoot.error(
                "queryExternalTrigger: Data not retrieved because %s URL: %s",
                error,
                address,
            )
            continueMeasurement = not stopOnTimeout
            measurement = "NO RESPONSE"
            unit = ""
            timestamp = now
        else:
            data = json.loads(response)[name]
            self.loggerRoot.info("queryExternalTrigger: response %s" % str(data))

            timestamp = np.datetime64(data["timestamp"])
            timeCond = now - timestamp < np.timedelta64(
                TRIGGERINTERVALLFACTOR * int(interval), "s"
            )
            if timeCond:
                continueMeasurement = oper(float(data["measurement"]), threshold)
            else:
                self.loggerRoot.error(
                    "queryExternalTrigger: Data too old %s" % timestamp
                )
                continueMeasurement = not stopOnTimeout

            measurement = "%g" % data["measurement"]
            unit = data["unit"]

        self._triggerResultQueue.put(
            {
                "nn": nn,
                "generation": generation,
                "trigger": trigger,
                "triggerWidget": triggerWidget,
                "name": name,
                "measurement": measurement,
                "unit": unit,
                "timestamp": timestamp,
                "continueMeasurement": continueMeasurement,
                "nBuffer": nBuffer,
            }
        )

    def _pollTriggerResults(self):
        """
        Drain _fetchExternalTrigger() results onto the main thread - see that method's comment.
        Started once from __init__ and runs for the life of the GUI: unlike the per-deployment
        trigger polling chains, this has nothing deployment-specific to guard against, since
        _applyTriggerResult() itself checks each result's generation before touching anything.
        """
        for result in iter_except(self._triggerResultQueue.get_nowait, Empty):
            self._applyTriggerResult(result)
        self.root.after(100, self._pollTriggerResults)

    def _takeScreenshot(self):
        """
        Write a screenshot of the whole screen to {outdir}/{hostname}_screenshot.png every
        SCREENSHOTINTERVAL seconds - a stable path showing what the operator sees (launcher GUI,
        live image window, terminal), for remote inspection of the instrument PC. The hostname
        prefix follows the naming of the data files, so leader and follower screenshots stay
        distinguishable when both outdirs are viewed side by side.

        Started once from __init__ and runs for the life of the GUI, independent of
        buildApps()/destroyApps() cycles, like _pollHealth/_pollTriggerResults.

        ffmpeg x11grab does the capture: ffmpeg is already required by the C++ recorders, so no
        new package. The image is published atomically (ffmpeg writes a hidden tmp file, then
        os.replace()) so a reader never sees a half-written image.

        Deliberately silent: success and failure alike never log - the GUI log would fill up with
        a line per interval. No display (SSH session, X server gone), no deployment YAML loaded,
        ffmpeg failing: skip this round and try again at the next tick; never raise, never take
        the GUI down.
        """
        try:
            self._takeScreenshotInner()
        except tk.TclError:
            # The window is going away - stop polling instead of rescheduling on a dead root.
            return
        except Exception:
            # Never take the GUI down over a screenshot - and stay silent (see docstring).
            pass
        self.root.after(SCREENSHOTINTERVAL * 1000, self._takeScreenshot)

    def _takeScreenshotInner(self):
        """
        One screenshot round: grab the whole X screen with ffmpeg x11grab and atomically publish
        {outdir}/{hostname}_screenshot.png. Returns without doing anything when there is nothing
        to do yet (no display, no outdir); every failure is deliberately silent - see
        _takeScreenshot().
        """
        outdir = self.configuration.get("outdir")
        display = os.environ.get("DISPLAY")
        if not outdir or not display:
            return
        tmpFile = "%s/.%s_screenshot.tmp.png" % (outdir, self.hostname)
        capture = run(
            [
                "ffmpeg",
                "-loglevel", "error",
                "-f", "x11grab",
                "-video_size",
                "%dx%d"
                % (self.root.winfo_screenwidth(), self.root.winfo_screenheight()),
                "-i", display,
                "-frames:v", "1",
                "-y",
                tmpFile,
            ],
            stdin=DEVNULL,
            stdout=DEVNULL,
            stderr=DEVNULL,
            timeout=10,
            check=False,
        )
        if capture.returncode == 0 and os.path.isfile(tmpFile):
            os.replace(tmpFile, "%s/%s_screenshot.png" % (outdir, self.hostname))
        else:
            # Failed or killed mid-write (timeout): never publish a partial image.
            try:
                os.remove(tmpFile)
            except OSError:
                pass

    def _pollHealth(self):
        """
        Update the CAMERA/DHCP/NIC/PTP health fields from /run/visss/health.json (written every 60 s by
        scripts/visss_health.py, run by systemd's visss_health.timer - see that script for the
        exact contract). The file is tiny tmpfs JSON, so reading it on the Tk main thread every
        10 s is fine. Colour code: green = ok, yellow = warn (e.g. NIC link one standard step
        below the desired speed), red = failed, gray = not configured on this
        machine (state "na"); a file older than HEALTHMAXAGE means the checker itself stopped
        running (all fields red, "<NAME>: stale"); a missing or unparsable file means no data
        (all fields gray, tooltip "no health data"). Must never raise - a broken health file
        must never take the GUI down - and keeps working when the health timer is not installed.
        """
        try:
            self._pollHealthInner()
        except tk.TclError:
            # The window is going away - stop polling instead of rescheduling on a dead root.
            return
        except Exception:
            self.loggerRoot.error("health polling failed", exc_info=True)
        self.root.after(10000, self._pollHealth)

    def _pollHealthInner(self):
        """
        One health poll: read+parse HEALTHFILE, colour the fields, log state changes, mirror the
        state to {outdir}/health.html. All widget/log work happens on the Tk main thread.
        """
        try:
            with open(HEALTHFILE) as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("checks"), dict)
            or not isinstance(data.get("timestamp"), (int, float))
        ):
            states = {
                check: ("gray", label, "no health data", "nodata", "no health data")
                for check, label in HEALTHLABELS
            }
            htmlColor = "gray"
        elif time.time() - data["timestamp"] > HEALTHMAXAGE:
            states = {
                check: (
                    "red",
                    "%s: stale" % label,
                    "health check not running",
                    "stale",
                    "health check not running",
                )
                for check, label in HEALTHLABELS
            }
            htmlColor = "red"
        else:
            states = {}
            htmlColor = "green"
            for check, label in HEALTHLABELS:
                entry = data["checks"].get(check)
                state = entry.get("state") if isinstance(entry, dict) else None
                message = entry.get("message") if isinstance(entry, dict) else ""
                text = label
                if check in HEALTHCOUNTED and isinstance(entry, dict):
                    ok, total = entry.get("ok"), entry.get("total")
                    if isinstance(ok, int) and isinstance(total, int) and total > 1:
                        text = "%s %d/%d" % (label, ok, total)
                if state == "fail":
                    states[check] = (
                        "red",
                        text,
                        "%s: %s" % (label, message),
                        "fail",
                        message,
                    )
                    htmlColor = "red"
                elif state == "warn":
                    states[check] = (
                        "yellow",
                        text,
                        "%s: %s" % (label, message),
                        "warn",
                        message,
                    )
                    if htmlColor != "red":
                        htmlColor = "yellow"
                elif state == "ok":
                    states[check] = (
                        "green",
                        text,
                        "%s: %s" % (label, message),
                        "ok",
                        message,
                    )
                else:
                    # "na" (or an unknown state): not configured on this machine, gray.
                    states[check] = (
                        "gray",
                        label,
                        "%s: %s" % (label, message),
                        "na",
                        message,
                    )
        for check, label in HEALTHLABELS:
            color, text, tooltip, logState, message = states[check]
            self.healthWidgets[check].config(background=color, text=text)
            self.healthTooltips[check].settext(tooltip)
            self._logHealthChange(check, logState, message)
        self._writeHealthHtml(htmlColor, states)

    def _logHealthChange(self, check, newState, message):
        """
        Log a health check's state change (compared with the previous poll): warning when it
        failed or only warned, info otherwise, always including the full message.
        """
        oldState = self.healthStates.get(check)
        if oldState == newState:
            return
        self.healthStates[check] = newState
        text = "health: %s%s: %s" % (
            "" if oldState is None else "%s -> " % oldState,
            newState,
            message,
        )
        if newState in ("fail", "warn"):
            self.loggerRoot.warning(text)
        else:
            self.loggerRoot.info(text)

    def _writeHealthHtml(self, htmlColor, states):
        """
        Mirror the health state onto the same web status pages as the existing status.html
        files, so the health fields are also visible when no GUI is running. Skipped when no
        outdir is configured (before a deployment YAML is loaded).
        """
        outdir = self.configuration.get("outdir")
        if not outdir:
            return
        try:
            lines = ["health check, %s" % time.strftime("%Y-%m-%d %H:%M:%S")]
            for check, label in HEALTHLABELS:
                _, _, _, logState, message = states[check]
                lines.append("%-9s %-6s %s" % (check, logState, message))
            writeHTML("%s/health.html" % outdir, "\n".join(lines), htmlColor)
        except Exception as exception:
            self.loggerRoot.warning("cannot write health.html: %s" % exception)

    def _applyTriggerResult(self, result):
        """
        Apply one background-fetched trigger result on the main thread - the widget-touching
        tail of the old synchronous queryExternalTrigger, now separate from the network fetch
        (see _fetchExternalTrigger()) since only the main thread may use Tkinter objects.

        Parameters
        ----------
        result : dict
            One item produced by _fetchExternalTrigger() - see its self._triggerResultQueue.put()
            call for the exact keys.
        """
        self._triggerInFlight[result["nn"]] = False

        if result["generation"] != self._triggerGeneration:
            # destroyApps() ran (a different deployment YAML was loaded, or the GUI is
            # shutting down) while this fetch was in flight - triggerWidget/trigger/
            # self.externalTriggerStatus[nn] may already be gone or mean something else.
            return

        nn = result["nn"]
        self.externalTriggerStatus[nn].append(result["continueMeasurement"])

        string = "%s: %s %s %i/%i at %s" % (
            result["name"],
            result["measurement"],
            result["unit"],
            np.sum(self.externalTriggerStatus[nn]),
            result["nBuffer"],
            result["timestamp"],
        )
        self.loggerRoot.info(string)

        color = "green" if np.any(self.externalTriggerStatus[nn]) else "yellow"

        result["triggerWidget"].config(background=color)
        result["trigger"].set(string)
        writeHTML(self.triggerHtmlFile, string, color)
        for app in self.apps:
            app.statusWatcher()


if __name__ == "__main__":
    lockfile = "/tmp/launch_visss_data_acquisition.lock"
    lock = FileLock(lockfile, timeout=1)

    try:
        with lock:
            parser = argparse.ArgumentParser()
            parser.add_argument(
                "-log",
                "--loglevel",
                default="info",
                help=(
                    "Provide logging level. Example --loglevel " "debug, default=info"
                ),
            )

            args = parser.parse_args()
            visssgui = GUI(args.loglevel.upper())
            visssgui.root.protocol("WM_DELETE_WINDOW", visssgui.killall)
            visssgui.root.mainloop()

    except Timeout:
        print("lock file error.")
        messagebox.showerror(
            title=None,
            message=f"VISSS data acqusition GUI alreaady running! Lock file: {lockfile}",
        )
