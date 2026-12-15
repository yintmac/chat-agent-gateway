import asyncio
import atexit
import json
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger
from lark_oapi.ws import client as lark_ws

from chat_agent_gateway.channels import lark as pilot
from chat_agent_gateway.channels import lark_mattermost
from chat_agent_gateway.backends import codex
from chat_agent_gateway.openproject_watch import OpenProjectReport
from chat_agent_gateway.approval import Approvals, Reply, Request
from chat_agent_gateway.channels import lark_progress
from chat_agent_gateway.channels.mattermost_watch import catch_up, enqueue_notification
from chat_agent_gateway.notify import (
    MATTERMOST,
    OPENPROJECT,
    OPENPROJECT_USER_ID,
    BridgeError,
    write_state,
)

OWNER = "ou_owner"
INBOX = "lark-inbox"
POST_ID = "om_approval"


@atexit.register
def close_test_websocket_loop():
    # lark-oapi creates its event loop on import, even when transport is mocked.
    if not lark_ws.loop.is_running() and not lark_ws.loop.is_closed():
        lark_ws.loop.close()


def callback(
    action, *, owner=OWNER, post_id=POST_ID, diagnostic="", version=None, body=None
):
    return P2CardActionTrigger(
        {
            "event": {
                "operator": {"open_id": owner},
                "context": {"open_message_id": post_id, "open_chat_id": "oc_dm"},
                "action": {
                    "value": {
                        "decision": action,
                        "diagnostic": diagnostic,
                        "version": version,
                    },
                    "form_value": {"body": body},
                },
            }
        }
    )


def direct_message(
    text,
    *,
    owner=OWNER,
    chat_type="p2p",
    chat="oc_dm",
    message="om_user",
    parent=None,
    root=None,
    sender_type="user",
):
    return P2ImMessageReceiveV1(
        {
            "event": {
                "sender": {"sender_type": sender_type, "sender_id": {"open_id": owner}},
                "message": {
                    "chat_type": chat_type,
                    "message_type": "text",
                    "chat_id": chat,
                    "message_id": message,
                    "parent_id": parent,
                    "root_id": root,
                    "content": json.dumps({"text": text}),
                },
            }
        }
    )


class LarkPilotTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.approvals = Approvals(self.path / "approved.sqlite", OWNER, INBOX)
        self.source = f"{OPENPROJECT}/work_packages/123"
        self.request = Request("op:1", "ticket:123", self.source, "Ticket #123", "", "")
        self.messages = Mock()
        self.messages.send.side_effect = [POST_ID, "om_result"]
        self.messages.reply.return_value = "om_reply"
        self.run_job = AsyncMock(return_value=("已核对。", False))
        self.op = Mock()
        self.pilot = pilot.LarkChannel(
            self.op,
            self.messages,
            self.approvals,
            self.path / "cursor",
            run_job=self.run_job,
        )

    def pending_legacy_card(self):
        task = self.approvals.enqueue(self.request)
        self.approvals.start_approval(task)
        self.approvals.record_approval_scope(task, None, auto_route=True)
        self.approvals.approval_posted(task, POST_ID)
        return task

    def test_local_codex_is_enabled_only_for_paired_owner_conversations(self):
        with patch.object(
            pilot, "SETTINGS", replace(pilot.SETTINGS, lark_use_local_codex=True)
        ):
            self.pilot.receive_message(
                direct_message("日志", owner="ou_other", message="other")
            )
            self.pilot.receive_message(
                direct_message("日志", chat_type="group", message="group")
            )
            self.pilot.receive_message(direct_message("查看 UAT 日志"))
            asyncio.run(self.pilot.execute())
            self.run_job.assert_awaited_once()
            self.assertIs(self.run_job.await_args.args[0]["use_local_codex"], True)

            legacy = {"source": self.source, "summary": "核对工单"}
            asyncio.run(self.pilot.run_task(99, legacy))
            self.assertNotIn("use_local_codex", self.run_job.await_args.args[0])

    def test_progress_command_is_private_and_does_not_enqueue_work(self):
        for ignored in (
            direct_message("进度", owner="ou_other"),
            direct_message("进度", chat_type="group"),
            direct_message("进度", message=None),
        ):
            self.pilot.receive_message(ignored)
        self.pilot.board.refresh()
        self.messages.send_progress_card.assert_not_called()

        self.messages.send_progress_card.return_value = ("om_board", 123)
        command = direct_message(" 进度 ", parent="om_old")
        self.pilot.receive_message(command)
        self.pilot.receive_message(command)
        self.pilot.board.refresh()
        self.messages.send_progress_card.assert_called_once()
        args, kwargs = self.messages.send_progress_card.call_args
        self.assertEqual((args[0], kwargs["uuid"]), ("oc_dm", "om_user-progress"))
        self.assertTrue(args[1]["config"]["update_multi"])
        self.assertFalse(args[1]["config"]["enable_forward"])
        self.assertEqual(self.approvals.tasks_in("approved"), [])

        restarted = lark_progress.ProgressBoard(self.approvals, self.messages)
        restarted.request("oc_dm", "om_later")
        restarted.refresh()
        self.messages.send_progress_card.assert_called_once()
        self.messages.update_card.assert_called_once()
        self.assertEqual(self.messages.update_card.call_args.args[0], "om_board")
        self.assertIn(
            "openChatId=oc_dm&position=123", self.messages.reply.call_args.args[1]
        )
        restarted.refresh()
        self.messages.update_card.assert_called_once()

    def test_owner_openproject_query_reads_all_pages_and_replies_without_codex(self):
        next_page = "/api/v3/work_packages?offset=2"

        def page(ticket_id, next_path=None):
            return {
                "total": 2,
                "_links": {"nextByOffset": {"href": next_path}} if next_path else {},
                "_embedded": {
                    "elements": [
                        {
                            "id": ticket_id,
                            "subject": f"Ticket {ticket_id}",
                            "_links": {
                                "assignee": {
                                    "href": f"/api/v3/users/{OPENPROJECT_USER_ID}"
                                },
                                "status": {"title": "In progress"},
                            },
                        }
                    ]
                },
            }

        self.op.request.side_effect = [page(10, next_page), page(20)]
        incoming = direct_message("查一下op 上有我什么没关闭的ticket")
        self.pilot.receive_message(incoming)
        self.pilot.receive_message(incoming)
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_not_called()
        self.assertEqual(self.op.request.call_count, 2)
        self.assertEqual(self.op.request.call_args.args, (next_page,))
        self.messages.reply.assert_called_once()
        root, text = self.messages.reply.call_args.args
        self.assertEqual(root, "om_user")
        self.assertIn("2 条未关闭工单", text)
        for number in (10, 20):
            self.assertIn(f"#{number} Ticket {number} · In progress", text)
            self.assertIn(f"{OPENPROJECT}/work_packages/{number}", text)

    def test_short_query_runs_while_regular_task_is_waiting(self):
        self.pilot.receive_message(direct_message("核对仓库", message="om_main"))
        (main,) = self.approvals.tasks_in("approved")
        self.approvals.claim(main)
        self.op.request.return_value = {
            "total": 0,
            "_links": {},
            "_embedded": {"elements": []},
        }
        self.pilot.receive_message(direct_message("我的工单", message="om_quick"))
        asyncio.run(self.pilot.execute(quick=True))
        self.pilot.deliver()
        self.assertEqual(self.approvals.tasks_in("running"), [main])
        self.assertEqual(self.messages.reply.call_args.args[0], "om_quick")
        self.run_job.assert_not_called()

    def test_task_detail_can_cancel_a_queued_task(self):
        self.pilot.receive_message(direct_message("核对仓库", message="om_main"))
        (task,) = self.approvals.tasks_in("approved")
        self.pilot.receive_message(
            direct_message(f"任务 #{task}", message="om_details")
        )
        self.pilot.deliver()
        card = self.messages.send.call_args.args[1]
        self.assertIn("取消排队", json.dumps(card, ensure_ascii=False))
        self.pilot.receive(callback("取消排队", post_id=POST_ID))
        asyncio.run(self.pilot.execute())
        self.assertEqual(self.approvals.tasks_in("cancelled"), [task])
        self.run_job.assert_not_called()

    def test_openproject_comment_waits_for_approval_and_posts_once(self):
        self.op.request.side_effect = [
            {"id": 123, "subject": "审核测试"},
            {"id": 456, "comment": {"raw": "已核对。"}},
        ]
        self.messages.reply_card.return_value = "om_op_plan"
        self.pilot.receive_message(
            direct_message("给工单 #123 评论：已核对。", message="om_write")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.op.request.assert_called_once_with("/api/v3/work_packages/123")
        card = self.messages.reply_card.call_args.args[1]
        self.assertIn("批准工单更新", json.dumps(card, ensure_ascii=False))
        self.pilot.receive(
            callback("批准工单更新", post_id="om_op_plan", owner="ou_other")
        )
        self.pilot.deliver()
        self.assertEqual(self.op.request.call_count, 1)
        self.pilot.receive(callback("批准工单更新", post_id="om_op_plan"))
        self.pilot.receive(callback("批准工单更新", post_id="om_op_plan"))
        self.pilot.deliver()
        self.pilot.deliver()
        self.assertEqual(
            self.op.request.call_args_list,
            [
                call("/api/v3/work_packages/123"),
                call(
                    "/api/v3/work_packages/123/activities",
                    {"comment": {"raw": "已核对。"}},
                ),
            ],
        )
        self.run_job.assert_not_awaited()

    def test_openproject_status_uses_the_version_shown_at_approval(self):
        self.op.request.side_effect = [
            {
                "id": 123,
                "subject": "审核测试",
                "lockVersion": 4,
                "_links": {"status": {"href": "/api/v3/statuses/1", "title": "新建"}},
            },
            {"_embedded": {"elements": [{"name": "已解决", "id": 2}]}},
            {"id": 123, "_links": {"status": {"href": "/api/v3/statuses/2"}}},
        ]
        self.messages.reply_card.return_value = "om_op_plan"
        self.pilot.receive_message(
            direct_message("把工单 #123 的状态改为「已解决」", message="om_write")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.assertEqual(self.op.request.call_count, 2)
        self.pilot.receive(callback("批准工单更新", post_id="om_op_plan"))
        self.pilot.deliver()
        self.op.request.assert_called_with(
            "/api/v3/work_packages/123",
            {"lockVersion": 4, "_links": {"status": {"href": "/api/v3/statuses/2"}}},
            method="PATCH",
        )

    def test_openproject_query_failure_returns_an_error_without_codex(self):
        self.op.request.side_effect = BridgeError("OpenProject 请求超时")
        self.pilot.receive_message(
            direct_message("我还有哪些未关闭的 OpenProject 工单？")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_not_called()
        self.messages.reply.assert_called_once_with(
            "om_user", "这次处理卡住了。OpenProject 请求超时"
        )

    def test_conversation_runs_without_openproject_and_requires_it_for_ticket_queries(
        self,
    ):
        self.pilot.op = None
        self.pilot.receive_message(direct_message("你好"))
        self.pilot.receive_message(
            direct_message("查一下 OP 上我有哪些未关闭工单", message="om_tickets")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_awaited_once()
        self.messages.reply.assert_any_call(
            "om_tickets", "这次处理卡住了。请先配置 OpenProject，再查询名下工单。"
        )

    def select_openproject(self, *selections):
        self.run_job.side_effect = codex.run_codex
        self.enterContext(
            patch.object(codex, "repository_catalog", return_value=({}, {}))
        )
        return self.enterContext(
            patch.object(
                codex,
                "codex_output",
                new=AsyncMock(
                    side_effect=[
                        json.dumps(
                            {
                                "mode": "openproject_read",
                                "reason": "需要查询工单",
                                "repository": None,
                                "evidence_file": None,
                                "openproject_read": {
                                    "action": action,
                                    "argument": argument,
                                },
                            }
                        )
                        for action, argument in selections
                    ]
                ),
            )
        )

    def test_english_request_for_assigned_tickets_uses_openproject(self):
        output = self.select_openproject(("assigned_open", None))
        self.op.request.return_value = {
            "total": 0,
            "_links": {},
            "_embedded": {"elements": []},
        }
        self.pilot.receive_message(direct_message("Which open work packages are mine?"))
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        output.assert_awaited_once()
        self.op.request.assert_called_once()
        self.messages.reply.assert_called_once_with(
            "om_user", "OpenProject 当前没有分配给你的未关闭工单。"
        )

    def mock_ticket_progress(self):
        def request(path):
            ticket_id = int(path.split("/")[4])
            return {
                "id": ticket_id,
                "subject": f"工单 {ticket_id}",
                "updatedAt": "2026-01-16T10:00:00Z",
                "percentageDone": 20,
                "_links": {
                    "assignee": {"title": "Alex Example"},
                    "status": {"title": "In progress"},
                },
            }

        def activities(path, *, extra_headers):
            ticket_path = path.removesuffix("/activities")
            items = [
                {
                    "id": activity_id,
                    "createdAt": f"2026-01-{day}T10:00:00Z",
                    "comment": {"raw": comment},
                    "_links": {"workPackage": {"href": ticket_path}},
                }
                for activity_id, day, comment in (
                    (30, "16", ""),
                    (20, "15", "更新后的排查结论\n第二段"),
                    (10, "14", "已更正的旧结论"),
                )
            ]
            return {
                "total": len(items),
                "_links": {},
                "_embedded": {"elements": items},
            }, {}

        self.op.request.side_effect = request
        self.op.request_with_headers.side_effect = activities

    def test_pasted_ticket_and_follow_up_both_read_live_progress(self):
        output = self.select_openproject(*[("ticket_progress", "73018")] * 2)
        self.mock_ticket_progress()
        self.pilot.receive_message(
            direct_message("#73018 [QA][Demo] 重启后任务卡片没有刷新")
        )
        self.pilot.receive_message(
            direct_message("Any movement on that one?", message="om_follow_up")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        self.assertEqual(output.await_count, 2)
        self.assertEqual(
            self.run_job.await_args.args[0]["openproject_scope"],
            {"current_message_ids": (), "conversation_ticket_ids": ("73018",)},
        )
        path = "/api/v3/work_packages/73018"
        self.assertEqual(self.op.request.call_args_list, [call(path), call(path)])
        self.assertEqual(self.op.request_with_headers.call_count, 2)
        self.op.request_with_headers.assert_called_with(
            path + "/activities", extra_headers=None
        )
        self.assertEqual(self.messages.reply.call_count, 2)
        target, result = self.messages.reply.call_args.args
        self.assertEqual(target, "om_follow_up")
        self.assertIn("状态 In progress · 负责人 Alex Example · 进度 20%", result)
        self.assertIn("更新后的排查结论\n第二段", result)
        self.assertNotIn("已更正的旧结论", result)
        self.assertIn(f"{OPENPROJECT}/work_packages/73018/activity", result)

    def test_ticket_follow_up_honors_quoted_turn_and_new_dialog(self):
        output = self.select_openproject(
            *(
                ("ticket_progress", ticket_id)
                for ticket_id in ("123", "456", "123", "123", "123")
            )
        )
        self.mock_ticket_progress()
        for message, text, parent in (
            ("om_old", "#123", None),
            ("om_new", "查一下 456 的状态", None),
            ("om_quote", "这张工单到哪一步了？", "om_old"),
            ("om_continue", "这单现在怎么样了？", None),
            ("om_fresh", "新对话 这张工单的进展？", None),
        ):
            self.pilot.receive_message(
                direct_message(text, message=message, parent=parent)
            )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        self.assertEqual(
            self.op.request.call_args_list,
            [
                call(f"/api/v3/work_packages/{ticket}")
                for ticket in (123, 456, 123, 123)
            ],
        )
        self.messages.reply.assert_called_with(
            "om_fresh", "请提供要查看的 OpenProject 工单号。"
        )
        self.assertEqual(output.await_count, 5)
        self.assertEqual(
            [
                call.args[0]["openproject_scope"]["conversation_ticket_ids"]
                for call in self.run_job.await_args_list
            ],
            [(), ("123",), ("123",), ("123",), ()],
        )

    def test_ticket_follow_up_with_multiple_candidates_requires_an_id(self):
        output = self.select_openproject(
            ("ticket_progress", None), ("ticket_progress", None)
        )
        self.pilot.receive_message(direct_message("看一下 #123 和 #456 的进度"))
        self.pilot.receive_message(
            direct_message("这条工单有什么进展？", message="om_next")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        self.op.request.assert_not_called()
        self.assertEqual(output.await_count, 2)
        self.messages.reply.assert_called_with(
            "om_next", "请提供要查看的 OpenProject 工单号。"
        )

    def test_ticket_progress_does_not_summarize_an_incomplete_activity_page(self):
        output = self.select_openproject(("ticket_progress", "73018"))
        self.mock_ticket_progress()
        self.op.request_with_headers.side_effect = None
        self.op.request_with_headers.return_value = (
            {"total": 2, "_links": {}, "_embedded": {"elements": []}},
            {},
        )
        self.pilot.receive_message(
            direct_message(f"看下{OPENPROJECT}/work_packages/73018/activity的进度")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        output.assert_awaited_once()
        self.messages.reply.assert_called_once_with(
            "om_user",
            "这次处理卡住了。查询 OpenProject 工单 #73018 失败。OpenProject 工单活动返回不完整。",
        )

    def test_failed_title_search_cannot_reuse_an_old_ticket_on_follow_up(self):
        self.select_openproject(
            ("ticket_progress", "123"),
            ("search_title", "UAT regression"),
            ("ticket_progress", "123"),
        )
        self.mock_ticket_progress()
        ticket_response = self.op.request.side_effect

        def request(path):
            if path.startswith("/api/v3/work_packages?"):
                raise BridgeError("OpenProject 请求超时")
            return ticket_response(path)

        self.op.request.side_effect = request
        for message, text in (
            ("om_old", "#123"),
            ("om_search", "Find the ticket titled UAT regression"),
            ("om_follow", "Is it still open?"),
        ):
            self.pilot.receive_message(direct_message(text, message=message))
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        self.assertEqual(self.op.request.call_count, 2)
        self.messages.reply.assert_called_with(
            "om_follow", "请提供要查看的 OpenProject 工单号。"
        )

    def test_owner_can_find_a_ticket_by_title_without_knowing_its_id(self):
        output = self.select_openproject(
            ("search_title", "demo-os 上生产"), ("ticket_progress", "20")
        )
        next_page = "/api/v3/work_packages?offset=2"

        def page(ticket_id, subject, next_path=None):
            return {
                "total": 2,
                "_links": {"nextByOffset": {"href": next_path}} if next_path else {},
                "_embedded": {
                    "elements": [
                        {
                            "id": ticket_id,
                            "subject": subject,
                            "_links": {"status": {"title": "New"}},
                        }
                    ]
                },
            }

        title = "[Release] Demo OS 生产切换检查"
        self.op.request.side_effect = [
            page(10, "[Demo OS] 测试环境验收", next_page),
            page(20, title),
        ]
        self.pilot.receive_message(direct_message("找一下demo-os上生产的ticket是什么"))
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()

        output.assert_awaited_once()
        first, second = [call.args[0] for call in self.op.request.call_args_list]
        params = parse_qs(urlsplit(first).query)
        self.assertEqual(
            json.loads(params["filters"][0]),
            [{"subject": {"operator": "~", "values": ["demo"]}}],
        )
        self.assertIn("elements/status", params["select"][0])
        self.assertEqual(second, next_page)
        self.messages.reply.assert_called_once_with(
            "om_user",
            f"OpenProject 按标题关键词找到 1 条工单。\n\n"
            f"#20 {title} · New\n{OPENPROJECT}/work_packages/20",
        )
        self.mock_ticket_progress()
        self.pilot.receive_message(
            direct_message("查一下这个ticket", message="om_follow")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.assertEqual(output.await_count, 2)
        self.op.request.assert_called_with("/api/v3/work_packages/20")

    def test_ticket_search_with_incomplete_pages_does_not_return_matches(self):
        output = self.select_openproject(("search_title", "Demo-OS 上生产"))
        self.op.request.return_value = {
            "total": 2,
            "_links": {},
            "_embedded": {
                "elements": [
                    {
                        "id": 10,
                        "subject": "[Demo OS] 生产切换",
                        "_links": {"status": {"title": "New"}},
                    }
                ]
            },
        }
        self.pilot.receive_message(
            direct_message("找一下 Demo-OS 上生产的工单是哪张？")
        )
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        output.assert_awaited_once()
        self.messages.reply.assert_called_once_with(
            "om_user", "这次处理卡住了。OpenProject 工单列表不完整。"
        )

    def test_openproject_query_reports_lark_limit_without_returning_a_partial_list(
        self,
    ):
        self.pilot.receive_message(direct_message("OpenProject 上我名下的未关闭工单"))
        with (
            patch.object(pilot, "LARK_TEXT_LIMIT_BYTES", 150),
            patch.object(
                pilot,
                "assigned_open_ticket_report",
                return_value=OpenProjectReport("工单\n" * 150, 80),
            ),
        ):
            asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_not_called()
        self.messages.reply.assert_called_once_with(
            "om_user",
            "这次处理卡住了。OpenProject 查到 80 条未关闭工单，完整列表超过 Lark 单条文本上限。",
        )

    def test_openproject_query_cannot_be_triggered_by_other_users_or_mixed_commands(
        self,
    ):
        question = "OP 上我名下的未关闭工单"
        self.pilot.receive_message(direct_message(question, owner="ou_other"))
        self.pilot.receive_message(
            direct_message("查一下 OP 上我名下未关闭的工单，再关闭它们")
        )
        asyncio.run(self.pilot.execute())
        self.op.request.assert_not_called()
        self.run_job.assert_awaited_once()

    def test_board_does_not_patch_automatically_until_visible_progress_changes(self):
        self.messages.send_progress_card.return_value = ("om_board", 123)
        self.pilot.receive_message(direct_message("检查项目", message="om_task"))
        task = self.approvals.tasks_in("approved")[0]
        self.approvals.claim(task)
        self.pilot.dialogs.progress(task, "开始检查")

        board = self.pilot.board
        board.request("oc_dm", "om_open")
        with patch.object(lark_progress, "time", return_value=1000):
            board.refresh()
        with patch.object(lark_progress, "time", return_value=1200):
            board.refresh()
            board.refresh()
            self.messages.update_card.assert_not_called()

            self.pilot.dialogs.progress(task, "已核对配置")
            board.refresh()
            board.refresh()
        self.messages.update_card.assert_called_once()
        card = self.messages.update_card.call_args.args[1]
        self.assertIn("已核对配置", card["elements"][0]["text"]["content"])

    def test_board_updates_during_execution_and_preserves_result_delivery(self):
        self.messages.send_progress_card.return_value = ("om_board", 123)

        async def scenario():
            running = asyncio.Event()
            finish = asyncio.Event()

            async def run_job(request, *, progress):
                progress("正在运行测试")
                running.set()
                await finish.wait()
                return "请核对失败项。", True

            self.pilot.run_job = run_job
            self.pilot.receive_message(direct_message("检查项目", message="om_task"))
            worker = asyncio.create_task(self.pilot.execute())
            try:
                await asyncio.wait_for(running.wait(), 3)
                self.pilot.receive_message(direct_message("下一条", message="om_next"))
                self.pilot.receive_message(direct_message("进度"))
                await asyncio.to_thread(self.pilot.board.refresh)
                _, card = self.messages.send_progress_card.call_args.args
                active, queued, recent, *_ = card["elements"]
                self.assertIn("检查项目", active["text"]["content"])
                self.assertIn("正在运行测试", active["text"]["content"])
                self.assertIn("已用", active["text"]["content"])
                self.assertIn("排队中 · 1\n#2 下一条", queued["text"]["content"])
                self.assertTrue(recent["text"]["content"].endswith("暂无"))
                self.assertFalse(worker.done())
            finally:
                finish.set()
                await worker

            self.pilot.deliver()
            await asyncio.to_thread(self.pilot.board.refresh)
            self.messages.reply.assert_called_once_with("om_task", "请核对失败项。")
            message, card = self.messages.update_card.call_args.args
            self.assertEqual(message, "om_board")
            self.assertIn("检查项目 · 受阻", card["elements"][2]["text"]["content"])
            self.assertIn("最后更新", card["elements"][-1]["elements"][0]["content"])

        asyncio.run(scenario())

    def test_board_caps_visible_queue_but_counts_all_jobs(self):
        for i in range(8):
            self.pilot.receive_message(
                direct_message(f"需求 {i}", message=f"om_msg{i}")
            )
        self.messages.send_progress_card.return_value = ("om_board", None)
        self.pilot.receive_message(direct_message("进度"))
        self.pilot.board.refresh()
        card = self.messages.send_progress_card.call_args.args[1]
        queue = card["elements"][1]["text"]["content"].splitlines()
        self.assertEqual(queue[0], "排队中 · 8")
        self.assertEqual(queue[1:6], [f"#{i + 1} 需求 {i}" for i in range(5)])
        self.assertEqual(queue[6:], ["还有 3 个未展开"])

    def test_expired_or_deleted_board_is_only_replaced_after_an_owner_command(self):
        self.messages.send_progress_card.side_effect = [
            ("om_first", 123),
            ("om_second", 124),
            ("om_third", 125),
        ]
        self.pilot.board.request("oc_dm", "om_first_command")
        with patch.object(lark_progress, "time", return_value=1000):
            self.pilot.board.refresh()
        with patch.object(
            lark_progress,
            "time",
            return_value=1000 + lark_progress.CARD_LIFETIME_SECONDS,
        ):
            self.pilot.board.refresh()
            self.messages.send_progress_card.assert_called_once()
            self.messages.update_card.assert_not_called()
            self.pilot.board.request("oc_dm", "om_second_command")
            self.pilot.board.refresh()
            self.assertEqual(self.pilot.board.post.message, "om_second")

            self.messages.update_card.side_effect = (
                lark_progress.ProgressCardUnavailable()
            )
            self.pilot.receive_message(direct_message("看下这个项目"))
            self.pilot.board.refresh()
            self.assertIsNone(self.pilot.board.post)
            self.assertEqual(self.messages.send_progress_card.call_count, 2)
            self.pilot.board.request("oc_dm", "om_third_command")
            self.pilot.board.refresh()
            self.assertEqual(self.pilot.board.post.message, "om_third")

    def test_transient_patch_failure_keeps_the_same_card_and_does_not_resend(self):
        self.messages.send_progress_card.return_value = ("om_board", 123)
        board = self.pilot.board
        board.request("oc_dm", "om_first_command")
        board.refresh()
        self.pilot.receive_message(direct_message("查看任务"))
        self.messages.update_card.side_effect = [
            BridgeError("卡片请求超时"),
            BridgeError("卡片请求超时"),
            None,
        ]
        board.request("oc_dm", "om_second_command")
        with patch.object(lark_progress, "monotonic", return_value=0) as clock:
            board.refresh()
            self.assertEqual(board.post.message, "om_board")
            self.assertIn("没能刷新", self.messages.reply.call_args.args[1])
            for now, calls in ((29, 1), (30, 2), (60, 2), (90, 3), (91, 3)):
                clock.return_value = now
                board.refresh()
                self.assertEqual(self.messages.update_card.call_count, calls)
        self.assertEqual(board.retry_delay, lark_progress.FAILED_REFRESH_SECONDS)
        self.messages.send_progress_card.assert_called_once()

    def test_pinned_board_is_published_without_a_chat_command_and_rotates(self):
        board = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        self.messages.send_owner_progress_card.side_effect = [
            ("oc_dm", "om_first", 1),
            ("oc_dm", "om_second", 2),
        ]
        with patch.object(lark_progress, "time", return_value=1000):
            board.refresh()
        self.messages.pin_progress_card.assert_called_once_with("om_first")
        self.messages.unpin_progress_card.assert_not_called()
        self.messages.reply.assert_not_called()

        board = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        rotation = (
            1000
            + lark_progress.CARD_LIFETIME_SECONDS
            - lark_progress.PIN_ROTATION_LEAD_SECONDS
        )
        with patch.object(lark_progress, "time", return_value=rotation - 1):
            board.refresh()
        self.messages.send_owner_progress_card.assert_called_once()
        self.messages.pin_progress_card.assert_called_once()
        self.pilot.receive_message(direct_message("轮换时已有新任务"))
        with patch.object(lark_progress, "time", return_value=rotation):
            board.refresh()
            board.refresh()
        self.messages.update_card.assert_called_once()
        new_card = self.messages.send_owner_progress_card.call_args.args[0]
        self.assertIn("轮换时已有新任务", new_card["elements"][1]["text"]["content"])
        self.assertEqual(
            [call.args[0] for call in self.messages.pin_progress_card.call_args_list],
            ["om_first", "om_second"],
        )
        self.messages.unpin_progress_card.assert_called_once_with("om_first")
        restored = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        self.assertEqual(
            (restored.post.message, restored.pinned_message), ("om_second", "om_second")
        )

    def test_pin_failure_keeps_the_existing_card_for_next_attempt(self):
        self.messages.send_owner_progress_card.return_value = ("oc_dm", "om_first", 1)
        self.messages.pin_progress_card.side_effect = [BridgeError("网络超时"), None]
        first = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        first.refresh()
        self.assertIsNone(first.pinned_message)
        self.assertEqual(first.post.message, "om_first")

        restarted = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        restarted.refresh()
        self.messages.send_owner_progress_card.assert_called_once()
        self.assertEqual(restarted.pinned_message, "om_first")

    def test_pinned_card_ambiguous_send_is_not_repeated_after_restart(self):
        self.messages.send_owner_progress_card.side_effect = BridgeError("发送超时")
        first = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        first.refresh()
        self.assertTrue(first.publish_pending)
        restarted = lark_progress.ProgressBoard(self.approvals, self.messages, pin=True)
        restarted.refresh()
        self.messages.send_owner_progress_card.assert_called_once()
        self.messages.pin_progress_card.assert_not_called()

    def test_pin_and_unpin_use_only_the_given_board_message(self):
        adapter = pilot.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )
        resource = adapter.client.im.v1.pin
        with (
            patch.object(resource, "create") as create,
            patch.object(resource, "delete") as delete,
        ):
            create.return_value.data.pin.message_id = "om_new"
            adapter.pin_progress_card("om_new")
            adapter.unpin_progress_card("om_old")
            self.assertEqual(create.call_args.args[0].request_body.message_id, "om_new")
            self.assertEqual(delete.call_args.args[0].message_id, "om_old")

    def test_notice_displays_source_and_only_an_owner_message_starts_work(self):
        summary = "#123 工单标题\n\n工单正文和更新记录"
        update = "状态 从 新建 改为 进行中"
        task = self.approvals.enqueue(
            replace(self.request, summary=summary, update=update)
        )
        self.pilot.deliver()
        kind, card = self.messages.send.call_args.args
        self.assertEqual(kind, "interactive")
        visible, panel, note, controls = card["elements"]
        self.assertEqual(visible["text"]["content"], f"#123 工单标题\n\n{update}")
        self.assertEqual(panel["tag"], "collapsible_panel")
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["elements"][0]["text"]["content"], "工单正文和更新记录")
        buttons = controls["actions"]
        self.assertIn("回复", note["elements"][0]["content"])
        self.assertEqual([button["text"]["content"] for button in buttons], ["看工单"])
        self.assertEqual(buttons[0]["url"], self.source)
        self.assertEqual(self.approvals.tasks_in("notified"), [task])
        self.assertEqual(self.pilot.receive(callback("确认")).toast.type, "warning")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_called()
        incoming = direct_message("先解释这次状态变化", parent=POST_ID)
        for ignored in (
            direct_message("外人", owner="ou_other", parent=POST_ID),
            direct_message("群里", chat_type="group"),
            direct_message("机器人", sender_type="app"),
            direct_message("   "),
            direct_message("缺少消息编号", message=None),
        ):
            self.pilot.receive_message(ignored)
        self.assertEqual(self.approvals.tasks_in("approved"), [])
        self.pilot.receive_message(incoming)
        self.pilot.receive_message(incoming)
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        request = self.run_job.call_args.args[0]
        self.assertEqual(request["summary"], "先解释这次状态变化")
        self.assertEqual(request["reference"], f"{summary}\n\n{update}")
        self.assertIsNone(request["workspace"])
        self.pilot.deliver()
        self.messages.reply.assert_called_once_with("om_user", "已核对。")
        self.assertEqual(self.approvals.tasks_in("discussed"), [task])

    def test_legacy_card_buttons_still_check_owner_and_run_once(self):
        task = self.pending_legacy_card()
        for event in (
            callback("确认", owner="ou_someone_else"),
            callback("确认", post_id="om_wrong"),
            callback("确认", diagnostic="test"),
            callback(["invalid"]),
        ):
            self.assertEqual(self.pilot.receive(event).toast.type, "warning")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_called()

        self.assertEqual(self.pilot.receive(callback("确认")).toast.type, "success")
        self.assertEqual(self.pilot.receive(callback("确认")).toast.type, "warning")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        self.assertEqual(
            self.run_job.call_args.args[0]["summary"], self.request.summary
        )
        self.assertTrue(self.run_job.call_args.args[0]["auto_route"])
        self.pilot.deliver()
        self.messages.send.assert_called_with(
            "text", {"text": "审批1 · 工单 #123\n\n已核对。"}, recipient=None
        )
        self.assertEqual(self.approvals.tasks_in("sent"), [task])

    def test_assignment_requires_owner_click_and_replies_once_to_notice(self):
        change = "受理人 已从 A 更改为 B"
        self.approvals.enqueue(
            replace(
                self.request,
                summary=f"#123 工单标题\n\n{change}\n\n完整描述",
                update=f"分配给你的工单\n{change}",
                openproject_assignment=True,
            )
        )
        self.pilot.deliver()
        card = self.messages.send.call_args.args[1]
        self.assertEqual(json.dumps(card, ensure_ascii=False).count(change), 1)
        buttons = card["elements"][-1]["actions"]
        self.assertEqual(
            [b["text"]["content"] for b in buttons], ["开始处理", "看工单"]
        )
        action = buttons[0]["value"]["decision"]
        self.assertEqual(
            self.pilot.receive(callback(action, owner="ou_other")).toast.type, "warning"
        )
        self.assertEqual(self.approvals.tasks_in("approved"), [])
        self.assertEqual(self.pilot.receive(callback(action)).toast.type, "success")
        self.assertEqual(self.pilot.receive(callback(action)).toast.type, "warning")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        request = self.run_job.await_args.args[0]
        self.assertIn("完整描述", request["reference"])
        self.assertEqual(request["topic"], "ticket:123")
        self.assertEqual(
            request["openproject_scope"]["conversation_ticket_ids"], ("123",)
        )
        self.pilot.deliver()
        self.messages.reply.assert_called_once_with(POST_ID, "已核对。")
        self.op.request.assert_not_called()

    def test_regular_update_cannot_start_assignment_even_with_matching_text(self):
        self.approvals.enqueue(replace(self.request, update="分配给你的工单"))
        self.pilot.deliver()
        response = self.pilot.receive(callback(pilot.START_ASSIGNMENT))
        self.assertEqual(response.toast.type, "warning")
        self.assertEqual(self.approvals.tasks_in("approved"), [])

    def test_legacy_short_body_stays_visible_and_long_body_is_folded(self):
        for length in (120, 121, 2001):
            with self.subTest(length=length):
                card = pilot.ticket_card(
                    1,
                    {"summary": f"#123 标题\n\n{'内' * length}", "source": self.source},
                )
                if length == 120:
                    self.assertEqual(len(card["elements"]), 3)
                    self.assertIn("内" * length, card["elements"][0]["text"]["content"])
                else:
                    text = card["elements"][1]["elements"][0]["text"]["content"]
                    expected = (
                        "内" * length
                        if length == 121
                        else "内" * 2000 + "\n\n剩余内容见工单。"
                    )
                    self.assertEqual(text, expected)

    def test_cancelled_card_cannot_be_approved_afterwards(self):
        task = self.pending_legacy_card()
        self.pilot.receive(callback("取消"))
        self.pilot.receive(callback("确认"))
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_called()
        self.assertEqual(self.approvals.tasks_in("cancelled"), [task])

    def test_mention_notifies_once_and_loads_ticket_only_on_reply(self):
        person = {"id": "a" * 26, "username": "operator"}
        record = {
            "id": "b" * 26,
            "user_id": "c" * 26,
            "channel_id": "d" * 26,
            "message": "麻烦@operator 处理 #123",
        }
        event = {
            "event": "posted",
            "data": {"post": json.dumps(record), "mentions": "[]"},
        }
        enqueue_notification(event, person, self.approvals)
        self.assertEqual(self.approvals.tasks_in("queued"), [])
        event["data"]["mentions"] = json.dumps([person["id"]])
        enqueue_notification(event, person, self.approvals)
        enqueue_notification(event, person, self.approvals)
        self.assertEqual(self.approvals.tasks_in("queued"), [1])
        self.pilot.deliver()
        _, card = self.messages.send.call_args.args
        self.assertIn("Mattermost @你 · #123", card["elements"][0]["text"]["content"])
        link = card["elements"][-1]["actions"][-1]
        self.assertEqual(link["text"]["content"], "看原消息")
        self.assertEqual(link["url"], f"{MATTERMOST}/_redirect/pl/{record['id']}")

        asyncio.run(self.pilot.execute())
        self.op.request.assert_not_called()
        self.run_job.assert_not_called()
        self.op.request.return_value = {"id": 123, "subject": "工单标题"}
        self.pilot.receive_message(direct_message("解释这条消息", parent=POST_ID))
        asyncio.run(self.pilot.execute())
        self.op.request.assert_called_once_with("/api/v3/work_packages/123")
        self.assertIn("#123 工单标题", self.run_job.call_args.args[0]["reference"])
        self.assertEqual(self.run_job.call_args.args[0]["summary"], "解释这条消息")

    def test_project_activity_link_in_mention_is_a_task_with_ticket_context(self):
        owner = "a" * 26
        link = f"{OPENPROJECT}/projects/os-and-platform/work_packages/20132/activity"
        text = f"@operator {link} 老师可以帮忙看看这个问题，梳理一下这一块partyid的逻辑"
        self.assertEqual(pilot.ticket_references(text), ("20132",))
        post = {
            "id": "b" * 26,
            "user_id": "c" * 26,
            "channel_id": "d" * 26,
            "message": text,
        }
        enqueue_notification(
            {
                "event": "posted",
                "data": {"post": json.dumps(post), "mentions": json.dumps([owner])},
            },
            {"id": owner, "username": "operator"},
            self.approvals,
        )
        self.pilot.deliver()
        elements = self.messages.send.call_args.args[1]["elements"]
        self.assertIn("Mattermost @你 · #20132", elements[0]["text"]["content"])
        self.assertEqual(
            [a["text"]["content"] for a in elements[-1]["actions"]],
            ["开始处理", "只回复", "标记收到", "看原消息"],
        )
        self.assertEqual(self.approvals.tasks_in("approved"), [])
        self.op.request.assert_not_called()

    def test_direct_mattermost_message_to_owner_is_forwarded_once_as_a_notice(self):
        person = {"id": "a" * 26, "username": "operator"}
        sender = "c" * 26
        peer = "e" * 26
        record = {
            "id": "b" * 26,
            "user_id": sender,
            "channel_id": "d" * 26,
            "message": "方便核对一下发布安排吗？",
        }
        name = "__".join((person["id"], sender))

        def enqueue(channel_type, channel_name, post):
            enqueue_notification(
                {
                    "event": "posted",
                    "data": {
                        "channel_type": channel_type,
                        "channel_name": channel_name,
                        "post": json.dumps(post),
                    },
                },
                person,
                self.approvals,
            )

        enqueue("G", name, record)
        enqueue("P", name, record)
        enqueue("D", "__".join((sender, peer)), record)
        enqueue(
            "D",
            "__".join((person["id"], person["id"])),
            {**record, "user_id": person["id"]},
        )
        enqueue("D", name, {**record, "type": "system_join_channel"})
        self.assertEqual(self.approvals.tasks_in("queued"), [])
        self.messages.send.assert_not_called()

        enqueue("D", name, record)
        enqueue("D", name, record)
        self.assertEqual(self.approvals.tasks_in("queued"), [1])
        self.pilot.deliver()
        self.messages.send.assert_called_once()
        _, card = self.messages.send.call_args.args
        self.assertIn("Mattermost 私聊", card["elements"][0]["text"]["content"])
        self.assertIn(record["message"], card["elements"][0]["text"]["content"])
        link = card["elements"][-1]["actions"][-1]
        self.assertEqual(link["url"], f"{MATTERMOST}/_redirect/pl/{record['id']}")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_called()

        self.pilot.receive_message(direct_message("帮我看看", parent=POST_ID))
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        self.assertEqual(
            self.run_job.await_args.args[0]["reference"], record["message"]
        )

    def test_mattermost_request_without_ticket_can_be_discussed(self):
        request = replace(
            self.request,
            event_id="mm:post",
            topic="mm:post",
            source=f"{MATTERMOST}/_redirect/pl/post",
            summary="@tmac 帮我核对一下发布文档",
        )
        self.approvals.enqueue(request)
        self.pilot.deliver()
        self.pilot.receive_message(direct_message("帮我看看", root=POST_ID))
        asyncio.run(self.pilot.execute())
        self.op.request.assert_not_called()
        self.assertEqual(self.run_job.call_args.args[0]["reference"], request.summary)

    def mattermost_task_notice(self):
        request = Request(
            f"mm:{'b' * 26}",
            f"mm:{'b' * 26}",
            f"{MATTERMOST}/_redirect/pl/{'b' * 26}",
            "@operator 帮我核对发布文档",
            "d" * 26,
            "r" * 26,
        )
        enqueue_notification(
            {
                "event": "posted",
                "data": {
                    "post": json.dumps(
                        {
                            "id": "b" * 26,
                            "user_id": "c" * 26,
                            "channel_id": request.channel_id,
                            "root_id": request.root_id,
                            "message": request.summary,
                        }
                    ),
                    "mentions": json.dumps(["a" * 26]),
                },
            },
            {"id": "a" * 26, "username": "operator"},
            self.approvals,
        )
        (task,) = self.approvals.tasks_in("queued")
        self.pilot.deliver()
        return task, request

    def test_mattermost_small_talk_and_fyi_offer_actions_without_starting_work(self):
        owner, sender = "a" * 26, "c" * 26
        samples = (
            ("d", "D", "早上好，周末玩得怎么样？"),
            ("e", "D", "构建跑完了，给你同步一下。"),
            ("f", "P", "@someone 请核对构建日志，@operator FYI。"),
        )
        self.messages.send.side_effect = [f"om_notice_{key}" for key, _, _ in samples]
        for key, channel_type, body in samples:
            enqueue_notification(
                {
                    "event": "posted",
                    "data": {
                        "post": json.dumps(
                            {
                                "id": key * 26,
                                "user_id": sender,
                                "channel_id": "m" * 26,
                                "message": body,
                            }
                        ),
                        "mentions": json.dumps([owner]),
                        "channel_type": channel_type,
                        "channel_name": f"{owner}__{sender}",
                    },
                },
                {"id": owner, "username": "operator"},
                self.approvals,
            )
        self.pilot.deliver()
        self.assertEqual(self.messages.send.call_count, len(samples))
        for (key, _, _), delivery in zip(
            samples, self.messages.send.call_args_list, strict=True
        ):
            actions = delivery.args[1]["elements"][-1]["actions"]
            self.assertEqual(
                [button["text"]["content"] for button in actions],
                ["开始处理", "只回复", "标记收到", "看原消息"],
            )
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_awaited()

    def test_mattermost_card_runs_once_and_publishes_only_the_approved_draft(self):
        task, request = self.mattermost_task_notice()
        notice = self.messages.send.call_args.args[1]
        self.assertEqual(
            notice["elements"][-1]["actions"][0]["value"], {"decision": "开始处理"}
        )
        self.assertEqual(
            self.pilot.receive(callback("开始处理", owner="ou_other")).toast.type,
            "warning",
        )
        self.assertEqual(self.pilot.receive(callback("开始处理")).toast.type, "success")
        self.assertEqual(self.pilot.receive(callback("开始处理")).toast.type, "warning")
        mm = Mock()
        author = "a" * 26
        reply = "p" * 26
        account = {
            "id": author,
            "username": "operator",
            "email": "operator@example.com",
        }
        original = {
            "id": "b" * 26,
            "channel_id": request.channel_id,
            "root_id": request.root_id,
            "message": request.summary,
        }
        sent = {
            "id": reply,
            "channel_id": request.channel_id,
            "root_id": request.root_id,
            "user_id": author,
            "props": {
                "ai_generated_by": author,
                "ai_generated_by_username": "operator",
            },
        }
        mm.request.side_effect = [account, original, account, original, sent]
        with (
            patch.object(lark_mattermost, "Api", return_value=mm),
            patch.object(lark_mattermost, "stored_token", return_value="fixture"),
            patch.object(
                pilot, "SETTINGS", replace(pilot.SETTINGS, lark_use_local_codex=True)
            ),
        ):
            asyncio.run(self.pilot.execute())
            self.pilot.deliver()
            self.assertEqual(
                mm.request.call_args_list,
                [call("/api/v4/users/me"), call(f"/api/v4/posts/{'b' * 26}")],
            )
            self.run_job.assert_awaited_once()
            run_request = self.run_job.await_args.args[0]
            self.assertEqual(run_request["reference"], request.summary)
            self.assertIn("@operator", run_request["summary"])
            self.assertNotIn("use_local_codex", run_request)
            draft = self.messages.send.call_args.args[1]
            self.assertEqual(draft["elements"][0]["text"]["content"], "🤖 已核对。")
            actions = draft["elements"][-1]["actions"]
            self.assertEqual(
                [button["text"]["content"] for button in actions],
                ["批准发送", "取消", "修改正文", "完全自己编辑", "看原消息"],
            )
            version = actions[0]["value"]["version"]
            for rejected in (
                callback("批准发送", version=version),
                callback(
                    "批准发送", owner="ou_other", post_id="om_result", version=version
                ),
            ):
                self.assertEqual(self.pilot.receive(rejected).toast.type, "warning")

            def act(action, **kwargs):
                return self.pilot.receive(
                    callback(action, post_id="om_result", **kwargs)
                )

            editor = act("修改正文", version=version).card.data
            self.assertEqual(
                editor["elements"][0]["elements"][0]["default_value"], "已核对。"
            )
            self.assertEqual(
                act("保存正文", version=version, body="  ").toast.type, "warning"
            )
            revised = act("保存正文", version=version, body="修改后的草稿。").card.data
            revised_version = revised["elements"][-1]["actions"][0]["value"]["version"]
            editor = act("完全自己编辑", version=revised_version).card.data
            self.assertEqual(editor["elements"][0]["elements"][0]["default_value"], "")
            final = act(
                "保存正文", version=revised_version, body="我编辑的正文。"
            ).card.data
            self.assertEqual(
                final["elements"][0]["text"]["content"], "🤖 我编辑的正文。"
            )
            self.assertEqual(act("批准发送", version=version).toast.type, "warning")
            self.pilot.deliver()
            self.assertEqual(mm.request.call_count, 2)
            final_version = final["elements"][-1]["actions"][0]["value"]["version"]
            for _ in range(2):
                self.assertEqual(
                    act("批准发送", version=final_version).toast.type, "success"
                )
            self.pilot.deliver()
            self.pilot.deliver()
        self.assertEqual(mm.request.call_count, 5)
        mm.request.assert_called_with(
            "/api/v4/posts?set_online=false",
            {
                "channel_id": request.channel_id,
                "root_id": request.root_id,
                "message": "🤖 我编辑的正文。",
                "props": {"ai_generated_by": author},
            },
        )
        receipt = [
            call.args[1]
            for call in self.messages.update_card.call_args_list
            if call.args[0] == "om_result"
        ][-1]
        self.assertEqual(
            receipt["elements"][-1]["actions"][0]["url"],
            f"{MATTERMOST}/_redirect/pl/{reply}",
        )
        self.assertEqual(self.approvals.tasks_in("sent"), [task])

    def test_mattermost_notice_can_start_after_a_quoted_clarification(self):
        task, _ = self.mattermost_task_notice()
        self.pilot.receive_message(
            direct_message("只核对第二节", message="om_scope", parent=POST_ID)
        )
        self.assertIn(task, self.approvals.tasks_in("discussed"))
        self.assertEqual(self.pilot.receive(callback("开始处理")).toast.type, "success")
        self.assertIn(task, self.approvals.tasks_in("approved"))
        self.assertEqual(
            [turn["user"] for turn in self.pilot.dialogs.notice_history(task)],
            ["只核对第二节"],
        )

    def test_only_reply_uses_an_empty_editor_and_sends_only_after_approval(self):
        _, request = self.mattermost_task_notice()
        self.assertEqual(self.pilot.receive(callback("只回复")).toast.type, "success")
        self.assertEqual(self.pilot.receive(callback("只回复")).toast.type, "warning")
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_awaited()
        self.pilot.deliver()
        card = self.messages.send.call_args.args[1]
        self.assertEqual(card["elements"][0]["elements"][0]["default_value"], "")
        text = "第二节已核对完成。"
        edited = self.pilot.receive(
            callback(
                "保存正文",
                post_id="om_result",
                version=lark_mattermost.draft_version(""),
                body=text,
            )
        ).card.data
        self.assertEqual(edited["elements"][0]["text"]["content"], text)
        with patch.object(pilot, "post", return_value="p" * 26) as send:
            self.pilot.deliver()
            send.assert_not_called()
            mm = Mock()
            with patch.object(
                pilot, "verified_thread", return_value=(mm, {"id": "a" * 26})
            ):
                self.pilot.receive(
                    callback(
                        "批准发送",
                        post_id="om_result",
                        version=lark_mattermost.draft_version(text),
                    )
                )
                self.pilot.deliver()
                self.pilot.deliver()
            send.assert_called_once_with(
                mm, request.channel_id, text, request.root_id, ai_author_id=None
            )
        self.assertIn(
            "已回复 Mattermost",
            json.dumps(self.messages.update_card.call_args.args[1], ensure_ascii=False),
        )

    def test_receipt_reacts_to_the_verified_source_once(self):
        _, request = self.mattermost_task_notice()
        author, post_id = "a" * 26, "b" * 26
        reaction = {"user_id": author, "post_id": post_id, "emoji_name": "eyes"}
        mm = Mock()
        mm.request.side_effect = [[], reaction]
        self.assertEqual(
            self.pilot.receive(callback("标记收到", owner="ou_other")).toast.type,
            "warning",
        )
        self.pilot.receive(callback("标记收到"))
        self.pilot.receive(callback("标记收到"))
        with patch.object(
            lark_mattermost, "verified_thread", return_value=(mm, {"id": author})
        ) as verify:
            self.pilot.deliver()
            self.pilot.receive(callback("标记收到"))
            self.pilot.deliver()
        self.run_job.assert_not_awaited()
        self.assertEqual(verify.call_args.args[0]["root_id"], request.root_id)
        self.assertEqual(
            mm.request.call_args_list,
            [
                call(f"/api/v4/posts/{post_id}/reactions"),
                call("/api/v4/reactions", reaction),
            ],
        )
        self.assertIn(
            "👀 已标记收到",
            json.dumps(self.messages.update_card.call_args.args[1], ensure_ascii=False),
        )

    def test_mattermost_catchup_reads_every_page_and_keeps_checkpoint_on_failure(self):
        owner, author, channel = "a" * 26, "b" * 26, "c" * 26
        person = {"id": owner, "username": "operator"}
        checkpoint = self.path / "mm-sync.json"
        mm = Mock()
        mm.request_with_headers.return_value = (
            [{"id": channel, "type": "O", "last_post_at": 1950}],
            {"Date": "Thu, 01 Jan 1970 00:00:02 GMT"},
        )

        def page(letter, created, text):
            post = letter * 26
            return {
                "order": [post],
                "posts": {
                    post: {
                        "id": post,
                        "channel_id": channel,
                        "user_id": author,
                        "create_at": created,
                        "message": text,
                    }
                },
            }

        write_state(checkpoint, {"owner": owner, "through": 1000})
        mm.request.side_effect = [
            page("d", 1950, "@operator 请核对发布文档"),
            page("e", 1700, "@operator 请检查服务日志"),
            page("f", 900, "@operator 早于检查点的消息"),
        ]
        catch_up(mm, person, self.approvals, checkpoint)
        self.assertEqual(len(self.approvals.tasks_in("queued")), 2)
        self.assertEqual(mm.request.call_count, 3)
        self.assertIn(f"before={'d' * 26}", mm.request.call_args_list[1].args[0])
        self.assertEqual(json.loads(checkpoint.read_text())["through"], 1999)
        write_state(checkpoint, {"owner": owner, "through": 1000})
        mm.request.side_effect = [
            page("d", 1950, "@operator 请核对发布文档"),
            BridgeError("timeout"),
        ]
        with self.assertRaisesRegex(BridgeError, "timeout"):
            catch_up(mm, person, self.approvals, checkpoint)
        self.assertEqual(json.loads(checkpoint.read_text())["through"], 1000)
        self.assertEqual(len(self.approvals.tasks_in("queued")), 2)

    def test_gateway_recovery_reports_interrupted_work_without_rerunning_or_resending(
        self,
    ):
        self.pilot.receive_message(direct_message("第一条任务", message="om_running"))
        self.pilot.receive_message(direct_message("第二条任务", message="om_sending"))
        running, sending = self.approvals.tasks_in("approved")
        self.approvals.claim(running)
        self.approvals.claim(sending)
        self.approvals.finish(sending, "待发送的结果", blocked=False)
        self.approvals.start_result(sending)

        self.pilot.dialogs.recover_tasks()
        self.pilot.dialogs.recover_tasks()
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_not_awaited()
        self.messages.reply.assert_called_once_with(
            "om_running", "任务执行期间网关中断。请核对已经完成的步骤，再补充要求继续。"
        )
        self.assertEqual(self.approvals.tasks_in("reply_unconfirmed"), [sending])

    def request_conversation_choice(self):
        self.pilot.receive_message(direct_message("排查 A 服务报错", message="om_a"))
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.messages.reply.reset_mock()
        self.pilot.receive_message(direct_message("整理下个月的排班", message="om_b"))
        self.run_job.side_effect = codex.run_codex
        decision = {
            "mode": "choose_dialog",
            "repository": None,
            "evidence_file": None,
            "openproject_read": None,
            "reason": "排班是另一件事。",
        }
        with (
            patch.object(codex, "repository_catalog", return_value=({}, {})),
            patch.object(
                codex, "codex_output", new=AsyncMock(return_value=json.dumps(decision))
            ) as output,
        ):
            asyncio.run(self.pilot.execute())
        output.assert_awaited_once()
        self.assertIn("排查 A 服务报错", "".join(output.call_args.args[0]))
        self.run_job.side_effect = None
        self.run_job.reset_mock()
        (task,) = self.approvals.tasks_in("dialog_choice_ready")
        self.messages.reply_card.return_value = "om_choice"
        return task

    def test_dialog_choice_card_starts_one_new_conversation_after_owner_click(self):
        task = self.request_conversation_choice()
        self.pilot.deliver()
        self.pilot.deliver()
        self.messages.reply_card.assert_called_once()
        target, card = self.messages.reply_card.call_args.args
        self.assertEqual(target, "om_b")
        self.assertEqual(
            [action["text"]["content"] for action in card["elements"][-1]["actions"]],
            ["新开会话", "继续当前会话"],
        )
        asyncio.run(self.pilot.execute())
        self.run_job.assert_not_awaited()
        self.messages.reply.assert_not_called()
        other = callback("新开会话", owner="ou_other", post_id="om_choice")
        self.assertEqual(self.pilot.receive(other).toast.type, "warning")
        self.assertEqual(self.approvals.tasks_in("awaiting_dialog_choice"), [task])

        restarted = pilot.LarkChannel(
            self.op,
            self.messages,
            self.approvals,
            self.path / "cursor",
            run_job=self.run_job,
        )
        result = restarted.receive(callback("新开会话", post_id="om_choice"))
        self.assertIn("已选定", result.card.data["header"]["title"]["content"])
        duplicate = restarted.receive(callback("继续当前会话", post_id="om_choice"))
        self.assertEqual(duplicate.toast.type, "warning")
        asyncio.run(restarted.execute())
        self.run_job.assert_awaited_once()
        request = self.run_job.await_args.args[0]
        self.assertEqual(request["summary"], "整理下个月的排班")
        self.assertEqual(list(request["history"]()), [])
        self.assertNotIn("assess_dialog", request)

        restarted.receive_message(
            direct_message("先看 A 的错误日志", message="om_a_follow", parent="om_a")
        )
        asyncio.run(restarted.execute())
        follow = self.run_job.await_args.args[0]
        self.assertNotIn("assess_dialog", follow)
        self.assertEqual(
            [turn["user"] for turn in follow["history"]()], ["排查 A 服务报错"]
        )

    def test_continue_dialog_button_preserves_original_history(self):
        self.request_conversation_choice()
        self.pilot.deliver()
        self.pilot.receive(callback("继续当前会话", post_id="om_choice"))
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        request = self.run_job.await_args.args[0]
        self.assertNotIn("assess_dialog", request)
        self.assertEqual(
            [turn["user"] for turn in request["history"]()], ["排查 A 服务报错"]
        )

    def test_explicit_new_task_does_not_inherit_the_current_conversation(self):
        for message, text in (
            ("om_a", "排查 A 服务报错"),
            ("om_b", "新任务：整理排班"),
        ):
            self.pilot.receive_message(direct_message(text, message=message))
        asyncio.run(self.pilot.execute())
        request = self.run_job.await_args.args[0]
        self.assertEqual(request["summary"], "整理排班")
        self.assertNotIn("assess_dialog", request)
        self.assertEqual(list(request["history"]()), [])

    def test_interrupted_dialog_card_delivery_never_starts_the_original_task(self):
        task = self.request_conversation_choice()
        self.assertIsNotNone(self.pilot.dialogs.start_dialog_choice(task))
        self.pilot.dialogs.recover_dialog_choices()
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.run_job.assert_not_awaited()
        self.messages.reply_card.assert_not_called()
        self.assertEqual(self.approvals.tasks_in("reply_unconfirmed"), [task])

    def test_analysis_uses_the_cli_model_and_returns_the_answer_not_the_route(self):
        self.pilot.receive_message(
            direct_message("帮我解释一下这两个概念的区别", message="om_question")
        )
        self.run_job.side_effect = codex.run_codex
        options = ("-c", 'model_reasoning_effort="xhigh"')
        selection = {
            "mode": "analysis",
            "repository": None,
            "evidence_file": None,
            "openproject_read": None,
            "reason": "概念解释",
        }
        with (
            patch.object(codex, "repository_catalog", return_value=({}, {})),
            patch.object(codex, "cli_model_options", return_value=options) as model,
            patch.object(
                codex,
                "codex_output",
                new=AsyncMock(
                    side_effect=[json.dumps(selection), "这是对该问题的解释。"]
                ),
            ) as output,
        ):
            asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        model.assert_called_once_with()
        routing, answering = output.await_args_list
        self.assertEqual(routing.kwargs["model_options"], options)
        self.assertEqual(answering.kwargs["model_options"], options)
        self.assertEqual(answering.args[2], "read-only")
        self.assertIn("帮我解释一下这两个概念的区别", "".join(answering.args[0]))
        self.messages.reply.assert_called_once_with(
            "om_question", "这是对该问题的解释。"
        )

    def test_natural_language_self_test_delivers_one_card_without_sending_to_mm(self):
        message = direct_message(
            "我的意思是测试一下发送一条私信到MM", message="om_test_mm"
        )
        self.pilot.receive_message(message)
        self.pilot.receive_message(message)
        self.run_job.side_effect = codex.run_codex
        body = "这是一条 Mattermost 私信发送测试。"
        selection = {
            "mode": "mattermost_self_draft",
            "repository": None,
            "evidence_file": None,
            "openproject_read": None,
            "reason": body,
        }
        with (
            patch.object(codex, "repository_catalog", return_value=({}, {})),
            patch.object(
                codex, "codex_output", new=AsyncMock(return_value=json.dumps(selection))
            ) as output,
            patch.object(pilot, "verified_self_chat") as verify,
        ):
            asyncio.run(self.pilot.execute())
            self.pilot.deliver()
            self.pilot.deliver()
        output.assert_awaited_once()
        self.assertIn(
            "run a direct-message send test", "".join(output.call_args.args[0])
        )
        self.messages.reply.assert_not_called()
        self.messages.send.assert_called_once()
        kind, card = self.messages.send.call_args.args
        self.assertEqual(kind, "interactive")
        self.assertEqual(card["header"]["title"]["content"], "Mattermost 私信草稿")
        self.assertEqual(card["elements"][0]["text"]["content"], f"🤖 {body}")
        verify.assert_not_called()
        (task,) = self.approvals.tasks_in("sent")
        self.assertEqual(self.pilot.dialogs.reply_target(task), "om_test_mm")
        self.assertEqual(self.pilot.mattermost_replies.draft(task), ("", 0, 0))

    def test_owner_can_approve_an_edited_mattermost_self_message_once(self):
        command = "发送 Mattermost 私信给自己：测试消息"
        self.messages.send.side_effect = ["om_result"]
        self.pilot.receive_message(direct_message(command, owner="ou_other"))
        self.pilot.receive_message(direct_message(command, chat_type="group"))
        self.pilot.deliver()
        self.messages.send.assert_not_called()
        message = direct_message(command)
        self.pilot.receive_message(message)
        self.pilot.receive_message(message)
        author, channel, sent_id = "a" * 26, "c" * 26, "p" * 26
        mm = Mock()
        mm.request.side_effect = [
            {"id": author, "email": "operator@example.com"},
            {"id": channel, "type": "D", "name": f"{author}__{author}"},
            {
                "id": sent_id,
                "channel_id": channel,
                "user_id": author,
                "props": {
                    "ai_generated_by": author,
                    "ai_generated_by_username": "operator",
                },
            },
        ]
        with (
            patch.object(lark_mattermost, "Api", return_value=mm),
            patch.object(lark_mattermost, "stored_token", return_value="fixture"),
        ):
            asyncio.run(self.pilot.execute())
            self.run_job.assert_not_awaited()
            self.pilot.deliver()
            self.messages.send.assert_called_once()
            draft = self.messages.send.call_args.args[1]
            actions = draft["elements"][-1]["actions"]
            self.assertEqual(
                [button["text"]["content"] for button in actions],
                ["批准发送", "取消", "修改正文", "完全自己编辑"],
            )
            self.assertEqual(draft["elements"][0]["text"]["content"], "🤖 测试消息")
            self.assertIn("Mattermost 自聊", json.dumps(draft, ensure_ascii=False))
            version = actions[0]["value"]["version"]

            def act(action, version, **kwargs):
                return self.pilot.receive(
                    callback(action, post_id="om_result", version=version, **kwargs)
                )

            self.assertEqual(
                act("批准发送", version, owner="ou_other").toast.type, "warning"
            )
            act("完全自己编辑", version)
            revised = act("保存正文", version, body="新正文").card.data
            self.assertEqual(revised["elements"][0]["text"]["content"], "🤖 新正文")
            self.assertEqual(act("批准发送", version).toast.type, "warning")
            self.pilot.deliver()
            mm.request.assert_not_called()
            version = revised["elements"][-1]["actions"][0]["value"]["version"]
            act("批准发送", version)
            act("批准发送", version)
            self.pilot.deliver()
            self.pilot.deliver()
        self.assertEqual(
            mm.request.call_args_list,
            [
                call("/api/v4/users/me"),
                call("/api/v4/channels/direct", [author, author]),
                call(
                    "/api/v4/posts?set_online=false",
                    {
                        "channel_id": channel,
                        "message": "🤖 新正文",
                        "props": {"ai_generated_by": author},
                    },
                ),
            ],
        )
        self.assertIn(
            f"{MATTERMOST}/_redirect/pl/{sent_id}",
            json.dumps(self.messages.update_card.call_args.args[1]),
        )

    def test_cancelled_mattermost_self_message_cannot_be_approved(self):
        self.messages.send.side_effect = ["om_result"]
        self.pilot.receive_message(
            direct_message("发送 Mattermost 私信给自己：测试消息")
        )
        self.pilot.deliver()
        version = lark_mattermost.draft_version("测试消息")
        for action in ("取消发送", "批准发送"):
            self.pilot.receive(callback(action, post_id="om_result", version=version))
        with patch.object(pilot, "verified_self_chat") as verify:
            self.pilot.deliver()
            verify.assert_not_called()

    def test_cancelled_mattermost_draft_cannot_be_approved(self):
        self.mattermost_task_notice()
        self.pilot.receive(callback("开始处理"))
        with patch.object(
            pilot, "verified_thread", return_value=(Mock(), {"username": "operator"})
        ):
            asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        version = lark_mattermost.draft_version("已核对。")
        response = self.pilot.receive(
            callback("取消发送", post_id="om_result", version=version)
        )
        self.assertEqual(
            response.card.data["header"]["title"]["content"], "Mattermost 回复已取消"
        )
        self.pilot.receive(callback("批准发送", post_id="om_result", version=version))
        self.assertIsNone(self.pilot.mattermost_replies.claim_reply())

    def test_interrupted_mattermost_publish_cannot_be_repeated(self):
        task, _ = self.mattermost_task_notice()
        self.pilot.receive(callback("开始处理"))
        with patch.object(
            pilot, "verified_thread", return_value=(Mock(), {"username": "operator"})
        ):
            asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        version = lark_mattermost.draft_version("已核对。")
        approval = callback("批准发送", post_id="om_result", version=version)
        self.pilot.receive(approval)
        self.assertEqual(self.pilot.mattermost_replies.claim_reply()[0], task)
        self.pilot.mattermost_replies.recover_interrupted()
        with patch.object(pilot, "post") as post:
            response = self.pilot.receive(approval)
            self.assertEqual(response.toast.type, "warning")
            self.assertIn("送达未确认", response.toast.content)
            self.pilot.deliver()
            post.assert_not_called()
        self.assertEqual(self.approvals.tasks_in("sending"), [])

    def test_changed_mattermost_source_stops_before_running_and_has_no_send_button(
        self,
    ):
        _, request = self.mattermost_task_notice()
        self.pilot.receive(callback("开始处理"))
        mm = Mock()
        mm.request.side_effect = [
            {"id": "a" * 26, "email": "operator@example.com"},
            {
                "id": "b" * 26,
                "channel_id": request.channel_id,
                "root_id": request.root_id,
                "message": "改了要求",
            },
        ]
        with (
            patch.object(lark_mattermost, "Api", return_value=mm),
            patch.object(lark_mattermost, "stored_token", return_value="fixture"),
        ):
            asyncio.run(self.pilot.execute())
        self.run_job.assert_not_awaited()
        self.pilot.deliver()
        card = self.messages.send.call_args.args[1]
        self.assertIn("原消息已变动", card["elements"][0]["text"]["content"])
        self.assertEqual(
            self.pilot.receive(callback("批准发送", post_id="om_result")).toast.type,
            "warning",
        )

    def test_only_owner_can_choose_a_colleague_in_the_bot_dm(self):
        task = self.pending_legacy_card()
        command = f"确认 审批{task} teammate@example.com"
        for message in (
            direct_message(command, owner="ou_other"),
            direct_message(command, chat_type="group"),
            direct_message(f"确认 审批{task} invalid@email"),
        ):
            self.pilot.receive_message(message)
        self.assertEqual(self.approvals.tasks_in("awaiting"), [task])
        self.pilot.receive_message(direct_message(command))
        self.pilot.receive(callback("确认"))
        asyncio.run(self.pilot.execute())
        self.run_job.assert_awaited_once()
        self.pilot.deliver()
        self.messages.send.assert_called_with(
            "text",
            {"text": "审批1 · 工单 #123\n\n已核对。"},
            recipient="teammate@example.com",
        )

    def test_ambiguous_send_is_not_automatically_retried(self):
        task = self.approvals.enqueue(self.request)
        self.messages.send.side_effect = BridgeError("connection closed")
        with self.assertRaises(BridgeError):
            self.pilot.deliver()
        self.pilot.deliver()
        self.messages.send.assert_called_once()
        self.assertEqual(self.approvals.tasks_in("posting"), [task])

    def test_new_notices_deduplicate_event_ids_and_preserve_distinct_updates(self):
        first = self.approvals.enqueue(self.request)
        self.pilot.deliver()
        self.assertEqual(self.approvals.enqueue(self.request), first)
        later = self.approvals.enqueue(
            replace(self.request, event_id="op:2", update="截止日期调整")
        )
        self.assertNotEqual(first, later)
        self.pilot.deliver()
        self.assertEqual(self.approvals.tasks_in("notified"), [first, later])
        self.run_job.assert_not_called()

    def test_conversation_replies_keep_comparisons_and_do_not_activate_mentions(self):
        self.run_job.return_value = (
            'x < 5，泛型 List<T>；<at user_id="all">所有人</at>',
            False,
        )
        self.pilot.receive_message(direct_message("解释这条表达式"))
        asyncio.run(self.pilot.execute())
        self.pilot.deliver()
        self.messages.reply.assert_called_once_with(
            "om_user", 'x < 5，泛型 List<T>；＜at user_id="all">所有人＜/at>'
        )

    def test_cutover_preserves_cursor_and_blocks_if_mattermost_has_pending_task(self):
        source = self.path / "mattermost"
        source.mkdir()
        target = self.path / "lark"
        target.mkdir()
        write_state(source / "op-cursor.json", {"cursor": 12})
        previous = Approvals(source / "approvals.sqlite3", "mm", "mm-chat")
        task = previous.enqueue(self.request)
        with patch.object(pilot, "MATTERMOST_STATE", source):
            with self.assertRaisesRegex(BridgeError, "审批1"):
                pilot.import_checkpoint(target)
            self.assertFalse((target / "op-cursor.json").exists())
            previous.start_approval(task)
            previous.approval_posted(task, "mm-message")
            previous.accept_reply(Reply("mm", "mm-chat", "mm-message", "取消"))
            pilot.import_checkpoint(target)
            self.assertEqual(
                json.loads((target / "op-cursor.json").read_text()), {"cursor": 12}
            )
            write_state(target / "op-cursor.json", {"cursor": 24})
            pilot.import_checkpoint(target)
            self.assertEqual(
                json.loads((target / "op-cursor.json").read_text()), {"cursor": 24}
            )

    def test_sdk_supports_registered_callback_and_message_handler(self):
        (
            pilot.dispatcher()
            .register_p2_card_action_trigger(self.pilot.receive)
            .register_p2_im_message_receive_v1(self.pilot.receive_message)
            .build()
        )
        adapter = pilot.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )
        with patch.object(adapter.client.im.v1.message, "reply") as reply:
            reply.return_value.data.message_id = "om_result"
            self.assertEqual(adapter.reply("om_user", "核对完成"), "om_result")
            request = reply.call_args.args[0]
            self.assertEqual(request.message_id, "om_user")
            self.assertEqual(request.request_body.msg_type, "text")
            self.assertEqual(
                json.loads(request.request_body.content), {"text": "核对完成"}
            )

    def test_sdk_creates_interactive_card_and_patches_the_same_message(self):
        adapter = pilot.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )
        endpoint = adapter.client.im.v1.message
        card = lark_progress.progress_card(((), (), (), 0, 0), 1000, "oc_dm")
        with (
            patch.object(endpoint, "create") as create,
            patch.object(endpoint, "patch") as update,
        ):
            create.return_value.data = Mock(message_id="om_board", message_position=123)
            self.assertEqual(
                adapter.send_progress_card("oc_dm", card, uuid="test-board"),
                ("om_board", 123),
            )
            request = create.call_args.args[0]
            self.assertEqual(request.request_body.receive_id, "oc_dm")
            self.assertEqual(request.request_body.msg_type, "interactive")
            self.assertEqual(request.request_body.uuid, "test-board")
            self.assertEqual(json.loads(request.request_body.content), card)

            update.return_value.code = 0
            update.return_value.data = None
            adapter.update_card("om_board", card)
            request = update.call_args.args[0]
            self.assertEqual(request.message_id, "om_board")
            self.assertEqual(json.loads(request.request_body.content), card)
            update.return_value.code = 230031
            with self.assertRaises(lark_progress.ProgressCardUnavailable):
                adapter.update_card("om_board", card)

    def test_migration_preserves_approval_numbers_event_ids_and_cursor(self):
        source = self.path / "mattermost"
        source.mkdir()
        target = self.path / "lark"
        target.mkdir()
        write_state(source / "op-cursor.json", {"cursor": 12})
        write_state(source / "assigned-tickets.json", {"123": {"etag": "checkpoint"}})
        previous = Approvals(source / "approvals.sqlite3", "mm", "mm-chat")
        diagnostic = previous.enqueue(
            replace(self.request, event_id="test", topic="diagnostic")
        )
        task = previous.enqueue(self.request, related_event_id="op-activity:123")
        for task_id in (diagnostic, task):
            previous.start_approval(task_id)
            previous.approval_posted(task_id, f"mm:{task_id}")
        with patch.object(pilot, "MATTERMOST_STATE", source):
            self.assertEqual(
                pilot.migrate_mattermost(target, OWNER, INBOX), [(task, "123")]
            )
            pilot.import_checkpoint(target)
            with self.assertRaisesRegex(BridgeError, "已存在"):
                pilot.migrate_mattermost(target, OWNER, INBOX)
        self.assertEqual(previous.tasks_in("awaiting"), [diagnostic, task])
        transferred = Approvals(target / "approvals.sqlite3", OWNER, INBOX)
        self.assertEqual(transferred.tasks_in("queued"), [task])
        self.assertEqual(transferred.tasks_in("cancelled"), [diagnostic])
        self.assertEqual(
            transferred.enqueue(replace(self.request, event_id="op-activity:123")), task
        )
        with closing(transferred.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT approval_post_id FROM task WHERE id = ?", (task,)
                ).fetchone(),
                (None,),
            )
        for filename in ("op-cursor.json", "assigned-tickets.json"):
            self.assertEqual(
                (target / filename).read_text(), (source / filename).read_text()
            )

    def test_migration_refuses_to_transfer_an_approved_task(self):
        source = self.path / "mattermost"
        source.mkdir()
        target = self.path / "lark"
        target.mkdir()
        write_state(source / "op-cursor.json", {"cursor": 12})
        write_state(source / "assigned-tickets.json", {})
        previous = Approvals(source / "approvals.sqlite3", "mm", "mm-chat")
        task = previous.enqueue(self.request)
        previous.start_approval(task)
        previous.approval_posted(task, "mm-message")
        previous.accept_reply(Reply("mm", "mm-chat", "mm-message", "确认"))
        with patch.object(pilot, "MATTERMOST_STATE", source):
            with self.assertRaisesRegex(BridgeError, "approved"):
                pilot.migrate_mattermost(target, OWNER, INBOX)
        self.assertEqual(previous.tasks_in("approved"), [task])
        self.assertEqual(list(target.iterdir()), [])
