"""Record the Cargo resolve graph and verify every registry entry, offline by default."""

import argparse
import hashlib
import json
import re
import subprocess
import time
import tomllib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
PACKAGES = {"kubio": ".", "rust-origin": "bench/rust-origin"}


def require(ok, why):
    if not ok:
        raise ValueError(why)


def fetch(cache, name):
    file = cache / name
    if file.exists():
        return
    if len(name) < 3:
        prefix = str(len(name))
    elif len(name) == 3:
        prefix = "3/" + name[0]
    else:
        prefix = name[:2] + "/" + name[2:4]
    url = f"https://index.crates.io/{prefix}/{name}"
    for attempt in range(3):
        try:
            with urlopen(
                Request(url, headers={"User-Agent": "kubio-dependency-inventory/0.1"}),
                timeout=15,
            ) as resp:
                raw = resp.read()
                data = {
                    "sha": hashlib.sha256(raw).hexdigest(),
                    "etag": resp.headers.get("ETag"),
                    "date": resp.headers.get("Date"),
                    "records": [json.loads(x) for x in raw.splitlines()],
                }
            require(all(r["name"] == name for r in data["records"]), "index mismatch")
            with file.open("x") as fp:
                json.dump(data, fp)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def version(text):
    # Cargo ignores build metadata for precedence. Only stable versions enter this calculation.
    parts = text.split("+")[0].split(".")
    require(len(parts) == 3, "unexpected SemVer")
    return tuple(map(int, parts))


def index_entry(cache, name, used):
    data = json.loads((cache / name).read_bytes())
    rows = data.pop("records")
    stable = [r for r in rows if not r["yanked"] and "-" not in r["vers"].split("+")[0]]
    last = max(stable, key=lambda r: version(r["vers"]))
    selected = {
        r["vers"]: {k: r.get(k) for k in ("cksum", "pubtime", "yanked", "rust_version")}
        for r in rows
        if r["vers"] in used or r is last
    }
    require(used <= selected.keys(), name)
    return {
        **data,
        "latest": last["vers"],
        "stable_releases": len(stable),
        "versions": selected,
    }


def locked(folder):
    lock = tomllib.loads((folder / "Cargo.lock").read_text())
    result = {}
    for p in lock["package"]:
        if "source" in p:
            require(p["source"] == SOURCE, "review non-registry source")
            result[p["name"] + "@" + p["version"]] = p["checksum"]
    return result


def graph(folder, toolchain, root, destination):
    def cargo(*args):
        return subprocess.check_output(
            ["cargo", "+" + toolchain, *args, "--locked", "--offline"],
            cwd=folder,
            text=True,
        )

    meta = json.loads(cargo("metadata", "--format-version", "1", "--all-features"))
    tree = cargo(
        "tree", "--target", "all", "-e", "normal,build,dev,features", "--all-features"
    )
    with destination.open("x") as output:
        output.write(tree.replace(str(folder.resolve()), "$ROOT"))
    entries = {p["id"]: p for p in meta["packages"]}
    require(len(meta["workspace_members"]) == 1, "unexpected workspace")
    require(entries[meta["resolve"]["root"]]["name"] == root, "bad workspace")
    nodes = {}
    parents = defaultdict(list)
    for row in meta["resolve"]["nodes"]:
        p = entries[row["id"]]
        tag = p["name"] + "@" + p["version"]
        for dep in row["deps"]:
            child = entries[dep["pkg"]]
            for kind in dep["dep_kinds"]:
                matches = [
                    d
                    for d in p["dependencies"]
                    if d["name"] == child["name"]
                    and d["kind"] == kind["kind"]
                    and d["target"] == kind["target"]
                ]
                if len(matches) > 1:
                    matches = [
                        d
                        for d in matches
                        if (d["rename"] or d["name"]).replace("-", "_") == dep["name"]
                    ]
                require(len(matches) == 1, f"{tag} -> {child['name']}: ambiguous edge")
                decl = matches[0]
                parents[child["name"] + "@" + child["version"]].append(
                    {
                        "parent": tag,
                        "kind": kind["kind"] or "normal",
                        "target": kind["target"],
                        "req": decl["req"],
                        "optional": decl["optional"],
                        "defaults": decl["uses_default_features"],
                        "features": decl["features"],
                        "direct": not p["source"],
                    }
                )
        if not p["source"]:
            continue
        builds = [t["src_path"] for t in p["targets"] if "custom-build" in t["kind"]]
        nodes[tag] = {
            "name": p["name"],
            "version": p["version"],
            "source": p["source"],
            "license": p["license"],
            "rust_version": p["rust_version"],
            "links": p["links"],
            "build": {
                str(
                    Path(f).relative_to(Path(p["manifest_path"]).parent)
                ): hashlib.sha256(Path(f).read_bytes()).hexdigest()
                for f in builds
            },
            "default": p["features"].get("default", []),
            "features": sorted(row["features"]),
        }
    checksums = locked(folder)
    require(nodes.keys() == checksums.keys() == parents.keys(), "lockfile vs graph")
    for tag, node in nodes.items():
        node.update(
            checksum=checksums[tag],
            parents=sorted(parents[tag], key=lambda e: json.dumps(e, sort_keys=True)),
        )
    return nodes


def excludes(req, latest):
    # Prove a specific upper bound, do not attempt a second dependency resolver.
    for raw in req.split(","):
        m = re.fullmatch(r"(\^|<=|<)(\d+(?:\.\d+){0,2})", raw.strip())
        if not m:
            continue
        op, number = m.groups()
        parts = tuple(map(int, number.split(".")))
        new = version(latest)[: len(parts)]
        if op == "^":
            stop = next((i + 1 for i, k in enumerate(parts) if k), len(parts))
            if new[:stop] > parts[:stop]:
                return True
        elif new > parts or (new == parts and op == "<"):
            return True
    return False


def classify(nodes, registry, updated=None):
    counts = Counter(latest=0, constrained=0, unverified=0)
    direct = Counter()
    blockers = {}
    for tag, row in nodes.items():
        info = registry[row["name"]]
        record = info["versions"][row["version"]]
        require(
            record["cksum"] == row["checksum"] and row["source"] == SOURCE,
            "checksum " + tag,
        )
        require(not record["yanked"], "yanked " + tag)
        latest = info["latest"]
        require(not info["versions"][latest]["yanked"], "yanked release " + latest)
        if version(row["version"]) == version(latest):
            state = "latest"
        else:
            excluded = [
                p["parent"] + " " + p["req"]
                for p in row["parents"]
                if excludes(p["req"], latest)
            ]
            if excluded:
                state = "constrained"
            elif updated is not None and row["name"] + "@" + latest in updated:
                state = "superseded"
            else:
                state = "unverified"
            if state != "superseded":
                blockers[tag] = {
                    "latest": latest,
                    "parents": sorted(set(excluded)),
                    "retry": "parent range change" if excluded else "inspect resolver",
                }
        counts[state] += 1
        if any(p["direct"] for p in row["parents"]):
            direct[state] += 1
    return {"counts": counts, "direct": direct, "blocked": blockers}


def summary(evidence):
    out = {}
    union = {}
    for root in PACKAGES:
        a, x = [evidence[phase][root] for phase in ("before", "after")]
        for phase, graph in (("before", a), ("after", x)):
            union.setdefault(phase, {}).update(graph)

        delta = {
            k: [a[k]["features"], x[k]["features"]]
            for k in a.keys() & x.keys()
            if a[k]["features"] != x[k]["features"]
        }
        out[root] = {
            "before": classify(a, evidence["registry"], x),
            "after": classify(x, evidence["registry"]),
            "removed": sorted(a.keys() - x.keys()),
            "added": sorted(x.keys() - a.keys()),
            "feature_changes": delta,
            "duplicates": {
                phase: sorted(
                    n
                    for n, c in Counter(p["name"] for p in g.values()).items()
                    if c > 1
                )
                for phase, g in (("before", a), ("after", x))
            },
        }
    # Origin is a subset of the product graph in both measured locks. For the union count
    # a (name, version, source) appears only once, even when feature sets differ.
    out["unique"] = {
        phase: classify(
            graph, evidence["registry"], union["after"] if phase == "before" else None
        )["counts"]
        for phase, graph in union.items()
    }
    return out


def write(file, obj):
    with file.open("x") as stream:
        json.dump(obj, stream, indent=2, sort_keys=True)
        stream.write("\n")


def capture(base, dest, cache):
    dest.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    data = {}
    for phase, root, rust in [("before", base, "1.98.0"), ("after", ROOT, "1.100.1")]:
        data[phase] = {
            package: graph(
                root / folder, rust, package, dest / f"{phase}-{package}.tree"
            )
            for package, folder in PACKAGES.items()
        }
    used = defaultdict(set)
    for graphs in data.values():
        for nodes in graphs.values():
            for node in nodes.values():
                used[node["name"]].add(node["version"])
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda n: fetch(cache, n), sorted(used)))
    data["registry"] = {n: index_entry(cache, n, v) for n, v in used.items()}
    write(dest / "inventory.json", data)
    write(dest / "summary.json", summary(data))


def check(dest):
    data = json.loads((dest / "inventory.json").read_bytes())
    for package, folder in PACKAGES.items():
        require(
            locked(ROOT / folder)
            == {k: v["checksum"] for k, v in data["after"][package].items()},
            package,
        )
    result = summary(data)
    require(
        result == json.loads((dest / "summary.json").read_bytes()), "incorrect summary"
    )
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dest", type=Path)
    p.add_argument("--capture", type=Path, help="directory containing BASE_SHA")
    p.add_argument(
        "--cache", type=Path, help="dedicated temporary sparse index directory"
    )
    args = p.parse_args()
    if args.capture:
        require(args.cache is not None, "provide --cache")
        capture(args.capture.resolve(), args.dest, args.cache)
    print(json.dumps(check(args.dest)["unique"], sort_keys=True))
