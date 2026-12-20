# scraper.py — shared scraping, filtering, and Telegram utilities

import logging
import shutil
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager
from pandas import DataFrame
from dotenv import load_dotenv
from memory_log import log_memory_after
import os
import json
import time
import requests

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_STORE_ID = ""  # set via /store command in the bot or in users.json
USERS_FILE = os.path.join(os.path.dirname(__file__), "users.json")
TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DATABASE_URL = os.environ.get("DATABASE_URL")


# -----------------------------------------------------
# USER MANAGEMENT — Postgres when DATABASE_URL is set,
# falls back to users.json for local development
# -----------------------------------------------------
def _get_db():
    import psycopg2
    return psycopg2.connect(DATABASE_URL)


def init_db():
    """Create the users table if it doesn't exist. Called once on bot startup."""
    if not DATABASE_URL:
        return
    import psycopg2
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    chat_id TEXT PRIMARY KEY,
                    data JSONB NOT NULL
                )
            """)
        conn.commit()


def load_users():
    if DATABASE_URL:
        import psycopg2.extras
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT chat_id, data FROM users")
                rows = cur.fetchall()
        return {row[0]: row[1] for row in rows}
    else:
        if os.path.exists(USERS_FILE):
            with open(USERS_FILE) as f:
                return json.load(f)
        return {}


def save_users(users):
    if DATABASE_URL:
        import psycopg2.extras
        with _get_db() as conn:
            with conn.cursor() as cur:
                # Remove users that were deleted (e.g. /confirmstop)
                if users:
                    cur.execute(
                        "DELETE FROM users WHERE chat_id != ALL(%s)",
                        (list(users.keys()),)
                    )
                else:
                    cur.execute("DELETE FROM users")
                # Upsert all current users
                for chat_id, data in users.items():
                    cur.execute(
                        """
                        INSERT INTO users (chat_id, data) VALUES (%s, %s)
                        ON CONFLICT (chat_id) DO UPDATE SET data = EXCLUDED.data
                        """,
                        (chat_id, psycopg2.extras.Json(data))
                    )
            conn.commit()
    else:
        with open(USERS_FILE, "w") as f:
            json.dump(users, f, indent=2)


# -----------------------------------------------------
# TELEGRAM
# -----------------------------------------------------
TELEGRAM_TIMEOUT = (10, 30)          # seconds to connect, seconds to wait for a reply
TELEGRAM_RETRY_DELAYS = (2, 5, 15)   # pauses before the 2nd, 3rd and 4th attempt
STOP_AFTER_FAILURES = 3              # stop a user's list after this many failures in a row


def _redact(text):
    # Request errors can include the URL, which contains the bot token
    return str(text).replace(TELEGRAM_TOKEN, "<token>")


def send_telegram(chat_id, message_text):
    """Send one message. Retries network errors, rate limits and Telegram
    server errors; never raises. Returns True if Telegram accepted it."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    attempts = len(TELEGRAM_RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        wait = None
        try:
            response = requests.post(url, json={"chat_id": chat_id, "text": message_text},
                                     timeout=TELEGRAM_TIMEOUT)
        except requests.RequestException as e:
            problem = _redact(e)
        else:
            if response.ok:
                return True
            problem = f"HTTP {response.status_code}: {_redact(response.text[:200])}"
            if response.status_code == 429:  # too many messages: Telegram says how long to wait
                try:
                    wait = min(int(response.json()["parameters"]["retry_after"]), 60)
                except (ValueError, KeyError, TypeError):
                    pass
            elif response.status_code < 500:
                # e.g. the user blocked the bot: trying again won't help
                logger.warning(f"Telegram rejected a message to {chat_id}: {problem}")
                return False
        if attempt == attempts:
            break
        if wait is None:
            wait = TELEGRAM_RETRY_DELAYS[attempt - 1]
        logger.warning(f"Telegram send to {chat_id} failed (attempt {attempt} of {attempts}), "
                       f"retrying in {wait}s: {problem}")
        time.sleep(wait)
    logger.warning(f"Giving up on a Telegram message to {chat_id}: {problem}")
    return False


# -----------------------------------------------------
# SCRAPER
# -----------------------------------------------------
@log_memory_after
def get_bogo_deals(store_id=DEFAULT_STORE_ID):
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)

    # On Linux (Railway), find Chromium automatically; on Windows webdriver-manager handles it
    chrome_bin = (
        os.environ.get("CHROME_BIN")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    if chrome_bin:
        options.binary_location = chrome_bin

    # Use system chromedriver if available (Railway/Docker), otherwise download via webdriver-manager
    chromedriver_path = (
        os.environ.get("CHROMEDRIVER_PATH")
        or shutil.which("chromedriver")
    )
    service = Service(chromedriver_path) if chromedriver_path else Service(ChromeDriverManager().install())

    driver = webdriver.Chrome(service=service, options=options)

    url = f"https://www.publix.com/savings/weekly-ad/bogo/?storeId={store_id}"
    driver.get(url)

    try:
        WebDriverWait(driver, 40).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "div[data-qa-automation='p-card'][id^='bogo-']"))
        )

        seen = set()
        stagnant = 0
        max_stagnant = 5
        results = []

        while True:
            bogo_cards = driver.find_elements(By.CSS_SELECTOR, "div[data-qa-automation='p-card'][id^='bogo-']")
            new_found = 0

            for card in bogo_cards:
                try:
                    product = card.find_element(By.CSS_SELECTOR, "div[data-qa-automation='prod-title']").text.strip()
                except:
                    continue

                if not product or product in seen:
                    continue
                seen.add(product)
                new_found += 1

                try:
                    offer = card.find_element(By.CSS_SELECTOR, "[class*='p-savings-badge__text'] span").text.strip()
                except:
                    offer = ""

                try:
                    valid = card.find_element(By.CSS_SELECTOR, "[class*='valid-dates']").text.strip()
                    valid = valid.replace("Valid ", "")
                except:
                    valid = ""

                results.append({
                    "Product": product,
                    "Deal": offer,
                    "Validity": valid
                })

            logger.info(f"Collected {len(results)} items so far...")

            driver.execute_script("window.scrollBy(0, window.innerHeight);")
            time.sleep(3)

            if new_found == 0:
                stagnant += 1
                if stagnant >= max_stagnant:
                    break
            else:
                stagnant = 0

    finally:
        driver.quit()

    if not results:
        logger.warning("Scraper returned 0 items — page may not have loaded correctly.")
        return DataFrame(columns=["Product", "Deal", "Validity"])
    return DataFrame(results)


# -----------------------------------------------------
# FILTER LOGIC
# -----------------------------------------------------
def passes_special_filters(product):
    p = product.lower()
    if "kellogg" in p and "cereal" not in p:
        return False
    if "popcorn" in p and any(x in p for x in ["shrimp", "chicken", "popcorners"]):
        return False
    if "pasta" in p and "bowl" in p:
        return False
    if "bertolli" in p and "sauce" not in p:
        return False
    return True


def find_matching_deals(df, keywords):
    if df.empty or "Product" not in df.columns:
        return DataFrame(columns=["Product", "Deal", "Validity"])

    filtered = []
    seen_products = set()

    for keyword in keywords:
        matched = df[df["Product"].str.contains(keyword, case=False, na=False)].values.tolist()
        for row in matched:
            product, deal, validity = row
            if product in seen_products:
                continue
            if not passes_special_filters(product):
                continue
            seen_products.add(product)
            filtered.append(row)

    if not filtered:
        return DataFrame(columns=["Product", "Deal", "Validity"])

    df2 = DataFrame(filtered, columns=["Product", "Deal", "Validity"])
    df2 = df2.groupby("Product").agg({
        "Deal": " | ".join,
        "Validity": " | ".join,
    }).reset_index()

    return df2


# -----------------------------------------------------
# SEND DEALS TO A SINGLE USER
# -----------------------------------------------------
def send_deals_to_user(chat_id, name, df_filtered):
    """Send the deals one message at a time. A message that fails is skipped;
    after several failures in a row the rest are not attempted.
    Returns True if every message was sent."""
    if df_filtered.empty:
        return send_telegram(chat_id, f"🛒 No matching Publix BOGO deals for you this week, {name}.")

    header = f"🛒 Publix BOGO Deals for you this week, {name}!\n{'─' * 28}"
    deals = [f"📦 {row['Product']}\n💰 {row['Deal']}\n📅 {row['Validity']}"
             for _, row in df_filtered.iterrows()]

    unsent = in_a_row = 0
    for i, msg in enumerate([header] + deals):
        if send_telegram(chat_id, msg):
            in_a_row = 0
        else:
            unsent += 1
            in_a_row += 1
            if in_a_row >= STOP_AFTER_FAILURES:
                unsent += len(deals) - i  # the ones after this won't be tried
                logger.warning(f"Stopped sending deals to {name}: {in_a_row} failures in a row")
                break
        time.sleep(0.5 if i == 0 else 1)

    if unsent:
        logger.warning(f"{unsent} of {len(deals) + 1} messages to {name} were not sent")
    return unsent == 0
