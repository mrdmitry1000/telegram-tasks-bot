"""Гонки формы отчёта Mini App в настоящем браузере (09.10.2026).

Не входит в unittest: нужен установленный Google Chrome. Запуск из tasks/:

    uvx --with playwright python tests/browser_report.py [файл страницы]

Страница — app/static/index.html, Telegram подменён, API отвечает из кода
ниже с задержками, которыми управляет сценарий.
"""

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

# Можно передать другой файл страницы — например, прежнюю версию из git, чтобы увидеть гонки.
PAGE = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent / "app" / "static" / "index.html").read_text()
BASE = "http://app.test/tasks/"

TELEGRAM_STUB = """
window.Telegram = {WebApp: {
  initData: "test", initDataUnsafe: {}, ready() {}, expand() {},
  BackButton: {show() {}, hide() {}, onClick() {}},
  HapticFeedback: {notificationOccurred() {}},
  showAlert(t, cb) { cb && cb(); }, showConfirm(t, cb) { cb(true); },
}};
"""


def task(tid):
    return {"id": tid, "text": f"Задача {tid}", "status": "accepted", "status_name": "Принята",
            "public": True, "author_id": 1, "executor_id": 1, "author": "A", "executor": "A",
            "due_at": "2030-01-01T10:00:00Z", "created_at": "2026-10-01T10:00:00Z", "closed_at": None,
            "overdue": False, "can": ["done", "fail"], "resolution": None, "horizontal": False,
            "requested_due_at": None, "events": [], "files": []}


class Api:
    def __init__(self):
        self.parts_delay = {101: 0.0, 202: 0.0}
        self.upload_delay = 0.0
        self.discarded = []

    async def handle(self, route):
        url = route.request.url.removeprefix(BASE)
        path = url.split("?")[0]
        if path == "":
            return await route.fulfill(body=PAGE, content_type="text/html")
        body = None
        if path == "api/me":
            body = {"id": 1, "name": "A", "role": "executor", "tz": "Asia/Tbilisi"}
        elif path == "api/users":
            body = [{"id": 1, "name": "A", "assignable": True}]
        elif path == "api/tasks":
            body = []
        elif path.startswith("api/tasks/") and path.endswith("/parts"):
            tid = int(path.split("/")[2])
            await asyncio.sleep(self.parts_delay[tid])
            body = [{"part_id": tid * 10, "kind": "photo", "name": f"старый-{tid}.jpg"}]
        elif path.endswith("/files"):
            await asyncio.sleep(self.upload_delay)
            body = {"part_id": 555, "kind": "document", "name": "новый.txt"}
        elif path.endswith("/discard"):
            self.discarded += json.loads(route.request.post_data)["parts"]
            body = {"ok": True}
        elif path.startswith("api/tasks/"):
            body = task(int(path.split("/")[2]))
        return await route.fulfill(body=json.dumps(body), content_type="application/json")


async def state(page):
    return await page.evaluate("({parts: [...PARTS], rows: document.querySelectorAll('#files li').length,"
                               " form: !!document.querySelector('#report')})")


async def main():
    failures = []

    def check(name, got, want):
        ok = got == want
        print(("OK  " if ok else "FAIL"), name, "→", got, "" if ok else f"(ожидалось {want})")
        if not ok:
            failures.append(name)

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome")
        for scenario in ("normal", "explanations", "double", "cross", "close_early", "late_upload"):
            api = Api()
            page = await browser.new_page()
            await page.route("https://telegram.org/**", lambda r: r.fulfill(body="", content_type="text/javascript"))
            await page.route(f"{BASE}**", api.handle)
            await page.add_init_script(TELEGRAM_STUB)
            await page.goto(BASE)
            await page.wait_for_function("typeof ME !== 'undefined' && ME !== null")

            if scenario == "normal":
                api.parts_delay[101] = 0.3
                await page.evaluate("openTask(101)")
                await page.click("[data-act=done]")
                check("курсор сразу в поле отчёта", await page.locator("#report textarea").evaluate(
                    "(field) => field === document.activeElement"), True)
                await page.locator("#files li").wait_for()
                check("обычное открытие", await state(page), {"parts": [1010], "rows": 1, "form": True})

            elif scenario == "explanations":
                actions = ["fail", "reject", "return", "co_reject", "co_done"]
                await page.evaluate("renderTask", {**task(101), "can": actions})
                for action in actions:
                    await page.locator(f"[data-act={action}]").click()
                    check(f"фокус поля ({action})", await page.locator("#ask textarea").evaluate(
                        "(field) => field === document.activeElement"), action != "co_done")
                    await page.locator("#ask [data-close]").click()
                    await page.locator("#ask").wait_for(state="detached")

            elif scenario == "double":
                api.parts_delay[101] = 0.3
                await page.evaluate("openTask(101)")
                await page.evaluate("openReport(); openReport()")
                await page.wait_for_timeout(700)
                check("двойное открытие", await state(page), {"parts": [1010], "rows": 1, "form": True})

            elif scenario == "cross":
                api.parts_delay[101] = 0.5
                await page.evaluate("openTask(101)")
                await page.evaluate("openReport(); closeView()")
                await page.evaluate("openTask(202)")
                await page.evaluate("openReport()")
                await page.wait_for_timeout(900)
                got = await state(page)
                check("межзадачное открытие", got, {"parts": [2020], "rows": 1, "form": True})
                check("межзадачное: CURRENT", await page.evaluate("CURRENT.id"), 202)

            elif scenario == "close_early":
                api.parts_delay[101] = 0.4
                await page.evaluate("openTask(101)")
                await page.evaluate("openReport(); closeView()")
                await page.wait_for_timeout(700)
                check("закрытие до ответа GET", await state(page), {"parts": [], "rows": 0, "form": False})

            elif scenario == "late_upload":
                api.upload_delay = 0.4
                await page.evaluate("openTask(101)")
                await page.evaluate("openReport()")
                await page.wait_for_timeout(100)
                await page.set_input_files("#report input[type=file]",
                                           files=[{"name": "новый.txt", "mimeType": "text/plain", "buffer": b"x"}])
                await page.wait_for_timeout(50)
                await page.evaluate("closeView()")
                await page.wait_for_timeout(700)
                check("поздняя загрузка в закрытую форму", await state(page), {"parts": [], "rows": 0, "form": False})
                check("поздняя загрузка: файл убран /discard", 555 in api.discarded, True)
            await page.close()
        await browser.close()
    print("\nИтог:", "все сценарии прошли" if not failures else f"провалено {len(failures)}: {failures}")
    sys.exit(1 if failures else 0)


asyncio.run(main())
