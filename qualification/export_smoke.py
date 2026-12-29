# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise real OTLP TLS, authentication, retry and partial-rejection behavior."""
import argparse
import base64
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading


class TLSGateway(ThreadingHTTPServer):
    def get_request(self):
        client, address = super().get_request()
        try:
            client.settimeout(5)
            self.first_bytes.append(client.recv(1, socket.MSG_PEEK).hex())
            return self.context.wrap_socket(client, server_side=True), address
        except OSError as error:
            self.handshake_errors.append(str(error))
            client.close()
            raise


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        assert self.path == "/v1/metrics"
        body = self.rfile.read(int(self.headers["Content-Length"]))
        authorized = self.headers.get("Authorization") == self.server.expected
        if not authorized:
            code, reply = 401, b""
        else:
            code, reply = self.server.responses.pop(0)
        self.server.requests.append({"path": self.path, "authorized": authorized, "status": code,
                                     "tls": self.connection.version(), "response_hex": reply.hex(),
                                     "body_b64": base64.b64encode(body).decode()})
        self.send_response(code)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_):
        pass


def run(executable, gateway, authority, credentials, responses, success, calls):
    gateway.responses = list(responses)
    gateway.requests = []
    gateway.first_bytes = []
    gateway.handshake_errors = []
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=f"https://127.0.0.1:{gateway.server_port}",
               OTEL_EXPORTER_OTLP_HEADERS="authorization=Bearer%20" + credentials,
               NO_PROXY="127.0.0.1")
    if authority:
        env["OTEL_EXPORTER_OTLP_CERTIFICATE"] = str(authority)
    result = subprocess.run([str(executable), "replay"], env=env, capture_output=True, timeout=30,
                            input=b'{"type":"graph","nodes":1,"publishers":0,"subscriptions":0}\n')
    if (result.returncode == 0) != success:
        diagnostic = result.stderr.replace(credentials.encode(), b"[redacted]").decode(errors="replace")
        raise AssertionError({"exit": result.returncode, "agent": diagnostic,
                              "statuses": [row["status"] for row in gateway.requests],
                              "tls_first_bytes": gateway.first_bytes, "tls_errors": gateway.handshake_errors})
    assert len(gateway.requests) == calls
    assert gateway.first_bytes and set(gateway.first_bytes) == {"16"}, "expected TLS handshakes only"
    assert all(credentials.encode() not in base64.b64decode(row["body_b64"]) for row in gateway.requests)
    assert not gateway.responses, "gateway did not serve all prescribed responses"
    assert credentials.encode() not in result.stderr + result.stdout
    return {"exit": result.returncode, "first_bytes_hex": list(gateway.first_bytes),
            "requests": list(gateway.requests), "diagnostics_exclude_credentials": True}


def check(executable, output=None):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=work, check=True, capture_output=True)
        # LibreSSL appends -addext to extensions from the host's default profile.
        # A duplicate basicConstraints makes the resulting trust anchor invalid.
        (work / "fixture.cnf").write_text(
            "[req]\ndistinguished_name=dn\n[dn]\n[authority]\n"
            "basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n")
        openssl("req", "-config", "fixture.cnf", "-extensions", "authority",
                "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Test CA",
                "-keyout", "ca.key", "-out", "ca.crt")
        openssl("req", "-config", "fixture.cnf", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                "-keyout", "server.key", "-out", "server.csr")
        (work / "ext").write_text("subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-extfile", "ext", "-days", "1", "-out", "server.crt")
        secret = secrets.token_hex(24)
        gateway = TLSGateway(("127.0.0.1", 0), Gateway)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(work / "server.crt", work / "server.key")
        gateway.context = context
        gateway.expected = "Bearer " + secret
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        try:
            cert = work / "ca.crt"
            cases = {}
            cases["retry"] = run(executable, gateway, cert, secret, [(503, b""), (200, b"")], True, 2)
            cases["bad_credentials"] = run(executable, gateway, cert, secrets.token_hex(24), [], False, 1)
            # A protobuf ExportMetricsServiceResponse with one rejected data point.
            cases["partial_rejection"] = run(executable, gateway, cert, secret, [(200, bytes.fromhex("0a020801"))], False, 1)
            cases["untrusted_ca"] = run(executable, gateway, None, secret, [], False, 0)
            retry = cases["retry"]["requests"]
            assert retry[0]["body_b64"] == retry[1]["body_b64"] and retry[0]["body_b64"]
            if output:
                with output.open("x") as stream:
                    json.dump({"agent_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                               "fixture_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                               "cases": cases}, stream, indent=2)
                    stream.write("\n")
            print("PASS: authenticated TLS, transient retry, 401, partial rejection and untrusted CA")
        finally:
            gateway.shutdown()
            gateway.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions for this fixture")
    check(args.agent.resolve(), args.out)
