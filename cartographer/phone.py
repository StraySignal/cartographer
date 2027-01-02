"""The desk a phone talks to: Cartographer's app on an iPhone, over a small local network of its own.

Everything is encrypted. The code on the screen holds this laptop's certificate fingerprint and a key that works
once and for five minutes. Both screens then show a number, and only pressing Y here lets the phone in. After that
it has a token of its own and comes back without a code. Nothing is logged, and nothing secret is ever printed."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import shutil
import ssl
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlencode

PORT = 8443
LIFE = 300                                         # seconds a code works
FOLDER = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "cartographer" / "phone"
ORDERS = {"sweep", "stop", "home", "leave", "turn", "endturn", "log", "finds"}


def private(path: Path, text: str) -> None:
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    tmp.replace(path)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Keys:
    """This laptop's certificate and the phones it knows, in a folder only this user can read."""

    def __init__(self, folder: Path = FOLDER):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        self.cert, self.key, self.list = folder / "cert.pem", folder / "key.pem", folder / "phones.json"
        if not (self.cert.exists() and self.key.exists()):
            self.renew()

    def renew(self) -> None:
        """A new certificate. No phone knows this laptop after that."""
        self.list.unlink(missing_ok=True)
        before = os.umask(0o077)
        try:
            r = subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                                "-days", "3650", "-subj", "/CN=cartographer", "-keyout", str(self.key), "-out", str(self.cert)],
                               capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            raise RuntimeError("needs openssl") from None
        finally:
            os.umask(before)
        if r.returncode:
            raise RuntimeError("could not make a certificate")

    def pin(self) -> str:
        """The first half of the certificate's SHA-256, as it goes into the code."""
        der = ssl.PEM_cert_to_DER_cert(self.cert.read_text())
        return base64.urlsafe_b64encode(hashlib.sha256(der).digest()[:16]).decode().rstrip("=")

    def phones(self) -> dict:
        try:
            return json.loads(self.list.read_text())
        except (OSError, ValueError):
            return {}

    def add(self, phone: str, name: str) -> str:
        token = secrets.token_urlsafe(32)
        private(self.list, json.dumps({**self.phones(), phone: {"name": name, "token": digest(token), "since": time.strftime("%Y-%m-%d")}}))
        return token

    def knows(self, token: str) -> str | None:
        want = digest(token)
        return next((p for p, v in self.phones().items() if secrets.compare_digest(v["token"], want)), None)


class Feed:
    """What goes to one phone. Only the newest state matters, everything else is kept in order."""

    def __init__(self):
        self.ready = threading.Condition()
        self.state: dict | None = None
        self.rest: deque = deque(maxlen=400)
        self.open = True

    def put(self, message: dict) -> None:
        with self.ready:
            if message["k"] == "state":
                self.state = message
            else:
                self.rest.append(message)
            self.ready.notify()

    def take(self, wait: float) -> list[dict]:
        with self.ready:
            if not self.state and not self.rest and self.open:
                self.ready.wait(wait)
            out = ([self.state] if self.state else []) + list(self.rest)
            self.state = None
            self.rest.clear()
        return out

    def close(self) -> None:
        with self.ready:
            self.open = False
            self.ready.notify()


class Desk:
    """`order` gets what a phone asks for and `angles` its turning, both on a thread of their own."""

    def __init__(self, name: str, order, angles, keys: Keys | None = None, greet=None):
        self.name, self.order, self.angles, self.keys = name, order, angles, keys or Keys()
        self.greet = greet or (lambda: [])         # messages for a phone that just arrived
        self.lock = threading.Lock()
        self.feeds: list[Feed] = []
        self.server: http.server.ThreadingHTTPServer | None = None
        self.address = ""
        self.new_code()

    # ---- pairing -------------------------------------------------------------------------
    def new_code(self) -> None:
        with self.lock:
            self.key, self.until = secrets.token_urlsafe(16), time.monotonic() + LIFE
            self.guest: dict | None = None         # the phone that used the code: id, name, number, token

    def left(self) -> int:
        return max(0, int(self.until - time.monotonic()))

    def hello(self, key: str, phone: str, name: str) -> dict | None:
        """None when the code is wrong, too old, or already used by another phone."""
        with self.lock:
            g = self.guest
            if not secrets.compare_digest(key.encode(), self.key.encode()):
                return None
            if g is None:
                if self.left() <= 0:
                    return None
                g = self.guest = {"phone": phone, "name": name, "number": f"{secrets.randbelow(10000):04d}", "token": "", "at": 0.0}
            elif g["phone"] != phone:
                return None
            g["at"] = time.monotonic()
            if g["token"]:
                return {"token": g["token"], "laptop": self.name}
            return {"number": g["number"], "laptop": self.name}

    def waiting(self) -> dict | None:
        """The phone whose number is to be compared, while it is still there."""
        g = self.guest
        return g if g and not g["token"] and time.monotonic() - g["at"] < 10 else None

    def allow(self) -> bool:
        """Y was pressed: the numbers match."""
        with self.lock:
            g = self.guest
            if not g or g["token"] or time.monotonic() - g["at"] > 10:
                return False
            g["token"] = self.keys.add(g["phone"], g["name"])
            return True

    def code(self, by: str, places: list[str]) -> str:
        return "cartographer://link?" + urlencode({"by": by, "name": self.name, "at": ",".join(places), "port": PORT,
                                                   "key": self.key, "pin": self.keys.pin()}, safe=",")

    # ---- talking -------------------------------------------------------------------------
    @property
    def linked(self) -> int:
        return len(self.feeds)

    def tell(self, kind: str, **what) -> None:
        message = {"k": kind, "t": time.time(), **what}
        for f in list(self.feeds):
            f.put(message)

    def listen(self, address: str, port: int = PORT) -> None:
        """Only on the link's own address, so nobody on the house Wi-Fi can knock."""
        self.close()

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

            def handle_error(self, *_):            # phones hang up all the time
                pass

        self.server = Server((address, port), _handler(self))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.keys.cert, self.keys.key)
        # the handshake waits for the first read, so a slow phone does not hold up the others
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.address, self.port = address, self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        for f in list(self.feeds):
            f.close()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server, self.address = None, ""


def _handler(desk: Desk):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *_):
            pass

        def reply(self, data, code: int = 200) -> None:
            body = json.dumps(data).encode()
            self.send_response(code)
            for k, v in (("Content-Type", "application/json"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def known(self) -> str | None:
            who = desk.keys.knows(self.headers.get("Authorization", "").removeprefix("Bearer "))
            if who is None:
                self.close_connection = True
                self.reply({}, 401)
            return who

        def do_GET(self) -> None:
            if self.known() is None:
                return
            if self.path == "/time":
                self.reply({"t": time.time()})
            elif self.path == "/live":
                self.live()
            else:
                self.reply({}, 404)

        def live(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            feed = Feed()
            for m in desk.greet():
                feed.put({"t": time.time(), **m})
            desk.feeds.append(feed)
            try:
                while feed.open:
                    # a camera can be quiet for a long time, so say something every second or the phone thinks the link is gone
                    for m in feed.take(1) or [{"k": "beat", "t": time.time()}]:
                        self.wfile.write(b"data: " + json.dumps(m).encode() + b"\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                desk.feeds.remove(feed)

        def do_POST(self) -> None:
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 262144:
                    raise ValueError
                if self.path != "/hello" and self.known() is None:
                    return
                data = json.loads(self.rfile.read(size))
                if self.path == "/hello":
                    answer = desk.hello(str(data["key"]), str(data["phone"])[:64], str(data["name"])[:40])
                    if answer is None:
                        time.sleep(0.5)            # no fast guessing
                    self.reply(answer or {}, 200 if answer else 403)
                    return
                if self.path == "/motion":
                    now = time.time()
                    desk.angles([(float(t), float(a)) for t, a in data[:400] if abs(now - float(t)) < 60])
                elif self.path == "/do" and data["do"] in ORDERS:
                    desk.order(data)
                else:
                    self.reply({}, 404)
                    return
                self.reply({})
            except (ValueError, TypeError, KeyError, AttributeError):
                self.close_connection = True
                self.reply({}, 400)

    return Handler


# ---- the code on the screen -----------------------------------------------------------------
def squares(text: str) -> list[str] | None:
    """The QR code, two rows of squares to a line of text, filled where the code is dark. None without qrencode."""
    if not shutil.which("qrencode"):
        return None
    # through stdin: the code is a key, and arguments show up in the process list
    r = subprocess.run(["qrencode", "-t", "UTF8i", "-m", "0", "-l", "L"], input=text, capture_output=True, text=True, timeout=10)
    return r.stdout.splitlines() if r.returncode == 0 else None
