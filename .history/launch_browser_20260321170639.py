"""
Launch Swiggy Instamart with Selenium (non-headless).

Debugging:
  python3 launch_browser.py --breakpoint   # breakpoint() at start of main()
  Add breakpoint() anywhere in this file to stop there when that line runs.
  PYTHONBREAKPOINT=0          # skip all breakpoint() calls
  PYTHONBREAKPOINT=ipdb.set_trace  # use ipdb if installed
"""

import argparse
import random
import time
import traceback
import json
from urllib.request import urlopen

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

COOKIE_READY_WAIT_SECONDS = 15
COOKIE_READY_POLL_INTERVAL_SECONDS = 0.8
REQUIRED_SESSION_COOKIE_NAMES = ("deviceId", "tid", "sid")


def get_current_lat_lng() -> tuple[float, float]:
    """Best-effort current location via IP geolocation."""
    fallback = (12.9716, 77.5946)
    try:
        with urlopen("https://ipapi.co/json/", timeout=8) as response:
            data = json.loads(response.read().decode("utf-8"))
        lat = float(data["latitude"])
        lng = float(data["longitude"])
        print(f"[*] Using current location: lat={lat}, lng={lng}")
        # return lat, lng
        return fallback
    except Exception as exc:
        print(f"[WARNING] Could not detect current location ({exc}); using fallback.")
        return fallback


def poll_required_cookie_header(driver: webdriver.Chrome, wait_seconds: float) -> str:
    """Poll CDP cookies until required Instamart session cookies are present."""
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        all_cookies = driver.execute_cdp_cmd("Network.getAllCookies", {})
        full_cookie_list = all_cookies.get("cookies", [])

        present_names = {c.get("name") for c in full_cookie_list if isinstance(c, dict)}
        if all(name in present_names for name in REQUIRED_SESSION_COOKIE_NAMES):
            # Exclude NID so valid Instamart cookie output is cleaner.
            cookie_list_local = [c for c in full_cookie_list if c.get("name") != "NID"]
            return "; ".join([f"{c['name']}={c['value']}" for c in cookie_list_local])

        time.sleep(COOKIE_READY_POLL_INTERVAL_SECONDS)

    return ""


def clear_geolocation_override(driver: webdriver.Chrome) -> None:
    """Remove CDP geolocation override (browser falls back to real / default location)."""
    try:
        driver.execute_cdp_cmd("Emulation.clearGeolocationOverride", {})
        print("[*] Geolocation override reset (cleared).")
    except Exception as exc:
        print(f"[WARNING] Could not clear geolocation override: {exc}")


def hard_reload_and_clear_cache(driver: webdriver.Chrome) -> None:
    """Hard reload and clear browser cache/cookies before quit."""
    try:
        print("[*] Performing hard reload (ignore cache)...")
        driver.execute_cdp_cmd("Page.reload", {"ignoreCache": True})
        WebDriverWait(driver, 20).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
    except Exception as exc:
        print(f"[WARNING] Hard reload failed: {exc}")

    try:
        print("[*] Clearing browser cache and cookies...")
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        try:
            driver.delete_all_cookies()
        except Exception:
            pass
        driver.execute_script(
            """
            try { localStorage.clear(); } catch (e) {}
            try { sessionStorage.clear(); } catch (e) {}
            """
        )
        print("[*] Browser cache/cookies cleared.")
    except Exception as exc:
        print(f"[WARNING] Cache cleanup failed: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch Swiggy Instamart with Selenium.")
    parser.add_argument(
        "--breakpoint",
        action="store_true",
        help="Call breakpoint() at start of main (uses pdb by default; set PYTHONBREAKPOINT to customize).",
    )
    parser.add_argument(
        "--pdb",
        action="store_true",
        help="Same as --breakpoint (alias).",
    )
    args = parser.parse_args()

    if args.breakpoint or args.pdb:
        print(
            "[*] breakpoint(): opens the debugger. Continue with 'c', next 'n', step 's', quit 'q'. "
            "Disable with PYTHONBREAKPOINT=0 env var."
        )
        breakpoint()

    base_url = "https://www.swiggy.com/instamart"
    store_lat, store_lng = get_current_lat_lng()
    print(f"[*] Using store location: lat={store_lat}, lng={store_lng}")
    max_wait_time = 20

    options = Options()
    options.add_argument("--start-maximized")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    driver = None

    try:
        print("[1/4] Starting Chrome WebDriver...")
        driver = webdriver.Chrome(options=options)
        print("[2/4] WebDriver started.")

        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            },
        )
        driver.execute_cdp_cmd(
            "Emulation.setGeolocationOverride",
            {"latitude": float(store_lat), "longitude": float(store_lng), "accuracy": 100},
        )
        driver.execute_cdp_cmd(
            "Browser.grantPermissions",
            {"origin": base_url, "permissions": ["geolocation"]},
        )

        print(f"[3/4] Opening {base_url} ...")
        driver.set_page_load_timeout(60)
        driver.get(base_url)
        WebDriverWait(driver, 20).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        print("[4/4] Browser launched successfully.")
        time.sleep(random.uniform(0, 0.5))

        driver.execute_cdp_cmd(
            "Emulation.setGeolocationOverride",
            {
                "latitude": float(store_lat),
                "longitude": float(store_lng),
                "accuracy": 100,
            },
        )

        print(f"[*] Waiting for 'Share location' button (max {max_wait_time}s)...")
        wait = WebDriverWait(driver, max_wait_time)
        location_button_locator = (By.CSS_SELECTOR, "div[data-testid='set-gps-button']")

        try:
            location_button = wait.until(EC.element_to_be_clickable(location_button_locator))
            print("[*] 'Share location' button found and is clickable.")
            time.sleep(random.uniform(0.5, 1.2))
            location_button.click()
            print("[*] Clicked 'Share location'.")
            time.sleep(random.uniform(1.0, 2.0))
        except TimeoutException:
            print("[*] 'Share location' button did not appear. Continuing.")

        driver.execute_script("window.scrollBy(0, 350);")
        print("Scrolled down 350 pixels")
        time.sleep(random.uniform(0, 0.8))
        driver.execute_script("window.scrollBy(0, -180);")
        print("Scrolled up 180 pixels")
        time.sleep(random.uniform(0, 0.6))

        # Focus the page again
        driver.execute_script("document.hasFocus() ? null : window.focus();")
        time.sleep(random.uniform(0.2, 0.5))

        print("[*] Extracting cookies with CDP...")
        cookie_header = poll_required_cookie_header(driver, COOKIE_READY_WAIT_SECONDS)
        if cookie_header:
            print("[*] Extracted cookie header:")
            print(cookie_header)
        else:
            print(
                f"[WARNING] Required cookies not found within {COOKIE_READY_WAIT_SECONDS}s "
                f"(needs: {', '.join(REQUIRED_SESSION_COOKIE_NAMES)})"
            )

        # After location flow + cookie snapshot, clear synthetic lat/lng from CDP.
        clear_geolocation_override(driver)

        input("Instamart is open. Press Enter to close the browser...")
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if driver:
            hard_reload_and_clear_cache(driver)
            driver.quit()
            print("[*] Browser closed.")


if __name__ == "__main__":
    main()
