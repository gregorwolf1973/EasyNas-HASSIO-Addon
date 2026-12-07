#!/usr/bin/env python3
"""Is a folder really on its drive? An unplugged USB disk leaves an empty mount
point on the system disk behind; writing there fills the Home Assistant data
partition and the files vanish under the drive when it comes back.

Same rule as webdav.share_available / ftp (kept separate so the public share
worker does not import WsgiDAV)."""

import json
import os


def mounted_points():
    points = set()
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    points.add(parts[1].replace("\\040", " "))
    except OSError:
        pass
    return points


def share_available(path, mounts=None):
    """Below /media and /mnt a folder only counts when a drive is really mounted
    there (the mount point itself or a parent below /media|/mnt); elsewhere the
    folder only has to exist."""
    if not path or not os.path.isdir(path):
        return False
    if not (path.startswith("/media/") or path.startswith("/mnt/")):
        return True
    mounts = mounted_points() if mounts is None else mounts
    check = os.path.realpath(path)
    while check not in ("/", ""):
        if check in mounts:
            return True
        check = os.path.dirname(check)
    return False


def under_missing_mount(path, known_points, mounts=None):
    """The known mount point (from mounts.json) that `path` lies under while it
    is not mounted right now, else None. Paths outside every known mount point
    (e.g. /share/..., deliberately on the system disk) are never refused."""
    mounts = mounted_points() if mounts is None else mounts
    real = os.path.realpath(path)
    for mp in known_points:
        if not mp:
            continue
        mp_real = os.path.realpath(mp)
        if real == mp_real or real.startswith(mp_real.rstrip("/") + "/"):
            if mp not in mounts and mp_real not in mounts:
                return mp
    return None


def known_mountpoints(data_dir="/data"):
    """Mount points the user set up (mounts.json). /media itself is a bind mount of
    the host folder inside the add-on and always shows up in /proc/mounts, so for
    drives below it only this list can tell that one is missing."""
    try:
        with open(os.path.join(data_dir, "mounts.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [m.get("mountpoint") for m in data if isinstance(m, dict) and m.get("mountpoint")]


def available(path, known_points=(), mounts=None):
    """share_available plus the mounts.json rule: false when the folder lies under
    a known mount point that is not mounted right now."""
    mounts = mounted_points() if mounts is None else mounts
    if not share_available(path, mounts):
        return False
    return under_missing_mount(path, known_points, mounts) is None
