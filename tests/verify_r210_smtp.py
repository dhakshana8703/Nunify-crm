"""Run with python -B tests/verify_r210_smtp.py. Requires the OpenSSL CLI."""

import os
import shutil
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from crm_store import connect
from test_r210_mark_positive import MarkPositiveTest


class Capture(socketserver.StreamRequestHandler):
    def handle(self):
        sock = self.connection
        reader = self.rfile
        sock.settimeout(15)
        recipients = []
        sock.sendall(b"220 localhost capture\r\n")
        while line := reader.readline(8192):
            command = line.split(maxsplit=1)[0].upper()
            if command == b"EHLO":
                sock.sendall(b"250-localhost\r\n250 STARTTLS\r\n")
                continue
            if command == b"STARTTLS":
                sock.sendall(b"220 Ready for TLS\r\n")
                sock = self.server.tls.wrap_socket(sock, server_side=True)
                reader = sock.makefile("rb")
                self.server.tls_used = True
                continue
            if command == b"RCPT":
                recipients.append(line.decode().split("<", 1)[1].split(">", 1)[0])
            if command == b"DATA":
                sock.sendall(b"354 End with a single dot\r\n")
                payload = bytearray()
                while part := reader.readline(8192):
                    if part == b".\r\n":
                        break
                    payload.extend(part[1:] if part.startswith(b"..") else part)
                self.server.saved.append((recipients[:], BytesParser(policy=policy.default).parsebytes(payload), time.monotonic()))
            if command == b"QUIT":
                sock.sendall(b"221 Goodbye\r\n")
                reader.close()
                sock.close()
                return
            sock.sendall(b"250 OK\r\n")


def main():
    openssl = shutil.which("openssl")
    if openssl is None and os.name == "nt":
        bundled = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/usr/bin/openssl.exe"
        if bundled.is_file():
            openssl = str(bundled)
    if openssl is None:
        raise SystemExit("Install OpenSSL to generate the ephemeral localhost test certificate.")

    (ROOT / "instance").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT / "instance") as tmp, socketserver.TCPServer(("127.0.0.1", 0), Capture) as server:
        cert = Path(tmp) / "capture.pem"
        key = Path(tmp) / "capture.key"
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048",
                        "-nodes", "-days", "1", "-keyout", str(key), "-out", str(cert), "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
                        "-addext", "keyUsage=critical,digitalSignature,keyCertSign"], check=True, capture_output=True)
        server.saved = []
        server.tls_used = False
        server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.tls.load_cert_chain(cert, key)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        case = MarkPositiveTest("test_saves_pending_hubspot_and_notifies_the_staff_in_app")
        try:
            case.setUp()
            with patch.dict(os.environ, {
                "CRM_HANDOFF_EMAIL_ENABLED": "1",
                "CRM_HANDOFF_SMTP_HOST": "127.0.0.1",
                "CRM_HANDOFF_SMTP_PORT": str(server.server_address[1]),
                "CRM_HANDOFF_SMTP_FROM": "crm@example.test",
                "CRM_HANDOFF_SMTP_USERNAME": "",
                "CRM_HANDOFF_SMTP_PASSWORD": "",
                "SSL_CERT_FILE": str(cert),
            }):
                start = time.monotonic()
                response = case.submit(outcome="meeting_booked", meeting_at="2026-12-02T11:30")
            assert response.status_code == 303 and server.tls_used
            assert len(server.saved) == 1, f"Expected one captured email, found {len(server.saved)}"
            recipients, message, received_at = server.saved[0]
            elapsed = received_at - start
            assert elapsed <= 60, f"Test inbox received the handoff after {elapsed:.3f}s (demo limit 60s)"
            assert recipients == ["ae@example.test", "manager@example.test"]
            assert message["To"] == "ae@example.test" and message["Cc"] == "manager@example.test"
            body = message.get_content()
            for text in ("Contact: Manual Contact", "Outcome: Meeting booked", "They asked for a registration",
                         "Promised next step: Discuss the demo with the AE."):
                assert text in body, text
            with closing(connect(case.database)) as db:
                result = db.execute("SELECT status, hubspot_status, receipt FROM handoffs").fetchone()
                assert tuple(result) == ("delivered", "pending", str(message["Message-ID"]))
            print(f"PASS loopback STARTTLS capture: 1 message, selected AE and manager, form HTTP 303, delivered/pending, {elapsed:.3f}s")
        finally:
            case.doCleanups()
            server.shutdown()


if __name__ == "__main__":
    main()
