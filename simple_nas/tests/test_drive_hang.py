#!/usr/bin/env python3
"""A drive that stops answering must not make all drives vanish from the list.

Run from the add-on folder:  python -m unittest discover -s tests
"""
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import app as appmod  # noqa: E402

GOOD = {"name": "sda", "size": "3.6T", "type": "disk", "model": "SSD",
        "children": [{"name": "sda1", "size": "3.6T", "type": "part", "fstype": "ext4", "mountpoint": "/mnt/a"}]}


class DriveHangTest(unittest.TestCase):
    def setUp(self):
        self.asked = []
        self.hanging = {"sdb"}
        self.probed = []
        appmod._HANG.update(active=False, time=0.0, devices=[])
        appmod._LSBLK_LEFT.clear()
        sizes = {("sdb", "size"): "7814037168", ("sdb", "sdb1", "size"): "7814033408",
                 ("sdb", "device", "model"): "SA510 2.5 4TB"}
        for name, value in (("_lsblk", self.lsblk), ("_real_disks", lambda: ["sda", "sdb"]),
                            ("_sys_text", lambda *p: sizes.get(p, "")),
                            ("_mounted_paths", lambda: {"/dev/sdb1": "/mnt/nas"}),
                            ("_kernel_partitions", lambda d: ["sdb1"] if d == "sdb" else []),
                            ("get_proc_mounts_fstypes", lambda: {"sdb1": "ext4"}),
                            ("update_fstype_memory", lambda u: None),
                            ("get_by_id_path", lambda n: None),
                            ("probe_fstype", lambda p: self.probed.append(p))):
            patch = mock.patch.object(appmod, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def lsblk(self, timeout, disk=None):
        self.asked.append(disk)
        if disk in self.hanging or (disk is None and self.hanging):
            raise subprocess.TimeoutExpired("lsblk", timeout)
        return [GOOD] if disk in (None, "sda") else [{"name": disk, "type": "disk", "size": "3.6T"}]

    def drives(self):
        return {d["name"]: d for d in appmod.flatten_devices(appmod.list_block_devices())}

    def test_normal_case_asks_once(self):
        self.hanging = set()
        self.assertFalse(self.drives()["sda"]["not_responding"])
        self.assertEqual(self.asked, [None])

    def test_hanging_drive_is_listed_and_marked(self):
        d = self.drives()
        self.assertEqual(sorted(d), ["sda", "sda1", "sdb", "sdb1"])
        self.assertFalse(d["sda1"]["not_responding"])
        self.assertTrue(d["sdb"]["not_responding"])
        self.assertEqual((d["sdb"]["size"], d["sdb"]["model"]), ("3.6T", "SA510 2.5 4TB"))
        self.assertEqual((d["sdb1"]["mountpoint"], d["sdb1"]["fstype"]), ("/mnt/nas", "ext4"))

    def test_hanging_drive_is_not_probed(self):
        with mock.patch.object(appmod, "get_proc_mounts_fstypes", lambda: {}), \
                mock.patch.object(appmod, "load_json", lambda p, default: default):
            self.assertIsNone(self.drives()["sdb1"]["fstype"])
        self.assertEqual(self.probed, [])

    def test_result_is_reused_then_only_single_disks_are_asked(self):
        self.drives()
        self.asked.clear()
        self.drives()
        self.assertEqual(self.asked, [])
        appmod._HANG["time"] = time.time() - 60
        self.drives()
        self.assertEqual(sorted(self.asked), ["sda", "sdb"])

    def test_no_second_question_while_the_first_is_stuck(self):
        self.drives()
        appmod._HANG["time"] = 0
        self.asked.clear()
        appmod._LSBLK_LEFT["sdb"] = mock.Mock(poll=lambda: None)
        self.assertTrue(self.drives()["sdb"]["not_responding"])
        self.assertEqual(self.asked, ["sda"])

    def test_recovers(self):
        self.drives()
        self.hanging = set()
        appmod._HANG["time"] = 0
        self.assertFalse(self.drives()["sdb"]["not_responding"])
        self.asked.clear()
        self.drives()
        self.assertEqual(self.asked, [None])

    def test_no_smart_and_no_trim_on_a_hanging_drive(self):
        with appmod.app.test_request_context("/api/drives/sdb/smart"), \
                mock.patch.object(appmod, "_run_smartctl", side_effect=AssertionError("must not ask")):
            _, status = appmod.api_drive_smart("sdb")
        self.assertEqual(status, 409)
        with mock.patch.object(appmod, "get_system_devices", lambda: set()), \
                mock.patch.object(appmod, "_writable_mounts", lambda: {"/mnt/a", "/mnt/nas"}):
            self.assertEqual(appmod._trim_targets(), {"/mnt/a": "sda"})


class LsblkProcessTest(unittest.TestCase):
    def test_timeout_does_not_wait_for_the_process(self):
        class Stuck:
            stdout = mock.Mock()
            kill = mock.Mock()

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("lsblk", timeout)

            def wait(self, *a, **k):
                raise AssertionError("would block until the drive answers")
        proc = Stuck()
        self.addCleanup(appmod._LSBLK_LEFT.clear)
        with mock.patch.object(appmod.subprocess, "Popen", return_value=proc):
            with self.assertRaises(subprocess.TimeoutExpired):
                appmod._lsblk(1, "sdb")
        proc.kill.assert_called_once()
        self.assertIs(appmod._LSBLK_LEFT["sdb"], proc)

    def test_size_like_lsblk(self):
        self.assertEqual([appmod._lsblk_size(s) for s in ("7814037168", "2048", "0", "")],
                         ["3.6T", "1M", "0B", "?"])


if __name__ == "__main__":
    unittest.main()
