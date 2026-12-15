"""Pinned Linux amd64 binaries and loopback-only proxy configurations for M8.

Run this file once after sourcing scripts/env.sh. No installation, daemon, or
package hooks. Fetches are explicit and never part of a measurement or resume.
"""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess as sp
import tempfile
import tomllib

from scope import PRODUCTS

ROOT = Path(__file__).resolve().parents[1]

# Distribution and extracted executable are checked separately. NGINX came
# from nginx.org's signed Ubuntu resolute InRelease, 10 Dec 2026, signer
# 8540A6F18833A80E9C1653A42FD21310B49F6B46, binary-amd64/Packages SHA256
# 836c6baa56892f9678ec86050c83e57164f5629cd6b33ac83b26e62acda7226f.
# Traefik's release asset digest matched traefik_v3.8.2_checksums.txt.
PINS = {
    'caddy': dict(version='2.11.9',
                  url='https://github.com/caddyserver/caddy/releases/download/v2.11.9/caddy_2.11.9_linux_amd64.tar.gz',
                  archive_sha256='5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb',
                  sha256='a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf'),
    'nginx': dict(version='1.30.9',
                  url='https://nginx.org/packages/ubuntu/pool/nginx/n/nginx/nginx_1.30.9-1~resolute_amd64.deb',
                  archive_sha256='4eb5d9bb3393d3ba1920a79a7784b1fe716a01542701c9fdf7053924e713a04d',
                  sha256='c72385aa18a4d69f1bd98d3a8d1678ac5cb6f62b30620b6cc4dd367d070911f7'),
    'traefik': dict(version='3.8.2',
                    url='https://github.com/traefik/traefik/releases/download/v3.8.2/traefik_v3.8.2_linux_amd64.tar.gz',
                    archive_sha256='f2e544f0d445b084085cedde63385810ad28713edecbc6f37969bceb7f407b34',
                    sha256='aab2e9145e7693e6d097d2bd4ef4e3606292e7c569b2774e7a62f812ed53a5c8')
}


def binary(name):
    if name not in PRODUCTS:
        raise ValueError(f'unknown server {name}')
    if path := os.environ.get(name.upper()):
        return Path(path).resolve()
    path = Path(os.environ['KUBIO_WORK']) / name
    if name == 'caddy' and not path.exists() and shutil.which(name):
        return Path(shutil.which(name)).resolve()
    return path.resolve()


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def fetch(name):
    """Only create a new executable inside a private disk work directory."""
    pin = PINS[name]
    dst = Path(os.environ['KUBIO_WORK']) / name
    if dst.exists():
        if digest(dst) != pin['sha256']:
            raise ValueError(f'wrong binary at {dst}, choose a clean KUBIO_WORK')
        return
    with tempfile.TemporaryDirectory(dir=dst.parent) as folder:
        archive = Path(folder) / 'archive'
        sp.run(['curl', '-fsSL', '--proto', '=https', '--max-time', '120',
                '-o', archive, pin['url']], check=True)
        if digest(archive) != pin['archive_sha256']:
            raise ValueError(f'invalid {name} archive')
        if name == 'nginx':
            sp.run(['dpkg-deb', '-x', archive, folder], check=True)
            src = Path(folder) / 'usr/sbin/nginx'
        else:
            sp.run(['tar', '-xzf', archive, '-C', folder, name], check=True)
            src = Path(folder) / name
        if digest(src) != pin['sha256']:
            raise ValueError(f'invalid extracted {name}')
        os.link(src, dst)


def version(name, path=None):
    """Validate a binary before execution. Retain build flags and TLS provenance."""
    if name not in PRODUCTS:
        raise ValueError(f'unknown server {name}')
    path = binary(name) if path is None else Path(path)

    def capture(*args):
        return sp.check_output(args, stderr=sp.STDOUT, text=True, timeout=4).strip()

    sha = digest(path)
    if name == 'kubio':
        crate = tomllib.loads((ROOT / 'Cargo.toml').read_text())
        packages = tomllib.loads((ROOT / 'Cargo.lock').read_text())['package']
        tls = {p['name']: p['version'] for p in packages
               if p['name'] in ('rustls', 'ring', 'aws-lc-rs', 'aws-lc-sys')}
        pin = dict(version=crate['package']['version'], url='local Cargo.lock', sha256=sha)
        output = capture(path, '--version')
        build = ['cargo build --release --locked', capture('rustc', '--version'),
                 crate['profile']['release'], crate['features']['default']]
    else:
        pin = PINS[name]
        if sha != pin['sha256']:
            raise ValueError(f'{name} expected SHA256 {pin["sha256"]}, got {sha}')
        if name == 'nginx':
            lines = capture(path, '-V').splitlines()
            output, build = lines[0], lines[1:]
            tls = next(s for s in build if 'OpenSSL' in s)
        else:
            output = capture(path, 'version')
            lines = capture('go', 'version', '-m', path).splitlines()
            tls = 'crypto/tls ' + lines[0].split()[-1]
            build = [s.split('\t')[-1] for s in lines if s.startswith('\tbuild\t')]
    if pin['version'] not in output:
        raise ValueError(f'unexpected {name} version {output}')
    return dict(pin, bytes=path.stat().st_size, output=output, tls=tls, build=build)


def kubio(folder, http, https, origin, cert, key):
    # TLS sites in Kubio redirect all but explicitly named HTTP test paths.
    cfg = folder / 'kubio.toml'
    cfg.write_text(f"""[server]
http_listen = "{http}"
https_listen = "{https}"

[upstream.api]
targets = ["http://{origin}"]
max_idle = 32
connect_timeout_ms = 3000
header_timeout_ms = 30000
idle_timeout_ms = 30000
retries = 0

[[site]]
host = "manual.test"
tls = {{ cert = "{cert}", key = "{key}" }}
http_exceptions = ["/api", "/api/", "/api/echo", "/api/big", "/api/users", "/api/small", "/apix", "/missing", "/healthz"]

[[site.route]]
path_prefix = "/api"
upstream = "api"
""")
    return ['run', '-c', str(cfg)]


def caddy(folder, http, https, origin, cert, key):
    cfg = folder / 'Caddyfile'
    cfg.write_text(f"""{{
    admin off
    auto_https off
    persist_config off
    servers {{
        protocols h1 h2
    }}
}}
(api) {{
    bind 127.0.0.1
    route {{
        @api path /api /api/*
        reverse_proxy @api {origin} {{
            header_up Host {{upstream_hostport}}
            transport http {{
                versions 1.1
                compression off
                dial_timeout 3s
                response_header_timeout 30s
                keepalive 30s
                keepalive_idle_conns_per_host 32
            }}
        }}
        respond 404
    }}
}}
http://manual.test:{http.split(':')[1]} {{
    import api
}}
https://manual.test:{https.split(':')[1]} {{
    tls "{cert}" "{key}"
    import api
}}
""")
    return ['run', '--config', str(cfg)]


def nginx(folder, http, https, origin, cert, key):
    # Two private caches of 16 connections each. The FD budget also has to
    # cover upstream sockets. Keep the request cap above the short-run count.
    cfg = folder / 'nginx.conf'
    cfg.write_text(f"""daemon off;
master_process on;
worker_processes 2;
pid nginx.pid;
lock_file nginx.lock;
error_log stderr error;
events {{ worker_connections 2048; }}
http {{
    access_log off;
    gzip off;
    client_body_temp_path body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
    keepalive_timeout 30s;
    keepalive_requests 1000000;
    upstream api {{
        server {origin};
        keepalive 16;
        keepalive_timeout 30s;
        keepalive_requests 1000000;
    }}
    server {{
        listen {http};
        listen {https} ssl;
        server_name manual.test;
        http2 on;
        ssl_certificate "{cert}";
        ssl_certificate_key "{key}";
        if ($host != manual.test) {{ return 404; }}
        proxy_http_version 1.1;
        proxy_set_header Host {origin};
        proxy_set_header Connection "";
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_next_upstream off;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_connect_timeout 3s;
        proxy_read_timeout 30s;
        proxy_send_timeout 30s;
        location = /api {{ proxy_pass http://api; }}
        location /api/ {{ proxy_pass http://api; }}
        location / {{ return 404; }}
    }}
}}
""")
    return ['-e', 'stderr', '-p', str(folder) + '/', '-c', str(cfg)]


def traefik(folder, http, https, origin, cert, key):
    cfg = folder / 'traefik.toml'
    dynamic = folder / 'dynamic.toml'
    cfg.write_text(f"""[global]
checkNewVersion = false
sendAnonymousUsage = false
[log]
level = "ERROR"
[entryPoints.web]
address = "{http}"
[entryPoints.websecure]
address = "{https}"
[providers.file]
filename = "{dynamic}"
watch = false
""")
    rule = 'Host(`manual.test`) && (Path(`/api`) || PathPrefix(`/api/`))'
    dynamic.write_text(f"""[http.routers.plain]
entryPoints = ["web"]
rule = "{rule}"
service = "api"
[http.routers.secure]
entryPoints = ["websecure"]
rule = "{rule}"
service = "api"
[http.routers.secure.tls]

[http.services.api.loadBalancer]
passHostHeader = false
serversTransport = "origin"
[[http.services.api.loadBalancer.servers]]
url = "http://{origin}"
[http.services.api.loadBalancer.responseForwarding]
flushInterval = "100ms"

[http.serversTransports.origin]
disableHTTP2 = true
maxIdleConnsPerHost = 32
[http.serversTransports.origin.forwardingTimeouts]
dialTimeout = "3s"
responseHeaderTimeout = "30s"
idleConnTimeout = "30s"

[[tls.certificates]]
certFile = "{cert}"
keyFile = "{key}"
[tls.stores.default.defaultCertificate]
certFile = "{cert}"
keyFile = "{key}"
""")
    return ['--configFile=' + str(cfg)]


ADAPTERS = dict(kubio=kubio, caddy=caddy, nginx=nginx, traefik=traefik)


def configure(name, folder, http_port, tls_port, origin, certs):
    exe = binary(name)
    host, sep, port = origin.partition(':')
    if (host != '127.0.0.1' or not sep or not port.isascii() or not port.isdecimal()
            or not all(type(p) is int and 1024 <= p <= 65535
                       for p in (http_port, tls_port, int(port)))
            or len({http_port, tls_port, int(port)}) != 3):
        raise ValueError('expected three distinct unprivileged loopback ports')
    args = ADAPTERS[name](folder.resolve(), f'127.0.0.1:{http_port}', f'127.0.0.1:{tls_port}',
                          origin, certs.resolve() / 'leaf.pem', certs.resolve() / 'leaf.key')
    return [str(exe), *args]


if __name__ == '__main__':
    for product in PINS:
        if not binary(product).is_file() and not os.environ.get(product.upper()):
            fetch(product)
        metadata = version(product)
        print(product, metadata['version'], metadata['sha256'])
