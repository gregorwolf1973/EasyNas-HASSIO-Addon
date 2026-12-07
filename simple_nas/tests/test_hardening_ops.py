#!/usr/bin/env python3
"""Hardening round 3: /media as bind mount, cache headers on protected links,
service watchdog and pinned downloads (static checks of run.sh and Dockerfile)."""
import json
import os
import re
import sys
import tempfile
import shutil
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)

import mountcheck  # noqa: E402
import sharing_store as ss  # noqa: E402
from test_share_site import Base  # noqa: E402

ROOT = os.path.join(HERE, "..")


def read(name):
    p = os.path.join(ROOT, name)
    if not os.path.exists(p):
        raise unittest.SkipTest(f"{name} not in this tree")
    with open(p, encoding="utf-8") as f:
        return f.read()


class BindMountedMediaTest(unittest.TestCase):
    """In the add-on /media itself is a mount (always in /proc/mounts), so only the
    drives from mounts.json can be missing below it."""

    def test_missing_drive_below_media(self):
        mounts = {"/media", "/share"}                    # as on the real box
        known = ["/media/usb1"]
        with mock.patch("os.path.isdir", return_value=True):
            self.assertTrue(mountcheck.share_available("/media/usb1/x", mounts))     # the old blind spot
            self.assertFalse(mountcheck.available("/media/usb1/x", known, mounts))
            self.assertTrue(mountcheck.available("/media/usb1/x", known, mounts | {"/media/usb1"}))
            self.assertTrue(mountcheck.available("/media/camera", known, mounts))     # plain folder: fine
            self.assertTrue(mountcheck.available("/share/foto", known, mounts))

    def test_known_mountpoints_reads_mounts_json(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.assertEqual(mountcheck.known_mountpoints(d), [])
        with open(os.path.join(d, "mounts.json"), "w") as f:
            json.dump([{"mountpoint": "/mnt/nas"}, {"device": "x"}, "kaputt"], f)
        self.assertEqual(mountcheck.known_mountpoints(d), ["/mnt/nas"])


class KnownMountEverywhereTest(unittest.TestCase):
    """WebDAV, FTP and Samba use the same mounts.json rule as the share links."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.data = os.path.join(self.tmp, "data")
        self.usb = os.path.join(self.tmp, "usb")        # a mount point that is not mounted (not in /proc/mounts)
        self.plain = os.path.join(self.tmp, "plain")
        for d in (self.data, os.path.join(self.usb, "fotos"), self.plain):
            os.makedirs(d)
        with open(os.path.join(self.data, "mounts.json"), "w") as f:
            json.dump([{"mountpoint": self.usb}], f)

    def test_webdav_and_ftp(self):
        import webdav
        import ftp
        known = mountcheck.known_mountpoints(self.data)
        fotos = os.path.join(self.usb, "fotos")
        self.assertFalse(webdav.share_available(fotos, mounts=set(), known=known))
        self.assertTrue(webdav.share_available(fotos, mounts={self.usb}, known=known))
        self.assertTrue(webdav.share_available(self.plain, mounts=set(), known=known))
        with mock.patch.dict(os.environ, {"SIMPLE_NAS_DATA": self.data}):
            self.assertFalse(webdav.share_available(fotos, mounts=set()))
            shares = os.path.join(self.data, "shares.json")
            with open(shares, "w") as f:
                json.dump([{"name": "fotos", "path": fotos, "services": {"ftp": True}},
                           {"name": "plain", "path": self.plain, "services": {"ftp": True}}], f)
            active = ftp.ShareSet(shares, lambda: json.load(open(shares)), lambda: []).active()
            self.assertEqual(sorted(active), ["plain"])

    def test_samba(self):
        import subprocess
        shares = os.path.join(self.data, "shares.json")
        with open(shares, "w") as f:
            json.dump([{"name": "fotos", "path": os.path.join(self.usb, "fotos")},
                       {"name": "plain", "path": self.plain}], f)
        conf = os.path.join(self.tmp, "smb.conf")
        env = dict(os.environ, SIMPLE_NAS_DATA=self.data, SIMPLE_NAS_SMB_CONF=conf,
                   SIMPLE_NAS_STREAMS_DIR=os.path.join(self.tmp, "st"))
        subprocess.run([sys.executable, os.path.join(HERE, "..", "app", "generate_smb_conf.py"), "WG", "NAS", "445"],
                       env=env, check=True, capture_output=True)
        with open(conf) as f:
            sections = {p.split("]", 1)[0].lstrip("["): p for p in f.read().split("\n[")}
        self.assertIn("available = no", sections["fotos"])
        self.assertNotIn("available = no", sections["plain"])


class CacheHeaderTest(Base):
    def test_protected_files_are_not_cacheable(self):
        pw = self.link(access="password", password="geheim123")
        self.c.post(f"/s/{pw['token']}/auth", data={"password": "geheim123", "csrf": self.csrf(pw["token"])})
        for kind in ("d", "v"):
            r = self.c.get(f"/s/{pw['token']}/{kind}/notes.txt")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "private, no-store")
        pub = self.link(name="offen")
        r = self.c.get(f"/s/{pub['token']}/d/notes.txt")
        self.assertNotEqual(r.headers.get("Cache-Control"), "private, no-store")


class RunShWatchdogTest(unittest.TestCase):
    def test_watchdog(self):
        src = read("run.sh")
        self.assertIn("Service watchdog", src)
        self.assertRegex(src, r"for svc in smbd nmbd wsdd")
        self.assertIn('-lt 2', src)                       # dead on two checks before a restart
        self.assertIn("sleep 60", src)
        self.assertIn('WSDD_RUNNING_EXPECTED', src)       # only what this run started
        self.assertEqual(src.count("start_wsdd"), 3)      # definition, start, watchdog


class DockerfileTest(unittest.TestCase):
    def test_pinned(self):
        src = read("Dockerfile")
        self.assertNotIn("wsdd/master", src)
        self.assertRegex(src, r"christgau/wsdd/[0-9a-f]{40}/src/wsdd.py")
        self.assertRegex(src, r'echo "[0-9a-f]{64}  /usr/local/bin/wsdd" \| sha256sum -c -')
        m = re.search(r"pip3 install --break-system-packages (flask\S*.*)", src)
        for pkg in m.group(1).split():
            self.assertIn("==", pkg)


if __name__ == "__main__":
    unittest.main()
