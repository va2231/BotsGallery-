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

BOT_TOKEN = os.environ["BOT_TOKEN"]
TARGET_CHAT_ID = os.environ["ADMIN_ID"]

# Страница свежих обновлений для теста (можно поменять на конкретный раздел/страницу)
TARGET_PAGE_URL = "https://theplace-2.com/forum"

CHECK_INTERVAL = 600  # Проверка каждые 10 минут
MAX_IMAGES_PER_POST = 10  # Лимит альбома в Telegram
MAX_TG_PHOTO_BYTES = 10_485_760  # Лимит 10 МБ на фото в Telegram Bot API

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

NETWORK_RETRY_EXCEPTIONS = (
    ConnectionResetError,
    ConnectionAbortedError,
    ConnectionError,
    TimeoutError,
    requests.exceptions.RequestException,
)

seen_links = set()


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


def fetch_html(url: str, timeout: int = 15, max_attempts: int = 3) -> str | None:
    delays = (2, 4, 7)
    for attempt in range(1, max_attempts + 1):
        try:
            with requests.Session() as session:
                resp = session.get(url, headers=BROWSER_HEADERS, timeout=timeout, allow_redirects=True)
                resp.raise_for_status()
                return resp.text
        except NETWORK_RETRY_EXCEPTIONS as e:
            if attempt < max_attempts:
                wait_sec = _sleep_backoff(delays, attempt - 1)
                print(f"[HTTP] Сбой при загрузке {url} ({attempt}/{max_attempts}), жду {wait_sec} сек: {e}", flush=True)
                time.sleep(wait_sec)
            else:
                print(f"[HTTP] Не удалось загрузить {url}: {e}", flush=True)
                return None
        except Exception as e:
            print(f"[HTTP] Ошибка при загрузке {url}: {e}", flush=True)
            return None
    return None


def extract_latest_items(index_url: str, limit: int = 5) -> list[dict]:
    """Достаёт свежие ссылки на галереи/темы со страницы индекса."""
    html = fetch_html(index_url)
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(index_url).netloc
    items: list[dict] = []
    seen_local = set()

    skip_paths = ("/login", "/register", "/search", "/rules", "/faq", "/contact", "#")

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(skip_paths) or href.startswith("javascript:"):
            continue

        full_url = urljoin(index_url, href).split("#")[0]
        parsed = urlparse(full_url)
        if parsed.netloc != base_host:
            continue
        if full_url.rstrip("/") == index_url.rstrip("/"):
            continue
        if full_url in seen_local:
            continue

        title = " ".join(a.get_text(" ", strip=True).split())
        # Отсекаем короткие служебные ссылки вроде "Next", "Page 2", цифр пагинации
        if len(title) < 4 or title.isdigit() or title.lower() in ("next", "prev", "previous", "home"):
            continue

        seen_local.add(full_url)
        items.append({"title": title, "link": full_url})
        if len(items) >= limit:
            break

    return items


def extract_gallery_images(page_url: str, max_images: int = MAX_IMAGES_PER_POST) -> list[str]:
    """Собирает уникальные URL изображений со страницы галереи."""
    html = fetch_html(page_url)
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    urls: list[str] = []
    seen_imgs = set()

    def add_url(raw_url: str | None):
        if not raw_url:
            return
        full = urljoin(page_url, raw_url.strip())
        low = full.lower()
        if not full.startswith(("http://", "https://")):
            return
        if any(skip in low for skip in ("logo", "icon", "avatar", "sprite", "1x1", "banner", ".svg", ".gif")):
            return
        if full not in seen_imgs:
            seen_imgs.add(full)
            urls.append(full)

    og = soup.find("meta", property="og:image")
    if og:
        add_url(og.get("content"))

    for img in soup.find_all("img"):
        for attr in ("data-src", "data-lazy-src", "data-original", "src"):
            val = img.get(attr)
            if val:
                add_url(val)
                break
        if len(urls) >= max_images:
            break

    return urls[:max_images]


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

    for attempt in range(1, max_attempts + 1):
        try:
            with requests.Session() as session:
                resp = session.get(img_url, headers=headers, timeout=timeout, allow_redirects=True)
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower().split(";")[0].strip()
                data = resp.content

                if not data or len(data) <= 2048:
                    return None
                if len(data) > MAX_TG_PHOTO_BYTES:
                    print(f"[IMG] Пропуск фото > 10 МБ ({len(data)} байт): {img_url}", flush=True)
                    return None
                if "image/" not in content_type and content_type:
                    return None

                if "png" in content_type:
                    return data, "photo.png", "image/png"
                if "webp" in content_type:
                    return data, "photo.webp", "image/webp"
                return data, "photo.jpg", "image/jpeg"

        except NETWORK_RETRY_EXCEPTIONS as e:
            if attempt < max_attempts:
                wait_sec = _sleep_backoff(delays, attempt - 1)
                print(f"[IMG] Сетевой сбой ({attempt}/{max_attempts}), жду {wait_sec} сек: {e}", flush=True)
                time.sleep(wait_sec)
            else:
                print(f"[IMG] Не удалось скачать ({img_url}): {e}", flush=True)
                return None
        except Exception as e:
            print(f"[IMG] Ошибка скачивания ({img_url}): {e}", flush=True)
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
        print("[TG] Отправлен текстовый фолбэк", flush=True)
    else:
        status = r.status_code if r is not None else "NO_CONN"
        body = r.text if r is not None else ""
        print(f"[TG] Ошибка текстового фолбэка ({status}): {body}", flush=True)


def send_gallery_post(title: str, page_url: str, image_urls: list[str]):
    safe_title = re.sub(r"[<>]", "", title or "Галерея")
    caption = f"<b>{safe_title}</b>\n\n{page_url}"[:1024]

    downloaded: list[tuple[bytes, str, str]] = []
    for url in image_urls:
        item = fetch_image_bytes(url, page_url=page_url)
        if item:
            downloaded.append(item)

    if not downloaded:
        print(f"[TG] Подходящих фото нет, шлю текстом со ссылкой: {safe_title}", flush=True)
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
            print("[TG] Отправлено 1 фото", flush=True)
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
        print(f"[TG] Отправлен альбом из {len(media)} фото", flush=True)
    else:
        status = r.status_code if r is not None else "NO_CONN"
        body = r.text if r is not None else ""
        print(f"[TG] Ошибка sendMediaGroup ({status}): {body}", flush=True)
        send_text_fallback(caption)


def run():
    print(f"[START] Тестовый бот для {TARGET_PAGE_URL} запущен...", flush=True)
    first_run = True

    while True:
        try:
            items = extract_latest_items(TARGET_PAGE_URL, limit=5)
            print(f"[SCAN] Найдено ссылок-кандидатов: {len(items)}", flush=True)

            if first_run and items:
                for item in items[1:]:
                    seen_links.add(item["link"])
                batch = items[:1]
            else:
                batch = items

            for item in reversed(batch):
                link = item["link"]
                if not link or link in seen_links:
                    continue
                seen_links.add(link)

                title = item["title"]
                print(f"[NEW] {title[:70]} -> {link}", flush=True)

                images = extract_gallery_images(link)
                print(f"[GALLERY] Найдено фото-кандидатов: {len(images)}", flush=True)
                send_gallery_post(title, link, images)
                print(f"[DONE] Готово: {title}", flush=True)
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
