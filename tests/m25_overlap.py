"""Match ordered receipts, state observations and completion order across recovery."""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import m24_deadline as prior
import m24_deadline_audit as previous
from m24_deadline import Trial, require
from m25_trial import trial

CONFIG = prior.config
WINDOW_US = 250_000
PLAN = {
    "cap_s": 54,
    "estimate_s": {"prepare": 2, "exercise": 40, "cleanup": 4},
    "variants": ["default", "passes3"],
    "cycles": 3,
    "release_gate_us": 850000,
    "interval_ms": 50,
    "timeout_ms": 500,
    "normal_header_ms": 4000,
    "rules": "M24 full oracle plus ordinary >=800ms. Measure first observed return and re-exclusions until final routing. For C use structured transitions. X use snapshots and exact transition deltas. No fixed counts predicted for C.",
    "stable": "All delayed A sockets closed, then at least four fresh A 200s and 250ms without a new down. Four new user GETs must reach both A and B. Window since fast reset <=2s.",
    "completion": "Origin header write or first peer EOF (timeout), not late write or internal time. One process generation per arm/variant.",
}


def config(arm, ports, passes):
    base = CONFIG(arm, ports)
    if passes == 1:
        return base
    if arm == "C":
        return base.replace(
            "health_uri /health", "health_uri /health\n        health_passes 3"
        )
    return base.replace(
        'health_path = "/health"', 'health_path = "/health"\nhealth_passes = 3'
    )


class Overlap(Trial):
    async def routes(self, label):
        await super().routes(label)
        if label.startswith("slow") and label.endswith("-late"):
            first = self.probes(label.removesuffix("-late"))[0]
            await self.wait(
                lambda: self.now() - first["rx_us"] >= PLAN["release_gate_us"],
                "ordinary hold",
            )

    async def recovery(self, prior, label):
        if not label.startswith("back"):
            await super().recovery(prior, label)
            return
        self.enter(label, A="fast")
        await self.wait(lambda: self.probes(label), "first fast arrival")
        await self.observe(label + "-first", "AB")
        # Additional receipts near the first observed return. Later probes can
        # revoke eligibility before any of these GETs arrive.
        await self.routes(label + "-first")
        await self.wait(
            lambda: all("close_us" in p for p in self.probes(prior)), "old peers"
        )
        cutoff = self.now()
        self.data["phases"][label]["cutoff_us"] = cutoff
        await self.wait(
            lambda: (
                self.now() - cutoff >= WINDOW_US
                and sum(p.get("header_us", 0) > cutoff for p in self.probes(label)) >= 4
            ),
            "stable window",
        )
        await self.observe(label, "AB")
        await self.routes(label)


async def run(servers, runs):
    for n in (1, 3):
        for arm, binary in servers.items():
            data = runs[f"{arm}{n}"] = {}
            with (
                tempfile.TemporaryDirectory(dir=os.environ["KUBIO_WORK"]) as tmp,
                patch.object(prior, "config", lambda a, p, n=n: config(a, p, n)),
            ):
                await Overlap(arm, Path(tmp), data).run(binary)
            probes = [r for r in data["origins"] if not r["id"]]
            for i, row in enumerate(probes, 1):
                row.update(probe_id=i, generation=1, completion_us=completed(row))
            data["completion_order"] = [
                r["probe_id"] for r in sorted(probes, key=completed)
            ]


def completed(row):
    return row.get("header_us", row.get("peer_close_us", row["close_us"]))


def audit(runs):
    require(set(runs) == {"C1", "C3", "X1", "X3"}, "arms")
    summary = {}
    for key, data in runs.items():
        arm, n = key[0], int(key[1])
        require(config(arm, data["ports"], n) == data["config"], "config drift")
        probes = [r for r in data["origins"] if not r["id"]]
        require(
            all(
                r["probe_id"] == i
                and r["generation"] == 1
                and r["completion_us"] == completed(r)
                for i, r in enumerate(probes, 1)
            )
            and data["completion_order"]
            == [r["probe_id"] for r in sorted(probes, key=completed)],
            "completion order",
        )
        report = summary[key] = previous.verify(arm, data)
        snaps = data["snapshots"]
        for i, stats in enumerate(report["cycles"], 1):
            slow, back = f"slow{i}", f"back{i}"
            phase = data["phases"][back]
            start, cut = phase["us"], phase["cutoff_us"]
            end = snaps[back]["us"]
            withheld = [r for r in probes if r["target"] == "A" and r["phase"] == slow]
            fast = [
                r
                for r in probes
                if r["target"] == "A"
                and r["phase"] == back
                and cut < r.get("header_us", 0) < end
            ]
            last = max(p["peer_close_us"] for p in withheld)
            require(
                last <= max(p["close_us"] for p in withheld) <= cut
                and end - cut >= WINDOW_US
                and len(fast) >= 4,
                "stable window",
            )
            changes = [
                e
                for e in data["events"]
                if start <= e["us"] <= end and e["target"] == "A"
            ]
            require(
                not any(not e["healthy"] and e["us"] >= cut for e in changes),
                "new exclusion after cutoff",
            )
            if arm == "C":
                ups = [e["us"] for e in changes if e["healthy"]]
                first, final = ups[0], ups[-1]
                downs = sum(not e["healthy"] for e in changes)
                require(len(ups) == downs + 1, "transition balance")
            else:
                first = final = snaps[back + "-first"]["us"]
                downs = (
                    snaps[back]["health_down_total"]
                    - snaps[slow + "-repeat"]["health_down_total"]
                )
                require(
                    downs == 0
                    and sum(
                        p["phase"] == back
                        and p["target"] == "A"
                        and p["header_us"] <= first
                        for p in probes
                    )
                    >= n,
                    "serial progress",
                )
            require(
                stats["ordinary_ms"] >= 800 and start <= first <= final <= end, "timing"
            )
            samples = {
                label: [r["target"] for r in data["clients"] if r["label"] == label]
                for label in (back + "-first", back)
            }
            require(all(len(s) == 4 for s in samples.values()), "user samples")
            stats.update(
                last_failure_ms=(last - start) / 1000,
                first_up_ms=(first - start) / 1000,
                last_up_ms=(final - start) / 1000,
                down_events_after_first=downs,
                users=samples,
            )
    return summary


if __name__ == "__main__":
    trial([__file__, prior.__file__, previous.__file__], PLAN, run, audit, compare=True)
