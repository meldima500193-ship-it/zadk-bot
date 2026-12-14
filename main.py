import os
import io
import asyncio
import hashlib
import logging
import zipfile

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, KeyboardButton, ReplyKeyboardMarkup

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("zadk-bot")

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("Змінна середовища BOT_TOKEN не задана")

# Посилання на прямий експорт документа у форматі ZIP
DOC_EXPORT_URL = (
    "https://docs.google.com/document/d/"
    "1zAjNgUKTNn0tuRuD-CswvxEC8Oe9RvYr/export?format=zip"
)

CHECK_INTERVAL = 300       # перевірка документа кожні 5 хвилин
SELF_PING_INTERVAL = 600   # власний пінг кожні 10 хвилин (щоб Render не присипляв сервіс)

# Необов'язкове сховище Upstash Redis (щоб підписники не губилися після перезапуску).
# Якщо змінні не задані, бот працює як раніше, лише з пам'яттю.
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL")
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

latest_image_bytes = None
last_image_hash = None
subscribers = set()

# Посилання на фонові задачі, щоб їх не прибрав збирач сміття
background_tasks = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


# Постійна клавіатура нижче чату
main_reply_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📋 Переглянути заміну"), KeyboardButton(text="ℹ️ Про бота")],
        [KeyboardButton(text="🔔 Увімкнути сповіщення"), KeyboardButton(text="🔕 Вимкнути сповіщення")],
    ],
    resize_keyboard=True,
)


# ----------------------------------------------------------------- сховище

async def redis(*args):
    """Виконує команду Upstash Redis через REST. Без налаштувань повертає None."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                UPSTASH_URL,
                json=[str(a) for a in args],
                headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            ) as resp:
                data = await resp.json()
                return data.get("result")
    except Exception as e:
        log.warning("Помилка Redis: %s", e)
        return None


async def load_state():
    global last_image_hash
    members = await redis("SMEMBERS", "subscribers")
    if members:
        subscribers.update(int(m) for m in members)
    last_image_hash = await redis("GET", "last_image_hash")
    log.info(
        "Стан завантажено: підписників %d, збережений хеш фото: %s",
        len(subscribers),
        "є" if last_image_hash else "немає",
    )


async def add_subscriber(user_id):
    subscribers.add(user_id)
    await redis("SADD", "subscribers", user_id)


async def remove_subscriber(user_id):
    subscribers.discard(user_id)
    await redis("SREM", "subscribers", user_id)


# ----------------------------------------------------------------- розсилка

async def broadcast_new_schedule(img_bytes):
    if not subscribers:
        return
    log.info("Розсилка нового розкладу для %d користувачів...", len(subscribers))

    for user_id in list(subscribers):
        for _attempt in range(2):
            try:
                await bot.send_photo(
                    chat_id=user_id,
                    photo=BufferedInputFile(img_bytes, filename="schedule.jpg"),
                    caption="🔔 Увага! З'явився новий розклад замін:",
                )
                break
            except TelegramRetryAfter as e:
                log.warning("Ліміт Telegram, чекаємо %s с", e.retry_after)
                await asyncio.sleep(e.retry_after)
            except TelegramForbiddenError:
                # користувач заблокував бота
                await remove_subscriber(user_id)
                break
            except TelegramBadRequest as e:
                log.warning("Не вдалося надіслати %s: %s", user_id, e)
                if "chat not found" in str(e).lower():
                    await remove_subscriber(user_id)
                break
            except Exception as e:
                # тимчасова помилка: підписника НЕ видаляємо
                log.warning("Тимчасова помилка для %s: %s", user_id, e)
                break
        await asyncio.sleep(0.05)  # не перевищуємо ліміти Telegram


# ----------------------------------------------------------------- фонові задачі

async def check_schedule_loop():
    global latest_image_bytes, last_image_hash
    while True:
        try:
            log.info("Завантаження архіву Google Документа...")
            timeout = aiohttp.ClientTimeout(total=60)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(DOC_EXPORT_URL) as response:
                    if response.status != 200:
                        log.warning("Google Документ повернув статус %s", response.status)
                    else:
                        zip_data = await response.read()
                        with zipfile.ZipFile(io.BytesIO(zip_data)) as z:
                            image_files = [
                                f for f in z.namelist()
                                if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                            ]
                            if image_files:
                                largest = max(image_files, key=lambda f: z.getinfo(f).file_size)
                                img_bytes = z.read(largest)
                                digest = hashlib.sha256(img_bytes).hexdigest()

                                # актуальне фото доступне завжди, навіть одразу після перезапуску
                                latest_image_bytes = img_bytes

                                if digest != last_image_hash:
                                    first_run = last_image_hash is None
                                    last_image_hash = digest
                                    await redis("SET", "last_image_hash", digest)

                                    if first_run:
                                        # Після перезапуску без збереженого стану не розсилаємо
                                        # старе фото всім підписникам.
                                        log.info("Початкове фото завантажено (%d байт), без розсилки", len(img_bytes))
                                    else:
                                        log.info("Знайдено нове фото замін! Розмір: %d байт", len(img_bytes))
                                        await broadcast_new_schedule(img_bytes)
        except Exception as e:
            log.exception("Помилка під час завантаження документа: %s", e)

        await asyncio.sleep(CHECK_INTERVAL)


async def keep_alive_loop():
    """Пінгує власну адресу, щоб безкоштовний інстанс Render не засинав."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        log.info("RENDER_EXTERNAL_URL не задано, самопінг вимкнено")
        return
    while True:
        await asyncio.sleep(SELF_PING_INTERVAL)
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    log.info("Самопінг: %s", resp.status)
        except Exception as e:
            log.warning("Самопінг не вдався: %s", e)


# ----------------------------------------------------------------- обробники

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    text = (
        "👋 <b>Вітаю! Це офіційний бот замін розкладу ВСП ЖАДФК.</b>\n\n"
        "Бот працює 24/7 та автоматично оновлює інформацію з Google Документа.\n"
        "Користуйтеся кнопками нижньої панелі для керування:"
    )
    await message.answer(text, reply_markup=main_reply_keyboard, parse_mode="HTML")


@dp.message(F.text == "📋 Переглянути заміну")
@dp.message(Command("changes", "schedule"))
async def handle_show_changes(message: types.Message):
    if latest_image_bytes:
        try:
            photo = BufferedInputFile(latest_image_bytes, filename="schedule.jpg")
            await message.answer_photo(photo=photo, caption="📋 Актуальні зміни в розкладі:")
        except Exception as e:
            await message.answer(f"Помилка відправки фото: {e}")
    else:
        await message.answer("⏳ Фото замін у документі ще завантажується ботом. Спробуйте за хвилину.")


@dp.message(F.text == "ℹ️ Про бота")
async def handle_about_bot(message: types.Message):
    text = (
        "ℹ️ <b>Інформація про бота:</b>\n\n"
        "• <b>Призначення:</b> Надання актуального розкладу та замін занять "
        "для студентів і викладачів ВСП ЖАДФК.\n"
        "• <b>Оновлення:</b> Бот автоматично оновлює заміни кожні 5 хвилин у фоновому режимі.\n"
        "• <b>Розробка:</b> Проєкт був створений двома студентами групи ІСТ-1152.\n"
        "• <b>Статус:</b> Працює стабільно 24/7 🚀"
    )
    await message.answer(text, reply_markup=main_reply_keyboard, parse_mode="HTML")


@dp.message(F.text == "🔔 Увімкнути сповіщення")
async def handle_enable_notifications(message: types.Message):
    await add_subscriber(message.from_user.id)
    await message.answer(
        "✅ Сповіщення успішно увімкнено! Ви отримуватимете нові заміни одразу після їх оновлення."
    )


@dp.message(F.text == "🔕 Вимкнути сповіщення")
async def handle_disable_notifications(message: types.Message):
    await remove_subscriber(message.from_user.id)
    await message.answer("🔕 Сповіщення вимкнено.")


# ----------------------------------------------------------------- веб-сервер для Render

async def handle(request):
    return web.Response(text="Bot is running and alive!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Веб-сервер запущено на порту %d", port)


# ----------------------------------------------------------------- запуск

async def main():
    await load_state()
    # pending-оновлення не скидаємо: користувачі отримають відповіді, надіслані під час простою
    await bot.delete_webhook(drop_pending_updates=False)

    spawn(start_web_server())
    spawn(check_schedule_loop())
    spawn(keep_alive_loop())

    log.info("Бот запущено із оновленою панеллю керування...")
    while True:
        try:
            await dp.start_polling(bot)
            break
        except Exception as e:
            log.exception("Polling зупинився з помилкою: %s. Перезапуск через 5 с", e)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
