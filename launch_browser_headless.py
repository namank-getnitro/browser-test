"""
Launch Swiggy Instamart with Selenium in **headless** Chrome.

Same flow as launch_browser.py (geo, Instamart, Share location, cookie extract, cleanup),
but no visible window. Uses --headless=new and a fixed window size; spoofs UA to drop
"HeadlessChrome" from the default headless user agent.

  python3 launch_browser_headless.py -n 2
  python3 launch_browser_headless.py -n 4 --parallel   # 4 headless Chromes at the same time
  python3 launch_browser_headless.py -n 1 --interactive   # rare: pause before quit
"""

import argparse
import random
import time
import traceback
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Tuple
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


def get_current_lat_lng() -> Tuple[float, float]:
    """Best-effort current location via IP geolocation."""
    fallback = (12.9716, 77.5946)
    try:
        with urlopen("https://ipapi.co/json/", timeout=8) as response:
            data = json.loads(response.read().decode("utf-8"))
        lat = float(data["latitude"])
        lng = float(data["longitude"])
        print(f"[*] Using current location: lat={lat}, lng={lng}")
        return lat, lng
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
            cookie_list_local = [c for c in full_cookie_list if c.get("name") != "NID"]
            return "; ".join([f"{c['name']}={c['value']}" for c in cookie_list_local])

        time.sleep(COOKIE_READY_POLL_INTERVAL_SECONDS)

    return ""


def clear_geolocation_override(driver: webdriver.Chrome) -> None:
    try:
        
        driver.execute_cdp_cmd("Emulation.clearGeolocationOverride", {})
        print("[*] Geolocation override reset (cleared).")
    except Exception as exc:
        print(f"[WARNING] Could not clear geolocation override: {exc}")


def hard_reload_and_clear_cache(driver: webdriver.Chrome) -> None:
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


def build_chrome_options_headless() -> Options:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    return options


def run_single_instamart_session_headless(
    *,
    session_num: int,
    total_sessions: int,
    store_lat: float,
    store_lng: float,
    base_url: str,
    max_wait_time: int,
    wait_for_enter: bool,
) -> str:
    sep = "=" * 60
    print(f"\n{sep}\n[*] Headless session {session_num}/{total_sessions}\n{sep}\n")

    options = build_chrome_options_headless()
    driver: Optional[webdriver.Chrome] = None
    cookie_header = ""

    try:
        print("[1/4] Starting headless Chrome...")
        driver = webdriver.Chrome(options=options)
        print("[2/4] WebDriver started (headless).")

        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            },
        )

        # Reduce obvious headless fingerprint in UA
        try:
            original_ua = driver.execute_script("return navigator.userAgent")
            spoofed_ua = original_ua.replace("HeadlessChrome", "Chrome")
            driver.execute_cdp_cmd("Network.setUserAgentOverride", {"userAgent": spoofed_ua})
            print(f"[*] User-Agent adjusted (headless → Chrome string).")
        except Exception as exc:
            print(f"[WARNING] UA override skipped: {exc}")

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
        print("[4/4] Page loaded.")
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
        time.sleep(random.uniform(0, 0.8))
        driver.execute_script("window.scrollBy(0, -180);")
        time.sleep(random.uniform(0, 0.6))
        driver.execute_script("document.hasFocus() ? null : window.focus();")
        time.sleep(random.uniform(0.2, 0.5))

        print("[*] Extracting cookies with CDP...")
        cookie_header = poll_required_cookie_header(driver, COOKIE_READY_WAIT_SECONDS)
        if cookie_header:
            print(f"[*] Session {session_num} — extracted cookie header:")
            print(cookie_header)
        else:
            print(
                f"[WARNING] Session {session_num}: required cookies not found within "
                f"{COOKIE_READY_WAIT_SECONDS}s (needs: {', '.join(REQUIRED_SESSION_COOKIE_NAMES)})"
            )

        # clear_geolocation_override(driver)

        if wait_for_enter:
            input(
                f"[Session {session_num}/{total_sessions}] Headless run paused. "
                "Press Enter to close this session..."
            )
    except Exception as exc:
        print(f"[ERROR] Session {session_num}: {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if driver:
            # hard_reload_and_clear_cache(driver)
            driver.quit()
            print(f"[*] Session {session_num}: browser closed.")

    return cookie_header


def main() -> None:
    parser = argparse.ArgumentParser(description="Swiggy Instamart — headless Selenium.")
    parser.add_argument(
        "-n",
        "--browsers",
        type=int,
        default=1,
        metavar="N",
        help="Sequential headless sessions. Default: 1",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        metavar="SEC",
        help="Seconds between sessions. Default: 2",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Wait for Enter before closing each session.",
    )
    parser.add_argument(
        "--parallel",
        action="store_true",
        help="Run all N browsers at the same time (thread pool; one Chrome per thread).",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        metavar="W",
        help="Cap concurrent browsers (default: same as -n). Use with --parallel to avoid overloading RAM/CPU.",
    )
    args = parser.parse_args()

    if args.browsers < 1:
        print("[ERROR] --browsers must be >= 1")
        return

    if args.parallel and args.interactive:
        print("[WARNING] --interactive is not supported with --parallel; continuing without stdin pause.")
    if args.parallel and args.max_workers is not None and args.max_workers < 1:
        print("[ERROR] --max-workers must be >= 1")
        return

    base_url = "https://www.swiggy.com/instamart"
    store_lat, store_lng = get_current_lat_lng()
    print(f"[*] Using store location: lat={store_lat}, lng={store_lng}")
    max_wait_time = 20

    wait_for_enter = bool(args.interactive) and not args.parallel

    results: List[Tuple[int, str]] = []

    def _one_session(i: int) -> Tuple[int, str]:
        ck = run_single_instamart_session_headless(
            session_num=i,
            total_sessions=args.browsers,
            store_lat=store_lat,
            store_lng=store_lng,
            base_url=base_url,
            max_wait_time=max_wait_time,
            wait_for_enter=wait_for_enter,
        )
        return i, ck

    if args.parallel:
        cap = args.max_workers if args.max_workers is not None else args.browsers
        max_workers = max(1, min(cap, args.browsers))
        print(
            f"[*] Parallel mode: {args.browsers} session(s), "
            f"up to {max_workers} concurrent (logs may interleave)."
        )
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_sid = {
                pool.submit(_one_session, i): i for i in range(1, args.browsers + 1)
            }
            for fut in as_completed(future_to_sid):
                sid = future_to_sid[fut]
                try:
                    results.append(fut.result())
                except Exception as exc:
                    print(f"[ERROR] Session {sid} crashed: {exc}")
                    traceback.print_exc()
                    results.append((sid, ""))
        results.sort(key=lambda t: t[0])
    else:
        for i in range(1, args.browsers + 1):
            results.append(_one_session(i))
            if i < args.browsers:
                pass
                # print(f"\n[*] Waiting {args.delay}s before next session...\n")
                # time.sleep(args.delay)

    print("\n" + "=" * 60)
    print("[*] All headless sessions finished. Summary:")
    for num, ck in results:
        preview = (ck[:120] + "…") if len(ck) > 120 else (ck or "(empty)")
        print(f"  Session {num}: {preview}")
    print("=" * 60)


if __name__ == "__main__":
    main()
