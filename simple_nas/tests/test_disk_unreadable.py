#!/usr/bin/env python3
"""Issue #21: a disk parted cannot read must not look like a blank disk.

Run from the add-on folder:  python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import app as appmod  # noqa: E402

BLANK = ("Error: /dev/sdz: unrecognised disk label\\nBYT;\\n"
         "/dev/sdz:476940MiB:scsi:512:4096:unknown:JMicron Disk:;")
DENIED = "Error: Error opening /dev/sdz: Operation not permitted"
OK = ("BYT;\\n/dev/sdz:4769307MiB:scsi:512:4096:gpt:JMicron Disk:;\\n"
      "1:1.00MiB:4769306MiB:4769305MiB:ext4:data:;")


class DiskUnreadableTest(unittest.TestCase):
    def call(self, helper_result, kernel_parts=(), mounts=None, method="GET", body=None):
        patches = [
            mock.patch.object(appmod, "_safe_disk_path", return_value="/dev/sdz"),
            mock.patch.object(appmod, "_has_medium", return_value=True),
            mock.patch.object(appmod, "_is_system_disk", return_value=False),
            mock.patch.object(appmod, "_kernel_partitions", return_value=list(kernel_parts)),
            mock.patch.object(appmod, "_mounted_paths", return_value=mounts or {}),
            mock.patch.object(appmod, "_helper_call", side_effect=helper_result),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)
        if method == "GET":
            with appmod.app.test_request_context("/api/disk/sdz/partitions"):
                resp = appmod.api_disk_partitions.__wrapped__("sdz") \
                    if hasattr(appmod.api_disk_partitions, "__wrapped__") \
                    else appmod.api_disk_partitions("sdz")
        else:
            with appmod.app.test_request_context("/api/disk/sdz/init", method="POST", json=body):
                resp = appmod.api_disk_init("sdz")
        if isinstance(resp, tuple):
            return resp[0].get_json(), resp[1]
        return resp.get_json(), 200

    def test_blank_disk_is_blank(self):
        data, _ = self.call(lambda *a, **k: (1, BLANK))
        self.assertEqual(data["disk"]["table"], "")
        self.assertNotIn("read_error", data)

    def test_permission_error_is_not_blank(self):
        data, _ = self.call(lambda *a, **k: (1, DENIED), kernel_parts=["sdz1"],
                            mounts={"/dev/sdz1": "/media/NAS_Drive"})
        self.assertIsNone(data["disk"]["table"])
        self.assertIn("Operation not permitted", data["read_error"])
        self.assertEqual(data["kernel_partitions"],
                         [{"device": "/dev/sdz1", "mountpoint": "/media/NAS_Drive"}])

    def test_unrecognised_label_but_kernel_partitions_is_not_blank(self):
        data, _ = self.call(lambda *a, **k: (1, BLANK), kernel_parts=["sdz1"])
        self.assertIn("read_error", data)

    def test_readable_disk_unchanged(self):
        data, _ = self.call(lambda *a, **k: (0, OK))
        self.assertEqual(data["disk"]["table"], "gpt")
        self.assertEqual(data["partitions"][0]["fstype"], "ext4")

    def test_init_refused_when_unreadable(self):
        calls = []

        def helper(action, *a, **k):
            calls.append(action)
            return (1, DENIED)
        data, status = self.call(helper, method="POST", body={"table": "gpt", "confirm": "sdz"})
        self.assertEqual(status, 409)
        self.assertNotIn("PARTMKLABEL", calls)

    def test_init_allowed_on_blank_disk(self):
        calls = []

        def helper(action, *a, **k):
            calls.append(action)
            return (1, BLANK) if action == "PARTLIST" else (0, "")
        data, status = self.call(helper, method="POST", body={"table": "gpt", "confirm": "sdz"})
        self.assertEqual(status, 200)
        self.assertIn("PARTMKLABEL", calls)


if __name__ == "__main__":
    unittest.main()
