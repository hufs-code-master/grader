import http.client
import json
import os
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import server


class GraderServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), server.GraderHandler)
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    def request(self, path, data=None, method=None):
        request = urllib.request.Request(self.url + path, data=data, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error

        with response:
            raw = response.read()
            self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
            self.assertEqual(int(response.headers["Content-Length"]), len(raw))
            return response.status, json.loads(raw)

    def grade(self, script, stdin=""):
        data = json.dumps({"script": textwrap.dedent(script), "stdin": stdin}).encode("utf-8")
        status, body = self.request("/grade", data)
        self.assertEqual(status, 200)
        return body

    def test_healthz(self):
        self.assertEqual(self.request("/healthz"), (200, {"status": "ok"}))

    def test_script_reads_korean_json(self):
        stdin = json.dumps({"expected": "한글", "output": "한글 답안", "max_score": 10}, ensure_ascii=False)
        result = self.grade("""
            import json
            import sys
            case = json.load(sys.stdin)
            print(case["max_score"] if case["expected"] in case["output"] else 0)
        """, stdin)
        self.assertEqual(result, {"exit_code": 0, "timed_out": False, "stdout": "10\n", "stderr": ""})

    def test_nonzero_exit_and_stderr(self):
        result = self.grade("import sys; sys.exit('실패')")
        self.assertEqual(result, {"exit_code": 1, "timed_out": False, "stdout": "", "stderr": "실패\n"})

    def test_timeout_kills_children(self):
        with patch.object(server, "TIMEOUT_SECONDS", 0.5):
            result = self.grade("""
                import subprocess
                import sys
                import time
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                print(child.pid, flush=True)
                time.sleep(60)
            """)
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])
        self.assert_child_gone(int(result["stdout"]))

    def test_normal_exit_kills_children(self):
        result = self.grade("""
            import subprocess
            import sys
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            print(child.pid)
        """)
        self.assertFalse(result["timed_out"])
        self.assertEqual(result["exit_code"], 0)
        self.assert_child_gone(int(result["stdout"]))

    def assert_child_gone(self, pid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        self.fail(f"child process {pid} was not reaped")

    def test_memory_limit(self):
        with patch.object(server, "MEMORY_MB", 64):
            result = self.grade("bytearray(1024 * 1024 * 1024)")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertFalse(result["timed_out"])
        self.assertIn("MemoryError", result["stderr"])
        self.assertEqual(self.request("/healthz")[0], 200)

    def test_output_is_truncated_before_utf8_decode(self):
        with patch.object(server, "MAX_OUTPUT_BYTES", 4):
            result = self.grade("""
                import sys
                sys.stdout.write("가나" * 300000)
                sys.stderr.write("abcde" * 300000)
            """)
        self.assertEqual(result, {"exit_code": 0, "timed_out": False, "stdout": "가�", "stderr": "abcd"})

    def test_bad_request(self):
        for data in (
            b"{",
            b"[]",
            b'{"script": 1, "stdin": ""}',
            b'{"script": ""}',
            b'{"script": "", "stdin": "", "extra": NaN}',
        ):
            with self.subTest(data=data):
                status, body = self.request("/grade", data)
                self.assertEqual(status, 400)
                self.assertIn("error", body)

        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/grade")
        connection.endheaders()
        with connection.getresponse() as response:
            self.assertEqual(response.status, 400)
            self.assertIn("error", json.load(response))

    def test_unknown_paths_and_methods(self):
        self.assertEqual(self.request("/unknown")[0], 404)
        self.assertEqual(self.request("/unknown", b"")[0], 404)
        self.assertEqual(self.request("/grade")[0], 405)
        self.assertEqual(self.request("/healthz", method="PUT")[0], 405)

    def test_body_too_large(self):
        with patch.object(server, "MAX_BODY_BYTES", 8):
            status, body = self.request("/grade", b"x" * 9)
        self.assertEqual(status, 413)
        self.assertIn("error", body)

    def test_concurrent_requests(self):
        script = """
            import sys
            import time
            from pathlib import Path
            data = sys.stdin.read()
            Path("case").write_text(data)
            time.sleep(0.2)
            print(Path("case").read_text())
        """
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.grade, script, "첫 번째")
            second = executor.submit(self.grade, script, "두 번째")
            self.assertEqual(first.result()["stdout"], "첫 번째\n")
            self.assertEqual(second.result()["stdout"], "두 번째\n")
