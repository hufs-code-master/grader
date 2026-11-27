import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile


HOST = os.environ.get("GRADER_HOST", "0.0.0.0")
PORT = int(os.environ.get("GRADER_PORT", "8090"))
MAX_BODY_BYTES = int(os.environ.get("GRADER_MAX_BODY_BYTES", "8388608"))
MEMORY_MB = int(os.environ.get("GRADER_MEMORY_MB", "512"))
TIMEOUT_SECONDS = float(os.environ.get("GRADER_TIMEOUT_SECONDS", "10"))
MAX_OUTPUT_BYTES = int(os.environ.get("GRADER_MAX_OUTPUT_BYTES", "65536"))


def reject_json_constant(value):
    raise ValueError(value)


def read_output(stream):
    # 응답 한도까지 보관하고 이후 출력도 계속 읽어 파이프가 막히지 않게 한다.
    output = stream.read(MAX_OUTPUT_BYTES)
    while stream.read(65536):
        pass
    return output.decode("utf-8", errors="replace")


def run_script(script, stdin):
    command = ["prlimit", f"--as={MEMORY_MB * 1024 * 1024}", "--",
               sys.executable, "-I", "-X", "utf8", "grader.py"]
    with TemporaryDirectory() as directory, TemporaryFile(dir=directory) as script_input:
        (Path(directory) / "grader.py").write_bytes(script)
        script_input.write(stdin)
        script_input.seek(0)

        stdout_read, stdout_write = os.pipe()
        stderr_read, stderr_write = os.pipe()
        with (
            os.fdopen(stdout_read, "rb") as stdout,
            os.fdopen(stderr_read, "rb") as stderr,
            os.fdopen(stdout_write, "wb") as stdout_pipe,
            os.fdopen(stderr_write, "wb") as stderr_pipe,
            ThreadPoolExecutor(max_workers=2) as readers,
        ):
            process = subprocess.Popen(
                command, cwd=directory, stdin=script_input,
                stdout=stdout_pipe, stderr=stderr_pipe, start_new_session=True,
                env={"PATH": os.environ.get("PATH", os.defpath)},
            )
            stdout_pipe.close()
            stderr_pipe.close()
            stdout_result = readers.submit(read_output, stdout)
            stderr_result = readers.submit(read_output, stderr)

            # 자식의 출력 파이프가 열려 있어도 스크립트 종료를 먼저 확인한다.
            timed_out = False
            try:
                process.communicate(timeout=TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()

            return {
                "exit_code": None if timed_out else process.returncode,
                "timed_out": timed_out,
                "stdout": stdout_result.result(),
                "stderr": stderr_result.result(),
            }


class GraderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        self.started = time.monotonic()
        super().handle_one_request()

    def log_request(self, code="-", size="-"):
        elapsed_ms = (time.monotonic() - self.started) * 1000
        path = getattr(self, "path", "").partition("?")[0]
        print(f"{self.command!r} {path!r} {code} {elapsed_ms:.0f}ms", flush=True)

    def log_message(self, format, *args):
        pass

    def respond(self, status, body, allow=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if status >= 400:
            self.send_header("Connection", "close")
        if allow:
            self.send_header("Allow", allow)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            self.reject_route()
        else:
            self.respond(code, {"error": "invalid HTTP request"})

    def reject_route(self):
        path = self.path.partition("?")[0]
        allowed = {"/healthz": "GET", "/grade": "POST"}.get(path)
        if allowed:
            self.respond(405, {"error": "method not allowed"}, allow=allowed)
        else:
            self.respond(404, {"error": "not found"})

    def do_GET(self):
        if self.path.partition("?")[0] == "/healthz":
            self.respond(200, {"status": "ok"})
        else:
            self.reject_route()

    def do_POST(self):
        if self.path.partition("?")[0] != "/grade":
            self.reject_route()
            return

        try:
            length = int(self.headers.get("Content-Length", ""))
            if length < 0:
                raise ValueError
        except ValueError:
            self.respond(400, {"error": "valid Content-Length required"})
            return
        if length > MAX_BODY_BYTES:
            self.respond(413, {"error": "request body too large"})
            return

        try:
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError
            body = json.loads(data, parse_constant=reject_json_constant)
            if not isinstance(body, dict) or not all(
                isinstance(body.get(key), str) for key in ("script", "stdin")
            ):
                self.respond(400, {"error": "script and stdin must be strings"})
                return
            script = body["script"].encode("utf-8")
            stdin = body["stdin"].encode("utf-8")
        except (ValueError, RecursionError):
            self.respond(400, {"error": "invalid JSON body"})
            return

        try:
            result = run_script(script, stdin)
        except OSError:
            self.respond(500, {"error": "grader could not run the script"})
            return
        self.respond(200, result)


if __name__ == "__main__":
    with ThreadingHTTPServer((HOST, PORT), GraderHandler) as server:
        server.serve_forever()
