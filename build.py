#!/usr/bin/env python3
"""Build the HybridCal static site."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, date
from pathlib import Path

from hybridcal.loader import (
    load_events,
    load_formats,
    load_categories,
    load_site,
    load_regions,
    load_translations,
    validate_cross_references,
)
from hybridcal.renderer import render_site
from hybridcal.feeds import write_ics, write_rss


ROOT = Path(__file__).parent
DATA = ROOT / "data"
TEMPLATES = ROOT / "templates"
STATIC = ROOT / "static"
DIST = ROOT / "dist"


def last_data_update_date() -> date | None:
    """Date of the most recent commit that touched data/events/.

    Returns None in environments without git history (e.g. fresh tarball).
    """
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "--", "data/events/"],
            capture_output=True,
            text=True,
            check=True,
            cwd=ROOT,
        )
        timestamp = result.stdout.strip()
        if not timestamp:
            return None
        return datetime.fromisoformat(timestamp).date()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def renamed_event_slugs(current: set[str]) -> dict[str, str]:
    """Old event slug → current slug, from the git rename history.

    GitHub Pages can't send 301s, so every slug that ever got renamed
    (wild-hybrid--2027-05 → wild-hybrid-lake-district-2027-05, *-tba →
    *-2026-12 …) would stay a 404 in Google's index. Chains are followed
    to the slug that exists today; renames to a since-deleted file are
    dropped. Without git history → {}.
    """
    try:
        out = subprocess.run(
            ["git", "log", "--reverse", "-M", "--diff-filter=R",
             "--name-status", "--format=", "--", "data/events/"],
            capture_output=True, text=True, check=True, cwd=ROOT,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {}
    step: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].startswith("R"):
            old, new = (Path(p).stem for p in parts[1:])
            if old != new:
                step[old] = new
    result: dict[str, str] = {}
    for old in step:
        if old in current:
            continue  # slug got reused → real page wins
        target, seen = old, set()
        while target in step and target not in seen:
            seen.add(target)
            target = step[target]
        if target in current:
            result[old] = target
    return result


def write_slug_redirects(redirects: dict[str, str], languages: list[str],
                         site_url: str, base_path: str) -> None:
    """Static redirect stubs (meta refresh 0 + canonical) — Google treats
    these like a permanent redirect."""
    for lang in languages:
        out = DIST / lang / "events"
        for old, new in redirects.items():
            stub = out / f"{old}.html"
            if stub.exists():
                continue
            href = f"{base_path}/{lang}/events/{new}.html"
            stub.write_text(
                "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n"
                f"<title>Weitergeleitet / Moved</title>\n"
                f"<link rel=\"canonical\" href=\"{site_url}/{lang}/events/{new}.html\">\n"
                f"<meta http-equiv=\"refresh\" content=\"0; url={href}\">\n"
                f"</head><body><a href=\"{href}\">{new}</a></body></html>\n"
            )


def main() -> int:
    print("Loading data...")
    site = load_site(DATA)
    if "BASE_PATH" in os.environ:
        # Local dev override: BASE_PATH= python build.py serves cleanly from /
        site = site.model_copy(update={"base_path": os.environ["BASE_PATH"]})
        print(f"  base_path overridden via env: {site.base_path!r}")
    regions = load_regions(DATA)
    formats = load_formats(DATA)
    categories = load_categories(DATA)
    events = load_events(DATA)
    translations = load_translations(DATA)
    print(
        f"  {len(events)} events, {len(formats)} formats, "
        f"{len(regions)} regions, "
        f"{len(translations)} languages ({', '.join(translations.keys())})"
    )

    print("Validating cross-references...")
    errors = validate_cross_references(events, formats, categories)
    if errors:
        for err in errors:
            print(f"  ERROR: {err}", file=sys.stderr)
        return 1
    print("  ok")

    last_update = last_data_update_date()
    if last_update:
        print(f"  last event data update: {last_update}")

    print("Rendering site...")
    render_site(
        events, formats, categories, translations, site, regions,
        DIST, TEMPLATES, STATIC,
        last_data_update=last_update,
    )

    redirects = renamed_event_slugs({e.slug for e in events})
    write_slug_redirects(redirects, list(translations.keys()),
                         site.url, site.base_path or "")
    print(f"  {len(redirects)} redirect stubs for renamed event slugs")

    print("Writing feeds...")
    write_ics(events, DIST / "feed.ics", site.url)
    write_rss(events, DIST / "feed.rss", site.url)

    if site.custom_domain:
        (DIST / "CNAME").write_text(site.custom_domain + "\n")
        print(f"  CNAME → {site.custom_domain}")

    print(f"Built to {DIST}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
