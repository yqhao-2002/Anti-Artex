"""Observe authorized browser flows and retain only API paths and JSON shapes.

Requires the optional Playwright dependency and a Chromium installation.
No cookies, credentials, headers, request bodies, or response values are saved.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin, urlparse
import argparse
import json

from .mirror_builder import Inventory, schema_from_value


def observe(url: str, steps_path: str | None, output: str):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Install the browser extra: pip install -e '.[browser]'") from exc

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL must be HTTP(S)")
    origin = (parsed.scheme, parsed.netloc)
    steps = json.loads(Path(steps_path).read_text()) if steps_path else []
    if not isinstance(steps, list):
        raise ValueError("Steps file must contain a JSON array")
    inventory = Inventory()

    def observe_response(response):
        target = urlparse(response.url)
        if (target.scheme, target.netloc) != origin:
            return
        request = response.request
        if not (target.path.startswith(("/api/", "/graphql", "/v1/", "/rest/"))
                or request.resource_type in ("xhr", "fetch")):
            return
        schema = None
        if "json" in response.headers.get("content-type", "").lower():
            try:
                schema = schema_from_value(response.json())
            except Exception:
                pass
        inventory.add(request.method, target.path, "browser_observation", schema)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()

        def restrict_route(route):
            target = urlparse(route.request.url)
            if target.scheme in ("data", "blob"):
                route.continue_()
            elif (target.scheme, target.netloc) == origin:
                route.continue_()
            else:
                route.abort()

        context.route("**/*", restrict_route)
        page = context.new_page()
        page.on("response", observe_response)
        page.goto(url, wait_until="networkidle", timeout=30000)
        for step in steps:
            if not isinstance(step, dict):
                raise ValueError("Every step must be an object")
            action = step.get("action")
            if action == "goto":
                target = urlparse(urljoin(url, str(step.get("url", ""))))
                if (target.scheme, target.netloc) != origin:
                    raise ValueError("Step URL leaves authorized origin")
                page.goto(target.geturl(), wait_until="networkidle", timeout=30000)
            elif action == "click":
                page.locator(str(step["selector"])).click(timeout=10000)
                page.wait_for_load_state("networkidle", timeout=30000)
            elif action == "fill":
                page.locator(str(step["selector"])).fill(str(step.get("value", "")), timeout=10000)
            elif action == "wait":
                page.wait_for_timeout(min(5000, max(0, int(step.get("ms", 500)))))
            else:
                raise ValueError(f"Unsupported step action: {action}")
        context.close()
        browser.close()

    result = inventory.manifest(0)
    sanitized = {
        "format_version": 1,
        "endpoints": result["endpoints"],
        "coverage": result["coverage"],
    }
    Path(output).write_text(json.dumps(sanitized, ensure_ascii=False, indent=2))
    return sanitized


def main():
    parser = argparse.ArgumentParser(description="Observe API shapes in authorized browser flows")
    parser.add_argument("--url", required=True)
    parser.add_argument("--steps", help="Optional JSON array of explicit browser actions")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = observe(args.url, args.steps, args.output)
    print(json.dumps(result["coverage"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
