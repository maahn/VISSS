#!/usr/bin/python
"""
Serial data logger for Sonic sensors.

This script reads data from a serial port connected to a Sonic sensor and
writes it to timestamped files in a specified directory.

Attributes
----------
fpath : str
    Directory path where raw data files are stored.
fsuffix : str
    File suffix for data files.
com_port : str
    Serial port device path.
errorFname : str
    Path to error log file.
statusInterval : int
    Seconds between status lines showing the latest measurement.
noDataTimeout : int
    Seconds without data before an error is printed and logged.

Usage
-----
sonic_serial_datalogger.py [--port PORT] [--tempdir DIR] [--errorfile FILE] [--gui]
                           [--statusinterval S]

Without --port, /dev/ttyUSB0 is used if it exists, else /dev/ttyS0. The VISSS GUI
starts this script itself when the deployment YAML has a "sonic" block. Lines the
GUI parses (all start with a UTC time stamp):

    <time> FILE: <path>          a new data file was opened
    <time> DATA: <line>          latest good measurement (--gui only, every 5 s)
    <time> STATUS: ...           status every statusInterval s
    <time>NO DATA for <n>s!      error, no data
    <time>BAD DATA (...)         error, short line or wrong checksum
"""

import argparse
import datetime
import glob
import gzip
import os
import queue
import threading
import time
from functools import reduce
from subprocess import PIPE, STDOUT, Popen

###settings

fsuffix = "txt"

# print one status line with the latest measurement every N seconds
statusInterval = 30

# print and log an error if no data has arrived for this many seconds
noDataTimeout = 30


parser = argparse.ArgumentParser(description="Serial data logger for Sonic sensors")
parser.add_argument("--port", default=None, help="serial port, default: autodetect")
parser.add_argument(
    "--tempdir",
    default="/data/temp/sonic/",
    help="directory for the hourly raw data files",
)
parser.add_argument(
    "--errorfile", default="/data/sonic_errors.txt", help="error log file"
)
parser.add_argument(
    "--gui",
    action="store_true",
    help="print the latest good measurement every 5 s (DATA: lines)",
)
parser.add_argument(
    "--statusinterval",
    type=int,
    default=statusInterval,
    help="seconds between STATUS lines (default %d)" % statusInterval,
)
args = parser.parse_args()
statusInterval = args.statusinterval

fpath = args.tempdir
errorFname = args.errorfile

if args.port is not None:
    com_port = args.port
elif len(glob.glob("/dev/ttyUSB0")) == 1:
    com_port = "/dev/ttyUSB0"
else:
    com_port = "/dev/ttyS0"

# print a DATA line at most this often in --gui mode
dataInterval = 5.0


def stampNow():
    """UTC time stamp for the FILE/DATA/STATUS lines."""
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def checksum(st):
    """
    Calculate checksum for a string.

    Parameters
    ----------
    st : str
        Input string to calculate checksum for.

    Returns
    -------
    str
        Hexadecimal checksum string in uppercase, always two digits.
    """
    # Zero padded to two digits: the sensor always sends two hex characters
    # (that is what line[-3:-1] compares against below), so hex()'s single
    # digit for values < 0x10 made one in sixteen good lines look corrupt.
    return "%02X" % reduce(lambda x, y: x ^ y, map(ord, st))


def sniffer_reader(pipe, lineQueue):
    """
    Read lines from the sniffer process into a queue.

    This runs in a thread because p.stdout.readline() blocks forever when the
    sensor stops sending. With the thread the main loop can time out and
    report the missing data.
    """
    while True:
        line = pipe.readline()
        lineQueue.put(line)
        if line == "":
            # sniffer stdout is closed (process ended)
            return


# make sure the clock is already set!
# time.sleep(10)

# we need this wrapper here, otherwise cpu goes 100%
command = [
    "python3",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "comPortSniffer.py"),
    com_port,
]
p = Popen(command, stdin=PIPE, stdout=PIPE, stderr=STDOUT, encoding="utf-8")
# p = Popen(['cat',com_port],stdin=PIPE, stdout=PIPE, stderr=PIPE)

# save date variable
today = datetime.datetime.utcnow().strftime("%Y%m%d%H")
yearMonth = today[0:6]
Day = today[6:8]

# create/open file
try:
    # os.makedirs(fpath+"/"+yearMonth+"/")
    os.makedirs(fpath)
except OSError:
    pass

# count = 0
# fname = fpath+"/"+yearMonth+Day+"_"+str(count)+"."+fsuffix
hour = today[8:10]
fname = fpath + "/" + yearMonth + Day + "_" + hour + "." + fsuffix

# while os.path.exists(fname):
#   count = count + 1
#   fname = fpath+"/"+yearMonth+Day+"_"+str(count)+"."+fsuffix

outFile = open(fname, "at+", buffering=1)


print("Sonic serial data logger, port %s" % com_port)
print("%s FILE: %s" % (stampNow(), fname))
print(
    "status display every %ds, error if no data for more than %ds"
    % (statusInterval, noDataTimeout)
)

# show a status line right away instead of waiting for the first interval
print(
    "%s STATUS: waiting for data..."
    % datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
)

# just in case we open a file which was already created but recording was interupted:
outFile.write(" \n")

errorFile = open(errorFname, "a", 1)

# the sniffer's stdout is read in a separate thread (see sniffer_reader)
# and collected here, so the main loop can time out and notice when no
# data arrives
lineQueue = queue.Queue()
readerThread = threading.Thread(target=sniffer_reader, args=(p.stdout, lineQueue))
readerThread.daemon = True
readerThread.start()

line = ""
lastLine = ""
lastDataTime = time.time()
lastStatusTime = time.time()
lastNoDataErrorTime = 0.0
linesSinceStatus = 0
badSinceStatus = 0
noDataErrorShown = False
firstDataShown = False
lastDataPrintTime = 0.0

##read data
try:
    while True:
        # item = item[1:-5] + "\r\n"
        # item = "%s\r\n" % (p.stdout.readline()[1:-5],)

        # wait for the next line, but only up to 1 s, so we keep coming
        # back here to show the status and to notice missing data
        try:
            line = lineQueue.get(timeout=1.0)
        except queue.Empty:
            line = None

        timeNow = time.time()

        # one status line with the latest measurement every statusInterval s
        if timeNow - lastStatusTime >= statusInterval:
            elapsed = timeNow - lastStatusTime
            stamp = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            if lastLine:
                display = lastLine.strip()
                if len(display) > 100:
                    display = display[:100] + " ..."
                print(
                    "%s STATUS: %d good, %d bad lines in the last %ds (%.1f Hz): %s"
                    % (
                        stamp,
                        linesSinceStatus,
                        badSinceStatus,
                        int(elapsed),
                        linesSinceStatus / elapsed,
                        display,
                    )
                )
            else:
                print("%s STATUS: no data received yet" % stamp)
            lastStatusTime = timeNow
            linesSinceStatus = 0
            badSinceStatus = 0

        if line == "":
            # the sniffer closed its stdout (it probably stopped)
            if p.poll() is not None:
                raise SystemError("%s stopped" % " ".join(command))
            time.sleep(1)
            continue

        if line is None:
            # nothing arrived in the last second: show an error, but only
            # every noDataTimeout seconds so the log does not get flooded
            if (
                timeNow - lastDataTime > noDataTimeout
                and timeNow - lastNoDataErrorTime > noDataTimeout
            ):
                string = datetime.datetime.utcnow().strftime(
                    "%Y%m%d%H%M%S%f"
                ) + "NO DATA for %ds!" % int(timeNow - lastDataTime)
                print(string)
                errorFile.write(string + "\n")
                lastNoDataErrorTime = timeNow
                noDataErrorShown = True
            continue

        if noDataErrorShown:
            string = datetime.datetime.utcnow().strftime(
                "%Y%m%d%H%M%S%f"
            ) + "data is back after %ds" % int(timeNow - lastDataTime)
            print(string)
            errorFile.write(string + "\n")
            noDataErrorShown = False
        lastDataTime = timeNow

        line = line.replace("\x02", "").replace("\x03", "")

        # no short lines
        if len(line) < 5:
            if len(line) > 0:
                badSinceStatus += 1
                string = (
                    datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
                    + "BAD DATA (Line too short):"
                    + repr(line)
                )
                print(string)
                errorFile.write(string + "\n")
            continue

        # check checksum
        if str(checksum(line[:-3])) != str(line[-3:-1]):
            badSinceStatus += 1
            string = (
                datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
                + "BAD DATA (wrong checksum):"
                + repr(line)
            )
            print(string)
            errorFile.write(string + "\n")
            continue

        linesSinceStatus += 1
        lastLine = line

        # show the first measurement immediately instead of waiting for the
        # first status interval, and count the status interval from there
        if not firstDataShown:
            firstDataShown = True
            lastStatusTime = timeNow
            print(
                "%s STATUS: first data: %s"
                % (
                    datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                    line.strip(),
                )
            )

        if args.gui and timeNow - lastDataPrintTime >= dataInterval:
            print("%s DATA: %s" % (stampNow(), line.strip()))
            lastDataPrintTime = timeNow

        item = "%s;%s" % (datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S%f"), line)

        # if new day, first make new file!
        now = datetime.datetime.utcnow().strftime("%Y%m%d%H")
        if now != today:
            outFile.close()
            today = now
            yearMonth = today[:6]
            Day = today[6:8]
            try:
                os.mkdir(fpath + "/")
            except OSError:
                pass

            hour = today[8:10]
            fname = fpath + "/" + yearMonth + Day + "_" + hour + "." + fsuffix

            outFile = open(fname, "at+", buffering=1)
            print("%s FILE: %s" % (stampNow(), fname))

        # write data
        outFile.write(item)

except KeyboardInterrupt:
    print("stopping...")

finally:
    # the sniffer child holds the serial port open, so it has to go too
    p.terminate()
    outFile.close()
    print("file closed")
    errorFile.close()
