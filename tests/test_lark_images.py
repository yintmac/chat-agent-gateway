import asyncio
import json
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from chat_agent_gateway.approval import Approvals
from chat_agent_gateway.channels import lark
from chat_agent_gateway.notify import BridgeError
from tests.test_lark_pilot import INBOX, OWNER, direct_message

PNG = b"\x89PNG\r\n\x1a\nfixture"
JPEG = b"\xff\xd8\xfffixture"


def image_event(kind, body, **kwargs):
    event = direct_message("unused", **kwargs)
    event.event.message.message_type = kind
    event.event.message.content = json.dumps(body, ensure_ascii=False)
    return event


class LarkImageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.approvals = Approvals(self.path / "approval.db", OWNER, INBOX)
        self.messages = Mock()
        self.messages.reply.return_value = "om_result"
        self.backend = AsyncMock(return_value=("看到了。", False))
        self.pilot = lark.LarkChannel(
            None,
            self.messages,
            self.approvals,
            self.path / "cursor",
            run_job=self.backend,
        )

    async def test_rich_text_and_original_images_are_queued_and_delivered_together(
        self,
    ):
        content = {
            "title": "审批卡片",
            "content": [
                [{"tag": "img", "image_key": "img_v3_first"}],
                [{"tag": "text", "text": "还要带这个图标。"}],
                [{"tag": "img", "image_key": "img_v3_second"}],
            ],
        }
        paths = []

        async def fetch(message_id, keys, directory):
            self.assertEqual(message_id, "om_rich")
            self.assertEqual(list(keys), ["img_v3_first", "img_v3_second"])
            for filename, data in (("1.png", PNG), ("2.jpg", JPEG)):
                path = directory / filename
                path.write_bytes(data)
                paths.append(path)
            return tuple(paths)

        async def run_job(request, *, progress):
            self.assertEqual(request["summary"], "审批卡片\n\n还要带这个图标。")
            self.assertEqual(
                [path.read_bytes() for path in request["image_paths"]], [PNG, JPEG]
            )
            return "看到了。", False

        self.messages.download_images = AsyncMock(side_effect=fetch)
        self.backend.side_effect = run_job
        event = image_event("post", content, message="om_rich")
        for incoming in (
            image_event("post", content, owner="ou_other", message="om_other"),
            image_event("post", content, chat_type="group", message="om_group"),
            event,
            event,
        ):
            self.pilot.receive_message(incoming)
        self.assertEqual(len(self.approvals.tasks_in("approved")), 1)
        await self.pilot.execute()
        self.pilot.deliver()
        self.backend.assert_awaited_once()
        self.messages.reply.assert_called_once_with("om_rich", "看到了。")
        self.assertTrue(all(not path.exists() for path in paths))
        with closing(self.approvals.connect()) as db:
            saved = json.loads(db.execute("SELECT request FROM task").fetchone()[0])
        self.assertEqual(saved["lark_image_keys"], ["img_v3_first", "img_v3_second"])
        self.assertNotIn("image_paths", saved)

    async def test_image_with_no_caption_still_reaches_backend(self):
        self.messages.download_images = AsyncMock(return_value=(Path("mock.png"),))
        self.pilot.receive_message(
            image_event("image", {"image_key": "img_v3_self"}, message="om_image")
        )
        await self.pilot.execute()
        self.backend.assert_awaited_once()
        self.assertIn("截图", self.backend.await_args.args[0]["summary"])

    async def test_file_reaches_backend_and_long_output_is_sent_as_a_file(self):
        paths = []

        async def fetch(message, key, name, directory):
            self.assertEqual(
                (message, key, name), ("om_file", "file_v3_self", "notes.txt")
            )
            path = directory / "notes.txt"
            path.write_text("原文件内容")
            paths.append(path)
            return path

        async def run(request, *, progress):
            self.assertEqual(request["file_paths"][0].read_text(), "原文件内容")
            return "输出" * 2000, False

        self.messages.download_file = AsyncMock(side_effect=fetch)
        self.messages.reply_file.return_value = "om_result"
        self.backend.side_effect = run
        self.pilot.receive_message(
            image_event(
                "file",
                {"file_key": "file_v3_self", "file_name": "notes.txt"},
                message="om_file",
            )
        )
        await self.pilot.execute()
        self.pilot.deliver()
        self.messages.reply_file.assert_called_once_with(
            "om_file", "任务-1.md", ("输出" * 2000).encode()
        )
        self.assertFalse(paths[0].exists())

    async def test_file_permission_error_reports_saved_result(self):
        self.backend.return_value = ("输出" * 2000, False)
        self.messages.reply_file.side_effect = lark.FileUploadMissing(
            "缺少上传文件权限。"
        )
        self.pilot.receive_message(
            image_event("text", {"text": "生成完整报告"}, message="om_report")
        )
        await self.pilot.execute()
        self.pilot.deliver()
        self.messages.reply.assert_called_once_with(
            "om_report", "任务 #1 的完整结果已保存。缺少上传文件权限。"
        )
        with closing(self.approvals.connect()) as db:
            self.assertEqual(
                db.execute("SELECT result FROM task").fetchone()[0], "输出" * 2000
            )

    async def test_permission_failure_reports_a_blocker_without_running_with_only_the_caption(
        self,
    ):
        self.messages.download_images = AsyncMock(
            side_effect=BridgeError("飞书机器人还缺消息只读权限，无法下载截图。")
        )
        self.pilot.receive_message(
            image_event(
                "post",
                {
                    "content": [
                        [
                            {"tag": "text", "text": "按图改"},
                            {"tag": "img", "image_key": "img_v3_screen"},
                        ]
                    ]
                },
                message="om_blocked",
            )
        )
        await self.pilot.execute()
        self.pilot.deliver()
        self.backend.assert_not_awaited()
        self.assertIn("只读权限", self.messages.reply.call_args.args[1])

    async def test_resource_request_pairs_each_key_with_its_original_message(self):
        adapter = lark.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )
        endpoint = adapter.client.im.v1.message_resource
        files = [BytesIO(PNG), BytesIO(JPEG)]
        with patch.object(
            endpoint,
            "aget",
            new=AsyncMock(
                side_effect=[
                    Mock(file=file, code=0, success=Mock(return_value=True))
                    for file in files
                ]
            ),
        ) as get:
            paths = await adapter.download_images(
                "om_origin", ("img_v3_first", "img_v3_next"), self.path
            )
        requests = [call.args[0] for call in get.await_args_list]
        self.assertEqual(
            [
                (request.message_id, request.file_key, request.type)
                for request in requests
            ],
            [
                ("om_origin", "img_v3_first", "image"),
                ("om_origin", "img_v3_next", "image"),
            ],
        )
        self.assertEqual([path.read_bytes() for path in paths], [PNG, JPEG])
        self.assertTrue(all(file.closed for file in files))

    async def test_oversized_or_denied_resources_fail_explicitly(self):
        adapter = lark.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )
        endpoint = adapter.client.im.v1.message_resource
        for response, error in (
            (Mock(code=99991672, file=None), "只读权限"),
            (
                Mock(code=0, file=BytesIO(PNG), success=Mock(return_value=True)),
                "超过 10 MiB",
            ),
        ):
            with (
                self.subTest(error=error),
                patch.object(endpoint, "aget", new=AsyncMock(return_value=response)),
                patch.object(lark, "LARK_IMAGE_LIMIT_BYTES", 8),
            ):
                with self.assertRaisesRegex(BridgeError, error):
                    await adapter.download_images(
                        "om_origin", ("img_v3_first",), self.path
                    )
        self.assertEqual(list(self.path.glob("*.png")), [])

    async def test_resource_download_has_a_bounded_wait(self):
        adapter = lark.LarkMessages(
            {"app_id": "cli_mock", "app_secret": "mock", "owner": OWNER}
        )

        async def slow_response(request):
            await asyncio.sleep(60)

        with (
            patch.object(
                adapter.client.im.v1.message_resource, "aget", side_effect=slow_response
            ),
            patch.object(lark, "LARK_API_TIMEOUT_SECONDS", 0.01),
        ):
            with self.assertRaisesRegex(BridgeError, "截图超时"):
                await adapter.download_images("om_origin", ("img_v3_first",), self.path)
