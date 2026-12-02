"""Browser check of the /parallel dashboard (CAPS_PATCH_PLAN Patch 5).

Needs a running scheduler with workers. Drives a real browser with Playwright
(the installed Microsoft Edge or Chrome by default, so no browser download):

    pip install playwright
    python scripts/verify_dashboard.py --url http://localhost:8000/parallel --out docs/results/dashboard

Checks: the worker table shows device, capacity and throttle; each strategy's
job completes and its Gantt chart updates while the job is running; the
fault-injection buttons change the worker's throttle. Saves screenshots.
Exit code 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from playwright.sync_api import sync_playwright

STRATEGIES = ["equal", "capacity_aware", "dynamic"]
LABELS = {"equal": "equal", "capacity_aware": "capacity-aware", "dynamic": "dynamic"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000/parallel")
    ap.add_argument("--out", default="docs/results/dashboard")
    ap.add_argument("--channel", default="msedge", help="installed browser: msedge, chrome, or '' for bundled")
    ap.add_argument("--size", default="1e9", help="Monte Carlo N (CPU workers) -- long enough to watch live")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    failures = []

    def check(cond, msg):
        print(("  PASS " if cond else "  FAIL ") + msg)
        if not cond:
            failures.append(msg)

    with sync_playwright() as p:
        browser = p.chromium.launch(channel=a.channel or None, headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1300})
        page.goto(a.url)
        page.wait_for_selector("#workers tr", timeout=15000)
        rows = page.locator("#workers tr").all_inner_texts()
        print(f"Worker table: {len(rows)} rows")
        check(any("gpu" in r or "cpu" in r for r in rows), "worker table shows device")
        check(any("/s" in r for r in rows), "worker table shows calibrated capacity")
        check(any("affinity" in r or "docker" in r or "emulated" in r for r in rows), "worker table shows throttle")

        # CPU workers only, so each job takes long enough to observe live updates.
        for box in page.locator("#workerChecks input").all():
            label = box.evaluate("e => e.parentElement.textContent")
            if "gpu" in label:
                box.uncheck()
        page.fill("#n", a.size)

        for st in STRATEGIES:
            page.select_option("#strategy", st)
            page.click("#run")
            # The Run button is disabled exactly while the dashboard follows this job.
            page.wait_for_function("document.querySelector('#run').disabled", timeout=10000)
            seen_running, counts = False, []
            t0 = time.time()
            while time.time() - t0 < 120 and page.is_disabled("#run"):
                title = page.text_content("#jobTitle").strip().lower()  # CSS upper-cases the visible text
                counts.append(page.locator("#gantt rect").count())
                if title.endswith("running") and LABELS[st] in title:
                    seen_running = True
                time.sleep(0.1)
            err = page.text_content("#err").strip()
            check(not err, f"{st}: no dashboard error ({err or 'none'})")
            title = page.text_content("#jobTitle").strip().lower()
            check(title.endswith("completed") and LABELS[st] in title,
                  f"{st}: job completed ({title.split(':')[-1].strip()})")
            check(seen_running, f"{st}: dashboard showed the job while running")
            if st == "dynamic":
                check(len(set(counts)) > 2, f"{st}: Gantt grew while running ({min(counts)} -> {max(counts)} bars)")
            workers_in_gantt = page.locator("#gantt text").all_text_contents()  # SVG: no innerText
            check(page.locator("#gantt rect").count() >= 2, f"{st}: Gantt has per-worker bars")
            metrics = page.inner_text("#metrics")
            check("Correct" in metrics and "yes" in metrics, f"{st}: result correct")
            check("Prediction error" in metrics, f"{st}: prediction shown")
            page.screenshot(path=os.path.join(a.out, f"dashboard_{st}.png"), full_page=True)
            print(f"    gantt labels: {[x for x in workers_in_gantt if '-' in x][:6]}")

        # Fault buttons: +50 ms on the first worker, then reset.
        first = page.locator(".faults button").first.get_attribute("data-w")
        page.locator(f'.faults button[data-w="{first}"]', has_text="+50 ms").click()
        page.wait_for_timeout(1500)
        row = page.locator("#workers tr", has_text=first).first.inner_text()
        check("injected latency 50ms" in row, f"fault button sets throttle on {first}")
        page.screenshot(path=os.path.join(a.out, "dashboard_fault.png"), full_page=True)
        page.locator(f'.faults button[data-w="{first}"]', has_text="reset").click()
        page.wait_for_timeout(1500)
        row = page.locator("#workers tr", has_text=first).first.inner_text()
        check("injected latency" not in row, f"reset button clears throttle on {first}")
        browser.close()

    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} CHECK(S) FAILED'}; screenshots in {a.out}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
