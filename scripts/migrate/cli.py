"""Offline Caddyfile migration. Only convert may invoke Kubio's local checker."""

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tomllib
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from .core import analyze
from .counting import CHOICE, compare, render_preview, selection
from .parser import MAX_BYTES
from .report import input_error, render_text

INTERRUPTS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes unrecognised arguments verbatim, possibly credentials.
        self.print_usage(sys.stderr)
        self.exit(64, "kubio-migrate: invalid arguments. See --help.\n")


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error("option repeated")
        setattr(namespace, self.dest, values)


def arguments(argv):
    parser = Arguments(prog="kubio-migrate", allow_abbrev=False, description=__doc__)
    parser.add_argument(
        "--version", action="version", version="%(prog)s M29 (kubio.migrate.v1)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("inspect", "analyse a local Caddyfile without writing files"),
        ("compare", "preview consecutive and Caddy 2.11.9 active probe counts offline"),
        ("convert", "validate with kubio check and publish a new TOML file"),
    ):
        p = commands.add_parser(name, help=help_text, allow_abbrev=False)
        p.add_argument("caddyfile", type=Path)
        p.add_argument("--format", choices=("text", "json"), default="text")
        p.add_argument(
            "--http-listen", metavar="IP:PORT", help="additional HTTP listener"
        )
        p.add_argument("--root", type=Path, help="local static directory")
        p.add_argument(
            "--cert", type=Path, help="local manual certificate (with --key)"
        )
        p.add_argument("--key", type=Path, help="local private key (with --cert)")
        if name == "compare":
            p.add_argument(
                "--pool",
                action=Once,
                help="select one active probe pool from inspect, e.g. pool_1",
            )
            p.add_argument(
                "--initial",
                action=Once,
                choices=("up", "down"),
                required=True,
                help="initial state of one target with zero progress",
            )
            p.add_argument(
                "--sequence",
                action=Once,
                required=True,
                help="1..1024 completed active probes, S=success F=failure",
            )
        else:
            p.add_argument(
                "--probe-counting",
                action=Once,
                choices=(CHOICE,),
                help="opt into Caddy 2.11.9 active probe counts only for thresholds above 1, without overlapping checks",
            )
            p.add_argument(
                "--auth-input",
                action=Once,
                choices=("session",),
                help="confirm forward_auth only depends on Cookie, Authorization, Host, query and server-generated X-Forwarded fields; no arbitrary request headers",
            )
        if name == "convert":
            p.add_argument("--kubio", default="kubio", help="trusted Kubio executable")
            p.add_argument("--out", type=Path, required=True, help="new TOML file")
            p.add_argument("--report", type=Path, help="new JSON report file")
    args = parser.parse_args(argv)
    if args.command == "compare" and not re.fullmatch("[SF]{1,1024}", args.sequence):
        parser.error("invalid sequence")
    return args


@contextmanager
def directory(path):
    # Walk components independently, including any ".." after a possible link.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    path = path.absolute()
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def regular(path):
    with directory(path.parent) as parent:
        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode):
            raise OSError("expected regular file")
        return current


def read_source(path):
    before = regular(path)
    with directory(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as source:
            if not os.path.samestat(before, os.fstat(source.fileno())):
                raise OSError("changed input")
            return source.read(MAX_BYTES + 1)


def analyse_file(path, mappings, probe_counting, auth_input=None):
    raw = read_source(path)
    if len(raw) > MAX_BYTES:
        report = input_error(path, "input_too_large", 1, 1)
        selection(report, mappings, probe_counting, auth_input)
        return report, None
    try:
        source = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        prefix = raw[: error.start].decode("utf-8")
        line = 1 + prefix.count("\n")
        col = 1 + len(prefix.rsplit("\n", 1)[-1])
        report = input_error(path, "invalid_utf8", line, col)
        selection(report, mappings, probe_counting, auth_input)
        return report, None
    return analyze(
        source, path, mappings, probe_counting=probe_counting, auth_input=auth_input
    )


@dataclass(frozen=True)
class Destination:
    path: Path
    parent: int

    def verify(self):
        with directory(self.path.parent) as current:
            if not os.path.samestat(os.fstat(current), os.fstat(self.parent)):
                raise OSError("changed destination directory")
        try:
            os.stat(self.path.name, dir_fd=self.parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise FileExistsError

    @property
    def identity(self):
        info = os.fstat(self.parent)
        return info.st_dev, info.st_ino, self.path.name


def destination(stack, path):
    parent = stack.enter_context(directory(path.parent))
    dest = Destination(path, parent)
    dest.verify()
    return dest


class UnsafeReport(Exception):
    pass


def local_files(toml, target, report, mappings, source):
    # The server resolves relative paths against the configuration directory.
    base = target.path.parent
    config = tomllib.loads(toml)
    roots = set()
    refs = set()
    if "root" in mappings:
        roots.add(Path(mappings["root"]))
    for key in ("cert", "key"):
        if key in mappings:
            refs.add(Path(mappings[key]))
    for site in config["site"]:
        if isinstance(site.get("tls"), dict):
            refs.update(base / site["tls"][k] for k in ("cert", "key"))
        for route in site.get("route", []):
            if "files" in route:
                roots.add(base / route["files"]["root"])
    if report:
        output = report.path.resolve()
        if any(output == ref.resolve() for ref in refs) or any(
            output.is_relative_to(root.resolve()) for root in roots
        ):
            raise UnsafeReport
    for path in refs:
        regular(path)
    for root in roots:
        with directory(root):
            if any(
                file.resolve().is_relative_to(root.resolve())
                for file in (source, target.path.parent, *refs)
            ):
                raise OSError("destination within served directory")


@contextmanager
def defer_interrupts():
    saved = signal.pthread_sigmask(signal.SIG_BLOCK, INTERRUPTS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, saved)


@dataclass(frozen=True)
class Staged:
    dest: Destination
    name: str
    fd: int
    data: bytes = field(repr=False)

    def same_file(self, name):
        current = os.stat(name, dir_fd=self.dest.parent, follow_symlinks=False)
        return os.path.samestat(current, os.fstat(self.fd))

    def remove(self, name):
        with suppress(FileNotFoundError):
            if self.same_file(name):
                os.unlink(name, dir_fd=self.dest.parent)

    def publish(self):
        self.dest.verify()
        info = os.fstat(self.fd)
        if (
            not self.same_file(self.name)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or os.pread(self.fd, len(self.data) + 1, 0) != self.data
        ):
            raise OSError("staging file changed")
        # Linux linkat via /proc publishes the open inode, never replacing a name.
        os.link(
            f"/proc/self/fd/{self.fd}",
            self.dest.path.name,
            dst_dir_fd=self.dest.parent,
            follow_symlinks=True,
        )


@contextmanager
def stage(dest, data):
    dest.verify()
    name = ".kubio-migrate-" + secrets.token_hex(16)
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    file = None
    try:
        with defer_interrupts():
            fd = os.open(name, flags, 0o600, dir_fd=dest.parent)
            file = Staged(dest, name, fd, data)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
        os.fsync(fd)
        yield file
    finally:
        if file:
            with defer_interrupts():
                try:
                    file.remove(name)
                finally:
                    os.close(fd)


def validated(args, candidate):
    executable = shutil.which(args.kubio)
    if not executable or os.path.samefile(executable, args.caddyfile):
        raise OSError("missing or invalid checker")
    # A directory descriptor pins the exact final base for relative paths.
    parent = candidate.dest.parent
    path = f"/proc/self/fd/{parent}/{candidate.name}"
    result = subprocess.run(
        [executable, "check", "-c", path],
        pass_fds=(parent,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    if result.returncode == 1:
        return False
    if result.returncode or result.stdout != f"{path} OK\n".encode():
        raise OSError("checker failed")
    return True


def emit(report, fmt, render=render_text):
    encoded = (
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode()
    output = encoded if fmt == "json" else (render(report).rstrip() + "\n").encode()
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    return encoded


def convert(args, report, toml, mappings):
    with ExitStack() as stack:
        target = destination(stack, args.out)
        log = destination(stack, args.report) if args.report else None
        if log and log.identity == target.identity:
            raise FileExistsError
        candidate = None
        if toml is not None:
            try:
                local_files(toml, target, log, mappings, args.caddyfile)
            except OSError:
                report.update(
                    status="invalid",
                    validation="failed",
                    validation_error="local_reference",
                )
            else:
                draft = stack.enter_context(stage(target, toml.encode()))
                if validated(args, draft):
                    candidate = draft
                    report["validation"] = "passed"
                else:
                    report.update(
                        status="invalid",
                        validation="failed",
                        validation_error="check_rejected",
                    )
        if report["validation"] == "failed":
            report["selection"]["mode"] = "blocked"
            print(
                "kubio-migrate: verify local files and Kubio settings, then retry.",
                file=sys.stderr,
            )
        encoded = emit(report, args.format)
        record = stack.enter_context(stage(log, encoded)) if log else None
        with defer_interrupts():
            if record:
                record.publish()
            if candidate:
                try:
                    candidate.publish()
                except BaseException:
                    if record:
                        record.remove(record.dest.path.name)
                    raise
    return 0 if candidate else 2


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    args = arguments(argv)
    mappings = {
        key: str(value.absolute()) if isinstance(value, Path) else value
        for key in ("http_listen", "root", "cert", "key")
        if (value := getattr(args, key)) is not None
    }
    try:
        with ExitStack() as stack:
            for sig in INTERRUPTS:
                stack.callback(signal.signal, sig, signal.signal(sig, interrupt))
            report, toml = analyse_file(
                args.caddyfile.absolute(),
                mappings,
                getattr(args, "probe_counting", None),
                getattr(args, "auth_input", None),
            )
            if args.command == "compare":
                result = compare(report, args.pool, args.initial, args.sequence)
                emit(result, args.format, render_preview)
                return 0 if result["status"] == "compared" else 2
            report["validation"] = "not_run"
            if (report["status"] == "ready") != (toml is not None):
                raise ValueError("inconsistent conversion")
            if args.command == "inspect":
                emit(report, args.format)
                return 0 if toml is not None else 2
            return convert(args, report, toml, mappings)
    except FileExistsError:
        message = (
            "output or report already exists or paths collide. Choose new file names."
        )
    except UnsafeReport:
        message = "choose a report outside served directories and local references."
    except KeyboardInterrupt:
        message = "interrupted."
    except (OSError, subprocess.SubprocessError):
        message = (
            "check file permissions, non-symlink paths and the --kubio executable."
        )
    except Exception:  # noqa: BLE001 - final boundary for untrusted input
        # No parser, checker or OS exception may echo a credential from the input.
        message = "internal migration error. Check the installation."
    print("kubio-migrate: " + message, file=sys.stderr)
    return 1
