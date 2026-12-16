"""Build disposable input files for the offline migration walkthrough."""

import argparse
import os
import secrets
import shutil
import subprocess
from pathlib import Path


def generate(directory, tls_port, origin_port):
    template = Path(__file__).with_name("Caddyfile.in").read_text()
    template = template.replace("@TLS@", str(tls_port)).replace(
        "@ORIGIN@", str(origin_port)
    )
    directory.mkdir(mode=0o700)
    try:

        def command(*args, data=None):
            run = subprocess.run(
                args,
                check=False,
                cwd=directory,
                input=data,
                capture_output=True,
                timeout=10,
                env=os.environ
                | {
                    "HOME": str(directory.resolve()),
                    "XDG_CONFIG_HOME": str(directory.resolve()),
                    "XDG_DATA_HOME": str(directory.resolve()),
                },
            )
            if run.returncode:
                raise ValueError("tool error")
            return run.stdout.strip()

        command(
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-subj",
            "/CN=manual.test",
            "-addext",
            "subjectAltName=DNS:manual.test",
            "-addext",
            "basicConstraints=critical,CA:FALSE",
            "-addext",
            "keyUsage=critical,digitalSignature",
            "-addext",
            "extendedKeyUsage=serverAuth",
            "-days",
            "1",
            "-keyout",
            "leaf.key",
            "-out",
            "leaf.pem",
        )
        for index in (1, 2):
            user = secrets.token_hex(12)
            digest = command(
                "caddy",
                "hash-password",
                "--algorithm",
                "bcrypt",
                data=secrets.token_hex(24).encode(),
            ).decode("ascii")
            template = template.replace(f"@USER{index}@", user).replace(
                f"@HASH{index}@", digest
            )
        (directory / "Caddyfile").write_text(template)
        (directory / "Caddyfile.blocked").write_text(
            template.replace("        request_header -Authorization\n", "")
        )
    except BaseException:
        shutil.rmtree(directory)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new private directory")
    parser.add_argument("--tls-port", type=int, default=18443)
    parser.add_argument("--origin-port", type=int, default=19101)
    args = parser.parse_args()
    if not (
        1024 <= args.tls_port <= 65535
        and 1024 <= args.origin_port <= 65535
        and args.tls_port != args.origin_port
    ):
        parser.error("choose distinct ports in 1024..65535")
    os.umask(0o077)
    try:
        generate(args.directory, args.tls_port, args.origin_port)
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.exit(
            1, "Use a new directory and check the local openssl and caddy tools.\n"
        )
