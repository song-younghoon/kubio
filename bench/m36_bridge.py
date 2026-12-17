"""Diagnostic only. Locate the increase by revision without changing the primary cohort."""

import argparse
import json
import signal
import tempfile
import threading
from pathlib import Path

from experiment import checkpoint, digest
from m36_diag import BINDIR, WORK, Origin, plan, template, trial

REVISIONS = {
    "M31": "9fb03b34b50f37a59fa9df6ae655dc1e4da36c2c",
    "M32": "8017e6ad83f390942edabdb153e258e7c7683c9f",
    "M33": "b38f926938f913f8f9e8bdc06c64b85c6d3e1aa6",
}


def jobs():
    order = ["X", *REVISIONS, "K", "B"]
    rows = []
    for a in order + order[::-1]:
        rows.append(
            {
                "arm": a,
                "pools": 1,
                "routes": 1,
                "kind": "base",
                "block": 0,
                "input": template(1, 1, "base"),
            }
        )
    for kind in ["pool", "tls"]:
        for a in "KB":
            rows.append(
                {
                    "arm": a,
                    "pools": 64,
                    "routes": 64,
                    "kind": kind,
                    "block": 0,
                    "input": template(64, 64, kind),
                }
            )
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dest", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    root = args.dest
    seal = root.with_suffix(".plan.json")
    spec = plan(False)
    spec.update(
        jobs=jobs(),
        cap=13,
        estimate=10,
        metric="diagnostic only, mappings at rest",
        commits=REVISIONS,
    )
    spec["inputs"]["m36_bridge.py"] = digest(Path(__file__))
    spec["versions"].update({a: digest(WORK / a / BINDIR) for a in [*REVISIONS, "B"]})
    assert not root.exists()
    if args.dry_run:
        assert not seal.exists()
        checkpoint(seal, spec)
        print(len(spec["jobs"]), spec["estimate"], spec["cap"])
        return
    assert json.loads(seal.read_bytes()) == spec

    def stop(*_):
        raise TimeoutError("phase cap")

    signal.signal(signal.SIGALRM, stop)
    signal.alarm(spec["cap"])
    data = {"plan": digest(seal), "rows": []}
    try:
        with Origin() as origin:
            t = threading.Thread(target=origin.serve_forever, args=(0.01,), daemon=True)
            t.start()
            try:
                for job in spec["jobs"]:
                    with tempfile.TemporaryDirectory(dir=WORK) as folder:
                        row = trial(job, spec, origin, Path(folder))
                    data["rows"].append(row)
                    checkpoint(root, data)
            finally:
                origin.shutdown()
                t.join(timeout=1)
    except BaseException as error:
        data["error"] = type(error).__name__
        checkpoint(root, data)
        raise
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    main()
