#!/usr/bin/env python3
"""Hardening round 2: unmounted drives, lost updates, damaged jobs.json,
connection test isolation, path checks in the backup API."""
import glob
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)

import mountcheck  # noqa: E402
import remote_backup as rb  # noqa: E402
import sharing_store as ss  # noqa: E402
from test_remote_backup import _Base  # noqa: E402
from test_share_site import Base as ShareBase  # noqa: E402


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data, mirror=True):
    with open(path, "w") as f:
        json.dump(data, f)


class MountcheckTest(unittest.TestCase):
    def test_share_available(self):
        with mock.patch("os.path.isdir", return_value=True):
            self.assertFalse(mountcheck.share_available("/media/usb/x", mounts=set()))
            self.assertTrue(mountcheck.share_available("/media/usb/x", mounts={"/media/usb"}))
            self.assertTrue(mountcheck.share_available("/share/x", mounts=set()))
        self.assertFalse(mountcheck.share_available("/gibt/es/nicht"))

    def test_under_missing_mount(self):
        known = ["/media/usb"]
        self.assertEqual(mountcheck.under_missing_mount("/media/usb/bak", known, mounts=set()), "/media/usb")
        self.assertIsNone(mountcheck.under_missing_mount("/media/usb/bak", known, mounts={"/media/usb"}))
        self.assertIsNone(mountcheck.under_missing_mount("/share/bak", known, mounts=set()))
        self.assertIsNone(mountcheck.under_missing_mount("/media/usb2/bak", known, mounts=set()))


class ShareUnmountedTest(ShareBase):
    def test_link_on_unmounted_drive_is_not_served(self):
        t = self.link(mode="both")["token"]
        self.assertEqual(self.c.get(f"/s/{t}/").status_code, 200)
        with mock.patch.object(ss.mountcheck, "share_available", return_value=False):
            self.assertEqual(self.c.get(f"/s/{t}/").status_code, 404)
            tok = self.csrf(t)
            r = self.c.post(f"/s/{t}/upload?name=a.txt", data=b"zz",
                            headers={"X-CSRF-Token": tok, "Content-Length": "2"})
            self.assertEqual(r.status_code, 404)
            with self.assertRaises(ss.ShareError):
                ss.validate_root(self.fotos, allowed_roots=[self.media])
        self.assertFalse(os.path.exists(os.path.join(self.fotos, "a (2).txt")))


class LockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        ss.init(self.tmp, load_json, save_json)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_parallel_counters_are_not_lost(self):
        def work():
            for _ in range(10):
                ss.record_download("l1", "1.2.3.4")
        ts = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(ss._counters()["l1"]["download_count"], 80)

    def test_login_stamp_does_not_undo_a_password_change(self):
        ss.create_account("anna", "geheim123")
        stop = threading.Event()

        def stamp():
            while not stop.is_set():
                ss.touch_login("anna")
        th = threading.Thread(target=stamp)
        th.start()
        try:
            for i in range(20):
                ss.update_account("anna", {"password": f"neues-pw-{i}-xx"})
        finally:
            stop.set()
            th.join()
        acc = ss.get_account("anna")
        self.assertEqual(acc["auth_epoch"], 21)
        self.assertTrue(ss.check_account_password("anna", "neues-pw-19-xx"))

    def test_quota_reservation(self):
        r = ss.reserve_upload("l1", 600, 1000)
        with self.assertRaises(ss.ShareError):
            ss.reserve_upload("l1", 600, 1000)
        ss.release_upload("l1", r)
        ss.reserve_upload("l1", 600, 1000)
        self.assertEqual(ss.reserve_upload("l1", 5, 0), 0)     # no quota: nothing reserved


class BackupTargetTest(_Base):
    def local_job(self, path):
        src = self.share if path.startswith(self.media) else os.path.join(self.media, "fotos")
        job = rb.normalize(self.hetzner(target={"provider": "local", "path": path}, engine="restic",
                                        sources=[src]))
        job["id"] = "abcd1234"
        return job

    def test_unmounted_target_is_refused(self):
        usb = os.path.join(self.media, "usb")
        os.makedirs(usb)
        with open(os.path.join(self.data, "mounts.json"), "w") as f:
            json.dump([{"device": "/dev/x", "mountpoint": usb}], f)
        job = self.local_job(usb)
        rb.save_jobs([job])
        with mock.patch.object(rb.mountcheck, "mounted_points", return_value=set()), \
                mock.patch.object(rb.subprocess, "run") as run, mock.patch.object(rb.subprocess, "Popen") as popen:
            rb._execute("abcd1234", "backup", {})
            run.assert_not_called()
            popen.assert_not_called()
            self.assertIn("nicht eingebunden", rb.get_job("abcd1234")["last_backup"]["message"])
            with self.assertRaises(rb.RunError):
                rb.test_connection(job)
        with mock.patch.object(rb.mountcheck, "mounted_points", return_value={usb}):
            self.assertIsNone(rb._target_problem(job))

    def test_target_outside_known_mounts_is_fine(self):
        with open(os.path.join(self.data, "mounts.json"), "w") as f:
            json.dump([{"device": "/dev/x", "mountpoint": os.path.join(self.media, "usb")}], f)
        with mock.patch.object(rb.mountcheck, "mounted_points", return_value=set()):
            self.assertIsNone(rb._target_problem(self.local_job(os.path.join(self.share, "bak"))))


class JobsFileTest(_Base):
    def test_damaged_file_is_kept_and_not_overwritten(self):
        a = rb.normalize(self.hetzner())
        a["id"] = "aaaa1111"
        rb.save_jobs([a])
        rb.save_jobs([a])            # second save creates the .bak of a good file
        path = rb._jobs_file()
        self.assertTrue(os.path.exists(path + ".bak"))
        with open(path, "w") as f:
            f.write('[{"id": "aaaa1111", "na')       # cut off
        jobs = rb.load_jobs()
        self.assertEqual([j["id"] for j in jobs], ["aaaa1111"])      # from .bak
        self.assertEqual(len(glob.glob(path + ".corrupt-*")), 1)
        self.assertEqual([j["id"] for j in rb.load_jobs()], ["aaaa1111"])    # file restored
        if os.name == "posix":
            for p in (path, path + ".bak"):
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_damaged_without_backup_is_still_kept(self):
        os.makedirs(os.path.dirname(rb._jobs_file()), exist_ok=True)
        with open(rb._jobs_file(), "w") as f:
            f.write("{kaputt")
        self.assertEqual(rb.load_jobs(), [])
        self.assertEqual(len(glob.glob(rb._jobs_file() + ".corrupt-*")), 1)

    def test_missing_file_is_just_empty(self):
        self.assertEqual(rb.load_jobs(), [])
        self.assertEqual(glob.glob(rb._jobs_file() + ".corrupt-*"), [])


class BackupApiTest(_Base):
    def setUp(self):
        super().setUp()
        from flask import Flask
        app = Flask("t")
        app.register_blueprint(rb.bp, url_prefix="/api/remote-backups")
        self.c = app.test_client()
        job = rb.normalize(self.hetzner())
        job["id"] = "abcd1234"
        job["host_keys"] = [rb.keyscan.return_value[0]] if hasattr(rb.keyscan, "return_value") else []
        rb.save_jobs([job])

    def test_ls_refuses_dotdot(self):
        r = self.c.get("/api/remote-backups/abcd1234/ls?path=../../data")
        self.assertEqual(r.status_code, 400)

    def test_connection_test_uses_probe_files_and_keeps_the_job(self):
        before = rb.get_job("abcd1234")
        marker = os.path.join(rb._dir("run"), "abcd1234.conf")
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w") as f:
            f.write("laufender job")
        other = self.hetzner(password="", target={"provider": "hetzner", "host": "u999.your-storagebox.de",
                                                  "user": "u999", "password": "x"})
        with mock.patch.object(rb, "test_connection", return_value="ok") as tc:
            r = self.c.post("/api/remote-backups/test", json=dict(other, id="abcd1234"))
        self.assertEqual(r.status_code, 200)
        probe = tc.call_args[0][0]["id"]
        self.assertTrue(probe.startswith("probe"))
        with open(marker) as f:
            self.assertEqual(f.read(), "laufender job")
        # a real test run for another host must not store its key in the saved job
        job = rb.normalize(other, rb.get_job("abcd1234"))
        job["id"] = probe
        with mock.patch.object(rb.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="OBSC\n", stderr="")
            try:
                rb.test_connection(job)
            except rb.RunError:
                pass
        self.assertEqual(rb.get_job("abcd1234").get("host_keys"), before.get("host_keys"))


if __name__ == "__main__":
    unittest.main()
