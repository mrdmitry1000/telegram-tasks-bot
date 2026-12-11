"""Тексты и кнопки. Только оформление: права решает rules, данные меняет service.

С 18.10.2026 в Telegram нет кнопок действий с задачами — только ссылка
на задачу в Mini App (open_kb)."""

import re
from html import escape, unescape

from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import InlineKeyboardMarkup, WebAppInfo

from .. import rules, service
from ..timeutil import fmt, from_db, now

STATUS_ICONS = {
    "new": "🆕", "accepted": "🔧", "done": "✅", "failed": "❌", "rejected": "↩️", "cancelled": "🚫",
}

TEXT_LIMIT = 3000  # сообщение в Telegram — до 4096 символов вместе с остальным
NOTE_LIMIT = 300   # пояснение в коротком уведомлении; целиком — в ленте задачи в Mini App
MEMBER_ICONS = {"new": "⏳", "accepted": "🔧", "done": "✅"}  # соисполнитель: ждёт, в работе, часть готова
TG_LIMIT = 4096    # лимит Telegram на текст сообщения: видимые символы в UTF-16


def tg_len(text: str) -> int:
    """Длина так, как считает Telegram: UTF-16, эмодзи — два."""
    return len(text.encode("utf-16-le")) // 2


def fit(html: str, limit: int = TG_LIMIT) -> str:
    """Безопасно уложить HTML-текст в лимит Telegram (09.10.2026).

    Считает видимые символы (без тегов, сущности как один символ), режет
    не посреди тега или сущности, закрывает открытые теги, ставит «…».
    Всё, что уходит в Telegram, проходит через неё (send, deliver, правки).
    """
    if tg_len(unescape(re.sub(r"<[^>]+>", "", html))) <= limit:
        return html
    budget = limit - 1
    out, stack, used, i = [], [], 0, 0
    while i < len(html):
        if html[i] == "<":
            j = html.find(">", i)
            tag = html[i : j + 1]
            m = re.match(r"</?\s*([a-zA-Z]+)", tag)
            if m:
                if tag.startswith("</"):
                    if stack and stack[-1] == m[1].lower():
                        stack.pop()
                elif not tag.endswith("/>"):
                    stack.append(m[1].lower())
            out.append(tag)
            i = j + 1
            continue
        piece = html[i]
        if piece == "&":
            j = html.find(";", i)
            if 0 < j - i <= 10:
                piece = html[i : j + 1]
        width = tg_len(unescape(piece))
        if used + width > budget:
            break
        out.append(piece)
        used += width
        i += len(piece)
    return "".join(out) + "…" + "".join(f"</{t}>" for t in reversed(stack))


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def status_label(status: str) -> str:
    return f"{STATUS_ICONS[status]} {service.STATUS_NAMES[status]}"


def mention(user) -> str:
    """Упоминание по id: работает и без @username, человек получает уведомление."""
    return f'<a href="tg://user?id={user["id"]}">{escape(user["name"])}</a>'


def short(text: str, n: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def task_text(ctx, task, *, group: bool) -> str:
    conn, tz = ctx.conn, ctx.tz()
    author = service.get_user(conn, task["author_id"])
    executor = service.get_user(conn, task["executor_id"])
    open_ = task["status"] in rules.OPEN
    lines = [f"<b>#{task['id']} · {status_label(task['status'])}</b>"]
    if not group:
        lines[0] += " · " + ("👥 публичная" if task["public"] else "🔒 личная")
    lines += ["", escape(task["text"][:TEXT_LIMIT]), ""]
    who = mention(executor) if group and open_ else escape(executor["name"])
    lines.append(f"Исполнитель: {who}")
    members = service.team(conn, task["id"])
    if members:
        lines.append("Соисполнители: " + ", ".join(
            f"{mention({'id': m['user_id'], 'name': m['name']}) if group and open_ else escape(m['name'])}"
            f" {MEMBER_ICONS[m['state']]}" for m in members))
    if author["id"] != executor["id"]:
        lines.append(f"Постановщик: {escape(author['name'])}")
    due = f"Срок: {fmt(task['due_at'], tz)}"
    if open_ and from_db(task["due_at"]) < now():
        due += " ⚠️ просрочена"
    lines.append(due)
    if task["requested_due_at"]:
        lines.append(f"Просит перенести на {fmt(task['requested_due_at'], tz)}")
    if group:
        # В группе — только статус: причины и отчёты видны в истории и Mini App.
        if task["status"] == "done":
            lines.append("Отчёт приложен")
    else:
        if task["resolution"]:
            label = "Отчёт" if task["status"] == "done" else "Причина"
            lines.append(f"{label}: {escape(task['resolution'][:1000])}")
        if task["status"] == "done":
            n = len(service.report_files(conn, task["id"]))
            if n:
                lines.append(f"Вложений в отчёте: {n}")
        if task["source_note"]:
            lines.append(escape(task["source_note"]))
    return "\n".join(lines)


def event_line(task, actor, kind: str, note: str | None) -> str:
    line = (
        f"<b>#{task['id']}</b> «{escape(short(task['text'], 40))}»: "
        f"{service.EVENT_NAMES.get(kind, kind)} — {escape(actor['name'])}"
    )
    if note:
        line += f"\n{escape(note if len(note) <= NOTE_LIMIT else note[: NOTE_LIMIT - 1] + '…')}"
    return line


def lost_access_line(task, kind: str) -> str:
    """Человеку, у которого задачу забрали (личная, он больше не в команде):
    ни текста задачи, ни пояснения события, ни состава команды, ни ссылки —
    только номер и что произошло с его доступом."""
    if kind == "team_changed":
        return f"Вас убрали из команды задачи #{task['id']}. Она вам больше недоступна."
    if kind == "reassigned":
        return f"Задачу #{task['id']} передали другому исполнителю. Она вам больше недоступна."
    return f"Задача #{task['id']} вам больше недоступна."


def open_kb(ctx, task_id: int, *, group: bool = False) -> InlineKeyboardMarkup | None:
    """В личке кнопка Mini App открывает адрес задачи. Для группы нужна ссылка t.me."""
    label = "📱 Открыть задачу"
    if not group and ctx.cfg.webapp_url:
        return kb([[Btn(text=label, web_app=WebAppInfo(url=f"{ctx.cfg.webapp_url}?task={task_id}"))]])
    link = ctx.app_link(task_id)
    if link:
        return kb([[Btn(text=label, url=link)]])
    return None


def app_link_kb(ctx) -> InlineKeyboardMarkup | None:
    """Кнопка «открыть приложение» для группы: ссылка t.me/<бот>/<app>
    (кнопки web_app в группе не работают)."""
    if not ctx.cfg.webapp_name:
        return None
    return kb([[Btn(text="📱 Открыть «Задачи»", url=f"https://t.me/{ctx.bot_username}/{ctx.cfg.webapp_name}")]])


def task_ref(ctx, task_id: int) -> str:
    """#12 ссылкой на задачу в Mini App — для списков, где кнопок на каждую нет."""
    link = ctx.app_link(task_id)
    return f'<a href="{link}">#{task_id}</a>' if link else f"#{task_id}"
