"""MAT import boundary. Compose runs the parser on a private, isolated network."""

import http.client
import json
import os
import subprocess
import sys
import threading
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from app.impedance import extract_impedance, spectrum_from_eis, valid_spectrum
from app.upload_limits import MAX_DATA_BYTES, MAX_METADATA_BYTES


_DEADLINE = 15
_SLOT = threading.BoundedSemaphore(1)
_UNAVAILABLE = "MAT parser unavailable or timed out. Retry this file."


class MatWorkerError(RuntimeError):
    """The parser was unable to return a trustworthy result."""


def _remote(url, options, stream, length):
    try:
        target = urlsplit(url)
        if target.scheme != "http" or not target.hostname:
            raise MatWorkerError(_UNAVAILABLE)
        conn = http.client.HTTPConnection(target.hostname, target.port, timeout=_DEADLINE + 5)
    except ValueError as exc:
        raise MatWorkerError(_UNAVAILABLE) from exc

    def body():
        yield options
        while chunk := stream.read(128 * 1024):
            yield chunk

    try:
        conn.request("POST", "/parse", body(), {"Content-Length": str(length)})
        response = conn.getresponse()
        if response.status != 200:
            raise MatWorkerError(_UNAVAILABLE)
        return response.read(MAX_METADATA_BYTES + 1)
    finally:
        conn.close()


def _local(options, stream, length):
    # Standalone development and tests. Never inherit DB credentials. A failed
    # connection to the configured service must never fall back to this path.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ}
    env.update(MAX_DATA_BYTES=str(MAX_DATA_BYTES), MAX_METADATA_BYTES=str(MAX_METADATA_BYTES))
    result = subprocess.run(
        [sys.executable, "-B", "-E", "-s", "-m", "app.mat_worker", "--stdin", str(length)],
        cwd=Path(__file__).resolve().parents[1], env=env, input=options + stream.read(length - len(options)),
        stdout=subprocess.PIPE, timeout=_DEADLINE, check=True,
    )
    return result.stdout


def _request(stream, operation):
    """Accept only a bounded JSON reply and rewind the original upload for storage."""
    try:
        options = json.dumps(operation, allow_nan=False).encode() + b"\n"
        if len(options) > MAX_METADATA_BYTES:
            raise ValueError("MAT filename or shared form values are too large")
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(0)
        if size > MAX_DATA_BYTES:
            raise ValueError("MAT file is too large")
        length = len(options) + size
        url = os.environ.get("MAT_WORKER_URL")
        with _SLOT:
            if url is None:
                raw = _local(options, stream, length)
            else:
                raw = _remote(url, options, stream, length)
        if len(raw) > MAX_METADATA_BYTES:
            raise MatWorkerError(_UNAVAILABLE)
        reply = json.loads(raw)
    except (OSError, http.client.HTTPException, subprocess.SubprocessError,
            json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise MatWorkerError(_UNAVAILABLE) from exc
    finally:
        stream.seek(0)
    if not isinstance(reply, dict):
        raise MatWorkerError(_UNAVAILABLE)
    if isinstance(reply.get("error"), str):
        raise ValueError(reply["error"][:512])
    return reply


def parse_mat(filename, stream, defaults=None):
    header, run_end, _ = parse_mat_with_spectrum(filename, stream, defaults)
    return header, run_end


def parse_mat_with_spectrum(filename, stream, defaults=None):
    """Accept the original two-field worker response as a cache miss during upgrades."""
    reply = _request(stream, [filename, defaults])
    header = reply.get("header")
    if (isinstance(header, dict) and isinstance(reply.get("is_run_end"), bool)
            and all(isinstance(header.get(k), dict) for k in ("instrument", "device", "test"))):
        run_end = reply["is_run_end"]
        spectrum = reply.get("spectrum")
        return header, run_end, spectrum if not run_end and valid_spectrum(spectrum) else None
    raise MatWorkerError(_UNAVAILABLE)


def read_impedance(stream):
    """Fetch signed Re(Z), Im(Z) and optional frequencies from the isolated reader."""
    spectrum = _request(stream, {"operation": "impedance"})
    if not valid_spectrum(spectrum):
        raise MatWorkerError(_UNAVAILABLE)
    return spectrum


def _parse(source, length):
    from app.mat_header import mat_export_with_eis

    try:
        line = source.readline(min(length, MAX_METADATA_BYTES))
        size = length - len(line)
        if not line.endswith(b"\n") or not 0 <= size <= MAX_DATA_BYTES:
            raise ValueError("Invalid MAT request size")
        operation = json.loads(line)
        data = source.read(size)
        if len(data) != size:
            raise ValueError("Incomplete MAT file")
        if operation == {"operation": "impedance"}:
            spectrum = extract_impedance(BytesIO(data))
            reply = json.dumps(spectrum, allow_nan=False, separators=(",", ":")).encode()
            if len(reply) > MAX_METADATA_BYTES:
                raise ValueError("Spectrum exceeds the chart response size limit")
            return reply
        if not isinstance(operation, list) or len(operation) != 2:
            raise ValueError("Invalid MAT operation")
        filename, defaults = operation
        header, run_end, eis = mat_export_with_eis(filename, BytesIO(data), defaults)
        result = {"header": header, "is_run_end": run_end}
        reply = json.dumps(result, allow_nan=False).encode()
        if len(reply) > MAX_METADATA_BYTES:
            raise ValueError("Generated MAT header is too large")
        # A spectrum is optional. Invalid chart data or a full reply must
        # never prevent a valid header and the original MAT from being stored.
        if not run_end and "EIS" in eis:
            try:
                result["spectrum"] = spectrum_from_eis(eis)
                combined = json.dumps(result, allow_nan=False, separators=(",", ":")).encode()
                if len(combined) <= MAX_METADATA_BYTES:
                    return combined
            except (TypeError, ValueError, OverflowError, FloatingPointError):
                pass
        return reply
    except ValueError as exc:
        return json.dumps({"error": str(exc)[:512]}).encode()
    except (TypeError, OverflowError, RecursionError):
        return b'{"error": "Unsupported MAT value in the generated header"}'


def _limits():
    if sys.platform == "linux":
        import resource
        import signal

        # A wall-clock deadline also interrupts a child stuck in native code.
        signal.alarm(_DEADLINE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        memory = 384 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def _serve():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ForkingMixIn

    class Server(ForkingMixIn, HTTPServer):
        max_children = 1

        def finish_request(self, request, client_address):
            _limits()
            super().finish_request(request, client_address)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(204 if self.path == "/health" else 404)
            self.end_headers()

        def do_POST(self):
            if self.path != "/parse" or "Transfer-Encoding" in self.headers:
                return self.send_error(400)
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                return self.send_error(400)
            if not 0 < length <= MAX_DATA_BYTES + MAX_METADATA_BYTES:
                return self.send_error(413)
            result = _parse(self.rfile, length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

    with Server(("0.0.0.0", 8010), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    # Preload SciPy once in a single-threaded supervisor, then give each
    # upload a fresh process. A corrupt file cannot poison the next parse.
    os.environ["OPENBLAS_NUM_THREADS"] = os.environ["OMP_NUM_THREADS"] = "1"
    import app.mat_header

    if sys.argv[1:2] == ["--stdin"]:
        _limits()
        sys.stdout.buffer.write(_parse(sys.stdin.buffer, int(sys.argv[2])))
    else:
        _serve()
