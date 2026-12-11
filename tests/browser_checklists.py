"""Чек-листы сквозь страницу и настоящий сервер (11.10.2026).

Не входит в unittest: нужен Google Chrome. Запуск из tasks/:

    uvx --with playwright --with-requirements requirements.txt python tests/browser_checklists.py

Поднимается настоящий Mini App (FastAPI, SQLite во временной папке),
страница открывается в Chrome с подписанной initData. Подменён только
Telegram: уведомления копятся в заглушке (tests/test_bot.FakeTelegram).
"""

import asyncio
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).parent.parent))

import uvicorn  # noqa: E402
from aiogram import Bot  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402

from app import db, web  # noqa: E402
from app.bot.common import Ctx  # noqa: E402
from app.config import Config  # noqa: E402
from tests.test_bot import FakeTelegram  # noqa: E402

TOKEN = "1:T"
AUTHOR, BUYER, OTHER = 300, 200, 400


def init_data(uid: int) -> str:
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "first_name": "x"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def stub(uid: int) -> str:
    return f"""
window.Telegram = {{WebApp: {{
  initData: {json.dumps(init_data(uid))}, initDataUnsafe: {{}}, ready() {{}}, expand() {{}},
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
        for uid, name, role in ((AUTHOR, "Управляющий", "setter"), (BUYER, "Бариста", "executor"),
                                (OTHER, "Повар", "executor")):
            conn.execute("INSERT INTO users (id, name, role, state, created_at) VALUES (?, ?, ?, 'active', '')",
                         (uid, name, role))
    tg = FakeTelegram()
    cfg = Config(token=TOKEN, db_path="", host="127.0.0.1", port=0, admin_id=None,
                 webapp_url="https://x/tasks/", webapp_name=None, backup_dir=tmp)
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

    async def open_as(browser, uid):
        page = await browser.new_page(viewport={"width": 390, "height": 844})
        await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="text/javascript"))
        await page.add_init_script(stub(uid))
        await page.goto(base)
        await page.wait_for_function("typeof ME !== 'undefined' && ME !== null")
        return page

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")

        # --- автор создаёт чек-лист -----------------------------------------
        page = await open_as(browser, AUTHOR)
        await page.click("[data-tab=checklists]")
        await page.click("#new")
        await page.fill("[name=cl_title]", "Закупка 11.10")
        await page.fill("#cl-item", "молоко 6 л")
        await page.press("#cl-item", "Enter")
        # Вставка готового списка — по пункту в строке.
        await page.evaluate("""() => {
            const dt = new DataTransfer(); dt.setData('text', 'лимоны\\nстаканы 300 мл\\n');
            document.querySelector('#cl-item').dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt}));
        }""")
        check("пункты набраны", await page.eval_on_selector_all("#cl-draft li", "els => els.length"), 3)
        await page.select_option("[name=assignee]", str(BUYER))
        await page.click("#cl-new [type=submit]")
        await page.wait_for_selector(".cl-list")
        texts = await page.eval_on_selector_all(".cl-text > span", "els => els.map(e => e.textContent)")
        check("чек-лист создан", texts, ["молоко 6 л", "лимоны", "стаканы 300 мл"])
        sent = [t for m, c, t in tg.sent if c == BUYER]
        check("назначенному — уведомление «создан»", len(sent) == 1 and "Закупка 11.10" in sent[0], True)
        cl_id = conn.execute("SELECT id FROM checklists").fetchone()["id"]
        # Вариант А: в строке только ☐ и текст, действия — в панелях.
        check("в строке пункта нет кнопок действий",
              await page.locator(".cl-item button:not(.cl-mark)").count(), 0)
        check("текст пункта 15 px",
              await page.locator(".cl-text").first.evaluate("e => getComputedStyle(e).fontSize"), "15px")
        await page.click("[data-cl-menu]")
        menu = await page.eval_on_selector_all(".sheet .btn", "els => els.map(e => e.textContent.trim())")
        check("меню автора", menu, ["✏️ Название", "👥 Сделать публичным", "🗑 Удалить чек-лист", "Отмена"])
        await page.click("[data-cl-rename]")
        check("панель закрылась после выбора", await page.locator(".sheet-back").count(), 0)
        await page.fill("#cl-ask [name=value]", "Закупка 11.10")
        await page.click("#cl-ask [type=submit]")
        await page.wait_for_timeout(300)
        await page.close()

        # --- назначенный отмечает ------------------------------------------
        page = await open_as(browser, BUYER)
        await page.evaluate(f"setTab('checklists'); openChecklist({cl_id})")
        await page.wait_for_selector(".cl-list")
        check("«Готово» неактивна, пока не всё отмечено", await page.is_disabled("[data-cl-close]"), True)

        requests = []
        page.on("request", lambda r: requests.append(r.url) if "/items/" in r.url else None)
        first = page.locator(".cl-item").first
        await page.evaluate("""() => { const b = document.querySelector('[data-cl-toggle]'); b.click(); b.click(); }""")
        await page.wait_for_timeout(400)
        check("двойной тап — один запрос", len(requests), 1)
        last = page.locator(".cl-item").last
        check("выполненный пункт ушёл вниз", await last.locator(".cl-text > span").inner_text(), "молоко 6 л")
        style = await last.locator(".cl-text > span").evaluate(
            "e => getComputedStyle(e).textDecorationLine + ' ' + getComputedStyle(e).color")
        check("выполненный перечёркнут и цветной", style, "line-through rgb(46, 158, 91)")

        check("у назначенного нет «⋯»", await page.locator("[data-cl-menu]").count(), 0)
        if os.environ.get("SHOT"):  # снимки экрана для глаз: SHOT=папка
            await page.screenshot(path=f"{os.environ['SHOT']}/card.png")
        # «лимоны» — нажатие на текст открывает панель пункта; у назначенного в ней только «Не сделано».
        await first.locator(".cl-text").click()
        acts = await page.eval_on_selector_all(".sheet .btn", "els => els.map(e => e.textContent.trim())")
        check("панель пункта у назначенного", acts, ["⊘ Не сделано", "Отмена"])
        await page.mouse.click(195, 60)                                   # мимо панели — закрыть
        check("мимо панели — закрылась", await page.locator(".sheet-back").count(), 0)
        await first.locator(".cl-text").click()
        if os.environ.get("SHOT"):
            await page.screenshot(path=f"{os.environ['SHOT']}/sheet.png")
        await page.click(".sheet [data-cl-skip]")
        await page.fill("#cl-ask [name=value]", "нет в наличии")
        await page.click("#cl-ask [type=submit]")
        await page.wait_for_timeout(300)
        await page.locator(".cl-item.todo [data-cl-toggle]").first.click()
        await page.wait_for_timeout(300)
        check("«Готово» активна, когда всё отмечено", await page.is_enabled("[data-cl-close]"), True)
        order = await page.eval_on_selector_all(".cl-item", "els => els.map(e => e.className.split(' ')[1])")
        check("порядок: не сделано, затем выполненные", order, ["skipped", "done", "done"])
        await page.click("[data-cl-close]")
        await page.wait_for_selector(".saved")
        done = [t for m, c, t in tg.sent if c == AUTHOR and "выполнен" in t]
        check("автору — «выполнен» с пропуском",
              len(done) == 1 and "сделано 2 из 3" in done[0] and "лимоны — нет в наличии" in done[0], True)
        check("выполненный — только чтение", await page.locator("[data-cl-toggle]:enabled").count(), 0)
        await page.close()

        # --- посторонний не видит личный ------------------------------------
        page = await open_as(browser, OTHER)
        await page.click("[data-tab=checklists]")
        await page.select_option("#c-status", "all")
        await page.wait_for_timeout(400)
        check("посторонний не видит личный", await page.locator("[data-cl]").count(), 0)
        await page.close()

        # --- список у автора: выполненные ----------------------------------
        page = await open_as(browser, AUTHOR)
        await page.click("[data-tab=checklists]")
        await page.select_option("#c-status", "done")
        await page.wait_for_timeout(400)
        rows = await page.eval_on_selector_all("[data-cl]", "els => els.map(e => e.innerText)")
        check("в списке выполненных", len(rows) == 1 and "✅ выполнен" in rows[0] and "Закупка 11.10" in rows[0], True)
        check("период и исполнитель скрыты на вкладке",
              await page.evaluate("[...document.querySelectorAll('.period, #f-executor')].every(e => e.hidden)"), True)
        await page.close()
        await browser.close()

    server.should_exit = True
    await serving
    await ctx.bot.session.close()
    print("\nИтог:", "все сценарии прошли" if not failures else f"провалено {len(failures)}: {failures}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
