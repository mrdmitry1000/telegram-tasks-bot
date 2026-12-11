"""Микрокоманда задачи сквозь страницу и настоящий сервер: постановка с двумя
соисполнителями, принятие, обсуждение, «моя часть готова», закрытие с предупреждением.

Не входит в unittest: нужен Google Chrome. Запуск из tasks/:

    uvx --with playwright --with-requirements requirements.txt python tests/browser_team.py [папка_для_снимков]

Снимки экранов (390×844, как телефон) и тексты уведомлений бота складываются
в папку (по умолчанию /tmp/team-ui) — по ним смотрят интерфейс до выкатки.
"""

import asyncio
import hashlib
import hmac
import json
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

from datetime import timedelta  # noqa: E402

from app import db, service, settings, web  # noqa: E402
from app.bot.common import Ctx  # noqa: E402
from app.config import Config  # noqa: E402
from app.timeutil import now  # noqa: E402
from tests.test_bot import FakeTelegram  # noqa: E402

TOKEN = "1:T"
MANAGER, BARISTA, COOK, CASHIER, DIRECTOR = 300, 200, 400, 500, 100
NAMES = {MANAGER: "Управляющий", BARISTA: "Бариста", COOK: "Повар", CASHIER: "Кассир", DIRECTOR: "Директор"}
GROUP = -1001
SHOTS = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/team-ui")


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
  showConfirm(t, cb) {{ window.__confirms = (window.__confirms || []).concat(t); cb(true); }},
}}}};
"""


async def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp()
    conn = db.connect(str(Path(tmp) / "t.db"))
    with conn:
        for uid, role in ((MANAGER, "setter"), (BARISTA, "executor"), (COOK, "executor"), (CASHIER, "executor"),
                          (DIRECTOR, "director")):
            conn.execute("INSERT INTO users (id, name, role, state, created_at) VALUES (?, ?, ?, 'active', '')",
                         (uid, NAMES[uid], role))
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

    async def open_as(browser, uid, start=""):
        page = await browser.new_page(viewport={"width": 390, "height": 844})
        await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="text/javascript"))
        await page.add_init_script(stub(uid, start))
        await page.goto(base)
        await page.wait_for_function("typeof ME !== 'undefined' && ME !== null")
        return page

    async def shot(page, name):
        await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)

    async def view_has(page, text):
        await page.wait_for_function("t => document.querySelector('#view').textContent.includes(t)", arg=text)

    async def say(page, text):
        await page.fill("#comment-form [name=text]", text)
        await page.click("#comment-form [type=submit]")
        await view_has(page, text)

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")

        # --- постановщик: форма с двумя соисполнителями ---------------------
        page = await open_as(browser, MANAGER)
        await page.click("#new")
        await page.fill("#new-form [name=text]", "Разобрать склад и расставить поставку по полкам")
        await page.select_option("#new-form [name=executor]", str(BARISTA))
        check("второй выбор соисполнителя скрыт, пока нет первого", await page.is_hidden("#new-form [name=co2]"), True)
        await page.select_option("#new-form [name=co1]", str(COOK))
        check("второй выбор появился", await page.is_visible("#new-form [name=co2]"), True)
        await page.select_option("#new-form [name=co2]", str(CASHIER))

        # Выбранный исполнитель пропадает из списков соисполнителей; если он уже там стоял,
        # выбор снимается, а второй соисполнитель переезжает на первое место.
        async def new_form_state():
            return await page.evaluate("""() => {
                const f = document.querySelector('#new-form');
                const ids = (s) => [...s.options].map((o) => o.value).filter(Boolean).map(Number);
                return {co1: f.co1.value, co2: f.co2.value, co2Hidden: f.co2.hidden,
                        co1Has: ids(f.co1), co2Has: ids(f.co2)};
            }""")

        await page.select_option("#new-form [name=executor]", str(COOK))
        st = await new_form_state()
        check("исполнитель, ставший соисполнителем, снят с первого места, второй переехал",
              (st["co1"], st["co2"], st["co2Hidden"]), (str(CASHIER), "", False))
        check("исполнителя нет в списках соисполнителей",
              COOK in st["co1Has"] or COOK in st["co2Has"], False)
        await page.select_option("#new-form [name=executor]", str(CASHIER))
        st = await new_form_state()
        check("выбор снят и у единственного соисполнителя, второе поле спрятано",
              (st["co1"], st["co2"], st["co2Hidden"]), ("", "", True))
        await page.select_option("#new-form [name=executor]", str(BARISTA))
        st = await new_form_state()
        check("после смены исполнителя прежний возвращается в списки",
              COOK in st["co1Has"] and CASHIER in st["co1Has"] and BARISTA not in st["co1Has"], True)
        await page.select_option("#new-form [name=co1]", str(COOK))
        await page.select_option("#new-form [name=co2]", str(CASHIER))

        await page.check("#new-form [name=public]")
        await shot(page, "1-форма-постановки")
        await page.click("#new-form [type=submit]")
        await view_has(page, "Соисполнители")
        tid = conn.execute("SELECT id FROM tasks").fetchone()[0]
        check("в базе два соисполнителя в состоянии «ждёт»",
              [(m["user_id"], m["state"]) for m in conn.execute("SELECT * FROM task_members ORDER BY rowid")],
              [(COOK, "new"), (CASHIER, "new")])
        await shot(page, "2-карточка-постановщика")
        await page.close()

        # --- соисполнитель: принимает участие и пишет в обсуждение ----------
        cook = await open_as(browser, COOK, start=f"task_{tid}")
        await view_has(cook, f"#{tid}")
        check("у соисполнителя нет кнопок ответственного",
              await cook.eval_on_selector_all("[data-act]", "els => els.map(e => e.dataset.act)"),
              ["co_accept"])
        await shot(cook, "3-карточка-соисполнителя-до-принятия")
        await cook.click("[data-act=co_accept]")
        await view_has(cook, "в работе")
        await say(cook, "Нужен ключ от склада — у кого он?")

        # --- ответственный: принимает, отвечает ----------------------------
        barista = await open_as(browser, BARISTA, start=f"task_{tid}")
        await view_has(barista, f"#{tid}")
        await barista.click("[data-act=accept]")
        await view_has(barista, "Принята")
        await say(barista, "Ключ у меня, заберёте утром у кассы.")

        # --- соисполнитель отмечает свою часть -----------------------------
        await cook.reload()
        await cook.wait_for_function("typeof ME !== 'undefined' && ME !== null")
        await cook.wait_for_function("document.querySelector('#view h2')")
        await cook.click("[data-act=co_done]")
        await cook.fill("#ask [name=value]", "Верхние полки разобрал, коробки подписал")
        await shot(cook, "4-моя-часть-готова")
        await cook.click("#ask [type=submit]")
        await view_has(cook, "часть готова")
        await shot(cook, "5-карточка-соисполнителя-часть-готова")
        check("состояние соисполнителя в базе",
              {m["user_id"]: m["state"] for m in conn.execute("SELECT * FROM task_members")},
              {COOK: "done", CASHIER: "new"})

        # --- ответственный видит всю картину и закрывает с предупреждением --
        await barista.reload()
        await barista.wait_for_function("typeof ME !== 'undefined' && ME !== null")
        await barista.wait_for_function("document.querySelector('#view h2')")
        await shot(barista, "6-карточка-ответственного")
        await barista.click("[data-act=done]")
        await barista.fill("#report [name=text]", "Склад разобран, поставка на полках")
        await shot(barista, "7-закрытие-отчёт")
        await barista.click("#report [type=submit]")
        await view_has(barista, "Выполнена")
        asked = await barista.evaluate("window.__confirms || []")
        check("перед закрытием предупредили о Кассире", [("Кассир" in t) for t in asked], [True])
        await shot(barista, "8-закрыта")
        check("задача закрыта", conn.execute("SELECT status FROM tasks").fetchone()[0], "done")

        # --- управляющий: состав команды и список --------------------------
        manager = await open_as(browser, MANAGER)
        await manager.select_option("#f-status", "all")  # задача уже закрыта
        await manager.wait_for_selector(".row")
        await shot(manager, "9-список")
        check("в списке виден счётчик команды", "+2" in await manager.text_content(".row"), True)
        await manager.close()

        # состав меняют только в открытой задаче — поставим вторую и покажем панель
        manager = await open_as(browser, MANAGER)
        await manager.click("#new")
        await manager.fill("#new-form [name=text]", "Заказать молоко")
        await manager.select_option("#new-form [name=executor]", str(BARISTA))
        await manager.select_option("#new-form [name=co1]", str(COOK))
        await manager.click("#new-form [type=submit]")
        await view_has(manager, "Соисполнители")
        await manager.click("[data-act=team]")
        await manager.wait_for_selector("#ask")
        await shot(manager, "10-состав-команды")
        await manager.select_option("#ask [name=co2]", str(CASHIER))
        await manager.click("#ask [type=submit]")
        await view_has(manager, "Кассир")
        check("состав изменён", conn.execute(
            "SELECT COUNT(*) FROM task_members WHERE task_id = 2").fetchone()[0], 2)
        await manager.close()

        # --- панель «Состав команды» не теряет участников --------------------
        user = lambda uid: service.get_user(conn, uid)
        due = now() + timedelta(days=1)

        def team_states(task_id):
            return {m["user_id"]: m["state"] for m in service.get_task(conn, task_id)["members"]}

        async def team_panel(uid, task_id):
            page = await open_as(browser, uid, start=f"task_{task_id}")
            await page.click("[data-act=team]")
            await page.wait_for_selector("#ask")
            return page

        async def selects(page):
            return await page.evaluate("""() => ({
              first: document.querySelector('#ask [name=co1]').value,
              second: document.querySelector('#ask [name=co2]').value,
              secondHidden: document.querySelector('#ask [name=co2]').hidden})""")

        # Дефект 1: исполнитель-автор не вправе заново позвать постановщика, но директор его позвал.
        a = service.create_task(conn, user(COOK), user(BARISTA), "Состав, добавленный директором", due,
                                public=False, source="private")
        service.set_team(conn, user(DIRECTOR), a["id"], [CASHIER, MANAGER])
        service.co_accept(conn, user(MANAGER), a["id"])
        service.co_accept(conn, user(CASHIER), a["id"])
        service.co_done(conn, user(CASHIER), a["id"], None)
        page = await team_panel(COOK, a["id"])
        check("форма показывает обоих, даже постановщика, которого автору не назначить",
              await selects(page), {"first": str(CASHIER), "second": str(MANAGER), "secondHidden": False})
        await shot(page, "11-состав-с-постановщиком-от-директора")
        await page.click("#ask [type=submit]")
        await page.wait_for_function("(window.__alerts || []).length > 0")
        check("без правок — «Состав не изменился», участники и состояния на месте",
              ((await page.evaluate("window.__alerts"))[-1], team_states(a["id"])),
              ("Состав не изменился.", {CASHIER: "done", MANAGER: "accepted"}))
        # Дефект 2: убрали первого — второй переезжает на его место и не пропадает.
        await page.select_option("#ask [name=co1]", "")
        check("второй участник занял первое поле",
              await selects(page), {"first": str(MANAGER), "second": "", "secondHidden": False})
        await shot(page, "12-убрали-первого-второй-на-месте")
        await page.click("#ask [type=submit]")
        await page.wait_for_selector(".saved")
        check("убран только первый, у второго то же состояние", team_states(a["id"]), {MANAGER: "accepted"})
        await page.close()

        # То же, когда оба — назначаемые, и убирают первого.
        b = service.create_task(conn, user(MANAGER), user(BARISTA), "Убрать только первого", due,
                                public=False, source="private", co_executors=[user(COOK), user(CASHIER)])
        service.co_accept(conn, user(CASHIER), b["id"])
        page = await team_panel(MANAGER, b["id"])
        await page.select_option("#ask [name=co1]", "")
        check("второй стал первым", await selects(page),
              {"first": str(CASHIER), "second": "", "secondHidden": False})
        await page.click("#ask [type=submit]")
        await page.wait_for_selector(".saved")
        check("в базе остался второй с состоянием «в работе»", team_states(b["id"]), {CASHIER: "accepted"})
        await page.close()

        # Очистили единственного — поле второго прячется, команда пуста.
        page = await team_panel(MANAGER, b["id"])
        await page.select_option("#ask [name=co1]", "")
        check("единственного убрали — второго поля нет", await selects(page),
              {"first": "", "second": "", "secondHidden": True})
        await page.close()
        await browser.close()

    # Что увидели в личке бота: два соисполнителя, ответственный и автор.
    lines = []
    for method, chat_id, text in tg.sent:
        if chat_id and chat_id > 0 and method == "SendMessage":
            lines.append(f"── {NAMES.get(chat_id, chat_id)} ──\n{text}\n")
    (SHOTS / "уведомления-бота.txt").write_text("\n".join(lines), encoding="utf-8")
    group = [text for method, chat_id, text in tg.sent if chat_id == GROUP and method == "SendMessage"]
    (SHOTS / "карточка-в-группе.txt").write_text("\n\n".join(group), encoding="utf-8")

    check("о своих действиях не уведомляли",
          [m for m, c, t in tg.sent if c == COOK and "Повар" in t and "принял участие" in t], [])

    server.should_exit = True
    await serving
    await ctx.bot.session.close()
    print(f"\nСнимки: {SHOTS}")
    print("Итог:", "все сценарии прошли" if not failures else f"провалено {len(failures)}: {failures}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
