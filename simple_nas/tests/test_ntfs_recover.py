#!/usr/bin/env python3
"""Issue #22: option ntfs_auto_recover runs ntfsfix -d only when it is safe.

The functions of mount_helper.sh run in a real shell; mount, blkid and the NTFS
tools are stubs that write down how they were called.

Run from the add-on folder:  python -m unittest discover -s tests
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "mount_helper.sh")

STUBS = {
    # ntfs3 refuses while the volume is dirty, ntfs-3g always works
    "mount": 'echo "mount $*" >> "$T/calls"\n'
             'case "$2 $4" in "ntfs3 ro") exit "$(cat "$T/rorc")";; ntfs3*) [ -e "$T/dirty" ] && { echo "wrong fs type, bad superblock"; exit 32; };; esac\nexit 0',
    "blkid": 'cat "$T/type"',
    "ntfsinfo": '[ -e "$T/dirty" ] && echo "	Volume Flags: 0x0001 DIRTY" || echo "	Volume Flags: 0x0000"',
    "ntfs-3g.probe": 'cat "$T/probetext"; exit "$(cat "$T/probe")"',
    "umount": 'echo "umount $*" >> "$T/calls"',
    "ntfsfix": 'echo "ntfsfix $*" >> "$T/calls"\nrc=$(cat "$T/fixrc"); [ "$rc" = 0 ] && rm -f "$T/dirty"\nexit "$rc"',
}


class NtfsRecoverTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        for name, body in STUBS.items():
            path = os.path.join(self.dir, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\n" + body + "\n")
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        with open(HELPER, encoding="utf-8") as f:
            src = f.read()
        start = src.index("# Wrapper: try util-linux mount first")
        self.functions = src[start:src.index("# Keep the FIFO open persistently")].replace(
            'NTFS_TRIED="/tmp/ntfs_recover_tried"', 'NTFS_TRIED="$T/tried"').replace(
            'NTFS_CHECK="/tmp/ntfs_check"', 'NTFS_CHECK="$T/check"').replace(
            'NTFS_PROC="/proc/fs/ntfs3"', 'NTFS_PROC="$T/proc"')
        self.assertEqual(self.functions.count('"$T/'), 3)

    def put(self, name, text=""):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def run_mount(self, option="true", dirty=True, fstype="ntfs", probe=0, fixrc=0, times=1,
                  probetext="", rorc=0, volinfo="dirty", hiberfil=None):
        self.put("probetext", probetext), self.put("rorc", str(rorc))
        for d in ("check", "proc/zz1"):
            os.makedirs(os.path.join(self.dir, d), exist_ok=True)
        self.put("proc/zz1/volinfo", f"ntfs3.1\n4096\n{volinfo}\n{volinfo}\n")
        if hiberfil is not None:
            self.put("check/hiberfil.sys", hiberfil)
        self.put("calls"), self.put("type", fstype), self.put("probe", str(probe)), self.put("fixrc", str(fixrc))
        for name in ("dirty", "tried"):    # a new mount request starts without the marker
            if os.path.exists(os.path.join(self.dir, name)):
                os.remove(os.path.join(self.dir, name))
        if dirty:
            self.put("dirty")
        script = "exec 5>&1\n" + self.functions + '\nmount_fs ntfs /dev/zz1 /media/x >/dev/null' * times + "\necho RC=$?\n"
        env = {"PATH": self.dir + ":" + os.environ["PATH"], "T": self.dir}
        if option is not None:
            env["NTFS_AUTO_RECOVER"] = option
        r = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stderr, "")
        with open(os.path.join(self.dir, "calls")) as f:
            return f.read().splitlines(), r.stdout

    NTFS3 = "mount -t ntfs3 /dev/zz1 /media/x"
    FUSE = "mount -t ntfs-3g /dev/zz1 /media/x"
    FIX = "ntfsfix -d /dev/zz1"

    def test_option_off_keeps_old_behaviour(self):
        for option in ("false", None):
            calls, log = self.run_mount(option=option)
            self.assertEqual(calls, [self.NTFS3, self.FUSE])
            self.assertIn("falling back to ntfs-3g", log)

    def test_dirty_volume_is_repaired_and_mounted_with_ntfs3(self):
        for probe in (0, 15):
            calls, log = self.run_mount(probe=probe)
            self.assertEqual(calls, [self.NTFS3, self.FIX, self.NTFS3])
            self.assertIn("RC=0", log)
            self.assertIn("NTFS recovery done", log)

    def test_clean_volume_is_not_touched(self):
        calls, _ = self.run_mount(dirty=False)
        self.assertEqual(calls, [self.NTFS3])

    def test_hibernated_windows_is_never_touched(self):
        calls, log = self.run_mount(probe=14)
        self.assertEqual(calls, [self.NTFS3, self.FUSE])
        self.assertIn("hibernated", log)

    def test_corrupt_or_locked_volume_is_not_touched(self):
        for probe in (13, 16, 19):
            calls, log = self.run_mount(probe=probe)
            self.assertEqual(calls, [self.NTFS3, self.FUSE])
            self.assertIn(f"rc={probe}", log)

    MIRROR = "$MFTMirr does not match $MFT (record 3).\n"
    RO = "mount -t ntfs3 -o ro /dev/zz1 {}/check"

    def test_power_cut_under_ntfs3_only_the_mark_differs(self):
        """The usual state after a power cut: ntfs-3g refuses the volume altogether."""
        for hiberfil in (None, "", "\0" * 4096):
            calls, log = self.run_mount(probe=13, probetext=self.MIRROR, hiberfil=hiberfil)
            self.assertEqual(calls, [self.NTFS3, self.RO.format(self.dir), f"umount {self.dir}/check",
                                     self.FIX, self.NTFS3])
            self.assertIn("RC=0", log)

    def test_mirror_differs_but_not_safe(self):
        """Hibernated, not marked dirty, not even readable, or another record differs: hands off."""
        for kw in ({"hiberfil": "hibr" + "\0" * 4092}, {"volinfo": "clean"}, {"volinfo": ""}, {"rorc": 32},
                   {"probetext": "$MFTMirr does not match $MFT (record 0).\n"}):
            with self.subTest(kw):
                calls, log = self.run_mount(**{"probe": 13, "probetext": self.MIRROR, **kw})
                self.assertNotIn(self.FIX, calls)
                self.assertEqual(calls[-1], self.FUSE)
                self.assertIn("not touched", log)
                if os.path.exists(os.path.join(self.dir, "check", "hiberfil.sys")):
                    os.remove(os.path.join(self.dir, "check", "hiberfil.sys"))

    def test_other_filesystem_is_not_touched(self):
        calls, _ = self.run_mount(fstype="BitLocker")
        self.assertEqual(calls, [self.NTFS3, self.FUSE])

    def test_failed_repair_falls_back_and_runs_only_once(self):
        calls, log = self.run_mount(fixrc=1, times=2)
        self.assertEqual(calls, [self.NTFS3, self.FIX, self.FUSE, self.NTFS3, self.FUSE])
        self.assertIn("chkdsk", log)


if __name__ == "__main__":
    unittest.main()
