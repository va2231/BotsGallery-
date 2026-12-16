import io
import json
import os
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai

try:
    from PIL import Image
except ImportError:
    Image = None

BOT_TOKEN = os.environ["BOT_TOKEN"]
TARGET_CHAT_ID = os.environ["ADMIN_ID"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()

TARGET_PAGE_URL = "https://theplace-2.com/forum"
GEMINI_MODEL = "gemini-3.5-flash-lite"

CHECK_INTERVAL = 1800  # Проверка каждые 30 минут
RECENT_POSTS_WINDOW = 3  # Смотрим последние 3 поста в ленте
MAX_IMAGES_PER_POST = 6  # До 6 фото в одном посте/альбоме
MIN_IMG_BYTES = 35_000  # Отсекаем мелкие превьюшки
MAX_TG_PHOTO_BYTES = 10_485_760  # Лимит 10 МБ на фото в Telegram Bot API
MIN_WIDTH = 700  # Нужны нормальные кадры, а не мелкие превью
MIN_HEIGHT = 400

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

NETWORK_RETRY_EXCEPTIONS = (
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionError,
    TimeoutError,
    requests.exceptions.RequestException,
)

seen_links = set()
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[HEALTH] HTTP-сервер запущен на порту {port}", flush=True)


def _sleep_backoff(delays: tuple[int, ...], attempt_idx: int) -> int:
    return delays[min(attempt_idx, len(delays) - 1)]


def clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = re.sub(r"[<>]", "", text)
    return " ".join(text.split()).strip()


def _cffi_proxies() -> dict | None:
    if not PROXY_URL:
        return None
    return {"http": PROXY_URL, "https": PROXY_URL}


def fetch_html(url: str, timeout: int = 15, max_attempts: int = 3) -> str | None:
    delays = (2, 4, 7)
    proxies = _cffi_proxies()

    for attempt in range(1, max_attempts + 1):
        try:
            resp = cffi_requests.get(
                url,
                impersonate="chrome",
                headers=BROWSER_HEADERS,
                proxies=proxies,
                timeout=timeout,
                allow_redirects=True,
            )
            resp.raise_for_status()
            return resp.text
        except Exception as e:
            if attempt < max_attempts:
                wait_sec = _sleep_backoff(delays, attempt - 1)
                print(f"[HTTP] Сбой при загрузке {url} ({attempt}/{max_attempts}), жду {wait_sec} сек: {e}", flush=True)
                time.sleep(wait_sec)
            else:
                print(f"[HTTP] Не удалось загрузить {url}: {e}", flush=True)
                return None
    return None


def is_post_link(full_url: str, base_host: str) -> bool:
    parsed = urlparse(full_url)
    if parsed.netloc != base_host:
        return False
    path = parsed.path.rstrip("/").lower()
    if "/forum/post/" in path and "/photo/" not in path:
        return True
    return False


def _is_post_title_candidate(title: str) -> bool:
    low_t = title.lower().strip()
    if len(low_t) < 6:
        return False
    if low_t in ("login to post", "search", "brands", "forum", "home", "next", "prev", "previous", "return to post"):
        return False
    if re.fullmatch(r"[\w.-]+\s+\d{1,2}:\d{2}\s+\d+", title.strip()):
        return False
    return True


def extract_latest_items(index_url: str, limit: int = RECENT_POSTS_WINDOW) -> list[dict]:
    """Достаёт последние `limit` ссылок на посты (/forum/post/<id>) со страницы форума."""
    html = fetch_html(index_url)
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(index_url).netloc
    items: list[dict] = []
    seen_local = set()

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue

        full_url = urljoin(index_url, href).split("#")[0]
        if not is_post_link(full_url, base_host):
            continue
        if full_url in seen_local:
            continue

        title = clean_text(a.get_text(" ", strip=True))
        if not _is_post_title_candidate(title):
            continue

        seen_local.add(full_url)
        items.append({"title": title, "link": full_url})
        if len(items) >= limit:
            break

    return items


def _is_bad_img_url(low_url: str) -> bool:
    return any(
        bad in low_url
        for bad in (
            "logo", "icon", "avatar", "sprite", "1x1", "banner",
            "header", "promo", "ad_", "/ads/", ".svg", ".gif", "emoji",
            "/thumb", "/thumbs", "/small", "/preview", "_thumb", "_sm.", "_s."
        )
    )


def _extract_full_image_from_photo_page(photo_page_url: str) -> str | None:
    """Заходит на страницу вида /forum/post/<id>/photo/<photo_id> и достаёт URL полноразмерного фото."""
    html = fetch_html(photo_page_url)
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    candidates: list[str] = []

    og = soup.find("meta", property="og:image")
    if og and og.get("content"):
        candidates.append(og["content"].strip())

    for img in soup.find_all("img"):
        srcset = (img.get("srcset") or "").strip()
        if srcset:
            parts = [p.strip().split(" ")[0] for p in srcset.split(",") if p.strip()]
            if parts:
                candidates.append(parts[-1])
        for attr in ("data-full", "data-large", "data-original", "data-src", "src"):
            val = (img.get(attr) or "").strip()
            if val:
                candidates.append(val)

    for raw in candidates:
        full = urljoin(photo_page_url, raw)
        low = full.lower()
        if not full.startswith(("http://", "https://")):
            continue
        if _is_bad_img_url(low):
            continue
        return full

    return None


def parse_gallery_page(page_url: str, fallback_title: str, max_images: int = MAX_IMAGES_PER_POST) -> tuple[str, list[str]]:
    """
    Возвращает (заголовок поста, список прямых URL полноразмерных фото).
    Сначала собирает ссылки на страницы /photo/<id> внутри поста и достаёт фото оттуда.
    """
    html = fetch_html(page_url)
    if not html:
        return fallback_title, []

    soup = BeautifulSoup(html, "html.parser")

    h1 = soup.find("h1")
    title = clean_text(h1.get_text(" ", strip=True)) if h1 else fallback_title
    if len(title) < 3:
        title = fallback_title

    photo_page_urls: list[str] = []
    seen_photo_pages = set()
    post_path_prefix = urlparse(page_url).path.rstrip("/").lower() + "/photo/"

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        full_a = urljoin(page_url, href).split("#")[0]
        p = urlparse(full_a)
        if p.netloc != urlparse(page_url).netloc:
            continue
        if post_path_prefix in p.path.lower() and full_a not in seen_photo_pages:
            seen_photo_pages.add(full_a)
            photo_page_urls.append(full_a)
            if len(photo_page_urls) >= max_images * 2:
                break

    image_urls: list[str] = []
    seen_imgs = set()

    for p_url in photo_page_urls:
        img_u = _extract_full_image_from_photo_page(p_url)
        if img_u and img_u not in seen_imgs:
            seen_imgs.add(img_u)
            image_urls.append(img_u)
        if len(image_urls) >= max_images + 2:
            break

    # Запасной вариант, если ссылок /photo/ не нашлось
    if not image_urls:
        for img in soup.find_all("img"):
            for attr in ("data-full", "data-large", "data-original", "data-src", "src"):
                val = (img.get(attr) or "").strip()
                if val:
                    full_img = urljoin(page_url, val)
                    if full_img.startswith(("http://", "https://")) and not _is_bad_img_url(full_img.lower()):
                        if full_img not in seen_imgs:
                            seen_imgs.add(full_img)
                            image_urls.append(full_img)
                    break
            if len(image_urls) >= max_images + 2:
                break

    return title, image_urls


def translate_title_ru(title: str) -> str:
    """Переводит заголовок поста на естественный русский язык."""
    clean_t = clean_text(title)
    if not gemini_client or not clean_t:
        return clean_t

    prompt = (
        "Переведи на естественный русский язык заголовок поста с сайта о знаменитостях и журналах.\n"
        "Коротко и по делу (имя/имена, шоу, журнал или съёмка). Без эмодзи и лишних слов.\n"
        "Верни только переведённый заголовок одной строкой.\n\n"
        f"Заголовок: {clean_t}"
    )

    try:
        resp = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        ru_t = clean_text((resp.text or "").splitlines()[0]) if (resp.text or "").strip() else ""
        return ru_t or clean_t
    except Exception as e:
        print(f"[TRANSLATE] Ошибка перевода через {GEMINI_MODEL}, оставляю оригинал: {e}", flush=True)
        return clean_t


def build_caption(title: str) -> str:
    safe_title = clean_text(title) or "Фотоподборка"
    return f"<b>{safe_title}</b>"[:1024]


def _is_banner_or_lowres(data: bytes) -> bool:
    if Image is None:
        return False
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
            if w < MIN_WIDTH or h < MIN_HEIGHT:
                return True
            ratio = w / max(h, 1)
            if ratio > 2.4 or ratio < 0.35:
                return True
            return False
    except Exception:
        return False


def fetch_image_bytes(
    img_url: str,
    page_url: str | None = None,
    timeout: int = 15,
    max_attempts: int = 3,
) -> tuple[bytes, str, str] | None:
    headers = {
        **BROWSER_HEADERS,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if page_url:
        headers["Referer"] = page_url

    delays = (2, 4, 7)
    proxies = _cffi_proxies()

    for attempt in range(1, max_attempts + 1):
        try:
            resp = cffi_requests.get(
                img_url,
                impersonate="chrome",
                headers=headers,
                proxies=proxies,
                timeout=timeout,
                allow_redirects=True,
            )
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "").lower().split(";")[0].strip()
            data = resp.content

            if not data or len(data) < MIN_IMG_BYTES:
                return None
            if len(data) > MAX_TG_PHOTO_BYTES:
                print(f"[IMG] Пропуск фото > 10 МБ ({len(data)} байт): {img_url}", flush=True)
                return None
            if "image/" not in content_type and content_type:
                return None
            if _is_banner_or_lowres(data):
                print(f"[IMG] Пропуск мелкого/нестандартного кадра: {img_url}", flush=True)
                return None

            if "png" in content_type:
                return data, "photo.png", "image/png"
            if "webp" in content_type:
                return data, "photo.webp", "image/webp"
            return data, "photo.jpg", "image/jpeg"

        except Exception as e:
            if attempt < max_attempts:
                wait_sec = _sleep_backoff(delays, attempt - 1)
                print(f"[IMG] Сбой скачивания ({attempt}/{max_attempts}), жду {wait_sec} сек: {e}", flush=True)
                time.sleep(wait_sec)
            else:
                print(f"[IMG] Не удалось скачать ({img_url}): {e}", flush=True)
                return None

    return None


def tg_post_with_retries(
    method: str,
    *,
    data: dict | None = None,
    files: dict | None = None,
    timeout: int = 30,
    max_attempts: int = 4,
) -> requests.Response | None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    delays = (2, 4, 8, 12)

    for attempt in range(1, max_attempts + 1):
        try:
            if files:
                for file_tuple in files.values():
                    if isinstance(file_tuple, (tuple, list)) and len(file_tuple) >= 2:
                        bio = file_tuple[1]
                        if hasattr(bio, "seek"):
                            bio.seek(0)

            with requests.Session() as session:
                resp = session.post(url, data=data, files=files, timeout=timeout)

            if resp.status_code == 429:
                retry_after = 5
                try:
                    retry_after = int(resp.json().get("parameters", {}).get("retry_after", retry_after))
                except Exception:
                    pass
                if attempt < max_attempts:
                    print(f"[TG_RETRY] 429 ({method}), жду {retry_after} сек...", flush=True)
                    time.sleep(retry_after)
                    continue
                return resp

            if resp.status_code in (500, 502, 503, 504):
                if attempt < max_attempts:
                    wait_sec = _sleep_backoff(delays, attempt - 1)
                    print(f"[TG_RETRY] HTTP {resp.status_code} ({method}), жду {wait_sec} сек...", flush=True)
                    time.sleep(wait_sec)
                    continue
                return resp

            return resp

        except NETWORK_RETRY_EXCEPTIONS as e:
            if attempt < max_attempts:
                wait_sec = _sleep_backoff(delays, attempt - 1)
                print(f"[TG_RETRY] Сетевой сбой ({method}): {e}, жду {wait_sec} сек...", flush=True)
                time.sleep(wait_sec)
                continue
            print(f"[TG_ERR] Не удалось отправить {method}: {e}", flush=True)
            return None

    return None


def send_text_fallback(text: str):
    r = tg_post_with_retries(
        "sendMessage",
        data={"chat_id": TARGET_CHAT_ID, "text": text[:4096], "parse_mode": "HTML"},
        timeout=20,
    )
    if r is not None and r.ok:
        print("[TG] Отправлен заголовок в личку", flush=True)
    else:
        status = r.status_code if r is not None else "NO_CONN"
        body = r.text if r is not None else ""
        print(f"[TG] Ошибка отправки текста ({status}): {body}", flush=True)


def send_gallery_post(title: str, page_url: str, image_urls: list[str]):
    caption = build_caption(title)

    downloaded: list[tuple[bytes, str, str]] = []
    for url in image_urls:
        item = fetch_image_bytes(url, page_url=page_url)
        if item:
            downloaded.append(item)
            if len(downloaded) >= MAX_IMAGES_PER_POST:
                break

    if not downloaded:
        print(f"[TG] Подходящих фото нет, шлю только заголовок в личку: {title}", flush=True)
        send_text_fallback(caption)
        return

    if len(downloaded) == 1:
        img_bytes, filename, mime_type = downloaded[0]
        r = tg_post_with_retries(
            "sendPhoto",
            data={"chat_id": TARGET_CHAT_ID, "caption": caption, "parse_mode": "HTML"},
            files={"photo": (filename, io.BytesIO(img_bytes), mime_type)},
        )
        if r is not None and r.ok:
            print("[TG] Отправлено 1 фото в личку", flush=True)
        else:
            status = r.status_code if r is not None else "NO_CONN"
            body = r.text if r is not None else ""
            print(f"[TG] Ошибка sendPhoto ({status}): {body}", flush=True)
            send_text_fallback(caption)
        return

    media = []
    files = {}
    for idx, (img_bytes, filename, mime_type) in enumerate(downloaded[:MAX_IMAGES_PER_POST]):
        attach_key = f"photo_{idx}"
        entry_media = {"type": "photo", "media": f"attach://{attach_key}"}
        if idx == 0:
            entry_media["caption"] = caption
            entry_media["parse_mode"] = "HTML"
        media.append(entry_media)
        files[attach_key] = (filename, io.BytesIO(img_bytes), mime_type)

    r = tg_post_with_retries(
        "sendMediaGroup",
        data={"chat_id": TARGET_CHAT_ID, "media": json.dumps(media, ensure_ascii=False)},
        files=files,
        timeout=45,
    )
    if r is not None and r.ok:
        print(f"[TG] Отправлен альбом из {len(media)} фото в личку", flush=True)
    else:
        status = r.status_code if r is not None else "NO_CONN"
        body = r.text if r is not None else ""
        print(f"[TG] Ошибка sendMediaGroup ({status}): {body}", flush=True)
        send_text_fallback(caption)


def run():
    print(f"[START] Бот для {TARGET_PAGE_URL} запущен (личка: {TARGET_CHAT_ID})...", flush=True)
    first_run = True

    while True:
        try:
            items = extract_latest_items(TARGET_PAGE_URL, limit=RECENT_POSTS_WINDOW)
            print(f"[SCAN] Найдено свежих постов (окно {RECENT_POSTS_WINDOW}): {len(items)}", flush=True)

            if first_run and items:
                for item in items[1:]:
                    seen_links.add(item["link"])
                batch = items[:1]
            else:
                batch = items

            unseen_batch = [it for it in batch if it.get("link") and it["link"] not in seen_links]
            print(f"[SCAN] Новых среди них: {len(unseen_batch)}", flush=True)

            for item in reversed(unseen_batch):
                link = item["link"]
                seen_links.add(link)

                fallback_title = item["title"]
                print(f"[NEW] {fallback_title[:70]} -> {link}", flush=True)

                raw_title, images = parse_gallery_page(link, fallback_title)
                ru_title = translate_title_ru(raw_title)
                print(
                    f"[GALLERY] Заголовок RU: {ru_title[:70]} | Кандидатов фото: {len(images)}",
                    flush=True,
                )
                send_gallery_post(ru_title, link, images)
                print(f"[DONE] Готово: {ru_title}", flush=True)
                time.sleep(5)

            first_run = False

        except Exception as e:
            print(f"[ERROR] Ошибка цикла: {e}", flush=True)
            print(traceback.format_exc(), flush=True)

        print(f"[SLEEP] Жду {CHECK_INTERVAL} сек...", flush=True)
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    start_health_server()
    run()
