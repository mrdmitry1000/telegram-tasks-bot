"""Задача сквозь страницу и настоящий сервер (18.10.2026): Mini App — единственное
место, где задачу ставят и закрывают; Telegram только показывает.

Не входит в unittest: нужен Google Chrome. Запуск из tasks/:

    uvx --with playwright --with-requirements requirements.txt python tests/browser_tasks.py

Устроен как browser_checklists.py: настоящий FastAPI и SQLite во временной
папке, подменён только Telegram (tests/test_bot.FakeTelegram).
"""

import asyncio
import hashlib
import hmac
import json
import socket
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).parent.parent))

import uvicorn  # noqa: E402
from aiogram import Bot  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

from app import db, inbox, settings, web  # noqa: E402
from app.bot.common import Ctx  # noqa: E402
from app.config import Config  # noqa: E402
from tests.test_bot import FakeTelegram  # noqa: E402

TOKEN = "1:T"
MANAGER, BARISTA = 300, 200
GROUP = -1001
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8cfc0f01f0005000201e2b3a5d80000000049454e44ae426082"
)


def init_data(uid: int) -> str:
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "first_name": "x"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def stub(uid: int, start: str = "") -> str:
    return f"""
window.Telegram = {{WebApp: {{
  initData: {json.dumps(init_data(uid))}, initDataUnsafe: {{start_param: {json.dumps(start)}}},
  ready() {{}}, expand() {{}},
  BackButton: {{show() {{}}, hide() {{}}, onClick() {{}}}},
  HapticFeedback: {{notificationOccurred() {{}}}},
  showAlert(t, cb) {{ window.__alerts = (window.__alerts || []).concat(t); cb && cb(); }},
  showConfirm(t, cb) {{ cb(true); }},
}}}};
"""


async def main():
    tmp = tempfile.mkdtemp()
    conn = db.connect(str(Path(tmp) / "t.db"))
    with conn:
        for uid, name, role in ((MANAGER, "Управляющий", "setter"), (BARISTA, "Бариста", "executor")):
            conn.execute("INSERT INTO users (id, name, role, state, created_at) VALUES (?, ?, ?, 'active', '')",
                         (uid, name, role))
    settings.set_value(conn, "group_chat_id", str(GROUP))
    tg = FakeTelegram()
    cfg = Config(token=TOKEN, db_path="", host="127.0.0.1", port=0, admin_id=None,
                 webapp_url="https://x/tasks/", webapp_name="tasks", backup_dir=tmp)
    ctx = Ctx(conn=conn, bot=Bot(TOKEN, session=tg), cfg=cfg, bot_username="test_bot")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(web.create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    base = f"http://127.0.0.1:{port}/"

    failures = []

    def check(name, got, want):
        ok = got == want
        print(("OK  " if ok else "FAIL"), name, "→", got, "" if ok else f"(ожидалось {want})")
        if not ok:
            failures.append(name)

    async def open_as(browser, uid, start="", query=""):
        page = await browser.new_page(viewport={"width": 390, "height": 844})
        await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="text/javascript"))
        await page.add_init_script(stub(uid, start))
        await page.goto(base + query)
        await page.wait_for_function("typeof ME !== 'undefined' && ME !== null")
        return page

    async def title_has(page, text):
        await page.wait_for_function(
            "t => (document.querySelector('#view h2') || {}).textContent?.includes(t)", arg=text)

    def private_app_links(uid):
        return [b.web_app.url for m in tg.calls if type(m).__name__ == "SendMessage" and m.chat_id == uid
                for row in (m.reply_markup.inline_keyboard if m.reply_markup else []) for b in row]

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")

        # --- постановщик ставит публичную задачу формой ---------------------
        page = await open_as(browser, MANAGER)
        picker_now = (datetime.now(settings.tz(conn)) + timedelta(days=1)).replace(
            hour=23, minute=30, second=0, microsecond=0)
        picker_due = (picker_now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        await page.clock.set_fixed_time(picker_now)
        await page.click("#new")
        check("новая задача: срок через час с переходом через полночь",
              await page.input_value("#new-form [name=due]"), picker_due)
        await page.fill("#new-form [name=text]", "Протереть витрину")
        await page.select_option("#new-form [name=executor]", str(BARISTA))
        await page.get_by_role("button", name="Завтра 10:00", exact=True).click()
        await page.check("#new-form [name=public]")
        await page.click("#new-form [type=submit]")
        await title_has(page, "Новая")
        t = conn.execute("SELECT * FROM tasks").fetchone()
        check("задача создана формой", (t["text"], t["executor_id"], t["public"]), ("Протереть витрину", BARISTA, 1))
        group_link = f"https://t.me/test_bot/tasks?startapp=task_{t['id']}"
        private_link = f"{cfg.webapp_url}?task={t['id']}"
        cards = [m for m, c, x in tg.sent if c == GROUP and m == "SendMessage"]
        check("в группе одна карточка", len(cards), 1)
        notification_links = private_app_links(BARISTA)
        check("исполнителю — кнопка Mini App для нужной задачи", notification_links, [private_link])
        await page.click("[data-act=reschedule]")
        check("перенос: старт через час", await page.input_value("#ask [name=due]"), picker_due)
        await page.close()

        # --- исполнитель открывает по ссылке, принимает, закрывает с фото -----
        page = await open_as(browser, BARISTA, start=f"task_{t['id']}")
        await title_has(page, f"#{t['id']}")
        check("ссылка startapp открыла задачу", await page.text_content("#view h2"), f"#{t['id']} · Новая ")
        await page.close()
        page = await open_as(browser, BARISTA, query="?" + urlsplit(notification_links[0]).query)
        await title_has(page, f"#{t['id']}")
        check("кнопка из личного уведомления открыла задачу", await page.text_content("#view h2"),
              f"#{t['id']} · Новая ")
        await page.clock.set_fixed_time(picker_now)
        await page.click("[data-act=request_due]")
        check("запрос переноса: старт через час", await page.input_value("#ask [name=due]"), picker_due)
        await page.click("#ask [data-close]")
        await page.click("[data-act=accept]")
        await title_has(page, "Принята")
        await page.click("[data-act=done]")
        await page.set_input_files("#report [name=files]",
                                   files=[{"name": "чек.png", "mimeType": "image/png", "buffer": PNG}])
        await page.wait_for_function("document.querySelector('#files')?.textContent.includes('готово')")
        await page.fill("#report [name=text]", "Витрина чистая")
        await page.click("#report [type=submit]")
        await title_has(page, "Выполнена")
        t = conn.execute("SELECT * FROM tasks").fetchone()
        check("закрыта с отчётом", (t["status"], t["resolution"]), ("done", "Витрина чистая"))
        check("фото в отчёте", [a["kind"] for a in conn.execute("SELECT kind FROM attachments")], ["photo"])
        check("постановщику — фото отчёта", any(m == "SendPhoto" and c == MANAGER for m, c, _ in tg.sent), True)
        await page.close()

        # --- текст из лички бота: кнопки «Задача» / «Список» (03.11.2026) ------
        text = "Закупка:\n- молоко 6 л\n- сахар"
        iid = inbox.save(conn, MANAGER, text, "Переслано от Повар")
        page = await open_as(browser, MANAGER, query=f"?inbox={iid}&as=task")
        await title_has(page, "Новая задача")
        check("форма задачи заполнена текстом", await page.input_value("#new-form [name=text]"), text)
        check("видно, откуда текст", "Переслано от Повар" in await page.text_content("#view"), True)
        await page.click("#new-form [type=submit]")  # «Себе» по умолчанию
        await title_has(page, "Принята")
        last = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchone()
        check("задача из пересланного", (last["text"], last["source"]), (text, "forward"))
        await page.close()

        page = await open_as(browser, MANAGER, query=f"?inbox={iid}&as=list")
        await title_has(page, "Новый чек-лист")
        check("использованная заготовка — пустая форма и пояснение",
              ("уже использован" in await page.text_content("#view"), await page.text_content("#cl-draft")),
              (True, ""))
        await page.close()

        iid = inbox.save(conn, MANAGER, text, None)
        page = await open_as(browser, MANAGER, query=f"?inbox={iid}&as=list")
        await title_has(page, "Новый чек-лист")
        check("название из первой строки", await page.input_value("#cl-new [name=cl_title]"), "Закупка")
        check("пункты из строк", await page.eval_on_selector_all(
            "#cl-draft li", "els => els.map(e => e.firstChild.textContent.trim())"), ["молоко 6 л", "сахар"])
        await page.click("#cl-new [type=submit]")
        await page.wait_for_function("!document.querySelector('#cl-new')")
        c = conn.execute("SELECT * FROM checklists").fetchone()
        items = [r["text"] for r in conn.execute("SELECT text FROM checklist_items ORDER BY position")]
        check("чек-лист создан", (c["title"], items), ("Закупка", ["молоко 6 л", "сахар"]))
        check("заготовок не осталось", conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 0)
        await page.close()
        page = await open_as(browser, MANAGER)
        await page.click("#new")
        form = page.locator("#new-form")
        await form.locator("[name=text]").fill("Оплатить интернет")
        await form.locator("[name=due]").fill("2032-01-31T18:00")
        await form.locator("[name=frequency]").select_option("monthly")
        check("предпросмотр ежемесячного повтора", "29.02.2032 18:00" in
              await form.locator("[data-preview]").inner_text(), True)
        await form.locator("[type=submit]").click()
        await title_has(page, "Расписание задачи")
        await page.reload()
        await page.click("#schedules")
        await page.get_by_role("button", name="Оплатить интернет", exact=False).click()
        await page.click("#repeat-edit")
        await page.locator("#repeat-form [name=due]").fill("2032-02-08T10:00")
        await page.locator("#repeat-form .main").click()
        await page.get_by_text("Ближайший срок: 08.02.2032 10:00").wait_for()
        await page.click("#repeat-stop")
        await page.get_by_text("Повтор остановлен").wait_for()
        await page.close()
        await browser.close()

    group = [m for m in tg.calls if getattr(m, "chat_id", None) == GROUP]
    check("в группе после постановки — только правки той же карточки",
          {(type(m).__name__, m.message_id) for m in group[1:]}, {("EditMessageText", t["card_message_id"])})
    check("у карточки нет кнопок действий",
          {b.callback_data for m in group for row in m.reply_markup.inline_keyboard for b in row}, {None})
    check("в личках ничего не правилось и не удалялось",
          [m for m in tg.calls if type(m).__name__ in ("EditMessageText", "EditMessageReplyMarkup", "DeleteMessage")
           and m.chat_id > 0], [])
    check("у групповой карточки сохраняется прямая ссылка",
          {b.url for m in group for row in m.reply_markup.inline_keyboard for b in row}, {group_link})
    check("каждое личное уведомление — с кнопкой Mini App",
          set(private_app_links(MANAGER) + private_app_links(BARISTA)), {private_link})

    server.should_exit = True
    await serving
    await ctx.bot.session.close()
    print("\nИтог:", "все сценарии прошли" if not failures else f"провалено {len(failures)}: {failures}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
