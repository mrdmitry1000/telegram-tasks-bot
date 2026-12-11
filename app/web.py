"""Mini App: просмотр, постановка, действия с задачей, отчёт с файлами.

С 18.10.2026 — единственное место, где задачи создаются и меняются.
Кто пришёл — по подписи Telegram initData. Что можно — rules и service;
уведомления и карточка в группе — after_change.
"""

import mimetypes
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile
from aiogram.utils.web_app import check_webapp_signature, safe_parse_webapp_init_data
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response

from . import inbox, recurring, rules, service, web_checklists
from .bot.common import Ctx, after_change, send_file
from .timeutil import from_db, local_dt, now, to_db

STATIC = Path(__file__).parent / "static"
MAX_AGE = 24 * 3600            # initData старше суток не принимаем
MAX_UPLOAD = 20 * 1024 * 1024  # Telegram отдаёт ботам файлы до 20 МБ — больше не покажем

# Действия кнопок карточки: имя для rules.allowed → событие для уведомлений.
ACTIONS = {
    "accept": "accepted", "reject": "rejected", "fail": "failed", "return": "returned",
    "cancel": "cancelled", "reschedule": "due_changed", "request_due": "due_requested",
    "answer_due": None, "reassign": "reassigned", "edit": "edited", "comment": "comment",
    "visibility": "visibility", "team": "team_changed", "co_accept": "co_accepted",
    "co_reject": "co_rejected", "co_done": "co_done", "co_undo": "co_undone",
}
CAN = ["accept", "reject", "done", "fail", "request_due", "answer_due", "reschedule",
       "reassign", "team", "edit", "return", "cancel", "visibility", "co_accept", "co_reject",
       "co_done", "co_undo", "comment"]


def create_app(ctx: Ctx) -> FastAPI:
    # Обработчики async: база — одно соединение в потоке event loop'а.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    conn = ctx.conn

    def viewer(authorization: str):
        init = authorization.removeprefix("tma ").strip()
        if not init or not check_webapp_signature(ctx.cfg.token, init):
            raise HTTPException(401, "Нет подписи Telegram")
        data = safe_parse_webapp_init_data(ctx.cfg.token, init)
        if time.time() - data.auth_date.timestamp() > MAX_AGE:
            raise HTTPException(401, "Подпись устарела — откройте приложение заново")
        user = service.get_user(conn, data.user.id) if data.user else None
        if not rules.is_active(user):
            raise HTTPException(403, "Нет доступа — нажмите /start у бота")
        return user

    def visible_task(u, task_id: int):
        t = service.get_task(conn, task_id)
        if t is None or not rules.can_see(u, t):
            raise HTTPException(404, "Задача не найдена")
        return t

    def day(s: str | None, shift: int = 0) -> datetime | None:
        if not s:
            return None
        try:
            d = date.fromisoformat(s)
        except ValueError:
            raise HTTPException(400, "Дата в виде ГГГГ-ММ-ДД") from None
        return local_dt(d + timedelta(days=shift), datetime.min.time(), ctx.tz())

    def moment(s) -> datetime:
        """Срок из формы: «2026-10-07T10:00» — время по поясу из настроек."""
        try:
            return datetime.fromisoformat(str(s)).replace(tzinfo=ctx.tz())
        except ValueError:
            raise HTTPException(400, "Срок в виде ГГГГ-ММ-ДДTЧЧ:ММ") from None

    def num(v, what: str = "номер") -> int:
        """Число из JSON; мусор — 400, а не 500."""
        try:
            return int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"Неверный {what}") from None

    def part_ids(body: dict) -> list[int]:
        parts = body.get("parts") or []
        if not isinstance(parts, list):
            raise HTTPException(400, "parts — список номеров")
        return [num(i, "номер файла") for i in parts]

    def user_ids(v) -> list[int]:
        """Соисполнители из формы: список номеров, пустые значения пропускаем."""
        if v is None:
            return []
        if not isinstance(v, list):
            raise HTTPException(400, "Соисполнители — список номеров")
        return [num(i, "соисполнитель") for i in v if i]

    def denied(e: service.Denied):
        return HTTPException(409, str(e))

    def task_json(t, u=None) -> dict:
        overdue = t["status"] in rules.OPEN and from_db(t["due_at"]) < now()
        out = {
            "id": t["id"], "text": t["text"], "status": t["status"],
            "status_name": service.STATUS_NAMES[t["status"]], "public": bool(t["public"]),
            "author_id": t["author_id"], "executor_id": t["executor_id"],
            "author": t["author_name"], "executor": t["executor_name"],
            "due_at": t["due_at"] + "Z", "created_at": t["created_at"] + "Z",
            "closed_at": t["closed_at"] and t["closed_at"] + "Z", "overdue": overdue,
            "team": [{"id": m["user_id"], "name": m["name"], "state": m["state"],
                      "state_name": service.MEMBER_STATES[m["state"]]} for m in t["members"]],
        }
        if u is not None:
            out["can"] = [a for a in CAN if rules.allowed(u, t, a)]
        return out

    def schedule_json(s):
        return {key: s[key] for key in ("id", "text", "frequency", "lead_days", "anchor_day",
                                        "next_local", "revision", "issue_error")} | {
            "executor": service.get_user(conn, s["executor_id"])["name"]
        }

    @app.get("/api/schedules")
    async def schedules(authorization: str = Header("")):
        u = viewer(authorization)
        rows = conn.execute("SELECT * FROM schedules WHERE next_local IS NOT NULL ORDER BY next_local, id")
        return [schedule_json(s) for s in rows if recurring.manages(conn, u, s)]

    @app.post("/api/schedules/{sid}")
    async def edit_schedule(sid: int, authorization: str = Header(""), body: dict = Body(...)):
        u = viewer(authorization)
        s = recurring.get(conn, sid)
        if not recurring.manages(conn, u, s):
            raise HTTPException(404, "Расписание не найдено")
        due = None if body.get("stop") is True else moment(body.get("due_at"))
        if due and due <= now():
            raise HTTPException(409, "Следующий срок должен быть в будущем.")
        try:
            recurring.update(conn, s, body.get("revision"), body.get("frequency"), body.get("lead_days"), due)
        except service.Denied as e:
            raise denied(e) from None
        return schedule_json(recurring.get(conn, sid))

    def full(u, task_id: int) -> dict:
        t = service.get_task(conn, task_id)
        out = task_json(service.query_tasks(conn, u, task_id=task_id, limit=1)[0], u)
        schedule = conn.execute("SELECT s.* FROM schedules s JOIN occurrences o ON s.id=o.schedule_id"
                                " WHERE o.task_id=?", (task_id,)).fetchone()
        if schedule and rules.can_see(u, recurring.template(conn, schedule)):
            out["repeat"] = {key: schedule[key] for key in ("frequency", "next_local", "anchor_day")}
            if recurring.manages(conn, u, schedule):
                out["schedule"] = schedule_json(schedule)
        out["resolution"] = t["resolution"]
        out["horizontal"] = bool(t["horizontal"])
        out["requested_due_at"] = t["requested_due_at"] and t["requested_due_at"] + "Z"
        out["events"] = [
            {"at": e["created_at"] + "Z", "who": e["actor_name"] or "бот", "kind": e["kind"],
             "what": service.EVENT_NAMES.get(e["kind"], e["kind"]), "note": e["note"]}
            for e in service.events(conn, task_id)
        ]
        out["files"] = [
            {"id": a["id"], "kind": a["kind"], "name": a["file_name"]}
            for a in service.report_files(conn, task_id)
        ]
        return out

    # --- чтение -------------------------------------------------------------

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/me")
    async def me(authorization: str = Header("")):
        u = viewer(authorization)
        return {"id": u["id"], "name": u["name"], "role": u["role"], "tz": str(ctx.tz())}

    @app.get("/api/users")
    async def users(authorization: str = Header("")):
        u = viewer(authorization)
        return [{"id": x["id"], "name": x["name"], "assignable": rules.can_assign(u, x)}
                for x in service.active_users(conn)]

    @app.get("/api/tasks")
    async def tasks(authorization: str = Header(""), executor: int = 0, status: str = "all",
                    since: str = "", until: str = "", q: str = "", offset: int = 0):
        u = viewer(authorization)
        if status not in service.STATUS_FILTERS:
            raise HTTPException(400, "Нет такого статуса")
        rows = service.query_tasks(conn, u, executor_id=executor or None, status=status,
                                   since=day(since), until=day(until, 1), text=q,
                                   limit=200, offset=offset)
        return [task_json(t) for t in rows]

    @app.get("/api/tasks/{task_id}")
    async def task(task_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        visible_task(u, task_id)
        return full(u, task_id)

    @app.get("/api/summary")
    async def summary(authorization: str = Header(""), since: str = "", until: str = ""):
        u = viewer(authorization)
        return service.summary(conn, u, since=day(since), until=day(until, 1))

    @app.post("/api/files/{file_id}/send")
    async def send_file_to_chat(file_id: int, authorization: str = Header("")):
        """PDF, видео, документ Mini App открыть не может — присылаем смотрящему
        в личку с ботом, там Telegram открывает их сам (09.10.2026)."""
        u = viewer(authorization)
        a = conn.execute("SELECT * FROM attachments WHERE id = ?", (file_id,)).fetchone()
        t = a and service.get_task(conn, a["task_id"])
        if t is None or not rules.can_see(u, t):
            raise HTTPException(404, "Файл не найден")
        if not await send_file(ctx, u["id"], a["kind"], a["file_id"]):
            # Раньше отвечали 200 «ok» и при сбое — кнопка ложно писала «Отправлено».
            raise HTTPException(502, "Не удалось отправить файл в чат — попробуйте ещё раз. "
                                     "Если не выйдет, нажмите Start в чате с ботом.")
        return {"ok": True}

    @app.get("/api/files/{file_id}")
    async def file(file_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        a = conn.execute("SELECT * FROM attachments WHERE id = ?", (file_id,)).fetchone()
        t = a and service.get_task(conn, a["task_id"])
        if t is None or not rules.can_see(u, t):
            raise HTTPException(404, "Файл не найден")
        # Ссылка Telegram на файл содержит токен бота — отдаём сами, а не ссылкой.
        info = await ctx.bot.get_file(a["file_id"])
        data = await ctx.bot.download_file(info.file_path)
        media = "image/jpeg" if a["kind"] == "photo" else (
            mimetypes.guess_type(a["file_name"] or info.file_path)[0] or "application/octet-stream")
        return Response(data.read(), media_type=media, headers={"Cache-Control": "private, max-age=3600"})

    # --- постановка ---------------------------------------------------------

    @app.post("/api/tasks")
    async def new_task(authorization: str = Header(""), body: dict = Body(...)):
        u = viewer(authorization)
        executor = service.get_user(conn, num(body.get("executor_id") or 0, "исполнитель"))
        if executor is None:
            raise HTTPException(400, "Не выбран исполнитель")
        due = moment(body.get("due_at"))
        if due <= now():
            raise HTTPException(409, "Срок уже прошёл — выберите время позже.")
        text = str(body.get("text") or "")
        public = bool(body.get("public"))
        # Форма открыта кнопкой под сообщением в личке: пересланное помечаем источником.
        draft = inbox.get(conn, u["id"], num(body["inbox_id"])) if body.get("inbox_id") else None
        note = draft["note"] if draft else None
        co = [service.get_user(conn, i) for i in user_ids(body.get("co_ids"))]
        try:
            repeat = body.get("repeat")
            if repeat is not None:
                if not isinstance(repeat, dict):
                    raise service.Denied("Неверное расписание.")
                sid = recurring.create(conn, u, executor, text, due, public, co, repeat.get("frequency"),
                                       repeat.get("lead_days"), note)
                if draft:
                    inbox.drop(conn, u["id"], draft["id"])
                return {"schedule": schedule_json(recurring.get(conn, sid))}
            t = service.create_task(conn, u, executor, text, due, public=public,
                                    source="forward" if note else "private", source_note=note,
                                    co_executors=co)
        except service.Denied as e:
            raise denied(e) from None
        if draft:
            inbox.drop(conn, u["id"], draft["id"])
        await after_change(ctx, t, u, "created")
        return full(u, t["id"])

    @app.get("/api/inbox/{inbox_id}")
    async def inbox_text(inbox_id: int, authorization: str = Header("")):
        """Текст из лички для формы задачи или чек-листа — только своему автору."""
        u = viewer(authorization)
        draft = inbox.get(conn, u["id"], inbox_id)
        if draft is None:
            raise HTTPException(404, "Этот текст уже использован или устарел")
        return {"id": draft["id"], "text": draft["text"], "note": draft["note"], "list": inbox.as_list(draft["text"])}

    # --- отчёт --------------------------------------------------------------

    @app.post("/api/tasks/{task_id}/files")
    async def upload(task_id: int, request: Request, authorization: str = Header(""),
                     x_file_name: str = Header("file")):
        """Файл отчёта — сырым телом запроса. Telegram хранит файлы ботов только
        присланные в чат, поэтому файл уходит исполнителю в личку с ботом,
        а в отчёт попадает его file_id."""
        u = viewer(authorization)
        t = visible_task(u, task_id)
        if not rules.allowed(u, t, "done"):
            raise HTTPException(409, "Это действие сейчас недоступно.")
        data = await request.body()
        if not data:
            raise HTTPException(400, "Пустой файл")
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Файл больше 20 МБ")
        name = unquote(x_file_name)[:200] or "file"
        mime = request.headers.get("content-type", "")
        caption = f"Вложение к отчёту по задаче #{task_id}"
        upload_file = BufferedInputFile(data, filename=name)
        kind = "photo" if mime.startswith("image/") else "video" if mime.startswith("video/") else "document"
        try:
            if kind == "photo":
                msg = await ctx.bot.send_photo(u["id"], upload_file, caption=caption, disable_notification=True)
            elif kind == "video":
                msg = await ctx.bot.send_video(u["id"], upload_file, caption=caption, disable_notification=True)
            else:
                msg = await ctx.bot.send_document(u["id"], upload_file, caption=caption, disable_notification=True)
        except TelegramBadRequest:
            # Фото не любого размера Telegram принимает как фото — тогда файлом.
            kind = "document"
            msg = await ctx.bot.send_document(u["id"], BufferedInputFile(data, filename=name),
                                              caption=caption, disable_notification=True)
        file_id = (msg.photo[-1].file_id if kind == "photo" else
                   msg.video.file_id if kind == "video" else msg.document.file_id)
        with conn:
            cur = conn.execute(
                "INSERT INTO report_parts (task_id, user_id, kind, file_id, file_name, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'web', ?)",
                (task_id, u["id"], kind, file_id, name, to_db(now())),
            )
        return {"part_id": cur.lastrowid, "kind": kind, "name": name}

    @app.get("/api/tasks/{task_id}/parts")
    async def parts(task_id: int, authorization: str = Header("")):
        """Уже загруженные в форму файлы — форма при повторном открытии их не теряет."""
        u = viewer(authorization)
        visible_task(u, task_id)
        rows = conn.execute(
            "SELECT * FROM report_parts WHERE user_id = ? AND task_id = ? AND source = 'web' ORDER BY id",
            (u["id"], task_id),
        ).fetchall()
        return [{"part_id": r["id"], "kind": r["kind"], "name": r["file_name"]} for r in rows]

    @app.post("/api/tasks/{task_id}/done")
    async def done(task_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        u = viewer(authorization)
        visible_task(u, task_id)
        ids = part_ids(body)
        parts = []
        if ids:
            marks = ",".join("?" * len(ids))
            parts = conn.execute(
                f"SELECT * FROM report_parts WHERE id IN ({marks}) AND user_id = ? AND task_id = ?"
                " AND source = 'web' ORDER BY id",
                (*ids, u["id"], task_id),
            ).fetchall()
        files = [dict(kind=p["kind"], file_id=p["file_id"], file_name=p["file_name"]) for p in parts]
        try:
            t = service.complete(conn, u, task_id, str(body.get("text") or ""), files)
        except service.Denied as e:
            raise denied(e) from None
        with conn:
            conn.executemany("DELETE FROM report_parts WHERE id = ?", [(p["id"],) for p in parts])
        await after_change(ctx, t, u, "done")
        return full(u, task_id)

    @app.post("/api/tasks/{task_id}/discard")
    async def discard(task_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        """Отчёт в Mini App отменили — загруженные части больше не нужны."""
        u = viewer(authorization)
        ids = part_ids(body)
        if ids:
            marks = ",".join("?" * len(ids))
            with conn:
                conn.execute(
                    f"DELETE FROM report_parts WHERE id IN ({marks}) AND user_id = ? AND task_id = ?"
                    " AND source = 'web'",
                    (*ids, u["id"], task_id),
                )
        return {"ok": True}

    # --- действия (последним: общий путь /{action} иначе перехватит /files и /done) ---

    @app.post("/api/tasks/{task_id}/{action}")
    async def act(task_id: int, action: str, authorization: str = Header(""),
                  body: dict = Body(default={})):
        u = viewer(authorization)
        before = visible_task(u, task_id)
        if action not in ACTIONS:
            raise HTTPException(404, "Нет такого действия")
        text = str(body.get("text") or "")
        tz = ctx.tz()
        kind, note = ACTIONS[action], None
        try:
            match action:
                case "accept":
                    t = service.accept(conn, u, task_id)
                case "reject":
                    t = service.reject(conn, u, task_id, text)
                case "fail":
                    t = service.fail(conn, u, task_id, text)
                case "return":
                    t, note = service.return_task(conn, u, task_id, text), text
                case "cancel":
                    t = service.cancel(conn, u, task_id)
                case "reschedule":
                    t = service.reschedule(conn, u, task_id, moment(body.get("due_at")), tz)
                case "request_due":
                    t = service.request_due(conn, u, task_id, moment(body.get("due_at")), tz)
                case "answer_due":
                    ok = bool(body.get("ok"))
                    t = service.answer_due(conn, u, task_id, ok, tz)
                    kind = "due_changed" if ok else "due_declined"
                case "reassign":
                    t = service.reassign(conn, u, task_id, num(body.get("executor_id") or 0, "исполнитель"),
                                         keep=bool(body.get("keep")))
                case "team":
                    t = service.set_team(conn, u, task_id, user_ids(body.get("ids")))
                case "edit":
                    t = service.edit(conn, u, task_id, text)
                case "visibility":
                    t = service.set_visibility(conn, u, task_id, bool(body.get("public")))
                case "comment":
                    t = service.comment(conn, u, task_id, text)
                case "co_accept":
                    t = service.co_accept(conn, u, task_id)
                case "co_reject":
                    t = service.co_reject(conn, u, task_id, text)
                case "co_done":
                    t = service.co_done(conn, u, task_id, text)
                case "co_undo":
                    t = service.co_undo(conn, u, task_id)
        except service.Denied as e:
            raise denied(e) from None
        also, full_for = (), ()
        if action == "reassign":
            also, full_for = (before["executor_id"],), (t["executor_id"],)  # новому — карточка целиком
        if action == "team":  # добавленным — карточка целиком, убранным — короткое уведомление
            was = {m["user_id"] for m in before["members"]}
            now_ = {m["user_id"] for m in t["members"]}
            also, full_for = tuple(was - now_), tuple(now_ - was)
        await after_change(ctx, t, u, kind, note, also, full_for)
        if not rules.can_see(u, service.get_task(conn, task_id)):
            return {"id": task_id, "left": True}  # вышел из личной задачи — открывать больше нечего
        return full(u, task_id)

    # Чек-листы — отдельная сущность, свой модуль; общие только проверка подписи и база.
    web_checklists.routes(app, ctx, viewer)
    return app
