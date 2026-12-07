#!/usr/bin/env python3
"""Paket 1 der Haertung: XSS in der Oberflaeche, /api/files/view, smb.conf-Injektion,
Mount-Helfer-Protokoll, Benutzer-/Gruppennamen, Rechte der Einstellungs-Kopien."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import app as nas  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "media")
        os.makedirs(self.root)
        self.saved = (nas._OPTIONS, nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE, nas.reload_samba,
                      nas._helper_call, nas.subprocess.run)
        nas._OPTIONS = {"file_allowed_roots": [self.root]}
        nas.SHARES_FILE = os.path.join(self.tmp, "shares.json")
        nas.USERS_FILE = os.path.join(self.tmp, "users.json")
        nas.GROUPS_FILE = os.path.join(self.tmp, "groups.json")
        for f in (nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE):
            nas.save_json(f, [])
        nas.reload_samba = lambda: None
        self.runs = []
        nas.subprocess.run = lambda cmd, *a, **k: (self.runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
        nas.app.config["TESTING"] = True
        nas.app.secret_key = "test-key"
        self.c = nas.app.test_client()
        self.c.get("/api/roots")
        with self.c.session_transaction() as sess:
            self.csrf = sess.get("csrf", "")

    def tearDown(self):
        (nas._OPTIONS, nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE, nas.reload_samba,
         nas._helper_call, nas.subprocess.run) = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def send(self, method, path, body=None):
        return self.c.open(path, method=method, json=body, headers={"X-CSRF-Token": self.csrf})


class EscJsTemplateTest(unittest.TestCase):
    def test_escjs_covers_html_and_js_specials(self):
        src = open(os.path.join(APP, "templates", "index.html"), encoding="utf-8").read()
        m = re.search(r"function escJs\(s\)\{.*\}", src)
        self.assertTrue(m)
        fn = m.group(0)
        # the character class must name every dangerous character
        for needle in ("\\\\", "'", '"', "&", "<", ">", "\\u2028", "\\u2029", "\\u0000-\\u001f"):
            self.assertIn(needle, fn)
        self.assertNotIn(".split(", fn)       # old, too weak implementation

    def test_escjs_runs_in_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node fehlt")
        src = open(os.path.join(APP, "templates", "index.html"), encoding="utf-8").read()
        fn = re.search(r"function escJs\(s\)\{.*\}", src).group(0)
        js = fn + "\nconst o=escJs('a\"b\\'c&d<e>f\\\\g\\nh\\u2028i');console.log(JSON.stringify(o));"
        out = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True).stdout)
        for bad in ('"', "'", "&", "<", ">", "\n", " "):
            self.assertNotIn(bad, out)
        self.assertEqual(out.count("\\x22"), 1)

    def test_drive_data_is_escaped(self):
        src = open(os.path.join(APP, "templates", "index.html"), encoding="utf-8").read()
        for bad in ("'+d.label+'", "'+d.fstype+'", "'+d.by_id+'", "'+d.model.trim()+'", "'+s.path+'", "'+s.comment+'"):
            self.assertNotIn(bad, src)


class FileViewTest(Base):
    def _get(self, name, data=b"x"):
        with open(os.path.join(self.root, name), "wb") as f:
            f.write(data)
        return self.c.get("/api/files/view", query_string={"path": os.path.join(self.root, name)})

    def test_svg_and_html_are_downloads(self):
        for name in ("a.svg", "a.xhtml"):
            r = self._get(name, b"<svg onload=alert(1)>")
            self.assertEqual(r.status_code, 200, name)
            self.assertIn("attachment", r.headers.get("Content-Disposition", ""), name)
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r.headers.get("Content-Security-Policy"), "sandbox")

    def test_html_is_shown_as_plain_text(self):
        r = self._get("a.html", b"<script>alert(1)</script>")
        self.assertEqual(r.mimetype, "text/plain")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r.headers.get("Content-Security-Policy"), "sandbox")

    def test_png_and_text_stay_inline(self):
        r = self._get("a.png")
        self.assertNotIn("attachment", r.headers.get("Content-Disposition", ""))
        self.assertEqual(r.mimetype, "image/png")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        r = self._get("a.txt")
        self.assertEqual(r.mimetype, "text/plain")
        self.assertIn("sandbox", r.headers.get("Content-Security-Policy", ""))


class SmbInjectionTest(Base):
    def test_comment_newline_is_flattened(self):
        r = self.send("POST", "/api/shares", {"name": "A", "path": os.path.join(self.root, "a"),
                                              "comment": "x\n   root preexec = id"})
        self.assertEqual(r.status_code, 201)
        self.assertNotIn("\n", r.get_json()["comment"])

    def test_bad_users_groups_and_path_rejected(self):
        p = os.path.join(self.root, "a")
        for body in ({"users": ["a\nb"]}, {"groups": "x"}, {"users": [1]}):
            r = self.send("POST", "/api/shares", dict({"name": "A", "path": p}, **body))
            self.assertEqual(r.status_code, 400, body)
        r = self.send("POST", "/api/shares", {"name": "A", "path": p + "\nz"})
        self.assertEqual(r.status_code, 400)
        self.send("POST", "/api/shares", {"name": "B", "path": p})
        r = self.send("PUT", "/api/shares/B", {"users": ["ok", "x\ny"]})
        self.assertEqual(r.status_code, 400)

    def test_generator_strips_control_characters(self):
        data = os.path.join(self.tmp, "gen")
        os.makedirs(data)
        conf = os.path.join(data, "smb.conf")
        share_dir = os.path.join(self.tmp, "share")
        os.makedirs(share_dir)
        with open(os.path.join(data, "shares.json"), "w") as f:
            json.dump([{"name": "S", "path": share_dir, "comment": "c\n   force user = root2",
                        "users": ["u\nvalid users = evil"], "groups": ["g\r\nx = y"]}], f)
        env = dict(os.environ, SIMPLE_NAS_DATA=data, SIMPLE_NAS_SMB_CONF=conf)
        self.saved[-1]([sys.executable, os.path.join(APP, "generate_smb_conf.py"), "WG", "NAS", "445"],
                       env=env, check=True, capture_output=True)
        text = open(conf).read()
        self.assertNotIn("\n   force user = root2", text)
        self.assertNotIn("\n   valid users = evil", text)
        self.assertEqual(len(re.findall(r"(?m)^\s*force user", text)), 1)


class HelperProtocolTest(Base):
    def test_helper_call_refuses_protocol_characters(self):
        for bad in ("a\nMKFS|/dev/sda|ext4|", "a|b", "a\rb", "a\x00b"):
            rc, out = nas._helper_call("UMOUNT", bad)
            self.assertEqual(rc, 1)
            self.assertIn("Ungültig", out)

    def test_mount_requires_block_device(self):
        called = []
        nas._helper_call = lambda *a, **k: (called.append(a) or (0, ""))
        for dev in ("/etc/passwd", "/dev/null", "sda", "/dev/sda\nMKFS|x", self.root):
            r = self.send("POST", "/api/drives/mount", {"device": dev, "mountpoint": "x"})
            self.assertEqual(r.status_code, 400, dev)
        self.assertEqual(called, [])

    def test_mount_accepts_block_device(self):
        nas._is_block_device_path, saved = (lambda d: True), nas._is_block_device_path
        calls = []
        nas._helper_call = lambda *a, **k: (calls.append(a) or (0, ""))
        nas._safe_orig, orig = nas._safe, nas._safe
        nas._safe = lambda p, roots=None: p
        try:
            r = self.send("POST", "/api/drives/mount", {"device": "/dev/sdz1", "mountpoint": "x"})
        finally:
            nas._is_block_device_path = saved
            nas._safe = orig
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(any(c[0] == "MOUNT" for c in calls))

    def test_unmount_rejects_odd_targets(self):
        nas._helper_call = lambda *a, **k: (0, "")
        for body in ({"mountpoint": "-a"}, {"mountpoint": "media/x"}, {"device": "-l"},
                     {"mountpoint": "/media/x\nMKFS|y"}, {"mountpoint": "/media/../etc"}):
            r = self.send("POST", "/api/drives/unmount", body)
            self.assertEqual(r.status_code, 400, body)


class UserGroupNamesTest(Base):
    def setUp(self):
        super().setUp()
        nas.save_json(nas.USERS_FILE, [{"username": "anna"}])
        nas.save_json(nas.GROUPS_FILE, [{"name": "fam", "members": ["anna"]}])

    def test_unknown_or_odd_users_are_404(self):
        for name in ("root", "-h", "anna%0Ax"):
            self.assertEqual(self.send("PUT", f"/api/users/{name}", {"password": "x"}).status_code, 404, name)
            self.assertEqual(self.send("DELETE", f"/api/users/{name}").status_code, 404, name)
        self.assertFalse(any(c[:1] in (["smbpasswd"], ["deluser"]) for c in self.runs))

    def test_known_user_works(self):
        self.assertEqual(self.send("PUT", "/api/users/anna", {"password": "x"}).status_code, 200)

    def test_groups(self):
        self.assertEqual(self.send("DELETE", "/api/groups/nope").status_code, 404)
        self.assertEqual(self.send("PUT", "/api/groups/nope", {"members": []}).status_code, 404)
        self.assertEqual(self.send("PUT", "/api/groups/fam", {"members": ["root"]}).status_code, 400)
        self.assertEqual(self.send("POST", "/api/groups", {"name": "g2", "members": ["-x"]}).status_code, 400)
        self.assertEqual(self.send("POST", "/api/groups", {"name": "g2", "members": ["anna"]}).status_code, 201)
        self.assertEqual(self.send("PUT", "/api/groups/fam", {"members": ["anna"]}).status_code, 200)


class BackupPermissionsTest(Base):
    def test_copies_are_private(self):
        data = os.path.join(self.tmp, "data")
        os.makedirs(os.path.join(data, "samba"))
        for f in ("admin_auth.json", "shares.json"):
            with open(os.path.join(data, f), "w") as h:
                h.write("{}")
        os.chmod(os.path.join(data, "admin_auth.json"), 0o644)
        with open(os.path.join(data, "samba", "passdb.tdb"), "w") as h:
            h.write("x")
        dest = os.path.join(self.tmp, "dest")
        os.makedirs(dest, mode=0o755)                  # existing, too open
        saved = nas.DATA_DIR
        nas.DATA_DIR = data
        try:
            nas._copy_data_to(dest)
            nas._copy_data_to(dest)                    # second run: files exist already
        finally:
            nas.DATA_DIR = saved
        self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o700)
        for rel in ("admin_auth.json", "shares.json", "meta.json", "samba", "samba/passdb.tdb"):
            mode = stat.S_IMODE(os.stat(os.path.join(dest, rel)).st_mode)
            self.assertEqual(mode, 0o700 if rel == "samba" else 0o600, rel)
        self.assertEqual(json.load(open(os.path.join(dest, "admin_auth.json"))), {})


if __name__ == "__main__":
    unittest.main()
