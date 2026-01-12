import os
import re
import json
import time
import hashlib
import random
from urllib.parse import urlsplit, urlunsplit, urljoin
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from dataclasses import dataclass, field
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

# =========================
# CONFIG
# =========================
OUTDIR = "/Users/sunghopark/Library/CloudStorage/Dropbox-Sungho/Sungho Park/andrea_sungho/politics_fiscal_monetary/codes/cbo_pdfs"
os.makedirs(OUTDIR, exist_ok=True)

REQUEST_TIMEOUT_HTML = 20
REQUEST_TIMEOUT_PDF = 60

MAX_RETRIES = 3
BACKOFF_BASE = 0.3
BACKOFF_JITTER = 0.1

USER_AGENT = "Mozilla/5.0"

USE_SELENIUM_FALLBACK = True

# ===== PARALLELIZATION CONFIG =====
MAX_WORKERS = 20          # Number of parallel threads (tune based on your connection)
CDX_WORKERS = 10          # Separate pool for CDX queries (Wayback can handle more)
DOWNLOAD_WORKERS = 15     # Pool for actual PDF downloads

SUCCESS_JSON = os.path.join(OUTDIR, "success.json")
FAILED_NO_WAYBACK_JSON = os.path.join(OUTDIR, "failed_no_wayback.json")
FAILED_NO_PDF_LINK_JSON = os.path.join(OUTDIR, "failed_no_pdf_link.json")
FAILED_DOWNLOAD_JSON = os.path.join(OUTDIR, "failed_download.json")
FAILED_ERROR_JSON = os.path.join(OUTDIR, "failed_error.json")


# =========================
# URL NORMALIZATION
# =========================
def normalize_url_aggressive(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return u
    sp = urlsplit(u)
    scheme = "https"
    netloc = (sp.netloc or "").lower()
    path = sp.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, netloc, path, "", ""))

def url_hash_id(u: str, n: int = 16) -> str:
    nu = normalize_url_aggressive(u)
    return hashlib.sha1(nu.encode("utf-8")).hexdigest()[:n]

def safe_slug_from_url(u: str, max_len: int = 40) -> str:
    path = urlsplit(u).path.rstrip("/")
    last = path.split("/")[-1] if path else "doc"
    last = re.sub(r"[^A-Za-z0-9._-]+", "_", last) or "doc"
    return last[:max_len]


# =========================
# FILE HELPERS
# =========================
def is_valid_pdf(path: str, min_bytes: int = 2048) -> bool:
    try:
        if not os.path.exists(path):
            return False
        size = os.path.getsize(path)
        if size < min_bytes:
            return False
        with open(path, "rb") as f:
            if not f.read(5).startswith(b"%PDF"):
                return False
            tail_len = 4096 if size >= 4096 else size
            f.seek(-tail_len, os.SEEK_END)
            tail = f.read(tail_len)
            return (b"%%EOF" in tail)
    except Exception:
        return False

def existing_hash_ids_from_folder(outdir: str) -> set[str]:
    ids = set()
    for fn in os.listdir(outdir):
        if not (fn.startswith("cbo_") and fn.lower().endswith(".pdf")):
            continue
        full = os.path.join(outdir, fn)
        if not is_valid_pdf(full):
            continue
        m = re.search(r"_([0-9a-f]{8,40})\.pdf$", fn.lower())
        if m:
            ids.add(m.group(1))
    return ids

def write_url_shortcut(path_url_file: str, target_url: str) -> None:
    with open(path_url_file, "w", encoding="utf-8") as f:
        f.write("[InternetShortcut]\n")
        f.write(f"URL={target_url}\n")

def save_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)

def load_json_list(path: str) -> list:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            x = json.load(f)
        return x if isinstance(x, list) else []
    except Exception:
        return []


# =========================
# THREAD-LOCAL SESSION POOL
# =========================
import threading
_thread_local = threading.local()

def get_session() -> requests.Session:
    """Get or create a thread-local session for connection reuse."""
    if not hasattr(_thread_local, "session"):
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT})
        # Retry strategy built into adapter
        retry_strategy = Retry(
            total=MAX_RETRIES,
            backoff_factor=BACKOFF_BASE,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(
            pool_connections=100,
            pool_maxsize=100,
            max_retries=retry_strategy
        )
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _thread_local.session = s
    return _thread_local.session


# =========================
# NETWORK: simplified (retry in adapter)
# =========================
def session_get(url: str, *, params=None, timeout=60) -> requests.Response:
    """Get with automatic retries via adapter."""
    session = get_session()
    r = session.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r


# =========================
# WAYBACK CDX + download helpers
# =========================
def cdx_latest_capture(url: str, *, mimetype: str | None) -> dict | None:
    params = {
        "url": url,
        "output": "json",
        "fl": "timestamp,original,mimetype,statuscode,length,digest",
        "filter": ["statuscode:200"],
        "collapse": "digest",
        "sort": "reverse",
        "limit": 1,
    }
    if mimetype:
        params["filter"].append(f"mimetype:{mimetype}")

    r = session_get("https://web.archive.org/cdx/search/cdx", params=params, timeout=60)
    data = r.json()
    if not (isinstance(data, list) and len(data) >= 2):
        return None
    fields = data[0]
    row = data[1]
    return dict(zip(fields, row))

def wayback_replay_url(ts: str, original: str, raw: bool = True) -> str:
    if raw:
        return f"https://web.archive.org/web/{ts}if_/{original}"
    return f"https://web.archive.org/web/{ts}/{original}"

def download_pdf(pdf_url: str, dest_path: str) -> tuple[bool, int]:
    r = session_get(pdf_url, timeout=REQUEST_TIMEOUT_PDF)
    content = r.content
    if not content.startswith(b"%PDF"):
        return False, 0
    with open(dest_path, "wb") as f:
        f.write(content)
    if not is_valid_pdf(dest_path):
        try:
            os.remove(dest_path)
        except Exception:
            pass
        return False, 0
    return True, len(content)


# =========================
# FAST PDF LINK EXTRACTION
# =========================
_PDF_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+\.pdf[^"']*)["']""", re.IGNORECASE)
_PDF_SRC_RE  = re.compile(r"""(?:src|data)\s*=\s*["']([^"']+\.pdf[^"']*)["']""", re.IGNORECASE)

def extract_pdf_link_from_html_fast(html: str) -> str | None:
    m = _PDF_HREF_RE.search(html)
    if m:
        return m.group(1).strip()
    m = _PDF_SRC_RE.search(html)
    if m:
        return m.group(1).strip()
    return None

def extract_pdf_link_from_html_bs4(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")  # lxml is faster than html.parser
    a = soup.select_one('a[href*=".pdf"], a[href*=".PDF"]')
    if a and a.get("href"):
        return a["href"].strip()
    for tag in soup.find_all(["embed", "object"]):
        src = (tag.get("src") or tag.get("data") or "").strip()
        if ".pdf" in src.lower():
            return src
    return None


# =========================
# Selenium fallback stubs (keep your existing implementation)
# =========================
def get_driver_or_none():
    # Keep your existing Selenium driver code here
    return None

def selenium_extract_pdf_link(drv, url):
    # Keep your existing Selenium extraction code here
    return None


# =========================
# CORE PROCESSING FUNCTION
# =========================
def fetch_publication_latest_pdf(pub_url: str, df_row_index: int, *, use_selenium: bool = False) -> dict:
    nu = normalize_url_aggressive(pub_url)
    hid = url_hash_id(pub_url)
    slug = safe_slug_from_url(pub_url)

    pdf_filename = f"cbo_{slug}_{hid}.pdf"
    pdf_path = os.path.join(OUTDIR, pdf_filename)

    meta_path = os.path.join(OUTDIR, f"cbo_{slug}_{hid}.meta.json")
    orig_url_shortcut = os.path.join(OUTDIR, f"cbo_{slug}_{hid}.original.url")
    df_row_note = os.path.join(OUTDIR, f"cbo_{slug}_{hid}.df_row_{df_row_index}.txt")
    pdf_url_shortcut = os.path.join(OUTDIR, f"cbo_{slug}_{hid}.pdf_wayback.url")
    page_url_shortcut = os.path.join(OUTDIR, f"cbo_{slug}_{hid}.page_wayback.url")

    base_meta = {
        "id": hid,
        "slug": slug,
        "df_row_index": df_row_index,
        "url_original": pub_url,
        "url_normalized": nu,
        "pdf_path": pdf_path,
    }

    try:
        rec_page = cdx_latest_capture(pub_url, mimetype="text/html")
        if not rec_page:
            return {"status": "no_wayback", "payload": {**base_meta, "reason": "no_html_capture_in_cdx"}}

        ts_page = rec_page["timestamp"]
        orig_page = rec_page["original"]
        wayback_page_url = wayback_replay_url(ts_page, orig_page, raw=False)

        r_page = session_get(wayback_page_url, timeout=REQUEST_TIMEOUT_HTML)
        html = r_page.text

        href = extract_pdf_link_from_html_fast(html) or extract_pdf_link_from_html_bs4(html)

        if not href and use_selenium:
            drv = get_driver_or_none()
            if drv is not None:
                href = selenium_extract_pdf_link(drv, wayback_page_url)

        if not href:
            payload = {**base_meta, "wayback_page_url": wayback_page_url, "cdx_page_record": rec_page, "reason": "no_pdf_link_found"}
            return {"status": "no_pdf_link", "payload": payload}

        pdf_candidate = urljoin(wayback_page_url, href)

        if "web.archive.org/web/" in pdf_candidate and ".pdf" in pdf_candidate.lower():
            pdf_candidate = re.sub(r"/web/(\d+)/", r"/web/\1id_/", pdf_candidate)
            ok, nbytes = download_pdf(pdf_candidate, pdf_path)
            if not ok:
                payload = {**base_meta, "wayback_page_url": wayback_page_url, "pdf_url": pdf_candidate, "reason": "download_invalid_from_wayback_link"}
                return {"status": "download_failed", "payload": payload}

            payload = {**base_meta, "wayback_page_url": wayback_page_url, "wayback_pdf_url": pdf_candidate, "bytes": nbytes, "method": "page_html_parse_then_download_wayback_pdf"}
        else:
            if ".pdf" not in pdf_candidate.lower():
                payload = {**base_meta, "wayback_page_url": wayback_page_url, "pdf_candidate": pdf_candidate, "reason": "candidate_not_pdf"}
                return {"status": "no_pdf_link", "payload": payload}

            rec_pdf = cdx_latest_capture(pdf_candidate, mimetype="application/pdf")
            if not rec_pdf:
                payload = {**base_meta, "wayback_page_url": wayback_page_url, "pdf_candidate": pdf_candidate, "reason": "no_pdf_capture_in_cdx_for_candidate"}
                return {"status": "no_wayback", "payload": payload}

            ts_pdf = rec_pdf["timestamp"]
            orig_pdf = rec_pdf["original"]
            wayback_pdf_url = wayback_replay_url(ts_pdf, orig_pdf, raw=True)

            ok, nbytes = download_pdf(wayback_pdf_url, pdf_path)
            if not ok:
                payload = {**base_meta, "wayback_page_url": wayback_page_url, "pdf_candidate": pdf_candidate, "wayback_pdf_url": wayback_pdf_url, "reason": "download_invalid", "cdx_pdf_record": rec_pdf}
                return {"status": "download_failed", "payload": payload}

            payload = {
                **base_meta,
                "wayback_page_url": wayback_page_url,
                "pdf_candidate": pdf_candidate,
                "wayback_pdf_url": wayback_pdf_url,
                "bytes": nbytes,
                "method": "page_html_parse_then_cdx_latest_pdf",
                "cdx_page_record": rec_page,
                "cdx_pdf_record": rec_pdf,
            }

        # write artifacts once on success
        write_url_shortcut(orig_url_shortcut, pub_url)
        write_url_shortcut(page_url_shortcut, payload["wayback_page_url"])
        write_url_shortcut(pdf_url_shortcut, payload.get("wayback_pdf_url") or "")
        with open(df_row_note, "w", encoding="utf-8") as f:
            f.write(f"df_row_index: {df_row_index}\nurl_original: {pub_url}\nurl_normalized: {nu}\n")
        save_json(meta_path, payload)

        return {"status": "success", "payload": payload}

    except Exception as e:
        return {"status": "error", "payload": {**base_meta, "error": str(e)}}


# =========================
# THREAD-SAFE RESULT COLLECTOR
# =========================
@dataclass
class ResultCollector:
    success: list = field(default_factory=list)
    failed_no_wayback: list = field(default_factory=list)
    failed_no_pdf_link: list = field(default_factory=list)
    failed_download: list = field(default_factory=list)
    failed_error: list = field(default_factory=list)
    pending_selenium: list = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock)
    _count: int = 0
    _total: int = 0

    def add_result(self, res: dict, idx: int, url: str, use_selenium_fallback: bool = True):
        status, payload = res["status"], res["payload"]
        with self._lock:
            self._count += 1
            count = self._count

            if status == "success":
                self.success.append(payload)
                print(f"[{count}/{self._total}] ✓ idx={idx} {payload['pdf_path']} ({payload.get('bytes',0):,} bytes)")
            elif status == "no_pdf_link" and use_selenium_fallback:
                self.pending_selenium.append((idx, url))
                print(f"[{count}/{self._total}] … queue selenium: idx={idx} {url}")
            elif status == "no_pdf_link":
                self.failed_no_pdf_link.append(payload)
                print(f"[{count}/{self._total}] ✗ No PDF link: idx={idx} {url}")
            elif status == "no_wayback":
                self.failed_no_wayback.append(payload)
                print(f"[{count}/{self._total}] ✗ No Wayback/No PDF capture: idx={idx} {url} ({payload.get('reason')})")
            elif status == "download_failed":
                self.failed_download.append(payload)
                print(f"[{count}/{self._total}] ✗ Download failed: idx={idx} {url} ({payload.get('reason')})")
            else:
                self.failed_error.append(payload)
                print(f"[{count}/{self._total}] ✗ Error: idx={idx} {url} -> {payload.get('error')}")


# =========================
# PARALLEL PROCESSOR
# =========================
def process_urls_parallel(pairs: list[tuple[int, str]], max_workers: int = MAX_WORKERS) -> ResultCollector:
    """Process URLs in parallel using ThreadPoolExecutor."""
    collector = ResultCollector()
    collector._total = len(pairs)

    def worker(args):
        idx, url = args
        return idx, url, fetch_publication_latest_pdf(url, idx, use_selenium=False)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(worker, pair): pair for pair in pairs}

        for future in as_completed(futures):
            try:
                idx, url, res = future.result()
                collector.add_result(res, idx, url, USE_SELENIUM_FALLBACK)
            except Exception as e:
                idx, url = futures[future]
                collector.add_result(
                    {"status": "error", "payload": {"error": str(e), "df_row_index": idx, "url_original": url}},
                    idx, url, False
                )

    return collector


def process_selenium_fallback(pending: list[tuple[int, str]], collector: ResultCollector):
    """Process Selenium fallback items (must be sequential due to single driver)."""
    if not pending:
        return

    drv = get_driver_or_none()
    if drv is None:
        # If no driver, just mark as failed
        for idx, url in pending:
            collector.failed_no_pdf_link.append({
                "df_row_index": idx,
                "url_original": url,
                "reason": "no_selenium_driver"
            })
        return

    print(f"\n=== Selenium fallback pass: {len(pending)} items ===")
    for j, (idx, u) in enumerate(pending, 1):
        out = fetch_publication_latest_pdf(u, idx, use_selenium=True)
        status, payload = out["status"], out["payload"]

        if status == "success":
            collector.success.append(payload)
            print(f"[selenium {j}/{len(pending)}] ✓ idx={idx} {payload['pdf_path']} ({payload.get('bytes',0):,} bytes)")
        elif status == "no_pdf_link":
            collector.failed_no_pdf_link.append(payload)
            print(f"[selenium {j}/{len(pending)}] ✗ No PDF link: idx={idx} {u}")
        elif status == "no_wayback":
            collector.failed_no_wayback.append(payload)
            print(f"[selenium {j}/{len(pending)}] ✗ No Wayback: idx={idx} {u}")
        elif status == "download_failed":
            collector.failed_download.append(payload)
            print(f"[selenium {j}/{len(pending)}] ✗ Download failed: idx={idx} {u}")
        else:
            collector.failed_error.append(payload)
            print(f"[selenium {j}/{len(pending)}] ✗ Error: idx={idx} {u} -> {payload.get('error')}")


# =========================
# MAIN
# =========================
if __name__ == "__main__":
    import loader  # Your data loader

    cbo_data = loader.load_dataset("bills_cbocostestimates")
    s = cbo_data["url"].dropna()
    raw_pairs = list(zip(s.index.tolist(), s.tolist()))

    seen = set()
    pairs_deduped = []
    for idx, u in raw_pairs:
        nu = normalize_url_aggressive(u)
        if not nu or nu in seen:
            continue
        seen.add(nu)
        pairs_deduped.append((idx, u))

    existing_ids = existing_hash_ids_from_folder(OUTDIR)
    pairs = [(idx, u) for idx, u in pairs_deduped if url_hash_id(u) not in existing_ids]

    print(f"URLs raw: {len(raw_pairs)} | deduped: {len(pairs_deduped)} | remaining: {len(pairs)}")
    print(f"Using {MAX_WORKERS} parallel workers")

    start_time = time.time()

    # PARALLEL PROCESSING
    collector = process_urls_parallel(pairs, max_workers=MAX_WORKERS)

    # Selenium pass (sequential - single driver)
    if USE_SELENIUM_FALLBACK and collector.pending_selenium:
        process_selenium_fallback(collector.pending_selenium, collector)

    elapsed = time.time() - start_time

    # Save logs
    prev_success = load_json_list(SUCCESS_JSON)
    all_success = prev_success + collector.success
    by_id = {row["id"]: row for row in all_success if isinstance(row, dict) and row.get("id")}
    save_json(SUCCESS_JSON, list(by_id.values()))
    save_json(FAILED_NO_WAYBACK_JSON, collector.failed_no_wayback)
    save_json(FAILED_NO_PDF_LINK_JSON, collector.failed_no_pdf_link)
    save_json(FAILED_DOWNLOAD_JSON, collector.failed_download)
    save_json(FAILED_ERROR_JSON, collector.failed_error)

    print("\n=== SUMMARY ===")
    print(f"Success: {len(collector.success)}")
    print(f"No Wayback / no pdf capture: {len(collector.failed_no_wayback)}")
    print(f"No PDF link (after selenium pass): {len(collector.failed_no_pdf_link)}")
    print(f"Download failed: {len(collector.failed_download)}")
    print(f"Errors: {len(collector.failed_error)}")
    print(f"\nElapsed time: {elapsed:.1f}s ({len(pairs)/max(elapsed,0.1):.1f} URLs/sec)")
    print(f"Logs saved in: {OUTDIR}")
