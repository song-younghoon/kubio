"""Optional offline acceptance check for the archived M20 page (Playwright + local Chrome)."""

import argparse
import json
import re
import shutil
from html import unescape
from pathlib import Path

from playwright.sync_api import sync_playwright


def check(out, browser):
    here = Path(__file__).resolve().parent
    data = json.loads((here / "results/m20/summary.json").read_text())
    page = (here / "M20.html").as_uri()
    md = (here / "M20.md").read_text()
    rows = [
        [unescape(c).replace(r"\|", "|") for c in line[2:-2].split(" | ")]
        for line in md.splitlines()
        if line.startswith("| ") and not line.startswith("| ---")
    ]
    dots = 3 * sum(r["valid"] and r["arm"] != "direct" for r in data["samples"])
    out.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(executable_path=browser)
        for width, height in ((1440, 960), (390, 844)):
            errors, network = [], []
            p = chrome.new_page(viewport={"width": width, "height": height}, offline=True)
            p.on("pageerror", lambda e, target=errors: target.append(str(e)))
            p.on("request", lambda req, target=network: target.append(req.url) if req.url != page else None)
            p.goto(page)
            actual = p.locator("tr").evaluate_all("els=>els.map(e=>Array.from(e.cells,c=>c.textContent))")
            assert rows == actual, "different Markdown/HTML table data"
            assert not network and not errors, (network, errors)
            assert p.locator(".track b").count() == dots
            assert p.locator("figure").count() == 21
            assert p.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert not p.locator('a[href^="#"]').evaluate_all(
                "els=>els.filter(e=>!document.getElementById(e.hash.slice(1))).map(e=>e.hash)"
            )
            assert p.locator("script,link,img,iframe,object").count() == 0
            bottom = p.locator("p.limit").first.evaluate("e=>e.getBoundingClientRect().bottom")
            if width > 800:
                assert bottom <= height
            assert p.locator(".overview").evaluate("e=>e.scrollWidth <= e.clientWidth")
            p.screenshot(path=out / f"screen-{width}.png")
            p.locator("#H").evaluate("e=>e.scrollIntoView()")
            p.screenshot(path=out / f"charts-{width}.png")
            p.locator("details").evaluate_all("els=>els.forEach(e=>e.open=true)")
            assert not p.evaluate("document.documentElement.scrollWidth > window.innerWidth")
            print(
                width,
                height,
                "rows",
                len(rows),
                "dots",
                dots,
                "limit bottom",
                round(bottom),
                "extra requests",
                len(network),
                "browser",
                chrome.version,
            )
            p.close()
        chrome.close()
    for link in re.findall(r"\]\(([^)]+)\)", md):
        assert (here / link).is_file(), link


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--browser", default=shutil.which("google-chrome") or shutil.which("chromium"))
    args = parser.parse_args()
    check(args.output, args.browser)
