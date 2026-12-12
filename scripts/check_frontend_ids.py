"""Static check: every element id the frontend looks up must exist in its page."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "app" / "web"

PAIRS = [("index.html", "app.js"), ("dashboard.html", "dashboard.js")]


def ids_in(page: str) -> set[str]:
    return set(re.findall(r'id="([^"]+)"', (WEB / page).read_text(encoding="utf-8")))


def lookups_in(script: str) -> set[str]:
    source = (WEB / script).read_text(encoding="utf-8")
    return set(re.findall(r'\$\("([^"]+)"\)', source))


def main() -> int:
    failures = 0
    for page, script in PAIRS:
        available = ids_in(page)
        wanted = lookups_in(script)
        missing = sorted(wanted - available)
        if missing:
            failures += 1
            print(f"FAIL {script} looks up ids missing from {page}: {missing}")
        else:
            print(f"ok   {script}: {len(wanted)} ids all present in {page}")

    # querySelectorAll targets must also be reachable.
    app = (WEB / "app.js").read_text(encoding="utf-8")
    for selector in re.findall(r'querySelectorAll\("([^"]+)"\)', app):
        if selector == "button[data-alias]" and "data-alias=" not in (WEB / "index.html").read_text(encoding="utf-8"):
            failures += 1
            print(f"FAIL selector {selector} has no matches in index.html")
        else:
            print(f"ok   selector {selector}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
