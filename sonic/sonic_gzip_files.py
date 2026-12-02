#!/usr/bin/python
"""
Script to compress Sonic data files.

This script monitors a temporary directory for Sonic data files and compresses
them using gzip when they are no longer being written to.

The VISSS GUI imports compress_files() and runs it every hour when the deployment
YAML has a "sonic" block with "outdir" - the cron job is then not needed anymore.

Attributes
----------
fpath_in : str
    Input directory path containing raw Sonic data files.
fpath_out : str
    Output directory path for compressed files.
"""

import gzip
import os
import sys
import time
from subprocess import call

###settings
fpath_in = "/data/temp/sonic/"


def is_open(path):
    """True if any process has path open (lsof exits 0 then)."""
    return call(["lsof", "-t", path]) == 0


def gzip_file(fpath_in, inFile, fpath_out):
    """
    Gzip fpath_in/inFile into fpath_out/YYYY/MM/DD/inFile.gz and delete the original.

    The file name starts with YYYYMMDD. The output is written to a .tmp name and renamed
    only once it is complete, so an interrupted run cannot leave a truncated .gz that
    looks final - and the source is only deleted after that rename succeeded.

    Returns
    -------
    str
        Path of the written .gz file.
    """
    year = inFile[0:4]
    month = inFile[4:6]
    day = inFile[6:8]

    outDir = os.path.join(fpath_out, year, month, day)
    os.makedirs(outDir, exist_ok=True)

    inPath = os.path.join(fpath_in, inFile)
    outFile = os.path.join(outDir, inFile + ".gz")
    tmpFile = outFile + ".tmp"
    with open(inPath, "rb") as f_in, gzip.open(tmpFile, "wb") as f_out:
        f_out.writelines(f_in)
    os.rename(tmpFile, outFile)
    os.remove(inPath)
    return outFile


def compress_files(fpath_in, fpath_out, skip=(), minAge=0, checkOpen=True, log=print):
    """
    Gzip every finished data file in fpath_in into fpath_out.

    Parameters
    ----------
    fpath_in : str
        Directory with the raw hourly files.
    fpath_out : str
        Root of the YYYY/MM/DD output tree.
    skip : iterable of str
        File names (no directory) never to touch, e.g. the file being written.
    minAge : float
        Skip files modified less than this many seconds ago.
    checkOpen : bool
        Skip files that any process has open (needs lsof).
    log : callable
        Called with one message string per action.

    Returns
    -------
    list of str
        Paths of the written .gz files.
    """
    skip = set(skip)
    done = []
    for inFile in sorted(os.listdir(fpath_in)):
        inPath = os.path.join(fpath_in, inFile)
        if not os.path.isfile(inPath) or inFile in skip:
            continue
        if minAge > 0 and time.time() - os.path.getmtime(inPath) < minAge:
            log("%s modified recently, not gzipped yet" % inFile)
            continue
        if checkOpen and is_open(inPath):
            log("%s still open" % inFile)
            continue
        log("gzipping file %s" % inFile)
        done.append(gzip_file(fpath_in, inFile, fpath_out))
    return done


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("use: sonic_gzip_files.py outputPath  (e.g. /data/nyaalesund/sonic)")
    compress_files(fpath_in, sys.argv[1])
