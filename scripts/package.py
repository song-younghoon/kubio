"""Export verified Kubio releases and private support files, without publishing."""

import argparse
import os
import shutil
import tempfile
from pathlib import Path

from release import artifact, checked_profile
from release_build import TARGET, binary, output, read, require, save, sha


def export(work, destination, pgo):
    require(not destination.exists(), "refuse to replace existing artifacts")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp) / "release"
        items = {}
        for label, arm in [("general", "A"), *([("pgo", "P")] if pgo else [])]:
            record = artifact(work, arm)
            support = root / "private" / label
            support.mkdir(mode=0o700, parents=True)
            if arm == "P":
                stamp = read(work / "verified.json")
                require(
                    checked_profile(work)["profile_sha256"] == record["profile_sha256"]
                    and stamp["sha256"] == record["sha256"]
                    and stamp["manifest"] == record["manifest"] == sha(work / "profile.json"),
                    "unverified PGO release",
                )
                for name in ("profile.json", "merged.profdata"):
                    shutil.copyfile(work / name, support / name)
            symbols = work / (arm + ".map")
            if "map_sha256" in record:
                require(record["map_sha256"] == sha(symbols), "stale link map")
                shutil.copyfile(symbols, support / "kubio.map")
            save(support / "build.json", record)
            exe = root / label / "kubio"
            exe.parent.mkdir()
            shutil.copy2(binary(work, arm), exe)
            require(sha(exe) == record["sha256"], "bad copy")
            items[label] = {
                "sha256": sha(exe),
                "bytes": exe.stat().st_size,
                "arm": arm,
                "version": output(exe, "--version"),
                "rust": record["inputs"]["toolchain"]["rust"].splitlines()[0],
                "features": record["inputs"]["toolchain"]["features"],
            }
        save(root / "manifest.json", {"target": TARGET, "files": items})
        paths = sorted(p for p in root.rglob("*") if p.is_file())
        (root / "SHA256SUMS").write_text(
            "".join(f"{sha(p)}  {p.relative_to(root)}\n" for p in paths)
        )
        root.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--pgo", action="store_true")
    args = parser.parse_args()
    export(Path(os.environ["KUBIO_WORK"]).resolve(), args.destination, args.pgo)
