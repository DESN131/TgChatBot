import os
import json
from openai import OpenAI
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

DATA_DIR = "data"
SYSTEM_PROMPT_FILE = os.path.join(DATA_DIR, "助手.txt")
MESSAGES_FILE = os.path.join(DATA_DIR, "助手.json")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
ALLOWED_TELEGRAM_USER_IDS_RAW = os.getenv("ALLOWED_TELEGRAM_USER_IDS", "")


def parse_allowed_user_ids(raw_text: str) -> set[int]:
    ids = set()
    for item in raw_text.split(","):
        value = item.strip()
        if not value:
            continue
        if not value.isdigit():
            raise ValueError("环境变量 ALLOWED_TELEGRAM_USER_IDS 格式错误，请使用逗号分隔的数字用户ID")
        ids.add(int(value))
    return ids


ALLOWED_TELEGRAM_USER_IDS = parse_allowed_user_ids(ALLOWED_TELEGRAM_USER_IDS_RAW)

if not TELEGRAM_BOT_TOKEN:
    raise ValueError("缺少环境变量 TELEGRAM_BOT_TOKEN")

if not DEEPSEEK_API_KEY:
    raise ValueError("缺少环境变量 DEEPSEEK_API_KEY")

if not ALLOWED_TELEGRAM_USER_IDS:
    raise ValueError("缺少环境变量 ALLOWED_TELEGRAM_USER_IDS，至少配置一个允许访问的Telegram用户ID")

client = OpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url="https://api.deepseek.com",
)


def load_system_prompt() -> str:
    with open(SYSTEM_PROMPT_FILE, "r", encoding="utf-8") as file:
        return file.read().strip()


def load_all_messages(system_prompt: str) -> dict:
    if os.path.exists(MESSAGES_FILE):
        with open(MESSAGES_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
            if isinstance(data, dict):
                return data

    return {}


def save_all_messages(all_messages: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(MESSAGES_FILE, "w", encoding="utf-8") as file:
        json.dump(all_messages, file, ensure_ascii=False, indent=2)


def get_chat_history(all_messages: dict, chat_id: int, system_prompt: str) -> list:
    chat_key = str(chat_id)
    if chat_key not in all_messages or not isinstance(all_messages[chat_key], list):
        all_messages[chat_key] = [{"role": "system", "content": system_prompt}]
    return all_messages[chat_key]


def is_user_allowed(update: Update) -> bool:
    if not update.effective_user:
        return False
    return update.effective_user.id in ALLOWED_TELEGRAM_USER_IDS


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return
    await update.message.reply_text("你好，我已接入 AI。直接发送消息即可开始对话。")


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id
    user_input = update.message.text

    messages = get_chat_history(all_messages, user_id, system_prompt)
    messages.append({"role": "user", "content": user_input})

    try:
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=messages,
            temperature=1,
        )
        answer = response.choices[0].message.content
    except Exception:
        messages.pop()
        await update.message.reply_text("调用 AI 服务失败，请稍后再试。")
        return

    messages.append({"role": "assistant", "content": answer})
    save_all_messages(all_messages)
    await update.message.reply_text(answer)


def main() -> None:
    system_prompt = load_system_prompt()
    all_messages = load_all_messages(system_prompt)

    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.bot_data["system_prompt"] = system_prompt
    application.bot_data["all_messages"] = all_messages

    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))

    print("Telegram Bot 已启动，等待消息中...")
    application.run_polling()


if __name__ == "__main__":
    main()