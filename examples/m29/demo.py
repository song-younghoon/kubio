#!/usr/bin/env python3
"""Run the lifecycle or prepare a manual loopback-only lab."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
import m29_life as life


def interactive(root):
    lab = life.Lab(root, json.loads((root / "ports.json").read_bytes()), {})
    probes = {
        "v1": [1, 2, 3, 4],
        "v2": [7, 8, 9, 10],
        "rejected": [12, 13],
        "restore": [17, 18],
    }
    with lab.peers():
        print("Ready. Start Kubio in the other terminal.")
        while True:
            stage = input("v1 / v2 / rejected / restore / quit > ").strip()
            if stage == "quit":
                return
            if stage not in probes:
                continue
            with lab.connect() as sock:
                for i in probes[stage]:
                    lab.request(i, sock)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prepare", type=Path)
    p.add_argument("--peers", type=Path)
    p.add_argument("--cli", type=Path)
    p.add_argument("--kubio", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    if args.prepare:
        print(f"127.0.0.1:{life.prepare(args.prepare)['HTTP']}")
    elif args.peers:
        interactive(args.peers)
    elif not (args.cli and args.kubio):
        p.error("supply --cli and --kubio or use --prepare or --peers")
    elif args.output:
        life.exercise(args.output, args.cli, args.kubio, args.dry_run)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.json"
            life.exercise(path, args.cli, args.kubio, True)
            if not args.dry_run:
                life.exercise(path, args.cli, args.kubio, False)


if __name__ == "__main__":
    main()
