"""Фоновый парсер-монитор новых вакансий в Астане с https://jumys.kaspi.kz."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import logging
import os
from pathlib import Path
import random
import signal
import sys
import time
from typing import Any

from dotenv import load_dotenv
import requests


API_LISTING_URL = "https://jumys.kaspi.kz/app/web/listing/main"
BASE_SITE_URL = "https://jumys.kaspi.kz"
REGION_KEY = "kz/akm/astana"
CATEGORY_ID = 741
CATEGORY_ALIAS = "vakansii"

DEFAULT_CHECK_INTERVAL = 180
JITTER_SECONDS = 15.0
REQUEST_TIMEOUT = 15
PAGE_LIMIT = 48
INITIAL_SEED_PAGES = 3
MAX_FETCH_RETRIES = 3

PLACEHOLDER_TOKENS = {
    "",
    "your_telegram_bot_token_here",
    "your_telegram_chat_id_here",
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Accept-Language": "ru",
    "X-App-Language": "ru",
    "Origin": BASE_SITE_URL,
    "Referer": f"{BASE_SITE_URL}/astana/rabota/vakansii/",
}

logger = logging.getLogger("kaspi_monitor")


@dataclass(frozen=True)
class Config:
    """Настройки монитора, загруженные из переменных окружения."""

    bot_token: str
    chat_id: str
    check_interval: int
    seen_file: Path

    @property
    def telegram_configured(self) -> bool:
        """Проверяет, заданы ли реальные креды Telegram."""
        return (
            self.bot_token not in PLACEHOLDER_TOKENS
            and self.chat_id not in PLACEHOLDER_TOKENS
        )


def configure_logging() -> None:
    """Настраивает логирование с UTF-8 выводом в консоль."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def load_config(base_dir: Path) -> Config:
    """Загружает конфигурацию из .env файла и окружения."""
    load_dotenv(base_dir / ".env")

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    raw_interval = os.getenv("CHECK_INTERVAL", str(DEFAULT_CHECK_INTERVAL)).strip()

    try:
        check_interval = max(10, int(raw_interval))
    except ValueError:
        logger.warning(
            "Некорректный CHECK_INTERVAL=%r, используется значение по умолчанию %d сек.",
            raw_interval,
            DEFAULT_CHECK_INTERVAL,
        )
        check_interval = DEFAULT_CHECK_INTERVAL

    seen_file_env = os.getenv("SEEN_FILE", "").strip()
    seen_file = Path(seen_file_env) if seen_file_env else (base_dir / "seen_vacancies.json")
    return Config(
        bot_token=bot_token,
        chat_id=chat_id,
        check_interval=check_interval,
        seen_file=seen_file,
    )


def load_seen_ids(seen_file: Path) -> set[int]:
    """Читает множество обработанных ID вакансий из JSON-файла."""
    if not seen_file.exists():
        return set()

    try:
        content = seen_file.read_text(encoding="utf-8").strip()
        if not content:
            return set()
        data = json.loads(content)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Не удалось прочитать %s (%s). Начинаем с пустой базы.", seen_file.name, exc)
        return set()

    if isinstance(data, dict):
        raw_ids = data.get("seen_ids", [])
    elif isinstance(data, list):
        raw_ids = data
    else:
        return set()

    result: set[int] = set()
    for item in raw_ids:
        try:
            result.add(int(item))
        except (TypeError, ValueError):
            continue
    return result


def save_seen_ids(seen_file: Path, seen_ids: set[int]) -> None:
    """Атомарно сохраняет список обработанных ID в JSON-файл."""
    payload = {
        "region": REGION_KEY,
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "count": len(seen_ids),
        "seen_ids": sorted(seen_ids),
    }
    seen_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = seen_file.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, seen_file)


def fetch_vacancies_page(
    session: requests.Session,
    offset: int = 0,
    limit: int = PAGE_LIMIT,
) -> list[dict[str, Any]]:
    """Запрашивает страницу вакансий Астаны через POST /app/web/listing/main с ретраями."""
    payload = {
        "region": REGION_KEY,
        "category": {"id": CATEGORY_ID, "alias": CATEGORY_ALIAS},
        "limit": limit,
        "offset": offset,
        "sort": {"key": "date", "order": "desc"},
    }

    last_error: Exception | None = None
    for attempt in range(1, MAX_FETCH_RETRIES + 1):
        try:
            response = session.post(
                API_LISTING_URL,
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code in (429, 500, 502, 503, 504):
                raise requests.exceptions.HTTPError(
                    f"HTTP {response.status_code} от сервера Kaspi",
                    response=response,
                )
            response.raise_for_status()
            data = response.json()
            adverts = data.get("adverts")
            if not isinstance(adverts, list):
                raise ValueError(f"Неожиданная структура ответа API: отсутствует список adverts")
            return adverts
        except (requests.exceptions.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < MAX_FETCH_RETRIES:
                backoff = min(2 ** attempt + random.uniform(0.2, 1.2), 15.0)
                logger.warning(
                    "Ошибка запроса страницы (offset=%d, попытка %d/%d): %s. Повтор через %.1f сек.",
                    offset,
                    attempt,
                    MAX_FETCH_RETRIES,
                    exc,
                    backoff,
                )
                time.sleep(backoff)

    assert last_error is not None
    raise last_error


def collect_vacancies(
    session: requests.Session,
    pages: int = 1,
    limit: int = PAGE_LIMIT,
) -> list[dict[str, Any]]:
    """Собирает и дедуплицирует вакансии с заданного количества страниц."""
    unique_by_id: dict[int, dict[str, Any]] = {}
    for page_idx in range(pages):
        offset = page_idx * limit
        adverts = fetch_vacancies_page(session, offset=offset, limit=limit)
        for advert in adverts:
            raw_id = advert.get("id")
            if raw_id is None:
                continue
            try:
                vid = int(raw_id)
            except (TypeError, ValueError):
                continue
            unique_by_id.setdefault(vid, advert)

        if len(adverts) < limit:
            break
        if page_idx + 1 < pages:
            time.sleep(random.uniform(0.4, 1.0))

    return list(unique_by_id.values())


def build_vacancy_url(advert: dict[str, Any]) -> str:
    """Формирует прямую каноническую ссылку на вакансию."""
    vid = advert["id"]
    alias = str(advert.get("alias") or "").strip()
    if alias:
        return f"{BASE_SITE_URL}/a/{alias}-{vid}"
    return f"{BASE_SITE_URL}/a/{vid}"


def format_iso_datetime(raw_value: Any) -> str:
    """Форматирует ISO-дату в читаемый вид ДД.ММ.ГГГГ ЧЧ:ММ:СС."""
    raw = str(raw_value or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw)
        return dt.strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        return raw


def truncate_text(text: str, max_len: int = 500) -> str:
    """Нормализует пробелы и ограничивает длину описания."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def format_telegram_message(advert: dict[str, Any]) -> str:
    """Формирует HTML-уведомление для отправки в Telegram."""
    title = html.escape(str(advert.get("title") or "Без названия"), quote=True)
    price = html.escape(str(advert.get("price") or "Не указана"), quote=True)
    city = str(advert.get("address") or advert.get("region") or "Астана").strip()
    city_escaped = html.escape(city, quote=True)

    company_raw = advert.get("companyName")
    if not company_raw and isinstance(advert.get("owner"), dict):
        company_raw = advert["owner"].get("name")

    url = html.escape(build_vacancy_url(advert), quote=True)

    lines = [
        "🆕 <b>Новая вакансия в Астане</b>",
        "",
        f"📌 <b>{title}</b>",
        f"💰 <b>Зарплата:</b> {price}",
        f"📍 <b>Город / адрес:</b> {city_escaped}",
    ]

    if company_raw:
        lines.append(f"🏢 <b>Работодатель:</b> {html.escape(str(company_raw), quote=True)}")

    schedule = str(advert.get("workSchedule") or "").strip()
    experience = str(advert.get("experience") or "").strip()
    details = [part for part in (schedule, experience) if part]
    if details:
        lines.append(f"🕒 <b>Условия:</b> {html.escape(' • '.join(details), quote=True)}")

    published = format_iso_datetime(advert.get("date"))
    applied = advert.get("appliedServices")
    bumped = format_iso_datetime(applied.get("up")) if isinstance(applied, dict) else ""
    if published:
        date_line = f"📅 <b>Добавлено:</b> {html.escape(published, quote=True)}"
        if bumped:
            date_line += f" (поднято {html.escape(bumped, quote=True)})"
        lines.append(date_line)

    description = truncate_text(str(advert.get("text") or ""))
    if description:
        lines.extend(["", f"📝 <b>Описание:</b> {html.escape(description, quote=True)}"])

    lines.extend(["", f'🔗 <a href="{url}">Открыть вакансию</a>'])
    return "\n".join(lines)


def send_telegram_message(
    session: requests.Session,
    bot_token: str,
    chat_id: str,
    text: str,
) -> bool:
    """Отправляет HTML-сообщение через Telegram Bot API с обработкой таймаутов и 429."""
    tg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    for attempt in range(1, MAX_FETCH_RETRIES + 1):
        try:
            response = session.post(tg_url, json=payload, timeout=REQUEST_TIMEOUT)
            if response.status_code == 429:
                retry_after = 5
                try:
                    retry_after = int(response.json().get("parameters", {}).get("retry_after", 5))
                except (ValueError, TypeError):
                    pass
                logger.warning("Telegram rate limit (429), пауза %d сек.", retry_after)
                time.sleep(retry_after + 0.5)
                continue

            if 400 <= response.status_code < 500:
                logger.error(
                    "Telegram отклонил запрос (%d): %s",
                    response.status_code,
                    response.text,
                )
                return False

            response.raise_for_status()
            body = response.json()
            if not body.get("ok"):
                logger.error("Telegram API вернул ошибку: %s", body)
                return False
            return True
        except (requests.exceptions.RequestException, ValueError) as exc:
            logger.warning(
                "Ошибка отправки в Telegram (попытка %d/%d): %s",
                attempt,
                MAX_FETCH_RETRIES,
                exc,
            )
            if attempt < MAX_FETCH_RETRIES:
                time.sleep(2 * attempt)

    return False


def run_check_cycle(session: requests.Session, config: Config, seen_ids: set[int]) -> set[int]:
    """Выполняет один цикл проверки: первичный сбор или поиск и отправку новых вакансий."""
    is_initial_seed = len(seen_ids) == 0
    pages = INITIAL_SEED_PAGES if is_initial_seed else 1
    adverts = collect_vacancies(session, pages=pages, limit=PAGE_LIMIT)

    if is_initial_seed:
        new_ids = {int(a["id"]) for a in adverts}
        seen_ids.update(new_ids)
        save_seen_ids(config.seen_file, seen_ids)
        logger.info(
            "Первичная инициализация: сохранено %d текущих вакансий в %s (уведомления не отправлены).",
            len(seen_ids),
            config.seen_file.name,
        )
        return seen_ids

    new_adverts = [a for a in adverts if int(a["id"]) not in seen_ids]
    if not new_adverts:
        logger.info("Новых вакансий нет (проверено %d, всего в базе %d).", len(adverts), len(seen_ids))
        return seen_ids

    # Отправляем от более старых к самым новым, чтобы в чате порядок был естественным
    new_adverts.sort(key=lambda item: str(item.get("date") or ""))
    logger.info("Найдено новых вакансий: %d.", len(new_adverts))

    sent_count = 0
    for advert in new_adverts:
        vid = int(advert["id"])
        title = advert.get("title")
        url = build_vacancy_url(advert)

        if not config.telegram_configured:
            logger.warning(
                "Telegram не настроен (.env): [ID=%d] %s (%s)",
                vid,
                title,
                url,
            )
            seen_ids.add(vid)
            continue

        message = format_telegram_message(advert)
        if send_telegram_message(session, config.bot_token, config.chat_id, message):
            seen_ids.add(vid)
            sent_count += 1
            logger.info("Отправлено в Telegram: [ID=%d] %s", vid, title)
            time.sleep(0.4)
        else:
            logger.error("Не удалось отправить [ID=%d] %s — повторим на следующей проверке.", vid, title)

    save_seen_ids(config.seen_file, seen_ids)
    if config.telegram_configured:
        logger.info("Цикл завершен: отправлено %d из %d новых вакансий.", sent_count, len(new_adverts))
    return seen_ids


def compute_sleep_seconds(base_interval: int) -> float:
    """Возвращает интервал ожидания со случайным разбросом ±15 секунд."""
    jitter = random.uniform(-JITTER_SECONDS, JITTER_SECONDS)
    return max(5.0, base_interval + jitter)


def parse_args() -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description="Монитор новых вакансий в Астане с сайта jumys.kaspi.kz",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Выполнить один цикл проверки (или первичную инициализацию) и завершиться.",
    )
    return parser.parse_args()


def main() -> int:
    """Точка входа скрипта мониторинга."""
    configure_logging()
    args = parse_args()
    base_dir = Path(__file__).resolve().parent
    config = load_config(base_dir)

    if not config.telegram_configured:
        logger.warning(
            "BOT_TOKEN или CHAT_ID не заданы в .env — уведомления в Telegram отправляться не будут."
        )

    seen_ids = load_seen_ids(config.seen_file)
    logger.info(
        "Запуск монитора Kaspi Jumys (Астана). Интервал: %d сек (±%d сек). В базе ID: %d.",
        config.check_interval,
        int(JITTER_SECONDS),
        len(seen_ids),
    )

    stop_requested = False

    def handle_stop(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        logger.info("Получен сигнал завершения (%s). Останавливаемся...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_stop)

    with requests.Session() as session:
        session.headers.update(DEFAULT_HEADERS)

        while not stop_requested:
            try:
                seen_ids = run_check_cycle(session, config, seen_ids)
            except (requests.exceptions.RequestException, ValueError) as exc:
                logger.error("Сбой при проверке вакансий: %s", exc)
            except Exception:
                logger.exception("Непредвиденная ошибка в цикле мониторинга")

            if args.once or stop_requested:
                break

            sleep_for = compute_sleep_seconds(config.check_interval)
            logger.info("Следующая проверка через %.1f сек.", sleep_for)
            end_time = time.monotonic() + sleep_for
            while not stop_requested and time.monotonic() < end_time:
                time.sleep(min(1.0, max(0.0, end_time - time.monotonic())))

    logger.info("Монитор остановлен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
