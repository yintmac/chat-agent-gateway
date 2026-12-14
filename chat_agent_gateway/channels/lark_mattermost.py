"""Dispatch Mattermost tasks and approved replies from the paired Lark chat."""

import json
from contextlib import closing
from hashlib import sha256

from ..notify import MATTERMOST, Api, BridgeError
from .mattermost import direct_channel, mattermost_identity, mm_id
from .mattermost_intent import Intent, classify
from .mattermost_watch import stored_token


def reply_body(text):
    return text if text.startswith("🤖") else f"🤖 {text}"


def draft_version(text):
    return sha256(text.encode()).hexdigest()


def verified_thread(request):
    prefix = f"{MATTERMOST}/_redirect/pl/"
    if not MATTERMOST or not request["source"].startswith(prefix):
        raise BridgeError("无法核对 Mattermost 原消息。")
    source_id = mm_id(request["source"].removeprefix(prefix))
    api = Api(MATTERMOST, f"Bearer {stored_token()}")
    author = mattermost_identity(api)
    original = api.request(f"/api/v4/posts/{source_id}")
    if (
        original.get("id") != source_id
        or original.get("channel_id") != request["channel_id"]
        or (original.get("root_id") or source_id) != request["root_id"]
        or original.get("delete_at")
        or original.get("message") != request["summary"]
    ):
        raise BridgeError("Mattermost 原消息已变动，请核对后在飞书补充指令。")
    return api, author


def verified_self_chat():
    if not MATTERMOST:
        raise BridgeError("请先配置 Mattermost。")
    api = Api(MATTERMOST, f"Bearer {stored_token()}")
    author = mattermost_identity(api)
    return api, author, direct_channel(api, author["id"], author["id"])


def acknowledge(request):
    api, account = verified_thread(request)
    post_id = mm_id(request["source"].rsplit("/", 1)[-1])
    reaction = {"user_id": account["id"], "post_id": post_id, "emoji_name": "eyes"}
    existing = api.request(f"/api/v4/posts/{post_id}/reactions")
    if existing is None:
        existing = []
    if not isinstance(existing, list) or not all(
        isinstance(item, dict) for item in existing
    ):
        raise BridgeError("无法核对 Mattermost 原消息上的表情。")
    if not any(
        all(item.get(key) == value for key, value in reaction.items())
        for item in existing
    ):
        receipt = api.request("/api/v4/reactions", reaction)
        if not isinstance(receipt, dict) or any(
            receipt.get(key) != value for key, value in reaction.items()
        ):
            raise BridgeError("Mattermost 未确认收到标记。")


class MattermostReplies:
    def __init__(self, approvals):
        self.approvals = approvals
        with closing(approvals.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS mattermost_reply (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id),
                    state TEXT NOT NULL,
                    post_id TEXT
                );
                CREATE TABLE IF NOT EXISTS mattermost_receipt (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id), state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mattermost_notice_refresh (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id),
                    revision INTEGER NOT NULL DEFAULT 1
                );
                CREATE TRIGGER IF NOT EXISTS refresh_mattermost_notice
                AFTER UPDATE OF status ON task
                WHEN NEW.status<>OLD.status AND OLD.status<>'posting' AND NEW.approval_post_id IS NOT NULL
                  AND EXISTS (SELECT 1 FROM event WHERE task_id=NEW.id AND id LIKE 'mm:%')
                BEGIN
                    INSERT INTO mattermost_notice_refresh(task_id) VALUES (NEW.id)
                    ON CONFLICT(task_id) DO UPDATE SET revision=revision+1;
                END;
            """)

    def enqueue_self_message(self, message_id, text, *, blocked=False):
        event_id = f"lark:mm-self:{message_id}"
        request = {
            "source": "",
            "topic": "mattermost-self",
            "mattermost_draft": True,
            "channel_id": None,
            "root_id": None,
            "recipient": None,
        }
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM event WHERE id=?", (event_id,)).fetchone():
                return
            task = db.execute(
                """
                INSERT INTO task(topic,request,status,result,is_blocked)
                VALUES (?,?,'ready',?,?)
                """,
                (request["topic"], json.dumps(request), text, blocked),
            ).lastrowid
            db.execute("INSERT INTO event VALUES (?,?)", (event_id, task))

    def finish_self_message(self, task_id, text):
        with closing(self.approvals.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE task SET topic='mattermost-self', status='ready', result=?, is_blocked=0,
                    request=json_set(request, '$.source', '', '$.topic', 'mattermost-self',
                        '$.mattermost_draft', json('true'))
                WHERE id=? AND status='running'
                  AND EXISTS (SELECT 1 FROM chat_turn WHERE task_id=task.id)
                """,
                (text, task_id),
            ).rowcount
            if changed != 1:
                raise ValueError(
                    "The Mattermost self-message must come from a running Lark turn"
                )

    def start_task(self, notice_id):
        with closing(self.approvals.connect()) as db, db:
            return (
                db.execute(
                    """
                UPDATE task SET status='approved', request=json_set(request,
                    '$.mattermost_draft',json('true'), '$.auto_route',json('true'),
                    '$.workspace',NULL, '$.recipient',NULL)
                WHERE approval_post_id=? AND status IN ('notified','discussed')
                  AND json_type(request,'$.mattermost_task')='true'
                  AND EXISTS (SELECT 1 FROM event WHERE task_id=task.id AND id LIKE 'mm:%')
                """,
                    (notice_id,),
                ).rowcount
                == 1
            )

    def start_manual_reply(self, notice_id):
        with closing(self.approvals.connect()) as db, db:
            return (
                db.execute(
                    """
                UPDATE task SET status='ready', result='', is_blocked=0,
                    request=json_set(request,'$.mattermost_draft',json('true'),
                        '$.mattermost_manual_reply',json('true'),'$.recipient',NULL)
                WHERE approval_post_id=? AND status IN ('notified','discussed')
                  AND EXISTS (SELECT 1 FROM event WHERE task_id=task.id AND id LIKE 'mm:%')
                """,
                    (notice_id,),
                ).rowcount
                == 1
            )

    @staticmethod
    def dirty_notice(db, task):
        db.execute(
            """
            INSERT INTO mattermost_notice_refresh(task_id) VALUES (?)
            ON CONFLICT(task_id) DO UPDATE SET revision=revision+1
            """,
            (task,),
        )

    def upgrade_notices(self, username):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """
                SELECT t.id,t.request FROM task t
                WHERE t.status IN ('notified','discussed') AND t.approval_post_id IS NOT NULL
                  AND json_type(t.request,'$.mattermost_notice_version') IS NULL
                  AND EXISTS (SELECT 1 FROM event WHERE task_id=t.id AND id LIKE 'mm:%')
                """
            ).fetchall()
            for task, payload in rows:
                request = json.loads(payload)
                intent = classify(
                    request["summary"],
                    recipient=username,
                    direct_message=request.get("direct_message", False),
                )
                request.update(
                    mattermost_notice_version=1, mattermost_task=intent is Intent.WORK
                )
                db.execute(
                    "UPDATE task SET request=? WHERE id=?", (json.dumps(request), task)
                )
                if request["mattermost_task"]:
                    self.dirty_notice(db, task)

    def notices_to_refresh(self):
        with closing(self.approvals.connect()) as db:
            return db.execute(
                """
                SELECT n.task_id,n.revision,t.approval_post_id,t.request,t.status,
                       t.is_blocked,r.state,a.state
                FROM mattermost_notice_refresh n JOIN task t ON n.task_id=t.id
                LEFT JOIN mattermost_reply r ON r.task_id=t.id
                LEFT JOIN mattermost_receipt a ON a.task_id=t.id
                ORDER BY n.task_id
                """
            ).fetchall()

    def notice_refreshed(self, task, revision):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "DELETE FROM mattermost_notice_refresh WHERE task_id=? AND revision=?",
                (task, revision),
            )

    def queue_receipt(self, notice_id):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT id FROM task WHERE approval_post_id=?
                AND EXISTS (SELECT 1 FROM event WHERE task_id=task.id AND id LIKE 'mm:%')
                """,
                (notice_id,),
            ).fetchone()
            if not row:
                return None
            task = row[0]
            db.execute(
                """
                INSERT INTO mattermost_receipt VALUES (?,'queued')
                ON CONFLICT(task_id) DO UPDATE SET state='queued'
                WHERE state='unconfirmed'
                """,
                (task,),
            )
            self.dirty_notice(db, task)
            return db.execute(
                "SELECT state FROM mattermost_receipt WHERE task_id=?", (task,)
            ).fetchone()[0]

    def claim_receipt(self):
        with closing(self.approvals.connect()) as db, db:
            row = db.execute(
                """
                UPDATE mattermost_receipt SET state='sending'
                WHERE task_id=(SELECT task_id FROM mattermost_receipt WHERE state='queued' ORDER BY task_id LIMIT 1)
                RETURNING task_id
                """
            ).fetchone()
            if not row:
                return None
            task = row[0]
            request = db.execute(
                "SELECT request FROM task WHERE id=?", (task,)
            ).fetchone()[0]
            return task, json.loads(request)

    def finish_receipt(self, task, state):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "UPDATE mattermost_receipt SET state=? WHERE task_id=? AND state='sending'",
                (state, task),
            )
            self.dirty_notice(db, task)

    def draft(self, task):
        with closing(self.approvals.connect()) as db:
            return db.execute(
                """
                SELECT json_extract(request,'$.source'),is_blocked,
                       coalesce(json_extract(request,'$.mattermost_manual_reply'),0)
                FROM task WHERE id=? AND json_type(request,'$.mattermost_draft')='true'
                """,
                (task,),
            ).fetchone()

    def draft_delivered(self, task, card_id, state="draft"):
        with closing(self.approvals.connect()) as db, db:
            updated = db.execute(
                """
                UPDATE task SET status='sent', result_post_id=?
                WHERE id=? AND status='sending' AND is_blocked=0
                """,
                (card_id, task),
            ).rowcount
            if updated != 1:
                raise ValueError("Mattermost draft is no longer being delivered")
            db.execute("INSERT INTO mattermost_reply VALUES (?,?,NULL)", (task, state))

    def change_draft(self, card_id, version, action, *, edited=None):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT r.task_id,r.state,t.result,json_extract(t.request,'$.source'),
                       coalesce(json_extract(t.request,'$.mattermost_manual_reply'),0)
                FROM mattermost_reply r JOIN task t ON t.id=r.task_id
                WHERE t.result_post_id=?
                """,
                (card_id,),
            ).fetchone()
            if row is None:
                return None
            task, state, text, source, manual = row
            if version != draft_version(text):
                return None
            if state in ("draft", "failed"):
                state = {
                    "approve": "queued",
                    "cancel": "cancelled",
                    "revise": "revise",
                    "rewrite": "rewrite",
                }.get(action, state)
            elif state in ("revise", "rewrite"):
                if action == "save" and edited is not None:
                    state, text = "draft", edited
                    db.execute("UPDATE task SET result=? WHERE id=?", (text, task))
                elif action == "cancel":
                    state = "cancelled"
            if manual and state == "cancelled":
                db.execute("DELETE FROM mattermost_reply WHERE task_id=?", (task,))
                db.execute(
                    """
                    UPDATE task SET status='notified', result=NULL, result_post_id=NULL,
                        request=json_remove(request,'$.mattermost_draft','$.mattermost_manual_reply')
                    WHERE id=?
                    """,
                    (task,),
                )
            else:
                db.execute(
                    "UPDATE mattermost_reply SET state=? WHERE task_id=?", (state, task)
                )
                if source:
                    self.dirty_notice(db, task)
            return state, text, source, manual

    def claim_reply(self):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                UPDATE mattermost_reply SET state='sending' WHERE task_id=(
                    SELECT r.task_id FROM mattermost_reply r JOIN task t ON t.id=r.task_id
                    WHERE r.state='queued' AND t.status='sent' ORDER BY r.task_id LIMIT 1
                ) RETURNING task_id
                """
            ).fetchone()
            if row is None:
                return None
            task = row[0]
            request, text, card_id = db.execute(
                """
                UPDATE task SET status='sending' WHERE id=?
                RETURNING request, result, result_post_id
                """,
                (task,),
            ).fetchone()
            return task, json.loads(request), text, card_id

    def finish_reply(self, task, state, post_id):
        with closing(self.approvals.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE mattermost_reply SET state=?, post_id=?
                WHERE task_id=? AND state='sending'
                """,
                (state, post_id, task),
            ).rowcount
            if changed != 1:
                raise ValueError("Mattermost reply is no longer being delivered")
            db.execute("UPDATE task SET status='sent' WHERE id=?", (task,))

    def recover_interrupted(self):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for (task,) in db.execute(
                "UPDATE mattermost_receipt SET state='unconfirmed' WHERE state='sending' RETURNING task_id"
            ).fetchall():
                self.dirty_notice(db, task)
            for (task,) in db.execute(
                "UPDATE mattermost_reply SET state='unconfirmed' WHERE state='sending' RETURNING task_id"
            ).fetchall():
                db.execute("UPDATE task SET status='sent' WHERE id=?", (task,))
            db.execute("""
                UPDATE task SET status='reply_unconfirmed'
                WHERE status='sending' AND json_type(request,'$.mattermost_draft')='true'
            """)
