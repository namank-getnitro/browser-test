"""
Launch Swiggy Instamart with Selenium (non-headless).

Multiple browsers: each session opens Chrome, runs the same flow, extracts cookies,
then closes. Next session starts a fresh browser.

  python3 launch_browser.py -n 3              # 3 browsers back-to-back, no Enter between
  python3 launch_browser.py -n 3 --interactive  # pause with Enter before each close
  python3 launch_browser.py -n 3 --delay 5    # 5s gap between sessions
  python3 launch_browser.py -n 4 --parallel   # 4 visible Chromes at once (heavy)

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
import os
import shutil
import tempfile
import zipfile
import math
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


def load_proxies_file(path: str) -> List[Tuple[str, str, str, str]]:
    """Load proxies from file lines: username:password:host:port."""
    proxies: List[Tuple[str, str, str, str]] = []
    if not os.path.exists(path):
        return proxies
    with open(path, "r", encoding="utf-8") as f:
        for raw in f.readlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(":")
            if len(parts) != 4:
                print(f"[WARNING] Skipping invalid proxy line (expected u:p:h:port): {line}")
                continue
            username, password, host, port = parts
            proxies.append((username, password, host, port))
    return proxies


def get_proxy_extension_zip(
    *, proxy_host: str, proxy_port: str, proxy_user: str, proxy_pass: str, temp_dir: str
) -> str:
    """Create a temporary Chrome extension ZIP to set proxy + auth (Manifest v2)."""
    manifest_json = """
{
  "version": "1.0.0",
  "manifest_version": 2,
  "name": "Chrome Proxy Auth",
  "permissions": ["proxy", "tabs", "unlimitedStorage", "storage", "<all_urls>", "webRequest", "webRequestBlocking"],
  "background": { "scripts": ["background.js"] },
  "minimum_chrome_version": "22.0.0"
}
""".strip()

    background_js = (
        """
var config = {
  mode: "fixed_servers",
  rules: {
    singleProxy: { scheme: "http", host: "%(host)s", port: parseInt(%(port)s) },
    bypassList: ["localhost"]
  }
};
chrome.proxy.settings.set({value: config, scope: "regular"}, function() {});
function callbackFn(details) {
  return { authCredentials: { username: "%(user)s", password: "%(pass)s" } };
}
chrome.webRequest.onAuthRequired.addListener(
  callbackFn,
  {urls: ["<all_urls>"]},
  ["blocking"]
);
"""
        % {"host": proxy_host, "port": proxy_port, "user": proxy_user, "pass": proxy_pass}
    ).strip()

    extension_path = os.path.join(temp_dir, "proxy_auth_extension.zip")
    with zipfile.ZipFile(extension_path, "w", zipfile.ZIP_DEFLATED) as zp:
        zp.writestr("manifest.json", manifest_json)
        zp.writestr("background.js", background_js)
    return extension_path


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


def jitter_lat_lng(
    base_lat: float, base_lng: float, *, radius_meters: float, rng: random.Random
) -> Tuple[float, float]:
    """Return a random point within radius (meters) around base lat/lng."""
    if radius_meters <= 0:
        return base_lat, base_lng

    # Uniformly distributed in a circle.
    r = radius_meters * math.sqrt(rng.random())
    theta = 2.0 * math.pi * rng.random()
    dx = r * math.cos(theta)  # meters east
    dy = r * math.sin(theta)  # meters north

    meters_per_deg_lat = 111_320.0
    meters_per_deg_lng = meters_per_deg_lat * max(0.2, math.cos(math.radians(base_lat)))

    lat = base_lat + (dy / meters_per_deg_lat)
    lng = base_lng + (dx / meters_per_deg_lng)
    return lat, lng


# Rough India bounding box (keeps coords on mainland+NE; excludes far offshore).
INDIA_LAT_MIN = 8.0
INDIA_LAT_MAX = 37.5
INDIA_LNG_MIN = 68.0
INDIA_LNG_MAX = 97.5

# Optional “more realistic” seed cities (lat, lng). We’ll pick one and jitter around it.
INDIA_CITIES: List[Tuple[float, float]] = [
    (28.6139, 77.2090),  # Delhi
    (19.0760, 72.8777),  # Mumbai
    (12.9716, 77.5946),  # Bengaluru
    (13.0827, 80.2707),  # Chennai
    (22.5726, 88.3639),  # Kolkata
    (17.3850, 78.4867),  # Hyderabad
    (18.5204, 73.8567),  # Pune
    (23.0225, 72.5714),  # Ahmedabad
]


def random_india_lat_lng(*, rng: random.Random) -> Tuple[float, float]:
    """Uniform random point in an India-ish bounding box."""
    lat = rng.uniform(INDIA_LAT_MIN, INDIA_LAT_MAX)
    lng = rng.uniform(INDIA_LNG_MIN, INDIA_LNG_MAX)
    return lat, lng


def session_lat_lng_india(*, session_num: int, jitter_meters: float) -> Tuple[float, float]:
    """Pick a session-specific India coordinate (city-biased) + jitter."""
    rng = random.Random(time.time_ns() + (session_num * 99991))
    # 70% choose a major city seed, 30% anywhere in India bbox.
    if rng.random() < 0.7:
        base_lat, base_lng = rng.choice(INDIA_CITIES)
    else:
        base_lat, base_lng = random_india_lat_lng(rng=rng)
    lat, lng = jitter_lat_lng(base_lat, base_lng, radius_meters=jitter_meters, rng=rng)
    return lat, lng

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


def build_chrome_options(
    *,
    proxy: Optional[Tuple[str, str, str, str]] = None,
    profile_dir: Optional[str] = None,
    detach: bool = False,
) -> Options:
    options = Options()
    options.add_argument("--start-maximized")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    if detach:
        # Keep Chrome open even if WebDriver/ChromeDriver exits.
        options.add_experimental_option("detach", True)

    if profile_dir:
        options.add_argument(f"--user-data-dir={profile_dir}")

    if proxy:
        user, pw, host, port = proxy
        # Use extension for authenticated proxy (most stable for Selenium).
        ext_zip = get_proxy_extension_zip(
            proxy_host=host,
            proxy_port=port,
            proxy_user=user,
            proxy_pass=pw,
            temp_dir=profile_dir or tempfile.mkdtemp(prefix="chrome_proxy_"),
        )
        options.add_extension(ext_zip)
        print(f"[*] Proxy enabled: {host}:{port} (auth user={user})")

    return options


def run_single_instamart_session(
    *,
    session_num: int,
    total_sessions: int,
    store_lat: float,
    store_lng: float,
    geo_jitter_meters: float,
    base_url: str,
    max_wait_time: int,
    wait_for_enter: bool,
    proxy: Optional[Tuple[str, str, str, str]] = None,
    auto_close: bool = False,
) -> str:
    """
    One browser: open Instamart, location flow, extract cookies, clear geo override, quit.
    Returns cookie header string (may be empty if required cookies never appeared).
    """
    sep = "=" * 60
    print(f"\n{sep}\n[*] Browser session {session_num}/{total_sessions}\n{sep}\n")

    # Per-session unique lat/lng in India (city-biased) so every browser gets a different location.
    store_lat, store_lng = session_lat_lng_india(
        session_num=session_num,
        jitter_meters=geo_jitter_meters,
    )
    print(
        f"[*] Session {session_num}: using lat={store_lat:.6f}, lng={store_lng:.6f} "
        f"(jitter_radius_m={geo_jitter_meters})"
    )

    profile_dir = None
    if proxy:
        profile_dir = tempfile.mkdtemp(prefix=f"chrome_proxy_profile_{session_num}_")
    options = build_chrome_options(
        proxy=proxy,
        profile_dir=profile_dir,
        detach=not auto_close,
    )
    driver: Optional[webdriver.Chrome] = None
    cookie_header = ""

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
                f"[Session {session_num}/{total_sessions}] Instamart open. "
                "Press Enter to close this browser..."
            )
    except Exception as exc:
        print(f"[ERROR] Session {session_num}: {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if driver:
            if auto_close:
                # hard_reload_and_clear_cache(driver)
                driver.quit()
                print(f"[*] Session {session_num}: browser closed.")
            else:
                print(
                    f"[*] Session {session_num}: leaving browser OPEN. "
                    f"(auto-close disabled; close manually when done)"
                )

        # Only delete the profile dir if we also closed the browser.
        if auto_close and profile_dir and os.path.exists(profile_dir):
            try:
                shutil.rmtree(profile_dir)
                print(f"[*] Session {session_num}: cleaned proxy profile dir.")
            except Exception as exc:
                print(f"[WARNING] Could not remove profile dir {profile_dir}: {exc}")

    return cookie_header


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch Swiggy Instamart with Selenium.")
    parser.add_argument(
        "-n",
        "--browsers",
        type=int,
        default=1,
        metavar="N",
        help="Number of sequential browser sessions (each: open → flow → extract cookies → close). Default: 1",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        metavar="SEC",
        help="Seconds to wait between closing one browser and starting the next. Default: 2",
    )
    parser.add_argument(
        "--geo-jitter-meters",
        type=float,
        default=75.0,
        metavar="M",
        help="Randomize (unique) lat/lng per session within this radius (meters). Default: 75",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="After each session, wait for Enter before closing that browser (useful with -n > 1).",
    )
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
        help="Cap concurrent browsers (default: same as -n). Use with --parallel.",
    )
    parser.add_argument(
        "--auto-close",
        action="store_true",
        help="Close each browser at end (quit driver + cleanup profile dir). Default: leave browser open.",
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

    proxies_path = os.path.join(os.path.dirname(__file__), "proxies.txt")
    proxies = load_proxies_file(proxies_path)
    if proxies:
        print(f"[*] Loaded {len(proxies)} proxies from {proxies_path}")
    else:
        print(f"[*] No proxies loaded (missing/empty): {proxies_path}")

    if args.parallel:
        wait_for_enter = False
    elif args.interactive:
        wait_for_enter = True
    elif args.browsers == 1:
        wait_for_enter = True
    else:
        wait_for_enter = False

    results: List[Tuple[int, str]] = []

    def _one_session(i: int) -> Tuple[int, str]:
        proxy = proxies[(i - 1) % len(proxies)] if proxies else None
        ck = run_single_instamart_session(
            session_num=i,
            total_sessions=args.browsers,
            store_lat=store_lat,
            store_lng=store_lng,
            geo_jitter_meters=float(args.geo_jitter_meters),
            base_url=base_url,
            max_wait_time=max_wait_time,
            wait_for_enter=wait_for_enter,
            proxy=proxy,
            auto_close=bool(args.auto_close),
        )
        return i, ck

    if args.parallel:
        cap = args.max_workers if args.max_workers is not None else args.browsers
        max_workers = max(1, min(cap, args.browsers))
        print(
            f"[*] Parallel mode: {args.browsers} visible session(s), "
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
                print(f"\n[*] Waiting {args.delay}s before next browser...\n")
                time.sleep(args.delay)

    print("\n" + "=" * 60)
    print("[*] All sessions finished. Summary:")
    for num, ck in results:
        preview = (ck[:120] + "…") if len(ck) > 120 else (ck or "(empty)")
        print(f"  Session {num}: {preview}")
    print("=" * 60)


if __name__ == "__main__":
    main()
