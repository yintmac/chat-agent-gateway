"""Task controls for the paired owner's Lark chat."""

import json
from contextlib import closing


class TaskControls:
    def __init__(self, approvals):
        self.approvals = approvals
        with closing(approvals.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS lark_task_detail (
                    request_id TEXT PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES task(id),
                    state TEXT NOT NULL, card_id TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS lark_codex_session (
                    scope TEXT PRIMARY KEY, session_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lark_task_run (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id),
                    session_id TEXT NOT NULL, interrupt INTEGER NOT NULL DEFAULT 0
                );
            """)
            db.execute(
                "UPDATE lark_task_detail SET state='unconfirmed' WHERE state='sending'"
            )

    def queued(self, quick):
        with closing(self.approvals.connect()) as db:
            return [
                row[0]
                for row in db.execute(
                    """
                    SELECT id FROM task WHERE status='approved'
                    AND (json_type(request,'$.quick_openproject') IS NOT NULL)=?
                    ORDER BY coalesce(json_extract(request,'$.priority_followup'),0) DESC,id
                    """,
                    (quick,),
                )
            ]

    def has_priority(self):
        with closing(self.approvals.connect()) as db:
            return (
                db.execute(
                    "SELECT 1 FROM task WHERE status='approved' AND json_type(request,'$.priority_followup')='true' LIMIT 1"
                ).fetchone()
                is not None
            )

    def request_detail(self, request_id, task):
        with closing(self.approvals.connect()) as db, db:
            return db.execute(
                """
                INSERT INTO lark_task_detail(request_id,task_id,state)
                SELECT ?, id, 'ready' FROM task WHERE id=?
                ON CONFLICT(request_id) DO NOTHING
                """,
                (request_id, task),
            ).rowcount

    def claim_detail(self):
        with closing(self.approvals.connect()) as db, db:
            return db.execute(
                """
                UPDATE lark_task_detail SET state='sending' WHERE request_id=(
                    SELECT request_id FROM lark_task_detail WHERE state='ready' ORDER BY rowid LIMIT 1
                ) RETURNING request_id,task_id
                """
            ).fetchone()

    def finish_detail(self, request_id, card):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "UPDATE lark_task_detail SET state=?, card_id=? WHERE request_id=? AND state='sending'",
                ("sent" if card else "unconfirmed", card, request_id),
            )

    def view(self, task):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                """
                SELECT t.status,t.is_blocked,t.request,t.result,
                       coalesce(c.message,t.approval_post_id),r.session_id,d.chat,o.state
                FROM task t LEFT JOIN chat_turn c ON c.task_id=t.id
                LEFT JOIN dialog d ON d.id=c.dialog
                LEFT JOIN lark_task_run r ON r.task_id=t.id
                LEFT JOIN lark_openproject_write o ON o.task_id=t.id WHERE t.id=?
                """,
                (task,),
            ).fetchone()
            if not row:
                return None
            (
                status,
                blocked,
                request,
                result,
                message,
                session_id,
                chat,
                openproject_state,
            ) = row
            request = json.loads(request)
            events = db.execute(
                "SELECT label,detail FROM run_event WHERE task_id=? ORDER BY id DESC LIMIT 5",
                (task,),
            ).fetchall()
        return {
            "status": status,
            "is_blocked": blocked,
            "summary": request.get("summary", ""),
            "result": result,
            "message": message,
            "session_id": session_id,
            "chat": chat,
            "openproject_state": openproject_state,
            "events": events[::-1],
        }

    def card_task(self, card_id):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                "SELECT task_id FROM lark_task_detail WHERE card_id=? AND state='sent'",
                (card_id,),
            ).fetchone()
        return row[0] if row else None

    def cancel_queued(self, task):
        with closing(self.approvals.connect()) as db, db:
            if db.execute(
                "UPDATE task SET status='cancelled' WHERE id=? AND status='approved'",
                (task,),
            ).rowcount:
                db.execute(
                    "INSERT INTO run_event(task_id,kind,label) VALUES (?,'cancelled','已取消排队')",
                    (task,),
                )
                return True
        return False

    def interrupt(self, task):
        with closing(self.approvals.connect()) as db, db:
            return (
                db.execute(
                    """
                UPDATE lark_task_run SET interrupt=1 WHERE task_id=?
                  AND EXISTS (SELECT 1 FROM task WHERE id=? AND status='running')
                """,
                    (task, task),
                ).rowcount
                == 1
            )

    def interrupted(self, task):
        with closing(self.approvals.connect()) as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM lark_task_run WHERE task_id=? AND interrupt=1",
                    (task,),
                ).fetchone()
            )

    def session_scope(self, task):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                """
                SELECT d.notice,c.dialog FROM chat_turn c LEFT JOIN dialog d ON c.dialog=d.id
                WHERE c.task_id=?
                """,
                (task,),
            ).fetchone()
        if row and row[0] is not None:
            return f"task:{row[0]}"
        return f"dialog:{row[1]}" if row and row[1] is not None else f"task:{task}"

    def session(self, scope):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                "SELECT session_id FROM lark_codex_session WHERE scope=?", (scope,)
            ).fetchone()
            return row[0] if row else None

    def previous_scope(self, task):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                """
                SELECT s.scope FROM lark_task_run r JOIN lark_codex_session s ON r.session_id=s.session_id
                WHERE r.task_id=?
                """,
                (task,),
            ).fetchone()
        return json.loads(row[0])[1:] if row else None

    def save_session(self, task, scope, session_id):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "INSERT INTO lark_codex_session VALUES (?,?) ON CONFLICT(scope) DO UPDATE SET session_id=excluded.session_id",
                (scope, session_id),
            )
            db.execute(
                "INSERT INTO lark_task_run(task_id,session_id) VALUES (?,?) ON CONFLICT(task_id) DO UPDATE SET session_id=excluded.session_id",
                (task, session_id),
            )
