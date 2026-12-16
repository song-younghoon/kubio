"""Loopback ACME authority. Keep the CA running across network faults.

TLS passes end to end, including the challenge. Only count known public events,
never retain the authorization URL, token, response or account material.
"""

import contextlib
import http.client
import json
import os
import select
import socket
import socketserver
import ssl
import subprocess
import threading

import tls

IP = "127.0.0.1"


def require(value, event):
    if not value:
        raise ValueError(event)


class Pipe(socketserver.BaseRequestHandler):
    def handle(self):
        gate = self.server
        incoming = self.request
        incoming.settimeout(3)
        try:
            if gate.alpn:
                # Observe the dedicated protocol on the wire. Do not terminate TLS.
                stream = incoming.makefile("rb", buffering=0)
                with stream:
                    buf = bytearray()
                    while len(buf) < 5:
                        part = stream.read(5 - len(buf))
                        if not part:
                            return
                        buf.extend(part)
                    n = int.from_bytes(buf[3:5], "big")
                    while len(buf) < 5 + n:
                        part = stream.read(5 + n - len(buf))
                        if not part:
                            return
                        buf.extend(part)
                with gate.lock:
                    if b"acme-tls/1" in buf:
                        gate.count += 1
                    else:
                        gate.other += 1
                gate.arrived.set()
                if not gate.go.wait(4):
                    return
            with socket.create_connection((IP, gate.target), timeout=3) as upstream:
                if gate.alpn:
                    upstream.sendall(buf)
                while not gate.closed.is_set():
                    ready, _, _ = select.select([incoming, upstream], [], [], 0.1)
                    for reader in ready:
                        data = reader.recv(65536)
                        if not data:
                            return
                        if gate.offline.is_set():
                            with gate.lock:
                                gate.drops += 1
                            return
                        (upstream if reader is incoming else incoming).sendall(data)
        except OSError:
            # The peer may stop during renewal or deliberately close an idle stream.
            return


class Gate(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, target, alpn=False):
        super().__init__((IP, 0), Pipe)
        self.port = self.server_address[1]
        self.target = target
        self.alpn = alpn
        self.count = self.other = self.drops = 0
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.arrived = threading.Event()
        self.offline = threading.Event()
        self.go = threading.Event()
        self.go.set()

    def hold(self):
        self.arrived.clear()
        self.go.clear()

    def __enter__(self):
        self.worker = threading.Thread(target=self.serve_forever, args=(0.05,))
        self.worker.start()
        return self

    def __exit__(self, *args):
        self.closed.set()
        self.go.set()
        self.shutdown()
        self.worker.join()
        self.server_close()


class Authority:
    def __init__(self, base, directory, api, validation, challenge):
        self.invalid = 0
        self.api = api
        self.validation = validation
        self.base = base
        self.state = base / ".kubio/tls" / f"pebble-{directory}"
        self.root = base / "issuance.pem"
        self.toml = f'''[server.acme]
directory = "https://{IP}:{directory}/dir"
ca_cert = "authority/ca.pem"
challenge = "{challenge}"
'''
        self.events = {"orders": 0, "valid": 0, "http": 0}
        self.lock = threading.Lock()

    def watch(self, source):
        for line in source:
            with self.lock:
                if b"set INVALID by completed challenge" in line:
                    self.invalid += 1
                for key, marker in (
                    ("orders", b"POST /order-plz "),
                    ("valid", b"set VALID by completed challenge"),
                    ("http", b"Attempting to validate w/ HTTP"),
                ):
                    if marker in line:
                        self.events[key] += 1

    def counts(self):
        with self.lock:
            return {
                **self.events,
                "alpn": self.validation.count if self.validation else 0,
            }

    def account(self):
        return (self.state / "account.json").read_bytes()

    def root_bytes(self, management):
        context = ssl.create_default_context(cafile=str(self.base / "authority/ca.pem"))
        conn = http.client.HTTPSConnection(IP, management, context=context, timeout=2)
        try:
            conn.request("GET", "/roots/0")
            response = conn.getresponse()
            require(response.status == 200, "issuing root")
            return response.read()
        finally:
            conn.close()


@contextlib.contextmanager
def child(directory, args, watch=None):
    env = {"PATH": os.environ["PATH"], "HOME": str(directory)}
    if watch:
        env.update(
            PEBBLE_VA_NOSLEEP="1", PEBBLE_WFE_NONCEREJECT="0", PEBBLE_AUTHZREUSE="0"
        )
    with subprocess.Popen(
        args,
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE if watch else subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    ) as process:
        if watch:
            reader = threading.Thread(target=watch, args=(process.stdout,))
            reader.start()
        try:
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if watch:
                reader.join()


@contextlib.contextmanager
def pebble(base, http, https, *, lifetime=22, challenge="http-01"):
    require(challenge in ("http-01", "tls-alpn-01"), "challenge type")
    home = base / "authority"
    home.mkdir(mode=0o700)
    tls.openssl(home)
    directory, management, dns, control = [
        p for p in tls.ports(6) if p not in (http, https)
    ][:4]
    with contextlib.ExitStack() as stack:
        validation = (
            stack.enter_context(Gate(https, alpn=True))
            if challenge == "tls-alpn-01"
            else None
        )
        api = stack.enter_context(Gate(directory)) if validation else None
        ca = Authority(base, api.port if api else directory, api, validation, challenge)
        settings = {
            "listenAddress": f"{IP}:{directory}",
            "managementListenAddress": f"{IP}:{management}",
            "certificate": "leaf.pem",
            "privateKey": "leaf.key",
            "httpPort": http,
            "tlsPort": validation.port if validation else https,
            "keyAlgorithm": "ecdsa",
            "profiles": {"default": {"description": "M32", "validityPeriod": lifetime}},
        }
        (home / "pebble.json").write_text(json.dumps({"pebble": settings}))
        stack.enter_context(
            child(
                home,
                [
                    os.environ["CHALLTESTSRV"],
                    "-dnsserver",
                    f"{IP}:{dns}",
                    "-management",
                    f"{IP}:{control}",
                    "-http01=",
                    "-https01=",
                    "-tlsalpn01=",
                    "-doh=",
                    "-defaultIPv6=",
                ],
            )
        )
        stack.enter_context(
            child(
                home,
                [
                    os.environ["PEBBLE"],
                    "-config",
                    "pebble.json",
                    "-dnsserver",
                    f"{IP}:{dns}",
                ],
                ca.watch,
            )
        )
        ca.management = management
        ca.root.write_bytes(tls.wait_for(lambda: ca.root_bytes(management)))
        require(
            ca.root.read_bytes() != (home / "ca.pem").read_bytes(),
            "independent issuing root",
        )
        yield ca
