#!/usr/bin/env python3
"""Haertung Paket 2 und 3: atomares Speichern, Helfer-Protokoll, lokale Backups, Editor,
Symlinks, Timeouts, Rate-Limit-Speicher, Notfallblatt, clamd mit Surrogat-Namen."""
import datetime
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)

import app as nas  # noqa: E402
import clamav  # noqa: E402
import notfallblatt  # noqa: E402
from ratelimit import Limiter  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "media")
        os.makedirs(self.root)
        self.saved = (nas._OPTIONS, nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE, nas.MOUNTS_FILE,
                      nas.BACKUPS_FILE, nas.reload_samba)
        nas._OPTIONS = {"file_allowed_roots": [self.root]}
        nas.SHARES_FILE = os.path.join(self.tmp, "shares.json")
        nas.USERS_FILE = os.path.join(self.tmp, "users.json")
        nas.GROUPS_FILE = os.path.join(self.tmp, "groups.json")
        nas.MOUNTS_FILE = os.path.join(self.tmp, "mounts.json")
        nas.BACKUPS_FILE = os.path.join(self.tmp, "backups.json")
        for f in (nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE, nas.MOUNTS_FILE, nas.BACKUPS_FILE):
            nas.save_json(f, [])
        nas.reload_samba = lambda: None
        nas.app.config["TESTING"] = True
        nas.app.secret_key = "test-key"
        self.c = nas.app.test_client()
        self.c.get("/api/roots")
        with self.c.session_transaction() as sess:
            self.csrf = sess.get("csrf", "")

    def tearDown(self):
        (nas._OPTIONS, nas.SHARES_FILE, nas.USERS_FILE, nas.GROUPS_FILE, nas.MOUNTS_FILE,
         nas.BACKUPS_FILE, nas.reload_samba) = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def send(self, method, path, body=None, **kw):
        return self.c.open(path, method=method, json=body, headers={"X-CSRF-Token": self.csrf}, **kw)

    def write(self, rel, data=b"x"):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p


class StoreTest(Base):
    def test_save_json_keeps_mode_and_leaves_no_temp_file(self):
        p = os.path.join(self.tmp, "x.json")
        nas.save_json(p, {"a": 1})
        os.chmod(p, 0o600)
        nas.save_json(p, {"a": 2})
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(json.load(open(p)), {"a": 2})
        self.assertEqual([n for n in os.listdir(self.tmp) if ".tmp." in n], [])

    def test_admin_auth_is_created_private(self):
        p = os.path.join(self.tmp, "admin_auth.json")
        nas.save_json(p, {})
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_readers_never_see_a_half_written_file(self):
        p = os.path.join(self.tmp, "big.json")
        nas.save_json(p, list(range(10)))
        stop, bad = threading.Event(), []

        def writer():
            n = 0
            while not stop.is_set():
                n += 1
                nas.save_json(p, list(range(2000 + n % 50)))

        def reader():
            while not stop.is_set():
                try:
                    with open(p) as f:
                        json.load(f)
                except ValueError as e:
                    bad.append(e)

        ts = [threading.Thread(target=writer) for _ in range(2)] + [threading.Thread(target=reader) for _ in range(2)]
        for t in ts:
            t.start()
        time.sleep(1.0)
        stop.set()
        for t in ts:
            t.join()
        self.assertEqual(bad, [])

    def test_load_json_logs_parse_errors(self):
        p = os.path.join(self.tmp, "broken.json")
        open(p, "w").write("{nicht json")
        buf = io.StringIO()
        old, sys.stdout = sys.stdout, buf
        try:
            self.assertEqual(nas.load_json(p, ["d"]), ["d"])
            self.assertEqual(nas.load_json(os.path.join(self.tmp, "fehlt.json"), ["d"]), ["d"])
        finally:
            sys.stdout = old
        self.assertIn("broken.json", buf.getvalue())
        self.assertEqual(buf.getvalue().count("[JSON]"), 1)      # a missing file is not an error

    def test_parallel_share_creation_loses_nothing(self):
        errs = []

        def make(i):
            r = self.send("POST", "/api/shares", {"name": f"S{i}", "path": os.path.join(self.root, f"s{i}")})
            if r.status_code != 201:
                errs.append(r.status_code)

        ts = [threading.Thread(target=make, args=(i,)) for i in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        self.assertEqual(len(nas.load_json(nas.SHARES_FILE, [])), 12)

    def test_auto_backup_uses_a_real_lock(self):
        self.assertTrue(hasattr(nas._auto_backup_lock, "acquire"))
        self.assertFalse(hasattr(nas, "_backup_lock"))


class HelperFifoTest(Base):
    """A fake helper: one sequential loop on a FIFO with one result file."""

    def setUp(self):
        super().setUp()
        self.fifo = os.path.join(self.tmp, "cmd")
        self.result = os.path.join(self.tmp, "result")
        os.mkfifo(self.fifo)
        self.keep = (nas.MOUNT_FIFO, nas.MOUNT_RESULT, dict(nas._HELPER_STATE))
        nas.MOUNT_FIFO, nas.MOUNT_RESULT = self.fifo, self.result
        nas._HELPER_STATE["timed_out"] = False
        self.stop = False
        self.seen = []
        self.fd = os.open(self.fifo, os.O_RDWR)
        self.thread = threading.Thread(target=self.helper, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.stop = True
        os.write(self.fd, b"QUIT|||\n")
        self.thread.join(2)
        os.close(self.fd)
        nas.MOUNT_FIFO, nas.MOUNT_RESULT = self.keep[0], self.keep[1]
        nas._HELPER_STATE.update(self.keep[2])
        super().tearDown()

    def helper(self):
        buf = b""
        while not self.stop:
            buf += os.read(self.fd, 256)
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                action = line.decode().split("|")[0]
                if action == "QUIT":
                    return
                self.seen.append(action)
                delay = 1.0 if action == "SLOW" else 0.05
                time.sleep(delay)
                with open(self.result, "w") as f:
                    f.write(f"0|{action}\n")

    def test_parallel_calls_each_get_their_own_answer(self):
        got = {}

        def call(name):
            got[name] = nas._helper_call(name, timeout=10)

        ts = [threading.Thread(target=call, args=(f"CMD{i}",)) for i in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(got, {f"CMD{i}": (0, f"CMD{i}") for i in range(6)})

    def test_late_answer_is_not_given_to_the_next_call(self):
        rc, out = nas._helper_call("SLOW", timeout=0.3)
        self.assertEqual((rc, out), (1, "Timeout"))
        self.assertEqual(nas._helper_call("FAST", timeout=10), (0, "FAST"))

    def test_helper_still_busy_is_reported(self):
        nas._HELPER_BUSY_WAIT, old = 0.2, nas._HELPER_BUSY_WAIT
        try:
            self.assertEqual(nas._helper_call("SLOW", timeout=0.1)[1], "Timeout")
            rc, out = nas._helper_call("FAST", timeout=5)
            self.assertEqual(rc, 1)
            self.assertIn("beschäftigt", out)
        finally:
            nas._HELPER_BUSY_WAIT = old
        time.sleep(1.2)

    def test_mount_gets_a_long_timeout(self):
        self.assertGreaterEqual(nas.MOUNT_TIMEOUT, 60)


class BackupJobTest(Base):
    def test_name_and_keep_validation(self):
        for bad in ("../x", "..", "a/b", "ä ö", "...."):
            name = nas._backup_job_name(bad)
            self.assertNotIn("/", name)
            self.assertFalse(name.startswith("."))
        self.assertEqual(nas._backup_job_name(".."), "")
        for ok in (1, "3", 10):
            self.assertEqual(nas._backup_keep(ok), int(ok))
        for bad in (0, -1, None, "x", True, -0.5):
            self.assertIsNone(nas._backup_keep(bad))

    def test_api_rejects_bad_keep_and_cleans_name(self):
        src, dst = os.path.join(self.root, "src"), os.path.join(self.root, "dst")
        os.makedirs(src)
        os.makedirs(dst)
        for keep in (0, -2, None, "abc"):
            r = self.send("POST", "/api/backups", {"name": "j", "src": src, "dst": dst, "keep": keep})
            self.assertEqual(r.status_code, 400, keep)
        r = self.send("POST", "/api/backups", {"name": "../../böse job", "src": src, "dst": dst, "keep": 2})
        self.assertEqual(r.status_code, 201)
        job = r.get_json()
        self.assertTrue(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", job["name"]), job["name"])
        r = self.send("PUT", f"/api/backups/{job['id']}", {"keep": 0})
        self.assertEqual(r.status_code, 400)
        r = self.send("PUT", f"/api/backups/{job['id']}", {"name": ".."})
        self.assertEqual(r.status_code, 400)

    def test_unmounted_drive_is_detected_but_system_paths_are_fine(self):
        usb = os.path.join(self.root, "usb1")
        os.makedirs(os.path.join(usb, "backup"))
        nas.save_json(nas.MOUNTS_FILE, [{"mountpoint": usb, "device": "/dev/x"}])
        saved = nas._mounted_points
        try:
            nas._mounted_points = lambda: set()
            self.assertEqual(nas._unmounted_mountpoint_for(os.path.join(usb, "backup")), usb)
            self.assertIsNone(nas._unmounted_mountpoint_for(os.path.join(self.root, "share")))
            nas._mounted_points = lambda: {usb}
            self.assertIsNone(nas._unmounted_mountpoint_for(os.path.join(usb, "backup")))
        finally:
            nas._mounted_points = saved

    def test_rsync_timeout_is_long(self):
        self.assertGreaterEqual(nas.BACKUP_RSYNC_TIMEOUT, 24 * 3600)

    def _run_job(self, job):
        nas.save_json(nas.BACKUPS_FILE, [job])
        r = self.send("POST", f"/api/backups/{job['id']}/run")
        self.assertEqual(r.status_code, 200)
        for _ in range(100):
            if not nas._backup_status.get(job["id"], {}).get("running"):
                break
            time.sleep(0.1)
        return nas._backup_status[job["id"]]

    @unittest.skipUnless(shutil.which("rsync"), "rsync fehlt")
    def test_run_never_deletes_everything_with_broken_keep(self):
        src, dst = os.path.join(self.root, "src"), os.path.join(self.root, "dst")
        os.makedirs(src)
        os.makedirs(dst)
        open(os.path.join(src, "f.txt"), "w").write("daten")
        job = {"id": "j1", "name": "daily", "src": src, "dst": dst, "keep": None, "schedule": "manual"}
        st = self._run_job(job)
        self.assertEqual(st.get("last_error"), "", st)
        made = [d for d in os.listdir(dst) if d.startswith("daily_")]
        self.assertEqual(len(made), 1)
        self.assertTrue(os.path.exists(os.path.join(dst, made[0], "f.txt")))

    def test_run_refuses_an_unmounted_target(self):
        src, usb = os.path.join(self.root, "src"), os.path.join(self.root, "usb9")
        os.makedirs(src)
        os.makedirs(usb)
        nas.save_json(nas.MOUNTS_FILE, [{"mountpoint": usb, "device": "/dev/x"}])
        saved = nas._mounted_points
        nas._mounted_points = lambda: set()
        try:
            st = self._run_job({"id": "j2", "name": "d", "src": src, "dst": usb, "keep": 3})
        finally:
            nas._mounted_points = saved
        self.assertIn("nicht eingehängt", st["last_error"])
        self.assertEqual(os.listdir(usb), [])

    def test_run_refuses_a_hand_edited_traversal_name(self):
        src, dst = os.path.join(self.root, "src"), os.path.join(self.root, "dst")
        os.makedirs(src)
        os.makedirs(dst)
        before = set(os.listdir(self.root))
        st = self._run_job({"id": "j3", "name": "..", "src": src, "dst": dst, "keep": 3})
        self.assertTrue(st["last_error"])
        self.assertEqual(set(os.listdir(self.root)), before)


class EditorTest(Base):
    def test_too_large_is_413_with_message(self):
        p = self.write("big.log", b"a" * (nas.EDIT_MAX_BYTES + 1))
        r = self.c.get("/api/files/content", query_string={"path": p})
        self.assertEqual(r.status_code, 413)
        self.assertIn("zu groß", r.get_json()["error"])

    def test_utf8_file_is_editable_and_non_utf8_is_read_only(self):
        p = self.write("a.txt", "Grüße".encode("utf-8"))
        d = self.c.get("/api/files/content", query_string={"path": p}).get_json()
        self.assertEqual((d["content"], d["readonly"]), ("Grüße", False))
        q = self.write("b.csv", "Grüße".encode("cp1252"))
        d = self.c.get("/api/files/content", query_string={"path": q}).get_json()
        self.assertTrue(d["readonly"])
        self.assertEqual(d["code"], "not_utf8")

    def test_write_refuses_to_destroy_a_non_utf8_file(self):
        q = self.write("b.csv", "Grüße".encode("cp1252"))
        r = self.send("POST", "/api/files/write", {"path": q, "content": "kaputt"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(open(q, "rb").read(), "Grüße".encode("cp1252"))

    def test_write_is_atomic_and_keeps_the_mode(self):
        p = self.write("c.conf", b"alt")
        os.chmod(p, 0o640)
        r = self.send("POST", "/api/files/write", {"path": p, "content": "neu äö"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(open(p, encoding="utf-8").read(), "neu äö")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o640)
        self.assertEqual([n for n in os.listdir(self.root) if ".tmp." in n], [])

    def test_write_rejects_too_large_and_non_text(self):
        p = self.write("d.txt", b"x")
        self.assertEqual(self.send("POST", "/api/files/write", {"path": p, "content": 5}).status_code, 400)
        big = "a" * (nas.EDIT_MAX_BYTES + 1)
        self.assertEqual(self.send("POST", "/api/files/write", {"path": p, "content": big}).status_code, 413)


class SymlinkTest(Base):
    def setUp(self):
        super().setUp()
        self.target = os.path.join(self.root, "ziel")
        os.makedirs(self.target)
        open(os.path.join(self.target, "wichtig.txt"), "w").write("da")
        self.link = os.path.join(self.root, "link")
        os.symlink(self.target, self.link)

    def test_delete_removes_the_link_only(self):
        r = self.send("POST", "/api/files/delete", {"path": self.link})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(os.path.lexists(self.link))
        self.assertTrue(os.path.exists(os.path.join(self.target, "wichtig.txt")))

    def test_delete_of_a_link_to_the_outside_leaves_the_target(self):
        outside = os.path.join(self.tmp, "aussen.txt")
        open(outside, "w").write("x")
        os.symlink(outside, os.path.join(self.root, "l2"))
        self.assertEqual(self.send("POST", "/api/files/delete", {"path": os.path.join(self.root, "l2")}).status_code, 200)
        self.assertTrue(os.path.exists(outside))

    def test_rename_renames_the_link(self):
        r = self.send("POST", "/api/files/rename", {"path": self.link, "new_name": "neu"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(os.path.islink(os.path.join(self.root, "neu")))
        self.assertTrue(os.path.isdir(self.target))

    def test_rename_does_not_overwrite(self):
        self.write("belegt.txt", b"b")
        r = self.send("POST", "/api/files/rename", {"path": self.link, "new_name": "belegt.txt"})
        self.assertEqual(r.status_code, 409)

    def test_move_moves_the_link(self):
        os.makedirs(os.path.join(self.root, "dir"))
        r = self.send("POST", "/api/files/move", {"src": self.link, "dst": os.path.join(self.root, "dir")})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(os.path.islink(os.path.join(self.root, "dir", "link")))
        self.assertTrue(os.path.isdir(self.target))

    def test_copy_keeps_links_as_links(self):
        os.makedirs(os.path.join(self.root, "ordner"))
        os.symlink(self.target, os.path.join(self.root, "ordner", "l"))
        r = self.send("POST", "/api/files/copy", {"src": os.path.join(self.root, "ordner"),
                                                  "dst": os.path.join(self.root, "kopie")})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(os.path.islink(os.path.join(self.root, "kopie", "l")))


class DriveTimeoutTest(Base):
    def test_lsblk_has_a_timeout_and_survives_it(self):
        asked = []

        def fake(timeout, disk=None):
            asked.append((disk, timeout))
            raise subprocess.TimeoutExpired("lsblk", timeout)
        saved = nas._lsblk, nas._real_disks
        nas._lsblk, nas._real_disks = fake, lambda: ["zzz"]
        try:
            # the drive stays in the list, marked as hanging (see test_drive_hang.py)
            self.assertEqual([(d["name"], d["not_responding"]) for d in nas.list_block_devices()], [("zzz", True)])
        finally:
            nas._lsblk, nas._real_disks = saved
            nas._HANG.update(active=False, time=0.0, devices=[])
        self.assertEqual(asked, [(None, nas.LSBLK_TIMEOUT), ("zzz", nas.LSBLK_DISK_TIMEOUT)])
        self.assertLessEqual(nas.LSBLK_TIMEOUT, 10)

    def test_probe_is_cached(self):
        calls = []
        saved = nas._probe_fstype_uncached
        nas._probe_fstype_uncached = lambda dev: (calls.append(dev) or "ext4")
        nas._PROBE_CACHE.clear()
        try:
            self.assertEqual(nas.probe_fstype("/dev/zzz1"), "ext4")
            self.assertEqual(nas.probe_fstype("/dev/zzz1"), "ext4")
            self.assertEqual(calls, ["/dev/zzz1"])
            nas._PROBE_CACHE["/dev/zzz1"] = (time.time() - 100, "ext4")
            nas.probe_fstype("/dev/zzz1")
            self.assertEqual(len(calls), 2)
        finally:
            nas._probe_fstype_uncached = saved
            nas._PROBE_CACHE.clear()


class RateLimitMemoryTest(unittest.TestCase):
    def test_record_flood_is_bounded_and_old_state_dropped(self):
        now = [1000.0]
        lim = Limiter(clock=lambda: now[0])
        lim.MAX_KEYS = 500
        for i in range(5000):
            now[0] += 0.01
            lim.record(f"user:name{i}")
        self.assertLessEqual(len(lim._buckets), 500 + 200)
        for i in range(3000):
            now[0] += 0.01
            lim.lock(f"ip:{i}", 60, 3600)
        self.assertLessEqual(len(lim._locks), 500 + 200)

    def test_expired_locks_are_swept(self):
        now = [0.0]
        lim = Limiter(clock=lambda: now[0])
        lim.lock("ip:1", 10, 100)
        now[0] = 2 * 24 * 3600
        for i in range(400):
            lim.record(f"k{i}")
        self.assertNotIn("ip:1", lim._locks)

    def test_lock_escalation_still_works(self):
        now = [0.0]
        lim = Limiter(clock=lambda: now[0])
        self.assertEqual(lim.lock("ip:a", 10, 1000), 10)
        now[0] += 11
        self.assertEqual(lim.lock("ip:a", 10, 1000), 20)


class NotfallblattTest(unittest.TestCase):
    NOW = datetime.datetime(2026, 10, 15, 8, 30)

    def job(self, **kw):
        j = {"id": "ab12cd34", "name": "N", "engine": "restic", "encrypt": True,
             "sources": ["/media/Meine Fotos/2024"],
             "target": {"provider": "hetzner", "host": "u1.your-storagebox.de", "port": 22,
                        "user": "u1", "password": "p"},
             "remote_path": "mein ordner", "password": "pw"}
        j.update(kw)
        return j

    def test_paths_with_spaces_are_quoted(self):
        page = notfallblatt.render(self.job(), "de", self.NOW)
        self.assertIn("--include &quot;/media/Meine Fotos/2024&quot;", page)
        self.assertNotIn("--include /media/Meine", page)

    def test_quote_helper(self):
        self.assertEqual(notfallblatt._q("/share"), "/share")
        self.assertEqual(notfallblatt._q("a b"), '"a b"')
        self.assertEqual(notfallblatt._q('a"$b'), '"a\\"\\$b"')

    def test_local_restic_has_one_full_restore_and_a_marked_alternative(self):
        page = notfallblatt.render(self.job(sources=["/share"], target={"provider": "local", "path": "/media/usb2"}),
                                   "de", self.NOW)
        self.assertEqual(page.count("restore latest --target ./wiederhergestellt\n"), 1)
        self.assertIn("# oder nur den ersten Quellordner", page)
        self.assertIn("--include /share", page)


class ClamavTest(unittest.TestCase):
    def test_surrogate_file_names_do_not_crash(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        got = []

        def serve():
            c, _ = srv.accept()
            got.append(c.recv(4096))
            c.sendall(b"x: OK\0")
            c.close()
        t = threading.Thread(target=serve)
        t.start()
        name = "/tmp/" + os.fsdecode(b"\xff\xfe.bin")
        verdict, _ = clamav.scan_path(name, "127.0.0.1", srv.getsockname()[1], timeout=5)
        t.join()
        srv.close()
        self.assertEqual(verdict, "clean")
        self.assertIn(b"\xff\xfe.bin", got[0])


class TemplateTest(unittest.TestCase):
    def setUp(self):
        self.src = open(os.path.join(APP, "templates", "index.html"), encoding="utf-8").read()

    def test_plain_text_sinks_use_traw(self):
        for needle in ("confirm(t('confirm_del_share'", "confirm(t('confirm_del_user'", "confirm(t('confirm_del_group'",
                       "confirm(t('confirm_del_file'", "prompt(t('new_folder", "textContent=t('edit_title'",
                       "toast(t('folder_created'", "toast(t('mounted_ok'"):
            self.assertNotIn(needle, self.src)

    def test_ids_in_urls_are_encoded(self):
        for bad in ("'/shares/'+n)", "'/users/'+u)", "'/groups/'+n)", "'/users/'+e,", "'/groups/'+e,",
                    "'/shares/'+editName"):
            self.assertNotIn(bad, self.src)

    def test_new_i18n_key_exists_once_per_language(self):
        self.assertEqual(len(re.findall(r"\bedit_readonly_not_utf8:", self.src)), 2)
        self.assertIn("fileedit-save", self.src)
        self.assertIn("d.readonly", self.src)


if __name__ == "__main__":
    unittest.main()
