"""Календарные серии. Каждый срок создаёт самостоятельную обычную задачу."""

from calendar import monthrange
from datetime import datetime, timedelta

from . import rules, service


def options(frequency, lead):
    if frequency not in ("daily", "weekly", "monthly") or type(lead) is not int or lead not in (0, 1, 7):
        raise service.Denied("Выберите период и время постановки.")


def following(due, frequency, anchor):
    if frequency == "monthly":
        first = (due.replace(day=28) + timedelta(days=4)).replace(day=1)
        return first.replace(day=min(anchor, monthrange(first.year, first.month)[1]))
    return due + timedelta(days=1 if frequency == "daily" else 7)


def stamp(due):
    return due.replace(tzinfo=None).isoformat(timespec="minutes")


def create(conn, author, executor, text, due, public, team, frequency, lead, note):
    options(frequency, lead)
    members = service.validate_assignment(author, executor, text, team)
    with conn:
        sid = conn.execute(
            "INSERT INTO schedules (author_id, executor_id, text, public, source, source_note,"
            " frequency, lead_days, anchor_day, next_local) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (author["id"], executor["id"], text.strip(), public, "forward" if note else "private",
             note, frequency, lead, due.day, stamp(due))).lastrowid
        conn.executemany("INSERT INTO schedule_members VALUES (?,?)", [(sid, m["id"]) for m in members])
    return sid


def get(conn, sid):
    return conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()


def template(conn, s):
    members = conn.execute("SELECT user_id FROM schedule_members WHERE schedule_id=?", (s["id"],))
    return {**dict(s), "members": [dict(m) for m in members]}


def manages(conn, user, s):
    return s and rules.can_see(user, template(conn, s)) and (
        user["id"] == s["author_id"] or user["role"] == "director")


def update(conn, s, revision, frequency, lead, due):
    if revision != s["revision"] or not s["next_local"]:
        raise service.Denied("Расписание изменилось. Откройте его заново.")
    if due:
        options(frequency, lead)
        last = conn.execute("SELECT MAX(due_local) FROM occurrences WHERE schedule_id=?", (s["id"],)).fetchone()[0]
        if last and stamp(due) <= last:
            raise service.Denied("Выберите срок позже последнего созданного повторения.")
        old_date = datetime.fromisoformat(s["next_local"]).date()
        anchor = s["anchor_day"] if due.date() == old_date and frequency == s["frequency"] else due.day
        with conn:
            conn.execute("UPDATE schedules SET next_local=?, frequency=?, anchor_day=?, lead_days=?, issue_error=NULL,"
                         " revision=revision+1 WHERE id=?", (stamp(due), frequency, anchor, lead, s["id"]))
    else:
        with conn:
            conn.execute("UPDATE schedules SET next_local=NULL, revision=revision+1 WHERE id=?", (s["id"],))


def issue(conn, sid, local):
    """Проверка срока, запись задачи и сдвиг серии происходят без ожидания Telegram."""
    with conn:
        s = get(conn, sid)
        if not s or not s["next_local"]:
            return None
        due = datetime.fromisoformat(s["next_local"]).replace(tzinfo=local.tzinfo)
        issue_at = due - timedelta(days=s["lead_days"]) if s["lead_days"] else due.replace(hour=0, minute=0)
        if local < issue_at:
            return None
        author = service.get_user(conn, s["author_id"])
        executor = service.get_user(conn, s["executor_id"])
        team = [service.get_user(conn, m["user_id"]) for m in template(conn, s)["members"]]
        # Автор уже утвердил расписание. Назначение преемника утверждает администратор.
        approved = s["executor_handed_over"] or rules.assignment_fits_role(author, executor)
        if not rules.is_active(executor) or not approved:
            raise service.Denied("Нельзя назначить ответственного по этому расписанию.")
        for member in team:
            if not rules.is_active(member) or not rules.assignment_fits_role(author, member):
                raise service.Denied("Нельзя назначить соисполнителя по этому расписанию.")
        task = service.insert_assigned_task(conn, author, executor, s["text"], due, public=s["public"],
                                            source=s["source"], source_note=s["source_note"], co_executors=team)
        conn.execute("INSERT INTO occurrences VALUES (?,?,?)", (task["id"], sid, s["next_local"]))
        recipients = {s["executor_id"], s["author_id"], *(m["id"] for m in team)}
        if s["public"]:
            recipients.add(0)
        conn.executemany("INSERT INTO occurrence_notices VALUES (?,?)",
                         [(task["id"], uid) for uid in sorted(recipients)])
        next_due = following(due, s["frequency"], s["anchor_day"])
        conn.execute("UPDATE schedules SET next_local=?, issue_error=NULL, revision=revision+1 WHERE id=?", (stamp(next_due), sid))
    return task
