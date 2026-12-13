# main.pу
import os
import json
import calendar
import asyncio
import aiohttp
import logging
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Dict, Any, Optional, List
from collections import defaultdict
import random
import re
import time
from io import BytesIO
from functools import wraps
from contextlib import asynccontextmanager
import contextlib
from uuid import uuid4

from natal_engine import calculate_natal_chart, calculate_natal_chart_without_time
from agents.location_agent import (
    resolve_location,
    LocationAmbiguousError,
    LocationNotFoundError,
    LocationServiceError,
)
from agents.natal_qa import validate_natal_chart
from agents.orchestrator import calculate_verified_natal
from agents.interpretation_agent import generate_verified_report
from agents.forecast_engine import (
    calculate_daily_sky,
    calculate_personal_day,
    build_period_sky_summary,
    build_period_moon_signs,
)
from agents.forecast_agent import build_forecast_plan, render_forecast_context
from agents.forecast_qa import (
    validate_forecast,
    ensure_period_number_heading,
    remove_unverified_position_sentences,
    remove_unverified_lunar_position_sentences,
    remove_unverified_lunar_sequence_sentences,
)
from payments.crypto_pay import create_test_invoice, get_invoice, get_me, CryptoPayError
from palmistry_engine import analyze_palm_image, render_palm_overlay

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks, Depends
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from aiogram import Bot, Dispatcher, Router, types
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Update
)

# =====================
# CONFIG & LOGGING
# =====================

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
BASE_URL = os.getenv("BASE_URL", "https://your-domain.com")
ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS", "260219938").split(",")))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "your-admin-token")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "your-secret-token")
MODEL_NAME = os.getenv("MODEL_NAME", "openai/gpt-oss-20b")
KEEP_ALIVE_INTERVAL = int(os.getenv("KEEP_ALIVE_INTERVAL", "600"))  # секунд, по умолчанию 10 мин
WEBHOOK_PATH = "/webhook"
ADMIN_PATH = "/admin"
PORT = int(os.getenv("PORT", 8000))
USE_POLLING = os.getenv("USE_POLLING", "false").lower() == "true"
# Telegram Stars price for the full natal chart. XTR = Telegram Stars.
NATAL_FULL_STARS = int(os.getenv("NATAL_FULL_STARS", "250"))

# Rate limiting
limiter = Limiter(key_func=get_remote_address)

# =====================
# PYDANTIC MODELS
# =====================

class UserCreate(BaseModel):
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None

class UserStats(BaseModel):
    user_id: str
    username: Optional[str]
    first_name: Optional[str]
    last_name: Optional[str]
    joined: str
    last_active: str
    total_requests: int = 0

class StatsResponse(BaseModel):
    total_users: int
    active_users: int
    inactive_users: int
    calculations: int
    compatibility_checks: int
    forecasts: int
    horoscopes: int
    daily_stats: Dict[str, int]
    popular_features: Dict[str, int]

class DateModel(BaseModel):
    date_str: str

    @field_validator('date_str')
    def validate_date(cls, v):
        try:
            datetime.strptime(v, "%d.%m.%Y")
            return v
        except ValueError as exc:
            raise ValueError("Invalid date format. Use DD.MM.YYYY") from exc

class DualDateModel(BaseModel):
    date1: str
    date2: str

    @field_validator('date1', 'date2')
    def validate_date(cls, v):
        try:
            datetime.strptime(v, "%d.%m.%Y")
            return v
        except ValueError as exc:
            raise ValueError("Invalid date format. Use DD.MM.YYYY") from exc

# =====================
# STORAGE CLASS
# =====================

class Storage:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users: Dict[str, Dict] = {}
        self.stats: Dict = {}
        self.personalization: Dict = {}
        self._load_all()
        self._last_save = time.time()

    def _load_all(self):
        self.users = self._load_json("users.json", {})
        self.stats = self._load_json("stats.json", self._default_stats())
        self.personalization = self._load_json(
            "personalization.json",
            {"user_preferences": {}, "user_history": {}},
        )

    def _load_json(self, filename: str, default: Any) -> Any:
        path = Path(filename)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                logger.error("Corrupted %s, using default", filename)
                return default
        return default

    def _default_stats(self) -> Dict:
        return {
            "total_users": 0,
            "active_users": 0,
            "inactive_users": 0,
            "calculations": 0,
            "compatibility_checks": 0,
            "forecasts": 0,
            "horoscopes": 0,
            "daily_stats": defaultdict(int),
            "popular_features": defaultdict(int),
            "user_registration_dates": {},
            "user_last_activity": {},
        }

    async def save_all(self, force: bool = False):
        current_time = time.time()
        if force or current_time - self._last_save > 60:
            async with self.lock:
                self._save_json("users.json", self.users)
                self._save_json("stats.json", self.stats)
                self._save_json("personalization.json", self.personalization)
            self._last_save = current_time

    def _save_json(self, filename: str, data: Any):
        Path(filename).write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

storage = Storage()

def _payment_orders() -> Dict[str, Dict[str, Any]]:
    """Persistent payment orders keyed by Telegram invoice payload."""
    return storage.personalization.setdefault("payment_orders", {})

async def _save_payment_order(payload: str, order: Dict[str, Any]) -> None:
    _payment_orders()[payload] = order
    await storage.save_all(force=True)

# =====================
# FASTAPI APP WITH LIFESPAN
# =====================

async def keep_alive():
    """Пингуем сами себя, чтобы Render Free не усыплял сервис"""
    if not BASE_URL or BASE_URL == "https://your-domain.com":
        logger.warning("KEEP-ALIVE: BASE_URL не задан, self-ping отключён")
        return
    url = f"{BASE_URL}/ping"
    logger.info("KEEP-ALIVE: запущен, интервал %s сек, url=%s", KEEP_ALIVE_INTERVAL, url)
    while True:
        await asyncio.sleep(KEEP_ALIVE_INTERVAL)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.get(url) as resp:
                    logger.debug("KEEP-ALIVE: ping %s → %s", url, resp.status)
        except Exception as e:
            logger.warning("KEEP-ALIVE: ошибка ping: %s", e)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Управление жизненным циклом приложения"""
    # Запуск
    logger.info("Starting Astro-Numerology Bot...")

    # Keep-alive для Render Free
    app.state.keep_alive_task = asyncio.create_task(keep_alive())

    # Отложенная установка вебхука / polling (в фоне, чтобы не блокировать открытие порта)
    async def _delayed_setup():
        """Запуск бота после того, как сервер уже слушает порт."""
        await asyncio.sleep(1)  # Даём uvicorn 1 с на bind порта
        if not BOT_TOKEN:
            logger.error("ERROR: BOT_TOKEN is not set!")
            return
        if USE_POLLING:
            try:
                await bot.delete_webhook(drop_pending_updates=True)
                app.state.polling_task = asyncio.create_task(dp.start_polling(bot))
                logger.info("Polling started (USE_POLLING=true).")
            except Exception as e:
                logger.error(f"Ошибка запуска polling: {e}")
        elif BASE_URL:
            webhook_url = f"{BASE_URL}{WEBHOOK_PATH}"
            try:
                wh_kwargs = dict(
                    url=webhook_url,
                    drop_pending_updates=False,
                    max_connections=40,
                )
                if WEBHOOK_SECRET and WEBHOOK_SECRET != "your-secret-token":
                    wh_kwargs["secret_token"] = WEBHOOK_SECRET
                await asyncio.wait_for(bot.set_webhook(**wh_kwargs), timeout=15)
                logger.info(f"Webhook установлен: {webhook_url}")
            except asyncio.TimeoutError:
                logger.error("Таймаут при установке вебхука (15с)")
            except Exception as e:
                logger.error(f"Ошибка установки вебхука: {e}")

    app.state.setup_task = asyncio.create_task(_delayed_setup())

    yield

    # Завершение
    logger.info("Shutting down Astro-Numerology Bot...")
    try:
        for task_name in ("setup_task", "keep_alive_task", "polling_task"):
            task = getattr(app.state, task_name, None)
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        # Удаляем вебхук ТОЛЬКО в режиме polling
        # В webhook-режиме НЕ удаляем, чтобы Telegram продолжал доставлять обновления
        if USE_POLLING:
            await bot.delete_webhook()
        await bot.session.close()
    except Exception as e:
        logger.error(f"Ошибка при завершении: {e}")
    await storage.save_all(force=True)

app = FastAPI(
    title="Astro-Numerology Bot API",
    description="Telegram бот для астро-нумерологии с AI",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url="/api/redoc"
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

security = HTTPBearer()

# =====================
# AIOGRAM BOT INIT
# =====================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

# Register users on any incoming private message, not only /start.
# This also captures people who open an existing bot chat and use its menu directly.
@router.message.outer_middleware()
async def track_user_activity(handler, event: Message, data: dict):
    user = getattr(event, "from_user", None)
    if user is not None and getattr(event.chat, "type", None) == "private":
        user_id = str(user.id)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        is_start_command = (event.text or "").split(maxsplit=1)[0] == "/start" if event.text else False

        if not is_start_command:
            is_new_user = user_id not in storage.users
            if is_new_user:
                storage.users[user_id] = {
                    "username": user.username or "",
                    "first_name": user.first_name or "",
                    "last_name": user.last_name or "",
                    "joined": now_str,
                    "last_active": now_str,
                    "total_requests": 0,
                }
                storage.stats["total_users"] = len(storage.users)
                storage.stats.setdefault("daily_stats", {})
                storage.stats["daily_stats"]["new_users"] = storage.stats["daily_stats"].get("new_users", 0) + 1
                storage.stats.setdefault("user_registration_dates", {})[user_id] = now_str
            else:
                profile = storage.users[user_id]
                profile["username"] = user.username or profile.get("username", "")
                profile["first_name"] = user.first_name or profile.get("first_name", "")
                profile["last_name"] = user.last_name or profile.get("last_name", "")
                profile["last_active"] = now_str

            storage.stats.setdefault("user_last_activity", {})[user_id] = now_str
            await storage.save_all(force=is_new_user)

    return await handler(event, data)

# =====================
# CONSTANTS
# =====================

_LANG_RULE = (
    "Язык: ТОЛЬКО чистый литературный русский. "
    "Обращение ТОЛЬКО на «вы/ваш/вам». "
    "ЗАПРЕЩЕНЫ местоимения «он», «она», «его», «её» — пиши ТОЛЬКО от второго лица. "
    "СТРОГО ЗАПРЕЩЕНЫ любые англицизмы и транслитерации: "
    "инсайт, фидбек, майндсет, скилл, лайфхак, тренд, паттерн, "
    "триггер, коучинг, бэкграунд, челлендж, фокус и т.п. "
    "Используй русские аналоги: озарение, отклик, склад ума, "
    "навык, подсказка, тенденция, закономерность, сосредоточенность."
)

GROQ_SYSTEM_PROMPTS = {
    "default": f"""Ты — профессиональный астро-нумеролог с 20-летним опытом.
Ты сочетаешь астрологию (знаки зодиака, стихии) и нумерологию (числа жизненного пути).
Пиши дружелюбно, уверенно, без мистического фанатизма.
{_LANG_RULE} Не упоминай, что ты ИИ.""",

    "profile": f"""Ты — эксперт по астрологии и нумерологии, создающий комбинированные портреты личности.
Ты анализируешь знак зодиака (характеристики знака, стихию) и число жизненного пути одновременно,
показывая как они дополняют друг друга и где создают интересные контрасты.
Тон: уверенный, экспертный, без мистики. {_LANG_RULE}""",

    "detailed": f"""Ты — глубокий эксперт по нумерологии и психологии личности.
Анализируй числа даты рождения, давая глубокие персонализированные наблюдения.
Можешь кратко упомянуть знак зодиака как дополнительный контекст.
Будь точным, но вдохновляющим. {_LANG_RULE}""",

    "compatibility": f"""Ты — специалист по отношениям, совместимости и астро-нумерологии.
Анализируй совместимость пар по двум системам: зодиакальная совместимость (знаки, стихии)
и нумерологическая совместимость (числа жизненного пути).
Будь дипломатичным, подчеркивай сильные стороны пары. {_LANG_RULE}""",

    "horoscope": f"""Ты — автор оригинальных, увлекательных астрологических прогнозов для широкой аудитории.
Стиль подачи: тёплый, уверенный, разговорный и образный; создавай ощущение живого обращения к читателю, как в качественном видео-прогнозе популярного астролога, но НЕ копируй манеру, характерные выражения или тексты конкретных авторов.
Начинай с сильной, но честной главной темы периода — без кликбейта и обещаний неизбежных событий.
Пиши конкретно и разнообразно: связывай астрологические факторы с узнаваемыми жизненными ситуациями, затем давай полезный совет.
Интерпретируй только переданные рассчитанные астрологические и нумерологические данные.
Положения планет, Луна, фаза, аспекты и переходы являются исходными фактами и не должны изменяться.
Не добавляй несуществующие транзиты. Не выдавай общие психологические советы за результат конкретного аспекта.
Избегай повторов, шаблонных фраз, запугивания, категоричных предсказаний и искусственной интриги.
Это развлекательная интерпретация, а не научное предсказание будущего. {_LANG_RULE}""",

    "natal": f"""Ты — редактор профессионального натального отчёта.
Работай только с переданными рассчитанными данными. Никогда не добавляй факты от себя:
аспекты, положения планет, градусы, дома, ASC, MC и другие координаты должны совпадать
с источником данных. Если факта нет в источнике, его нельзя утверждать.
Трактовка должна быть содержательной, персональной и связанной с конкретными данными карты.
Без эзотерических клише и без категоричных предсказаний. {_LANG_RULE}""",

    "natal_repair": f"""Ты — редактор исправленного натального отчёта.
Перепиши отчёт только на основании переданной карты и замечаний контроля.
Не добавляй новых фактов. Сохрани содержательность и структуру, но убери ошибки.
{_LANG_RULE}""",

    "natal_qa": f"""Ты — независимый контролёр качества натального отчёта.
Не создавай новый текст и не соглашайся с отчётом автоматически.
Сверяй каждое фактическое утверждение с переданной рассчитанной картой.
Особенно проверяй аспекты, дома, ASC/MC, градусы и неопределённость Луны.
Отдельно отмечай логические противоречия и повторяющиеся общие фразы.
Если факт не подтверждается картой, считай это ошибкой.
Отвечай кратко и строго в формате VERDICT: PASS или VERDICT: FAIL, затем ISSUES.
{_LANG_RULE}""",

    "palmistry": """Ты — автор бережного развлекательного разбора ладони в традиции хиромантии.
Опирайся ТОЛЬКО на наблюдения и линии, переданные в данных распознавания. Не выдумывай отсутствующие линии,
форму ладони или особенности пальцев. Если линия не распознана, прямо скажи об этом.
Трактовки обозначай как традиционные символические значения, а не научные факты.
Не делай выводов о здоровье, продолжительности жизни, диагнозах, беременности, смерти или неизбежном будущем.
Пиши по-русски, уважительно, без категоричных утверждений и запугивания.
Структура: качество снимка; распознанные линии (каждая отдельно); общий символический портрет;
как улучшить фотографию для повторного анализа. Не называй анализ достоверной психологической оценкой."""
}

# =====================
# PERSONALIZATION ENGINE
# =====================

class PersonalizationEngine:
    @staticmethod
    async def update_user_profile(user_id: int, action: str, data: dict = None, birth_date: str = None):
        user_id_str = str(user_id)

        if user_id_str not in storage.personalization["user_history"]:
            storage.personalization["user_history"][user_id_str] = {
                "actions": [],
                "preferences": {},
                "last_interaction": datetime.now().isoformat()
            }

        if birth_date:
            storage.personalization["user_history"][user_id_str]["birth_date"] = birth_date

        storage.personalization["user_history"][user_id_str]["actions"].append({
            "action": action,
            "timestamp": datetime.now().isoformat(),
            "data": data
        })

        if len(storage.personalization["user_history"][user_id_str]["actions"]) > 50:
            storage.personalization["user_history"][user_id_str]["actions"] = storage.personalization["user_history"][user_id_str]["actions"][-50:]
        # Conversation state is critical: Render/container restarts must not
        # erase the user's current natal flow (waiting for time/place).
        # Persist this update immediately instead of relying on the 60s batch save.
        await storage.save_all(force=True)

    @staticmethod
    def get_user_birth_date(user_id: int) -> Optional[str]:
        user_id_str = str(user_id)
        return storage.personalization["user_history"].get(user_id_str, {}).get("birth_date")

    @staticmethod
    def get_user_preferences(user_id: int) -> dict:
        user_id_str = str(user_id)
        return storage.personalization["user_history"].get(user_id_str, {}).get("preferences", {})

    @staticmethod
    def personalize_response(user_id: int, base_response: str, feature_type: str) -> str:
        user_history = storage.personalization["user_history"].get(str(user_id), {})
        actions = user_history.get("actions", [])

        if len(actions) < 3:
            return base_response

        recent_actions = [a["action"] for a in actions[-5:]]
        action_counts = {}
        for action in recent_actions:
            action_counts[action] = action_counts.get(action, 0) + 1

        for action, count in action_counts.items():
            if count >= 2:
                if "relationship" in action:
                    base_response = "💖 Замечаю ваш интерес к теме отношений. " + base_response
                elif "career" in action:
                    base_response = "💼 Вижу ваш фокус на карьере. " + base_response

        return base_response

# =====================
# NUMEROLOGY FEATURES
# =====================

class NumerologyFeatures:
    @staticmethod
    def calculate_life_path_number(date_str: str) -> Optional[int]:
        try:
            digits = date_str.replace('.', '')
            total = sum(int(d) for d in digits)

            while total > 9 and total not in [11, 22, 33]:
                total = sum(int(d) for d in str(total))

            return total
        except:
            return None

    @staticmethod
    def reduce_number(value: int, keep_master: bool = False) -> int:
        while value > 9 and (not keep_master or value not in [11, 22, 33]):
            value = sum(int(d) for d in str(value))
        return value

    @staticmethod
    def calculate_day_number(date_str: str) -> Optional[int]:
        try:
            return NumerologyFeatures.reduce_number(int(date_str.split('.')[0]), keep_master=True)
        except Exception:
            return None

    @staticmethod
    def calculate_month_number(date_str: str) -> Optional[int]:
        try:
            return NumerologyFeatures.reduce_number(int(date_str.split('.')[1]))
        except Exception:
            return None

    @staticmethod
    def calculate_year_number(date_str: str) -> Optional[int]:
        try:
            year = date_str.split('.')[2]
            return NumerologyFeatures.reduce_number(sum(int(d) for d in year), keep_master=True)
        except Exception:
            return None

    @staticmethod
    def calculate_calendar_day_number(date_str: str) -> Optional[int]:
        try:
            return NumerologyFeatures.reduce_number(sum(int(d) for d in date_str.replace('.', '')))
        except Exception:
            return None

    @staticmethod
    def calculate_period_number(start_date_str: str, end_date_str: str) -> Optional[int]:
        try:
            digits = start_date_str.replace('.', '') + end_date_str.replace('.', '')
            return NumerologyFeatures.reduce_number(sum(int(d) for d in digits))
        except Exception:
            return None

    @staticmethod
    def calculate_month_period_number(date_str: str) -> Optional[int]:
        try:
            # Все даты здесь передаются в формате ДД.ММ.ГГГГ.
            # Число месяца зависит от цифр календарного года и месяца.
            parsed = datetime.strptime(date_str, "%d.%m.%Y")
            year_month_digits = f"{parsed.year}{parsed.month:02d}"
            return NumerologyFeatures.reduce_number(
                sum(int(digit) for digit in year_month_digits)
            )
        except (TypeError, ValueError):
            return None

    @staticmethod
    def generate_daily_affirmation(date_str: str) -> str:
        life_number = NumerologyFeatures.calculate_life_path_number(date_str)

        affirmations = {
            1: "Я — лидер своей жизни, уверенно иду к своим целям",
            2: "Я открыт гармоничным отношениям и сотрудничеству",
            3: "Я творчески выражаю себя и несу радость в мир",
            4: "Я строю прочный фундамент для своего будущего",
            5: "Я свободен в своих выборах и открыт переменам",
            6: "Я создаю гармонию и заботу в своих отношениях",
            7: "Я доверяю своей интуиции и ищу мудрость",
            8: "Я привлекаю изобилие и достигаю успеха",
            9: "Я завершаю циклы с благодарностью и открываюсь новому",
            11: "Я вдохновляю других своим видением и чувствительностью",
            22: "Я воплощаю великие идеи в реальность",
            33: "Я несу свет и исцеление через служение другим"
        }

        return affirmations.get(life_number, "Я принимаю сегодняшний день с благодарностью и открытостью")

# =====================
# ZODIAC SIGNS
# =====================

# (start, end, name_nominative, emoji, element, name_locative)
ZODIAC_SIGNS = [
    ((3, 21), (4, 19), "Овен", "♈", "огонь", "Овне"),
    ((4, 20), (5, 20), "Телец", "♉", "земля", "Тельце"),
    ((5, 21), (6, 20), "Близнецы", "♊", "воздух", "Близнецах"),
    ((6, 21), (7, 22), "Рак", "♋", "вода", "Раке"),
    ((7, 23), (8, 22), "Лев", "♌", "огонь", "Льве"),
    ((8, 23), (9, 22), "Дева", "♍", "земля", "Деве"),
    ((9, 23), (10, 22), "Весы", "♎", "воздух", "Весах"),
    ((10, 23), (11, 21), "Скорпион", "♏", "вода", "Скорпионе"),
    ((11, 22), (12, 21), "Стрелец", "♐", "огонь", "Стрельце"),
    ((12, 22), (12, 31), "Козерог", "♑", "земля", "Козероге"),
    ((1, 1), (1, 19), "Козерог", "♑", "земля", "Козероге"),
    ((1, 20), (2, 18), "Водолей", "♒", "воздух", "Водолее"),
    ((2, 19), (3, 20), "Рыбы", "♓", "вода", "Рыбах"),
]

def get_zodiac_sign(date_str: str) -> Optional[dict]:
    """Определяет знак зодиака по дате рождения DD.MM.YYYY"""
    try:
        day, month, _ = map(int, date_str.split('.'))
        for (m1, d1), (m2, d2), name, emoji, element, locative in ZODIAC_SIGNS:
            if m1 == m2:
                if month == m1 and d1 <= day <= d2:
                    return {"name": name, "emoji": emoji, "element": element, "locative": locative}
            elif m1 < m2:
                if (month == m1 and day >= d1) or (month == m2 and day <= d2):
                    return {"name": name, "emoji": emoji, "element": element, "locative": locative}
        return None
    except Exception:
        return None

# =====================
# RETRY DECORATOR FOR GROQ
# =====================

class GroqRateLimitError(RuntimeError):
    def __init__(self, retry_after: float | None = None):
        super().__init__("Groq rate limit exceeded")
        self.retry_after = retry_after


def retry(max_retries=3, backoff_factor=1.0):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            retries = 0
            while retries < max_retries:
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    if retries == max_retries - 1:
                        raise
                    if isinstance(e, GroqRateLimitError) and e.retry_after is not None:
                        wait = max(float(e.retry_after) + 0.5, 1.0)
                    else:
                        wait = backoff_factor * (2 ** retries)
                    logger.warning("Retry %s/%s after %.1fs: %s", retries + 1, max_retries, wait, e)
                    await asyncio.sleep(wait)
                    retries += 1
        return wrapper
    return decorator

# =====================
# GROQ API WITH RETRY
# =====================

@retry(max_retries=3, backoff_factor=0.5)
async def _ask_groq_request(prompt: str, system_prompt_key: str = "default") -> str:
    url = "https://api.groq.com/openai/v1/chat/completions"

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json"
    }

    data = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": GROQ_SYSTEM_PROMPTS.get(system_prompt_key, GROQ_SYSTEM_PROMPTS["default"])},
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.6,
        # GPT-OSS uses completion budget for reasoning + visible answer.
        # Keep QA calls deliberately small to avoid TPM spikes.
        "max_completion_tokens": (
            900 if system_prompt_key == "natal_qa"
            else 1800 if system_prompt_key == "natal_repair"
            else 2200 if system_prompt_key == "natal"
            else 1600 if system_prompt_key == "horoscope"
            else 2800
        ),
        "reasoning_effort": "low",
        "include_reasoning": False
    }

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
        async with session.post(url, headers=headers, json=data) as resp:
            if resp.status != 200:
                error_text = await resp.text()
                logger.error("GROQ API ERROR %s: %s", resp.status, error_text)
                if resp.status == 429:
                    retry_after = resp.headers.get("retry-after")
                    try:
                        retry_after = float(retry_after) if retry_after else None
                    except ValueError:
                        retry_after = None
                    raise GroqRateLimitError(retry_after)
                raise ValueError("Groq API error")
            result = await resp.json()
            choice = (result.get("choices") or [{}])[0]
            content = ((choice.get("message") or {}).get("content") or "").strip()
            if not content:
                raise RuntimeError(
                    f"Groq returned empty content (finish_reason={choice.get('finish_reason')})"
                )
            logger.info(
                "GROQ OK: model=%s finish_reason=%s content_chars=%s",
                result.get("model", MODEL_NAME),
                choice.get("finish_reason"),
                len(content),
            )
            return content

async def ask_groq(prompt: str, system_prompt_key: str = "default") -> str:
    try:
        return await _ask_groq_request(prompt, system_prompt_key)
    except Exception as e:
        logger.error("GROQ ERROR: %s", e)
        if system_prompt_key in {"natal", "natal_qa"}:
            raise
        return "🔮 Произошла ошибка при обработке запроса. Попробуйте позже."

async def generate_ai_affirmation(date_str: str, life_number: int, target_date_str: str, period: str = "day") -> str:
    period_names = {
        "day": "день",
        "week": "неделю",
        "month": "месяц"
    }

    period_display = period_names.get(period, "день")
    prompt = f"""
Ты - профессиональный психолог и нумеролог-консультант премиум-уровня.

Создай персональную аффирмацию на {period_display}.

Данные человека:
- Дата рождения: {date_str}
- Число жизненного пути: {life_number}
- Начало периода: {target_date_str}

Требования:

ФОРМАТ:
- 1 предложение (допустимо 2, если необходимо)
- от первого лица ("я")
- не более 20 слов для дня, не более 25 слов для недели/месяца

СТИЛЬ:
- спокойный
- уверенный
- поддерживающий
- без пафоса
- без эзотерических терминов
- без мистики и абстрактной философии

СМЫСЛ:
- отражает сильные стороны числа {life_number}
- практичная формулировка, применимая в реальной жизни
- для недели и месяца - фокус на устойчивости и стратегии, а не на одном дне

ЗАПРЕЩЕНО:
- слова "вселенная", "карма", "энергетические потоки"
- клише из мотивационных цитат
- объяснения или комментарии

Верни ТОЛЬКО текст аффирмации. Без кавычек. Без пояснений.
"""

    try:
        result = await ask_groq(prompt, "default")
        return result.strip()
    except Exception:
        return NumerologyFeatures.generate_daily_affirmation(date_str)

# =====================
# KEYBOARDS
# =====================

def main_menu(user_id: int = None):
    keyboard = [
        [KeyboardButton(text="🏠 Главное меню")],
        [KeyboardButton(text="🔮 Мой профиль")],
        [KeyboardButton(text="🔮 Гороскоп"), KeyboardButton(text="🔢 Нумерология")],
        [KeyboardButton(text="💞 Совместимость")],
        [KeyboardButton(text="🖐 Хиромантия")],
        [KeyboardButton(text="📅 Изменить дату")],
        [KeyboardButton(text="🌌 Натальный портрет"), KeyboardButton(text="✨ Карта дня")]
    ]

    if user_id in ADMIN_IDS:
        keyboard.append([KeyboardButton(text="👑 Админ-панель")])

    keyboard.append([KeyboardButton(text="ℹ️ О боте")])

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="Выберите действие..."
    )

def admin_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 Статистика")],
            [KeyboardButton(text="👥 Пользователи")],
            [KeyboardButton(text="📢 Рассылка")],
            [KeyboardButton(text="🔙 В главное меню")]
        ],
        resize_keyboard=True
    )



# === INLINE BIRTH DATE CALENDAR ===
MONTHS_RU = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def birth_years_keyboard(start=1920):
    rows = [[InlineKeyboardButton(text=f"{y}–{y+9}", callback_data=f"birth_decade:{y}")] for y in range(start, start + 100, 10)]
    rows.append([
        InlineKeyboardButton(text="◀️ Старше", callback_data=f"birth_year_page:{start-100}"),
        InlineKeyboardButton(text="Младше ▶️", callback_data=f"birth_year_page:{start+100}")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def birth_years_keyboard_page(decade):
    rows = []
    for offset in (0, 5):
        rows.append([InlineKeyboardButton(text=str(y), callback_data=f"birth_year:{y}") for y in range(decade + offset, decade + offset + 5)])
    rows.append([InlineKeyboardButton(text="← К десятилетиям", callback_data="birth_year_page:1920")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def birth_month_keyboard(year):
    rows = []
    for start in (1, 4, 7, 10):
        rows.append([InlineKeyboardButton(text=MONTHS_RU[m-1], callback_data=f"birth_month:{year}:{m}") for m in range(start, start + 3)])
    rows.append([InlineKeyboardButton(text="← К годам", callback_data="birth_year_page:1920")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def birth_calendar_keyboard(year, month):
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    rows = [[
        InlineKeyboardButton(text="‹", callback_data=f"birth_cal:{prev_y}:{prev_m}"),
        InlineKeyboardButton(text=f"{MONTHS_RU[month-1]} {year}", callback_data=f"birth_month:{year}:{month}"),
        InlineKeyboardButton(text="›", callback_data=f"birth_cal:{next_y}:{next_m}")
    ], [InlineKeyboardButton(text=d, callback_data="birth_noop") for d in WEEKDAYS_RU]]
    for week in calendar.monthcalendar(year, month):
        rows.append([
            InlineKeyboardButton(text=str(day) if day else "·", callback_data=f"birth_date:{day:02d}.{month:02d}.{year}" if day else "birth_noop")
            for day in week
        ])
    rows.append([
        InlineKeyboardButton(text="← Месяцы", callback_data=f"birth_month:{year}:{month}"),
        InlineKeyboardButton(text="📅 Годы", callback_data="birth_year_page:1920")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_birth_date_picker(message: Message):
    await message.answer(
        "📅 *Выберите дату рождения*\n\n"
        "Сначала выберите год, затем месяц и день.\n"
        "Ничего вводить вручную не нужно.",
        parse_mode="Markdown",
        reply_markup=birth_years_keyboard()
    )


@router.callback_query(lambda c: c.data == "natal_full_buy")
async def natal_full_buy(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    stored_date = PersonalizationEngine.get_user_birth_date(user_id)

    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_purchase_intent",
        {"price_rub": 499, "stars": NATAL_FULL_STARS, "status": "awaiting_birth_time"},
        birth_date=stored_date
    )

    if not stored_date:
        await callback.message.answer(
            "💎 *Полная натальная карта — " + str(NATAL_FULL_STARS) + " Stars*\n\n"
            "Сначала укажите дату рождения через раздел «🌌 Натальный портрет»",
            parse_mode="Markdown",
            reply_markup=main_menu(user_id)
        )
        return

    await callback.message.answer(
        "💎 *Готовим полную натальную карту*\n\n"
        "Дата рождения: *" + stored_date + "*\n\n"
        "Знаете точное время рождения? Оно нужно для Асцендента и домов.\n\n"
        "Если время неизвестно — это не проблема: карту можно построить по дате и месту рождения, "
        "но без Асцендента и домов.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🕐 Знаю точное время", callback_data="natal_full_known_time")],
            [InlineKeyboardButton(text="❓ Не знаю время", callback_data="natal_full_unknown_time")],
        ])
    )

@router.callback_query(lambda c: c.data == "natal_full_known_time")
async def natal_full_known_time(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    date_str = PersonalizationEngine.get_user_birth_date(user_id)
    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_waiting_time",
        {"date": date_str, "price_rub": 499, "time_known": True}
    )
    await callback.message.answer(
        "🕐 *Укажите точное местное время рождения* в формате ЧЧ:ММ.\n\n"
        "Например: 07:35\n\n"
        "Время важно для Асцендента и домов.",
        parse_mode="Markdown",
        reply_markup=main_menu(user_id)
    )

@router.callback_query(lambda c: c.data == "natal_full_unknown_time")
async def natal_full_unknown_time(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    date_str = PersonalizationEngine.get_user_birth_date(user_id)
    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_waiting_place",
        {"date": date_str, "birth_time": None, "price_rub": 499, "time_known": False}
    )
    await callback.message.answer(
        "❓ *Точное время неизвестно — это нормально.*\n\n"
        "Карту всё равно можно рассчитать по дате и месту рождения. "
        "Асцендент и дома определяться не будут, а положение Луны будет отдельно проверено "
        "на возможную неопределённость в течение суток.\n\n"
        "📍 Теперь укажите *место рождения*: город и страну.\n"
        "Например: Москва, Россия",
        parse_mode="Markdown",
        reply_markup=main_menu(user_id)
    )

@router.callback_query(lambda c: c.data == "natal_full_test")
async def natal_full_test(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    if user_id not in ADMIN_IDS:
        await callback.message.answer("Эта кнопка доступна только администратору.", reply_markup=main_menu(user_id))
        return
    await generate_full_natal_chart(callback.message, user_id, paid=True, test_mode=True)


@router.message(lambda m: (
    bool(m.text)
    and bool(re.match(r"^([01]\d|2[0-3]):[0-5]\d$", m.text.strip()))
    and any(
        a.get("action") == "natal_full_waiting_time"
        for a in storage.personalization["user_history"].get(str(m.from_user.id), {}).get("actions", [])[-1:]
    )
))
async def natal_full_time_handler(m: Message):
    user_id = m.from_user.id
    birth_time = m.text.strip()
    history = storage.personalization["user_history"].get(str(user_id), {})
    date_str = None
    for action in reversed(history.get("actions", [])):
        if action.get("action") in ("natal_full_waiting_time", "natal_full_purchase_intent") and action.get("data", {}).get("date"):
            date_str = action["data"]["date"]
            break
    if not date_str:
        date_str = PersonalizationEngine.get_user_birth_date(user_id)

    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_waiting_place",
        {"date": date_str, "birth_time": birth_time, "price_rub": 499}
    )
    await m.answer(
        "📍 *Шаг 2 из 2*\n\n"
        "Теперь укажите *место рождения*: город и страну.\n"
        "Например: Москва, Россия\n\n"
        "По месту рождения я определю координаты и часовой пояс для расчёта.",
        parse_mode="Markdown",
        reply_markup=main_menu(user_id)
    )


@router.message(lambda m: (
    bool(m.text)
    and not m.text.startswith("/")
    and any(
        a.get("action") == "natal_full_waiting_place"
        for a in storage.personalization["user_history"].get(str(m.from_user.id), {}).get("actions", [])[-1:]
    )
))
async def natal_full_place_handler(m: Message):
    user_id = m.from_user.id
    place = m.text.strip()
    history = storage.personalization["user_history"].get(str(user_id), {})
    waiting = next(
        (a for a in reversed(history.get("actions", [])) if a.get("action") == "natal_full_waiting_place"),
        None
    )
    if not waiting:
        return

    date_str = waiting.get("data", {}).get("date") or PersonalizationEngine.get_user_birth_date(user_id)
    birth_time = waiting.get("data", {}).get("birth_time")
    await m.answer("📍 Определяю координаты и часовой пояс места рождения...")

    try:
        geo = await resolve_location(place)
    except LocationAmbiguousError as exc:
        logger.info("Natal geocoding ambiguous for %s: %s; candidates=%s", place, exc, exc.candidates)
        await m.answer(
            "📍 Нашёл несколько населённых пунктов с таким названием. "
            "Укажите *область/край/район* — например: «Сафоново, Смоленская область, Россия».",
            parse_mode="Markdown",
            reply_markup=main_menu(user_id),
        )
        return
    except LocationNotFoundError as exc:
        logger.info("Natal geocoding not found for %s: %s", place, exc)
        await m.answer(
            "📍 Не удалось однозначно найти это место. "
            "Укажите *город, область/край и страну*, например: «Москва, Россия».",
            parse_mode="Markdown",
            reply_markup=main_menu(user_id),
        )
        return
    except LocationServiceError as exc:
        logger.warning("Natal geocoding service error for %s: %s", place, exc)
        await m.answer(
            "📍 Сервис определения координат временно не ответил. "
            "Попробуйте отправить место ещё раз через несколько секунд.",
            reply_markup=main_menu(user_id),
        )
        return
    except Exception:
        logger.exception("Unexpected natal geocoding error for %s", place)
        await m.answer(
            "📍 Не удалось определить место из-за технической ошибки. "
            "Попробуйте ещё раз, указав город и область.",
            reply_markup=main_menu(user_id),
        )
        return

    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_data_collected",
        {
            "date": date_str,
            "birth_time": birth_time,
            "place": geo["display_name"],
            "latitude": geo["latitude"],
            "longitude": geo["longitude"],
            "timezone": geo["timezone"],
            "price_rub": 499,
        }
    )

    keyboard = [
        [InlineKeyboardButton(text=f"⭐ Оплатить {NATAL_FULL_STARS} Stars", callback_data="natal_full_payment")],
    ]
    if user_id in ADMIN_IDS:
        keyboard.append([InlineKeyboardButton(text="🧪 Создать тестовый отчёт", callback_data="natal_full_test")])

    await m.answer(
        "✅ *Данные для полной карты готовы*\n\n"
        f"📅 Дата: *{date_str}*\n"
        f"🕐 Время: *{birth_time or 'неизвестно'}*\n"
        f"📍 Место: *{geo['display_name']}*\n"
        f"🌍 Часовой пояс: *{geo['timezone']}*\n"
        f"🧭 Координаты: {geo['latitude']:.4f}, {geo['longitude']:.4f}\n\n" +
        ("После оплаты будут рассчитаны планеты, аспекты и персональная расшифровка. "
         "При известном времени также будут рассчитаны Асцендент и дома." if birth_time else
         "После оплаты будут рассчитаны планеты, аспекты и персональная расшифровка. "
         "При неизвестном времени Асцендент и дома рассчитываться не будут."),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard)
    )


@router.message(Command("testpay"))
async def testpay_handler(m: Message):
    """Create a Crypto Pay testnet invoice and verify payment automatically."""
    user_id = m.from_user.id

    try:
        app_info = await get_me()
        invoice = await create_test_invoice("1", user_id)
    except CryptoPayError as exc:
        logger.exception("[CRYPTO_PAY_TEST] create invoice failed: %s", exc)
        await m.answer("❌ Не удалось создать тестовый счёт Crypto Pay. Проверьте тестовый API-токен в Render.")
        return

    invoice_id = int(invoice["invoice_id"])
    pay_url = invoice.get("bot_invoice_url") or invoice.get("mini_app_invoice_url")
    if not pay_url:
        await m.answer("❌ Crypto Pay не вернул ссылку на оплату.")
        return

    app_name = app_info.get("name", "SoulCode Test")
    await m.answer(
        "🧪 *Тестовая оплата Crypto Pay*\n\n"
        + f"Приложение: *{app_name}*\n"
        + "Сумма: *1 USDT* (тестовые монеты)\n\n"
        + "Нажмите кнопку ниже и оплатите счёт тестовыми USDT.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Оплатить 1 USDT", url=pay_url)]
        ])
    )

    async def watch_payment():
        for attempt in range(1, 121):
            try:
                current = await get_invoice(invoice_id)
                status = current.get("status")
                logger.info("[CRYPTO_PAY_TEST] invoice=%s status=%s attempt=%s", invoice_id, status, attempt)
                if status == "paid":
                    await bot.send_message(
                        user_id,
                        "✅ *Тестовая оплата получена!*\n\n"
                        + f"Invoice: {invoice_id}\n"
                        + "Связка Telegram → Crypto Pay → Render работает.",
                        parse_mode="Markdown"
                    )
                    return
                if status == "expired":
                    await bot.send_message(user_id, "⌛ Тестовый счёт истёк. Запустите /testpay ещё раз.")
                    return
            except Exception as exc:
                logger.warning("[CRYPTO_PAY_TEST] invoice=%s check failed: %s", invoice_id, exc)
            await asyncio.sleep(5)

        await bot.send_message(user_id, "⌛ Я не получил подтверждение оплаты за 10 минут. Если вы оплатили счёт, проверьте статус в Crypto Pay.")

    asyncio.create_task(watch_payment())

@router.callback_query(lambda c: c.data == "natal_full_payment")
async def natal_full_payment(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()

    history = storage.personalization["user_history"].get(str(user_id), {})
    data = next(
        (a.get("data", {}) for a in reversed(history.get("actions", []))
         if a.get("action") == "natal_full_data_collected"),
        None
    )
    if not data:
        await callback.message.answer(
            "Не хватает данных для оплаты. Пожалуйста, заново оформите полную натальную карту.",
            reply_markup=main_menu(user_id),
        )
        return

    # Ask the user to purchase Stars separately first. Telegram Desktop has a
    # known bug when it attempts a top-up directly from a third-party invoice.
    topup_keyboard = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(
            text="⭐ Купить Stars через @PremiumBot",
            url="https://t.me/PremiumBot",
        )],
        [types.InlineKeyboardButton(
            text="✅ Я пополнил баланс — выставить счёт",
            callback_data="natal_full_invoice",
        )],
    ])
    await bot.send_message(
        user_id,
        f"💎 Полная натальная карта стоит {NATAL_FULL_STARS} Stars.\n\n"
        "Чтобы избежать ошибки Telegram Desktop, сначала отдельно купите Stars "
        "через официальный @PremiumBot. После пополнения вернитесь сюда и нажмите "
        "«Я пополнил баланс — выставить счёт».",
        reply_markup=topup_keyboard,
    )


@router.callback_query(lambda c: c.data == "natal_full_invoice")
async def natal_full_invoice(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()

    history = storage.personalization["user_history"].get(str(user_id), {})
    data = next(
        (a.get("data", {}) for a in reversed(history.get("actions", []))
         if a.get("action") == "natal_full_data_collected"),
        None
    )
    if not data:
        await callback.message.answer(
            "Не хватает данных для оплаты. Пожалуйста, заново оформите полную натальную карту.",
            reply_markup=main_menu(user_id),
        )
        return

    payload = f"natal_full:{user_id}:{uuid4().hex}"
    order = {
        "user_id": user_id,
        "product": "natal_full",
        "currency": "XTR",
        "amount": NATAL_FULL_STARS,
        "status": "pending",
        "created_at": datetime.now().isoformat(),
        "telegram_payment_charge_id": None,
        "data": data,
    }
    await _save_payment_order(payload, order)

    try:
        await bot.send_invoice(
            chat_id=user_id,
            title="Полная натальная карта",
            description="Персональный натальный отчёт с расчётом планет, аспектов и домов.",
            payload=payload,
            currency="XTR",
            prices=[
                types.LabeledPrice(
                    label="Полная натальная карта",
                    amount=NATAL_FULL_STARS,
                )
            ],
        )
        await PersonalizationEngine.update_user_profile(
            user_id,
            "natal_full_payment_requested",
            {"stars": NATAL_FULL_STARS, "payload": payload}
        )
        logger.info(
            "[STARS] invoice sent user=%s payload=%s amount=%s XTR",
            user_id, payload, NATAL_FULL_STARS
        )
    except Exception as exc:
        _payment_orders().pop(payload, None)
        await storage.save_all(force=True)
        logger.exception("[STARS] send invoice failed user=%s: %s", user_id, exc)
        await callback.message.answer(
            "❌ Не удалось создать счёт Telegram Stars. Попробуйте ещё раз.",
            reply_markup=main_menu(user_id),
        )


@router.pre_checkout_query()
async def stars_pre_checkout(pre_checkout_query: types.PreCheckoutQuery):
    payload = pre_checkout_query.invoice_payload
    order = _payment_orders().get(payload)

    if not order:
        logger.warning("[STARS] unknown payload in pre_checkout: %s", payload)
        await pre_checkout_query.answer(
            ok=False,
            error_message="Счёт не найден. Пожалуйста, создайте новый счёт.",
        )
        return

    expected_user = int(order.get("user_id", 0))
    if (
        expected_user != pre_checkout_query.from_user.id
        or order.get("product") != "natal_full"
        or order.get("currency") != "XTR"
        or int(order.get("amount", 0)) != int(pre_checkout_query.total_amount)
    ):
        logger.warning(
            "[STARS] pre_checkout rejected payload=%s user=%s amount=%s",
            payload, pre_checkout_query.from_user.id, pre_checkout_query.total_amount
        )
        await pre_checkout_query.answer(
            ok=False,
            error_message="Параметры счёта не совпадают. Создайте новый счёт.",
        )
        return

    if order.get("status") != "pending":
        await pre_checkout_query.answer(
            ok=False,
            error_message="Этот счёт уже обработан. Создайте новый счёт.",
        )
        return

    await pre_checkout_query.answer(ok=True)
    logger.info(
        "[STARS] pre_checkout approved payload=%s user=%s amount=%s XTR",
        payload, expected_user, pre_checkout_query.total_amount
    )


@router.message(lambda m: m.successful_payment is not None)
async def stars_successful_payment(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload
    order = _payment_orders().get(payload)

    if not order:
        logger.error("[STARS] successful payment for unknown payload=%s", payload)
        await message.answer(
            "Оплата получена, но счёт не найден в системе. Обратитесь в поддержку.",
            reply_markup=main_menu(message.from_user.id),
        )
        return

    user_id = message.from_user.id
    expected_amount = int(order.get("amount", 0))
    if (
        int(order.get("user_id", 0)) != user_id
        or payment.currency != "XTR"
        or int(payment.total_amount) != expected_amount
    ):
        logger.error(
            "[STARS] payment validation failed payload=%s user=%s currency=%s amount=%s",
            payload, user_id, payment.currency, payment.total_amount
        )
        await message.answer(
            "Оплата получена, но параметры платежа не прошли проверку. Обратитесь в поддержку.",
            reply_markup=main_menu(user_id),
        )
        return

    if order.get("status") == "paid":
        logger.warning("[STARS] duplicate successful_payment payload=%s", payload)
        await message.answer(
            "✅ Этот платёж уже был обработан.",
            reply_markup=main_menu(user_id),
        )
        return

    order["status"] = "paid"
    order["paid_at"] = datetime.now().isoformat()
    order["telegram_payment_charge_id"] = payment.telegram_payment_charge_id
    await _save_payment_order(payload, order)

    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_payment_confirmed",
        {
            "stars": payment.total_amount,
            "payload": payload,
            "telegram_payment_charge_id": payment.telegram_payment_charge_id,
        }
    )

    logger.info(
        "[STARS] payment confirmed user=%s payload=%s charge_id=%s",
        user_id, payload, payment.telegram_payment_charge_id
    )

    await message.answer(
        "✅ *Оплата получена!*\n\n"
        "Начинаю расчёт полной натальной карты. Это может занять несколько минут.",
        parse_mode="Markdown",
    )
    await generate_full_natal_chart(
        message,
        user_id,
        paid=True,
        data_override=order.get("data"),
    )


@router.message(Command("paysupport"))
async def payment_support_handler(message: Message):
    await message.answer(
        "По вопросам оплаты полной натальной карты напишите администратору бота.",
        reply_markup=main_menu(message.from_user.id),
    )


@router.message(Command("terms"))
async def terms_handler(message: Message):
    await message.answer(
        "Условия покупки полной натальной карты:\n\n"
        "Оплата производится в Telegram Stars (XTR). "
        "После подтверждения платежа бот запускает расчёт и формирование персонального отчёта.\n\n"
        "По вопросам оплаты, возврата или проблем с получением отчёта используйте /paysupport.",
        reply_markup=main_menu(message.from_user.id),
    )


@router.callback_query(lambda c: c.data == "birth_noop")
async def birth_noop(callback: types.CallbackQuery):
    await callback.answer()


@router.callback_query(lambda c: c.data and c.data.startswith("birth_year_page:"))
async def birth_year_page(callback: types.CallbackQuery):
    start = max(1700, min(2020, int(callback.data.split(":")[1])))
    await callback.answer()
    await callback.message.edit_text("📅 *Выберите год рождения*", parse_mode="Markdown", reply_markup=birth_years_keyboard(start))


@router.callback_query(lambda c: c.data and c.data.startswith("birth_decade:"))
async def birth_decade(callback: types.CallbackQuery):
    decade = int(callback.data.split(":")[1])
    await callback.answer()
    await callback.message.edit_text(f"📅 *{decade}–{decade+9}*\n\nВыберите год:", parse_mode="Markdown", reply_markup=birth_years_keyboard_page(decade))


@router.callback_query(lambda c: c.data and c.data.startswith("birth_year:"))
async def birth_year(callback: types.CallbackQuery):
    year = int(callback.data.split(":")[1])
    await callback.answer()
    await callback.message.edit_text(f"📅 *Выберите месяц — {year}*", parse_mode="Markdown", reply_markup=birth_month_keyboard(year))


@router.callback_query(lambda c: c.data and c.data.startswith("birth_month:"))
async def birth_month(callback: types.CallbackQuery):
    _, year, month = callback.data.split(":")
    await callback.answer()
    await callback.message.edit_text("📅 *Выберите день рождения*", parse_mode="Markdown", reply_markup=birth_calendar_keyboard(int(year), int(month)))


@router.callback_query(lambda c: c.data and c.data.startswith("birth_cal:"))
async def birth_cal(callback: types.CallbackQuery):
    _, year, month = callback.data.split(":")
    await callback.answer()
    await callback.message.edit_text("📅 *Выберите день рождения*", parse_mode="Markdown", reply_markup=birth_calendar_keyboard(int(year), int(month)))


@router.callback_query(lambda c: c.data and c.data.startswith("birth_date:"))
async def birth_date(callback: types.CallbackQuery):
    date_str = callback.data.split(":", 1)[1]
    user_id = callback.from_user.id
    history = storage.personalization["user_history"].get(str(user_id), {})
    actions = history.get("actions", [])
    action = actions[-1]["action"] if actions else "profile_request"
    if action == "calendar_date_selected" and len(actions) > 1:
        action = actions[-2]["action"]
    await PersonalizationEngine.update_user_profile(user_id, "calendar_date_selected", birth_date=date_str)
    await callback.answer(f"Дата: {date_str}")
    if action == "numerology_request":
        await process_numerology(callback.message, date_str)
    elif action == "natal_chart_request":
        await natal_chart_handler(callback.message, date_str, None)
    elif action == "daily_card_request":
        await daily_card_handler(callback.message, date_str)
    elif action.startswith("horoscope_"):
        await horoscope_handler(callback.message, date_str, action)
    else:
        await process_profile(callback.message, date_str)



@router.message(lambda m: m.text == "🖐 Хиромантия")
async def palmistry_start(m: Message):
    user_id = str(m.from_user.id)
    user = storage.users.setdefault(user_id, {})
    user["awaiting_palm_photo"] = True
    await storage.save_all(force=True)
    await m.answer(
        "🖐 *Хиромантия — тестовый режим*\\n\\n"
        "Пришлите фотографию раскрытой ладони внутренней стороной к камере. "
        "Лучше фотографировать при ровном дневном свете, без фильтров и бликов. "
        "Положите руку на однотонный фон, полностью покажите ладонь и запястье.\\n\\n"
        "Я попробую распознать основные линии, отмечу найденные на фотографии "
        "и подготовлю символическую трактовку. Это развлекательный разбор, не научная "
        "или медицинская оценка.",
        parse_mode="Markdown",
        reply_markup=main_menu(m.from_user.id),
    )


@router.message(lambda m: bool(m.photo))
async def palmistry_photo_handler(m: Message):
    user_id = str(m.from_user.id)
    user = storage.users.setdefault(user_id, {})
    if not user.get("awaiting_palm_photo"):
        await m.answer("Чтобы проверить хиромантию, сначала нажмите «🖐 Хиромантия» в меню.")
        return

    user["awaiting_palm_photo"] = False
    await storage.save_all(force=True)
    photo = m.photo[-1]
    if photo.file_size and photo.file_size > 15 * 1024 * 1024:
        user["awaiting_palm_photo"] = True
        await storage.save_all(force=True)
        await m.answer("Фотография слишком большая. Отправьте обычное фото ладони.")
        return

    status = await m.answer("🔎 Изучаю фотографию ладони. Обычно это занимает до минуты…")
    try:
        telegram_file = await bot.get_file(photo.file_id)
        image_buffer = BytesIO()
        await bot.download_file(telegram_file.file_path, destination=image_buffer)
        image_bytes = image_buffer.getvalue()
        if not image_bytes:
            raise RuntimeError("Не удалось скачать фотографию из Telegram.")

        analysis = await analyze_palm_image(image_bytes)
        if not analysis.get("is_open_palm"):
            await status.edit_text(
                "Не удалось уверенно распознать раскрытую ладонь.\\n\\n"
                + str(analysis.get("reason") or "Попробуйте сделать новый снимок.")
                + "\\n\\nПокажите внутреннюю сторону ладони целиком, уберите блики и держите камеру прямо."
            )
            user["awaiting_palm_photo"] = True
            await storage.save_all(force=True)
            return

        visible = [key for key, item in analysis.get("lines", {}).items() if item.get("visible")]
        primary = [key for key in ("heart", "head", "life") if key in visible]
        if len(primary) < 2:
            await status.edit_text(
                "Ладонь распознана, но основные линии на снимке видны недостаточно чётко. "
                "Попробуйте переснять при дневном свете, без теней и бликов, чтобы ладонь занимала большую часть кадра."
            )
            user["awaiting_palm_photo"] = True
            await storage.save_all(force=True)
            return

        annotated = render_palm_overlay(image_bytes, analysis)
        await status.delete()
        await m.answer_photo(
            photo=types.BufferedInputFile(annotated, filename="soulcode-palmistry.jpg"),
            caption="🖐 Разметка линий, которые удалось распознать на фотографии. Проценты — оценка уверенности модели, а не точность хиромантии.",
        )

        labels = {"heart": "Линия сердца", "head": "Линия головы", "life": "Линия жизни",
                  "fate": "Линия судьбы", "sun": "Линия солнца", "mercury": "Линия Меркурия"}
        lines_data = []
        for key, item in analysis.get("lines", {}).items():
            if item.get("visible"):
                lines_data.append(
                    f"{labels[key]}: уверенность распознавания {item['confidence']:.0%}; "
                    f"визуальное наблюдение: {item.get('visual_observation') or 'без дополнительных комментариев'}."
                )
        prompt = (
            "Подготовь подробный, но осторожный развлекательный разбор ладони на русском языке.\\n"
            f"Качество фотографии: {analysis.get('image_quality')}.\\n"
            f"Наблюдение модели: {analysis.get('overall_observation')}.\\n"
            "Распознанные линии:\\n" + "\\n".join(lines_data) + "\\n\\n"
            "Не делай выводов о здоровье, продолжительности жизни, диагнозах или неизбежных событиях. "
            "Не выдавай символические трактовки за факты. Не придумывай характеристики, которых нет в наблюдениях. "
            "Если данных мало, прямо укажи ограничения."
        )
        report = await ask_groq(prompt, "palmistry")
        if not report or report.startswith("🔮 Произошла ошибка"):
            raise RuntimeError("Не удалось подготовить текстовую интерпретацию.")
        for offset in range(0, len(report), 3800):
            await m.answer(report[offset:offset + 3800], reply_markup=main_menu(m.from_user.id))
        await PersonalizationEngine.update_user_profile(
            m.from_user.id, "palmistry_photo_analysis",
            {"visible_lines": visible, "image_quality": analysis.get("image_quality")},
        )
        storage.stats.setdefault("popular_features", {})
        storage.stats["popular_features"]["palmistry"] = storage.stats["popular_features"].get("palmistry", 0) + 1
        await storage.save_all(force=True)
    except Exception as exc:
        logger.exception("Palmistry photo analysis failed: %s", exc)
        try:
            await status.edit_text(
                "Не получилось обработать фотографию. Проверьте подключение и попробуйте ещё раз. "
                "Если ошибка повторится, сообщите администратору."
            )
        except Exception:
            await m.answer("Не получилось обработать фотографию. Попробуйте ещё раз позже.")
        user["awaiting_palm_photo"] = True
        await storage.save_all(force=True)

@router.message(lambda m: m.text == "📅 Изменить дату")
async def change_birth_date(m: Message):
    await PersonalizationEngine.update_user_profile(m.from_user.id, "change_birth_date")
    await show_birth_date_picker(m)

def horoscope_type_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🌞 На сегодня", callback_data="horoscope_today"),
                InlineKeyboardButton(text="🌙 На завтра", callback_data="horoscope_tomorrow")
            ],
            [
                InlineKeyboardButton(text="📅 На неделю", callback_data="horoscope_week"),
                InlineKeyboardButton(text="📆 На месяц", callback_data="horoscope_month")
            ]
        ]
    )

# =====================
# UTILITY FUNCTIONS
# =====================

def is_date(text: str) -> bool:
    if not text:
        return False
    # Поддержка "DD.MM.YYYY" и "DD.MM.YYYY HH:MM"
    date_part = text.strip().split()[0]
    try:
        DateModel(date_str=date_part)
        return True
    except Exception:
        return False

def parse_date_input(text: str) -> tuple:
    """Разбирает ввод пользователя на дату и необязательное время.
    Возвращает (date_str, birth_time_str | None)."""
    parts = text.strip().split()
    date_str = parts[0]
    birth_time = None
    if len(parts) >= 2:
        time_part = parts[1]
        try:
            datetime.strptime(time_part, "%H:%M")
            birth_time = time_part
        except ValueError:
            pass
    return date_str, birth_time

def format_user_name(user: types.User) -> str:
    name_parts = []
    if user.first_name:
        name_parts.append(user.first_name)
    if user.last_name:
        name_parts.append(user.last_name)
    return " ".join(name_parts) if name_parts else "Дорогой друг"

def calculate_active_users():
    now = datetime.now()
    active_count = 0
    inactive_count = 0

    for user_id_str, user_data in storage.users.items():
        if "last_active" in user_data:
            try:
                last_active = datetime.strptime(user_data["last_active"], "%Y-%m-%d %H:%M:%S")
                days_inactive = (now - last_active).days

                if days_inactive <= 30:
                    active_count += 1
                else:
                    inactive_count += 1
            except:
                active_count += 1
        else:
            active_count += 1

    return active_count, inactive_count

# =====================
# SAFE REPLY HELPER
# =====================

async def safe_reply(message: Message, text: str, reply_markup=None):
    """Отправка с Markdown, fallback на plain text при ошибке"""
    try:
        await message.answer(text, parse_mode="Markdown", reply_markup=reply_markup)
    except Exception:
        try:
            clean_text = text.replace('*', '').replace('_', '').replace('`', '')
            await message.answer(clean_text, reply_markup=reply_markup)
        except Exception as e:
            logger.error("Failed to send message: %s", e)
            await message.answer(
                "Произошла ошибка при отправке результата. Попробуйте ещё раз.",
                reply_markup=reply_markup
            )

# =====================
# HANDLERS
# =====================

@router.message(CommandStart())
async def start(m: Message):
    user_id = m.from_user.id
    username = m.from_user.username or ""
    first_name = m.from_user.first_name or ""
    last_name = m.from_user.last_name or ""

    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    is_new_user = str(user_id) not in storage.users

    if is_new_user:
        storage.users[str(user_id)] = {
            "username": username,
            "first_name": first_name,
            "last_name": last_name,
            "joined": now_str,
            "last_active": now_str,
            "total_requests": 0
        }
        storage.stats["total_users"] = len(storage.users)
        storage.stats["daily_stats"]["new_users"] = storage.stats["daily_stats"].get("new_users", 0) + 1
        storage.stats["user_registration_dates"][str(user_id)] = now_str
    else:
        storage.users[str(user_id)]["last_active"] = now_str

    storage.stats["user_last_activity"][str(user_id)] = now_str
    await storage.save_all()

    user_name = format_user_name(m.from_user)

    welcome_messages = [
        f"✨ Приветствую, {user_name}! Я — ваш личный астро-нумеролог.",
        f"🌟 Добро пожаловать, {user_name}! Готовы раскрыть тайны звёзд и чисел?",
        f"🔮 Здравствуйте, {user_name}! Звёзды и числа расскажут многое о вашем пути.",
        f"💫 Рад видеть вас, {user_name}! Давайте исследуем мир астрологии и нумерологии вместе."
    ]

    welcome_text = random.choice(welcome_messages) + "\n\n" + "Выберите, что вас интересует:"

    await m.answer(welcome_text, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(user_id, "start")

@router.message(lambda m: m.text == "🔮 Мой профиль")
async def profile_main(m: Message):
    user_id = m.from_user.id
    await PersonalizationEngine.update_user_profile(user_id, "profile_request")
    stored_date = PersonalizationEngine.get_user_birth_date(user_id)
    if stored_date:
        await m.answer(
            f"🔮 *{format_user_name(m.from_user)}, ваш профиль*\n\n"
            f"Я помню вашу дату рождения: *{stored_date}*.\n\n"
            "Сразу формирую ваш профиль.",
            parse_mode="Markdown",
            reply_markup=main_menu(user_id)
        )
        await process_profile(m, stored_date)
        return
    await show_birth_date_picker(m)

@router.message(lambda m: m.text == "💞 Совместимость")
async def compatibility_main(m: Message):
    user_id = m.from_user.id
    await PersonalizationEngine.update_user_profile(user_id, "compatibility_request_general")
    await m.answer(
        "💞 *Совместимость*\n\n"
        "Введите две даты рождения через пробел:\n\n"
        "Например: 15.05.1990 22.08.1988\n\n"
        "Я проанализирую совместимость по:\n"
        "• Знакам зодиака и стихиям ♈♌\n"
        "• Числам жизненного пути 🔢\n"
        "• Типам отношений 💑\n"
        "• Сильным сторонам пары 💪\n"
        "• Зонам роста отношений 🔄",
        parse_mode="Markdown",
        reply_markup=main_menu(user_id)
    )

@router.message(lambda m: m.text == "🔮 Гороскоп")
async def horoscope_main(m: Message):
    user_id = m.from_user.id
    await PersonalizationEngine.update_user_profile(user_id, "horoscope_request")
    await m.answer(
        "🔮 *Гороскоп*\n\n"
        "Выберите период для вашего астро-нумерологического гороскопа:",
        parse_mode="Markdown",
        reply_markup=horoscope_type_menu()
    )

@router.callback_query(lambda c: c.data.startswith("horoscope_"))
async def process_horoscope_type(callback: types.CallbackQuery):
    h_type = callback.data.split("_")[1]
    action = f"horoscope_{h_type}"
    await PersonalizationEngine.update_user_profile(callback.from_user.id, action)
    stored_date = PersonalizationEngine.get_user_birth_date(callback.from_user.id)
    await callback.answer()
    if stored_date:
        await horoscope_handler(callback.message, stored_date, action)
        return
    await callback.message.edit_text(
        "📅 *Выберите дату рождения*\n\nВручную ничего вводить не нужно.",
        parse_mode="Markdown",
        reply_markup=birth_years_keyboard()
    )

@router.message(lambda m: m.text == "🔢 Нумерология")
async def numerology_main(m: Message):
    user_id = m.from_user.id
    await PersonalizationEngine.update_user_profile(user_id, "numerology_request")
    stored_date = PersonalizationEngine.get_user_birth_date(user_id)
    if stored_date:
        await process_numerology(m, stored_date)
        return
    await show_birth_date_picker(m)

@router.message(lambda m: m.text == "🌌 Натальный портрет")
async def natal_chart_main(m: Message):
    user_id = m.from_user.id
    await PersonalizationEngine.update_user_profile(user_id, "natal_chart_request")
    stored_date = PersonalizationEngine.get_user_birth_date(user_id)
    if stored_date:
        await natal_chart_handler(m, stored_date, None)
        return
    await show_birth_date_picker(m)

@router.message(lambda m: m.text == "✨ Карта дня")
async def daily_card_main(m: Message):
    user_id = m.from_user.id
    stored_date = PersonalizationEngine.get_user_birth_date(user_id)
    if stored_date:
        await daily_card_handler(m, stored_date)
        return
    await PersonalizationEngine.update_user_profile(user_id, "daily_card_request")
    await show_birth_date_picker(m)

@router.message(lambda m: m.text == "👑 Админ-панель")
async def admin_button_handler(m: Message):
    user_id = m.from_user.id

    if user_id in ADMIN_IDS:
        await m.answer(
            "👑 *Панель администратора*\n\n"
            "Выберите действие:",
            parse_mode="Markdown",
            reply_markup=admin_menu()
        )
    else:
        await m.answer(
            "Эта функция доступна только администраторам",
            reply_markup=main_menu(user_id)
        )

@router.message(lambda m: m.text == "📊 Статистика")
async def admin_stats(m: Message):
    user_id = m.from_user.id

    if user_id not in ADMIN_IDS:
        await m.answer("Доступ запрещен", reply_markup=main_menu(user_id))
        return

    active_users, inactive_users = calculate_active_users()
    storage.stats["active_users"] = active_users
    storage.stats["inactive_users"] = inactive_users
    await storage.save_all()

    total_calculations = (
        storage.stats.get("calculations", 0) +
        storage.stats.get("compatibility_checks", 0) +
        storage.stats.get("forecasts", 0) +
        storage.stats.get("horoscopes", 0)
    )

    total_users = len(storage.users)
    avg_requests = total_calculations / total_users if total_users > 0 else 0

    current_year = datetime.now().year
    users_this_month = 0
    users_this_year = 0

    for reg_date in storage.stats.get("user_registration_dates", {}).values():
        try:
            reg_datetime = datetime.strptime(reg_date, "%Y-%m-%d %H:%M:%S")
            if reg_datetime.year == current_year:
                users_this_year += 1
                if reg_datetime.month == datetime.now().month:
                    users_this_month += 1
        except:
            pass

    stats_text = f"""
📊 *Статистика бота*

👥 *Пользователи:*
• Всего пользователей: {total_users}
• Активных (последние 30 дней): {active_users}
• Неактивных (более 30 дней): {inactive_users}
• Новых в этом году: {users_this_year}
• Новых в этом месяце: {users_this_month}

📈 *Анализов выполнено (всего: {total_calculations}):*
• Профилей и нумерологий: {storage.stats.get("calculations", 0)}
• Проверок совместимости: {storage.stats.get("compatibility_checks", 0)}
• Прогнозов (архив): {storage.stats.get("forecasts", 0)}
• Персональных гороскопов: {storage.stats.get("horoscopes", 0)}

📊 *Средние показатели:*
• Запросов на пользователя: {avg_requests:.1f}

📅 *За сегодня ({datetime.now().strftime("%d.%m.%Y")}):*
• Новых пользователей: {storage.stats.get("daily_stats", {}).get("new_users", 0)}
• Выполнено анализов: {storage.stats.get("daily_stats", {}).get("calculations", 0)}

🎯 *Популярные функции:*
1. {max(storage.stats.get("popular_features", {}), key=storage.stats.get("popular_features", {}).get, default="Нет данных")} ({storage.stats.get("popular_features", {}).get(max(storage.stats.get("popular_features", {}), key=storage.stats.get("popular_features", {}).get, default=""), 0)} раз)
"""

    await m.answer(stats_text, parse_mode="Markdown", reply_markup=admin_menu())

@router.message(lambda m: m.text == "👥 Пользователи")
async def admin_users(m: Message):
    user_id = m.from_user.id

    if user_id not in ADMIN_IDS:
        await m.answer("Доступ запрещен", reply_markup=main_menu(user_id))
        return

    try:
        from html import escape

        total_users = len(storage.users)
        recent_users = []
        inactive_users_list = []
        now = datetime.now()

        for uid, user_data in list(storage.users.items())[-10:]:
            username = str(user_data.get("username") or "без username").lstrip("@")
            first_name = str(user_data.get("first_name") or "")
            last_name = str(user_data.get("last_name") or "")
            name = f"{first_name} {last_name}".strip() or f"Пользователь {str(uid)[-4:]}"
            joined = str(user_data.get("joined") or "неизвестно")
            last_active = str(user_data.get("last_active") or "никогда")

            try:
                if last_active != "никогда":
                    last_active_dt = datetime.strptime(last_active, "%Y-%m-%d %H:%M:%S")
                    days_inactive = max(0, (now - last_active_dt).days)
                    status = "🟢" if days_inactive <= 7 else "🟡" if days_inactive <= 30 else "🔴"
                    if days_inactive > 30:
                        inactive_users_list.append(
                            f"• {escape(name)} — неактивен {days_inactive} дн."
                        )
                else:
                    status = "⚪"
            except (ValueError, TypeError):
                status = "⚪"

            safe_name = escape(name)
            safe_username = escape(username)
            user_info = f"{status} <b>{safe_name}</b> (@{safe_username})"
            user_info += f"\n   📅 Регистрация: {escape(joined)}"
            user_info += f"\n   ⏱️ Последняя активность: {escape(last_active)}"
            recent_users.append(user_info)

        try:
            users_file_size = Path("users.json").stat().st_size if Path("users.json").exists() else 0
        except OSError:
            users_file_size = 0

        users_text = (
            "👥 <b>Информация о пользователях</b>\n\n"
            f"📊 Всего пользователей: <b>{total_users}</b>\n\n"
            "📈 <b>Последние 10 пользователей</b> "
            "(⚪ — нет данных, 🟢 — активен, 🟡 — давно, 🔴 — неактивен):\n"
            + ("\n\n".join(recent_users) if recent_users else "• Нет данных")
            + "\n\n📉 <b>Неактивные пользователи (более 30 дней):</b>\n"
            + ("\n".join(inactive_users_list[:5]) if inactive_users_list else "• Нет неактивных пользователей")
            + f"\n\n📁 Файл: <code>users.json</code>\n💾 Размер: {users_file_size} байт"
        )

        await m.answer(users_text, parse_mode="HTML", reply_markup=admin_menu())
    except Exception:
        logger.exception("Failed to build admin users report")
        await m.answer(
            "Не удалось сформировать список пользователей. Ошибка записана в лог.",
            reply_markup=admin_menu()
        )

# Temporary draft text for each administrator composing a broadcast.
_broadcast_drafts: Dict[int, str] = {}


@router.message(lambda m: m.text == "📢 Рассылка")
async def admin_broadcast(m: Message):
    user_id = m.from_user.id

    if user_id not in ADMIN_IDS:
        await m.answer("Доступ запрещён", reply_markup=main_menu(user_id))
        return

    recipient_count = len(storage.users)
    _broadcast_drafts.pop(user_id, None)
    await m.answer(
        "📢 <b>Рассылка пользователям</b>\n\n"
        f"Получателей в базе: <b>{recipient_count}</b>.\n\n"
        "Отправьте следующим сообщением текст рассылки. "
        "Я покажу предварительный просмотр и попрошу подтверждение перед отправкой.\n\n"
        "Для отмены нажмите «Отмена» или отправьте /cancel.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Отмена", callback_data="broadcast:cancel")
        ]])
    )
    _broadcast_drafts[user_id] = ""


@router.callback_query(lambda c: c.data in {"broadcast:confirm", "broadcast:cancel"})
async def handle_broadcast_action(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    if user_id not in ADMIN_IDS:
        await callback.answer("Доступ запрещён", show_alert=True)
        return

    if callback.data == "broadcast:cancel":
        _broadcast_drafts.pop(user_id, None)
        await callback.answer("Рассылка отменена")
        if callback.message:
            await callback.message.edit_text("Рассылка отменена.")
        return

    message_text = _broadcast_drafts.get(user_id)
    if not message_text:
        await callback.answer("Сначала подготовьте текст рассылки.", show_alert=True)
        return

    # Freeze this draft before sending to prevent duplicate confirmation clicks.
    _broadcast_drafts.pop(user_id, None)
    recipient_ids = []
    for raw_id in storage.users.keys():
        try:
            recipient_ids.append(int(raw_id))
        except (TypeError, ValueError):
            logger.warning("Skipping invalid Telegram user ID in users.json: %r", raw_id)

    await callback.answer("Рассылка запущена")
    status_message = None
    if callback.message:
        status_message = await callback.message.edit_text(
            f"📤 Рассылка началась. Получателей: {len(recipient_ids)}.\n"
            "Пожалуйста, дождитесь итогового отчёта."
        )

    sent = 0
    failed = 0
    blocked_or_unavailable = 0

    for recipient_id in recipient_ids:
        try:
            await bot.send_message(recipient_id, message_text)
            sent += 1
        except Exception as exc:
            failed += 1
            # Telegram commonly returns 403 when a user blocked the bot.
            if getattr(exc, "status_code", None) == 403 or "TelegramForbiddenError" in type(exc).__name__:
                blocked_or_unavailable += 1
            logger.warning("Broadcast failed for user %s: %s", recipient_id, exc)
        await asyncio.sleep(0.05)

    report = (
        "✅ <b>Рассылка завершена</b>\n\n"
        f"👥 Получателей: {len(recipient_ids)}\n"
        f"✅ Успешно отправлено: {sent}\n"
        f"⚠️ Ошибок отправки: {failed}\n"
        f"🚫 Заблокировали бота или недоступны: {blocked_or_unavailable}"
    )
    if status_message:
        await status_message.edit_text(report, parse_mode="HTML")
    else:
        await bot.send_message(user_id, report, parse_mode="HTML")


@router.message(lambda m: m.from_user and m.from_user.id in _broadcast_drafts)
async def receive_broadcast_text(m: Message):
    user_id = m.from_user.id
    if user_id not in ADMIN_IDS:
        _broadcast_drafts.pop(user_id, None)
        return

    if m.text == "/cancel" or m.text == "🔙 В главное меню":
        _broadcast_drafts.pop(user_id, None)
        await m.answer("Рассылка отменена.", reply_markup=admin_menu())
        return

    if not m.text or not m.text.strip():
        await m.answer("Пожалуйста, отправьте текстовое сообщение для рассылки.")
        return

    _broadcast_drafts[user_id] = m.text.strip()
    preview = m.text.strip()
    if len(preview) > 3500:
        await m.answer("Сообщение слишком длинное для безопасного предпросмотра. Отправьте текст короче 3500 символов.")
        _broadcast_drafts[user_id] = ""
        return

    await m.answer(
        "🔎 <b>Предпросмотр рассылки</b>\n\n"
        f"{__import__('html').escape(preview)}\n\n"
        f"Получателей в базе: <b>{len(storage.users)}</b>\n\n"
        "Отправить это сообщение всем пользователям?",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Отправить всем", callback_data="broadcast:confirm"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="broadcast:cancel")
        ]])
    )

@router.message(lambda m: m.text == "🔙 В главное меню")
async def back_to_main(m: Message):
    user_id = m.from_user.id
    await m.answer(
        "Возвращаемся в главное меню:",
        reply_markup=main_menu(user_id)
    )

@router.message(lambda m: m.text == "🏠 Главное меню")
async def show_main_menu(m: Message):
    user_id = m.from_user.id
    await m.answer(
        "🏠 <b>Главное меню</b>\nВыберите нужный раздел:",
        parse_mode="HTML",
        reply_markup=main_menu(user_id)
    )

@router.message(Command("menu"))
async def menu_command(m: Message):
    user_id = m.from_user.id
    await m.answer(
        "🏠 <b>Главное меню</b>\nВыберите нужный раздел:",
        parse_mode="HTML",
        reply_markup=main_menu(user_id)
    )

@router.message(lambda m: m.text == "ℹ️ О боте")
async def about_bot(m: Message):
    user_id = m.from_user.id

    about_text = f"""
🌟 *Астро-нумерологический бот с AI*

Я — ваш персональный астро-нумеролог, использующий искусственный интеллект для глубокого анализа.

✨ *Что я умею:*
• Создавать комбинированный профиль (астрология + нумерология)
• Составлять глубокий нумерологический портрет
• Генерировать персональные гороскопы по знаку зодиака
• Анализировать совместимость по знакам и числам
• Составлять натальную карту (база на всю жизнь)
• Создавать карту дня (транзиты планет сегодня)

🔮 *Мой подход:*
Я сочетаю астрологию (знаки зодиака, стихии) и нумерологию (числа жизненного пути) с современными психологическими знаниями. Все анализы уникальны и создаются специально для вас.

📊 *Статистика:*
• Пользователей: {storage.stats["total_users"]}
• Анализов выполнено: {storage.stats.get("calculations", 0) + storage.stats.get("compatibility_checks", 0) + storage.stats.get("horoscopes", 0)}

💡 *Совет:* Регулярно обращайтесь за анализом — звёзды и числа могут раскрывать новые грани вашего пути!

🌐 *Веб-админка:* {BASE_URL}{ADMIN_PATH}
"""

    await m.answer(about_text, parse_mode="Markdown", reply_markup=main_menu(user_id))

# =====================
# MAIN ANALYZERS
# =====================

@router.message(lambda m: is_date(m.text))
async def date_analysis_handler(m: Message):
    # Две даты — это запрос на совместимость. Проверяем это ДО обычного
    # обработчика одной даты, иначе первая дата ошибочно запускает профиль.
    parts = (m.text or "").strip().split()
    if len(parts) == 2 and all(is_date(part) for part in parts):
        await compatibility_analysis_handler(m)
        return

    user_id = m.from_user.id
    date_str, birth_time = parse_date_input(m.text)
    user_history = storage.personalization["user_history"].get(str(user_id), {"actions": []})
    if not user_history["actions"]:
        await process_profile(m, date_str)
        return
    last_action = user_history["actions"][-1]["action"]
    if "horoscope" in last_action:
        await horoscope_handler(m, date_str, last_action)
    elif last_action == "numerology_request":
        await process_numerology(m, date_str)
    elif last_action == "natal_chart_request":
        await natal_chart_handler(m, date_str, birth_time)
    elif last_action == "daily_card_request":
        await daily_card_handler(m, date_str)
    elif last_action in ("profile_request", "portrait_request"):
        await process_profile(m, date_str)
    elif "forecast" in last_action:
        await horoscope_handler(m, date_str, last_action)
    else:
        await process_profile(m, date_str)

async def process_profile(m: Message, date_str: str):
    user_id = m.from_user.id

    life_number = NumerologyFeatures.calculate_life_path_number(date_str)
    zodiac = get_zodiac_sign(date_str)
    zodiac_name = zodiac["name"] if zodiac else "не определён"
    zodiac_emoji = zodiac["emoji"] if zodiac else "🔮"
    zodiac_element = zodiac["element"] if zodiac else "не определена"

    await m.answer("🔮 Составляю ваш профиль...")

    storage.stats["calculations"] = storage.stats.get("calculations", 0) + 1
    storage.stats["popular_features"]["profile"] = storage.stats["popular_features"].get("profile", 0) + 1
    storage.stats["daily_stats"]["calculations"] = storage.stats["daily_stats"].get("calculations", 0) + 1

    user_id_str = str(user_id)
    if user_id_str in storage.users:
        storage.users[user_id_str]["last_active"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        storage.users[user_id_str]["total_requests"] = storage.users[user_id_str].get("total_requests", 0) + 1
        await storage.save_all()

    storage.stats["user_last_activity"][user_id_str] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    await storage.save_all()

    day_number = NumerologyFeatures.calculate_day_number(date_str)
    month_number = NumerologyFeatures.calculate_month_number(date_str)
    year_number = NumerologyFeatures.calculate_year_number(date_str)

    prompt = f"""
Ты — профессиональный астро-нумеролог и психолог-консультант премиум-уровня.
Не составляй универсальный текст про знак или число: каждый вывод связывай с конкретными исходными данными.

Создай комбинированный портрет личности для человека, родившегося {date_str}.
Знак зодиака: {zodiac_name} (стихия: {zodiac_element}).
Число жизненного пути: {life_number if life_number else "не определено"}.
Число дня рождения: {day_number}.
Число месяца рождения: {month_number}.
Число года рождения: {year_number}.

ТРЕБОВАНИЯ К СТИЛЮ:
- чистый литературный русский
- спокойный, уверенный, экспертный тон
- без мистического пафоса
- без шаблонных фраз
- обращение к человеку на «вы»
- НЕ писать от первого лица
- писать как личный консультант

СТРУКТУРА (строго соблюдать):

1. ЗНАК ЗОДИАКА + ЧИСЛО ПУТИ: ОБЗОР
Как знак {zodiac_name} (стихия {zodiac_element}) и число {life_number} сочетаются, дополняют или контрастируют друг с другом.

2. ЧЕРТЫ ЛИЧНОСТИ (АСТРО + НУМЕРО)
Опишите характер через призму обеих систем: что даёт знак зодиака, что — число пути.

3. СИЛЬНЫЕ СТОРОНЫ
3–4 качества, объединяющие астрологические и нумерологические характеристики.

4. ЗОНЫ РОСТА
Не более 3 пунктов. Честно, но поддерживающе.

5. КАРЬЕРА И РЕАЛИЗАЦИЯ
Опишите стиль работы, принятие решений, отношение к риску, ответственности и долгим проектам. Не выдавайте случайный список профессий.

6. ОТНОШЕНИЯ
Как знак зодиака и число пути влияют на стиль в близких отношениях.

7. ИТОГОВЫЙ ВЕКТОР
Сформулируйте 3 конкретных практических вывода, которые человек может применить в жизни.

ОБЪЁМ: 330–390 слов.
Не придумывайте дополнительные числа, факты, события или положения планет.

ЗАПРЕЩЕНО:
- писать «я»
- клише
- общие формулировки
- философские рассуждения
"""

    analysis = await ask_groq(prompt, "profile")
    personalized_analysis = PersonalizationEngine.personalize_response(user_id, analysis, "profile")

    final_response = f"""
🔮 *Ваш профиль* 🔮

{personalized_analysis}

*{zodiac_emoji} {zodiac_name} | Число пути: {life_number}*
📅 *Дата анализа:* {datetime.now().strftime("%d.%m.%Y")}
"""

    await safe_reply(m, final_response, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(user_id, "profile_analysis", {"date": date_str}, birth_date=date_str)

async def process_numerology(m: Message, date_str: str):
    user_id = m.from_user.id

    life_number = NumerologyFeatures.calculate_life_path_number(date_str)
    zodiac = get_zodiac_sign(date_str)
    zodiac_name = zodiac["name"] if zodiac else "не определён"
    zodiac_emoji = zodiac["emoji"] if zodiac else "🔮"
    zodiac_element = zodiac["element"] if zodiac else "не определена"

    await m.answer("🔢 Анализирую ваш нумерологический портрет...")

    storage.stats["calculations"] = storage.stats.get("calculations", 0) + 1
    storage.stats["popular_features"]["numerology"] = storage.stats["popular_features"].get("numerology", 0) + 1
    storage.stats["daily_stats"]["calculations"] = storage.stats["daily_stats"].get("calculations", 0) + 1

    user_id_str = str(user_id)
    if user_id_str in storage.users:
        storage.users[user_id_str]["last_active"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        storage.users[user_id_str]["total_requests"] = storage.users[user_id_str].get("total_requests", 0) + 1
        await storage.save_all()

    storage.stats["user_last_activity"][user_id_str] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    await storage.save_all()

    day_number = NumerologyFeatures.calculate_day_number(date_str)
    month_number = NumerologyFeatures.calculate_month_number(date_str)
    year_number = NumerologyFeatures.calculate_year_number(date_str)

    prompt = f"""
Ты — профессиональный нумеролог и психолог-консультант премиум-уровня.
Используй всю числовую структуру даты, а не только число жизненного пути.

Создай глубокий персональный нумерологический портрет для человека,
родившегося {date_str}.
Число жизненного пути: {life_number if life_number else "не определено"}.
Число дня рождения: {day_number}.
Число месяца рождения: {month_number}.
Число года рождения: {year_number}.
Знак зодиака: {zodiac_name} ({zodiac_element}). Используй его только как дополнительный контекст.

ТРЕБОВАНИЯ К СТИЛЮ:
- чистый литературный русский
- спокойный, уверенный, экспертный тон
- без мистического пафоса
- без шаблонных фраз
- обращение к человеку на «вы»
- НЕ писать от первого лица
- писать как личный консультант

СТРУКТУРА (строго соблюдать):

1. КЛЮЧЕВОЕ ЧИСЛО И СМЫСЛ ЖИЗНЕННОГО ПУТИ
Кратко и точно: как это число проявляется в характере и жизненных задачах.

2. ОСНОВНЫЕ ЧЕРТЫ ЛИЧНОСТИ
Опишите сильные и сложные стороны характера, включая внутренние противоречия.

3. СИЛЬНЫЕ СТОРОНЫ
3–4 качества, которые дают человеку устойчивость и надёжность в жизни.

4. ЗОНЫ РОСТА
Не более 3 пунктов. Честно, но поддерживающе.

5. РЕАЛИЗАЦИЯ И КАРЬЕРА
В каких ролях и форматах человек раскрывается лучше всего.

6. ОТНОШЕНИЯ И ЛИЧНАЯ ЖИЗНЬ
Как человек проявляется в близких отношениях и что для него важно.

7. ИТОГОВЫЙ ВЕКТОР
Одно ёмкое резюме личности.

ОБЪЁМ: 330–390 слов.
Не придумывайте дополнительные числа и не повторяйте характеристику числа жизненного пути во всех разделах.

ЗАПРЕЩЕНО:
- писать «я»
- клише
- общие формулировки
- философские рассуждения
"""

    analysis = await ask_groq(prompt, "detailed")
    personalized_analysis = PersonalizationEngine.personalize_response(user_id, analysis, "numerology")

    final_response = f"""
🔢 *Ваш нумерологический портрет* 🔢

{personalized_analysis}

*{zodiac_emoji} {zodiac_name} | Число пути: {life_number}*
📅 *Дата анализа:* {datetime.now().strftime("%d.%m.%Y")}
"""

    await safe_reply(m, final_response, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(user_id, "numerology_analysis", {"date": date_str}, birth_date=date_str)

@router.message(lambda m: m.text and len(m.text.split()) == 2 and all("." in part for part in m.text.split()))
async def compatibility_analysis_handler(m: Message):
    user_id = m.from_user.id
    date1, date2 = m.text.split()

    try:
        DualDateModel(date1=date1, date2=date2)
    except Exception:
        await m.answer("Пожалуйста, введите даты в правильном формате: ДД.ММ.ГГГГ ДД.ММ.ГГГГ")
        return

    await m.answer("💞 Анализирую совместимость...")

    storage.stats["compatibility_checks"] = storage.stats.get("compatibility_checks", 0) + 1
    await storage.save_all()

    life1 = NumerologyFeatures.calculate_life_path_number(date1)
    life2 = NumerologyFeatures.calculate_life_path_number(date2)
    zodiac1 = get_zodiac_sign(date1)
    zodiac2 = get_zodiac_sign(date2)
    z1_name = zodiac1["name"] if zodiac1 else "не определён"
    z1_emoji = zodiac1["emoji"] if zodiac1 else "🔮"
    z1_element = zodiac1["element"] if zodiac1 else "не определена"
    z2_name = zodiac2["name"] if zodiac2 else "не определён"
    z2_emoji = zodiac2["emoji"] if zodiac2 else "🔮"
    z2_element = zodiac2["element"] if zodiac2 else "не определена"

    prompt = f"""
Ты — профессиональный консультант по отношениям, астрологии и нумерологии премиум-уровня.

Создай персональный анализ совместимости двух людей по датам рождения:
1) {date1} — {z1_name} (стихия: {z1_element}), число пути: {life1}
2) {date2} — {z2_name} (стихия: {z2_element}), число пути: {life2}

Требования к стилю:
- чистый литературный русский
- без англицизмов и транслитерации
- тон спокойный, экспертный, уважительный
- без мистического пафоса
- без общих фраз
- обращение в третьем лице («пара», «партнёры»)

СТРУКТУРА (строго соблюдать):

1. ЗОДИАКАЛЬНАЯ СОВМЕСТИМОСТЬ
Анализ пары {z1_name}–{z2_name}: как взаимодействуют их стихии ({z1_element} и {z2_element}), что даёт это сочетание знаков.

2. НУМЕРОЛОГИЧЕСКАЯ СОВМЕСТИМОСТЬ
Как сочетаются числа жизненного пути {life1} и {life2}, что это означает для отношений.

3. ДИНАМИКА ПАРЫ
Покажи, что сближает партнёров и где возникают потенциальные точки напряжения.
Не придумывай процент совместимости: в текущей системе нет объективной формулы для такого числа.

4. СИЛЬНЫЕ СТОРОНЫ СОЮЗА
3–4 конкретных пункта с пояснениями.

5. ВОЗМОЖНЫЕ СЛОЖНОСТИ И РИСКИ
Не более 3 пунктов. Без обвинений, только зоны роста.

6. РЕКОМЕНДАЦИИ ДЛЯ ГАРМОНИЧНОГО РАЗВИТИЯ
4 практичных совета для общения, совместных решений и распределения ответственности.

ОБЪЁМ: 270–300 слов.

ЗАПРЕЩЕНО:
- клише
- повторы
- философские рассуждения
- слова «карма», «вселенная», «потоки»
"""

    analysis = await ask_groq(prompt, "compatibility")
    personalized_analysis = PersonalizationEngine.personalize_response(user_id, analysis, "compatibility")

    final_response = f"""
💞 *Анализ совместимости* 💞

*{z1_emoji} {z1_name} (путь {life1}) + {z2_emoji} {z2_name} (путь {life2})*

{personalized_analysis}

*{z1_emoji} {z1_name} | Число пути: {life1}*
*{z2_emoji} {z2_name} | Число пути: {life2}*
"""
    await safe_reply(m, final_response, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(user_id, "compatibility_analysis", {"dates": [date1, date2]})

# === FORECAST AGENT PIPELINE V1 ===
async def horoscope_handler(m: Message, date_str: str, last_action: str):
    """Профессиональный прогноз: расчёт -> отбор факторов -> LLM -> детерминированный QA."""
    user_id = m.from_user.id

    h_type = last_action.split("_", 1)[1] if "_" in last_action else "today"
    if h_type not in {"today", "tomorrow", "week", "month"}:
        h_type = "today"

    type_names = {
        "today": "сегодня",
        "tomorrow": "завтра",
        "week": "неделю",
        "month": "месяц",
    }
    period_display = type_names[h_type]
    tz_name = "Europe/Moscow"
    today = datetime.now(ZoneInfo(tz_name)).date()

    if h_type == "today":
        start = end = today
    elif h_type == "tomorrow":
        start = end = today + timedelta(days=1)
    elif h_type == "week":
        start = today
        end = today + timedelta(days=6)
    else:
        # Если до конца месяца осталось не больше недели, прогнозируем следующий
        # полный месяц: иначе пользователь получит почти целиком прошедший период.
        current_month_end = today.replace(
            day=calendar.monthrange(today.year, today.month)[1]
        )
        if (current_month_end - today).days <= 7:
            if today.month == 12:
                start = today.replace(year=today.year + 1, month=1, day=1)
            else:
                start = today.replace(month=today.month + 1, day=1)
        else:
            start = today
        end = start.replace(day=calendar.monthrange(start.year, start.month)[1])

    date_description = (
        start.strftime("%d.%m.%Y")
        if start == end
        else f"{start.strftime('%d.%m.%Y')} – {end.strftime('%d.%m.%Y')}"
    )

    await m.answer(f"🔮 Создаю гороскоп на {period_display}...")

    storage.stats["horoscopes"] = storage.stats.get("horoscopes", 0) + 1
    await storage.save_all()

    life_number = NumerologyFeatures.calculate_life_path_number(date_str)
    zodiac = get_zodiac_sign(date_str)
    zodiac_name = zodiac["name"] if zodiac else "не определён"
    zodiac_emoji = zodiac["emoji"] if zodiac else "🔮"
    zodiac_element = zodiac["element"] if zodiac else "не определена"

    start_str = start.strftime("%d.%m.%Y")
    end_str = end.strftime("%d.%m.%Y")

    if h_type in {"today", "tomorrow"}:
        sky = calculate_daily_sky(start_str, tz_name)
        personal_day = calculate_personal_day(date_str, start_str)
        plan = build_forecast_plan(
            sky=sky,
            period=h_type,
            zodiac_name=zodiac_name,
            life_number=life_number,
            personal_day=personal_day,
        )
        context = render_forecast_context(plan)
        number_label = "личный день"
        number_value = personal_day["personal_day"]
    else:
        # Для QA сохраняем полный набор рассчитанных событий, чтобы проверка
        # могла подтвердить любой упомянутый аспект или переход. В запрос к модели
        # отправляем компактную выборку, иначе месячный контекст превышает лимит Groq TPM.
        events = build_period_sky_summary(start_str, end_str, tz_name, max_events=None)
        # Выбираем не более 14 событийных дат равномерно по месяцу,
        # не пересчитывая эфемериды второй раз.
        events_by_date: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            events_by_date.setdefault(event["date"], []).append(event)
        event_dates = sorted(events_by_date)
        if len(event_dates) <= 14:
            selected_event_dates = event_dates
        else:
            indexes = [round(i * (len(event_dates) - 1) / 13) for i in range(14)]
            selected_event_dates = [event_dates[index] for index in indexes]
        prompt_events = [
            events_by_date[event_date][0]
            for event_date in selected_event_dates
        ]
        # Все реальные переходы Луны обязательно передаём модели: их немного,
        # а по редкой выборке опорных дат модель начинала выдумывать промежуточные знаки.
        moon_ingresses = [
            event for event in events
            if event.get("type") == "переход"
            and str(event.get("text", "")).startswith("Луна:")
        ]
        prompt_event_keys = {(event.get("date"), event.get("text")) for event in prompt_events}
        for event in moon_ingresses:
            key = (event.get("date"), event.get("text"))
            if key not in prompt_event_keys:
                prompt_events.append(event)
                prompt_event_keys.add(key)
        prompt_events.sort(key=lambda event: (event.get("date", ""), event.get("text", "")))
        moon_positions = build_period_moon_signs(start_str, end_str, tz_name)
        plan = {
            "period": h_type,
            "date": date_description,
            "zodiac": zodiac_name,
            "life_number": life_number,
            "events": events,
            "moon_positions": moon_positions,
            "source": "Swiss Ephemeris / Moshier fallback",
        }
        event_lines = "\n".join(f"- {e['date']}: {e['text']}" for e in prompt_events)
        # Лунные позиции для промпта сокращаем до одного ориентира примерно
        # на каждые три дня; полный ежедневный список остаётся в plan для QA.
        moon_items = list(moon_positions.items())
        moon_step = max(1, (len(moon_items) + 9) // 10)
        sampled_moon_positions = moon_items[::moon_step]
        if moon_items and moon_items[-1] not in sampled_moon_positions:
            sampled_moon_positions.append(moon_items[-1])
        moon_lines = "\n".join(
            f"- {date}: Луна в {sign} в 12:00 по {tz_name}"
            for date, sign in sampled_moon_positions
        )
        moon_ingress_lines = "\n".join(
            f"- {event['date']}: {event['text']}"
            for event in moon_ingresses
        )
        context = (
            f"РАССЧИТАННЫЕ СОБЫТИЯ ПЕРИОДА {date_description}. ИСПОЛЬЗУЙ ТОЛЬКО ИХ. "
            "Обычные аспекты показаны выборочно, но переходы Луны ниже перечислены полностью. "
            "Не придумывай другие аспекты или переходы и не переноси событие на другую дату.\n"
            + (event_lines if event_lines else "- В выбранном периоде нет событий, прошедших установленный порог отбора.")
            + "\n\nПОЛНЫЙ СПИСОК РАССЧИТАННЫХ ПЕРЕХОДОВ ЛУНЫ (строго соблюдай даты и порядок):\n"
            + (moon_ingress_lines if moon_ingress_lines else "- Переходы Луны в этом периоде не рассчитаны.")
            + "\n\nРАСЧЁТНЫЙ ЗНАК ЛУНЫ В ОПОРНЫЕ ДАТЫ (положение на 12:00, не аспект):\n"
            + moon_lines
        )
        if h_type == "week":
            number_value = NumerologyFeatures.calculate_period_number(start_str, end_str)
            number_label = "число недели"
        else:
            number_value = NumerologyFeatures.calculate_month_period_number(start_str)
            number_label = "число месяца"

    # Передаём в контроль качества отдельно число жизненного пути и число периода.
    plan["period_number"] = number_value
    plan["period_number_label"] = number_label
    if h_type not in {"today", "tomorrow"}:
        context += (
            "\n\nНОМЕРОЛОГИЧЕСКИЕ ДАННЫЕ:\n"
            f"- Число жизненного пути: {life_number}\n"
            f"- {number_label.capitalize()}: {number_value}\n"
            "Не смешивай эти показатели и не меняй их числовые значения."
        )

    if h_type in {"today", "tomorrow"}:
        prompt = f"""
Ты — автор оригинального персонального гороскопа с живой, увлекательной подачей популярного астрологического видео-прогноза. Не имитируй конкретного автора и не используй узнаваемые фразы из чужих материалов.

Период: {period_display} ({date_description})
Дата рождения: {date_str}
Знак: {zodiac_name} (стихия: {zodiac_element})
Число жизненного пути: {life_number if life_number else "не определено"}

{context}

КРИТИЧЕСКИЕ ПРАВИЛА:
1. Положение планеты в знаке — это только положение. Оно НЕ является аспектом.
2. Называть аспект можно только в точной паре планет, которая есть в блоке «РАССЧИТАННЫЕ АСПЕКТЫ».
3. Не соединяйте два независимых положения словами «создают напряжение», если между ними нет рассчитанного аспекта.
4. Луна должна быть отдельной частью прогноза: знак + фаза.
5. Если есть переход планеты в другой знак, используйте его как отдельное событие и не смешивайте с аспектом.
6. Не утверждайте неизбежные события. Используйте «может», «вероятно», «стоит обратить внимание».
7. Нумерология — вспомогательный слой. Не заменяйте ею астрологические факторы.
8. Не используйте слово «сегодня» в прогнозе на завтра, кроме явного сравнения «в отличие от сегодня».
9. Не добавляйте факты, которых нет в расчётном блоке.
10. Не называйте положение Солнца, Луны или другой планеты в знаке, если оно прямо не указано во входных расчётных данных.
11. Не перечисляйте предполагаемые переходы Луны. Для переходов используйте только строки «Луна: знак → знак» из рассчитанных событий и сохраняйте их даты и порядок.
12. Это развлекательная интерпретация, а не научное предсказание.

Подача: профессиональный авторский прогноз — тёплый, уверенный, выразительный и разговорный, с ясной интерпретацией факторов и практическими рекомендациями. Не имитируй Анжелу Перл или другого конкретного автора и не используй узнаваемые фразы.
Избегай общих зачинов и повторов. Каждый раздел должен раскрывать новую мысль и связывать её с подтверждённым расчётом. Если фактор не подтверждён, не упоминай его ради красивого текста.
Начни с 1–2 цепляющих предложений: обозначь главную тему дня через конкретное внутреннее противоречие или жизненный выбор, который логично следует из рассчитанных факторов. Не выдумывай событие и не используй пустые зачины вроде «вы ощущаете», «энергия подсказывает», «этот день принесёт».
Далее используй эти эмодзи-разделители, без дополнительных текстовых заголовков:
🌅 — главный фон дня: объясни основной астрологический фактор простым языком и покажи, как он может проявиться в обычной жизни, 2–3 предложения.
🌙 — Луна: грамотно назови знак и фазу, если они есть во входных данных; дай отдельную интерпретацию без повторения главного блока, 2 предложения.
💼 — работа и дела: одна конкретная возможная ситуация и практичное действие, 2–3 предложения.
💬 — отношения и общение: отдельная узнаваемая ситуация и полезный способ действовать, 2 предложения.
⚡ — зона напряжения: используй только подтверждённый аспект или событие. Не повторяй фактор из блока 💼 или 💬; если отдельного подтверждённого риска нет, напиши кратко о том, как избежать перегрузки, не приписывая это планетам.
🔢 — {number_label} {number_value}: объясни нумерологическую интерпретацию простым языком, без повторения уже сказанного.
💡 — один конкретный шаг на {period_display}, который можно выполнить на практике.
✨ — короткий запоминающийся итог, который объединяет тему дня и действие, без категоричных предсказаний.

Правила качества:
- Каждый раздел должен добавлять новую мысль; не повторяй слова «баланс», «напряжение», «спокойствие», «внутренний мир» в нескольких разделах.
- Не делай прогноз полностью взаимозаменяемым для любого знака: используй знак и его стихию как контекст, но не приписывай знаку черты как научно доказанный факт.
- Не превращай каждый астрологический фактор в угрозу. Объясняй смысл спокойно и предметно.
- Не называй аспект, если точная пара планет не указана в рассчитанных данных. Не выводи аспект из двух положений планет.
- Перед ответом проверь русский язык, согласование рода и числа, названия фаз Луны и отсутствие противоречий. Например, пиши «полнолуние», а не «полное Луна».
- Не добавляй астрономические сведения, которых нет во входных данных; если фаза или аспект не указаны, не угадывай их.

Объём: 190–230 слов.
Обращение только на «вы».
Не используй англицизмы, транслитерацию, слова «карма», «вселенная», «потоки».
"""
    elif h_type == "week":
        prompt = f"""
Ты — автор оригинального прогноза на неделю {date_description} с живой, образной подачей популярного астрологического видео-прогноза. Не имитируй конкретного автора и не копируй чужие формулировки.
Дата рождения: {date_str}
Знак: {zodiac_name} (стихия: {zodiac_element})
Число жизненного пути: {life_number if life_number else "не определено"}

{context}

Используй только рассчитанные события и таблицу знака Луны на каждый день из списка выше. Не придумывай переходы Луны, транзиты, аспекты, даты или события в жизни человека. Если подходящих событий мало, оставь астрологическую часть нейтральной — не заполняй пробелы выдумками.
Каждое конкретное астрологическое событие связывай с датой из расчётного списка. Не переноси аспект или переход на другой день. Положение Луны в таблице относится к 12:00 по указанному часовому поясу; если в этот день есть рассчитанный переход, учитывай точное время. Когда переход происходит после 12:00, не представляй новый знак как фон всего дня: напиши «к вечеру» или укажи время перехода из списка. Называй оба знака только в соответствии с рассчитанным событием.
Не превращай соседство двух планет в описание их взаимодействия: фразы о том, что они «создают общий фон», «усиливают друг друга» или конфликтуют, допустимы только при наличии рассчитанного аспекта.
Разделяй положение планеты и аспект: положение само по себе не означает напряжение или гармонию. Не называй аспект, если точная пара планет и дата не указаны во входных данных.
Не обещай конкретный результат. Используй вероятностные формулировки.

Подача должна напоминать увлекательный авторский разбор недели: начни с главной темы и возможного выбора, который логично связан с расчётными событиями. Не копируй конкретных астрологов и чужие формулировки. Пиши естественно, с разнообразным ритмом предложений, избегай общих фраз и искусственной интриги.
Каждый раздел должен добавлять новую мысль, а не пересказывать главный тезис.
Число жизненного пути пользователя: ${life_number if life_number else "не определено"}. Не называй число недели числом жизненного пути и не используй фразы «жизненная дорога отмечена числом» для числа недели. Значение числа жизненного пути нельзя менять; в разделе 🎯 обсуждай только число недели ${number_value}.

Формат — только эти эмодзи-разделители:
🌟 — главная тема недели и почему она важна, 2–3 предложения.
📅 — начало недели: конкретный рассчитанный акцент, если он есть; не выдумывай события.
📅 — середина недели: отдельный акцент, отличный от начала.
📅 — конец недели: как подвести итоги и на что обратить внимание, опираясь на события периода.
💼 — работа и деньги: возможная жизненная ситуация и практическое действие.
💬 — отношения и общение: отдельная ситуация и полезный способ действовать.
⚡ — один риск, подтверждённый расчётными данными; если явного риска нет, дай нейтральный совет по управлению нагрузкой без астрологического обоснования.
💡 — одна конкретная стратегия, которую можно применить на этой неделе.
🎯 — укажи строго «Число недели {number_value}»: краткая нумерологическая интерпретация как символическая практика, не как установленный факт. Не называй это числом жизненного пути и не меняй значение числа.
✨ — запоминающийся итог без категоричных предсказаний.

Проверка качества:
- Не повторяй одну мысль в нескольких разделах и не делай каждый раздел универсальным.
- Не превращай каждое событие в угрозу; объясняй спокойно и предметно.
- Проверь русский язык, согласование и отсутствие противоречий.
- Не утверждай лунную фазу или аспект, если этого нет во входных данных.

Объём: 230–280 слов. Только литературный русский, обращение на «вы».
Не используй англицизмы, транслитерацию, слова «карма», «вселенная», «потоки».
"""
    else:
        prompt = f"""
Ты — автор оригинального прогноза на период {date_description} с живой, образной подачей популярного астрологического видео-прогноза. Не имитируй конкретного автора и не копируй чужие формулировки.
Дата рождения: {date_str}
Знак: {zodiac_name} (стихия: {zodiac_element})
Число жизненного пути: {life_number if life_number else "не определено"}

{context}

Используй только рассчитанные события и таблицу знака Луны на каждый день из списка выше. Не придумывай переходы Луны, транзиты, аспекты, даты или конкретные события в жизни человека. Если подходящих событий мало, оставь астрологическую часть нейтральной — не заполняй пробелы выдумками.
Каждое конкретное астрологическое событие связывай с датой из расчётного списка. Не переноси аспект или переход на другой день и не описывай событие вне указанного периода. Положение Луны в таблице относится к 12:00 по указанному часовому поясу; если в этот день есть рассчитанный переход, учитывай его точное время и называй оба знака только в соответствии с этим событием.
Не превращай соседство двух планет в описание их взаимодействия: фразы о том, что они «создают общий фон», «усиливают друг друга» или конфликтуют, допустимы только при наличии рассчитанного аспекта.
Разделяй положение планеты и аспект: положение само по себе не означает напряжение или гармонию. Не называй аспект, если точная пара планет и дата не указаны во входных данных.
Не обещай конкретных результатов. Излагай возможные тенденции и варианты действий, не предсказывай неизбежное.

Подача — профессиональный авторский разбор месяца: тёплый, уверенный, выразительный и разговорный, как качественная консультация опытного астролога. Не имитируй Анжелу Перл или другого конкретного автора и не копируй узнаваемые выражения.
Начни с конкретной главной темы месяца и объясни, как читателю использовать её на практике. Избегай универсальных фраз вроде «Луна ведёт вас по пути открытий», «внутренний мир раскрывает новые грани» и «каждый шаг открывает возможности».
Календарная точность важнее красивого перечисления: называй переход только с датой и временем из рассчитанного списка. Не склеивай события разных дат в одно предложение. Не пиши «в этот день», если в предложении названы разные даты. Перед ответом проверь, что все даты идут в хронологическом порядке и каждый знак после перехода совпадает с расчётом. Если последовательность событий не помещается или недостаточно данных, лучше упомяни 3–5 наиболее значимых подтверждённых дат и дай содержательную интерпретацию, чем перечисляй переходы с ошибками.
Каждый раздел должен раскрывать отдельный аспект месяца и добавлять новую мысль.
Число жизненного пути пользователя: ${life_number if life_number else "не определено"}. Не называй число месяца числом жизненного пути и не используй фразы «жизненная дорога отмечена числом» для числа месяца. Значение числа жизненного пути нельзя менять; в разделе 🎯 обсуждай только число месяца ${number_value}.

Формат — только эти эмодзи-разделители:
🌟 — главная тема месяца и её возможное значение в повседневной жизни.
📅 — первая треть месяца: только события или акценты, подтверждённые расчётными данными.
📅 — вторая треть месяца: отдельный акцент, не повторяющий первую треть.
📅 — последняя треть месяца: на что обратить внимание и как завершить период.
💼 — работа и деньги: возможная ситуация и практический шаг.
💬 — отношения и общение: отдельная тема и полезный способ действовать.
⚡ — один подтверждённый расчётными данными риск; если такого нет, нейтральный совет без выдуманной астрологической причины.
💡 — одна практическая стратегия на месяц.
🎯 — укажи строго «Число месяца {number_value}»: краткая символическая нумерологическая интерпретация, без выдачи её за научный факт. Не называй это числом жизненного пути или «жизненной дорогой» и не меняй значение числа.
✨ — запоминающийся итог без категоричных предсказаний.

Проверка качества:
- Не повторяй одинаковые советы и формулировки в разных разделах.
- Не превращай все астрологические факторы в угрозы.
- Не добавляй лунную фазу, аспект или транзит, если этого нет во входных данных.
- Проверь грамотность, согласование и логическую непротиворечивость текста.

Объём: 250–300 слов. Только литературный русский, обращение на «вы».
Не используй англицизмы, транслитерацию, слова «карма», «вселенная», «потоки».
"""

    response = await ask_groq(prompt, "horoscope")
    if "произошла ошибка при обработке запроса" in response.lower():
        logger.error("Forecast generation failed before QA: period=%s", h_type)
        await safe_reply(
            m,
            "⚠️ Не удалось получить прогноз от сервиса генерации. "
            "Проверьте состояние сервиса и попробуйте ещё раз позже.",
            reply_markup=main_menu(user_id),
        )
        return

    response = ensure_period_number_heading(response, number_label, number_value)

    # Контроль фактических утверждений запускается для всех периодов.
    qa = validate_forecast(response, plan, h_type)
    if not qa["pass"]:
        logger.warning("FORECAST QA FAIL: period=%s issues=%s", h_type, qa["issues"])
        repair_prompt = f"""
Исправьте прогноз, устранив ВСЕ ошибки проверки ниже. Не переписывайте текст целиком без необходимости.
Используйте только расчётные данные и не добавляйте новые астрологические факты.
Если упомянуто положение планеты в знаке, сверяйтесь с точной строкой расчёта. Не повторяйте ни одно утверждение, указанное в ошибках QA.
РАСЧЁТНЫЕ ДАННЫЕ:
{context}

ОШИБКИ QA:
{chr(10).join("- " + x for x in qa["issues"])}

ИСХОДНЫЙ ТЕКСТ:
{response}

Верните только исправленный текст в том же формате разделов.
"""
        try:
            repaired = await ask_groq(repair_prompt, "horoscope")
            if "произошла ошибка при обработке запроса" in repaired.lower():
                raise RuntimeError("Forecast repair request failed at the generation service")
            repaired = ensure_period_number_heading(repaired, number_label, number_value)
            repaired_qa = validate_forecast(repaired, plan, h_type)
            if repaired_qa["pass"]:
                response = repaired
                logger.info("FORECAST QA PASS after repair: period=%s", h_type)
            else:
                # Last deterministic safeguard: remove only sentences rejected by
                # explicit factual checks, then rerun the complete validator.
                cleaned, removed_positions = remove_unverified_position_sentences(repaired, plan)
                cleaned, removed_lunar = remove_unverified_lunar_position_sentences(
                    cleaned, plan, h_type
                )
                cleaned, removed_lunar_sequences = remove_unverified_lunar_sequence_sentences(
                    cleaned, plan, h_type
                )
                removed_claims = removed_positions + removed_lunar + removed_lunar_sequences
                cleaned_qa = validate_forecast(cleaned, plan, h_type) if removed_claims else repaired_qa
                if removed_claims and cleaned_qa["pass"]:
                    response = cleaned
                    logger.warning(
                        "FORECAST QA PASS after deterministic cleanup: period=%s removed_claims=%s",
                        h_type, removed_claims
                    )
                else:
                    final_qa = cleaned_qa if removed_claims else repaired_qa
                    logger.error(
                        "FORECAST QA FAIL after repair/cleanup: period=%s issues=%s removed_claims=%s",
                        h_type, final_qa["issues"], removed_claims
                    )
                    issue_text = " ".join(str(issue).lower() for issue in final_qa["issues"])
                    diagnostic_categories = []
                    if "дат" in issue_text or "период" in issue_text:
                        diagnostic_categories.append("даты/границы периода")
                    if "аспект" in issue_text or "пара планет" in issue_text:
                        diagnostic_categories.append("астрологические аспекты")
                    if "луны" in issue_text or "переход" in issue_text or "знак луны" in issue_text:
                        diagnostic_categories.append("положение и переходы Луны")
                    if "число" in issue_text or "нумеролог" in issue_text:
                        diagnostic_categories.append("нумерологические значения")
                    if not diagnostic_categories:
                        diagnostic_categories.append("логическая согласованность текста")
                    issue_details = "; ".join(
                        str(issue)[:180] for issue in final_qa["issues"][:2]
                    )
                    response = (
                        "⚠️ Не удалось надёжно проверить этот прогноз, поэтому я не буду отправлять "
                        "непроверенный текст.\n"
                        "Что не прошло проверку: " + ", ".join(diagnostic_categories) + ".\n"
                        "Подробности: " + issue_details + ". "
                        "Попробуйте сформировать прогноз ещё раз позже."
                    )
        except Exception:
            logger.exception("FORECAST repair failed; suppressing unverified response")
            response = (
                "⚠️ Не удалось проверить точность этого прогноза. "
                "Попробуйте сформировать его ещё раз позже."
            )
    else:
        logger.info("FORECAST QA PASS: period=%s", h_type)

    # Дата/период всегда добавляется программно, а не доверяется языковой модели.
    month_names = (
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря",
    )
    month_names_nominative = (
        "январь", "февраль", "март", "апрель", "май", "июнь",
        "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
    )
    if start == end:
        period_heading = f"📅 Прогноз на {period_display} — {start.day} {month_names[start.month - 1]} {start.year} года"
    elif h_type == "month" and start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]:
        period_heading = f"📅 Прогноз на {month_names_nominative[start.month - 1]} {start.year} года"
        period_heading += f" ({start.strftime('%d.%m.%Y')}–{end.strftime('%d.%m.%Y')})"
    else:
        period_heading = (
            f"📅 Прогноз на {period_display} — "
            f"{start.day} {month_names[start.month - 1]} – "
            f"{end.day} {month_names[end.month - 1]} {end.year} года"
        )
    response = response.strip()
    final_text = f"""
🔮 *Ваш гороскоп* 🔮
{period_heading}
*{zodiac_emoji} {zodiac_name} | Число пути: {life_number}*

{response}
"""
    await safe_reply(m, final_text, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(
        user_id,
        "horoscope_generated",
        {"date": date_str, "period": h_type, "forecast_qa": "passed_or_logged"},
        birth_date=date_str
    )
async def natal_chart_handler(m: Message, date_str: str, birth_time: str = None):
    user_id = m.from_user.id
    life_number = NumerologyFeatures.calculate_life_path_number(date_str)
    zodiac = get_zodiac_sign(date_str)
    zodiac_name = zodiac["name"] if zodiac else "не определён"
    zodiac_locative = zodiac["locative"] if zodiac else zodiac_name
    zodiac_emoji = zodiac["emoji"] if zodiac else "🔮"
    zodiac_element = zodiac["element"] if zodiac else "не определена"
    today = datetime.now().strftime("%d.%m.%Y")

    time_info = f"Время рождения: {birth_time}" if birth_time else "Время рождения: не указано (Асцендент и дома определить невозможно)"
    await m.answer("🌌 Составляю ваш натальный портрет...")

    prompt = f"""
Составь натальный портрет по имеющимся данным. Это НЕ расчёт полной натальной карты. Обращайся на «вы» (НИКОГДА не «он», «она», «его», «её»).

Данные:
- Дата рождения: {date_str}
- Знак зодиака: {zodiac_name} (Солнце в {zodiac_locative}, стихия: {zodiac_element})
- Число жизненного пути: {life_number}

ВАЖНО: ты НЕ имеешь доступа к эфемеридам и НЕ можешь рассчитать реальные положения планет.
Единственный точный факт — Солнце в {zodiac_locative} (определено по дате рождения).
НЕ ВЫДУМЫВАЙ конкретные знаки для Луны, Асцендента, Венеры, Марса и других планет.
Вместо этого описывай только те характеристики, которые можно связать с достоверным знаком Солнца, стихией и числом пути. Не создавай впечатление, что рассчитаны дома, аспекты или положения других планет.

Формат ответа — ТОЛЬКО эмодзи-разделители, БЕЗ текстовых заголовков, обращение на «вы»:

☀️ — Солнце в {zodiac_locative}: ваши ключевые черты, жизненная цель, способ самовыражения. 3–4 предложения.

🔥 — Стихия {zodiac_element}: как она формирует ваш темперамент, реакции, способ действия. 2–3 предложения.

💞 — Любовь и отношения: стиль привязанности, что цените в партнёре, как проявляете чувства — исходя из качеств знака {zodiac_name}. 2–3 предложения.

💼 — Реализация и карьера: стиль работы, принятие решений, отношение к ответственности и долгим задачам. Не перечисляй случайные профессии. 2–3 предложения.

🪐 — Жизненные уроки: главные задачи развития для знака {zodiac_name} с числом пути {life_number}, зоны роста. 2–3 предложения.

🔢 — Число жизненного пути {life_number}: его глубинный смысл и как оно дополняет или корректирует качества знака {zodiac_name}. 2–3 предложения.

⚡ — Сильные стороны и уязвимости: что даёт силу и где важно быть осторожнее. 2–3 предложения.

✨ — Итог: ваша суть в 1–2 предложениях.

Стиль: прямой, конкретный, без воды. Обращение ТОЛЬКО на «вы/ваш/вам».

ЗАПРЕЩЕНО:
- местоимения «он», «она», «его», «её» — ТОЛЬКО «вы»
- выдумывать положения планет по знакам (Луна в Овне, Венера в Скорпионе и т.п.)
- текстовые заголовки разделов
- англицизмы и транслитерации
- «вселенная», «карма», «потоки»

Объём: 250–350 слов.
"""

    # Это короткий натальный портрет по дате рождения, а не полная натальная карта.
    # Для него нет объекта chart: проверка полной карты выполняется отдельно
    # в generate_full_natal_chart через оркестратор и QA-агентов.
    response = await ask_groq(prompt, "natal")

    final_text = f"""
🌌 *Ваш натальный портрет* 🌌
*{zodiac_emoji} {zodiac_name} | Число пути: {life_number}*
{"*Время рождения: " + birth_time + "*" if birth_time else ""}

{response}

📅 *Дата составления:* {today}

💎 *Хотите полную натальную карту?*

Натальный портрет выше — это анализ по дате рождения.

Если время рождения известно, полная карта дополнительно рассчитает:
⬆️ Асцендент
🏠 дома

Если время рождения неизвестно — это не проблема: карта всё равно строится по дате и месту рождения, просто без Асцендента и домов.

В обоих вариантах рассчитываются:
🌙 Луна
☿ Меркурий
♀ Венера
♂ Марс
♃ Юпитер и ♄ Сатурн
⚡ основные аспекты между планетами

После расчёта эти данные можно отдельно разобрать по отношениям, карьере, деньгам и ключевым жизненным темам.
"""
    paywall = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 Получить полную карту", callback_data="natal_full_buy")]
        ]
    )
    await safe_reply(m, final_text, reply_markup=paywall)
    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_chart_generated",
        {"date": date_str, "full_natal_offer_shown": True},
        birth_date=date_str
    )

async def generate_full_natal_chart(message: Message, user_id: int, paid: bool = False, test_mode: bool = False, data_override: Optional[dict] = None):
    """Формирует платный полный натальный отчёт только после успешной оплаты."""
    if not paid and not test_mode:
        await message.answer("Для доступа к полной карте сначала требуется оплата.", reply_markup=main_menu(user_id))
        return

    history = storage.personalization["user_history"].get(str(user_id), {})
    data = data_override
    if data is None:
        data = next(
            (a.get("data", {}) for a in reversed(history.get("actions", [])) if a.get("action") == "natal_full_data_collected"),
            None
        )
    if not data:
        await message.answer("Не хватает данных рождения. Запустите оформление полной карты ещё раз.", reply_markup=main_menu(user_id))
        return

    await message.answer("🌌 Рассчитываю полную натальную карту...")

    try:
        chart = await calculate_verified_natal(
            date_str=data["date"],
            birth_time=data.get("birth_time"),
            latitude=float(data["latitude"]),
            longitude=float(data["longitude"]),
            timezone=data["timezone"],
            place=data.get("place", ""),
            calculate_exact=calculate_natal_chart,
            calculate_unknown=calculate_natal_chart_without_time,
        )
    except Exception as exc:
        logger.exception("[NATAL] FINAL FAILURE: %s", exc)
        await message.answer(
            "Не удалось получить проверенный астрономический расчёт. "
            "Данные сохранены, но непроверенную карту я не отправляю.",
            reply_markup=main_menu(user_id),
        )
        return

    planets_lines = []
    for name, p in chart["planets"].items():
        retro = " ℞" if p["retrograde"] else ""
        house = f", дом {p['house']}" if p.get("house") else ""
        uncertainty = (
            f" — возможны знаки: {', '.join(p.get('possible_signs', []))}"
            if p.get("time_uncertainty") else ""
        )
        planets_lines.append(f"• {name}: {p['formatted']}{house}{retro}{uncertainty}")

    houses_lines = [f"• {h['house']}-й дом: {h['formatted']}" for h in chart["houses"]]
    if not houses_lines:
        houses_lines = ["• Дома не рассчитываются без точного времени рождения."]
    aspects_lines = [
        f"• {a['first']} — {a['aspect']} — {a['second']} (орб {a['orb']}°)"
        for a in chart["aspects"]
    ]
    if not aspects_lines:
        aspects_lines = ["• Значимых аспектов по заданным орбам не найдено."]

    chart_json = json.dumps(chart, ensure_ascii=False, indent=2)

    time_known = bool(data.get("birth_time"))
    prompt = f"""
Ты — редактор премиального персонального натального отчёта.

Ниже переданы ТОЛЬКО рассчитанные данные натальной карты. Нельзя менять, додумывать
или заменять эти положения. Не придумывай отсутствующие аспекты, дома, планеты,
градусы или события.

Данные рождения:
{data["date"]} {data.get("birth_time") or "время неизвестно"}, {data["place"]}, часовой пояс {data["timezone"]}.

РАССЧИТАННАЯ КАРТА:
{chart_json}

Сделай глубокую персональную интерпретацию на русском языке, обращаясь только на «вы».

РЕЖИМ КАРТЫ:
{"Точное время известно. Можно интерпретировать Асцендент, MC, дома и положения планет по домам." if time_known else "Время рождения неизвестно. НЕ интерпретируй Асцендент, MC, дома или положения планет по домам. Не выдавай положение Луны как абсолютно точное, если в данных указана неопределённость."}

СТРУКТУРА:
1. Ключевой портрет — Солнце, Луна и, только если рассчитан, Асцендент.
2. Личное мышление и общение — Меркурий.
3. Любовь и отношения — Венера, Марс и Луна; 7-й дом использовать только если он рассчитан.
4. Работа, деньги и реализация — 2-й, 6-й и 10-й дома только если они рассчитаны; иначе анализируй планеты и аспекты без домов.
5. Сильные стороны — 5 конкретных качеств, каждое привяжи к данным карты.
6. Зоны напряжения — 4 конкретных наблюдения без запугивания и категоричных прогнозов.
7. Ключевые аспекты — объясни наиболее значимые аспекты из переданного списка.
8. Выделенные жизненные темы — дома использовать только при наличии.
9. Главный внутренний конфликт или противоречие карты.
10. Итог — цельная картина и 5 практических рекомендаций.

Правила:
- Не называй профессии «по судьбе».
- Не обещай события и не утверждай неизбежность будущего.
- Не используй слова «карма», «вселенная», «потоки».
- Не используй англицизмы и транслитерацию.
- Не упоминай, что расчёт выполняла программа.
- Не повторяй одну и ту же характеристику в разных разделах.
- Если аспектов немного, честно работай с теми, что есть.
- Не придумывай отсутствующие данные.
- Объём 1100–1500 слов.
"""

    try:
        response = await generate_verified_report(
            prompt=prompt,
            chart=chart,
            birth_time_known=time_known,
            ask_groq=ask_groq,
            max_repairs=2,
        )
    except Exception as exc:
        logger.exception("[NATAL_REPORT] FINAL QA FAILURE: %s", exc)
        await message.answer(
            "Не удалось получить отчёт, прошедший контроль качества. "
            "Непроверенный текст пользователю не отправляю.",
            reply_markup=main_menu(user_id),
        )
        return

    storage.stats["full_natal_reports"] = storage.stats.get("full_natal_reports", 0) + 1
    await PersonalizationEngine.update_user_profile(
        user_id,
        "natal_full_generated",
        {"date": data["date"], "test_mode": test_mode, "price_rub": 499},
        birth_date=data["date"],
    )

    birth_display = data.get("birth_time") or "время неизвестно"
    angle_lines = ""
    if chart.get("angles"):
        if chart["angles"].get("ascendant"):
            angle_lines += "\n\n*Асцендент:* " + chart["angles"]["ascendant"]["formatted"]
        if chart["angles"].get("mc"):
            angle_lines += "\n*MC:* " + chart["angles"]["mc"]["formatted"]

    header = (
        "🌌 *ПОЛНАЯ НАТАЛЬНАЯ КАРТА*\n\n"
        f"📅 {data['date']}  🕐 {birth_display}\n"
        f"📍 {data['place']}\n"
        f"🌍 {data['timezone']}\n\n"
        "*Положения планет:*\n" + "\n".join(planets_lines) +
        angle_lines +
        "\n\n*Дома:*\n" + "\n".join(houses_lines) +
        "\n\n*Основные аспекты:*\n" + "\n".join(aspects_lines) +
        "\n\n━━━━━━━━━━━━━━━━━━━━\n\n" +
        response
    )

    chunks = []
    remaining = header
    while len(remaining) > 3900:
        cut = remaining.rfind("\n\n", 0, 3900)
        if cut < 1500:
            cut = 3900
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)

    for chunk in chunks:
        await safe_reply(message, chunk, reply_markup=None)

    await message.answer(
        "📌 *Полная карта готова.*",
        parse_mode="Markdown",
        reply_markup=main_menu(user_id)
    )


async def daily_card_handler(m: Message, date_str: str):
    user_id = m.from_user.id
    life_number = NumerologyFeatures.calculate_life_path_number(date_str)
    zodiac = get_zodiac_sign(date_str)
    zodiac_name = zodiac["name"] if zodiac else "не определён"
    zodiac_emoji = zodiac["emoji"] if zodiac else "🔮"
    zodiac_element = zodiac["element"] if zodiac else "не определена"
    today = datetime.now().strftime("%d.%m.%Y")

    await m.answer("✨ Составляю карту дня...")

    storage.stats["daily_cards"] = storage.stats.get("daily_cards", 0) + 1
    await storage.save_all()

    day_number = NumerologyFeatures.calculate_calendar_day_number(today)

    prompt = f"""
Составь карту дня на СЕГОДНЯ ({today}). Обращайся на «вы».

Данные человека:
- Дата рождения: {date_str}
- Солнце: {zodiac_name} (стихия: {zodiac_element})
- Число жизненного пути: {life_number}

Карта дня — это ежедневный расклад: общая энергетика дня и как она влияет
на человека с учётом его знака зодиака и числа пути.

ВАЖНО: ты НЕ имеешь доступа к эфемеридам. НЕ ВЫДУМЫВАЙ конкретные положения планет
(«Луна в Овне», «Марс в квадрате к Солнцу» и т.п.). Описывай энергию дня
через нумерологию даты и общие характеристики знака {zodiac_name}.

Формат ответа — ТОЛЬКО эмодзи-разделители, БЕЗ текстовых заголовков, обращение на «вы»:

🌅 — Энергия дня: общий настрой, ритм, темп сегодняшнего дня для {zodiac_name}. 2 предложения.

⚡ — На чём сосредоточиться: главная задача или возможность сегодня. 2 предложения.

💼 — Работа и дела: что делать, чего избегать. 2 предложения.

💬 — Общение и отношения: как строить взаимодействие сегодня. 1–2 предложения.

🎯 — Число дня: {day_number}. Объясни его практическое применение сегодня.

✨ — Аффирмация дня: одно предложение от первого лица («я»), не более 15 слов.

Объём: 120–170 слов.

ЗАПРЕЩЕНО:
- «он», «она», «его», «её» — ТОЛЬКО «вы»
- выдумывать положения планет по знакам
- текстовые заголовки разделов
- англицизмы и транслитерации
- «вселенная», «карма», «потоки»
- общие фразы и абстрактная философия
"""

    response = await ask_groq(prompt, "horoscope")

    final_text = f"""
✨ *Карта дня* ✨
*{zodiac_emoji} {zodiac_name} | Число пути: {life_number}*
*{today}*

{response}
"""
    await safe_reply(m, final_text, reply_markup=main_menu(user_id))
    await PersonalizationEngine.update_user_profile(user_id, "daily_card_generated", {"date": date_str}, birth_date=date_str)

# =====================
# FASTAPI ROUTES
# =====================

def verify_admin(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Проверка администратора"""
    if credentials.credentials != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return True

@app.post(WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks
):
    """Эндпоинт для получения обновлений от Telegram"""
    logger.info(">>> WEBHOOK HIT from %s", request.client.host if request.client else "unknown")

    # Проверка secret_token для безопасности
    if WEBHOOK_SECRET and WEBHOOK_SECRET != "your-secret-token":
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if secret != WEBHOOK_SECRET:
            logger.warning("Webhook secret mismatch!")
            raise HTTPException(status_code=403, detail="Forbidden")

    update_data = await request.json()
    logger.info(">>> WEBHOOK update_id=%s", update_data.get("update_id", "?"))
    background_tasks.add_task(process_telegram_update, update_data)

    return {"status": "ok"}

async def process_telegram_update(update_data: dict):
    """Обработка обновления Telegram"""
    try:
        update = Update(**update_data)
        await dp.feed_update(bot, update)
    except Exception as e:
        logger.exception("Error processing update: %s", e)

@app.api_route("/", methods=["GET", "HEAD"])
async def home():
    return {"status": "running", "service": "Numerology Bot API"}

@app.api_route("/ping", methods=["GET", "HEAD"])
async def ping():
    return {"status": "pong", "timestamp": datetime.now().isoformat()}

@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "users": len(storage.users),
        "bot": await bot.get_me() if BOT_TOKEN else "not_configured"
    }

@app.get("/debug/webhook")
async def debug_webhook():
    """Диагностика: проверить статус вебхука в Telegram"""
    try:
        info = await bot.get_webhook_info()
        return {
            "url": info.url,
            "has_custom_certificate": info.has_custom_certificate,
            "pending_update_count": info.pending_update_count,
            "last_error_date": str(info.last_error_date) if info.last_error_date else None,
            "last_error_message": info.last_error_message,
            "max_connections": info.max_connections,
            "allowed_updates": info.allowed_updates,
        }
    except Exception as e:
        return {"error": str(e)}

@app.get(ADMIN_PATH, response_class=HTMLResponse)
@limiter.limit("10/minute")
async def admin_panel(request: Request, _: bool = Depends(verify_admin)):
    """Веб-админка"""
    active_users, inactive_users = calculate_active_users()
    total_analyses = (
        storage.stats.get("calculations", 0) +
        storage.stats.get("compatibility_checks", 0) +
        storage.stats.get("forecasts", 0) +
        storage.stats.get("horoscopes", 0)
    )

    return f"""
    <html>
    <head>
        <title>Админ-панель астро-нумеробота (FastAPI)</title>
        <style>
            body {{ font-family: Arial, sans-serif; margin: 40px; background: #f5f5f5; }}
            .container {{ max-width: 1200px; margin: 0 auto; }}
            .header {{ background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 20px; border-radius: 10px; margin-bottom: 20px; }}
            .stats {{ background: white; padding: 20px; border-radius: 10px; margin-bottom: 20px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }}
            h1 {{ margin: 0; }}
            h2 {{ color: #333; border-bottom: 2px solid #667eea; padding-bottom: 10px; }}
            .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 20px; }}
            .card {{ background: white; padding: 20px; border-radius: 10px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }}
            .btn {{ display: inline-block; padding: 10px 20px; background: #4CAF50; color: white; text-decoration: none; border-radius: 5px; margin: 5px; transition: background 0.3s; }}
            .btn:hover {{ background: #45a049; }}
            .api-btn {{ background: #667eea; }}
            .api-btn:hover {{ background: #5a67d8; }}
            .file-link {{ color: #667eea; text-decoration: none; }}
            .file-link:hover {{ text-decoration: underline; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>🤖 Админ-панель астро-нумеробота (FastAPI)</h1>
                <p>Версия 2.0 | {datetime.now().strftime("%d.%m.%Y %H:%M")}</p>
            </div>

            <div class="stats">
                <h2>📊 Основная статистика:</h2>
                <div class="grid">
                    <div class="card">
                        <h3>👥 Пользователи</h3>
                        <p><strong>Всего:</strong> {storage.stats.get('total_users', 0)}</p>
                        <p><strong>Активных:</strong> {active_users}</p>
                        <p><strong>Неактивных:</strong> {inactive_users}</p>
                    </div>
                    <div class="card">
                        <h3>📈 Анализы</h3>
                        <p><strong>Всего анализов:</strong> {total_analyses}</p>
                        <p><strong>Портретов:</strong> {storage.stats.get('calculations', 0)}</p>
                        <p><strong>Совместимостей:</strong> {storage.stats.get('compatibility_checks', 0)}</p>
                        <p><strong>Прогнозов:</strong> {storage.stats.get('forecasts', 0)}</p>
                        <p><strong>Гороскопов:</strong> {storage.stats.get('horoscopes', 0)}</p>
                    </div>
                    <div class="card">
                        <h3>📅 Сегодня</h3>
                        <p><strong>Новых пользователей:</strong> {storage.stats.get('daily_stats', {}).get('new_users', 0)}</p>
                        <p><strong>Анализов вполнено:</strong> {storage.stats.get('daily_stats', {}).get('calculations', 0)}</p>
                        <p><strong>Дата:</strong> {datetime.now().strftime("%d.%m.%Y")}</p>
                    </div>
                </div>
            </div>

            <div class="stats">
                <h2>🔧 Действия:</h2>
                <a href="/" class="btn">🏠 Главная</a>
                <a href="/ping" class="btn">🔄 Ping</a>
                <a href="/health" class="btn">❤️ Health Check</a>
                <a href="/api/stats" class="btn api-btn">📈 API Статистика</a>
                <a href="/admin/full_report" class="btn api-btn">📋 Полный отчет</a>
                <a href="/api/docs" class="btn api-btn" target="_blank">📚 API Документация</a>
            </div>

            <div class="stats">
                <h2>📁 Файлы данных:</h2>
                <p><a href="/api/admin/users" class="file-link" target="_blank">users.json</a> ({len(storage.users)} пользователей)</p>
                <p><a href="/api/admin/stats" class="file-link" target="_blank">stats.json</a></p>
                <p><a href="/api/admin/personalization" class="file-link" target="_blank">personalization.json</a></p>
            </div>

            <div class="stats">
                <h2>🔗 Ссылки:</h2>
                <p><strong>Webhook URL:</strong> {BASE_URL}{WEBHOOK_PATH}</p>
                <p><strong>Админ ID:</strong> {ADMIN_IDS[0] if ADMIN_IDS else 'Не задан'}</p>
            </div>
        </div>
    </body>
    </html>
    """

@app.get("/admin/full_report")
@limiter.limit("10/minute")
async def admin_full_report(request: Request, _: bool = Depends(verify_admin)):
    """Полный отчет по пользователям"""
    report = []
    now = datetime.now()

    report.append("📊 ПОЛНЫЙ ОТЧЕТ ПО ПОЛЬЗОВАТЕЛЯМ")
    report.append(f"Дата генерации: {now.strftime('%d.%m.%Y %H:%M:%S')}")
    report.append(f"Всего пользователей: {len(storage.users)}")
    report.append("=" * 50)

    active_count = 0
    inactive_count = 0

    for uid, user_data in sorted(storage.users.items(), key=lambda x: x[1].get("joined", "")):
        username = user_data.get("username", "без username")
        first_name = user_data.get("first_name", "")
        last_name = user_data.get("last_name", "")
        name = f"{first_name} {last_name}".strip() or f"User{uid[-6:]}"
        joined = user_data.get("joined", "неизвестно")
        last_active = user_data.get("last_active", "никогда")
        total_requests = user_data.get("total_requests", 0)

        status = "НЕТ ДАННЫХ"
        try:
            if last_active != "никогда":
                last_active_dt = datetime.strptime(last_active, "%Y-%m-%d %H:%M:%S")
                days_inactive = (now - last_active_dt).days
                if days_inactive <= 7:
                    status = "АКТИВЕН"
                    active_count += 1
                elif days_inactive <= 30:
                    status = "ДАВНО"
                    active_count += 1
                else:
                    status = f"НЕАКТИВЕН ({days_inactive} дней)"
                    inactive_count += 1
            else:
                status = "НЕТ АКТИВНОСТИ"
        except:
            status = "ОШИБКА ДАННЫХ"

        user_line = f"👤 ID: {uid} | {name} | @{username}"
        user_line += f"\n   📅 Регистрация: {joined}"
        user_line += f"\n   ⏱️ Последняя активность: {last_active}"
        user_line += f"\n   📊 Запросов: {total_requests} | Статус: {status}"
        user_line += f"\n   {'─'*40}"

        report.append(user_line)

    report.append("=" * 50)
    report.append(f"ИТОГО: Активных: {active_count} | Неактивных: {inactive_count}")

    return HTMLResponse(content="<pre>" + "\n".join(report) + "</pre>")

# =====================
# API ENDPOINTS
# =====================

@app.get("/api/stats")
@limiter.limit("30/minute")
async def get_stats_api(request: Request):
    """API для получения статистики"""
    active_users, inactive_users = calculate_active_users()
    storage.stats["active_users"] = active_users
    storage.stats["inactive_users"] = inactive_users
    await storage.save_all()

    return storage.stats

@app.get("/api/admin/users")
@limiter.limit("10/minute")
async def get_users_api(request: Request, _: bool = Depends(verify_admin)):
    """API для получения пользователей"""
    return storage.users

@app.get("/api/admin/stats")
@limiter.limit("10/minute")
async def get_stats_raw_api(request: Request, _: bool = Depends(verify_admin)):
    """API для получения сырой статистики"""
    return storage.stats

@app.get("/api/admin/personalization")
@limiter.limit("10/minute")
async def get_personalization_api(request: Request, _: bool = Depends(verify_admin)):
    """API для получения данных персонализации"""
    return storage.personalization

# =====================
# MAIN ENTRY POINT
# =====================

if __name__ == "__main__":
    import uvicorn

    if not BOT_TOKEN:
        logger.error("ERROR: BOT_TOKEN is not set!")
        exit(1)
    if not GROQ_API_KEY:
        logger.error("ERROR: GROQ_API_KEY is not set!")
        exit(1)
    if not BASE_URL:
        logger.warning("WARNING: BASE_URL is not set! Webhook may not work properly.")

    logger.info("✨ Астро-нумерологический бот запущен!")
    logger.info(f"🌐 API Documentation: {BASE_URL}/api/docs")
    logger.info(f"🔧 Admin panel: {BASE_URL}{ADMIN_PATH}")
    logger.info(f"👑 Admin ID: {ADMIN_IDS[0] if ADMIN_IDS else 'Не задан'}")
    logger.info(f"🚀 Server running on port: {PORT}")
    logger.info("="*50)
    logger.info("🎯 Уникальные фичи включены:")
    logger.info("• Комбинированный профиль (астрология + нумерология)")
    logger.info("• Глубокий нумерологический портрет с AI")
    logger.info("• Персональные гороскопы по знаку зодиака")
    logger.info("• Совместимость по знакам и числам")
    logger.info("• Натальный портрет по дате рождения")
    logger.info("• Карта дня (ежедневные транзиты)")
    logger.info("• Система персонализации")
    logger.info("="*50)

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=PORT,
        reload=False,
    )
