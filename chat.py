import os
import json
import logging
from time import monotonic
from datetime import datetime
from logging.handlers import RotatingFileHandler
from openai import OpenAI
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

DATA_DIR = "data"
ROLES_DIR = os.path.join(DATA_DIR, "roles")
SESSIONS_DIR = os.path.join(DATA_DIR, "sessions")
DEFAULT_ROLE_NAME = "助手"
LOG_DIR = "logs"
LOG_FILE = os.path.join(LOG_DIR, "app.log")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_BASE_URL = os.getenv("LLM_BASE_URL")
LLM_MODEL = os.getenv("LLM_MODEL")
LLM_REQUEST_TIMEOUT_SECONDS = float(os.getenv("LLM_REQUEST_TIMEOUT_SECONDS", "60"))
RATE_LIMIT_SECONDS = float(os.getenv("RATE_LIMIT_SECONDS", "5"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "3"))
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

if not LLM_API_KEY:
    raise ValueError("缺少环境变量 LLM_API_KEY")

if not LLM_BASE_URL or not LLM_BASE_URL.strip():
    raise ValueError("缺少环境变量 LLM_BASE_URL")

if not LLM_MODEL or not LLM_MODEL.strip():
    raise ValueError("缺少环境变量 LLM_MODEL")

if not ALLOWED_TELEGRAM_USER_IDS:
    raise ValueError("缺少环境变量 ALLOWED_TELEGRAM_USER_IDS，至少配置一个允许访问的Telegram用户ID")

if LLM_REQUEST_TIMEOUT_SECONDS <= 0:
    raise ValueError("环境变量 LLM_REQUEST_TIMEOUT_SECONDS 必须大于 0")

if RATE_LIMIT_SECONDS < 0:
    raise ValueError("环境变量 RATE_LIMIT_SECONDS 不能小于 0")

if LOG_MAX_BYTES <= 0:
    raise ValueError("环境变量 LOG_MAX_BYTES 必须大于 0")

if LOG_BACKUP_COUNT < 0:
    raise ValueError("环境变量 LOG_BACKUP_COUNT 不能小于 0")


def setup_logger() -> logging.Logger:
    os.makedirs(LOG_DIR, exist_ok=True)
    logger = logging.getLogger("tgbot-chat")
    logger.handlers.clear()
    logger.propagate = False

    level = getattr(logging, LOG_LEVEL, logging.INFO)
    logger.setLevel(level)

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)

    logger.addHandler(stream_handler)
    logger.addHandler(file_handler)
    return logger


logger = setup_logger()

client = OpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
)


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_storage_dirs() -> None:
    os.makedirs(ROLES_DIR, exist_ok=True)
    os.makedirs(SESSIONS_DIR, exist_ok=True)


def load_role_prompts() -> dict[str, str]:
    role_prompts: dict[str, str] = {}
    ensure_storage_dirs()

    for filename in sorted(os.listdir(ROLES_DIR)):
        if not filename.lower().endswith(".txt"):
            continue
        role_name = os.path.splitext(filename)[0].strip()
        if not role_name:
            continue
        file_path = os.path.join(ROLES_DIR, filename)
        with open(file_path, "r", encoding="utf-8") as file:
            content = file.read().strip()
            if content:
                role_prompts[role_name] = content

    if not role_prompts:
        raise ValueError(
            f"未找到系统提示词文件。请在 {ROLES_DIR} 目录放置至少一个 .txt 文件（如 {DEFAULT_ROLE_NAME}.txt）。"
        )

    return role_prompts


def get_user_session_file(user_id: int) -> str:
    return os.path.join(SESSIONS_DIR, f"{user_id}.json")


def get_default_role_name(role_prompts: dict[str, str]) -> str:
    if DEFAULT_ROLE_NAME in role_prompts:
        return DEFAULT_ROLE_NAME
    return sorted(role_prompts.keys())[0]


def create_system_messages(system_prompt: str) -> list:
    return [{"role": "system", "content": system_prompt}]


def create_session(session_id: str, title: str, role_name: str, role_prompts: dict[str, str]) -> dict:
    now = now_text()
    return {
        "title": title,
        "created_at": now,
        "updated_at": now,
        "role": role_name,
        "messages": create_system_messages(role_prompts[role_name]),
    }


def create_user_data(role_prompts: dict[str, str]) -> dict:
    default_role = get_default_role_name(role_prompts)
    return {
        "current_session_id": "1",
        "next_session_id": 2,
        "sessions": {"1": create_session("1", "默认对话", default_role, role_prompts)},
    }


def normalize_messages(messages: list, system_prompt: str) -> list:
    if not isinstance(messages, list):
        return create_system_messages(system_prompt)
    if not messages:
        return create_system_messages(system_prompt)
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "system":
        return create_system_messages(system_prompt) + messages
    return messages


def ensure_session_data(session: dict, role_prompts: dict[str, str]) -> None:
    default_role = get_default_role_name(role_prompts)
    role_name = str(session.get("role") or "")

    if not role_name and isinstance(session.get("current_role"), str):
        role_name = session["current_role"]

    if not role_name and isinstance(session.get("role_histories"), dict):
        histories = session["role_histories"]
        preferred_role = str(session.get("current_role") or "")
        if preferred_role in histories:
            role_name = preferred_role
        elif default_role in histories:
            role_name = default_role
        elif histories:
            role_name = next(iter(histories))

        prompt = role_prompts.get(role_name, role_prompts[default_role])
        session["messages"] = normalize_messages(histories.get(role_name, []), prompt)
        session["role"] = role_name
        session.pop("role_histories", None)
        session.pop("current_role", None)
        return

    if role_name not in role_prompts:
        role_name = default_role

    session["role"] = role_name
    prompt = role_prompts[role_name]
    session["messages"] = normalize_messages(session.get("messages", []), prompt)
    session.pop("role_histories", None)
    session.pop("current_role", None)


def get_session_messages(session: dict, role_prompts: dict[str, str]) -> tuple[str, list]:
    ensure_session_data(session, role_prompts)
    return session["role"], session["messages"]


def resolve_role_name(input_text: str, role_names: list[str]) -> str | None:
    if not input_text:
        return None
    stripped = input_text.strip()
    if not stripped:
        return None
    if stripped.isdigit():
        index = int(stripped)
        if 1 <= index <= len(role_names):
            return role_names[index - 1]
    for role_name in role_names:
        if role_name == stripped:
            return role_name
    return None


def build_role_list_lines(role_prompts: dict[str, str], current_role: str | None = None) -> list[str]:
    role_names = sorted(role_prompts.keys())
    lines = ["角色列表（系统提示词）："]
    for index, role_name in enumerate(role_names, start=1):
        mark = "*" if current_role and role_name == current_role else " "
        lines.append(f"{mark} {index}. {role_name}")
    return lines


def load_user_data(user_id: int, role_prompts: dict[str, str]) -> dict:
    ensure_storage_dirs()
    user_file = get_user_session_file(user_id)
    if not os.path.exists(user_file):
        return create_user_data(role_prompts)

    with open(user_file, "r", encoding="utf-8") as file:
        raw = json.load(file)

    if not isinstance(raw, dict):
        return create_user_data(role_prompts)

    sessions = raw.get("sessions")
    if not isinstance(sessions, dict) or not sessions:
        return create_user_data(role_prompts)

    for session_id, session in list(sessions.items()):
        if not isinstance(session, dict):
            default_role = get_default_role_name(role_prompts)
            sessions[session_id] = create_session(str(session_id), f"对话{session_id}", default_role, role_prompts)
            continue
        session["title"] = str(session.get("title") or f"对话{session_id}")
        session["created_at"] = str(session.get("created_at") or now_text())
        session["updated_at"] = str(session.get("updated_at") or now_text())
        ensure_session_data(session, role_prompts)

    current_session_id = str(raw.get("current_session_id") or "")
    if current_session_id not in sessions:
        current_session_id = sorted(sessions, key=lambda item: int(item) if item.isdigit() else item)[0]
        raw["current_session_id"] = current_session_id

    next_session_id = raw.get("next_session_id", 1)
    if not isinstance(next_session_id, int):
        next_session_id = 1
    while str(next_session_id) in sessions:
        next_session_id += 1
    raw["next_session_id"] = next_session_id
    return raw


def save_user_data(user_id: int, user_data: dict) -> None:
    ensure_storage_dirs()
    with open(get_user_session_file(user_id), "w", encoding="utf-8") as file:
        json.dump(user_data, file, ensure_ascii=False, indent=2)


def get_current_session(user_data: dict) -> tuple[str, dict]:
    session_id = str(user_data["current_session_id"])
    return session_id, user_data["sessions"][session_id]


def create_new_user_session(
    user_data: dict,
    role_prompts: dict[str, str],
    role_name: str,
    title: str | None = None,
) -> tuple[str, dict]:
    next_session_id = user_data["next_session_id"]
    session_id = str(next_session_id)
    session_title = (title or "").strip() or f"对话{session_id}"
    user_data["sessions"][session_id] = create_session(session_id, session_title, role_name, role_prompts)
    user_data["current_session_id"] = session_id
    user_data["next_session_id"] = next_session_id + 1
    return session_id, user_data["sessions"][session_id]


def build_help_text() -> str:
    return (
        "你好，我已接入 AI。\n\n"
        "可用命令：\n"
        "/new [标题] - 新建对话（会展示角色列表并让你选择）\n"
        "/list - 查看对话列表\n"
        "/switch <ID> - 切换对话\n"
        "/delete <ID> - 删除对话\n"
        "/history [ID] - 查看对话历史\n"
        "/roles - 查看角色列表\n"
        "直接发送文本即可在当前对话中聊天。"
    )


def build_history_text(session_id: str, session: dict, role_name: str, messages: list, max_items: int = 30) -> str:
    content_messages = [item for item in messages if item.get("role") in ("user", "assistant")]
    if not content_messages:
        return f"对话 {session_id}（{session['title']}）角色【{role_name}】暂无历史消息。"

    sliced = content_messages[-max_items:]
    lines = [f"对话 {session_id}（{session['title']}）角色【{role_name}】最近 {len(sliced)} 条："]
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


def log_access_denied(update: Update) -> None:
    user_id = update.effective_user.id if update.effective_user else None
    logger.warning("拒绝未授权访问 user_id=%s", user_id)


def is_rate_limited(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> tuple[bool, float]:
    last_request_at = context.application.bot_data.setdefault("last_request_at", {})
    now = monotonic()
    last_at = last_request_at.get(user_id)

    if last_at is not None:
        elapsed = now - last_at
        if elapsed < RATE_LIMIT_SECONDS:
            return True, RATE_LIMIT_SECONDS - elapsed

    last_request_at[user_id] = now
    return False, 0.0


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id
    user_data = load_user_data(user_id, role_prompts)
    save_user_data(user_id, user_data)
    logger.info("/start user_id=%s", user_id)

    await update.message.reply_text(build_help_text())


async def new_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id
    title = " ".join(context.args).strip() if context.args else ""
    pending_new_chat = context.application.bot_data.setdefault("pending_new_chat", {})
    pending_new_chat[user_id] = {"title": title}
    logger.info("/new user_id=%s title=%s", user_id, title or "(empty)")

    lines = build_role_list_lines(role_prompts)
    lines.append("\n请回复角色【编号】或【名称】完成新建。")
    lines.append("发送“取消”可取消本次新建。")
    if title:
        lines.append(f"当前标题：{title}")
    await update.message.reply_text("\n".join(lines))


async def list_chats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id

    user_data = load_user_data(user_id, role_prompts)
    current_id = str(user_data["current_session_id"])

    lines = ["你的对话列表："]
    for session_id in sorted(user_data["sessions"], key=lambda item: int(item) if item.isdigit() else item):
        session = user_data["sessions"][session_id]
        role_name, messages = get_session_messages(session, role_prompts)
        mark = "*" if session_id == current_id else " "
        msg_count = len([m for m in messages if m.get("role") in ("user", "assistant")])
        lines.append(
            f"{mark} {session_id}. {session.get('title', f'对话{session_id}')}"
            f"（角色：{role_name}，{msg_count} 条）"
        )
    lines.append("\n* 表示当前对话")
    await update.message.reply_text("\n".join(lines))


async def switch_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    if not context.args:
        await update.message.reply_text("用法：/switch <ID>")
        return

    target_id = context.args[0].strip()
    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id

    user_data = load_user_data(user_id, role_prompts)
    if target_id not in user_data["sessions"]:
        await update.message.reply_text(f"对话 {target_id} 不存在。")
        return

    user_data["current_session_id"] = target_id
    save_user_data(user_id, user_data)
    logger.info("/switch user_id=%s session_id=%s", user_id, target_id)
    await update.message.reply_text(f"已切换到对话 {target_id}：{user_data['sessions'][target_id]['title']}")


async def delete_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    if not context.args:
        await update.message.reply_text("用法：/delete <ID>")
        return

    target_id = context.args[0].strip()
    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id

    user_data = load_user_data(user_id, role_prompts)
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

    save_user_data(user_id, user_data)
    logger.info("/delete user_id=%s session_id=%s", user_id, target_id)
    await update.message.reply_text(f"已删除对话 {target_id}：{deleted_title}{switched_tip}。")


async def history_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id

    user_data = load_user_data(user_id, role_prompts)
    target_id = context.args[0].strip() if context.args else str(user_data["current_session_id"])

    if target_id not in user_data["sessions"]:
        await update.message.reply_text(f"对话 {target_id} 不存在。")
        return

    session = user_data["sessions"][target_id]
    role_name, messages = get_session_messages(session, role_prompts)
    text = build_history_text(target_id, session, role_name, messages)
    await update.message.reply_text(text)


async def list_roles(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id
    user_data = load_user_data(user_id, role_prompts)
    _, session = get_current_session(user_data)
    current_role, _ = get_session_messages(session, role_prompts)

    lines = build_role_list_lines(role_prompts, current_role=current_role)
    lines.append("\n每个对话角色固定，不能切换。")
    lines.append("如需其他角色，请使用 /new 创建新对话并选择角色。")
    await update.message.reply_text("\n".join(lines))


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_user_allowed(update):
        log_access_denied(update)
        await update.message.reply_text("你没有权限使用这个机器人。")
        return

    role_prompts = context.application.bot_data["role_prompts"]
    user_id = update.effective_user.id
    user_input = update.message.text
    pending_new_chat = context.application.bot_data.setdefault("pending_new_chat", {})

    if user_id in pending_new_chat:
        selected_text = user_input.strip()
        if selected_text in {"取消", "cancel", "Cancel", "CANCEL"}:
            pending_new_chat.pop(user_id, None)
            logger.info("取消新建对话 user_id=%s", user_id)
            await update.message.reply_text("已取消新建对话。")
            return

        role_names = sorted(role_prompts.keys())
        target_role = resolve_role_name(selected_text, role_names)
        if not target_role:
            lines = build_role_list_lines(role_prompts)
            lines.append("\n角色不存在，请回复正确的【编号】或【名称】。")
            lines.append("发送“取消”可取消本次新建。")
            await update.message.reply_text("\n".join(lines))
            return

        pending_payload = pending_new_chat.pop(user_id, {})
        title = str(pending_payload.get("title") or "")
        user_data = load_user_data(user_id, role_prompts)
        session_id, session = create_new_user_session(user_data, role_prompts, target_role, title)
        save_user_data(user_id, user_data)
        logger.info("完成新建对话 user_id=%s session_id=%s role=%s", user_id, session_id, target_role)
        await update.message.reply_text(
            f"已新建并切换到对话 {session_id}：{session['title']}（角色：{target_role}）"
        )
        return

    user_data = load_user_data(user_id, role_prompts)
    _, current_session = get_current_session(user_data)
    _, messages = get_session_messages(current_session, role_prompts)

    limited, wait_seconds = is_rate_limited(context, user_id)
    if limited:
        logger.warning("触发限流 user_id=%s wait_seconds=%.2f", user_id, wait_seconds)
        await update.message.reply_text(f"请求过于频繁，请在 {wait_seconds:.1f} 秒后再试。")
        return

    messages.append({"role": "user", "content": user_input})
    logger.info("处理消息 user_id=%s length=%s", user_id, len(user_input))

    try:
        response = client.chat.completions.create(
            model=LLM_MODEL,
            messages=messages,
            temperature=1,
            timeout=LLM_REQUEST_TIMEOUT_SECONDS,
        )
        answer = response.choices[0].message.content
    except Exception:
        messages.pop()
        logger.exception("LLM 调用失败 user_id=%s", user_id)
        await update.message.reply_text("调用 AI 服务失败，请稍后再试。")
        return

    messages.append({"role": "assistant", "content": answer})
    current_session["updated_at"] = now_text()
    save_user_data(user_id, user_data)
    await update.message.reply_text(answer)


def main() -> None:
    logger.info("机器人启动中")
    role_prompts = load_role_prompts()
    logger.info("已加载角色数量: %s", len(role_prompts))

    application = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    application.bot_data["role_prompts"] = role_prompts

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("new", new_chat))
    application.add_handler(CommandHandler("list", list_chats))
    application.add_handler(CommandHandler("switch", switch_chat))
    application.add_handler(CommandHandler("delete", delete_chat))
    application.add_handler(CommandHandler("history", history_chat))
    application.add_handler(CommandHandler("roles", list_roles))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))

    logger.info("Telegram Bot 已启动，等待消息中...")
    application.run_polling()


if __name__ == "__main__":
    main()