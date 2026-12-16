"""Build a deterministic, executable Python zipapp without third-party packages."""

import argparse
import io
import os
from pathlib import Path
from zipfile import ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
FILES = (
    "__init__.py",
    "actions.py",
    "auth.py",
    "branches.py",
    "cli.py",
    "counting.py",
    "compare.schema.json",
    "core.py",
    "parser.py",
    "report.py",
    "routes.py",
    "rules.json",
    "schema.json",
    "session.py",
)


def build(destination):
    entry = (HERE / "kubio-migrate").read_bytes()
    archive = io.BytesIO()
    archive.write(entry.splitlines(keepends=True)[0])
    with ZipFile(archive, "w") as app:
        app.writestr(ZipInfo("__main__.py"), entry)
        for name in FILES:
            path = HERE / "migrate" / name
            if path.is_symlink():
                raise ValueError("unexpected symlink in source package")
            app.writestr(ZipInfo(str(path.relative_to(HERE))), path.read_bytes())
    with destination.open("xb") as output:
        output.write(archive.getvalue())
        output.flush()
        os.fchmod(output.fileno(), 0o755)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    build(parser.parse_args().out)
