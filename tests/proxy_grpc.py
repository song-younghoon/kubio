"""Real gRPC over verified TLS to Kubio and h2c or verified TLS upstream."""
from concurrent import futures
from pathlib import Path
import tempfile
import threading

import grpc

from proxy import HERE, run
from tls import openssl, ports


def echo(requests, context):
    context.send_initial_metadata((("origin", "loopback"),))
    for item in requests:
        yield b"echo:" + item
    context.set_trailing_metadata((("stream-result", "complete"),))


def exercise(base):
    openssl(base)
    ca = (base / "ca.pem").read_bytes()
    leaf = (base / "leaf.pem").read_bytes()
    key = (base / "leaf.key").read_bytes()
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    handler = grpc.stream_stream_rpc_method_handler(echo)
    server.add_generic_rpc_handlers((
        grpc.method_handlers_generic_handler("kubio.Local", {"Echo": handler}),
    ))
    clear = server.add_insecure_port(f"{HERE}:0")
    secure = server.add_secure_port(f"{HERE}:0", grpc.ssl_server_credentials(((key, leaf),)))
    server.start()
    try:
        for scheme, upstream, trust, ok in [
            ("h2c", f"{HERE}:{clear}", False, True),
            ("https", f"{HERE}:{secure}", True, True),
            ("https", f"{HERE}:{secure}", False, False),
            ("https", f"localhost:{secure}", True, False),  # SAN mismatch
        ]:
            http, https = ports(2)
            cfg = base / "grpc.toml"
            ca_line = 'ca_file = "ca.pem"' if trust else ""
            cfg.write_text(f'''[server]
http_listen = "{HERE}:{http}"
https_listen = "{HERE}:{https}"
[upstream.grpc]
targets = ["{scheme}://{upstream}"]
{ca_line}
[[site]]
host = "manual.test"
tls = {{ cert = "leaf.pem", key = "leaf.key" }}
[[site.route]]
upstream = "grpc"
''')
            # Use a loopback address and the actual DNS SAN for SNI + verification.
            options = (("grpc.ssl_target_name_override", "manual.test"),
                       ("grpc.enable_http_proxy", 0), ("grpc.enable_retries", 0))
            with run(cfg, http), grpc.secure_channel(
                    f"{HERE}:{https}", grpc.ssl_channel_credentials(ca), options) as channel:
                grpc.channel_ready_future(channel).result(timeout=5)
                seen = threading.Event()

                def messages():
                    yield b"one"
                    # Force bidirectional streaming. Whole-body buffering would time out.
                    if seen.wait(4):
                        yield b"two"

                stream = channel.stream_stream("/kubio.Local/Echo")(messages(), timeout=3)
                try:
                    if ok:
                        assert next(stream) == b"echo:one"
                        seen.set()
                        assert list(stream) == [b"echo:two"]
                        assert stream.code() == grpc.StatusCode.OK
                        assert dict(stream.initial_metadata())["origin"] == "loopback"
                        assert dict(stream.trailing_metadata())["stream-result"] == "complete"
                    else:
                        try:
                            next(stream)
                            raise AssertionError("upstream TLS verification was bypassed")
                        except grpc.RpcError as e:
                            assert e.code() == grpc.StatusCode.UNAVAILABLE, e
                            assert "502" in e.details(), e
                finally:
                    seen.set()
    finally:
        server.stop(0).wait(3)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kubio-grpc-") as folder:
        exercise(Path(folder))
    print("M4 gRPC streams, initial metadata and trailers, h2c + verified h2 upstream,"
          " unknown CA and mismatched SAN rejected")
