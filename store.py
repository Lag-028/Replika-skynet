"""SQLite хранит разборы, решения руководителя и историю рекомендаций."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from uuid import uuid4

from rules import CRITERIA, CRITERION_BY_ID, review_text, score
from settings import OPERATORS

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspace_mode (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    demo INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS operators (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    operator_id TEXT NOT NULL REFERENCES operators(id),
    title TEXT NOT NULL,
    started_at TEXT NOT NULL,
    direction TEXT NOT NULL,
    goal TEXT NOT NULL,
    audio_name TEXT,
    duration REAL,
    channel TEXT NOT NULL,
    transcript TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'import',
    transcript_source TEXT,
    status TEXT NOT NULL,
    error TEXT,
    reviewed_at TEXT,
    job_token TEXT,
    job_started_at TEXT
);
CREATE INDEX IF NOT EXISTS calls_operator_date ON calls(operator_id, started_at DESC);
CREATE TABLE IF NOT EXISTS criteria (
    call_id TEXT NOT NULL REFERENCES calls(id),
    criterion_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    reply_ids TEXT NOT NULL,
    reviewer_status TEXT,
    reviewer_reason TEXT,
    reviewer_critical INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (call_id, criterion_id)
);
CREATE TABLE IF NOT EXISTS remarks (
    id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL REFERENCES calls(id),
    criterion_id TEXT,
    origin TEXT NOT NULL,
    finding TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    context TEXT NOT NULL DEFAULT '',
    success TEXT NOT NULL DEFAULT '',
    reply_ids TEXT NOT NULL DEFAULT '[]',
    anchor REAL,
    critical INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    published_at TEXT
);
CREATE INDEX IF NOT EXISTS remarks_call ON remarks(call_id);
CREATE TABLE IF NOT EXISTS recommendations (
    id TEXT PRIMARY KEY,
    remark_id TEXT NOT NULL UNIQUE REFERENCES remarks(id),
    operator_id TEXT NOT NULL REFERENCES operators(id),
    action TEXT NOT NULL,
    context TEXT NOT NULL,
    success TEXT NOT NULL,
    created_at TEXT NOT NULL,
    opened_at TEXT,
    closed_at TEXT,
    close_reason TEXT
);
CREATE INDEX IF NOT EXISTS recommendations_operator ON recommendations(operator_id, closed_at);
CREATE TABLE IF NOT EXISTS recommendation_checks (
    recommendation_id TEXT NOT NULL REFERENCES recommendations(id),
    call_id TEXT NOT NULL REFERENCES calls(id),
    model_result TEXT NOT NULL,
    reviewer_result TEXT,
    PRIMARY KEY (recommendation_id, call_id)
);
CREATE INDEX IF NOT EXISTS recommendation_checks_call ON recommendation_checks(call_id);
"""

CALL_SUMMARY = """
SELECT c.id, c.operator_id, c.title, c.started_at, c.direction, c.goal, c.source, c.duration,
       c.status, c.reviewed_at,
       EXISTS(SELECT 1 FROM remarks r WHERE r.call_id=c.id AND r.critical=1
              AND r.status<>'rejected' AND r.published_at IS NULL) AS critical_draft,
       EXISTS(SELECT 1 FROM remarks r WHERE r.call_id=c.id
              AND r.status<>'rejected' AND r.published_at IS NULL) AS needs_decision,
       EXISTS(SELECT 1 FROM criteria t WHERE t.call_id=c.id
              AND coalesce(t.reviewer_status,t.status) IN ('missed','insufficient_data'))
       OR EXISTS(SELECT 1 FROM recommendation_checks k WHERE k.call_id=c.id
                 AND k.reviewer_result IS NULL
                 AND json_extract(k.model_result,'$.status') IN ('missed','insufficient_data')) AS uncertain,
       EXISTS(SELECT 1 FROM remarks r WHERE r.call_id=c.id AND r.published_at IS NOT NULL) AS has_feedback
FROM calls c
"""


class Conflict(ValueError):
    pass


class Missing(LookupError):
    pass


def iso(date):
    return date.astimezone(timezone.utc).isoformat(timespec="microseconds")


def now():
    return iso(datetime.now(timezone.utc))


def new_id():
    return uuid4().hex


def encoded(value):
    return json.dumps(value, ensure_ascii=False)


def require(row, message):
    if row is None:
        raise Missing(message)
    return dict(row)


class Store:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.audio_dir = data_dir / "audio"
        self.db_path = data_dir / "signal.sqlite3"

    @contextmanager
    def connect(self, write=False):
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self, demo):
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO workspace_mode VALUES (1,?)", (demo,))
            if bool(db.execute("SELECT demo FROM workspace_mode WHERE id=1").fetchone()["demo"]) != demo:
                raise ValueError("Для учебного и рабочего режимов нужны отдельные каталоги данных.")
            db.executemany("INSERT OR IGNORE INTO operators VALUES (?,?)", OPERATORS.items())

    def recover_jobs(self):
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE calls SET status='error', error=?, job_token=NULL, job_started_at=NULL
                   WHERE job_token IS NOT NULL""",
                ("Обработка прервалась при перезапуске. Запустите её повторно.",),
            )

    def operators(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT id,name FROM operators ORDER BY id")]

    def call_list(self, manager, operator_id=None):
        with self.connect() as db:
            if manager:
                rows = db.execute(CALL_SUMMARY + " ORDER BY c.started_at DESC, c.id")
            else:
                rows = db.execute(CALL_SUMMARY + " WHERE c.operator_id=? ORDER BY c.started_at DESC, c.id",
                                  (operator_id,))
            result = []
            for row in rows:
                item = dict(row)
                critical = item.pop("critical_draft")
                needs_decision = item.pop("needs_decision")
                uncertain = item.pop("uncertain")
                if manager:
                    priority = 0
                    if critical:
                        priority = 4
                    elif needs_decision:
                        priority = 3
                    elif not item["reviewed_at"] and (uncertain or item["status"] == "error"):
                        priority = 2
                    elif not item["reviewed_at"] and item["status"] != "ready":
                        priority = 1
                    item["queue_priority"] = priority
                else:
                    item.pop("reviewed_at")
                    item.pop("status")
                result.append(item)
            return result

    def insert_call(self, call, transcript):
        with self.connect(write=True) as db:
            self._insert_call(db, call, transcript)

    def _insert_call(self, db, call, transcript):
        fields = {
            "audio_name": None, "duration": None, "source": "import",
            "transcript_source": "import" if transcript else None,
            "status": "transcribed" if transcript else "new",
            **call, "transcript": encoded(transcript),
        }
        db.execute(
            """INSERT INTO calls(id,operator_id,title,started_at,direction,goal,audio_name,duration,
                                 channel,transcript,source,transcript_source,status)
               VALUES (:id,:operator_id,:title,:started_at,:direction,:goal,:audio_name,:duration,
                       :channel,:transcript,:source,:transcript_source,:status)""", fields,
        )

    def _call(self, db, call_id, operator_id=None):
        row = require(db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone(),
                      "Звонок не найден.")
        if operator_id is not None and row["operator_id"] != operator_id:
            raise Missing("Звонок не найден.")
        row["transcript"] = json.loads(row["transcript"])
        return row

    def audio(self, call_id, operator_id):
        with self.connect() as db:
            row = db.execute("SELECT operator_id,audio_name FROM calls WHERE id=?", (call_id,)).fetchone()
            if row is None or (operator_id is not None and row["operator_id"] != operator_id):
                raise Missing("Звонок не найден.")
            return row["audio_name"]

    def _remarks(self, db, call_id, manager):
        query = "SELECT * FROM remarks WHERE call_id=?"
        if not manager:
            query += " AND published_at IS NOT NULL"
        query += " ORDER BY created_at, rowid"
        remarks = []
        for row in db.execute(query, (call_id,)):
            item = dict(row)
            item["reply_ids"] = json.loads(item["reply_ids"])
            item["when"] = item.pop("context")
            for field in ("finding", "action", "when", "success"):
                item[field] = review_text(item[field])
            if not manager:
                for field in ("status", "critical", "created_at", "criterion_id", "when", "success"):
                    item.pop(field)
            remarks.append(item)
        return remarks

    def _checklist(self, db, call_id, remarks):
        saved = {
            row["criterion_id"]: dict(row)
            for row in db.execute("SELECT * FROM criteria WHERE call_id=?", (call_id,))
        }
        checklist = []
        for criterion in CRITERIA:
            row = saved.get(criterion["id"], {})
            status = row.get("status", "insufficient_data")
            reason = row.get("reason", "Пункт ещё не проверен.")
            reviewed = row.get("reviewer_status")
            related = [r for r in remarks if r["criterion_id"] == criterion["id"] and r["origin"] == "ai"]
            confirmed = [r for r in related if r["status"] in ("confirmed", "edited")]
            flags = any(r["critical"] for r in confirmed)
            if reviewed:
                status, reason = reviewed, row["reviewer_reason"]
            elif confirmed:
                status = "missed"
                reason = confirmed[0]["finding"]
            elif status == "missed" and related and all(r["status"] == "rejected" for r in related):
                status = "met"
                reason = "Руководитель снял все замечания по этому пункту."
            checklist.append({
                **criterion, "status": status, "reason": review_text(reason),
                "reply_ids": json.loads(row.get("reply_ids", "[]")),
                "model_status": row.get("status"),
                "reviewed": bool(reviewed or confirmed or (related and all(
                    r["status"] == "rejected" for r in related))),
                "critical": status == "missed" and bool(flags or row.get("reviewer_critical")),
            })
        return checklist

    def detail(self, call_id, manager, operator_id=None):
        with self.connect() as db:
            call = self._call(db, call_id, operator_id)
            common = {key: call[key] for key in (
                "id", "operator_id", "title", "started_at", "direction", "goal", "duration",
                "source", "transcript", "transcript_source"
            )}
            common["audio_url"] = f"/api/calls/{call_id}/audio" if call["audio_name"] else None
            remarks = self._remarks(db, call_id, manager)
            common["remarks"] = remarks
            if manager:
                checklist = self._checklist(db, call_id, remarks)
                critical = any(item["critical"] for item in checklist)
                common.update({
                    **{key: call[key] for key in ("channel", "status", "error", "reviewed_at")},
                    "checklist": checklist,
                    "score": score(checklist, critical),
                    "followups": self._checks(db, by_call=call_id, manager=True),
                })
            return common

    def finish_review(self, call_id):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            if call["job_token"]:
                raise Conflict("Дождитесь обработки звонка.")
            if not call["transcript"]:
                raise Conflict("Для проверки нужна расшифровка.")
            if db.execute("SELECT 1 FROM remarks WHERE call_id=? AND status='pending'",
                          (call_id,)).fetchone():
                raise Conflict("Примите решение по каждому замечанию.")
            db.execute("UPDATE calls SET reviewed_at=? WHERE id=?", (now(), call_id))

    def set_criterion(self, call_id, criterion_id, status, reason, critical):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            if not call["transcript"]:
                raise Conflict("Для проверки чек-листа нужна расшифровка.")
            self._not_transcribing(call)
            if criterion_id not in CRITERION_BY_ID:
                raise Missing("Пункт чек-листа не найден.")
            db.execute(
                """INSERT INTO criteria(call_id,criterion_id,status,reason,reply_ids,
                                         reviewer_status,reviewer_reason,reviewer_critical)
                   VALUES (?,?,'insufficient_data','','[]',?,?,?)
                   ON CONFLICT(call_id,criterion_id) DO UPDATE SET
                     reviewer_status=excluded.reviewer_status, reviewer_reason=excluded.reviewer_reason,
                     reviewer_critical=excluded.reviewer_critical""",
                (call_id, criterion_id, status, reason, critical and status == "missed"),
            )

    def add_note(self, call_id, finding, anchor, action, context, success):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            if anchor is not None:
                if not call["audio_name"] or anchor > call["duration"] + 0.01:
                    raise Conflict("Таймкод комментария должен попадать в запись.")
            note_id = new_id()
            db.execute(
                """INSERT INTO remarks(id,call_id,origin,finding,anchor,status,action,context,success,created_at)
                   VALUES (?,?,'manager',?,?,'confirmed',?,?,?,?)""",
                (note_id, call_id, finding, anchor, action, context, success, now()),
            )
            return note_id

    def update_remark(self, call_id, remark_id, decision, fields):
        with self.connect(write=True) as db:
            self._not_transcribing(self._call(db, call_id))
            row = require(db.execute("SELECT * FROM remarks WHERE id=? AND call_id=?",
                                     (remark_id, call_id)).fetchone(), "Замечание не найдено.")
            if row["published_at"]:
                raise Conflict("Отправленная версия уже доступна оператору. Добавьте новый комментарий.")
            db.execute(
                """UPDATE remarks SET status=?, finding=?, action=?, context=?, success=?, critical=?
                   WHERE id=?""",
                (decision, fields.get("finding", row["finding"]), fields.get("action", row["action"]),
                 fields.get("when", row["context"]), fields.get("success", row["success"]),
                 fields.get("critical", row["critical"]), remark_id),
            )

    def publish(self, call_id, track_ids):
        published, tracking = 0, 0
        instant = now()
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            self._not_transcribing(call)
            rows = [dict(row) for row in db.execute(
                """SELECT * FROM remarks WHERE call_id=? AND status IN ('confirmed','edited')
                   AND published_at IS NULL""", (call_id,),
            )]
            if not rows:
                return {"published": 0, "tracking": 0}
            valid_track = {
                row["id"] for row in rows
                if all(review_text(row[field]) for field in ("action", "context", "success"))
            }
            if not set(track_ids) <= valid_track:
                raise Conflict("У отслеживаемых рекомендаций заполните действие, ситуацию и признак выполнения.")
            for row in rows:
                db.execute("UPDATE remarks SET published_at=? WHERE id=?", (instant, row["id"]))
                published += 1
                if row["id"] in track_ids:
                    db.execute(
                        """INSERT INTO recommendations(id,remark_id,operator_id,action,context,success,created_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (new_id(), row["id"], call["operator_id"], review_text(row["action"]),
                         review_text(row["context"]), review_text(row["success"]), instant),
                    )
                    tracking += 1
        return {"published": published, "tracking": tracking}

    def _checks(self, db, by_call=None, by_recommendation=None, manager=False):
        query = """
        SELECT k.*,c.title,c.started_at,c.transcript,r.action,r.opened_at
        FROM recommendation_checks k
        JOIN calls c ON c.id=k.call_id JOIN recommendations r ON r.id=k.recommendation_id
        WHERE """
        predicate = "k.call_id=?" if by_call is not None else "k.recommendation_id=?"
        key = by_call if by_call is not None else by_recommendation
        checks = []
        for row in db.execute(query + predicate + " ORDER BY c.started_at DESC", (key,)):
            model = json.loads(row["model_result"])
            model["reason"] = review_text(model["reason"])
            review = json.loads(row["reviewer_result"]) if row["reviewer_result"] else None
            effective = review or model
            refs = set(effective["reply_ids"])
            result = {
                "recommendation_id": row["recommendation_id"], "call_id": row["call_id"],
                "title": row["title"], "started_at": row["started_at"], "action": review_text(row["action"]),
                **effective, "reason": review_text(effective["reason"]), "reviewed": bool(review),
                "evidence": [reply for reply in json.loads(row["transcript"]) if reply["id"] in refs],
            }
            if manager:
                result["model_result"] = model
            checks.append(result)
        return checks

    def recommendations(self, manager, operator_id=None):
        with self.connect() as db:
            query = """SELECT r.*,m.call_id,o.name FROM recommendations r
                       JOIN remarks m ON m.id=r.remark_id JOIN operators o ON o.id=r.operator_id"""
            if manager:
                rows = db.execute(query + " ORDER BY r.created_at DESC")
            else:
                rows = db.execute(query + " WHERE r.operator_id=? ORDER BY r.created_at DESC", (operator_id,))
            result = []
            for row in rows:
                rec = dict(row)
                rec["when"] = rec.pop("context")
                for field in ("action", "when", "success", "close_reason"):
                    rec[field] = review_text(rec[field])
                if not manager and not rec["opened_at"]:
                    rec.pop("success")
                    rec.pop("when")
                checks = self._checks(db, by_recommendation=rec["id"], manager=manager)
                rec["checks"] = checks
                rec["progress"] = {
                    label: sum(check["status"] == label for check in checks)
                    for label in ("applied", "missed", "not_applicable", "insufficient_data")
                }
                result.append(rec)
            return result

    def open_recommendation(self, rec_id, operator_id):
        with self.connect(write=True) as db:
            result = db.execute(
                """UPDATE recommendations SET opened_at=coalesce(opened_at,?)
                   WHERE id=? AND operator_id=?""", (now(), rec_id, operator_id),
            )
            if not result.rowcount:
                raise Missing("Рекомендация не найдена.")

    def close_recommendation(self, rec_id, reason):
        with self.connect(write=True) as db:
            result = db.execute(
                """UPDATE recommendations SET closed_at=coalesce(closed_at,?),
                   close_reason=coalesce(close_reason,?) WHERE id=?""", (now(), reason, rec_id),
            )
            if not result.rowcount:
                raise Missing("Рекомендация не найдена.")

    def _eligible(self, db, call):
        rows = db.execute(
            """SELECT r.*,m.call_id FROM recommendations r JOIN remarks m ON m.id=r.remark_id
               WHERE r.operator_id=? AND r.opened_at<? AND r.closed_at IS NULL AND m.call_id<>?""",
            (call["operator_id"], call["started_at"], call["id"]),
        )
        return [{**dict(row), "when": row["context"]} for row in rows]

    def override_check(self, rec_id, call_id, status, reason, refs):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            self._not_transcribing(call)
            reply_ids = {reply["id"] for reply in call["transcript"]}
            if not set(refs) <= reply_ids:
                raise Conflict("Выберите фрагменты расшифровки этого звонка.")
            result = db.execute(
                """UPDATE recommendation_checks SET reviewer_result=? WHERE recommendation_id=?
                   AND call_id=?""", (encoded({"status": status, "reason": reason, "reply_ids": refs}),
                                      rec_id, call_id),
            )
            if not result.rowcount:
                raise Missing("Проверка рекомендации не найдена.")

    def begin_job(self, call_id, channel=None, force_transcribe=False):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            elapsed = iso(datetime.now(timezone.utc) - timedelta(minutes=30))
            if call["job_token"] and call["job_started_at"] > elapsed:
                raise Conflict("Звонок уже обрабатывается.")
            if force_transcribe and call["transcript"] and (call["reviewed_at"] or db.execute(
                """SELECT 1 FROM criteria WHERE call_id=? AND reviewer_status IS NOT NULL UNION ALL
                   SELECT 1 FROM remarks WHERE call_id=? AND origin='ai' AND status<>'pending' UNION ALL
                   SELECT 1 FROM recommendation_checks WHERE call_id=? AND reviewer_result IS NOT NULL LIMIT 1""",
                (call_id, call_id, call_id),
            ).fetchone()):
                raise Conflict("По расшифровке уже приняты решения. Для другого варианта загрузите копию записи.")
            if force_transcribe and not call["audio_name"]:
                raise Conflict("Для распознавания нужна запись.")
            stage = "transcribing" if force_transcribe or not call["transcript"] else "analyzing"
            channel = channel or call["channel"]
            token = new_id()
            db.execute(
                """UPDATE calls SET job_token=?, job_started_at=?, status=?, channel=?, error=NULL
                   WHERE id=?""", (token, now(), stage, channel, call_id),
            )
            return call, token, channel, stage, self._eligible(db, call)

    def set_transcript(self, call_id, token, replies, source="whisper"):
        with self.connect(write=True) as db:
            result = db.execute(
                """UPDATE calls SET transcript=?,transcript_source=?,status='analyzing'
                   WHERE id=? AND job_token=?""", (encoded(replies), source, call_id, token),
            )
            if result.rowcount:
                db.execute("DELETE FROM criteria WHERE call_id=? AND reviewer_status IS NULL", (call_id,))
                db.execute("DELETE FROM remarks WHERE call_id=? AND status='pending'", (call_id,))
                db.execute("DELETE FROM recommendation_checks WHERE call_id=? AND reviewer_result IS NULL", (call_id,))
            return bool(result.rowcount)

    def _not_transcribing(self, call):
        if call["status"] == "transcribing":
            raise Conflict("Дождитесь завершения расшифровки.")

    def end_job(self, call_id, token, status, error=None, draft=None):
        with self.connect(write=True) as db:
            call = self._call(db, call_id)
            if call["job_token"] != token:
                return
            if draft:
                self._save_draft(db, call, draft)
            db.execute(
                """UPDATE calls SET status=?, error=?, job_token=NULL, job_started_at=NULL,
                   reviewed_at=CASE WHEN ? THEN NULL ELSE reviewed_at END WHERE id=?""",
                (status, error, bool(draft), call_id),
            )

    def _save_draft(self, db, call, draft):
        call_id = call["id"]
        db.executemany(
            """INSERT INTO criteria(call_id,criterion_id,status,reason,reply_ids) VALUES (?,?,?,?,?)
               ON CONFLICT(call_id,criterion_id) DO UPDATE SET
                 status=excluded.status, reason=excluded.reason, reply_ids=excluded.reply_ids""",
            [(call_id, row["criterion_id"], row["status"], row["reason"], encoded(row["reply_ids"]))
             for row in draft["criteria"]],
        )
        db.execute("DELETE FROM remarks WHERE call_id=? AND origin='ai' AND status='pending'", (call_id,))
        handled = {
            row["criterion_id"] for row in db.execute(
                "SELECT criterion_id FROM remarks WHERE call_id=? AND origin='ai' AND status<>'pending'",
                (call_id,),
            )
        }
        stamp = now()
        for row in draft["comments"]:
            if row["criterion_id"] in handled:
                continue
            db.execute(
                """INSERT INTO remarks(id,call_id,criterion_id,origin,finding,action,context,success,
                                       reply_ids,critical,created_at)
                   VALUES (?,?,?,'ai',?,?,?,?,?,?,?)""",
                (new_id(), call_id, row["criterion_id"], row["finding"], row["action"], row["when"],
                 row["success"], encoded(row["reply_ids"]), row["critical"], stamp),
            )
        eligible = {rec["id"] for rec in self._eligible(db, call)}
        for row in draft["recommendation_checks"]:
            if row["recommendation_id"] in eligible:
                payload = {key: row[key] for key in ("status", "reason", "reply_ids")}
                db.execute(
                    """INSERT INTO recommendation_checks(recommendation_id,call_id,model_result)
                       VALUES (?,?,?) ON CONFLICT(recommendation_id,call_id)
                       DO UPDATE SET model_result=excluded.model_result""",
                    (row["recommendation_id"], call_id, encoded(payload)),
                )
