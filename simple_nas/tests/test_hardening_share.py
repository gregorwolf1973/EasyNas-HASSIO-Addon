#!/usr/bin/env python3
"""Hardening of the share site: hidden path parts anywhere in a client path,
restricted file modes for secret files, run.sh details."""
import os
import re
import stat
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
sys.path.insert(0, HERE)

import share_web  # noqa: E402
import sharing_store as ss  # noqa: E402
from test_share_site import Base  # noqa: E402

RUN_SH = os.path.join(HERE, "..", "run.sh")


class HiddenPartTest(unittest.TestCase):
    def test_helper(self):
        for bad in (".recycle", ".recycle/u/f.txt", "a/.git/x", "a/b.part", "a/x.part/c", "a\\.h"):
            self.assertTrue(ss.hidden_part(bad), bad)
        for ok in ("", "a", "a/b.txt", "./a", "a/./b", "2026/x.jpg", "a.partial"):
            self.assertFalse(ss.hidden_part(ok), ok)


class HiddenFolderTest(Base):
    def setUp(self):
        super().setUp()
        self.rec = os.path.join(self.fotos, ".recycle", "gregor")
        os.makedirs(self.rec)
        with open(os.path.join(self.rec, "geloescht.txt"), "w") as f:
            f.write("weg")
        os.makedirs(os.path.join(self.fotos, "2026", ".git"))
        with open(os.path.join(self.fotos, "2026", ".git", "cfg.txt"), "w") as f:
            f.write("x")

    def test_no_access_through_hidden_folders(self):
        l = self.link(allow_delete=True, mode="both")
        t = l["token"]
        for url in (f"/s/{t}/b/.recycle", f"/s/{t}/b/.recycle/gregor",
                    f"/s/{t}/d/.recycle/gregor/geloescht.txt", f"/s/{t}/v/.recycle/gregor/geloescht.txt",
                    f"/s/{t}/zip/.recycle", f"/s/{t}/b/2026/.git", f"/s/{t}/d/2026/.git/cfg.txt"):
            self.assertEqual(self.c.get(url).status_code, 404, url)
        tok = self.csrf(t)
        r = self.c.post(f"/s/{t}/delete", data={"path": ".recycle/gregor/geloescht.txt", "csrf": tok})
        self.assertEqual(r.status_code, 404)
        self.assertTrue(os.path.exists(os.path.join(self.rec, "geloescht.txt")))
        r = self.c.post(f"/s/{t}/upload?name=a.txt&dir=.recycle/gregor", data=b"zz",
                        headers={"X-CSRF-Token": tok, "Content-Length": "2"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(os.listdir(self.rec), ["geloescht.txt"])

    def test_normal_paths_still_work(self):
        t = self.link()["token"]
        self.assertEqual(self.c.get(f"/s/{t}/b/2026").status_code, 200)
        self.assertEqual(self.c.get(f"/s/{t}/d/notes.txt").status_code, 200)

    def test_zip_skips_hidden_folders(self):
        t = self.link()["token"]
        r = self.c.get(f"/s/{t}/zip")
        self.assertEqual(r.status_code, 200)
        body = r.get_data()
        self.assertNotIn(b"geloescht.txt", body)
        self.assertNotIn(b"cfg.txt", body)

    def test_hidden_link_root_is_allowed(self):
        hroot = os.path.join(self.fotos, ".recycle")
        t = self.link(root=hroot, name="Papierkorb")["token"]
        self.assertEqual(self.c.get(f"/s/{t}/b/gregor").status_code, 200)


class SecretFileModeTest(Base):
    def mode(self, name):
        return stat.S_IMODE(os.stat(os.path.join(self.tmp, name)).st_mode)

    def test_modes(self):
        self.assertEqual(self.mode("share_auth.json"), 0o600)
        self.link(access="public")
        self.assertEqual(self.mode("share_links.json"), 0o600)

    def test_existing_files_are_tightened(self):
        p = os.path.join(self.tmp, "share_accounts.json")
        with open(p, "w") as f:
            f.write("[]")
        os.chmod(p, 0o644)
        os.chmod(os.path.join(self.tmp, "share_auth.json"), 0o644)
        ss.secure_files()
        self.assertEqual(self.mode("share_accounts.json"), 0o600)
        self.assertEqual(self.mode("share_auth.json"), 0o600)


class RunShTest(unittest.TestCase):
    def setUp(self):
        if not os.path.exists(RUN_SH):
            self.skipTest("run.sh not in this tree")
        with open(RUN_SH, encoding="utf-8") as f:
            self.src = f.read()

    def test_avahi_start_survives_set_e(self):
        self.assertIn("if AVAHI_ERR=$(avahi-daemon", self.src)
        self.assertNotIn("$? -eq", self.src)
        out = subprocess.run(["bash", "-c", 'set -e; if E=$(sh -c "echo x; exit 3" 2>&1); then echo ok; '
                              'else echo else; fi; echo after'], capture_output=True, text=True).stdout
        self.assertEqual(out.split(), ["else", "after"])

    def test_auto_restore_lists_match_app(self):
        m = re.search(r'for fname in \((.*?)\):', self.src, re.S)
        self.assertIn('"recycle.json"', m.group(1))
        self.assertIn('"remote_backup", "jobs.json"', self.src)
        self.assertIn("0o600", self.src)


if __name__ == "__main__":
    unittest.main()
