"""Список, сводка и карточка Mini App в настоящем браузере (09.10.2026).

Не входит в unittest: нужен установленный Google Chrome. Запуск из tasks/:

    uvx --with playwright python tests/browser_list.py [файл страницы]

Telegram подменён, API отвечает из кода ниже с задержками, которыми
управляет сценарий. Сценарии: гонка фильтров, двойной тап «Показать ещё»,
ошибка загрузки фото, «Прислать в чат» для документа, подписи периода,
сохранение размера текста и фильтров, расположение действий в карточке.
"""

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import async_playwright

PAGE = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent / "app" / "static" / "index.html").read_text()
BASE = "http://app.test/tasks/"

TELEGRAM_STUB = """
window.Telegram = {WebApp: {
  initData: "test", initDataUnsafe: {}, ready() {}, expand() {},
  BackButton: {show() {}, hide() {}, onClick(handler) { window.telegramBack = handler; }},
  HapticFeedback: {notificationOccurred() {}},
  showAlert(t, cb) { cb && cb(); }, showConfirm(t, cb) { cb(true); },
}};
"""


def row(tid, text):
    return {"id": tid, "text": text, "status": "accepted", "status_name": "Принята", "public": True,
            "author_id": 1, "executor_id": 1, "author": "A", "executor": "A",
            "due_at": "2030-01-01T10:00:00Z", "created_at": "2026-10-01T10:00:00Z", "closed_at": None,
            "overdue": False}


def card(tid, files):
    return {**row(tid, f"Задача {tid}"), "can": [], "resolution": None, "horizontal": False,
            "requested_due_at": None, "events": [], "files": files}


class Api:
    def __init__(self):
        self.list_delay = {}      # status → задержка ответа списка
        self.more_delay = 0.0
        self.first_rows = 1      # строк на первой странице; 200 — появится «Показать ещё»
        self.list_fail = set()   # статусы, на которые список отвечает 500
        self.send_fails = False  # /send отвечает ошибкой (Telegram не доставил)
        self.sent_files = []
        self.list_calls = []
        self.user = {"id": 1, "name": "A", "role": "director", "tz": "Asia/Tbilisi"}
        self.users = [{"id": 1, "name": "A", "assignable": True}]

    async def handle(self, route):
        url = urlparse(route.request.url)
        path = url.path.removeprefix("/tasks/")
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        status, body = 200, None
        if path == "":
            return await route.fulfill(body=PAGE, content_type="text/html")
        if path == "api/me":
            body = self.user
        elif path == "api/users":
            body = self.users
        elif path == "api/tasks":
            self.list_calls.append(q)
            offset = int(q.get("offset", "0"))
            if offset:
                await asyncio.sleep(self.more_delay)
                body = [row(10_000 + i, "ещё") for i in range(5)]
            else:
                st = q.get("status", "all")
                await asyncio.sleep(self.list_delay.get(st, 0))
                if st in self.list_fail:
                    return await route.fulfill(status=500, body=json.dumps({"detail": "старый сбой"}),
                                               content_type="application/json")
                body = [row(i + 1, f"{st}-{i}") for i in range(self.first_rows)]
        elif path == "api/summary":
            body = []
        elif path.startswith("api/files/") and path.endswith("/send"):
            if self.send_fails:
                status, body = 502, {"detail": "Не удалось отправить файл в чат"}
            else:
                self.sent_files.append(int(path.split("/")[2]))
                body = {"ok": True}
        elif path.startswith("api/files/"):
            status, body = 500, {"detail": "Telegram не отдал файл"}
        elif path.startswith("api/tasks/"):
            tid = int(path.split("/")[2])
            body = card(tid, [{"id": 7, "kind": "photo", "name": None},
                              {"id": 8, "kind": "document", "name": "акт.pdf"}])
        return await route.fulfill(status=status, body=json.dumps(body), content_type="application/json")


async def main():
    failures = []

    def check(name, got, want):
        ok = got == want
        print(("OK  " if ok else "FAIL"), name, "→", got, "" if ok else f"(ожидалось {want})")
        if not ok:
            failures.append(name)

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")
        for scenario in ("filter_race", "stale_error", "double_more", "photo_error", "send_document",
                         "send_failure", "period_labels", "text_size", "task_actions", "saved_filters"):
            api = Api()
            if scenario == "saved_filters":
                api.users.append({"id": 2, "name": "Б", "assignable": True})
            page = await browser.new_page()
            await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="text/javascript"))
            await page.route(f"{BASE}**", api.handle)
            await page.add_init_script(TELEGRAM_STUB)
            await page.goto(BASE)
            await page.wait_for_function("typeof ME !== 'undefined' && ME !== null")
            await page.wait_for_timeout(100)

            if scenario == "filter_race":
                api.list_delay = {"open": 0.5, "all": 0.0}
                await page.evaluate("""() => {
                    const s = document.querySelector('#f-status');
                    s.value = 'open'; loadTasks();
                    s.value = 'all'; loadTasks();
                }""")
                await page.wait_for_timeout(800)
                texts = await page.eval_on_selector_all("#tasks .row .text", "els => els.map(e => e.textContent)")
                check("гонка фильтров: виден ответ последнего запроса", texts, ["all-0"])

            elif scenario == "stale_error":
                # Старый запрос упал ПОСЛЕ успешного нового: его ошибка не должна всплыть.
                api.list_delay = {"open": 0.5, "all": 0.0}
                api.list_fail = {"open"}
                await page.evaluate("""() => {
                    const s = document.querySelector('#f-status');
                    s.value = 'open'; reload();
                    s.value = 'all'; reload();
                }""")
                await page.wait_for_timeout(800)
                texts = await page.eval_on_selector_all("#tasks .row .text", "els => els.map(e => e.textContent)")
                check("устаревшая ошибка: данные нового запроса", texts, ["all-0"])
                check("устаревшая ошибка: не показана", await page.evaluate("document.querySelector('#error').hidden"),
                      True)

            elif scenario == "double_more":
                api.more_delay = 0.3
                api.first_rows = 200
                await page.evaluate("loadTasks()")
                await page.wait_for_timeout(200)
                await page.evaluate("""() => {
                    const b = document.querySelector('#tasks .more');
                    b.click(); b.click();
                }""")
                await page.wait_for_timeout(700)
                n = await page.eval_on_selector_all("#tasks .row", "els => els.length")
                check("двойной тап «Показать ещё»: страница добавлена один раз", n, 205)
                err = await page.evaluate("document.querySelector('#error').hidden")
                check("двойной тап «Показать ещё»: без ошибки на экране", err, True)

            elif scenario == "photo_error":
                await page.evaluate("openTask(5)")
                await page.wait_for_timeout(300)
                txt = await page.inner_text("#photos")
                check("ошибка фото показана", "Фото не загрузилось" in txt, True)

            elif scenario == "send_document":
                await page.evaluate("openTask(5)")
                await page.wait_for_timeout(200)
                button = page.locator("[data-send]")
                check("у документа есть «Прислать в чат»", await button.count(), 1)
                if await button.count():
                    await button.click()
                    await page.wait_for_timeout(200)
                    check("файл запрошен в чат", api.sent_files, [8])
                    check("кнопка подтверждает отправку", "Отправлено" in await button.inner_text(), True)

            elif scenario == "send_failure":
                api.send_fails = True
                await page.evaluate("openTask(5)")
                await page.wait_for_timeout(200)
                button = page.locator("[data-send]")
                await button.click()
                await page.wait_for_timeout(200)
                check("сбой отправки: нет ложного «Отправлено»", "Отправлено" in await button.inner_text(), False)
                check("сбой отправки: кнопка снова активна", await button.is_enabled(), True)

            elif scenario == "period_labels":
                labels = await page.eval_on_selector_all(".period", "els => els.map(e => e.textContent.trim())")
                check("подписи периода видны", labels, ["с", "по"])

            elif scenario == "text_size":
                await page.set_viewport_size({"width": 320, "height": 780})
                settings = page.get_by_role("dialog", name="Размер текста")
                await page.get_by_role("button", name="Размер текста").click()
                await settings.get_by_role("radio", name="Очень крупный (200%)").check()
                check("крупный текст применяется сразу",
                      await page.evaluate("getComputedStyle(document.body).fontSize"), "34px")
                await settings.get_by_role("button", name="Готово").click()
                await page.reload()
                await page.locator("#tasks .row").first.wait_for()
                check("размер сохраняется после перезагрузки",
                      await page.evaluate("getComputedStyle(document.body).fontSize"), "34px")
                await page.get_by_role("button", name="Новая задача").click()
                await page.locator("#new-form [name=frequency]").select_option("monthly")
                check("форма с повтором помещается на 320 px при 200%",
                      await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), True)
                await page.evaluate("closeView()")
                await page.get_by_role("button", name="Размер текста").click()
                await settings.get_by_role("radio", name="Обычный (100%)").check()
                await settings.get_by_role("button", name="Готово").click()
                check("можно вернуться к обычному размеру",
                      await page.evaluate("getComputedStyle(document.body).fontSize"), "17px")
                await page.get_by_role("button", name="Размер текста").click()
                await page.evaluate("telegramBack()")
                check("Назад в Telegram закрывает настройки текста", await settings.is_hidden(), True)
                check("после закрытия остаётся список задач", await page.locator("#tasks").is_visible(), True)

            elif scenario == "task_actions":
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.evaluate("renderTask", {**card(5, []), "status": "new", "status_name": "Новая",
                                                   "can": ["accept", "reject"]})
                actions = page.locator(".task-actions")
                line = await actions.bounding_box()
                reject = await actions.locator("[data-act=reject]").bounding_box()
                check("одиночный отказ занимает всю строку", (reject["x"], reject["width"]),
                      (line["x"], line["width"]))

                await page.evaluate("renderTask", {**card(5, []), "can": ["answer_due", "reschedule", "cancel"],
                                                   "requested_due_at": "2030-01-03T10:00:00Z"})
                buttons = actions.locator("[data-act=answer_due]")
                yes, no = [await b.bounding_box() for b in await buttons.all()]
                move = await actions.locator("[data-act=reschedule]").bounding_box()
                check("оба ответа о переносе в одной строке", (yes["y"], yes["width"]),
                      (no["y"], no["width"]))
                check("другие действия идут после пары", move["y"] >= no["y"] + no["height"], True)
                await page.evaluate("applyTextSize('200')")
                yes, no = [await b.bounding_box() for b in await buttons.all()]
                check("при крупном тексте пара идёт друг за другом на всю ширину",
                      (yes["x"], no["x"], yes["width"], no["width"], yes["y"] < no["y"]),
                      (line["x"], line["x"], line["width"], line["width"], True))

            elif scenario == "saved_filters":
                executor = page.locator("#f-executor")
                status = page.locator("#f-status")

                async def check_filters(label, expected):
                    async with page.expect_request(lambda r: "/api/tasks?" in r.url) as first:
                        await page.reload()
                    request = await first.value
                    q = parse_qs(urlparse(request.url).query)
                    check(label, (await executor.input_value(), await status.input_value()), expected)
                    check("первый запрос использует эти фильтры",
                          (q["executor"][0], q["status"][0]), expected)

                await executor.select_option("2")
                await status.select_option("overdue")
                await check_filters("выбор первого сотрудника восстановился", ("2", "overdue"))

                api.user = {**api.user, "id": 2, "name": "Б", "role": "executor"}
                await check_filters("у второго сотрудника свои значения по умолчанию", ("2", "open"))
                await executor.select_option("0")
                await status.select_option("done")
                await check_filters("выбор второго сотрудника восстановился", ("0", "done"))

                api.user = {**api.user, "id": 1, "name": "A", "role": "director"}
                await check_filters("выбор первого сотрудника сохранился", ("2", "overdue"))
                api.users.pop()
                await check_filters("если сотрудника больше нет, статус сохраняется", ("0", "overdue"))
            await page.close()
        await browser.close()
    print("\nИтог:", "все сценарии прошли" if not failures else f"провалено {len(failures)}: {failures}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
