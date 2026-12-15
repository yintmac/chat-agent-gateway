"""Durable, owner-initiated chat turns and their observable execution events."""

import json
import re
from contextlib import closing

from .notify import OPENPROJECT
from .openproject_queries import TICKET_TOPIC

IMAGE_INSTRUCTION = "请看一下我发的截图，说明里面的关键信息。"
FRESH_DIALOG = re.compile(r"^(?:新对话|新任务)(?=$|[\s：:，,])[\s：:，,]*")


class Conversations:
    def __init__(self, approvals):
        self.approvals = approvals
        with closing(approvals.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dialog (
                    id INTEGER PRIMARY KEY,
                    chat TEXT NOT NULL,
                    notice INTEGER REFERENCES task(id),
                    UNIQUE(chat, notice)
                );
                CREATE TABLE IF NOT EXISTS dialog_focus (
                    chat TEXT PRIMARY KEY, dialog INTEGER NOT NULL REFERENCES dialog(id)
                );
                CREATE TABLE IF NOT EXISTS chat_turn (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id),
                    dialog INTEGER REFERENCES dialog(id),
                    message TEXT UNIQUE NOT NULL
                );
                CREATE INDEX IF NOT EXISTS turn_by_dialog ON chat_turn(dialog, task_id);
                CREATE TABLE IF NOT EXISTS run_event (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL REFERENCES task(id),
                    at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    kind TEXT NOT NULL, label TEXT NOT NULL, detail TEXT
                );
                CREATE INDEX IF NOT EXISTS events_by_task ON run_event(task_id, id);
                CREATE TRIGGER IF NOT EXISTS record_run_transition
                AFTER UPDATE OF status ON task
                WHEN NEW.status <> OLD.status AND NEW.status IN ('approved','running','ready','sending','sent')
                BEGIN
                    INSERT INTO run_event(task_id,kind,label) VALUES (NEW.id, NEW.status,
                        CASE NEW.status WHEN 'approved' THEN '已进入队列'
                            WHEN 'running' THEN '开始处理'
                            WHEN 'ready' THEN CASE NEW.is_blocked WHEN 1 THEN '需要你核对' ELSE '回复已生成' END
                            WHEN 'sending' THEN '正在发送回复' WHEN 'sent' THEN '回复已送达' END);
                END;
            """)
            db.execute("BEGIN IMMEDIATE")
            if "detail" not in {
                row[1] for row in db.execute("PRAGMA table_info(run_event)")
            }:
                db.execute("ALTER TABLE run_event ADD COLUMN detail TEXT")

    def start_assignment(self, chat, card):
        return self.receive(
            chat,
            f"assignment:{card}",
            "请分析这张分配给我的 OpenProject 工单，核对相关代码和现状，在飞书给出结论和处理建议。不要直接修改工单或对外发送消息。",
            (card,),
            reply_to=card,
            assignment=True,
        )

    def receive(
        self,
        chat,
        message,
        text,
        references,
        *,
        image_keys=(),
        input_error=None,
        quick_openproject=None,
        reply_to=None,
        file_key=None,
        file_name=None,
        interrupt_task=None,
        openproject_write=None,
        continue_task=None,
        assignment=False,
    ):
        """Select the conversation and enqueue exactly once in the same transaction."""
        text = text.strip()
        if (
            not (text or image_keys or file_key or input_error)
            or not chat
            or not message
        ):
            return None
        fresh = FRESH_DIALOG.match(text)
        instruction = text[fresh.end() :] if fresh else text
        if not instruction and image_keys:
            instruction = IMAGE_INSTRUCTION
        if not instruction and file_key:
            instruction = "请阅读我发的文件并说明关键信息。"
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT task_id FROM chat_turn WHERE message=?", (message,)
            ).fetchone()
            if existing:
                return None if assignment else existing[0]
            if assignment:
                row = db.execute(
                    """
                    SELECT topic,request FROM task
                    WHERE approval_post_id=? AND status IN ('notified','discussed')
                      AND json_type(request,'$.openproject_assignment')='true'
                      AND EXISTS (SELECT 1 FROM event WHERE task_id=task.id AND id LIKE 'op:%')
                    """,
                    (reply_to,),
                ).fetchone()
                if (
                    not row
                    or not OPENPROJECT
                    or not (ticket := TICKET_TOPIC.fullmatch(row[0]))
                ):
                    return None
                original = json.loads(row[1])
                if original.get("source") != f"{OPENPROJECT}/work_packages/{ticket[1]}":
                    return None
            dialog = None
            quoted_turn = None
            note = input_error
            assess_dialog = False
            if references and not fresh and not note:
                dialog, quoted_turn = self._quoted_dialog(db, chat, references)
                if dialog is None:
                    note = (
                        "请先在原任务的卡片上选择会话，再补充要求。"
                        if quoted_turn is not None
                        else "找不到这条引用的上下文。请回复机器人的工单提醒，或在私聊中直接发完整需求。"
                    )
            elif not fresh and not note and quick_openproject is None:
                focus = db.execute(
                    "SELECT dialog FROM dialog_focus WHERE chat=?", (chat,)
                ).fetchone()
                dialog = focus[0] if focus else None
                assess_dialog = dialog is not None
            if note is None:
                if dialog is None:
                    dialog = db.execute(
                        "INSERT INTO dialog(chat) VALUES (?)", (chat,)
                    ).lastrowid
                if quick_openproject is None:
                    self._focus(db, chat, dialog)
                if not instruction:
                    note = "已开启新对话。把你的需求发给我。"

            source = db.execute(
                """
                SELECT t.request,t.result FROM dialog d JOIN task t ON t.id=d.notice WHERE d.id=?
            """,
                (dialog,),
            ).fetchone()
            context = json.loads(source[0]) if source else {}
            reference = context.get("summary", "")
            if context.get("update") and context["update"] not in reference:
                reference += "\n\n" + context["update"]
            if source and source[1]:
                reference += "\n\n此前的回复：\n" + source[1]
            request = {
                "source": context.get("source", "私聊"),
                "topic": context.get("topic", "chat"),
                "summary": instruction or text or "读取飞书图文消息",
                "reference": reference,
                "conversation": True,
                "workspace": None,
                "auto_route": True,
                "recipient": None,
                "channel_id": chat,
                "root_id": message,
            }
            if quoted_turn is not None:
                request["quoted_turn"] = quoted_turn
            if assess_dialog:
                request["assess_dialog"] = True
            if image_keys:
                request["lark_image_keys"] = list(image_keys)
            if file_key:
                request.update(lark_file_key=file_key, lark_file_name=file_name)
            if quick_openproject is not None:
                request["quick_openproject"] = quick_openproject
            if reply_to:
                request["lark_reply_to"] = reply_to
            if openproject_write:
                request["openproject_write"] = openproject_write
            if continue_task is not None:
                request["continue_task"] = continue_task
            if interrupt_task is not None and not note:
                changed = db.execute(
                    """
                    UPDATE lark_task_run SET interrupt=1 WHERE task_id=?
                      AND EXISTS (SELECT 1 FROM task WHERE id=? AND status='running')
                    """,
                    (interrupt_task, interrupt_task),
                ).rowcount
                if changed:
                    request["priority_followup"] = True
            blocked = dialog is None
            status, label = "approved", "收到消息，已进入队列"
            if note:
                status, label = "ready", "需要你核对" if blocked else "回复已生成"
            task = db.execute(
                """
                INSERT INTO task(topic,request,status,result,is_blocked) VALUES(?,?,?,?,?)
            """,
                (
                    request["topic"],
                    json.dumps(request, ensure_ascii=False),
                    status,
                    note,
                    int(blocked),
                ),
            ).lastrowid
            db.execute("INSERT INTO chat_turn VALUES(?,?,?)", (task, dialog, message))
            db.execute(
                "INSERT INTO run_event(task_id,kind,label) VALUES(?,?,?)",
                (task, status, label),
            )
            return task

    @staticmethod
    def _focus(db, chat, dialog):
        db.execute(
            "INSERT INTO dialog_focus VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET dialog=excluded.dialog",
            (chat, dialog),
        )

    def prepare_dialog_choice(self, task, reason):
        with closing(self.approvals.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE task SET status='dialog_choice_ready',
                    request=json_set(request,'$.dialog_choice_reason',?)
                WHERE id=? AND status='running'
                  AND json_type(request,'$.assess_dialog')='true'
                """,
                (reason, task),
            ).rowcount
            if changed != 1:
                raise ValueError(
                    "Conversation selection requires an undecided Lark turn"
                )

    def start_dialog_choice(self, task):
        with closing(self.approvals.connect()) as db, db:
            return db.execute(
                """
                UPDATE task SET status='sending' WHERE id=? AND status='dialog_choice_ready'
                RETURNING json_extract(request,'$.root_id'), json_extract(request,'$.summary'),
                          json_extract(request,'$.dialog_choice_reason')
                """,
                (task,),
            ).fetchone()

    def dialog_choice_posted(self, task, card_id):
        with closing(self.approvals.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE task SET status='awaiting_dialog_choice', approval_post_id=?
                WHERE id=? AND status='sending'
                  AND json_type(request,'$.dialog_choice_reason')='text'
                """,
                (card_id, task),
            ).rowcount
            if changed != 1:
                raise ValueError(
                    "Conversation selection card is no longer being delivered"
                )
            db.execute(
                "INSERT INTO run_event(task_id,kind,label) VALUES (?,'awaiting_dialog_choice','等待你选择会话')",
                (task,),
            )

    def recover_dialog_choices(self):
        with closing(self.approvals.connect()) as db, db:
            tasks = db.execute(
                """
                UPDATE task SET status='reply_unconfirmed'
                WHERE status='sending' AND json_type(request,'$.dialog_choice_reason')='text'
                RETURNING id
                """
            ).fetchall()
            db.executemany(
                """
                INSERT INTO run_event(task_id,kind,label,detail)
                VALUES (?,'reply_unconfirmed','回复送达未确认','会话选择卡发送期间网关中断')
                """,
                tasks,
            )

    def recover_tasks(self):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                UPDATE task SET status='ready', is_blocked=1,
                    result='任务执行期间网关中断。请核对已经完成的步骤，再补充要求继续。'
                WHERE status='running'
                """
            )
            tasks = db.execute(
                """
                UPDATE task SET status='reply_unconfirmed' WHERE status IN ('posting','sending')
                RETURNING id
                """
            ).fetchall()
            db.executemany(
                """
                INSERT INTO run_event(task_id,kind,label,detail)
                VALUES (?,'reply_unconfirmed','投递未确认','发送过程中网关中断，请核对原消息')
                """,
                tasks,
            )

    def choose_dialog(self, card_id, fresh):
        with closing(self.approvals.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT t.id, t.request, d.id, d.chat
                FROM task t JOIN chat_turn c ON c.task_id=t.id JOIN dialog d ON d.id=c.dialog
                WHERE t.approval_post_id=? AND t.status='awaiting_dialog_choice'
                """,
                (card_id,),
            ).fetchone()
            if not row:
                return None
            task, payload, dialog, chat = row
            request = json.loads(payload)
            request.pop("assess_dialog")
            request.pop("dialog_choice_reason")
            if fresh:
                dialog = db.execute(
                    "INSERT INTO dialog(chat) VALUES (?)", (chat,)
                ).lastrowid
                db.execute(
                    "UPDATE chat_turn SET dialog=? WHERE task_id=?", (dialog, task)
                )
                request.update(source="私聊", topic="chat", reference="")
            self._focus(db, chat, dialog)
            db.execute(
                "UPDATE task SET status='approved', topic=?, request=? WHERE id=?",
                (request["topic"], json.dumps(request, ensure_ascii=False), task),
            )
            return request["summary"]

    @staticmethod
    def _quoted_dialog(db, chat, references):
        for ref in dict.fromkeys(references):
            row = db.execute(
                """
                SELECT c.dialog,t.id,json_type(t.request,'$.dialog_choice_reason')
                FROM chat_turn c JOIN dialog d ON d.id=c.dialog
                JOIN task t ON t.id=c.task_id
                WHERE d.chat=? AND (c.message=? OR t.result_post_id=? OR t.approval_post_id=?)
            """,
                (chat, ref, ref, ref),
            ).fetchone()
            if row:
                return (None, row[1]) if row[2] else row[:2]
            notice = db.execute(
                """
                SELECT id FROM task WHERE (approval_post_id=? OR result_post_id=?)
                AND NOT EXISTS (SELECT 1 FROM chat_turn WHERE task_id=task.id)
            """,
                (ref, ref),
            ).fetchone()
            if notice:
                db.execute(
                    "INSERT INTO dialog(chat,notice) VALUES(?,?) ON CONFLICT(chat,notice) DO NOTHING",
                    (chat, notice[0]),
                )
                # An existing approval card can also be answered conversationally.
                db.execute(
                    "UPDATE task SET status='discussed' WHERE id=? AND status IN ('awaiting','notified')",
                    notice,
                )
                return db.execute(
                    "SELECT id FROM dialog WHERE chat=? AND notice=?", (chat, notice[0])
                ).fetchone()[0], None
        return None, None

    def history(self, task):
        """Stream all previous turns, releasing the read snapshot between pages."""
        cursor = 0
        while True:
            with closing(self.approvals.connect()) as db:
                rows = db.execute(
                    """
                    SELECT t.id,json_extract(t.request,'$.summary'),t.result,t.status
                    FROM chat_turn c
                    JOIN task t ON t.id=c.task_id
                    WHERE c.dialog=(SELECT dialog FROM chat_turn WHERE task_id=?)
                      AND c.task_id>? AND c.task_id<? AND t.result IS NOT NULL
                    ORDER BY c.task_id LIMIT 32
                """,
                    (task, cursor, task),
                ).fetchall()
            if not rows:
                return
            for cursor, instruction, answer, status in rows:
                turn = {"user": instruction}
                if status != "reply_unconfirmed":
                    turn["assistant"] = answer
                yield turn

    def notice_history(self, notice):
        cursor = 0
        while True:
            with closing(self.approvals.connect()) as db:
                rows = db.execute(
                    """
                    SELECT t.id,json_extract(t.request,'$.summary'),t.result,t.status
                    FROM dialog d JOIN chat_turn c ON c.dialog=d.id JOIN task t ON t.id=c.task_id
                    WHERE d.notice=? AND t.id>? ORDER BY t.id LIMIT 32
                    """,
                    (notice, cursor),
                ).fetchall()
            if not rows:
                return
            for cursor, instruction, result, status in rows:
                turn = {"user": instruction}
                if result is not None and status != "reply_unconfirmed":
                    turn["assistant"] = result
                yield turn

    def reply_target(self, task):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                """
                SELECT coalesce(json_extract(t.request,'$.lark_reply_to'),c.message)
                FROM chat_turn c JOIN task t ON t.id=c.task_id WHERE c.task_id=?
                """,
                (task,),
            ).fetchone()
        return row[0] if row else None

    def recent_ticket_turns(self, task, quoted_turn):
        """Read owner messages and OpenProject lookup context, newest first."""
        last = quoted_turn if quoted_turn is not None else task - 1
        with closing(self.approvals.connect()) as db:
            yield from db.execute(
                """
                SELECT json_extract(t.request,'$.summary'),
                    CASE WHEN t.status != 'reply_unconfirmed'
                        THEN json_extract(t.request,'$.openproject_ticket_id') END,
                    t.result IS NOT NULL
                        AND json_type(t.request,'$.openproject_ticket_id') IS NOT NULL
                FROM chat_turn c JOIN task t ON t.id=c.task_id
                WHERE c.dialog=(SELECT dialog FROM chat_turn WHERE task_id=?)
                  AND c.task_id<=?
                ORDER BY c.task_id DESC
                """,
                (task, last),
            )

    def remember_openproject_ticket(self, task, ticket_id):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                """
                UPDATE task SET request=json_set(request,'$.openproject_ticket_id',?)
                WHERE id=? AND status='running'
                """,
                (ticket_id, task),
            )

    def mark_reply_unconfirmed(self, task, detail):
        with closing(self.approvals.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE task SET status='reply_unconfirmed'
                WHERE id=? AND status='sending'
                  AND (EXISTS (SELECT 1 FROM chat_turn WHERE task_id=task.id)
                       OR json_type(request,'$.mattermost_draft')='true')
                """,
                (task,),
            ).rowcount
            if changed:
                db.execute(
                    """
                    INSERT INTO run_event(task_id,kind,label,detail)
                    VALUES (?,'reply_unconfirmed','回复送达未确认',?)
                    """,
                    (task, detail),
                )
            return changed == 1

    def progress(self, task, label, *, detail=None):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                """INSERT INTO run_event(task_id,kind,label,detail)
                          SELECT id,'step',?,? FROM task WHERE id=? AND status='running'""",
                (label, detail, task),
            )
