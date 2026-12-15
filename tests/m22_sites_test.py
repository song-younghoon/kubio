"""Offline negative controls for the M22 site comparison."""

import copy
import json
import sys
from pathlib import Path

from m22_sites import audit, summary


def test(path):
    raw = json.loads(path.read_text())
    passed = summary(raw)
    assert not passed["failed"]["X"] and not passed["failed"]["C"]
    # Expected failures cannot be waived by agreement between both products.
    for field, change in [
        ("spa.api404", lambda r: r.update(status=200)),
        ("spa.dir", lambda r: r["headers"].append(["Location", "/bad"])),
        (
            "spa.gzip",
            lambda r: r.update(
                headers=[h for h in r["headers"] if h[0].lower() != "vary"]
            ),
        ),
        ("rules.cookies", lambda r: r["headers"].append(["Set-Cookie", "extra=1"])),
        ("rules.match", lambda r: r.update(wire_body="SGk=")),
    ]:
        wrong = copy.deepcopy(raw)
        for arm in "CX":
            change(wrong["runs"][arm]["requests"][field][0])
        results = audit(wrong)
        assert all(not results[field][arm]["pass"] for arm in "CX")
    for key in ("method", "target", "body"):
        wrong = copy.deepcopy(raw)
        row = wrong["runs"]["X"]["requests"]["rules.match"][0]
        calls = wrong["ledger"][row["origin_start"] : row["origin_end"]]
        next(e for e in calls if e["target"] != "/health")[key] = "changed"
        assert not audit(wrong)["rules.match"]["X"]["pass"]
    wrong = copy.deepcopy(raw)
    wrong["ledger"].append({"target": "/submit"})
    try:
        audit(wrong)
    except ValueError as error:
        assert "unaccounted" in str(error)
    else:
        raise AssertionError("duplicate write accepted")
    print("M22 sites: nine offline negative controls passed")


if __name__ == "__main__":
    test(Path(sys.argv[1]))
