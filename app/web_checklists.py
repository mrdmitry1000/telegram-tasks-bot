"""API чек-листов для Mini App (11.10.2026). Права — app/checklists.py.

В чат уходят только два уведомления: «создан» назначенному (если это не сам
автор) и «выполнен» автору (если закрыл не он). Отметок в чатах нет.
"""

from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import Body, FastAPI, Header, HTTPException

from . import checklists as cl
from . import inbox
from .bot.common import Ctx, send
from .service import Denied, get_user


def routes(app: FastAPI, ctx: Ctx, viewer):
    conn = ctx.conn

    def num(v, what="номер") -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"Неверный {what}") from None

    def visible(u, cl_id: int):
        x = cl.get(conn, cl_id)
        if x is None or not cl.can_see(u, x):
            raise HTTPException(404, "Чек-лист не найден")
        return x

    def as_json(u, x, *, with_items: bool = True) -> dict:
        author = get_user(conn, x["author_id"])
        assignee = x["assignee_id"] and get_user(conn, x["assignee_id"])
        closer = x["closed_by"] and get_user(conn, x["closed_by"])
        out = {
            "id": x["id"], "title": x["title"], "public": bool(x["public"]), "status": x["status"],
            "author_id": x["author_id"], "author": author["name"],
            "assignee_id": x["assignee_id"], "assignee": assignee["name"] if assignee else None,
            "created_at": x["created_at"] + "Z", "closed_at": x["closed_at"] and x["closed_at"] + "Z",
            "closed_by": closer["name"] if closer else None,
            "can": {"mark": cl.can_mark(u, x), "edit": cl.can_edit(u, x), "manage": cl.can_manage(u, x)},
        }
        if with_items:
            out["items"] = [
                {"id": i["id"], "text": i["text"], "state": i["state"], "note": i["note"],
                 "by": i["marked_by_name"], "at": i["marked_at"] and i["marked_at"] + "Z"}
                for i in cl.items(conn, x["id"])
            ]
        return out

    def open_button(cl_id: int):
        if not ctx.cfg.webapp_url:
            return None
        url = f"{ctx.cfg.webapp_url}?checklist={cl_id}"
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="📋 Открыть", web_app=WebAppInfo(url=url))]])

    async def notify_created(x):
        if not x["assignee_id"] or x["assignee_id"] == x["author_id"]:
            return
        author = get_user(conn, x["author_id"])
        n = len(cl.items(conn, x["id"]))
        await send(ctx, x["assignee_id"],
                   f"📋 Чек-лист «{escape(x['title'])}» от {escape(author['name'])} — пунктов: {n}",
                   open_button(x["id"]))

    async def notify_closed(x):
        if x["closed_by"] == x["author_id"]:
            return
        closer = get_user(conn, x["closed_by"])
        rows = cl.items(conn, x["id"])
        done = sum(1 for i in rows if i["state"] == "done")
        text = (f"✅ Чек-лист «{escape(x['title'])}» выполнен — {escape(closer['name'])}, "
                f"сделано {done} из {len(rows)}")
        skipped = [i for i in rows if i["state"] == "skipped"]
        if skipped:
            text += "\nНе сделано:\n" + "\n".join(
                f"• {escape(i['text'])} — {escape(i['note'] or '')}" for i in skipped)
        await send(ctx, x["author_id"], text, open_button(x["id"]))

    def act(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except Denied as e:
            raise HTTPException(409, str(e)) from None

    # Порядок важен: /suggest — до /{cl_id}.

    @app.get("/api/checklists/suggest")
    async def suggest(authorization: str = Header("")):
        return cl.suggestions(conn, viewer(authorization))

    @app.get("/api/checklists")
    async def listing(authorization: str = Header(""), status: str = "open", offset: int = 0):
        u = viewer(authorization)
        rows = cl.listing(conn, u, status=status, limit=100, offset=offset)
        return [{**as_json(u, r, with_items=False), "total": r["total"], "marked": r["marked"]} for r in rows]

    @app.post("/api/checklists")
    async def create(authorization: str = Header(""), body: dict = Body(...)):
        u = viewer(authorization)
        items = body.get("items")
        if not isinstance(items, list):
            raise HTTPException(400, "items — список пунктов")
        assignee = body.get("assignee_id")
        assignee = num(assignee, "сотрудник") if assignee not in (None, "", 0) else None
        x = act(cl.create, conn, u, body.get("title"), items, public=bool(body.get("public")),
                assignee_id=assignee)
        if body.get("inbox_id"):  # форма открыта кнопкой под сообщением в личке
            inbox.drop(conn, u["id"], num(body["inbox_id"]))
        await notify_created(x)
        return as_json(u, x)

    @app.get("/api/checklists/{cl_id}")
    async def card(cl_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        return as_json(u, visible(u, cl_id))

    @app.post("/api/checklists/{cl_id}/items")
    async def add_item(cl_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.add_item, conn, u, cl_id, body.get("text")))

    @app.post("/api/checklists/{cl_id}/items/{item_id}")
    async def mark(cl_id: int, item_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.mark, conn, u, cl_id, item_id, str(body.get("state") or ""), body.get("note")))

    @app.post("/api/checklists/{cl_id}/items/{item_id}/edit")
    async def edit_item(cl_id: int, item_id: int, authorization: str = Header(""),
                        body: dict = Body(default={})):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.edit_item, conn, u, cl_id, item_id, body.get("text")))

    @app.post("/api/checklists/{cl_id}/items/{item_id}/delete")
    async def delete_item(cl_id: int, item_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.delete_item, conn, u, cl_id, item_id))

    @app.post("/api/checklists/{cl_id}/rename")
    async def rename(cl_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.rename, conn, u, cl_id, body.get("title")))

    @app.post("/api/checklists/{cl_id}/visibility")
    async def visibility(cl_id: int, authorization: str = Header(""), body: dict = Body(default={})):
        u = viewer(authorization)
        visible(u, cl_id)
        return as_json(u, act(cl.set_visibility, conn, u, cl_id, bool(body.get("public"))))

    @app.post("/api/checklists/{cl_id}/close")
    async def close(cl_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        visible(u, cl_id)
        x = act(cl.close, conn, u, cl_id)
        await notify_closed(x)
        return as_json(u, x)

    @app.post("/api/checklists/{cl_id}/delete")
    async def delete(cl_id: int, authorization: str = Header("")):
        u = viewer(authorization)
        visible(u, cl_id)
        act(cl.delete, conn, u, cl_id)
        return {"ok": True}
