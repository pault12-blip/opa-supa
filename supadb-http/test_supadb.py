#!/usr/bin/env python3
"""Self-test against a stub `supabase` on PATH. No network, no real project."""
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = "sbp_test_secret"
STUB = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_LOG"
[ "$SUPABASE_ACCESS_TOKEN" = sbp_test_secret ] || exit 9
for sql; do :; done
case "$sql" in *FAIL_ME*) echo "boom $SUPABASE_ACCESS_TOKEN" >&2; exit 7 ;; esac
printf '%s\\n' "$sql"
"""


class BridgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.log = os.path.join(cls.tmp.name, "argv")
        stub = os.path.join(cls.tmp.name, "supabase")
        with open(stub, "w") as f:
            f.write(STUB)
        os.chmod(stub, 0o755)
        cls.token_file = os.path.join(cls.tmp.name, "token")
        with open(cls.token_file, "w") as f:
            f.write(TOKEN + "\n")
        cls.procs = []
        cls.open_url = cls.start("127.0.0.1/32")
        cls.shut_url = cls.start("10.0.0.0/8")

    @classmethod
    def start(cls, allow):
        env = dict(os.environ, STUB_LOG=cls.log,
                   PATH=cls.tmp.name + os.pathsep + os.environ["PATH"])
        proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "supadb_http.py"),
             "--table", "events", "--column", "msg", "--column", "n:int",
             "--allow", allow, "--token-file", cls.token_file, "--port", "0"],
            env=env, stderr=subprocess.PIPE, text=True)
        cls.procs.append(proc)
        port = proc.stderr.readline().strip().rsplit(":", 1)[1]
        return f"http://127.0.0.1:{port}/insert"

    @classmethod
    def tearDownClass(cls):
        for proc in cls.procs:
            proc.terminate()
            proc.wait()
            proc.stderr.close()
        cls.tmp.cleanup()

    def setUp(self):
        if os.path.exists(self.log):
            os.remove(self.log)

    def post(self, url, body):
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def test_allowed_ip_inserts(self):
        status, text = self.post(self.open_url, b'{"msg": "O\'Hara \\\\ x", "n": 1}')
        self.assertEqual(status, 200, text)
        self.assertEqual(text.strip(),
                         'INSERT INTO public."events" ("msg", "n") '
                         "VALUES (E'O''Hara \\\\ x', 1) RETURNING *;")
        with open(self.log) as f:
            argv = f.read()
        self.assertTrue(argv.startswith("db\nquery\n--remote\n--yes\n--output\ntable\n"))
        self.assertNotIn(TOKEN, argv)

    def test_disallowed_ip_gets_403(self):
        status, _ = self.post(self.shut_url, b'{"msg": "a", "n": 1}')
        self.assertEqual(status, 403)
        self.assertFalse(os.path.exists(self.log), "CLI must not run")

    def test_bad_input_gets_400(self):
        for body in (b"{nope", b"[]", b'{"msg": "a"}', b'{"msg": "a", "n": true}',
                     b'{"msg": "a", "n": 1, "x": 2}', b'{"msg": "\\u0000", "n": 1}',
                     b'{"msg": "a", "n": 1, "n": 2}', b"[" * 20000):
            with self.subTest(body=body[:40]):
                self.assertEqual(self.post(self.open_url, body)[0], 400)
        self.assertFalse(os.path.exists(self.log), "CLI must not run")

    def test_cli_failure_gets_500(self):
        status, text = self.post(self.open_url, b'{"msg": "FAIL_ME", "n": 1}')
        self.assertEqual(status, 500)
        self.assertIn("supabase exit 7", text)
        self.assertIn("boom [redacted]", text)
        self.assertNotIn(TOKEN, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)

