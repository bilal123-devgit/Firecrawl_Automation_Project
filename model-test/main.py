"""Firecrawl multi-model x multi-website benchmark (single-file script).

Place at: firecrawl/model-test/main.py
Run: python main.py

Each model runs against each URL. One CSV row is persisted after EVERY attempt,
and full Firecrawl responses are saved in responses/<run_id>.json.

Requirements: Python 3.9+, Docker Compose, running Firecrawl dependencies.
No external Python packages.

WARNING: This script temporarily changes MODEL_NAME in firecrawl/.env and
recreates the Firecrawl API service for each model. It saves/restores the
original .env in finally; do not run other model tests concurrently.
"""
import csv
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urljoin, urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ENV_PATH = ROOT / ".env"
BACKUP_PATH = ROOT / ".env.benchmark-backup"
API_ROOT = "http://127.0.0.1:3002"
API_URL = API_ROOT + "/v2/scrape"
CSV_PATH = HERE / "results.csv"
RESPONSES_DIR = HERE / "responses"

# ----------------------- EDIT ONLY THIS SECTION -----------------------
WEBSITES = [
    "https://www.ebay.com/sch/i.html?_nkw=cable+ties",
    "https://www.alibaba.com/products/laptops.html?IndexArea=product_en&country=PK&currency=PKR",
    "https://www.jomashop.com/search?q=watch",
    "https://www.chemistwarehouse.com.au/search?query=seed%20oil&contexts=default",
    "https://www.made-in-china.com/productdirectory.do?word=mask&file=&subaction=hunt&style=b&mode=and&code=0&comProvince=nolimit&order=0&isOpenCorrection=1"
]
# MODELS = [
#     "google/gemini-2.5-flash-lite",
#     "openai/gpt-4.1-mini",
#     "qwen/qwen3.5-flash-02-23",
#     "openai/gpt-5-mini",
#     "mistralai/mistral-small-3.2-24b-instruct",
#     "openai/gpt-4o-mini",
#     # "qwen/qwen3-14b",  # Its 40,960-token context can reject large pages.
# ]


MODELS = [    
    "google/gemini-3.1-flash-lite-20260507",
    "google/gemini-2.5-flash",
    "google/gemini-3-flash-preview",
    "google/gemini-2.5-pro",
    "qwen/qwen3-32b",
    "meta-llama/llama-4-scout",
]


REPEATS = 1
PROXY = "basic"
API_READY_TIMEOUT = 180
SCRAPE_TIMEOUT = 420
RESTORE_ORIGINAL_ENV = True
# --------------------- END EDITABLE SECTION ---------------------------

PROMPT = """Extract every distinct product from the supplied product listing/search page.
Return only products for which the page provides a title and a positive price.
For each: title exactly as shown; absolute product URL; numeric min_price and
max_price (same value if only one price); currency code; quantity, unit and
origin only if actually shown, otherwise null; and website_name.
Never invent data; never repeat a product. Return an array named products."""

FIELDS = ["title", "url", "min_price", "max_price", "currency", "quantity", "unit", "website_name", "origin"]
SCHEMA = {
    "type": "object",
    "properties": {"products": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "url": {"type": ["string", "null"]},
            "min_price": {"type": "number"},
            "max_price": {"type": "number"},
            "currency": {"type": ["string", "null"]},
            "quantity": {"type": ["number", "null"]},
            "unit": {"type": ["string", "null"]},
            "website_name": {"type": ["string", "null"]},
            "origin": {"type": ["string", "null"]},
        },
        "required": FIELDS,
        "additionalProperties": False,
    }}},
    "required": ["products"],
    "additionalProperties": False,
}

# Historical approximate USD per 1M input/output tokens; NOT live/provider billing.
MODEL_PRICES = {
    # "google/gemini-2.5-flash-lite": (0.10, 0.40),
    # "openai/gpt-4.1-mini": (0.40, 1.60),
    # "openai/gpt-5-mini": (0.25, 2.00),
    # "openai/gpt-5-nano": (0.05, 0.40),
    # "mistralai/mistral-small-3.2-24b-instruct": (0.15, 0.60),
    # "qwen/qwen3-14b": (0.12, 0.24),

    "mistralai/mistral-nemo": (0.01656, 0.0216),
    "openai/gpt-5-nano": (0.05, 0.40),
    "qwen/qwen3-32b": (0.08, 0.28),
    "meta-llama/llama-4-scout": (0.10, 0.30),
    "google/gemini-2.5-flash-lite": (0.10, 0.40),
    "google/gemini-3.1-flash-lite-20260507": (0.25, 1.50),
    "google/gemini-2.5-flash": (0.30, 2.50),
    "google/gemini-3-flash-preview": (0.50, 3.00),
    "google/gemini-2.5-pro": (1.25, 10.00),
}

CSV_COLUMNS = [
    "timestamp", "run_id", "website", "url", "model", "effective_model",
    "proxy", "http_status", "html_quality_pct", "total_products", "valid_products",
    "duplicate_products", "schema_valid",
    *[field + "_pct" for field in FIELDS],
    "overall_schema_pct", "title_evidence_pct", "price_evidence_pct",
    "execution_seconds", "estimated_cost_usd", "error", "response_file",
]


def run_command(args, timeout=120):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "Command failed")[-1400:])
    return result.stdout.strip()


def set_env_model(model):
    if not ENV_PATH.exists():
        raise FileNotFoundError(f"Missing {ENV_PATH}")
    src = ENV_PATH.read_text(encoding="utf-8-sig")
    if re.search(r"^\s*MODEL_NAME\s*=", src, re.MULTILINE):
        src = re.sub(r"^\s*MODEL_NAME\s*=.*$", "MODEL_NAME=" + model, src,
                     count=1, flags=re.MULTILINE)
    else:
        src += "\nMODEL_NAME=" + model + "\n"
    ENV_PATH.write_text(src, encoding="utf-8")


def wait_ready():
    deadline = time.monotonic() + API_READY_TIMEOUT
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(API_ROOT + "/", timeout=4) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError, TimeoutError):
            pass
        time.sleep(2)
    raise TimeoutError(f"Firecrawl API did not become ready within {API_READY_TIMEOUT}s")


def switch_model(model):
    set_env_model(model)
    # Recreate API because the service reads MODEL_NAME at startup.
    print(f"  Switching Firecrawl API to {model} ...", flush=True)
    run_command(["docker", "compose", "up", "-d", "--force-recreate", "api"], timeout=240)
    wait_ready()
    actual = run_command(["docker", "compose", "exec", "-T", "api", "printenv", "MODEL_NAME"], timeout=20)
    if actual != model:
        raise RuntimeError(f"Container MODEL_NAME={actual!r}; expected {model!r}. Check compose env configuration.")
    return actual


def get_scrape(url):
    payload = {
        "url": url,
        "proxy": PROXY,
        "formats": ["html", "markdown", {"type": "json", "prompt": PROMPT, "schema": SCHEMA}],
    }
    request = urllib.request.Request(API_URL, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=SCRAPE_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def missing(value):
    return value is None or (isinstance(value, str) and not value.strip())


def number(value):
    if isinstance(value, bool) or missing(value):
        return None
    try:
        x = Decimal(str(value))
        return x if x.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def normalized(s):
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def html_quality(html, markdown, status):
    """Four heuristic checks. Not HTML accuracy and not proof of valid listings."""
    if not html and not markdown:
        return None
    text = (html or markdown).lower()
    blocked_signals = ("captcha", "verify you are human", "access denied", "cloudflare challenge",
                       "unusual traffic", "robot check", "enable javascript to continue")
    checks = [
        status is not None and 200 <= status < 300,
        len(text) >= 1500,
        not any(signal in text for signal in blocked_signals),
        bool(re.search(r"(?:\$|\b(?:usd|eur|pkr|price|add to cart)\b|[0-9]{2,}[.,][0-9]{2})", text)),
    ]
    return round(sum(checks) / len(checks) * 100, 1)


def evaluate(response, url):
    data = response.get("data") if isinstance(response, dict) else None
    data = data if isinstance(data, dict) else {}
    md = data.get("markdown") or ""
    html = data.get("html") or ""
    metadata = data.get("metadata") or {}
    raw_status = metadata.get("statusCode") if isinstance(metadata, dict) else None
    try:
        status = int(raw_status)
    except (TypeError, ValueError):
        status = None
    output = data.get("json")
    products = output.get("products") if isinstance(output, dict) else None
    valid_shape = (isinstance(output, dict) and isinstance(products, list)
                   and all(isinstance(p, dict) and set(p) == set(FIELDS) for p in products))
    items = products if isinstance(products, list) else []
    fill_counts = {f: 0 for f in FIELDS}
    md_norm = normalized(md)
    evidence_titles = 0
    evidence_prices = 0
    prices_checked = 0
    valid = 0
    dupes = 0
    identities = set()
    for product in items:
        if not isinstance(product, dict):
            continue
        for f in FIELDS:
            if not missing(product.get(f)):
                fill_counts[f] += 1
        title = product.get("title")
        lo = number(product.get("min_price"))
        hi = number(product.get("max_price"))
        raw_url = product.get("url")
        full_url = urljoin(url, raw_url) if isinstance(raw_url, str) and raw_url.strip() else ""
        url_ok = not full_url or urlparse(full_url).scheme in ("http", "https")
        identity = ("url", full_url.split("#")[0].lower()) if full_url else (
            "listing", normalized(title), str(lo), str(hi))
        is_duplicate = identity in identities
        identities.add(identity)
        if is_duplicate:
            dupes += 1
        valid_record = (isinstance(title, str) and bool(title.strip())
                        and lo is not None and hi is not None and 0 < lo <= hi
                        and url_ok and not is_duplicate)
        if valid_record:
            valid += 1
        if isinstance(title, str) and title.strip() and normalized(title) in md_norm:
            evidence_titles += 1
        if lo is not None and lo > 0:
            prices_checked += 1
            price_str = format(lo, "f")
            price_str = price_str.rstrip("0").rstrip(".") if "." in price_str else price_str
            if price_str and price_str in md.replace(",", ""):
                evidence_prices += 1
    count = len(items)
    result = {
        "http_status": status,
        "html_quality_pct": html_quality(html, md, status),
        "total_products": count,
        "valid_products": valid,
        "duplicate_products": dupes,
        # This is a *basic* shape + field presence check, not full JSON Schema validation.
        "schema_valid": bool(valid_shape and all(
            isinstance(p.get("title"), str)
            and number(p.get("min_price")) is not None
            and number(p.get("max_price")) is not None
            for p in items)),
        "overall_schema_pct": round(sum(fill_counts.values()) / (count * len(FIELDS)) * 100, 1) if count else None,
        "title_evidence_pct": round(evidence_titles / count * 100, 1) if count and md else None,
        "price_evidence_pct": round(evidence_prices / prices_checked * 100, 1) if prices_checked and md else None,
    }
    result.update({f + "_pct": round(fill_counts[f] / count * 100, 1) if count else None for f in FIELDS})
    if status is not None and not 200 <= status < 300:
        result["error"] = f"Page status {status}"
    elif response.get("success") is False:
        result["error"] = "Firecrawl success=false"
    elif data.get("warning"):
        result["error"] = str(data["warning"])[:500]
    elif not items:
        result["error"] = "No products returned; check saved response for extraction error"
    est_in = round((len(md) + len(PROMPT) + len(json.dumps(SCHEMA))) / 4)
    est_out = round(len(json.dumps(output, ensure_ascii=False)) / 4) if output is not None else 0
    return result, est_in, est_out


def ensure_csv():
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0:
        with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as f:
            csv.DictWriter(f, fieldnames=CSV_COLUMNS).writeheader()
        return CSV_COLUMNS
    # Preserve previous history, including any old columns from earlier main.py.
    with CSV_PATH.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        old_columns = reader.fieldnames or []
        if all(col in old_columns for col in CSV_COLUMNS):
            return old_columns
        old_rows = list(reader)
    columns = list(dict.fromkeys(old_columns + CSV_COLUMNS))
    temp = CSV_PATH.with_name("results.csv.tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(old_rows)
    os.replace(temp, CSV_PATH)
    return columns


def save_row(row, columns):
    with CSV_PATH.open("a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writerow(row)
        f.flush()
        os.fsync(f.fileno())


def benchmark_one(model, actual_model, url, repeat_index, csv_columns):
    timestamp = datetime.now(timezone.utc)
    run_id = (timestamp.strftime("%Y%m%dT%H%M%S%fZ") + "__"
              + re.sub(r"[^a-zA-Z0-9_-]", "_", model)
              + f"__{repeat_index}")
    row = dict.fromkeys(CSV_COLUMNS)
    row.update(timestamp=timestamp.isoformat(), run_id=run_id,
               website=urlparse(url).hostname, url=url, model=model,
               effective_model=actual_model, proxy=PROXY)
    started = time.monotonic()
    response = None
    try:
        response = get_scrape(url)
        metrics, in_tokens, out_tokens = evaluate(response, url)
        row.update(metrics)
        price = MODEL_PRICES.get(model)
        if price:
            row["estimated_cost_usd"] = round((in_tokens * price[0] + out_tokens * price[1]) / 1_000_000, 8)
    except urllib.error.HTTPError as exc:
        row["http_status"] = exc.code
        body = exc.read(3000).decode("utf-8", errors="replace")
        row["error"] = f"API HTTP {exc.code}: {body[:500]}"
        response = {"http_error": exc.code, "body": body}
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"[:1000]
    finally:
        row["execution_seconds"] = round(time.monotonic() - started, 1)
        RESPONSES_DIR.mkdir(exist_ok=True)
        response_path = RESPONSES_DIR / f"{run_id}.json"
        response_path.write_text(json.dumps(response if response is not None else {"error": row["error"]},
                                            indent=2, ensure_ascii=False), encoding="utf-8")
        row["response_file"] = str(response_path)
        save_row(row, csv_columns)
    print(f"    status={row['http_status']} products={row['total_products']} "
          f"valid={row['valid_products']} duration={row['execution_seconds']}s "
          f"error={str(row['error'] or '')[:85]}", flush=True)


def main():
    if not MODELS or not WEBSITES or REPEATS < 1:
        raise ValueError("MODELS/WEBSITES must be nonempty and REPEATS must be >= 1")
    if not ENV_PATH.exists():
        raise FileNotFoundError(f"Could not find Firecrawl .env at {ENV_PATH}. "
                                "Put this file inside firecrawl/model-test/main.py")
    if BACKUP_PATH.exists():
        raise RuntimeError(f"Backup already exists: {BACKUP_PATH}. "
                           "Restore/rename it manually before starting a new benchmark.")
    columns = ensure_csv()
    print(f"Models: {len(MODELS)} | Sites: {len(WEBSITES)} | Repeats: {REPEATS} "
          f"| Total runs: {len(MODELS) * len(WEBSITES) * REPEATS}")
    shutil.copy2(ENV_PATH, BACKUP_PATH)
    try:
        for index, model in enumerate(MODELS, 1):
            print(f"\nMODEL {index}/{len(MODELS)}: {model}", flush=True)
            try:
                actual = switch_model(model)
            except Exception as exc:
                # Record failures for all site combinations and proceed to next model.
                print(f"  Model startup failed: {exc}", flush=True)
                for url in WEBSITES:
                    for repeat_index in range(1, REPEATS + 1):
                        row = dict.fromkeys(CSV_COLUMNS)
                        stamp = datetime.now(timezone.utc)
                        row.update(timestamp=stamp.isoformat(),
                                   run_id=stamp.strftime("%Y%m%dT%H%M%S%fZ") + "__startup_failed",
                                   website=urlparse(url).hostname, url=url, model=model,
                                   proxy=PROXY, error=f"MODEL_STARTUP_FAILED: {exc}"[:1000])
                        save_row(row, columns)
                continue
            for site_index, url in enumerate(WEBSITES, 1):
                for repeat_index in range(1, REPEATS + 1):
                    print(f"  SITE {site_index}/{len(WEBSITES)} repeat {repeat_index}/{REPEATS}: {url}", flush=True)
                    benchmark_one(model, actual, url, repeat_index, columns)
    finally:
        if RESTORE_ORIGINAL_ENV:
            shutil.copy2(BACKUP_PATH, ENV_PATH)
            BACKUP_PATH.unlink()
            print("\nOriginal .env restored. Running API may still use the last tested model until recreated.")
        else:
            print(f"\nOriginal .env saved at {BACKUP_PATH}; restore it manually before other work.")
    print(f"\nCompleted. One CSV: {CSV_PATH}\nRaw API responses: {RESPONSES_DIR}")


if __name__ == "__main__":
    main()
