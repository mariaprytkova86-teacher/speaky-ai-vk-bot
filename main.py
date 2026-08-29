import os
import re
import time
import sqlite3
import logging
from datetime import date
from collections import defaultdict

import requests
import vk_api
from dotenv import load_dotenv
from vk_api.bot_longpoll import VkBotLongPoll, VkBotEventType
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.utils import get_random_id
from vk_api.exceptions import ApiError

load_dotenv()

# ============================================================
# НАСТРОЙКИ
# ============================================================

VK_TOKEN = os.getenv("VK_TOKEN", "").strip()
VK_GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))

KIE_API_KEY = os.getenv("KIE_API_KEY", "").strip()
KIE_API_URL = os.getenv(
    "KIE_API_URL",
    "https://api.kie.ai/gemini-3-5-flash-openai/v1/chat/completions"
).strip()
KIE_MODEL = os.getenv(
    "KIE_MODEL",
    "gemini-3-5-flash-thinking"
).strip()

REVIEWER_VK_ID = int(os.getenv("REVIEWER_VK_ID", "2840329"))
REVIEWER_STUB_ENABLED = (
    os.getenv("REVIEWER_STUB_ENABLED", "false").strip().lower() == "true"
)

DAILY_LIMIT = int(os.getenv("DAILY_LIMIT", "5"))

# Ограничиваем длину пользовательского текста и ответа.
MAX_USER_TEXT = 2500
MAX_AI_OUTPUT_CHARS = 7000
VK_MESSAGE_CHUNK = 3500

if not VK_TOKEN:
    raise RuntimeError("Не задан VK_TOKEN в .env")

if not VK_GROUP_ID:
    raise RuntimeError("Не задан VK_GROUP_ID в .env")

if not KIE_API_KEY and not REVIEWER_STUB_ENABLED:
    raise RuntimeError("Не задан KIE_API_KEY в .env")


# ============================================================
# ЛОГИ
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


# ============================================================
# VK
# ============================================================

vk_session = vk_api.VkApi(token=VK_TOKEN)
vk = vk_session.get_api()
# Long Poll создаём внутри run(), чтобы при обрыве соединения бот мог переподключиться.


# ============================================================
# СОСТОЯНИЕ ДИАЛОГА
# ============================================================

user_modes = {}
chat_histories = defaultdict(list)

# Храним только несколько последних реплик в оперативной памяти.
MAX_HISTORY_MESSAGES = 10


# ============================================================
# БАЗА ДЛЯ ДНЕВНОГО ЛИМИТА
# ============================================================

db = sqlite3.connect("speaky_usage.sqlite3", check_same_thread=False)

db.execute(
    """
    CREATE TABLE IF NOT EXISTS usage (
        user_id INTEGER NOT NULL,
        day TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )
    """
)

db.commit()


def today_key():
    return date.today().isoformat()


def get_usage(user_id: int) -> int:
    cur = db.execute(
        "SELECT count FROM usage WHERE user_id = ? AND day = ?",
        (user_id, today_key())
    )
    row = cur.fetchone()
    return row[0] if row else 0


def increase_usage(user_id: int):
    db.execute(
        """
        INSERT INTO usage(user_id, day, count)
        VALUES (?, ?, 1)
        ON CONFLICT(user_id, day)
        DO UPDATE SET count = count + 1
        """,
        (user_id, today_key())
    )
    db.commit()


# ============================================================
# КЛАВИАТУРА
# ============================================================

def main_keyboard():
    kb = VkKeyboard(one_time=False)

    kb.add_button(
        "🧠 Объяснить тему",
        color=VkKeyboardColor.PRIMARY
    )
    kb.add_button(
        "✏️ Проверить английский",
        color=VkKeyboardColor.POSITIVE
    )

    kb.add_line()

    kb.add_button(
        "🎯 Потренироваться",
        color=VkKeyboardColor.SECONDARY
    )
    kb.add_button(
        "💬 Поговорить",
        color=VkKeyboardColor.SECONDARY
    )

    kb.add_line()

    kb.add_button(
        "🎮 English Quest",
        color=VkKeyboardColor.PRIMARY
    )
    kb.add_button(
        "🆕 Новый диалог",
        color=VkKeyboardColor.SECONDARY
    )

    kb.add_line()

    kb.add_button(
        "ℹ️ О проекте",
        color=VkKeyboardColor.SECONDARY
    )
    kb.add_button(
        "🏠 Меню",
        color=VkKeyboardColor.SECONDARY
    )

    return kb.get_keyboard()


# ============================================================
# ФОРМАТИРОВАНИЕ ДЛЯ VK
# ============================================================

def sanitize_for_vk(text: str) -> str:
    """
    Превращает типичную Markdown-разметку модели в аккуратный текст для VK.
    VK не отображает Markdown как Telegram/Discord.
    """

    if not text:
        return "Не удалось сформировать ответ."

    text = str(text).strip()

    # Убираем кодовые блоки и инлайн-код.
    text = re.sub(r"```(?:\w+)?\s*", "", text)
    text = text.replace("```", "")
    text = text.replace("`", "")

    # Убираем Markdown-заголовки.
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)

    # **bold**, __bold__, *italic*, _italic_
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"__(.*?)__", r"\1", text, flags=re.S)
    text = re.sub(r"(?<!\*)\*(?!\*)(.*?)\*(?!\*)", r"\1", text, flags=re.S)
    text = re.sub(r"(?<!_)_(?!_)(.*?)_(?!_)", r"\1", text, flags=re.S)

    # Markdown bullets -> обычные красивые маркеры.
    text = re.sub(r"(?m)^\s*[-*+]\s+", "• ", text)

    # Markdown numbering оставляем, но нормализуем пробелы.
    text = re.sub(r"(?m)^\s*(\d+)\.\s+", r"\1. ", text)

    # Слишком много пустых строк.
    text = re.sub(r"\n{3,}", "\n\n", text)

    text = text.strip()

    if len(text) > MAX_AI_OUTPUT_CHARS:
        text = text[:MAX_AI_OUTPUT_CHARS].rstrip()
        text += "\n\n…Ответ сокращён."

    return text


def split_vk_message(text: str, chunk_size: int = VK_MESSAGE_CHUNK):
    """
    Делит длинный ответ на несколько сообщений, стараясь резать по абзацам.
    """

    text = text.strip()

    if len(text) <= chunk_size:
        return [text]

    chunks = []
    remaining = text

    while len(remaining) > chunk_size:
        cut = remaining.rfind("\n", 0, chunk_size)

        if cut < chunk_size // 2:
            cut = remaining.rfind(" ", 0, chunk_size)

        if cut < chunk_size // 2:
            cut = chunk_size

        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()

    if remaining:
        chunks.append(remaining)

    return chunks


# ============================================================
# ОТПРАВКА В VK
# ============================================================

def send_message(user_id: int, text: str, keyboard=None):
    text = sanitize_for_vk(text)
    chunks = split_vk_message(text)

    for index, chunk in enumerate(chunks):
        params = {
            "user_id": user_id,
            "random_id": get_random_id(),
            "message": chunk,
        }

        # Клавиатуру прикрепляем к последней части ответа.
        if keyboard is not None and index == len(chunks) - 1:
            params["keyboard"] = keyboard

        vk.messages.send(**params)


def set_typing(user_id: int):
    try:
        vk.messages.setActivity(
            peer_id=user_id,
            type="typing"
        )
    except Exception:
        # Не ломаем бота, если VK временно не принял setActivity.
        pass


# ============================================================
# ПРОМПТЫ
# ============================================================

def build_system_prompt(mode: str) -> str:
    common = """
Ты — Speaky AI, дружелюбный учебный помощник по английскому языку
для русскоязычных школьников.

ОБЩИЕ ПРАВИЛА:
1. Объясняй ясно, коротко и педагогично.
2. Если возраст и уровень неизвестны, ориентируйся на A1–A2.
3. Не перегружай ответ сложной терминологией.
4. Исправляй ошибки доброжелательно и конкретно.
5. Не выдумывай личные данные пользователя и факты, которых нет в сообщении.
6. Не используй Markdown-разметку: никаких **, __, #, таблиц и тройных кавычек.
7. Для списков используй символ • или обычную нумерацию.
8. Не начинай каждый ответ словами «Привет», «Конечно», «С удовольствием».
9. Не пиши слишком длинно. Ответ должен удобно читаться в сообщениях ВКонтакте.
10. Если запрос не связан с обучением английскому, мягко верни пользователя
    к английскому языку и предложи подходящий учебный формат.
11. Если пользователь просит сразу выполнить школьную работу за него,
    помоги разобраться и потренироваться, но не выдавай видимость самостоятельной
    работы пользователя.
"""

    prompts = {
        "explain": common + """
РЕЖИМ: ОБЪЯСНИТЬ ТЕМУ.

ФОРМАТ:
📘 Коротко
[объяснение простыми словами]

✅ Примеры
1. ...
2. ...
3. ...

🎯 Попробуй сам
1. ...
2. ...
3. ...

Не показывай ответы к заданиям сразу.
""",

        "check": common + """
РЕЖИМ: ПРОВЕРИТЬ АНГЛИЙСКИЙ.

ФОРМАТ:
✅ Правильный вариант:
[исправленное предложение или текст]

💡 Что исправить:
[короткое и понятное объяснение]

Если ошибок нет:
✅ Всё правильно.
Затем можешь предложить один более естественный вариант, только если он действительно нужен.

Не добавляй упражнения, если пользователь их не просил.
""",

        "practice": common + """
РЕЖИМ: ПОТРЕНИРОВАТЬСЯ.

Если пользователь назвал тему:
🎯 Тренировка: [тема]
Дай ровно 5 небольших разнообразных заданий уровня A1–A2.
Не показывай ответы.
В конце напиши:
Пришли ответы — я проверю.

Если пользователь прислал ответы на ранее выданные задания:
• проверь каждый ответ;
• поставь ✅ или ❌;
• коротко объясни ошибки;
• в конце напиши результат в формате «4/5».
""",

        "talk": common + """
РЕЖИМ: РАЗГОВОРНАЯ ПРАКТИКА.

Веди живой диалог преимущественно на английском.
Пиши максимум 1–2 короткие реплики за один ход.
Всегда заканчивай вопросом, чтобы разговор продолжался.
Если пользователь ошибся:
✏️ Correct: [правильный вариант]
Затем сразу продолжи диалог.
Не превращай разговор в длинный урок грамматики.
""",

        "quest": common + """
РЕЖИМ: ENGLISH QUEST.

Веди интерактивное приключение на английском уровня A1–A2.
Каждый ход:
• 2–4 коротких предложения;
• затем 2–3 варианта выбора: A, B, C.

Продолжай сюжет с учётом предыдущих решений пользователя.
Иногда естественно повторяй полезные слова из предыдущих ходов.
История должна быть доброй, безопасной и подходящей школьнику.
Не завершай приключение слишком быстро.
"""
    }

    return prompts.get(mode, common)


def mode_uses_history(mode: str) -> bool:
    return mode in {"practice", "talk", "quest"}


def clear_history(user_id: int):
    chat_histories.pop(user_id, None)


# ============================================================
# KIE.AI
# ============================================================

def extract_kie_answer(data: dict) -> str:
    choices = data.get("choices")

    if choices:
        message = choices[0].get("message", {})
        content = message.get("content")

        if isinstance(content, str) and content.strip():
            return content.strip()

        if isinstance(content, list):
            text_parts = []

            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    text_parts.append(str(item["text"]))

            if text_parts:
                return "\n".join(text_parts).strip()

    candidates = data.get("candidates")

    if candidates:
        parts = candidates[0].get("content", {}).get("parts", [])
        text_parts = [
            str(part.get("text"))
            for part in parts
            if isinstance(part, dict) and part.get("text")
        ]

        if text_parts:
            return "\n".join(text_parts).strip()

    raise RuntimeError(
        "Kie.ai вернул ответ, но текст модели в нём не найден."
    )


def ask_ai(user_id: int, mode: str, user_text: str) -> str:
    messages = [
        {
            "role": "system",
            "content": build_system_prompt(mode)
        }
    ]

    if mode_uses_history(mode):
        messages.extend(
            chat_histories[user_id][-MAX_HISTORY_MESSAGES:]
        )

    messages.append({
        "role": "user",
        "content": user_text
    })

    headers = {
        "Authorization": f"Bearer {KIE_API_KEY}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": KIE_MODEL,
        "messages": messages,
        "stream": False,
    }

    last_error = None

    # Один повтор для временных ошибок сервиса / лимитов.
    for attempt in range(2):
        try:
            response = requests.post(
                KIE_API_URL,
                headers=headers,
                json=payload,
                timeout=120
            )

            if response.status_code == 401:
                raise RuntimeError(
                    "Kie.ai отклонил API-ключ (HTTP 401)."
                )

            if response.status_code == 403:
                raise RuntimeError(
                    "У API-ключа Kie.ai нет доступа к выбранной модели (HTTP 403)."
                )

            if response.status_code == 429:
                last_error = RuntimeError(
                    "Kie.ai временно ограничил частоту запросов (HTTP 429)."
                )
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                raise last_error

            if 500 <= response.status_code <= 599:
                last_error = RuntimeError(
                    f"Kie.ai временно недоступен (HTTP {response.status_code})."
                )
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                raise last_error

            if not response.ok:
                raise RuntimeError(
                    f"Kie.ai HTTP {response.status_code}: "
                    f"{response.text[:300]}"
                )

            answer = extract_kie_answer(response.json())
            answer = sanitize_for_vk(answer)

            if mode_uses_history(mode):
                chat_histories[user_id].append({
                    "role": "user",
                    "content": user_text
                })
                chat_histories[user_id].append({
                    "role": "assistant",
                    "content": answer
                })

                chat_histories[user_id] = (
                    chat_histories[user_id][-MAX_HISTORY_MESSAGES:]
                )

            return answer

        except requests.RequestException as exc:
            last_error = exc

            if attempt == 0:
                time.sleep(1.5)
                continue

    raise RuntimeError(
        f"Не удалось связаться с Kie.ai: {last_error}"
    )


# ============================================================
# ДЕМО-ЗАГЛУШКА ПРОВЕРЯЮЩЕГО
# ============================================================

def reviewer_stub(mode: str, user_text: str) -> str:
    labels = {
        "explain": "Объяснить тему",
        "check": "Проверить английский",
        "practice": "Потренироваться",
        "talk": "Поговорить",
        "quest": "English Quest",
    }

    return (
        "🧪 Демо-режим проверяющего\n\n"
        f"Режим: {labels.get(mode, 'Speaky AI')}\n"
        f"Запрос: «{user_text[:200]}»\n\n"
        "Архитектура ответа:\n"
        "VK → Python-бот → Kie.ai API → Gemini → VK\n\n"
        "Для указанного в задании VK ID активирована разрешённая "
        "условиями проекта заглушка для экономии API-кредитов."
    )


# ============================================================
# ИНФОРМАЦИЯ О ПРОЕКТЕ
# ============================================================

def show_about(user_id: int):
    text = (
        "ℹ️ Speaky AI\n\n"
        "Учебный бот-помощник по английскому языку.\n\n"
        "Что умеет:\n"
        "• объяснять грамматику простыми словами;\n"
        "• проверять английские предложения;\n"
        "• создавать упражнения и проверять ответы;\n"
        "• вести разговорную практику;\n"
        "• проводить интерактивный English Quest.\n\n"
        "🤖 Ответы формируются искусственным интеллектом через API Kie.ai.\n"
        f"Модель: {KIE_MODEL}.\n\n"
        "Схема интеграции:\n"
        "ВКонтакте → Python → Kie.ai API → AI-модель → ВКонтакте."
    )

    send_message(
        user_id,
        text,
        main_keyboard()
    )


# ============================================================
# МЕНЮ
# ============================================================

def show_menu(user_id: int):
    user_modes.pop(user_id, None)
    clear_history(user_id)

    send_message(
        user_id,
        "👋 Я Speaky AI — помощник по английскому языку.\n\n"
        "Выбери режим работы 👇",
        main_keyboard()
    )


def reset_dialog(user_id: int):
    clear_history(user_id)

    if user_id in user_modes:
        send_message(
            user_id,
            "🆕 История текущего диалога очищена.\n"
            "Можешь начать заново в выбранном режиме.",
            main_keyboard()
        )
    else:
        send_message(
            user_id,
            "🆕 Новый диалог начат.\n"
            "Выбери режим 👇",
            main_keyboard()
        )


def set_mode(user_id: int, mode: str):
    user_modes[user_id] = mode
    clear_history(user_id)

    texts = {
        "explain": (
            "🧠 Объяснить тему\n\n"
            "Напиши, что тебе непонятно.\n"
            "Например: Я не понимаю have got и has got."
        ),

        "check": (
            "✏️ Проверить английский\n\n"
            "Пришли английское предложение или небольшой текст.\n"
            "Например: Yesterday I go to school."
        ),

        "practice": (
            "🎯 Потренироваться\n\n"
            "Напиши тему.\n"
            "Например: there is / there are или Food."
        ),

        "talk": (
            "💬 Разговорная практика\n\n"
            "Начни диалог по-английски.\n"
            "Например: Hello! My name is Anna."
        ),

        "quest": (
            "🎮 English Quest\n\n"
            "Напиши START — и начнётся интерактивное приключение."
        ),
    }

    send_message(
        user_id,
        texts[mode],
        main_keyboard()
    )


BUTTON_TO_MODE = {
    "🧠 объяснить тему": "explain",
    "✏️ проверить английский": "check",
    "🎯 потренироваться": "practice",
    "💬 поговорить": "talk",
    "🎮 english quest": "quest",
}


# ============================================================
# БЫСТРЫЕ СЛУЖЕБНЫЕ ФРАЗЫ
# ============================================================

GREETINGS = {
    "привет", "привет!", "здравствуй", "здравствуйте",
    "добрый день", "доброе утро", "добрый вечер",
    "hi", "hi!", "hey", "hey!", "hello", "hello!"
}

THANKS = {
    "спасибо", "спасибо!", "благодарю", "thanks", "thanks!", "thank you"
}


def handle_smalltalk(user_id: int, lower: str) -> bool:
    """Обрабатывает бытовые фразы без вызова ИИ.

    В разговорном режиме английские приветствия должны оставаться частью
    настоящего диалога, поэтому там их не перехватываем.
    """
    mode = user_modes.get(user_id)

    if lower in GREETINGS:
        if mode == "talk" and lower in {"hi", "hi!", "hey", "hey!", "hello", "hello!"}:
            return False

        user_modes.pop(user_id, None)
        clear_history(user_id)
        send_message(
            user_id,
            "👋 Привет! Я Speaky AI — помощник по английскому языку.\n\n"
            "Выбери, чем займёмся 👇",
            main_keyboard()
        )
        return True

    if lower in THANKS:
        # В живом разговоре английское thank you может быть частью диалога.
        if mode == "talk" and lower in {"thanks", "thanks!", "thank you"}:
            return False

        send_message(
            user_id,
            "😊 Пожалуйста! Если хочешь продолжить, выбери следующий режим 👇",
            main_keyboard()
        )
        return True

    return False


# ============================================================
# ОБРАБОТКА СООБЩЕНИЯ
# ============================================================

def process_user_message(user_id: int, text: str):
    clean = (text or "").strip()
    lower = clean.lower()

    if not clean:
        send_message(
            user_id,
            "Пока я умею работать с текстовыми сообщениями 🙂\n"
            "Напиши вопрос или выбери режим.",
            main_keyboard()
        )
        return

    if len(clean) > MAX_USER_TEXT:
        send_message(
            user_id,
            f"Сообщение слишком длинное. Максимум — {MAX_USER_TEXT} символов.\n"
            "Раздели текст на несколько частей.",
            main_keyboard()
        )
        return

    # Приветствия и благодарности не должны случайно уходить в ИИ
    # как запрос в ранее выбранном учебном режиме.
    if handle_smalltalk(user_id, lower):
        return

    if lower in {
        "начать",
        "start",
        "/start",
        "🏠 меню",
        "меню"
    }:
        show_menu(user_id)
        return

    if lower in {"ℹ️ о проекте", "о проекте", "/about"}:
        show_about(user_id)
        return

    if lower in {"🆕 новый диалог", "новый диалог", "/reset"}:
        reset_dialog(user_id)
        return

    if lower in BUTTON_TO_MODE:
        set_mode(
            user_id,
            BUTTON_TO_MODE[lower]
        )
        return

    mode = user_modes.get(user_id)

    if not mode:
        send_message(
            user_id,
            "Сначала выбери режим работы 👇",
            main_keyboard()
        )
        return

    # Разрешённая условиями проекта заглушка только для проверяющего.
    if (
        user_id == REVIEWER_VK_ID
        and REVIEWER_STUB_ENABLED
    ):
        send_message(
            user_id,
            reviewer_stub(mode, clean),
            main_keyboard()
        )
        return

    # Проверяющему не применяем внутренний дневной лимит.
    if user_id != REVIEWER_VK_ID:
        used = get_usage(user_id)

        if used >= DAILY_LIMIT:
            send_message(
                user_id,
                f"На сегодня доступно {DAILY_LIMIT} AI-запросов, "
                "и лимит уже использован.\n"
                "Попробуй снова завтра 🙂",
                main_keyboard()
            )
            return

    set_typing(user_id)

    try:
        answer = ask_ai(
            user_id,
            mode,
            clean
        )

        if user_id != REVIEWER_VK_ID:
            increase_usage(user_id)

        send_message(
            user_id,
            answer,
            main_keyboard()
        )

        # «Объяснить» и «Проверить» — одноразовые действия. После ответа
        # не оставляем скрытый старый режим, чтобы следующая случайная фраза
        # не превращалась в новый AI-запрос.
        if mode in {"explain", "check"}:
            user_modes.pop(user_id, None)
            clear_history(user_id)

    except Exception as exc:
        logging.exception(
            "Ошибка при обращении к Kie.ai: %s",
            exc
        )

        send_message(
            user_id,
            "⚠️ Сейчас не удалось получить ответ ИИ.\n"
            "Попробуй ещё раз через минуту.\n\n"
            "Если ошибка повторяется, администратору нужно проверить "
            "API-ключ, доступ к модели и баланс Kie.ai.",
            main_keyboard()
        )


# ============================================================
# ЗАПУСК
# ============================================================

def run():
    logging.info("Speaky AI запущен")
    logging.info("VK group ID: %s", VK_GROUP_ID)
    logging.info("Kie model: %s", KIE_MODEL)

    # Бесконечный цикл нужен для автоматического восстановления Long Poll.
    # Если интернет моргнул или VK временно закрыл соединение, бот не падает,
    # а ждёт несколько секунд и подключается снова.
    while True:
        try:
            logging.info("Подключаюсь к VK Long Poll...")
            longpoll = VkBotLongPoll(vk_session, VK_GROUP_ID)
            logging.info("VK Long Poll подключён. Бот ждёт сообщения.")

            for event in longpoll.listen():
                if event.type != VkBotEventType.MESSAGE_NEW:
                    continue

                message = event.object.message

                user_id = message.get("from_id")
                peer_id = message.get("peer_id")
                text = message.get("text", "")

                # Только личные сообщения сообщества.
                if not user_id or peer_id != user_id:
                    continue

                logging.info(
                    "Входящее сообщение | user_id=%s | chars=%s",
                    user_id,
                    len(text or "")
                )

                try:
                    process_user_message(user_id, text)
                except Exception as exc:
                    # Ошибка одного сообщения не должна останавливать весь бот.
                    logging.exception(
                        "Ошибка обработки сообщения user_id=%s: %s",
                        user_id,
                        exc
                    )
                    try:
                        send_message(
                            user_id,
                            "⚠️ Не удалось обработать это сообщение. "
                            "Попробуй отправить его ещё раз.",
                            main_keyboard()
                        )
                    except Exception:
                        logging.exception(
                            "Не удалось отправить пользователю сообщение об ошибке."
                        )

        except KeyboardInterrupt:
            logging.info("Speaky AI остановлен вручную.")
            break

        except ApiError as exc:
            logging.exception("Ошибка VK API: %s", exc)
            logging.info("Повторное подключение через 5 секунд...")
            time.sleep(5)

        except requests.RequestException as exc:
            logging.warning(
                "Соединение с VK Long Poll прервано: %s",
                exc
            )
            logging.info("Повторное подключение через 3 секунды...")
            time.sleep(3)

        except Exception as exc:
            logging.exception(
                "Неожиданная ошибка VK Long Poll: %s",
                exc
            )
            logging.info("Повторное подключение через 5 секунд...")
            time.sleep(5)


if __name__ == "__main__":
    run()
