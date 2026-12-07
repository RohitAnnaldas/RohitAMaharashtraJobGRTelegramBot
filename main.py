
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ---------------- Configuration ----------------

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_IDS = [
    x.strip()
    for x in os.getenv("TELEGRAM_CHAT_ID", "").split(",")
    if x.strip()
]

MAX_ALERTS_PER_RUN = int(os.getenv("MAX_ALERTS_PER_RUN", "15"))
MAX_CANDIDATES_PER_SOURCE = int(os.getenv("MAX_CANDIDATES_PER_SOURCE", "15"))
MAX_PDFS_PER_RUN = int(os.getenv("MAX_PDFS_PER_RUN", "12"))
MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(8 * 1024 * 1024)))
REQUEST_TIMEOUT = (8, 18)
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "90"))

STATE_PATH = Path("data/seen_items.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; "
        "MaharashtraJobGRAlertBot/2.0; public notice monitor)"
    )
}

SOURCES = [
    {
        "name": "Maharashtra Government GR Portal",
        "department": "Government of Maharashtra",
        "type": "GR",
        "url": "https://gr.maharashtra.gov.in/",
    },
    {
        "name": "Maharashtra Public Service Commission",
        "department": "MPSC",
        "type": "JOB",
        "url": "https://mpsc.gov.in/",
    },
    {
        "name": "MPSC Online Application Portal",
        "department": "MPSC",
        "type": "JOB",
        "url": "https://mpsconline.gov.in/",
    },
    {
        "name": "MahaSwayam",
        "department": "Maharashtra Skill Development and Employment",
        "type": "JOB",
        "url": "https://mahaswayam.gov.in/public/",
    },
    {
        "name": "MahaSwayam Notifications",
        "department": "Maharashtra Skill Development and Employment",
        "type": "JOB",
        "url": "https://www.mahaswayam.gov.in/view_notification",
    },
    {
        "name": "MahaSwayam Rojgar",
        "department": "Maharashtra Skill Development and Employment",
        "type": "JOB",
        "url": "https://rojgar.mahaswayam.gov.in/",
    },
    {
        "name": "Maharashtra Government Portal",
        "department": "Government of Maharashtra",
        "type": "BOTH",
        "url": "https://www.maharashtra.gov.in/",
    },
]

JOB_KEYWORDS = [
    "recruitment", "vacancy", "advertisement", "apply online",
    "career", "appointment", "भरती", "जाहिरात", "रिक्त पद",
    "नोकरी", "अर्ज", "पदभरती", "selection",
]

GR_KEYWORDS = [
    "government resolution", "शासन निर्णय", "gr number",
    "शासन परिपत्रक", "निर्णय",
]

IGNORE_KEYWORDS = [
    "privacy policy", "terms and conditions", "login",
    "sign in", "feedback", "contact us", "photo gallery",
]

BCA_TERMS = [
    "bca", "bachelor of computer applications",
    "संगणक अनुप्रयोग पदवी", "बी.सी.ए",
]

MCA_TERMS = [
    "mca", "master of computer applications",
    "एम.सी.ए", "संगणक अनुप्रयोग पदव्युत्तर",
]

GRADUATE_TERMS = [
    "any graduate", "any degree",
    "degree from a recognised university",
    "recognized university", "recognised university",
    "कोणत्याही शाखेतील पदवी",
    "कोणत्याही मान्यताप्राप्त विद्यापीठाची पदवी",
]

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(message)s",
)

log = logging.getLogger("maharashtra-alert")

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# ---------------- Date handling ----------------

DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|"
    r"\d{4}-\d{1,2}-\d{1,2}|"
    r"\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"[a-z]*\s+\d{4})(?!\d)",
    re.I,
)

PUBLISH_CONTEXT = re.compile(
    r"published|publication|dated|date of issue|"
    r"notification date|advertisement date|प्रसिद्ध|"
    r"जाहिरात दिनांक|दिनांक",
    re.I,
)

FUTURE_CONTEXT = re.compile(
    r"last date|closing date|deadline|apply.*till|"
    r"apply.*before|exam date|examination|interview|"
    r"walk.?in|event date|अंतिम तारीख|शेवटची तारीख|"
    r"परीक्षा|मुलाखत|अर्ज करण्याची अंतिम",
    re.I,
)


def parse_date(value: str) -> date | None:
    value = value.strip().replace(".", "/")

    formats = [
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d/%m/%y",
        "%d-%m-%y",
        "%Y-%m-%d",
        "%d %B %Y",
        "%d %b %Y",
    ]

    for fmt in formats:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue

    return None


def dated_matches(text: str) -> list:
    found = []

    for match in DATE_RE.finditer(text or ""):
        parsed = parse_date(match.group(1))

        if parsed:
            found.append((parsed, match.start(), match.group(1)))

    return found


def extract_publication_date(text: str) -> date | None:
    matches = dated_matches(text)

    if not matches:
        return None

    for parsed, pos, _ in matches:
        context = text[max(0, pos - 100):pos + 30]

        if PUBLISH_CONTEXT.search(context):
            return parsed

    if len(text) < 700:
        return matches[0][0]

    return None


def extract_future_dates(text: str) -> list[date]:
    upcoming = []
    today = datetime.now(timezone.utc).date()

    for parsed, pos, _ in dated_matches(text):
        context = text[max(0, pos - 130):pos + 40]

        if FUTURE_CONTEXT.search(context) and parsed >= today:
            upcoming.append(parsed)

    return upcoming


def is_relevant_recent_or_upcoming(item: dict) -> bool:
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=LOOKBACK_DAYS)

    text = " ".join([
        item.get("title", ""),
        item.get("document_text", ""),
        item.get("description", ""),
    ])

    publication = item.get("publication_date")
    upcoming = extract_future_dates(text)

    if publication and publication >= cutoff:
        pass
    elif not upcoming:
        return False

    deadline_mentions = []

    for parsed, pos, _ in dated_matches(text):
        context = text[max(0, pos - 130):pos + 40]

        if FUTURE_CONTEXT.search(context):
            deadline_mentions.append(parsed)

    if deadline_mentions and max(deadline_mentions) < today:
        return False

    item["upcoming_dates"] = sorted({
        d.isoformat() for d in upcoming
    })

    return True


# ---------------- Telegram and state ----------------

def send_message(message: str) -> None:
    if not BOT_TOKEN or not CHAT_IDS:
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Secrets."
        )

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    delivered = 0

    for chat_id in CHAT_IDS:
        payload = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }

        response = SESSION.post(
            url,
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )

        response.raise_for_status()

        if response.json().get("ok"):
            delivered += 1

    if delivered == 0:
        raise RuntimeError("Telegram message was not delivered.")


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"seen": [], "last_run_utc": None}

    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))

        if not isinstance(data, dict):
            raise ValueError("Unexpected state format")

        if not isinstance(data.get("seen", []), list):
            raise ValueError("Unexpected seen-items format")

        return data

    except (json.JSONDecodeError, OSError, ValueError) as exc:
        raise RuntimeError(
            f"Could not read {STATE_PATH}: {exc}"
        ) from exc


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)

    temp = STATE_PATH.with_suffix(".tmp")

    temp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    os.replace(temp, STATE_PATH)


def make_key(item: dict) -> str:
    identity = (
        (item.get("pdf_url") or item.get("page_url") or "")
        + "|"
        + (item.get("title") or "").strip().lower()
        + "|"
        + item.get("kind", "JOB")
    )

    return sha256(identity.encode("utf-8")).hexdigest()


# ---------------- Classification ----------------

def classify_announcement(item: dict) -> str:
    text = " ".join([
        item.get("title", ""),
        item.get("description", ""),
        item.get("document_text", ""),
    ]).lower()

    if any(x in text for x in BCA_TERMS + MCA_TERMS):
        return "BCA/MCA mentioned – verify full conditions"

    if any(x in text for x in GRADUATE_TERMS):
        return "Possible graduate match – verify discipline"

    if re.search(
        r"\b(computer|it|information technology|software)\b",
        text,
    ):
        return "Possible IT-related match – verify required degree"

    return "Not established – read official advertisement"


# ---------------- Website fetching ----------------

def fetch(url: str, max_bytes: int | None = None) -> requests.Response:
    response = SESSION.get(
        url,
        timeout=REQUEST_TIMEOUT,
        stream=max_bytes is not None,
    )

    response.raise_for_status()

    if max_bytes is not None:
        content = bytearray()

        for chunk in response.iter_content(64 * 1024):
            if chunk:
                content.extend(chunk)

                if len(content) > max_bytes:
                    raise ValueError("PDF exceeds size limit")

        response._content = bytes(content)
        response._content_consumed = True

    return response


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def keyword_match(text: str, words: list[str]) -> bool:
    lower = (text or "").lower()

    return any(word.lower() in lower for word in words)


def find_candidate_links(
    page_url: str,
    html: str,
    source: dict,
) -> list[dict]:

    soup = BeautifulSoup(html, "html.parser")
    candidates = []

    for anchor in soup.find_all("a", href=True):
        href = urljoin(page_url, anchor["href"].strip())
        parsed = urlparse(href)

        if parsed.scheme not in ("http", "https"):
            continue

        label = (
            clean_text(anchor.get_text(" ", strip=True))
            or parsed.path.rsplit("/", 1)[-1]
        )

        combined = f"{label} {href}"

        if keyword_match(combined, IGNORE_KEYWORDS):
            continue

        is_pdf = (
            parsed.path.lower().endswith(".pdf")
            or ".pdf?" in href.lower()
        )

        job = keyword_match(combined, JOB_KEYWORDS)
        gr = keyword_match(combined, GR_KEYWORDS)

        source_type = source.get("type", "BOTH")

        if source_type == "JOB" and not job:
            continue

        if source_type == "GR" and not (gr or is_pdf):
            continue

        if source_type == "BOTH" and not (job or gr or is_pdf):
            continue

        item = {
            "page_url": href,
            "title": label[:400],
            "kind": (
                "GR"
                if source_type == "GR" or (gr and not job)
                else "JOB"
            ),
            "department": source.get(
                "department",
                source.get("name", ""),
            ),
            "source_url": page_url,
            "pdf_url": href if is_pdf else None,
            "apply_url": (
                href
                if keyword_match(
                    combined,
                    [
                        "apply online",
                        "online application",
                        "अर्ज करा",
                        "नोंदणी",
                    ],
                )
                else None
            ),
            "description": "",
            "publication_date": extract_publication_date(label),
        }

        candidates.append(item)

    candidates.sort(
        key=lambda x: (
            x.get("publication_date") or date.min,
            len(x.get("title", "")),
        ),
        reverse=True,
    )

    return candidates[:MAX_CANDIDATES_PER_SOURCE]


# ---------------- PDF processing ----------------

def enrich_candidate(item: dict, pdf_budget: list[int]) -> dict:
    pdf_url = item.get("pdf_url")

    if not pdf_url or pdf_budget[0] <= 0:
        return item

    pdf_budget[0] -= 1

    try:
        from pypdf import PdfReader

        response = fetch(pdf_url, MAX_PDF_BYTES)

        reader = PdfReader(
            BytesIO(response.content),
            strict=False,
        )

        pages = [
            page.extract_text() or ""
            for page in reader.pages[:4]
        ]

        item["document_text"] = clean_text(
            " ".join(pages)
        )[:7000]

        if not item.get("publication_date"):
            item["publication_date"] = extract_publication_date(
                item["document_text"]
            )

        urls = re.findall(
            r"https?://[^\s<>()\]]+",
            item["document_text"],
        )

        for url in urls:
            if any(
                word in url.lower()
                for word in [
                    "apply",
                    "online",
                    "registration",
                    "recruit",
                ]
            ):
                item["apply_url"] = url.rstrip(".,;")
                break

    except requests.HTTPError as exc:
        status = (
            exc.response.status_code
            if exc.response is not None
            else "HTTP"
        )

        log.warning(
            "Skipping inaccessible PDF (%s): %s",
            status,
            pdf_url,
        )

    except Exception as exc:
        log.warning(
            "Skipping unreadable PDF %s: %s",
            pdf_url,
            exc,
        )

    return item


# ---------------- Collect announcements ----------------

def collect_announcements() -> list[dict]:
    results = []
    pdf_budget = [MAX_PDFS_PER_RUN]

    for source in SOURCES:
        try:
            response = fetch(source["url"])

            content_type = response.headers.get(
                "Content-Type",
                "",
            ).lower()

            if (
                "html" not in content_type
                and not response.text.lstrip().lower().startswith(
                    ("<!doctype html", "<html")
                )
            ):
                log.info(
                    "Skipping non-HTML page: %s",
                    source["url"],
                )
                continue

            candidates = find_candidate_links(
                source["url"],
                response.text,
                source,
            )

            log.info(
                "%s: %d candidate links; PDF budget: %d",
                source["name"],
                len(candidates),
                pdf_budget[0],
            )

            for item in candidates:
                if (
                    item.get("publication_date")
                    and item["publication_date"]
                    < datetime.now(timezone.utc).date()
                    - timedelta(days=LOOKBACK_DAYS)
                ):
                    continue

                results.append(
                    enrich_candidate(item, pdf_budget)
                )

        except requests.HTTPError as exc:
            status = (
                exc.response.status_code
                if exc.response is not None
                else "HTTP"
            )

            log.warning(
                "Source unavailable (%s): %s",
                status,
                source["url"],
            )

        except Exception as exc:
            log.warning(
                "Source check failed: %s | %s",
                source["url"],
                exc,
            )

    unique = {}

    for item in results:
        unique[
            (item.get("page_url"), item.get("title"))
        ] = item

    return list(unique.values())


# ---------------- Telegram messages ----------------

def build_job_message(item: dict) -> str:
    title = item.get("title") or "Untitled notice"

    publication = item.get("publication_date")

    published = (
        publication.isoformat()
        if isinstance(publication, date)
        else "Not stated"
    )

    upcoming = item.get("upcoming_dates", [])

    lines = [
        "🟢 *महाराष्ट्र नोकरी सूचना | Maharashtra Job Alert*",
        "",
        f"*{title}*",
        f"*विभाग / Department:* {item.get('department') or 'Not specified'}",
        f"*प्रकाशन तारीख / Published:* {published}",
        f"*पात्रता जुळणी / Qualification match:* {classify_announcement(item)}",
    ]

    if upcoming:
        lines.append(
            "*Upcoming date(s):* " + ", ".join(upcoming)
        )

    lines += [
        "",
        "_कृपया अर्ज करण्यापूर्वी अधिकृत जाहिरात पूर्ण वाचा._",
        "_Please verify all eligibility conditions in the official notice._",
    ]

    if item.get("apply_url"):
        lines.append(
            f"📝 [अर्ज करा / Apply online]({item['apply_url']})"
        )
    else:
        lines.append(
            "📝 अर्ज लिंक उपलब्ध नाही / Apply link not found in the notice."
        )

    if item.get("pdf_url"):
        lines.append(
            f"📄 [जाहिरात PDF / Advertisement PDF]({item['pdf_url']})"
        )

    if item.get("source_url"):
        lines.append(
            f"🔎 [मूळ स्रोत / Official source]({item['source_url']})"
        )

    return "\n".join(lines)


def build_gr_message(item: dict) -> str:
    publication = item.get("publication_date")

    published = (
        publication.isoformat()
        if isinstance(publication, date)
        else "Not stated"
    )

    lines = [
        "🔵 *महाराष्ट्र शासन निर्णय | Maharashtra GR Alert*",
        "",
        f"*{item.get('title') or 'Untitled Government Resolution'}*",
        f"*विभाग / Department:* {item.get('department') or 'Not specified'}",
        f"*दिनांक / Date:* {published}",
    ]

    if item.get("pdf_url"):
        lines.append(
            f"📄 [अधिकृत GR PDF / Official GR PDF]({item['pdf_url']})"
        )

    if item.get("source_url"):
        lines.append(
            f"🔎 [मूळ स्रोत / Official source]({item['source_url']})"
        )

    return "\n".join(lines)


# ---------------- Main ----------------

def main() -> None:
    if not BOT_TOKEN or not CHAT_IDS:
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Secrets."
        )

    state = load_state()
    seen = set(state.get("seen", []))

    log.info(
        "Starting scan. Previously seen items: %d; lookback: %d days",
        len(seen),
        LOOKBACK_DAYS,
    )

    items = collect_announcements()

    log.info(
        "Candidate announcements collected: %d",
        len(items),
    )

    relevant = [
        item
        for item in items
        if is_relevant_recent_or_upcoming(item)
    ]

    relevant.sort(
        key=lambda x: (
            bool(x.get("upcoming_dates")),
            x.get("publication_date") or date.min,
        ),
        reverse=True,
    )

    log.info(
        "Recent/upcoming announcements: %d",
        len(relevant),
    )

    sent = 0

    for item in relevant:
        if sent >= MAX_ALERTS_PER_RUN:
            break

        key = make_key(item)

        if key in seen:
            continue

        message = (
            build_gr_message(item)
            if item.get("kind") == "GR"
            else build_job_message(item)
        )

        try:
            send_message(message)

            seen.add(key)

            state["seen"] = sorted(seen)[-10000:]
            state["last_run_utc"] = datetime.now(
                timezone.utc
            ).isoformat()

            save_state(state)

            sent += 1

            log.info(
                "Sent and saved %s alert: %s",
                item.get("kind", "JOB"),
                item.get("title"),
            )

            time.sleep(0.4)

        except Exception:
            log.exception(
                "Failed to send/save alert: %s",
                item.get("title"),
            )

    state["seen"] = sorted(seen)[-10000:]
    state["last_run_utc"] = datetime.now(
        timezone.utc
    ).isoformat()

    save_state(state)

    log.info(
        "Run completed. New alerts sent: %d",
        sent,
    )


if __name__ == "__main__":
    main()
