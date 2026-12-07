from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ---------- Config ----------
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_IDS = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN", "20"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "25"))
HEADERS = {"User-Agent": "MaharashtraJobGRAlertBot/1.0 (personal public-notice monitor)"}
STATE_PATH = Path("data/seen_items.json")

SOURCES = [
    {"name": "Maharashtra Government GR Portal", "department": "Government of Maharashtra", "type": "GR", "url": "https://gr.maharashtra.gov.in/"},
    {"name": "Maharashtra Public Service Commission", "department": "MPSC", "type": "JOB", "url": "https://mpsc.gov.in/"},
    {"name": "MPSC Online Application Portal", "department": "MPSC", "type": "JOB", "url": "https://mpsconline.gov.in/"},
    {"name": "MahaSwayam", "department": "Maharashtra Skill Development and Employment", "type": "JOB", "url": "https://mahaswayam.gov.in/public/"},
    {"name": "MahaSwayam Notifications", "department": "Maharashtra Skill Development and Employment", "type": "JOB", "url": "https://www.mahaswayam.gov.in/view_notification"},
    {"name": "MahaSwayam Rojgar", "department": "Maharashtra Skill Development and Employment", "type": "JOB", "url": "https://rojgar.mahaswayam.gov.in/"},
    {"name": "Maharashtra Government Portal", "department": "Government of Maharashtra", "type": "BOTH", "url": "https://www.maharashtra.gov.in/"},
]

JOB_KEYWORDS = ["recruitment", "vacancy", "advertisement", "apply online", "career", "भरती", "जाहिरात", "रिक्त पद", "नोकरी", "अर्ज"]
GR_KEYWORDS = ["government resolution", "शासन निर्णय", "gr number", "शासन परिपत्रक", "निर्णय"]
IGNORE_KEYWORDS = ["privacy policy", "terms and conditions", "tender", "purchase", "login", "sign in", "feedback", "contact us"]

BCA_TERMS = ["bca", "bachelor of computer applications", "संगणक अनुप्रयोग पदवी", "बी.सी.ए"]
MCA_TERMS = ["mca", "master of computer applications", "एम.सी.ए", "संगणक अनुप्रयोग पदव्युत्तर"]
GRADUATE_TERMS = ["any graduate", "any degree", "degree from a recognised university", "recognized university", "recognised university", "कोणत्याही शाखेतील पदवी", "कोणत्याही मान्यताप्राप्त विद्यापीठाची पदवी"]

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("maharashtra-alert")


# ---------- Telegram ----------
def send_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    delivered = 0
    for chat_id in CHAT_IDS:
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}
        try:
            response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            if response.json().get("ok"):
                delivered += 1
        except Exception as exc:
            log.warning("Could not deliver to chat %s: %s", chat_id, exc)
    if delivered == 0:
        raise RuntimeError("Telegram message was not delivered to any chat.")


# ---------- Storage ----------
def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"seen": [], "last_run_utc": None}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        raise RuntimeError("Could not read data/seen_items.json. Check the file.")


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, STATE_PATH)


def make_key(item: dict) -> str:
    identity = item.get("pdf_url") or item.get("page_url") or item.get("source_url") or ""
    identity += "|" + (item.get("title") or "").strip().lower()
    identity += "|" + (item.get("kind") or "JOB")
    return sha256(identity.encode("utf-8")).hexdigest()


# ---------- Eligibility (keyword-based, preliminary only) ----------
def classify_announcement(item: dict) -> str:
    text = " ".join([item.get("title", ""), item.get("description", ""), item.get("document_text", "")]).lower()
    if any(t.lower() in text for t in BCA_TERMS + MCA_TERMS):
        return "BCA/MCA mentioned – verify full conditions"
    if any(t.lower() in text for t in GRADUATE_TERMS):
        return "Possible graduate match – verify discipline"
    if re.search(r"\b(computer|it|information technology|software)\b", text):
        return "Possible IT-related match – verify required degree"
    return "Not established – read official advertisement"


# ---------- Website monitoring ----------
def fetch(url: str) -> requests.Response:
    response = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def keyword_match(text: str, words: list) -> bool:
    lower = text.lower()
    return any(w.lower() in lower for w in words)


def extract_date(text: str):
    patterns = [
        r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b",
        r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


def find_candidate_links(page_url: str, html: str, source: dict) -> list:
    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    for anchor in soup.find_all("a", href=True):
        href = urljoin(page_url, anchor["href"].strip())
        parsed = urlparse(href)
        if parsed.scheme not in ("http", "https"):
            continue
        label = clean_text(anchor.get_text(" ", strip=True)) or href.rsplit("/", 1)[-1]
        combined = f"{label} {href}"
        if keyword_match(combined, IGNORE_KEYWORDS):
            continue
        is_pdf = parsed.path.lower().endswith(".pdf") or ".pdf?" in href.lower()
        matches_job = keyword_match(combined, JOB_KEYWORDS)
        matches_gr = keyword_match(combined, GR_KEYWORDS)
        if not (is_pdf or matches_job or matches_gr):
            continue
        source_type = source.get("type", "BOTH")
        if source_type == "JOB" and not (is_pdf or matches_job):
            continue
        if source_type == "GR" and not (is_pdf or matches_gr):
            continue
        candidates.append({
            "page_url": href,
            "title": label[:500],
            "kind": "GR" if source_type == "GR" or (matches_gr and not matches_job) else "JOB",
            "department": source.get("department", source.get("name", "")),
            "source_url": page_url,
            "pdf_url": href if is_pdf else None,
            "apply_url": href if keyword_match(combined, ["apply online", "online application", "अर्ज करा", "नोंदणी"]) else None,
            "description": "",
            "published_date": extract_date(label),
        })
    return candidates


def enrich_candidate(item: dict) -> dict:
    pdf_url = item.get("pdf_url")
    if pdf_url:
        try:
            from pypdf import PdfReader
            response = fetch(pdf_url)
            reader = PdfReader(BytesIO(response.content))
            pages = [(p.extract_text() or "") for p in reader.pages[:8]]
            item["document_text"] = clean_text(" ".join(pages))[:12000]
            if not item.get("published_date"):
                item["published_date"] = extract_date(item["document_text"])
            for url in re.findall(r"https?://[^\s<>()\]]+", item["document_text"]):
                if any(w in url.lower() for w in ["apply", "online", "registration", "recruit"]):
                    item["apply_url"] = url.rstrip(".,;")
                    break
        except Exception as exc:
            log.warning("Could not read PDF %s: %s", pdf_url, exc)
    return item


def collect_announcements() -> list:
    results = []
    for source in SOURCES:
        url = source["url"]
        try:
            response = fetch(url)
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type and not response.text.lstrip().lower().startswith(("<!doctype html", "<html")):
                log.info("Skipping non-HTML page: %s", url)
                continue
            candidates = find_candidate_links(url, response.text, source)
            log.info("%s: %d candidate links", source["name"], len(candidates))
            for item in candidates[:30]:
                results.append(enrich_candidate(item))
        except Exception as exc:
            log.warning("Source check failed: %s | %s", url, exc)
    unique = {}
    for item in results:
        unique[(item.get("page_url"), item.get("title"))] = item
    return list(unique.values())


# ---------- Messages ----------
def build_job_message(item: dict) -> str:
    match = classify_announcement(item)
    title = item.get("title") or "Untitled notice"
    department = item.get("department") or "Not specified"
    published = item.get("published_date") or "Not stated"
    apply_url = item.get("apply_url")
    pdf_url = item.get("pdf_url")
    source_url = item.get("source_url") or item.get("page_url")
    lines = [
        "🟢 *महाराष्ट्र नोकरी सूचना | Maharashtra Job Alert*",
        "",
        f"*{title}*",
        f"*विभाग / Department:* {department}",
        f"*प्रकाशन तारीख / Published:* {published}",
        f"*पात्रता जुळणी / Qualification match:* {match}",
        "",
        "_कृपया अर्ज करण्यापूर्वी अधिकृत जाहिरात पूर्ण वाचा._",
        "_Please verify every eligibility condition in the official notice._",
    ]
    if apply_url:
        lines += ["", f"📝 [अर्ज करा / Apply online]({apply_url})"]
    else:
        lines += ["", "📝 अर्ज लिंक उपलब्ध नाही / Apply link not found in the notice."]
    if pdf_url:
        lines += [f"📄 [जाहिरात PDF / Advertisement PDF]({pdf_url})"]
    if source_url:
        lines += [f"🔎 [मूळ स्रोत / Official source]({source_url})"]
    return "\n".join(lines)


def build_gr_message(item: dict) -> str:
    title = item.get("title") or "Untitled Government Resolution"
    department = item.get("department") or "Not specified"
    published = item.get("published_date") or "Not stated"
    source_url = item.get("source_url") or item.get("page_url")
    pdf_url = item.get("pdf_url")
    lines = [
        "🔵 *महाराष्ट्र शासन निर्णय | Maharashtra GR Alert*",
        "",
        f"*{title}*",
        f"*विभाग / Department:* {department}",
        f"*दिनांक / Date:* {published}",
    ]
    if pdf_url:
        lines += ["", f"📄 [अधिकृत GR PDF / Official GR PDF]({pdf_url})"]
    if source_url:
        lines += [f"🔎 [मूळ स्रोत / Official source]({source_url})"]
    return "\n".join(lines)


# ---------- Main ----------
def main() -> None:
    if not BOT_TOKEN or not CHAT_IDS:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Secrets.")

    state = load_state()
    seen = set(state.get("seen", []))
    log.info("Starting scan. Previously seen items: %d", len(seen))

    items = collect_announcements()
    log.info("Candidate announcements collected: %d", len(items))

    new_items = []
    for item in items:
        key = make_key(item)
        if key not in seen:
            item["_key"] = key
            new_items.append(item)
    new_items = new_items[:MAX_ALERTS_PER_RUN]

    sent_keys = []
    for item in new_items:
        kind = item.get("kind", "JOB")
        message = build_gr_message(item) if kind == "GR" else build_job_message(item)
        try:
            send_message(message)
            sent_keys.append(item["_key"])
            log.info("Sent %s alert: %s", kind, item.get("title"))
        except Exception:
            log.exception("Failed to send Telegram alert: %s", item.get("title"))

    seen.update(sent_keys)
    state["seen"] = sorted(seen)
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    log.info("Run completed. New sent: %d", len(sent_keys))


if __name__ == "__main__":
    main()
