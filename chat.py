import os
import json
from datetime import datetime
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


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_system_prompt() -> str:
    with open(SYSTEM_PROMPT_FILE, "r", encoding="utf-8") as file:
        return file.read().strip()


def load_all_messages() -> dict:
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


def create_session(session_id: str, title: str, system_prompt: str) -> dict:
    now = now_text()
    return {
        "title": title,
        "created_at": now,
        "updated_at": now,
        "messages": [{"role": "system", "content": system_prompt}],
    }


def normalize_messages(messages: list, system_prompt: str) -> list:
    if not isinstance(messages, list):
        return [{"role": "system", "content": system_prompt}]
    if not messages:
        return [{"role": "system", "content": system_prompt}]
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "system":
        return [{"role": "system", "content": system_prompt}] + messages
    return messages


def ensure_user_data(all_messages: dict, user_id: int, system_prompt: str) -> dict:
    user_key = str(user_id)
    raw = all_messages.get(user_key)

    if isinstance(raw, list):
        all_messages[user_key] = {
            "current_session_id": "1",
            "next_session_id": 2,
            "sessions": {
                "1": {
                    "title": "默认对话",
                    "created_at": now_text(),
                    "updated_at": now_text(),
                    "messages": normalize_messages(raw, system_prompt),
                }
            },
        }
        return all_messages[user_key]

    if not isinstance(raw, dict):
        all_messages[user_key] = {
            "current_session_id": "1",
            "next_session_id": 2,
            "sessions": {"1": create_session("1", "默认对话", system_prompt)},
        }
        return all_messages[user_key]

    sessions = raw.get("sessions")
    if not isinstance(sessions, dict) or not sessions:
        raw["sessions"] = {"1": create_session("1", "默认对话", system_prompt)}
        raw["current_session_id"] = "1"
        raw["next_session_id"] = 2
        return raw

    for session_id, session in list(raw["sessions"].items()):
        if not isinstance(session, dict):
            raw["sessions"][session_id] = create_session(str(session_id), f"对话{session_id}", system_prompt)
            continue
        session["title"] = str(session.get("title") or f"对话{session_id}")
        session["created_at"] = str(session.get("created_at") or now_text())
        session["updated_at"] = str(session.get("updated_at") or now_text())
        session["messages"] = normalize_messages(session.get("messages", []), system_prompt)

    current_session_id = str(raw.get("current_session_id") or "")
    if current_session_id not in raw["sessions"]:
        current_session_id = next(iter(raw["sessions"]))
        raw["current_session_id"] = current_session_id

    next_session_id = raw.get("next_session_id", 1)
    if not isinstance(next_session_id, int):
        next_session_id = 1
    while str(next_session_id) in raw["sessions"]:
        next_session_id += 1
    raw["next_session_id"] = next_session_id
    return raw


def get_current_session(user_data: dict) -> tuple[str, dict]:
    session_id = str(user_data["current_session_id"])
    return session_id, user_data["sessions"][session_id]


def create_new_user_session(user_data: dict, system_prompt: str, title: str | None = None) -> tuple[str, dict]:
    next_session_id = user_data["next_session_id"]
    session_id = str(next_session_id)
    session_title = (title or "").strip() or f"对话{session_id}"
    user_data["sessions"][session_id] = create_session(session_id, session_title, system_prompt)
    user_data["current_session_id"] = session_id
    user_data["next_session_id"] = next_session_id + 1
    return session_id, user_data["sessions"][session_id]


def build_help_text() -> str:
    return (
        "你好，我已接入 AI。\n\n"
        "可用命令：\n"
        "/new [标题] - 新建对话并切换\n"
        "/list - 查看对话列表\n"
        "/switch <ID> - 切换对话\n"
        "/delete <ID> - 删除对话\n"
        "/history [ID] - 查看对话历史\n"
        "直接发送文本即可在当前对话中聊天。"
    )


def build_history_text(session_id: str, session: dict, max_items: int = 30) -> str:
    messages = session.get("messages", [])
    content_messages = [item for item in messages if item.get("role") in ("user", "assistant")]
    if not content_messages:
        return f"对话 {session_id}（{session['title']}）暂无历史消息。"

    sliced = content_messages[-max_items:]
    lines = [f"对话 {session_id}（{session['title']}）最近 {len(sliced)} 条："]
    for item in sliced:
        role = "用户" if item.get("role") == "user" else "助手"
        lines.append(f"{role}: {item.get('content', '')}")
    text = "\n".join(lines)
    if len(text) > 3800:
        text = text[:3800] + "\n...（内容过长，已截断）"
    return text


def is_user_allowed(update: Update) -> bool:
    if not update.effective_user:
        return False
    return update.effective_user.id in ALLOWED_TELEGRAM_USER_IDS


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id
    ensure_user_data(all_messages, user_id, system_prompt)
    save_all_messages(all_messages)

    await update.message.reply_text(build_help_text())


async def new_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id
    title = " ".join(context.args).strip() if context.args else ""

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    session_id, session = create_new_user_session(user_data, system_prompt, title)
    save_all_messages(all_messages)
    await update.message.reply_text(f"已新建并切换到对话 {session_id}：{session['title']}")


async def list_chats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    current_id = str(user_data["current_session_id"])

    lines = ["你的对话列表："]
    for session_id in sorted(user_data["sessions"], key=lambda item: int(item) if item.isdigit() else item):
        session = user_data["sessions"][session_id]
        mark = "*" if session_id == current_id else " "
        msg_count = len([m for m in session.get("messages", []) if m.get("role") in ("user", "assistant")])
        lines.append(f"{mark} {session_id}. {session.get('title', f'对话{session_id}')}（{msg_count} 条）")
    lines.append("\n* 表示当前对话")
    await update.message.reply_text("\n".join(lines))


async def switch_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    if not context.args:
        await update.message.reply_text("用法：/switch <ID>")
        return

    target_id = context.args[0].strip()
    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    if target_id not in user_data["sessions"]:
        await update.message.reply_text(f"对话 {target_id} 不存在。")
        return

    user_data["current_session_id"] = target_id
    save_all_messages(all_messages)
    await update.message.reply_text(f"已切换到对话 {target_id}：{user_data['sessions'][target_id]['title']}")


async def delete_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    if not context.args:
        await update.message.reply_text("用法：/delete <ID>")
        return

    target_id = context.args[0].strip()
    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    if target_id not in user_data["sessions"]:
        await update.message.reply_text(f"对话 {target_id} 不存在。")
        return

    if len(user_data["sessions"]) == 1:
        await update.message.reply_text("至少保留一个对话，无法删除最后一个。")
        return

    deleted_title = user_data["sessions"][target_id].get("title", f"对话{target_id}")
    del user_data["sessions"][target_id]

    if user_data["current_session_id"] == target_id:
        new_current_id = sorted(
            user_data["sessions"],
            key=lambda item: int(item) if item.isdigit() else item,
        )[0]
        user_data["current_session_id"] = new_current_id
        switched_tip = f"，当前已切换到对话 {new_current_id}"
    else:
        switched_tip = ""

    save_all_messages(all_messages)
    await update.message.reply_text(f"已删除对话 {target_id}：{deleted_title}{switched_tip}。")


async def history_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    target_id = context.args[0].strip() if context.args else str(user_data["current_session_id"])

    if target_id not in user_data["sessions"]:
        await update.message.reply_text(f"对话 {target_id} 不存在。")
        return

    text = build_history_text(target_id, user_data["sessions"][target_id])
    await update.message.reply_text(text)


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    system_prompt = context.application.bot_data["system_prompt"]
    all_messages = context.application.bot_data["all_messages"]
    user_id = update.effective_user.id
    user_input = update.message.text

    user_data = ensure_user_data(all_messages, user_id, system_prompt)
    _, current_session = get_current_session(user_data)
    messages = current_session["messages"]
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
    current_session["updated_at"] = now_text()
    save_all_messages(all_messages)
    await update.message.reply_text(answer)


def main() -> None:
    system_prompt = load_system_prompt()
    all_messages = load_all_messages()

    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.bot_data["system_prompt"] = system_prompt
    application.bot_data["all_messages"] = all_messages

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("new", new_chat))
    application.add_handler(CommandHandler("list", list_chats))
    application.add_handler(CommandHandler("switch", switch_chat))
    application.add_handler(CommandHandler("delete", delete_chat))
    application.add_handler(CommandHandler("history", history_chat))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))

    print("Telegram Bot 已启动，等待消息中...")
    application.run_polling()


if __name__ == "__main__":
    main()