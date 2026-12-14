"""Loopback TLS integration. --pebble needs Pebble + pebble-challtestsrv, --h2 needs h2."""
import argparse
import contextlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import time

SERVER = Path(os.environ.get("KUBIO", "target/debug/kubio")).resolve()
ADDR = "127.0.0.1"


def ports(count):
    with contextlib.ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(count)]
        for sock in sockets:
            sock.bind((ADDR, 0))
        return [sock.getsockname()[1] for sock in sockets]


def wait_for(fn, seconds=6):
    until = time.monotonic() + seconds
    while True:
        try:
            result = fn()
            if result:
                return result
        except (OSError, http.client.HTTPException):
            if time.monotonic() >= until:
                raise
        if time.monotonic() >= until:
            raise AssertionError(f"timed out waiting for {fn}")
        time.sleep(0.05)


def openssl(base):
    def run(*args):
        subprocess.run(["openssl", *args], cwd=base, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)

    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    run("req", "-x509", *key, "-keyout", "ca.key", "-out", "ca.pem", "-days", "1",
        "-subj", "/CN=Kubio Test CA", "-addext", "basicConstraints=critical,CA:true",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-new", *key, "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=manual.test")
    (base / "ext").write_text("subjectAltName=DNS:manual.test,DNS:*.manual.test,IP:127.0.0.1\n"
                              "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")
    run("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-days", "1", "-extfile", "ext", "-out", "leaf.pem")


@contextlib.contextmanager
def process(base, name, args, env=None):
    log = base / f"{name}.log"
    with log.open("ab") as output:
        child = subprocess.Popen(args, cwd=base, env=env, stdout=output, stderr=output)
        try:
            yield child
        except BaseException:
            print(log.read_text()[-2500:])
            raise
        finally:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise


def kubio(base):
    return process(base, "kubio", [SERVER, "run", "-c", "test.toml"])


def plain(port, name, path="/"):
    conn = http.client.HTTPConnection(ADDR, port, timeout=1)
    try:
        conn.request("GET", path, headers={"Host": name})
        response = conn.getresponse()
        return response.status, response.getheader("Location"), response.read()
    finally:
        conn.close()


def tls(port, name, ca, alpn="http/1.1"):
    ctx = ssl.create_default_context(cafile=str(ca))
    ctx.set_alpn_protocols([alpn])
    sock = ctx.wrap_socket(socket.create_connection((ADDR, port), timeout=2), server_hostname=name)
    assert sock.selected_alpn_protocol() == alpn
    return sock


def fetch(port, name, ca, body):
    with tls(port, name, ca) as sock:
        sock.sendall(f"GET / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 200 and response.read() == body
        return sock.getpeercert()["serialNumber"]


def h2_stream(sock):
    import h2.connection
    import h2.events

    conn = h2.connection.H2Connection()
    conn.initiate_connection()
    sock.sendall(conn.data_to_send())

    def request(stream, body):
        conn.send_headers(stream, [(":method", "GET"), (":scheme", "https"),
                                   (":authority", "localhost"), (":path", "/")], end_stream=True)
        sock.sendall(conn.data_to_send())
        received = bytearray()
        status = None
        while True:
            data = sock.recv(8192)
            assert data
            for event in conn.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    status = dict(event.headers)[b":status"]
                if isinstance(event, h2.events.DataReceived):
                    received.extend(event.data)
                if isinstance(event, h2.events.StreamEnded):
                    assert event.stream_id == stream and status == b"200" and received == body
                    return
            sock.sendall(conn.data_to_send())

    return request


def local(base, test_h2):
    openssl(base)
    http_port, https = ports(2)
    cfg = base / "test.toml"
    cfg.write_text(f'''[server]
http_listen = "{ADDR}:{http_port}"
https_listen = "{ADDR}:{https}"
[[site]]
host = "localhost"
http_exceptions = ["/health"]
[[site.route]]
respond = {{ status = 200, body = "first" }}
[[site]]
host = "app.example.com"
[[site.route]]
respond = {{ status = 200, body = "reserved" }}
[[site]]
host = "*.manual.test"
tls = {{ cert = "leaf.pem", key = "leaf.key" }}
[[site.route]]
respond = {{ status = 200, body = "manual" }}
''')
    check = [SERVER, "check", "-c", "test.toml"]
    subprocess.run(check, check=True, cwd=base, timeout=4)
    assert not (base / ".kubio").exists()
    ca = base / ".kubio/tls/root.pem"
    with kubio(base):
        redirect = wait_for(lambda: plain(http_port, "localhost", "/x?a=b"))
        assert redirect[0] == 308 and redirect[1] == f"https://localhost:{https}/x?a=b", redirect
        assert plain(http_port, "localhost", "/health")[2] == b"first"
        serial = fetch(https, "localhost", ca, b"first")
        assert serial != fetch(https, "app.example.com", ca, b"reserved")
        fetch(https, "one.manual.test", base / "ca.pem", b"manual")
        with tls(https, "localhost", ca) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: app.example.com\r\nConnection: close\r\n\r\n")
            response = http.client.HTTPResponse(sock)
            response.begin()
            assert response.status == 421 and not response.read()
        assert not (ca.parent / "letsencrypt").exists()
        with tls(https, "localhost", ca, "h2") as sock:
            if test_h2:
                request = h2_stream(sock)
                request(1, b"first")
                cfg.write_text(cfg.read_text().replace("first", "second"))
                subprocess.run([SERVER, "reload", "-c", cfg], check=True, timeout=6)
                request(3, b"second")
        try:
            tls(https, "unknown.test", ca).close()
            raise AssertionError("unexpected fallback certificate")
        except ssl.SSLCertVerificationError:
            raise
        except ssl.SSLError:
            pass
    with kubio(base):
        wait_for(lambda: plain(http_port, "localhost"))
        assert serial == fetch(https, "localhost", ca, b"second" if test_h2 else b"first")
    original = cfg.read_text()
    for old, new in [("leaf.key", "ca.key"), ("*.manual.test", "wrong.test"),
                     ('tls = { cert = "leaf.pem", key = "leaf.key" }', 'tls = "dns-01"')]:
        cfg.write_text(original.replace(old, new))
        invalid = subprocess.run(check, cwd=base, capture_output=True, timeout=4)
        assert invalid.returncode and b"tls" in invalid.stderr, invalid.stderr
    print("TLS OK: verified local CA, reserved name, manual wildcard, SNI, ALPN, redirect, restart",
          "+ H2 reload" if test_h2 else "")


def test_pebble(base, challenge):
    openssl(base)
    http_port, https, directory, management, dns, control = ports(6)
    settings = {
        "listenAddress": f"{ADDR}:{directory}",
        "managementListenAddress": f"{ADDR}:{management}",
        "certificate": "leaf.pem",
        "privateKey": "leaf.key",
        "httpPort": http_port,
        "tlsPort": https,
        "keyAlgorithm": "ecdsa",
        "profiles": {"default": {"description": "short test", "validityPeriod": 22}},
    }
    (base / "pebble.json").write_text(json.dumps({"pebble": settings}))
    host = "order.test"
    cfg = base / "test.toml"
    cfg.write_text(f'''[server]
http_listen = "{ADDR}:{http_port}"
https_listen = "{ADDR}:{https}"
[server.acme]
directory = "https://{ADDR}:{directory}/dir"
ca_cert = "ca.pem"
challenge = "{challenge}"
[[site]]
host = "{host}"
[[site.route]]
respond = {{ status = 200, body = "issued" }}
''')
    dns_cmd = [os.environ.get("CHALLTESTSRV", "pebble-challtestsrv"),
               "-dnsserver", f"{ADDR}:{dns}", "-management", f"{ADDR}:{control}",
               "-http01=", "-https01=", "-tlsalpn01=", "-doh=", "-defaultIPv6="]
    pebble_cmd = [os.environ.get("PEBBLE", "pebble"), "-config", "pebble.json", "-dnsserver", f"{ADDR}:{dns}"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PEBBLE_")}
    env.update(PEBBLE_VA_NOSLEEP="1", PEBBLE_WFE_NONCEREJECT="0", PEBBLE_AUTHZREUSE="0")
    ca = base / "pebble.pem"
    account = base / ".kubio/tls" / f"pebble-{directory}" / "account.json"

    def get_ca():
        ctx = ssl.create_default_context(cafile=str(base / "ca.pem"))
        conn = http.client.HTTPSConnection(ADDR, management, context=ctx, timeout=1)
        try:
            conn.request("GET", "/roots/0")
            response = conn.getresponse()
            assert response.status == 200
            ca.write_bytes(response.read())
            return True
        finally:
            conn.close()

    def current():
        return fetch(https, host, ca, b"issued")

    with process(base, "dns", dns_cmd), process(base, "pebble", pebble_cmd, env) as pebble:
        wait_for(get_ca)
        with kubio(base):
            first = wait_for(current, 12)
            assert plain(http_port, host)[0] == 308
            assert account.stat().st_mode & 0o077 == 0
            old_account = account.read_bytes()
        with kubio(base):
            assert wait_for(current) == first
            for _ in range(3):
                subprocess.run([SERVER, "reload", "-c", cfg], check=True, timeout=6)
            second = wait_for(lambda: (value if (value := current()) != first else None), 20)
            assert account.read_bytes() == old_account
            events = (base / "pebble.log").read_text()
            assert events.count("POST /order-plz ") == 2
            assert events.count("set VALID by completed challenge") == 2
            assert ("Attempting to validate w/ HTTP" in events) == (challenge == "http-01")
            pebble.terminate()
            pebble.wait(timeout=5)
            wait_for(lambda: '"event":"acme_error"' in (base / "kubio.log").read_text(), 20)
            assert current() == second
            wait_for(lambda: '"retry_seconds":10' in (base / "kubio.log").read_text(), 6)
            assert current() == second
    print(f"ACME {challenge} OK: verified Pebble issue, restart, reload, renewal, failure and backoff")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--h2", action="store_true")
    parser.add_argument("--pebble", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        local(Path(tmp), args.h2)
    if args.pebble:
        for challenge in ("http-01", "tls-alpn-01"):
            with tempfile.TemporaryDirectory() as tmp:
                test_pebble(Path(tmp), challenge)
