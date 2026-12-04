"""Bot Telegram (aiogram v3): przyjmuje linki do kolejki SQLite; worker w tle przetwarza je i odpisuje.

Uruchom: python -m ai_collector.telegram_bot (z EnvironmentFile=/etc/ai-tools-collector/env)
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import LinkPreviewOptions, Message, ReplyParameters

from . import ingest_queue as q
from .config import Settings
from .db import open_initialized
from .pipeline import Pipeline, PermanentError
from .repository import queue_stats, search_tools, tool_count
from .transient import is_transient
from .url_utils import extract_urls, normalize_url

log = logging.getLogger("ai_collector.bot")
EX_CONFIG = 78  # systemd: RestartPreventExitStatus=78 — brak konfiguracji nie powoduje pętli restartów
TG_LIMIT = 4000

HELP = (
    "Wyślij link (YouTube, TikTok, Instagram, GitHub albo strona narzędzia) — dodam go do kolejki, "
    "znajdę opisane narzędzia AI, sprawdzę GitHuba i zapiszę do bazy.\n\n"
    "/status — stan kolejki i bazy\n/szukaj <słowa> — wyszukiwanie w bazie"
)


def split_message(text: str, limit: int = TG_LIMIT) -> list[str]:
    parts, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            parts.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        parts.append(cur)
    return parts or [""]


def links_from_message(message: Message) -> list[str]:
    text = message.text or message.caption or ""
    urls = extract_urls(text)
    for ent in (message.entities or []) + (message.caption_entities or []):
        if ent.type == "text_link" and ent.url:
            urls.append(ent.url)
    seen, out = set(), []
    for u in urls:
        n = normalize_url(u)
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


async def send(bot: Bot, chat_id: int, text: str, reply_to: int | None = None) -> None:
    for i, chunk in enumerate(split_message(text)):
        await bot.send_message(
            chat_id, chunk,
            reply_parameters=ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
            if (reply_to and i == 0) else None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


class QueueWorker:
    """Jeden worker, zadania po kolei (mało RAM-u na CT100). Pipeline działa w wątku."""

    def __init__(self, settings: Settings, bot: Bot):
        self.settings = settings
        self.bot = bot
        self.wake = asyncio.Event()
        self.conn: sqlite3.Connection = open_initialized(settings.db_path)
        self._pipeline: Pipeline | None = None

    @property
    def pipeline(self) -> Pipeline:
        if self._pipeline is None:
            self._pipeline = Pipeline(self.settings, self.conn)
        return self._pipeline

    async def run(self) -> None:
        n = await asyncio.to_thread(q.reset_stale, self.conn, self.settings.max_attempts)
        if n:
            log.info("przywrócono %d przerwanych zadań", n)
        while True:
            try:
                job = await asyncio.to_thread(q.claim_next, self.conn, self.settings.max_attempts)
            except sqlite3.Error:
                log.exception("błąd kolejki")
                await asyncio.sleep(10)
                continue
            if job is None:
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=30)
                except TimeoutError:
                    pass
                continue
            await self.process(job)

    async def process(self, job: q.Job) -> None:
        log.info("zadanie #%d (próba %d): %s", job.id, job.attempts, job.url)
        try:
            result = await asyncio.to_thread(self.pipeline.run, job.url)
            summary = result.summary()
            await asyncio.to_thread(q.finish, self.conn, job.id, summary)
            await self.notify(job, summary)
        except PermanentError as exc:
            await asyncio.to_thread(q.fail, self.conn, job.id, str(exc), False)
            await self.notify(job, f"❌ {job.url}\n{exc}")
        except Exception as exc:  # noqa: BLE001
            if is_transient(exc):
                delay = await asyncio.to_thread(q.postpone, self.conn, job.id, f"{type(exc).__name__}: {exc}")
                if delay is not None:
                    log.warning("zadanie #%d: błąd przejściowy (%s: %s) — ponowię za %d min",
                                job.id, type(exc).__name__, str(exc)[:200], delay // 60)
                    return
            log.exception("zadanie #%d nieudane", job.id)
            retry = job.attempts < self.settings.max_attempts
            await asyncio.to_thread(q.fail, self.conn, job.id, f"{type(exc).__name__}: {exc}", retry)
            if not retry:
                await self.notify(job, f"❌ {job.url}\nNie udało się po {job.attempts} próbach: "
                                       f"{type(exc).__name__}: {str(exc)[:500]}")

    async def notify(self, job: q.Job, text: str) -> None:
        if not job.chat_id:
            return
        try:
            await send(self.bot, job.chat_id, text, job.reply_to_message_id)
        except Exception:  # noqa: BLE001 — wynik i tak jest w bazie (result_summary)
            log.exception("nie wysłano odpowiedzi do %s", job.chat_id)


def build_router(settings: Settings, conn: sqlite3.Connection, worker: QueueWorker) -> Router:
    router = Router()
    allowed = settings.telegram_allowed_chat_ids
    router.message.filter(F.chat.id.in_(allowed))

    @router.message(Command("start", "help", "pomoc"))
    async def cmd_help(message: Message) -> None:
        await message.answer(HELP)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        stats = queue_stats(conn)
        qline = ", ".join(f"{k}: {v}" for k, v in sorted(stats.items())) or "pusta"
        await message.answer(f"Narzędzi w bazie: {tool_count(conn)}\nKolejka: {qline}")

    @router.message(Command("szukaj", "search"))
    async def cmd_search(message: Message, command: CommandObject) -> None:
        if not command.args:
            await message.answer("Użycie: /szukaj <słowa kluczowe>")
            return
        hits = search_tools(conn, command.args, limit=8)
        if not hits:
            await message.answer("Brak wyników.")
            return
        lines = [f"• {h['name']} [{h['category'] or '-'}]"
                 f"{' (alternatywa)' if h['status'] == 'alternative' else ''}\n  {h['summary_short'] or ''}\n"
                 f"  {h['canonical_url']}" for h in hits]
        await send(message.bot, message.chat.id, "\n".join(lines))

    @router.message(F.text | F.caption)
    async def on_links(message: Message) -> None:
        links = links_from_message(message)
        if not links:
            await message.answer("Nie widzę linku. " + HELP.split("\n\n")[0])
            return
        replies = []
        for url in links[:10]:
            job_id, dup = q.enqueue(conn, url, message.chat.id, message.message_id)
            replies.append(f"{'⏳ już w kolejce' if dup else '📥 dodano'} #{job_id}: {url}")
        worker.wake.set()
        await message.reply("\n".join(replies), link_preview_options=LinkPreviewOptions(is_disabled=True))

    return router


async def log_unauthorized(message: Message) -> None:
    log.warning("wiadomość z nieautoryzowanego czatu chat_id=%s (%s) — zignorowano",
                message.chat.id, message.chat.type)


def build_discovery_router() -> Router:
    """Tryb rozpoznania (pusty TELEGRAM_ALLOWED_CHAT_ID): bot tylko podaje chat_id, niczego nie przetwarza."""
    router = Router()

    @router.message()
    async def tell_chat_id(message: Message) -> None:
        log.warning("tryb rozpoznania: wiadomość z chat_id=%s (%s)", message.chat.id, message.chat.type)
        await message.answer(f"Twój chat_id: {message.chat.id}\nWpisz go do TELEGRAM_ALLOWED_CHAT_ID w "
                             f"/etc/ai-tools-collector/env i zrestartuj usługę ai-tools-bot.")

    return router


async def run_discovery(settings: Settings) -> int:
    log.warning("TELEGRAM_ALLOWED_CHAT_ID jest pusty — tryb rozpoznania: napisz cokolwiek do bota, "
                "a odpowie Twoim chat_id (linki NIE są przetwarzane)")
    bot = Bot(settings.telegram_bot_token)
    dp = Dispatcher()
    dp.include_router(build_discovery_router())
    await dp.start_polling(bot, allowed_updates=["message"])
    return 0


async def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    missing = settings.missing_for_bot()
    if not settings.telegram_bot_token:
        log.error("brak wartości w /etc/ai-tools-collector/env: %s", ", ".join(missing))
        return EX_CONFIG
    if not settings.telegram_allowed_chat_ids:
        return await run_discovery(settings)
    if missing:
        log.error("brak wartości w /etc/ai-tools-collector/env: %s", ", ".join(missing))
        return EX_CONFIG

    bot = Bot(settings.telegram_bot_token)
    conn = open_initialized(settings.db_path)
    worker = QueueWorker(settings, bot)
    dp = Dispatcher()
    dp.include_router(build_router(settings, conn, worker))
    fallback = Router()  # tylko obce czaty (dozwolone bez tekstu, np. samo zdjęcie, są tu pomijane po cichu)
    fallback.message(~F.chat.id.in_(settings.telegram_allowed_chat_ids))(log_unauthorized)
    dp.include_router(fallback)

    worker_task: asyncio.Task | None = None

    async def on_startup() -> None:
        nonlocal worker_task
        me = await bot.get_me()
        log.info("bot @%s uruchomiony; dozwolone czaty: %s", me.username, sorted(settings.telegram_allowed_chat_ids))
        worker_task = asyncio.create_task(worker.run(), name="queue_worker")

    async def on_shutdown() -> None:
        if worker_task:
            worker_task.cancel()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    await dp.start_polling(bot, allowed_updates=["message"])
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
