#!/usr/bin/env python3
"""
Главный файл бота - регистрация хендлеров и запуск

Улучшения:
- Graceful shutdown
- Обработка сигналов
- Проверка на дублирование запуска
- Улучшенное логирование
- Перезапуск при ошибках
- Health check для мониторинга
"""
from runtime_config import DATA_DIR, DB_PATH
import asyncio
import logging
import sys
import signal
import os
from datetime import datetime
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from callback_navigation import CurrentCallbackNavigation
from telegram_rate_limit import TelegramRateLimit
from form_navigation import UserFormNavigation
from admin_form_navigation import AdminFormNavigation
from aiogram.types import BotCommand, BotCommandScopeDefault, BotCommandScopeChat


from database import init_db, get_setting, get_all_settings
from encryption import decrypt
from handlers import users, profile, payments, admin
from keyboards import get_main_keyboard

# ============================================================
# НАСТРОЙКА ЛОГИРОВАНИЯ
# ============================================================

LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Настройка логирования в файл и консоль
DATA_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    datefmt=LOG_DATE_FORMAT,
    handlers=[
        logging.FileHandler(str(DATA_DIR / "bot.log"), encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)

# Отключаем шумные логи от сторонних библиотек
logging.getLogger('aiogram').setLevel(logging.WARNING)
logging.getLogger('aiohttp').setLevel(logging.WARNING)
logging.getLogger('urllib3').setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# ============================================================
# КОНФИГУРАЦИЯ
# ============================================================

class Config:
    """Конфигурация приложения"""
    LOCK_FILE = str(DATA_DIR / "bot.lock")
    PID_FILE = str(DATA_DIR / "bot.pid")
    
    @classmethod
    def check_single_instance(cls):
        """Проверяет, что бот запущен только в одном экземпляре"""
        if os.path.exists(cls.PID_FILE):
            try:
                with open(cls.PID_FILE, 'r') as f:
                    old_pid = int(f.read().strip())
                # Проверяем, жив ли процесс
                try:
                    os.kill(old_pid, 0)
                    logger.error(f"❌ Бот уже запущен (PID: {old_pid})")
                    return False
                except OSError:
                    # Процесс мертв, можно удалить PID файл
                    os.remove(cls.PID_FILE)
            except (ValueError, IOError):
                os.remove(cls.PID_FILE)
        
        # Записываем текущий PID
        with open(cls.PID_FILE, 'w') as f:
            f.write(str(os.getpid()))
        return True
    
    @classmethod
    def cleanup(cls):
        """Очистка временных файлов"""
        if os.path.exists(cls.PID_FILE):
            os.remove(cls.PID_FILE)

# ============================================================
# ИНИЦИАЛИЗАЦИЯ
# ============================================================

# Проверка на дублирование запуска
if not Config.check_single_instance():
    sys.exit(1)

# Инициализация БД
try:
    init_db()
    logger.info("✅ База данных инициализирована")
except Exception as e:
    logger.error(f"❌ Ошибка инициализации БД: {e}")
    sys.exit(1)

# Получение и расшифровка настроек
def get_decrypted_setting(key: str) -> str:
    """Получает и расшифровывает настройку"""
    value = get_setting(key)
    if not value:
        return None
    
    try:
        decrypted = decrypt(value)
        logger.info(f"✅ {key} расшифрован")
        return decrypted
    except Exception as e:
        logger.warning(f"ℹ️ {key} не зашифрован или ошибка: {e}")
        return value

BOT_TOKEN = get_decrypted_setting("bot_token")
ADMIN_ID = int(get_setting("admin_id") or 0)

if ADMIN_ID <= 0:
    logger.error("Configure a positive Telegram administrator ID before starting the bot")
    sys.exit(1)

if not BOT_TOKEN:
    logger.error("❌ BOT_TOKEN не найден в БД! Бот не запустится.")
    sys.exit(1)

# Provider configuration is validated through the common payment boundary.
try:
    from payment_provider import yookassa_configured
    if yookassa_configured(str(DB_PATH)):
        logger.info("✅ Платёжный провайдер настроен")
    else:
        logger.warning("⚠️ Платёжный провайдер не настроен")
except Exception as exc:
    logger.error("Payment provider configuration is invalid: %s", type(exc).__name__)
    Config.cleanup()
    sys.exit(1)

# ============================================================
# СОЗДАНИЕ БОТА И ДИСПЕТЧЕРА
# ============================================================

from bot_icons import attach_icon_skin
bot = attach_icon_skin(Bot(token=BOT_TOKEN))
storage = MemoryStorage()
dp = Dispatcher(storage=storage, events_isolation=SimpleEventIsolation())
dp.message.outer_middleware(TelegramRateLimit(burst=8, per_second=1))
dp.callback_query.outer_middleware(TelegramRateLimit(burst=12, per_second=2))
dp.message.outer_middleware(UserFormNavigation())
dp.callback_query.outer_middleware(CurrentCallbackNavigation())
dp.callback_query.outer_middleware(UserFormNavigation())
dp.message.outer_middleware(AdminFormNavigation(admin.ADMIN_ID))
dp.callback_query.outer_middleware(AdminFormNavigation(admin.ADMIN_ID))
from admin_broadcast_flow import BroadcastNavigation
dp.message.outer_middleware(BroadcastNavigation(admin.ADMIN_ID))
dp.callback_query.outer_middleware(BroadcastNavigation(admin.ADMIN_ID))

# ============================================================
# КОМАНДЫ БОТА
# ============================================================

async def set_commands():
    """Устанавливает команды для меню бота"""
    commands = [
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="menu", description="Показать меню"),
        BotCommand(command="profile", description="Мой профиль"),
        BotCommand(command="buy", description="Купить ключ"),
        BotCommand(command="install", description="Установить VPN"),
        BotCommand(command="faq", description="Вопросы"),
        BotCommand(command="referral", description="Пригласить друга"),
        BotCommand(command="help", description="Помощь"),
    ]
    
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())
    if ADMIN_ID:
        admin_commands = [*commands, BotCommand(command="admin", description="Админ-панель")]
        await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    logger.info("✅ Команды бота установлены")

# ============================================================
# ОБРАБОТЧИКИ
# ============================================================

def register_handlers():
    """Регистрирует все хендлеры"""
    dp.include_router(users.router)
    dp.include_router(profile.router)
    dp.include_router(payments.router)
    dp.include_router(admin.router)
    logger.info("✅ Все хендлеры зарегистрированы")

# ============================================================
# ОБРАБОТКА СИГНАЛОВ (GRACEFUL SHUTDOWN)
# ============================================================

shutdown_event = asyncio.Event()

def signal_handler(sig, frame):
    """Обработчик сигналов для корректного завершения"""
    logger.info(f"📡 Получен сигнал {sig}, завершаем работу...")
    shutdown_event.set()

# Регистрируем обработчики сигналов
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

async def on_startup(release_restart_requested=False):
    """Действия при запуске бота"""
    logger.info("=" * 50)
    logger.info("🚀 VPN Bot starting...")
    logger.info(f"📋 Admin ID: {ADMIN_ID}")
    logger.info(f"🕐 Started at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 50)
    
    # Устанавливаем команды
    try:
        await set_commands()
    except Exception as exc:
        logger.warning("Telegram command registration failed: %s",type(exc).__name__)
    
    # Resolve the username from this actual Telegram bot, never from a
    # hardcoded production/test URL or an administrator's arbitrary input.
    try:
        from marketing_campaigns import remember_bot
        me=await bot.get_me()
        await asyncio.to_thread(remember_bot,DB_PATH,me.username,me.id,BOT_TOKEN)
    except Exception as exc:
        logger.warning("Marketing links unavailable: %s",type(exc).__name__)

    # Routine lifecycle notices are redundant during a locally requested release.
    from release_screen import planned_restart
    if release_restart_requested or planned_restart(bot.id,ADMIN_ID):
        logger.info("Routine startup notice suppressed for pending release request")
        return
    # Отправляем уведомление админу о запуске
    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=f"🤖 <b>VPN4US запущен</b>\n\n"
                 f"🕐 {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}\n"
                 f"📊 Статус: ✅ Работает",
            parse_mode="HTML"
        )
        logger.info("📨 Уведомление о запуске отправлено админу")
    except Exception as e:
        logger.error(f"❌ Не удалось отправить уведомление админу: {e}")

async def on_shutdown():
    """Действия при завершении работы бота"""
    logger.info("🛑 VPN Bot shutting down...")
    
    from release_screen import planned_restart
    if planned_restart(bot.id,ADMIN_ID):
        logger.info("Routine shutdown notice suppressed for pending release request")
        return
    # Отправляем уведомление админу о остановке
    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=f"🛑 <b>VPN4US остановлен</b>\n\n"
                 f"🕐 {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}",
            parse_mode="HTML"
        )
    except Exception:
        pass
    
    # Dispatcher closes the network session after all shutdown observers finish.

# ============================================================
# ЗАПУСК С ПЕРЕЗАПУСКАМИ
# ============================================================

async def run_bot_with_retry(max_retries=5, retry_delay=5):
    """Запускает бота с автоматическим перезапуском при ошибках"""
    retry_count = 0
    
    while retry_count < max_retries:
        try:
            # The worker is tied to this polling attempt; its queue survives restart.
            from screen_navigation import technical_notice_worker
            from broadcast_delivery import broadcast_worker
            from release_screen import worker as release_screen_worker, planned_restart
            # Snapshot before starting reconciliation: completion can clear the
            # handoff before aiogram invokes its startup observer.
            release_restart_requested=planned_restart(bot.id,ADMIN_ID)
            cleanup_task=asyncio.create_task(technical_notice_worker(bot))
            broadcast_task=asyncio.create_task(broadcast_worker(bot))
            release_task=asyncio.create_task(release_screen_worker(bot,ADMIN_ID))
            from device_limit_notices import worker as device_notice_worker
            device_notice_task=asyncio.create_task(device_notice_worker(DB_PATH,bot))
            try:
                await dp.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query", "inline_query"],
                    release_restart_requested=release_restart_requested,
                )
            finally:
                cleanup_task.cancel()
                broadcast_task.cancel()
                release_task.cancel()
                device_notice_task.cancel()
                await asyncio.gather(cleanup_task,broadcast_task,release_task,device_notice_task,return_exceptions=True)
            break  # Нормальное завершение
            
        except Exception as e:
            retry_count += 1
            logger.error(f"❌ Ошибка в polling (попытка {retry_count}/{max_retries}): {e}")
            
            if retry_count < max_retries:
                logger.info(f"⏳ Перезапуск через {retry_delay} секунд...")
                await asyncio.sleep(retry_delay)
            else:
                logger.error("❌ Превышено максимальное количество попыток перезапуска")
                raise

# ============================================================
# HEALTH CHECK (для мониторинга)
# ============================================================

async def health_check():
    """Периодическая проверка состояния бота (для мониторинга)"""
    import aiohttp
    
    # Создаем простой HTTP сервер для health check
    # Можно использовать отдельный порт для проверки
    try:
        # Проверяем, что бот может отправить сообщение
        me = await bot.get_me()
        logger.debug(f"✅ Health check: бот @{me.username} работает")
    except Exception as e:
        logger.error(f"❌ Health check провален: {e}")

# ============================================================
# MAIN
# ============================================================

def main():
    """Главная функция"""
    try:
        register_handlers()
        dp.startup.register(on_startup)
        dp.shutdown.register(on_shutdown)
        
        # Запускаем бота с перезапусками
        asyncio.run(run_bot_with_retry())
        
    except KeyboardInterrupt:
        logger.info("⏹️ Бот остановлен пользователем")
    except Exception as e:
        logger.error(f"❌ Критическая ошибка: {e}")
        sys.exit(1)
    finally:
        Config.cleanup()

if __name__ == "__main__":
    main()
