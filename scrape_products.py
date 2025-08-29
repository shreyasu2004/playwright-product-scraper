import json
import os
import time
from dataclasses import dataclass
from typing import List, Dict, Optional, Tuple

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, Page, BrowserContext, expect, TimeoutError as PWTimeout

load_dotenv()

APP_BASE_URL   = os.getenv("APP_BASE_URL", "").rstrip("/")
LOGIN_PATH     = os.getenv("LOGIN_PATH", "/login")
SUBMIT_PATH    = os.getenv("SUBMIT_PATH", "/submit-script")
USERNAME       = os.getenv("USERNAME")
PASSWORD       = os.getenv("PASSWORD")
GITHUB_REPO_URL= os.getenv("GITHUB_REPO_URL", "")

AUTH_STATE_FILE= "auth_state.json"
OUTPUT_JSON    = "products.json"

DEFAULT_TIMEOUT_MS = 10000  # smart waiting default

# ====== SELECTORS: UPDATE THESE TO MATCH YOUR APP (TODO) ======
SELECTORS = {
    "login": {
        "username": 'input[name="email"]',
        "password": 'input[name="password"]',
        "submit":  'button:has-text("Sign in")'
    },
    "logged_in_sentinel": 'header >> text=Logout',  # or avatar/user menu
    # Hidden path (example): Menu → Inventory → Catalog → Products
    "nav": {
        "menu_button": 'button[aria-label="Open menu"]',
        "inventory": 'role=menuitem[name="Inventory"]',
        "catalog":   'role=menuitem[name="Catalog"]',
        "products":  'role=menuitem[name="Products"]'
    },
    # Table & pagination
    "table": {
        "root": "table[data-testid='product-table']",
        "thead_cells": "thead tr th",
        "rows": "tbody tr",
        "cells": "td",
    },
    "pagination": {
        "next_button": 'button[aria-label="Next page"]',
        "prev_button": 'button[aria-label="Previous page"]',
        "page_buttons": 'nav[aria-label="pagination"] button[role="radio"]',
        "load_more": 'button:has-text("Load more")'
    },
    # If table is inside an iframe, give the locator (or keep None)
    "iframe_css": None  # e.g., 'iframe#products-frame'
}

@dataclass
class ScrapeResult:
    headers: List[str]
    rows: List[Dict[str, str]]

# ---------- Utilities ----------
def launch_context(pw, headless: bool = True, use_saved_state: bool = True) -> BrowserContext:
    browser = pw.chromium.launch(headless=headless)
    if use_saved_state and os.path.exists(AUTH_STATE_FILE):
        return browser.new_context(storage_state=AUTH_STATE_FILE, viewport={"width": 1366, "height": 768})
    return browser.new_context(viewport={"width": 1366, "height": 768})

def save_auth(context: BrowserContext):
    context.storage_state(path=AUTH_STATE_FILE)

def is_logged_in(page: Page) -> bool:
    try:
        page.wait_for_load_state("domcontentloaded")
        page.locator(SELECTORS["logged_in_sentinel"]).first.wait_for(timeout=3000)
        return True
    except PWTimeout:
        return False

def smart_click(page: Page, selector: str, wait: str = "visible"):
    loc = page.locator(selector).first
    if wait:
        loc.wait_for(state=wait, timeout=DEFAULT_TIMEOUT_MS)
    loc.click()

def goto(page: Page, path: str):
    page.goto(f"{APP_BASE_URL}{path}", wait_until="domcontentloaded")

# ---------- Auth ----------
def ensure_session(page: Page, context: BrowserContext):
    # Try existing session
    goto(page, "/")
    if is_logged_in(page):
        return

    # No session: perform login
    goto(page, LOGIN_PATH)
    user = page.locator(SELECTORS["login"]["username"])
    pwd  = page.locator(SELECTORS["login"]["password"])
    btn  = page.locator(SELECTORS["login"]["submit"])
    user.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
    user.fill(USERNAME or "")
    pwd.fill(PASSWORD or "")
    btn.click()
    # Wait for redirect + sentinel
    page.wait_for_load_state("networkidle")
    expect(page.locator(SELECTORS["logged_in_sentinel"]).first).to_be_visible(timeout=DEFAULT_TIMEOUT_MS)
    save_auth(context)

# ---------- Deep navigation ----------
def open_products_table(page: Page) -> Page:
    """
    Navigate the hidden/stacked menu path till the product table is visible.
    If the table lives inside an iframe, return the frame.page-like object via frame.page()
    but for simplicity we return the Page context that has the table accessible.
    """
    # Example: open hamburger menu -> hover Inventory -> hover Catalog -> click Products
    try:
        smart_click(page, SELECTORS["nav"]["menu_button"])
    except Exception:
        # some apps already have menu open, ignore
        pass

    # Use role queries where possible to resist UI changes
    page.get_by_role("menuitem", name="Inventory", exact=True).hover(timeout=DEFAULT_TIMEOUT_MS)
    page.get_by_role("menuitem", name="Catalog", exact=True).hover(timeout=DEFAULT_TIMEOUT_MS)
    page.get_by_role("menuitem", name="Products", exact=True).click(timeout=DEFAULT_TIMEOUT_MS)

    page.wait_for_load_state("domcontentloaded")
    page.wait_for_load_state("networkidle")

    # Handle iframe if present
    iframe_css = SELECTORS.get("iframe_css")
    if iframe_css:
        frame = page.frame_locator(iframe_css)
        frame.locator(SELECTORS["table"]["root"]).first.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
        return page  # We'll address via frame.locator later inside scraping
    else:
        page.locator(SELECTORS["table"]["root"]).first.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
        return page

# ---------- Table scraping ----------
def extract_headers(container) -> List[str]:
    headers = []
    for i in range(container.locator(SELECTORS["table"]["thead_cells"]).count()):
        txt = container.locator(SELECTORS["table"]["thead_cells"]).nth(i).inner_text().strip()
        headers.append(txt or f"col_{i}")
    return headers

def extract_rows(container, headers: List[str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    row_loc = container.locator(SELECTORS["table"]["rows"])
    row_count = row_loc.count()
    for r in range(row_count):
        cells = row_loc.nth(r).locator(SELECTORS["table"]["cells"])
        # Fallback: some tables use role=gridcell
        ccount = cells.count() or row_loc.nth(r).locator('[role="gridcell"]').count()
        cells = cells if cells.count() else row_loc.nth(r).locator('[role="gridcell"]')
        record: Dict[str, str] = {}
        for c in range(ccount):
            v = cells.nth(c).inner_text().strip()
            key = headers[c] if c < len(headers) else f"col_{c}"
            record[key] = v
        out.append(record)
    return out

def click_next_if_possible(container) -> bool:
    """Returns True if it clicked Next and expects more rows; False if no next."""
    next_sel = SELECTORS["pagination"]["next_button"]
    next_btn = container.locator(next_sel).first
    if next_btn.count() == 0:
        return False
    # Check disabled state patterns
    disabled = next_btn.is_disabled() or "disabled" in (next_btn.get_attribute("class") or "").lower() \
               or next_btn.get_attribute("aria-disabled") == "true"
    if disabled:
        return False
    next_btn.click()
    return True

def click_load_more_if_present(container) -> bool:
    load_more_sel = SELECTORS["pagination"]["load_more"]
    lm = container.locator(load_more_sel).first
    if lm.count() and lm.is_visible():
        lm.click()
        return True
    return False

def infinite_scroll_until_stable(page_or_container, rows_selector: str, settle_loops: int = 2, max_loops: int = 50):
    """Scrolls until row count stabilizes across 'settle_loops' checks."""
    stable_count = 0
    last_count = -1
    loops = 0
    while loops < max_loops and stable_count < settle_loops:
        loops += 1
        # Scroll container if it’s a scrollable div, else scroll page
        try:
            page_or_container.evaluate("""el => { el.scrollTo(0, el.scrollHeight); }""")
        except Exception:
            page_or_container.page.mouse.wheel(0, 4000)
        page_or_container.page.wait_for_timeout(400)

        current = page_or_container.locator(rows_selector).count()
        if current == last_count:
            stable_count += 1
        else:
            stable_count = 0
        last_count = current

def scrape_table(page: Page) -> ScrapeResult:
    iframe_css = SELECTORS.get("iframe_css")
    container = page.frame_locator(iframe_css) if iframe_css else page

    table = container.locator(SELECTORS["table"]["root"]).first
    expect(table).to_be_visible(timeout=DEFAULT_TIMEOUT_MS)

    headers = extract_headers(table)

    # Strategy: handle (1) Load More, (2) paginated Next, (3) infinite scroll, (4) single page
    all_rows: List[Dict[str, str]] = []
    seen_row_hashes = set()

    def harvest_visible():
        rows = extract_rows(table, headers)
        added = 0
        for r in rows:
            # dedupe by a stable key if available (prefer SKU/ID); fallback to JSON string
            key = r.get("SKU") or r.get("Id") or r.get("ID") or json.dumps(r, sort_keys=True)
            if key not in seen_row_hashes:
                seen_row_hashes.add(key)
                all_rows.append(r)
                added += 1
        return added

    # First harvest
    harvest_visible()

    # Try "Load more" loop
    load_more_clicked = True
    while load_more_clicked:
        load_more_clicked = click_load_more_if_present(container)
        if load_more_clicked:
            page.wait_for_load_state("networkidle")
            # Wait for new rows to appear
            page.wait_for_timeout(300)
            harvest_visible()

    # Try paginated next buttons
    progressed = True
    safety = 0
    while progressed and safety < 200:
        safety += 1
        progressed = click_next_if_possible(container)
        if progressed:
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(300)
            harvest_visible()

    # Try infinite scroll (if table virtualizes rows)
    before = len(all_rows)
    infinite_scroll_until_stable(container if iframe_css else page, SELECTORS["table"]["rows"])
    harvest_visible()
    after = len(all_rows)

    return ScrapeResult(headers=headers, rows=all_rows)

# ---------- Export ----------
def export_json(data: List[Dict[str, str]], path: str = OUTPUT_JSON):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(data)} products → {path}")

# ---------- Optional: auto-submit GitHub URL ----------
def submit_repo_url(page: Page, repo_url: str):
    if not repo_url:
        print("GITHUB_REPO_URL not set; skipping auto-submit.")
        return
    goto(page, SUBMIT_PATH)
    field = page.get_by_label("GitHub Repository URL").or_(page.locator('input[name="repoUrl"]'))
    expect(field).to_be_visible(timeout=DEFAULT_TIMEOUT_MS)
    field.fill(repo_url)
    page.get_by_role("button", name="Submit").click()
    # Wait for success toast/message
    page.get_by_text("Submission received", exact=False).first.wait_for(timeout=DEFAULT_TIMEOUT_MS)
    print("Submission completed.")

# ---------- Main ----------
def main(headless: bool = True, auto_submit: bool = False):
    with sync_playwright() as pw:
        context = launch_context(pw, headless=headless, use_saved_state=True)
        # Enable tracing to debug if needed
        context.tracing.start(screenshots=True, snapshots=True, sources=True)

        page = context.new_page()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)

        try:
            ensure_session(page, context)
            open_products_table(page)
            result = scrape_table(page)
            export_json(result.rows, OUTPUT_JSON)

            if auto_submit:
                submit_repo_url(page, GITHUB_REPO_URL)

        except Exception as e:
            # Graceful diagnostics
            ts = int(time.time())
            png = f"error_{ts}.png"
            page.screenshot(path=png, full_page=True)
            trace = f"trace_{ts}.zip"
            context.tracing.stop(path=trace)
            print(f"[ERROR] {e}\nSaved screenshot: {png}\nSaved trace: {trace}")
            raise
        else:
            # Stop trace on success too (optional)
            trace = f"trace_success.zip"
            context.tracing.stop(path=trace)
            print(f"Saved trace: {trace}")
        finally:
            context.close()

if __name__ == "__main__":
    # Change as needed:
    # main(headless=False, auto_submit=True)
    main(headless=True, auto_submit=False)
