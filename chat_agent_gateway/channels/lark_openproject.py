"""Prepare and apply individually approved OpenProject changes."""

import json
import re
from contextlib import closing

from ..notify import ApiError, BridgeError


COMMENT = re.compile(
    r"(?:给\s*)?(?:OP\s*)?工单\s*#?([1-9][0-9]{0,17})\s*(?:添加|写)?评论\s*[:：]\s*(.+)",
    re.I | re.S,
)
STATUS = re.compile(
    r"(?:把\s*)?(?:OP\s*)?工单\s*#?([1-9][0-9]{0,17})\s*(?:的)?状态\s*(?:改为|更新为|设为)\s*([^\n]+)",
    re.I,
)


def parse_change(text):
    if match := COMMENT.fullmatch(text):
        return {"ticket": int(match[1]), "kind": "comment", "value": match[2].strip()}
    if match := STATUS.fullmatch(text):
        return {
            "ticket": int(match[1]),
            "kind": "status",
            "value": match[2].strip(' 「」“”"'),
        }
    return None


def prepare(api, change):
    ticket = change["ticket"]
    path = f"/api/v3/work_packages/{ticket}"
    work = api.request(path)
    if work.get("id") != ticket or not isinstance(work.get("subject"), str):
        raise BridgeError("无法核对要更新的 OpenProject 工单。")
    value = change["value"]
    if not value or len(value) > 3500:
        raise BridgeError("请输入 3500 字以内的评论或完整状态名。")
    plan = {**change, "subject": work["subject"]}
    if change["kind"] == "comment":
        return plan
    current = work.get("_links", {}).get("status", {})
    version = work.get("lockVersion")
    if type(version) is not int or not current.get("href"):
        raise BridgeError("无法核对工单的当前状态和版本。")
    matching = []
    seen = set()
    url = "/api/v3/statuses"
    while url:
        if url in seen or not re.fullmatch(r"/api/v3/statuses(?:\?[^#]*)?", url):
            raise BridgeError("无法完整读取 OpenProject 状态列表。")
        seen.add(url)
        page = api.request(url)
        elements = page.get("_embedded", {}).get("elements")
        if not isinstance(elements, list):
            raise BridgeError("OpenProject 未返回状态列表。")
        matching.extend(item for item in elements if item.get("name") == value)
        url = page.get("_links", {}).get("nextByOffset", {}).get("href")
    if len(matching) != 1 or type(matching[0].get("id")) is not int:
        raise BridgeError("请提供 OpenProject 上唯一的完整状态名。")
    target = f"/api/v3/statuses/{matching[0]['id']}"
    if target == current["href"]:
        raise BridgeError("工单已是这个状态。")
    return {
        **plan,
        "target": target,
        "version": version,
        "previous": current.get("title") or current["href"],
    }


def apply_change(api, plan):
    path = f"/api/v3/work_packages/{plan['ticket']}"
    if plan["kind"] == "comment":
        response = api.request(
            f"{path}/activities", {"comment": {"raw": plan["value"]}}
        )
        if (
            type(response.get("id")) is not int
            or response.get("comment", {}).get("raw") != plan["value"]
        ):
            raise BridgeError("OpenProject 评论回执无法核对。")
        return
    response = api.request(
        path,
        {
            "lockVersion": plan["version"],
            "_links": {"status": {"href": plan["target"]}},
        },
        method="PATCH",
    )
    if (
        response.get("id") != plan["ticket"]
        or response.get("_links", {}).get("status", {}).get("href") != plan["target"]
    ):
        raise BridgeError("OpenProject 状态更新回执无法核对。")


class OpenProjectWrites:
    def __init__(self, approvals):
        self.approvals = approvals
        with closing(approvals.connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS lark_openproject_write (
                    task_id INTEGER PRIMARY KEY REFERENCES task(id),
                    card_id TEXT UNIQUE, plan TEXT NOT NULL, state TEXT NOT NULL
                )
            """)
            db.execute(
                "UPDATE lark_openproject_write SET state='unconfirmed' WHERE state='sending'"
            )

    def draft(self, task, plan):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "INSERT INTO lark_openproject_write(task_id,plan,state) VALUES (?,?,'ready')",
                (task, json.dumps(plan, ensure_ascii=False)),
            )

    def plan(self, task):
        with closing(self.approvals.connect()) as db:
            row = db.execute(
                "SELECT plan FROM lark_openproject_write WHERE task_id=? AND state='ready'",
                (task,),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def posted(self, task, card):
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "UPDATE lark_openproject_write SET state='awaiting',card_id=? WHERE task_id=? AND state='ready'",
                (card, task),
            )
            db.execute(
                "UPDATE task SET status='sent',result_post_id=? WHERE id=? AND status='sending'",
                (card, task),
            )

    def select(self, card, approve):
        state = "queued" if approve else "cancelled"
        with closing(self.approvals.connect()) as db, db:
            row = db.execute(
                "UPDATE lark_openproject_write SET state=? WHERE card_id=? AND state='awaiting' RETURNING plan",
                (state, card),
            ).fetchone()
        return (json.loads(row[0]), state) if row else None

    def claim(self):
        with closing(self.approvals.connect()) as db, db:
            row = db.execute("""
                UPDATE lark_openproject_write SET state='sending' WHERE task_id=(
                  SELECT task_id FROM lark_openproject_write WHERE state='queued'
                  ORDER BY task_id LIMIT 1
                ) RETURNING task_id,card_id,plan
            """).fetchone()
        return (row[0], row[1], json.loads(row[2])) if row else None

    def publish(self, api, task, plan):
        state = "sent"
        try:
            if api is None:
                raise BridgeError("OpenProject 尚未配置。")
            apply_change(api, plan)
        except ApiError as error:
            state = (
                "failed"
                if error.status in (400, 401, 403, 404, 409, 412, 422)
                else "unconfirmed"
            )
        except (BridgeError, OSError, ValueError):
            state = "unconfirmed"
        with closing(self.approvals.connect()) as db, db:
            db.execute(
                "UPDATE lark_openproject_write SET state=? WHERE task_id=? AND state='sending'",
                (state, task),
            )
        return state
