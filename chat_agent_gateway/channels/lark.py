"""Receive owner conversations and deliver external notices in a private Lark chat."""

import asyncio
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from contextlib import closing, contextmanager
from functools import partial
from getpass import GetPassWarning, getpass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from subprocess import SubprocessError
from threading import Event, Lock, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request as HTTPRequest, build_opener
from warnings import catch_warnings, simplefilter

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    CreatePinRequest,
    CreatePinRequestBody,
    DeletePinRequest,
    GetMessageResourceRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTriggerResponse,
)
from lark_oapi.core.token.manager import TokenManager

from ..approval import Approvals, Reply
from ..config import SETTINGS
from ..conversations import Conversations
from ..local import acquire_lock, require_private
from ..notify import (
    MATTERMOST,
    OPENPROJECT,
    OPENPROJECT_USER_ID,
    BridgeError,
    NoRedirect,
    openproject_client,
    write_state,
)
from ..openproject_queries import (
    NUMBER_TOKEN,
    TICKET_TOPIC,
    ticket_references,
)
from ..openproject_watch import (
    assigned_open_ticket_report,
    search_ticket_report,
    ticket_progress_report,
    ticket_summary,
)
from ..paths import STATE_DIR as MATTERMOST_STATE
from ..workflow import ApprovalWorkflow, RunJob
from .lark_content import parse_message
from .lark_mattermost import (
    MattermostReplies,
    acknowledge,
    draft_version,
    reply_body,
    verified_self_chat,
    verified_thread,
)
from .lark_openproject import (
    OpenProjectWrites,
    parse_change,
    prepare as prepare_openproject_change,
)
from .lark_progress import (
    PIN_MARKER,
    REFRESH_SECONDS,
    ProgressBoard,
    ProgressCardUnavailable,
)
from .lark_tasks import TaskControls
from .mattermost import post
from .mattermost_watch import enable_mattermost, watch_mattermost

STATE_DIR = MATTERMOST_STATE / "lark"
OPEN_ID = re.compile(r"ou_[a-zA-Z0-9_-]+")
APP_ID = re.compile(r"cli_[a-zA-Z0-9]+")
INBOX = "lark-private-chat"
APPROVAL_ACTIONS = {"确认", "取消"}
OP_WRITE_ACTIONS = {"批准工单更新", "取消工单更新"}
TASK_ACTIONS = {
    "查看任务",
    "取消排队",
    "停止执行",
    "补充或继续",
    "提交任务指令",
    "快速查工单",
}
TASK_COMMAND = re.compile(r"任务\s*#?([1-9][0-9]{0,17})")
QUICK_TICKET_COMMAND = re.compile(r"快速查看\s*#?([1-9][0-9]{0,17})")
DIALOG_ACTIONS = {"新开会话": True, "继续当前会话": False}
START_MATTERMOST_TASK = "开始处理"
START_ASSIGNMENT = "开始处理工单"
MANUAL_MATTERMOST_REPLY = "只回复"
ACKNOWLEDGE_MATTERMOST = "标记收到"
MATTERMOST_SELF_COMMAND = re.compile(
    r"发送\s*Mattermost\s*私信给自己\s*[:：](?P<body>.*)",
    re.IGNORECASE | re.DOTALL,
)
MATTERMOST_REPLY_ACTIONS = {
    "批准发送": "approve",
    "取消发送": "cancel",
    "修改正文": "revise",
    "完全自己编辑": "rewrite",
    "保存正文": "save",
}
MATTERMOST_TASK_INSTRUCTION = (
    "处理这条 Mattermost 消息里明确交给我的任务。核对目标后进行必要的仓库检查或修改，"
    "并写一段可直接发回原线程的中文回复草稿。信息不足或需要操作外部系统时，"
    "说明卡点。不要自行发消息。"
)
RECIPIENT_COMMAND = re.compile(
    r"确认\s+审批([1-9][0-9]{0,18})\s+([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"
)
OP_SITE = r"(?:openproject|op)(?:上)?"
OP_OWNER = r"(?:我名下的?|我的|分配给我的|我)"
OP_UNCLOSED = r"(?:目前|当前)?(?:还?有)?(?:哪些|什么|所有)?(?:还?没有?关闭|未关闭|没关|未关)(?:的)?"
OP_TICKET = r"(?:工单|tickets?)"
OPEN_TICKETS_QUERY = re.compile(
    rf"""
    (?:请|麻烦)?(?:帮我)?(?:查询|查(?:一下|下)?|看(?:一下|下)?|列出|列一下)?
    (?:
        (?:{OP_SITE}(?:有)?{OP_OWNER}|我在{OP_SITE}|{OP_OWNER}{OP_SITE}){OP_UNCLOSED}{OP_TICKET}
        | {OP_OWNER}{OP_UNCLOSED}{OP_SITE}{OP_TICKET}
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Lark's text message limit.
LARK_TEXT_LIMIT_BYTES = 150 * 1024
LARK_CARD_LIMIT_BYTES = 30 * 1024
LARK_API_TIMEOUT_SECONDS = 15
# Lark's image upload limit and the OpenAI vision request limits.
LARK_IMAGE_LIMIT_BYTES = 10 * 1024 * 1024
LARK_FILE_LIMIT_BYTES = 30_000_000
CODEX_IMAGE_COUNT_LIMIT = 1500
CODEX_IMAGE_PAYLOAD_LIMIT_BYTES = 512_000_000


def reply_text(text):
    return re.sub(r"<(?=/?at(?:\s|>))", "＜", text, flags=re.IGNORECASE)


def reply_body_payload(kind, content, uuid=None):
    return (
        ReplyMessageRequestBody.builder()
        .msg_type(kind)
        .content(json.dumps(content, ensure_ascii=False))
        .uuid(uuid)
        .build()
    )


def read_config(path):
    try:
        with path.open(encoding="utf-8") as file:
            require_private(path, file, exact_mode=0o600)
            config = json.load(file)
    except FileNotFoundError:
        raise BridgeError("请先运行 pair，绑定你的 Lark 账号。") from None
    except ValueError:
        raise BridgeError("Lark 凭据文件格式有误。") from None
    if (
        not isinstance(config, dict)
        or not APP_ID.fullmatch(str(config.get("app_id", "")))
        or not isinstance(config.get("app_secret"), str)
        or not config["app_secret"]
        or not OPEN_ID.fullmatch(str(config.get("owner", "")))
    ):
        raise BridgeError("Lark 凭据文件格式有误。")
    return config


def dispatcher():
    return lark.EventDispatcherHandler.builder("", "")


@contextmanager
def long_connection(config, handler):
    client = lark.ws.Client(
        config["app_id"],
        config["app_secret"],
        domain=lark.LARK_DOMAIN,
        event_handler=handler,
        log_level=lark.LogLevel.CRITICAL,
    )
    exited = Event()

    def connect():
        try:
            client.start()
        except Exception as error:
            print(f"Lark 长连接停止（{type(error).__name__}）。", file=sys.stderr)
        finally:
            exited.set()

    Thread(target=connect, name="lark-connection", daemon=True).start()
    yield exited


def wait_for_event(event, exited):
    while not event.wait(0.5):
        if exited.is_set():
            raise BridgeError("Lark 长连接已停止，请核对应用凭据和长连接配置。")


def private_sender(data):
    if not data.event or not data.event.message or not data.event.sender:
        return None
    message = data.event.message
    sender = data.event.sender
    if (
        message.chat_type != "p2p"
        or sender.sender_type != "user"
        or not sender.sender_id
        or not sender.sender_id.open_id
    ):
        return None
    return sender.sender_id.open_id


def private_text(data):
    sender = private_sender(data)
    if not sender or data.event.message.message_type != "text":
        return None
    content = parse_message("text", data.event.message.content)
    return (sender, content.text) if content else None


def pair(path):
    if path.exists():
        raise BridgeError("这台电脑已绑定 Lark 应用。")
    if not sys.stdin.isatty():
        raise BridgeError("请在终端运行 pair。")
    app_id = input("Lark App ID: ").strip()
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        try:
            app_secret = getpass("Lark App Secret: ").strip()
        except GetPassWarning:
            raise BridgeError("终端无法隐藏 App Secret。") from None
    if not APP_ID.fullmatch(app_id) or not app_secret:
        raise BridgeError("Lark App ID 或 App Secret 无效。")
    config = {"app_id": app_id, "app_secret": app_secret}
    code = f"绑定 {secrets.token_urlsafe(12)}"
    paired = Event()

    def receive(data):
        if paired.is_set():
            return
        message = private_text(data)
        if (
            message
            and message[0]
            and OPEN_ID.fullmatch(message[0])
            and message[1] == code
        ):
            owner, _ = message
            config["owner"] = owner
            paired.set()

    handler = dispatcher().register_p2_im_message_receive_v1(receive).build()
    with long_connection(config, handler) as exited:
        print("连接启动后，在 Lark 开发者后台保存长连接配置并发布应用。", flush=True)
        print(f"私聊机器人发送「{code}」（不含引号）。", flush=True)
        wait_for_event(paired, exited)
    write_state(path, config)
    print("Lark 已绑定。", flush=True)


class FileUploadMissing(BridgeError):
    pass


class LarkMessages:
    def __init__(self, config):
        self.owner = config["owner"]
        self.client = (
            lark.Client.builder()
            .app_id(config["app_id"])
            .app_secret(config["app_secret"])
            .domain(lark.LARK_DOMAIN)
            .log_level(lark.LogLevel.CRITICAL)
            .timeout(LARK_API_TIMEOUT_SECONDS)
            .build()
        )

    def send(self, kind, content, *, recipient=None, uuid=None):
        return self._create(
            "email" if recipient else "open_id",
            recipient or self.owner,
            kind,
            content,
            uuid=uuid,
        ).message_id

    def send_progress_card(self, chat, card, *, uuid):
        message = self._create("chat_id", chat, "interactive", card, uuid=uuid)
        return message.message_id, message.message_position

    def send_owner_progress_card(self, card, *, uuid):
        message = self._create("open_id", self.owner, "interactive", card, uuid=uuid)
        if not message.chat_id:
            raise BridgeError("Lark 看板已发送，但没有返回私聊 ID")
        return message.chat_id, message.message_id, message.message_position

    def _create(self, id_type, recipient, kind, content, *, uuid=None):
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(recipient)
                .msg_type(kind)
                .content(json.dumps(content, ensure_ascii=False))
                .uuid(uuid)
                .build()
            )
            .build()
        )
        return self._send(self.client.im.v1.message.create, request)

    def reply(self, message_id, text, *, uuid=None):
        return self._reply(message_id, "text", {"text": text}, uuid)

    def reply_card(self, message_id, card):
        return self._reply(message_id, "interactive", card)

    def reply_file(self, message_id, name, content):
        if not content or len(content) > LARK_FILE_LIMIT_BYTES:
            raise BridgeError("结果文件大小超过飞书限制，或文件为空。")
        with BytesIO(content) as file:
            request = (
                CreateFileRequest.builder()
                .request_body(
                    CreateFileRequestBody.builder()
                    .file_type("stream")
                    .file_name(name)
                    .file(file)
                    .build()
                )
                .build()
            )
            try:
                response = self.client.im.v1.file.create(request)
            except Exception as error:
                raise BridgeError(
                    f"上传结果文件失败（{type(error).__name__}）。"
                ) from None
        if response.code == 99991672:
            raise FileUploadMissing(
                "飞书机器人缺少上传文件权限（im:resource:upload）。"
            )
        if not response.success() or not response.data or not response.data.file_key:
            raise BridgeError(f"飞书未确认结果文件上传（代码 {response.code}）。")
        return self._reply(message_id, "file", {"file_key": response.data.file_key})

    async def download_file(self, message_id, key, name, directory):
        return await asyncio.to_thread(
            self._download_file, message_id, key, name, directory
        )

    def _download_file(self, message_id, key, name, directory):
        try:
            token = TokenManager.get_self_tenant_token(self.client.config)
        except Exception as error:
            raise BridgeError(f"飞书附件认证失败（{type(error).__name__}）。") from None
        url = (
            f"{lark.LARK_DOMAIN}/open-apis/im/v1/messages/"
            f"{quote(message_id, safe='')}/resources/{quote(key, safe='')}?type=file"
        )
        request = HTTPRequest(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept-Encoding": "identity",
            },
        )
        clean = re.sub(r"[^\w.()+ -]", "_", name).lstrip(". ").strip()[:120] or "附件"
        path = directory / clean
        total = 0
        deadline = monotonic() + 30
        try:
            with build_opener(NoRedirect()).open(
                request, timeout=LARK_API_TIMEOUT_SECONDS
            ) as source:
                size = source.headers.get("Content-Length")
                expected = int(size) if size else None
                if expected is not None and expected > LARK_FILE_LIMIT_BYTES:
                    raise BridgeError("飞书附件超过 30 MB。")
                if (
                    not source.headers.get("Content-Disposition")
                    and source.headers.get_content_type() == "application/json"
                ):
                    raise BridgeError("飞书返回了接口状态，未返回附件。")
                with path.open("xb") as target:
                    while data := source.read1(65536):
                        total += len(data)
                        if total > LARK_FILE_LIMIT_BYTES:
                            raise BridgeError("飞书附件超过 30 MB。")
                        if monotonic() > deadline:
                            raise BridgeError("飞书附件下载超时。")
                        target.write(data)
                if expected is not None and total != expected:
                    raise BridgeError("飞书附件没有下载完整。")
        except HTTPError as error:
            with error:
                raise BridgeError(f"飞书未返回附件（HTTP {error.code}）。") from None
        except (OSError, ValueError) as error:
            raise BridgeError(f"飞书文件下载失败（{type(error).__name__}）。") from None
        return path

    def _reply(self, message_id, kind, content, uuid=None):
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(reply_body_payload(kind, content, uuid))
            .build()
        )
        return self._send(self.client.im.v1.message.reply, request).message_id

    async def download_images(self, message_id, image_keys, directory):
        if len(image_keys) > CODEX_IMAGE_COUNT_LIMIT:
            raise BridgeError("这条飞书消息的图片数量超过 Codex 的上限。")
        paths = []
        encoded_bytes = 0
        for index, key in enumerate(image_keys, start=1):
            request = (
                GetMessageResourceRequest.builder()
                .message_id(message_id)
                .file_key(key)
                .type("image")
                .build()
            )
            try:
                async with asyncio.timeout(LARK_API_TIMEOUT_SECONDS):
                    response = await self.client.im.v1.message_resource.aget(request)
            except TimeoutError:
                raise BridgeError(f"下载飞书第 {index} 张截图超时。") from None
            except Exception as error:
                raise BridgeError(
                    f"下载飞书第 {index} 张截图失败（{type(error).__name__}）。"
                ) from None
            if response.code == 99991672:
                raise BridgeError("飞书机器人还缺消息只读权限，无法下载截图。")
            if not response.success() or response.file is None:
                raise BridgeError(
                    f"飞书未返回第 {index} 张截图（代码 {response.code}）。"
                )
            with response.file as source:
                data = source.read(LARK_IMAGE_LIMIT_BYTES + 1)
            if len(data) > LARK_IMAGE_LIMIT_BYTES:
                raise BridgeError(f"飞书第 {index} 张截图超过 10 MiB。")
            encoded_bytes += 4 * ((len(data) + 2) // 3)
            if encoded_bytes >= CODEX_IMAGE_PAYLOAD_LIMIT_BYTES:
                raise BridgeError("这条飞书消息的图片总大小超过 Codex 的上限。")
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                suffix = ".png"
            elif data.startswith(b"\xff\xd8\xff"):
                suffix = ".jpg"
            elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                suffix = ".webp"
            else:
                raise BridgeError(
                    f"飞书第 {index} 张截图无法读取。请发送 PNG、JPEG 或 WebP。"
                )
            path = directory / f"{index}{suffix}"
            path.write_bytes(data)
            paths.append(path)
        return tuple(paths)

    def update_card(self, message_id, card):
        request = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        try:
            response = self.client.im.v1.message.patch(request)
        except Exception as error:
            raise BridgeError(
                f"Lark 卡片更新请求失败（{type(error).__name__}）"
            ) from None
        if response.code in (230031, 230110):  # Expired or deleted.
            raise ProgressCardUnavailable("Lark 看板已过期或删除")
        if not response.success():
            raise BridgeError(f"Lark 卡片更新失败（代码 {response.code}）")

    def pin_progress_card(self, message_id):
        request = (
            CreatePinRequest.builder()
            .request_body(CreatePinRequestBody.builder().message_id(message_id).build())
            .build()
        )
        try:
            response = self.client.im.v1.pin.create(request)
        except Exception as error:
            raise BridgeError(f"Lark 置顶请求失败（{type(error).__name__}）") from None
        if not response.success():
            raise BridgeError(f"Lark 置顶失败（代码 {response.code}）")
        if (
            not response.data
            or not response.data.pin
            or response.data.pin.message_id != message_id
        ):
            raise BridgeError("Lark 未返回指定看板的置顶记录")

    def unpin_progress_card(self, message_id):
        request = DeletePinRequest.builder().message_id(message_id).build()
        try:
            response = self.client.im.v1.pin.delete(request)
        except Exception as error:
            raise BridgeError(
                f"Lark 取消旧看板置顶请求失败（{type(error).__name__}）"
            ) from None
        if not response.success() and response.code not in (230011, 230110):
            raise BridgeError(f"Lark 取消旧看板置顶失败（代码 {response.code}）")

    @staticmethod
    def _send(operation, request):
        try:
            response = operation(request)
        except Exception as error:
            raise BridgeError(f"Lark 发送失败（{type(error).__name__}）。") from None
        if not response.success() or not response.data or not response.data.message_id:
            raise BridgeError(f"Lark 发送未得到消息 ID（代码 {response.code}）。")
        return response.data


def plain(text):
    return {"tag": "plain_text", "content": text}


def card_button(label, *, decision=None, url=None, primary=False):
    button = {"tag": "button", "text": plain(label)}
    if decision:
        button.update(
            value={"decision": decision}, type="primary" if primary else "default"
        )
    if url:
        button["url"] = url
    return button


def task_detail_card(task, details, *, edit=False):
    state = details["status"]
    labels = {
        "approved": "排队中",
        "running": "处理中",
        "ready": "等待回传",
        "sending": "正在回传",
        "sent": "已回复",
        "cancelled": "已取消排队",
        "awaiting_dialog_choice": "等待选择会话",
        "reply_unconfirmed": "投递未确认",
    }
    status = labels.get(state, "等待处理")
    if details["openproject_state"]:
        status = {
            "ready": "正在准备工单审批",
            "awaiting": "待批准工单更新",
            "queued": "工单更新已排队",
            "sending": "正在更新工单",
            "sent": "工单已更新",
            "failed": "工单更新被拒绝",
            "cancelled": "已取消工单更新",
            "unconfirmed": "工单更新结果未确认",
        }.get(details["openproject_state"], status)
    if details["is_blocked"]:
        status = "需要核对"
    elements = [{"tag": "div", "text": plain(details["summary"][:1200] or "任务")}]
    if details["events"]:
        elements.append(
            {
                "tag": "div",
                "text": plain(
                    "\n".join(
                        f"{label} · {detail[:180]}" if detail else label
                        for label, detail in details["events"]
                    )
                ),
            }
        )
    if details["result"]:
        preview = details["result"]
        if len(preview) > 700:
            preview = preview[:699] + "…"
        elements.append({"tag": "div", "text": plain(preview)})
    actions = []
    if state == "approved":
        actions.append(card_button("取消排队", decision="取消排队"))
    if state == "running" and details["session_id"]:
        actions.append(card_button("停止执行", decision="停止执行"))
    if (
        details["message"]
        and not edit
        and (details["session_id"] or state == "running")
    ):
        actions.append(card_button("补充或继续", decision="补充或继续"))
    if edit:
        if state == "running" and details["session_id"]:
            elements.append(
                {
                    "tag": "note",
                    "elements": [
                        plain("提交后会停止当前执行，再接着原会话处理补充指令。")
                    ],
                }
            )
        save = card_button("提交任务指令", decision="提交任务指令", primary=True)
        save.update(name="save_instruction", action_type="form_submit")
        elements.append(
            {
                "tag": "form",
                "name": "task_instruction",
                "elements": [
                    {
                        "tag": "input",
                        "name": "instruction",
                        "input_type": "multiline_text",
                        "required": True,
                    },
                    save,
                ],
            }
        )
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"enable_forward": False, "update_multi": True},
        "header": {"title": plain(f"任务 #{task} · {status}")},
        "elements": elements,
    }


def openproject_write_card(plan, *, state="awaiting"):
    title = {
        "awaiting": "确认 OpenProject 更新",
        "queued": "已排队更新工单",
        "cancelled": "已取消工单更新",
        "sent": "OpenProject 已更新",
        "failed": "OpenProject 拒绝了这项更新",
        "unconfirmed": "OpenProject 更新结果未确认",
    }[state]
    action = (
        f"评论\n{plan['value']}"
        if plan["kind"] == "comment"
        else f"状态由「{plan['previous']}」改为「{plan['value']}」"
    )
    elements = [
        {"tag": "div", "text": plain(f"工单 #{plan['ticket']} · {plan['subject']}")},
        {"tag": "div", "text": plain(action)},
    ]
    buttons = [
        card_button("看工单", url=f"{OPENPROJECT}/work_packages/{plan['ticket']}")
    ]
    if state == "awaiting":
        buttons[:] = [
            card_button("批准工单更新", decision="批准工单更新", primary=True),
            card_button("取消工单更新", decision="取消工单更新"),
            *buttons,
        ]
    return {
        "config": {"enable_forward": False, "update_multi": True},
        "header": {"title": plain(title)},
        "elements": [*elements, {"tag": "action", "actions": buttons}],
    }


def dialog_choice_card(summary, *, reason=None, selected=None):
    def preview(text):
        text = " ".join(text.split())
        return text if len(text) <= 280 else text[:279] + "…"

    elements = [{"tag": "div", "text": plain(preview(summary))}]
    if selected is None:
        elements += [
            {"tag": "note", "elements": [plain(preview(reason))]},
            {
                "tag": "action",
                "actions": [
                    card_button(label, decision=label, primary=fresh)
                    for label, fresh in DIALOG_ACTIONS.items()
                ],
            },
        ]
    else:
        elements.append(
            {"tag": "note", "elements": [plain(f"已选择「{selected}」，任务已排队。")]}
        )
    return {
        "config": {"enable_forward": False, "update_multi": True},
        "header": {
            "title": plain(
                "这条任务在哪个会话处理？" if selected is None else "已选定任务会话"
            )
        },
        "elements": elements,
    }


def approval_card(
    title,
    summary,
    *,
    source=None,
    diagnostic=None,
    details=None,
    from_mattermost=False,
    mattermost_task=False,
    assignment=False,
    mattermost_status=None,
    receipt=None,
    notice=False,
):
    actions = [
        {
            "tag": "button",
            "text": plain(action),
            "type": "primary" if action == "确认" else "default",
            "value": {"decision": action, "diagnostic": diagnostic or ""},
        }
        for action in (() if notice else ("确认", "取消"))
    ]
    available = mattermost_status in (None, "notified", "discussed")
    if assignment:
        actions.append(card_button("开始处理", decision=START_ASSIGNMENT, primary=True))
    if mattermost_task and available:
        actions.append(
            card_button(
                START_MATTERMOST_TASK, decision=START_MATTERMOST_TASK, primary=True
            )
        )
    if from_mattermost and notice and mattermost_task:
        if available:
            actions.append(
                card_button(MANUAL_MATTERMOST_REPLY, decision=MANUAL_MATTERMOST_REPLY)
            )
        if receipt not in ("queued", "sending", "sent"):
            actions.append(
                card_button(ACKNOWLEDGE_MATTERMOST, decision=ACKNOWLEDGE_MATTERMOST)
            )
    if source:
        link = "看原消息" if from_mattermost else "看工单"
        actions.append({"tag": "button", "text": plain(link), "url": source})
    elements = [{"tag": "div", "text": plain(summary)}]
    if details:
        elements.append(
            {
                "tag": "collapsible_panel",
                "expanded": False,
                "header": {
                    "title": plain("消息详情" if from_mattermost else "工单详情"),
                    "icon": {
                        "tag": "standard_icon",
                        "token": "down-small-ccm_outlined",
                    },
                    "icon_position": "follow_text",
                },
                "elements": [{"tag": "div", "text": plain(details)}],
            }
        )
    if notice and (not from_mattermost or (mattermost_task and available)):
        instruction = "回复这条提醒，告诉我你想怎么处理。"
        if assignment:
            instruction = "点「开始处理」分析工单，结果会回复到这里。"
        elif mattermost_task:
            instruction = "点「开始处理」交给 Codex，也可以回复这条提醒补充要求。"
        elements.append({"tag": "note", "elements": [plain(instruction)]})
    if from_mattermost and notice:
        receipt_label = {
            "queued": "收到标记待发送",
            "sending": "正在标记收到",
            "sent": "👀 已标记收到",
            "unconfirmed": "收到标记未确认，可再次点「标记收到」核对",
        }.get(receipt)
        state_label = {
            "approved": "任务已排队",
            "running": "Codex 正在处理",
            "ready": "正在准备回复卡",
            "sending": "正在发送",
            "draft": "待你批准回信",
            "rewrite": "待你填写回信",
            "revise": "正在编辑回信",
            "reply_sent": "已回复 Mattermost",
            "cancelled": "已取消回复",
            "blocked": "任务需要核对",
            "failed": "回复未发送",
            "unconfirmed": "回复送达未确认",
            "reply_unconfirmed": "飞书投递未确认",
            "interrupted": "任务已中断，待核对",
        }.get(mattermost_status)
        labels = [label for label in (receipt_label, state_label) if label]
        if labels:
            elements.append({"tag": "note", "elements": [plain(" · ".join(labels))]})
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {
            "enable_forward": False,
            **({"update_multi": True} if from_mattermost or assignment else {}),
        },
        "header": {"title": plain(title)},
        "elements": elements,
    }


def mattermost_reply_card(
    result, source, state, *, sent_url=None, detail=None, manual=False
):
    title = {
        "draft": "Mattermost 回复草稿",
        "blocked": "Mattermost 任务待核对",
        "sent": "已发回 Mattermost",
        "failed": "Mattermost 回复未发送",
        "unconfirmed": "Mattermost 回复送达未确认",
        "cancelled": "Mattermost 回复已取消",
        "revise": "修改 Mattermost 回复",
        "rewrite": "自己编辑 Mattermost 回复",
    }[state]
    if not source:
        title = {
            "draft": "Mattermost 私信草稿",
            "blocked": "Mattermost 私信待核对",
            "sent": "Mattermost 私信已发送",
            "failed": "Mattermost 私信未发送",
            "unconfirmed": "Mattermost 私信送达未确认",
            "cancelled": "Mattermost 私信已取消",
            "revise": "修改 Mattermost 私信",
            "rewrite": "自己编辑 Mattermost 私信",
        }[state]

    def button(label, *, decision=None, primary=False):
        action = card_button(label, decision=decision or label, primary=primary)
        action["value"]["version"] = draft_version(result)
        return action

    elements = []
    actions = [card_button("看原消息", url=source)] if source else []
    if state in ("revise", "rewrite"):
        save = button("保存正文", primary=True)
        save.update(name="save_body", action_type="form_submit")
        elements.append(
            {
                "tag": "form",
                "name": "mattermost_body",
                "elements": [
                    {
                        "tag": "input",
                        "name": "body",
                        "input_type": "multiline_text",
                        "default_value": result if state == "revise" else "",
                        "required": True,
                    },
                    save,
                ],
            }
        )
        actions.insert(0, button("取消", decision="取消发送"))
    else:
        elements.append(
            {
                "tag": "div",
                "text": plain(
                    result if manual or state == "blocked" else reply_body(result)
                ),
            }
        )
        if state in ("draft", "failed"):
            actions[:0] = [
                button("批准发送", primary=True),
                button("取消", decision="取消发送"),
                button("修改正文"),
                button("完全自己编辑"),
            ]
    if not source:
        elements.append(
            {"tag": "note", "elements": [plain("发送位置：Mattermost 自聊")]}
        )
    if detail:
        elements.append({"tag": "note", "elements": [plain(detail)]})
    if sent_url:
        actions.insert(
            0, card_button("看已发回复" if source else "看已发私信", url=sent_url)
        )
    if actions:
        elements.append({"tag": "action", "actions": actions})
    return {
        "config": {"enable_forward": False, "update_multi": True},
        "header": {"title": plain(title)},
        "elements": elements,
    }


def mattermost_card_fits(card):
    content = json.dumps(card, ensure_ascii=False)
    return (
        len(json.dumps({"content": content}, ensure_ascii=False).encode())
        < LARK_CARD_LIMIT_BYTES
    )


def ticket_card(task, request, *, mattermost_status=None, receipt=None):
    from_mattermost = bool(
        MATTERMOST and request["source"].startswith(f"{MATTERMOST}/_redirect/pl/")
    )
    if from_mattermost:
        title = "Mattermost 私聊" if request.get("direct_message") else "Mattermost @你"
        if request["topic"].startswith("ticket:"):
            title += f" · #{request['topic'].removeprefix('ticket:')}"
        update = body = request["summary"]
    else:
        title, _, body = request["summary"].partition("\n\n")
        update = request.get("update", "")
    lines = [line.strip() for line in update.splitlines() if line.strip()]
    preview = "\n".join(lines[:3])
    if len(lines) > 3 or len(preview) > 120:
        preview = preview[:119].rstrip() + "…"
    if preview:
        title = f"{title}\n\n{preview}"
        if body == preview:
            body = ""
        elif not from_mattermost:
            # Only omit complete paragraphs already visible in the preview.
            while body:
                first, _, rest = body.partition("\n\n")
                if not first or first not in preview.splitlines():
                    break
                body = rest
    elif len(body) <= 120 and len(body.splitlines()) <= 3:
        if body:
            title = f"{title}\n\n{body}"
        body = ""
    if len(body) > 2000:
        link = "原消息" if from_mattermost else "工单"
        body = body[:2000].rstrip() + f"\n\n剩余内容见{link}。"
    return approval_card(
        f"提醒 {task}",
        title,
        source=request["source"],
        details=body,
        from_mattermost=from_mattermost,
        mattermost_task=from_mattermost and request.get("mattermost_task", False),
        assignment=not from_mattermost
        and request.get("openproject_assignment") is True,
        mattermost_status=mattermost_status,
        receipt=receipt,
        notice=True,
    )


def action_data(data, owner):
    event = data.event
    if not event or not event.operator or event.operator.open_id != owner:
        return None
    if not event.context or not event.context.open_message_id or not event.action:
        return None
    values = event.action.value or {}
    action = values.get("decision")
    if not isinstance(action, str) or action not in (
        APPROVAL_ACTIONS
        | OP_WRITE_ACTIONS
        | TASK_ACTIONS
        | {
            START_ASSIGNMENT,
            START_MATTERMOST_TASK,
            MANUAL_MATTERMOST_REPLY,
            ACKNOWLEDGE_MATTERMOST,
        }
        | MATTERMOST_REPLY_ACTIONS.keys()
        | DIALOG_ACTIONS.keys()
    ):
        return None
    return event.context.open_message_id, action, values.get("diagnostic", "")


def toast(text, kind="success"):
    return P2CardActionTriggerResponse({"toast": {"type": kind, "content": text}})


def check(config, messages):
    verified = Event()
    diagnostic = secrets.token_urlsafe(16)

    def receive(data):
        details = action_data(data, messages.owner)
        if details and details[2] == diagnostic:
            verified.set()
            return toast("按钮回调成功。")
        return toast("这张卡不属于本次检查。", "warning")

    handler = dispatcher().register_p2_card_action_trigger(receive).build()
    with long_connection(config, handler) as exited:
        messages.send(
            "interactive",
            approval_card(
                "审批按钮测试",
                "随便点一个按钮。这张卡只测连接。",
                diagnostic=diagnostic,
            ),
        )
        print("测试卡已发到机器人私聊，请点「确认」或「取消」。", flush=True)
        wait_for_event(verified, exited)
        print("Lark 发卡和按钮回调都已通过。", flush=True)
        if sys.stdin.isatty():
            input("看到 Lark 的提示后，按回车结束测试。")


class VerifiedOpenProject:
    def __init__(self, api):
        self.api = api
        self.lock = Lock()
        self.verified = False

    def verify(self):
        with self.lock:
            if not self.verified:
                if self.api.request("/api/v3/users/me")["id"] != OPENPROJECT_USER_ID:
                    raise BridgeError("OpenProject 登录身份与配置的用户不符。")
                self.verified = True

    def request(self, path, body=None, *, method=None):
        self.verify()
        if method is None:
            return self.api.request(path, body)
        return self.api.request(path, body, method=method)

    def request_with_headers(self, path, body=None, *, extra_headers=None):
        self.verify()
        return self.api.request_with_headers(path, body, extra_headers=extra_headers)


class LarkChannel(ApprovalWorkflow):
    def __init__(
        self,
        op,
        messages,
        approvals,
        cursor_path,
        *,
        run_job: RunJob,
        pin_progress=False,
    ):
        super().__init__(op, approvals, cursor_path, run_job)
        self.messages = messages
        self.dialogs = Conversations(approvals)
        self.mattermost_replies = MattermostReplies(approvals)
        self.tasks = TaskControls(approvals)
        self.openproject_writes = OpenProjectWrites(approvals)
        self.board = ProgressBoard(approvals, messages, pin=pin_progress)
        self.delivery_lock = Lock()
        self.notice_retry_after = {}

    async def execute(self, *, quick=False):
        for task in self.tasks.queued(quick):
            await self.execute_task(task)
            if not quick and self.tasks.has_priority():
                return

    async def run_task(self, task_id, request):
        def progress(label, *, detail=None):
            self.dialogs.progress(task_id, label, detail=detail)

        request["use_cli_model_settings"] = True
        if request.get("conversation"):
            request["lark_result_file"] = True
        if write := request.get("openproject_write"):
            if self.op is None:
                raise BridgeError("请先配置 OpenProject。")
            plan = await asyncio.to_thread(prepare_openproject_change, self.op, write)
            await asyncio.to_thread(self.openproject_writes.draft, task_id, plan)
            return "等待你批准工单更新。", False
        if quick := request.get("quick_openproject"):
            if self.op is None:
                raise BridgeError("请先配置 OpenProject。")
            if quick == "assigned":
                return await self.read_openproject(
                    task_id, progress, (), (), "assigned_open", None
                )
            return await self.read_openproject(
                task_id, progress, (quick,), (), "ticket_progress", quick
            )

        prior_scope = (
            self.tasks.previous_scope(request["continue_task"])
            if request.get("continue_task")
            else None
        )
        if prior_scope:
            request["continuation_scope"] = prior_scope

        def codex_session(scope):
            if prior_scope and list(scope) != prior_scope:
                raise BridgeError(
                    "继续任务选择的工作区或权限与原会话不同，请核对任务目标。"
                )
            key = json.dumps(
                (self.tasks.session_scope(task_id), *scope), ensure_ascii=False
            )
            return {
                "id": self.tasks.session(key),
                "save": partial(self.tasks.save_session, task_id, key),
                "interrupted": partial(self.tasks.interrupted, task_id),
            }

        request["codex_session"] = codex_session
        if request.get("mattermost_draft"):
            _, account = await asyncio.to_thread(verified_thread, request)
            request.update(
                conversation=True,
                reference=request["summary"],
                summary=(
                    f"我的 Mattermost 账号是 @{account['username']}。"
                    + MATTERMOST_TASK_INSTRUCTION
                ),
                history=lambda: self.dialogs.notice_history(task_id),
            )
        elif request.get("conversation"):
            request["allow_mattermost_self_draft"] = True
            if SETTINGS.lark_use_local_codex:
                request["use_local_codex"] = True
            instruction = "".join(request["summary"].split()).rstrip("？?。！!")
            if not request.get("lark_image_keys") and OPEN_TICKETS_QUERY.fullmatch(
                instruction
            ):
                if self.op is None:
                    raise BridgeError("请先配置 OpenProject，再查询名下工单。")
                if not request.get("assess_dialog"):
                    return await self.read_openproject(
                        task_id, progress, (), (), "assigned_open", None
                    )
            if self.op is not None:
                current = request["summary"]
                current_ids = tuple(
                    dict.fromkeys(
                        (*ticket_references(current), *NUMBER_TOKEN.findall(current))
                    )
                )
                conversation_ids = await asyncio.to_thread(
                    self.ticket_context, task_id, request
                )
                request["openproject_scope"] = {
                    "current_message_ids": current_ids,
                    "conversation_ticket_ids": conversation_ids,
                }
                request["openproject_read"] = partial(
                    self.read_openproject,
                    task_id,
                    progress,
                    current_ids,
                    conversation_ids,
                )
            request["history"] = lambda: self.dialogs.history(task_id)
        if MATTERMOST and request["source"].startswith(f"{MATTERMOST}/_redirect/pl/"):
            ticket_id = request["topic"].removeprefix("ticket:")
            if ticket_id.isdecimal():
                if request.get("assess_dialog"):
                    request["load_notice_context"] = partial(
                        self.load_notice_context, request, ticket_id, progress
                    )
                else:
                    await self.load_notice_context(request, ticket_id, progress)
        image_keys = request.get("lark_image_keys")
        if image_keys or request.get("lark_file_key"):
            if image_keys:
                progress("读取飞书截图", detail=f"共 {len(image_keys)} 张")
            with tempfile.TemporaryDirectory(
                prefix="gateway-lark-images-"
            ) as directory:
                if image_keys:
                    request["image_paths"] = await self.messages.download_images(
                        request["root_id"], image_keys, Path(directory)
                    )
                if request.get("lark_file_key"):
                    progress("读取飞书文件")
                    request["file_paths"] = (
                        await self.messages.download_file(
                            request["root_id"],
                            request["lark_file_key"],
                            request["lark_file_name"],
                            Path(directory),
                        ),
                    )
                return await self.run_job(request, progress=progress)
        return await self.run_job(request, progress=progress)

    async def load_notice_context(self, request, ticket_id, progress):
        if self.op is None:
            raise BridgeError("请先配置 OpenProject，再读取关联工单。")
        progress("读取关联工单", detail=f"OpenProject 工单 #{ticket_id}")
        ticket = await asyncio.to_thread(
            self.op.request, f"/api/v3/work_packages/{ticket_id}"
        )
        if ticket["id"] != int(ticket_id):
            raise BridgeError("OpenProject 返回的工单与 Mattermost 消息不符。")
        key = "reference" if request.get("conversation") else "summary"
        request[key] += "\n\n" + ticket_summary(ticket)

    def finish_task(self, task_id, request, result, *, blocked):
        if not blocked and request.get("needs_dialog_choice"):
            self.dialogs.prepare_dialog_choice(task_id, result)
            return
        if not blocked and request.get("mattermost_self_draft"):
            self.mattermost_replies.finish_self_message(task_id, result)
            return
        super().finish_task(task_id, request, result, blocked=blocked)

    def ticket_context(self, task_id, request):
        with closing(
            self.dialogs.recent_ticket_turns(task_id, request.get("quoted_turn"))
        ) as turns:
            for instruction, resolved_id, has_lookup in turns:
                if has_lookup:
                    return (resolved_id,) if resolved_id else ()
                references = ticket_references(instruction)
                if references:
                    return references
                bare_number = NUMBER_TOKEN.fullmatch(instruction.strip())
                if bare_number:
                    return (bare_number[1],)
        topic = TICKET_TOPIC.fullmatch(request["topic"])
        if topic:
            source = request["source"]
            if source == f"{OPENPROJECT}/work_packages/{topic[1]}" or (
                MATTERMOST and source.startswith(f"{MATTERMOST}/_redirect/pl/")
            ):
                return (topic[1],)
        return ()

    async def read_openproject(
        self, task_id, progress, current_ids, conversation_ids, action, argument
    ):
        if action == "assigned_open" and argument is None:
            return await self.openproject_reply(
                task_id,
                progress,
                assigned_open_ticket_report,
                kind="未关闭工单",
                detail="范围为分配给你的工单",
            )
        if action == "search_title" and argument and argument.strip():
            return await self.openproject_reply(
                task_id,
                progress,
                search_ticket_report,
                argument.strip(),
                kind="工单",
                detail="按标题关键词搜索",
            )
        if action == "ticket_progress":
            if argument not in (*current_ids, *conversation_ids):
                progress("需要确认工单编号")
                return "请提供要查看的 OpenProject 工单号。", True
            return await self.openproject_reply(
                task_id,
                progress,
                ticket_progress_report,
                argument,
                kind="工单进度",
                detail=f"工单 #{argument}",
            )
        raise BridgeError("OpenProject 查询操作或参数无法核对。")

    async def openproject_reply(self, task_id, progress, report, *args, kind, detail):
        progress(f"查询 OpenProject {kind}", detail=detail)
        ticket_id = args[0] if report is ticket_progress_report else None
        self.dialogs.remember_openproject_ticket(task_id, ticket_id)
        result = await asyncio.to_thread(report, self.op, *args)
        body = reply_body_payload("text", {"text": reply_text(result.text)})
        if len(lark.JSON.marshal(body).encode("utf-8")) > LARK_TEXT_LIMIT_BYTES:
            if ticket_id:
                raise BridgeError(
                    f"工单 #{ticket_id} 的最新评论超过 Lark 单条文本上限。"
                    f"{OPENPROJECT}/work_packages/{ticket_id}/activity"
                )
            raise BridgeError(
                f"OpenProject 查到 {result.count} 条{kind}，完整列表超过 Lark 单条文本上限。"
            )
        if result.ticket_id and result.ticket_id != ticket_id:
            self.dialogs.remember_openproject_ticket(task_id, result.ticket_id)
        progress(
            "OpenProject 查询完成",
            detail=detail if ticket_id else f"共 {result.count} 条{kind}",
        )
        return result.text, False

    def receive(self, data):
        details = action_data(data, self.approvals.owner_id)
        if not details or details[2]:
            return toast("这张卡无法在当前会话中审批。", "warning")
        post_id, action, _ = details
        if action in OP_WRITE_ACTIONS:
            outcome = self.openproject_writes.select(post_id, action == "批准工单更新")
            if not outcome:
                return toast("这张工单更新卡已经处理。", "warning")
            plan, state = outcome
            return P2CardActionTriggerResponse(
                {
                    "card": {
                        "type": "raw",
                        "data": openproject_write_card(plan, state=state),
                    }
                }
            )
        if action in TASK_ACTIONS:
            return self.receive_task_action(post_id, action, data.event)
        if action in DIALOG_ACTIONS:
            summary = self.dialogs.choose_dialog(post_id, DIALOG_ACTIONS[action])
            if summary is None:
                return toast("这张会话选择卡已处理，或尚未送达确认。", "warning")
            return P2CardActionTriggerResponse(
                {
                    "card": {
                        "type": "raw",
                        "data": dialog_choice_card(summary, selected=action),
                    }
                }
            )
        if action == START_ASSIGNMENT:
            task = self.dialogs.start_assignment(
                data.event.context.open_chat_id, post_id
            )
            if task is None:
                return toast("这张指派卡已处理或不可用。", "warning")
            return toast(f"任务 #{task} 已排队，结果会回复到这里。")
        if action == START_MATTERMOST_TASK:
            if self.mattermost_replies.start_task(post_id):
                return toast("已排队。处理完会把回复草稿发到这里。")
            return toast("这张卡没有可开始的任务。", "warning")
        if action == MANUAL_MATTERMOST_REPLY:
            if self.mattermost_replies.start_manual_reply(post_id):
                return toast("正在打开回复编辑卡。")
            return toast("这张提醒已有处理结果或正在处理。", "warning")
        if action == ACKNOWLEDGE_MATTERMOST:
            state = self.mattermost_replies.queue_receipt(post_id)
            if state is None:
                return toast("无法核对 Mattermost 原消息。", "warning")
            return toast(
                "已经标记收到。" if state == "sent" else "正在给原消息标记收到。"
            )
        if action in MATTERMOST_REPLY_ACTIONS:
            return self.receive_mattermost_reply(post_id, action, data.event.action)
        task = self.approvals.accept_reply(
            Reply(self.approvals.owner_id, self.approvals.inbox_id, post_id, action)
        )
        if task is None:
            return toast("这张卡已处理，或还在发送。可以刷新后核对。", "warning")
        print(f"收到「{action}」，审批{task}。", flush=True)
        return toast("已确认，等待处理。" if action == "确认" else "已取消。")

    def receive_mattermost_reply(self, post_id, action, callback):
        operation = MATTERMOST_REPLY_ACTIONS[action]
        edited = None
        if operation == "save":
            edited = (callback.form_value or {}).get("body")
            if not isinstance(edited, str) or not edited.removeprefix("🤖").strip():
                return toast("请填写正文。", "warning")
            if not mattermost_card_fits(mattermost_reply_card(edited, "", "draft")):
                return toast("正文超过飞书卡片上限，请缩短后再保存。", "warning")
        result = self.mattermost_replies.change_draft(
            post_id, callback.value.get("version"), operation, edited=edited
        )
        if result is None:
            return toast("这张草稿已更新或无法核对。", "warning")
        state, text, source, manual = result
        if state in ("queued", "sending"):
            return toast(
                "已确认，等待发回原帖。" if source else "已确认，等待发送私信。"
            )
        if state == "sent":
            return toast("这条回复已经发回原帖。" if source else "这条私信已经发送。")
        if state == "unconfirmed":
            location = "原帖" if source else "Mattermost 自聊"
            return toast(f"送达未确认，请打开{location}核对。", "warning")
        return P2CardActionTriggerResponse(
            {
                "card": {
                    "type": "raw",
                    "data": mattermost_reply_card(text, source, state, manual=manual),
                }
            }
        )

    def receive_task_action(self, post_id, action, event):
        if action in ("查看任务", "快速查工单"):
            if self.board.post is None or self.board.post.message != post_id:
                return toast("请从当前进度卡打开任务。", "warning")
            request_id = secrets.token_hex(16)
            if action == "快速查工单":
                self.dialogs.receive(
                    self.board.post.chat,
                    request_id,
                    "我的未关闭工单",
                    (),
                    quick_openproject="assigned",
                    reply_to=post_id,
                )
                return toast("已开始快速查询。")
            task = event.action.value.get("task_id")
            if (
                type(task) is not int
                or not 0 < task < 2**63
                or not self.tasks.request_detail(request_id, task)
            ):
                return toast("找不到这条任务。", "warning")
            return toast("正在打开任务详情。")
        task = self.tasks.card_task(post_id)
        details = self.tasks.view(task) if task is not None else None
        if details is None:
            return toast("找不到这张卡对应的任务。", "warning")
        if action == "取消排队" and not self.tasks.cancel_queued(task):
            return toast("任务已离开队列，请查看当前状态。", "warning")
        if action == "停止执行":
            if not self.tasks.interrupt(task):
                return toast("任务已结束，或尚未启动 Codex 会话。", "warning")
            return toast("已请求停止执行。")
        if action == "提交任务指令":
            text = (event.action.form_value or {}).get("instruction")
            chat = details["chat"] or event.context.open_chat_id
            if (
                not isinstance(text, str)
                or not text.strip()
                or not chat
                or not details["message"]
            ):
                return toast("请填写指令并核对原任务。", "warning")
            running = details["status"] == "running" and details["session_id"]
            key = sha256(
                f"{post_id}:{getattr(event, 'token', None) or text}".encode()
            ).hexdigest()
            self.dialogs.receive(
                chat,
                key,
                text,
                (details["message"],),
                reply_to=post_id,
                interrupt_task=task if running else None,
                continue_task=task,
            )
            return toast(
                "已请求停止当前执行，再接着处理补充指令。"
                if running
                else "已加入原会话，等待继续处理。"
            )
        card = task_detail_card(
            task, self.tasks.view(task), edit=action == "补充或继续"
        )
        return P2CardActionTriggerResponse({"card": {"type": "raw", "data": card}})

    def receive_message(self, data):
        sender = private_sender(data)
        if not sender or sender != self.approvals.owner_id:
            return
        event = data.event.message
        if not event.message_id or not event.chat_id:
            return
        references = [ref for ref in (event.parent_id, event.root_id) if ref]
        try:
            content = parse_message(event.message_type, event.content)
        except BridgeError as error:
            self.dialogs.receive(
                event.chat_id, event.message_id, "", references, input_error=str(error)
            )
            return
        if not content:
            return
        text = content.text.strip()
        if content.image_keys or content.file_key:
            with self.delivery_lock:
                self.dialogs.receive(
                    event.chat_id,
                    event.message_id,
                    text,
                    references,
                    image_keys=content.image_keys,
                    file_key=content.file_key,
                    file_name=content.file_name,
                )
            return
        if text == "进度":
            self.board.request(event.chat_id, event.message_id)
            return
        if detail := TASK_COMMAND.fullmatch(text):
            if not self.tasks.request_detail(event.message_id, int(detail[1])):
                if self.tasks.view(int(detail[1])) is None:
                    self.dialogs.receive(
                        event.chat_id,
                        event.message_id,
                        text,
                        references,
                        input_error="找不到这条任务。",
                    )
            return
        quick_ticket = QUICK_TICKET_COMMAND.fullmatch(text)
        if text == "我的工单" or quick_ticket:
            self.dialogs.receive(
                event.chat_id,
                event.message_id,
                text,
                (),
                quick_openproject=quick_ticket[1] if quick_ticket else "assigned",
            )
            return
        if write := parse_change(text):
            self.dialogs.receive(
                event.chat_id,
                event.message_id,
                text,
                references,
                openproject_write=write,
            )
            return
        self_message = MATTERMOST_SELF_COMMAND.fullmatch(text)
        if self_message:
            body = self_message["body"].strip()
            if body.removeprefix("🤖").strip():
                self.mattermost_replies.enqueue_self_message(event.message_id, body)
            else:
                self.mattermost_replies.enqueue_self_message(
                    event.message_id, "请在冒号后填写私信正文。", blocked=True
                )
            return
        command = RECIPIENT_COMMAND.fullmatch(text)
        if not command:
            if re.match(r"确认\s+审批[0-9]+(?:\s|$)", text):
                return
            if references:
                # A delivered message can be quoted before its send call returns.
                with self.delivery_lock:
                    self.dialogs.receive(
                        event.chat_id, event.message_id, text, references
                    )
            else:
                self.dialogs.receive(event.chat_id, event.message_id, text, references)
            return
        number, recipient = command.groups()
        task_id = int(number)
        post_id = (
            self.approvals.awaiting_post_for_task(task_id)
            if task_id <= 2**63 - 1
            else None
        )
        if not post_id:
            print(f"审批{number}不在待确认列表。", flush=True)
            return
        reply = Reply(sender, self.approvals.inbox_id, post_id, f"确认 {recipient}")
        task = self.approvals.accept_reply(reply, recipient=recipient)
        if task is not None:
            print(f"收到「确认」，审批{task} 将把结论发给指定收件人。", flush=True)

    def deliver(self):
        while pending_detail := self.tasks.claim_detail():
            request_id, task = pending_detail
            card_id = None
            try:
                card_id = self.messages.send(
                    "interactive", task_detail_card(task, self.tasks.view(task))
                )
            except BridgeError as error:
                print(
                    f"飞书任务详情 #{task} 送达未确认。{error}",
                    file=sys.stderr,
                    flush=True,
                )
            self.tasks.finish_detail(request_id, card_id)
        for task in self.approvals.tasks_in("dialog_choice_ready"):
            choice = self.dialogs.start_dialog_choice(task)
            if not choice:
                continue
            target, summary, reason = choice
            with self.delivery_lock:
                try:
                    card_id = self.messages.reply_card(
                        target, dialog_choice_card(summary, reason=reason)
                    )
                except BridgeError as error:
                    self.dialogs.mark_reply_unconfirmed(task, str(error))
                    print(
                        f"任务 #{task} 的会话选择卡送达未确认。{error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                self.dialogs.dialog_choice_posted(task, card_id)
        for task in self.approvals.tasks_in("queued"):
            request = self.approvals.start_approval(task)
            if not request:
                continue
            with self.delivery_lock:
                post_id = self.messages.send("interactive", ticket_card(task, request))
                self.approvals.approval_posted(task, post_id, notice=True)
        for task in self.approvals.tasks_in("ready"):
            delivery = self.approvals.start_result(task)
            if not delivery:
                continue
            _, _, recipient, result, topic = delivery
            if plan := self.openproject_writes.plan(task):
                target = self.dialogs.reply_target(task)
                with self.delivery_lock:
                    try:
                        card_id = self.messages.reply_card(
                            target, openproject_write_card(plan)
                        )
                    except BridgeError as error:
                        self.dialogs.mark_reply_unconfirmed(task, str(error))
                    else:
                        self.openproject_writes.posted(task, card_id)
                continue
            draft = self.mattermost_replies.draft(task)
            if draft:
                self.deliver_mattermost_draft(task, result, *draft)
                continue
            with self.delivery_lock:
                target = self.dialogs.reply_target(task)
                if target:
                    # Preserve code and comparisons in text while neutralizing Lark mentions.
                    try:
                        try:
                            if len(result) > 3500:
                                post_id = self.messages.reply_file(
                                    target, f"任务-{task}.md", result.encode("utf-8")
                                )
                            else:
                                post_id = self.messages.reply(
                                    target, reply_text(result)
                                )
                        except FileUploadMissing as error:
                            post_id = self.messages.reply(
                                target, f"任务 #{task} 的完整结果已保存。{error}"
                            )
                    except BridgeError as error:
                        if not self.dialogs.mark_reply_unconfirmed(task, str(error)):
                            raise
                        print(
                            f"Lark 私聊任务 #{task} 回复送达未确认。{error}",
                            file=sys.stderr,
                            flush=True,
                        )
                        continue
                else:
                    header = f"审批{task}"
                    if topic and topic.startswith("ticket:"):
                        header += f" · 工单 #{topic.removeprefix('ticket:')}"
                    result = result.replace("<", "＜").replace(">", "＞")
                    post_id = self.messages.send(
                        "text", {"text": f"{header}\n\n{result}"}, recipient=recipient
                    )
                self.approvals.result_posted(task, post_id)
        self.deliver_mattermost_replies()
        self.deliver_mattermost_receipts()
        self.refresh_mattermost_notices()
        while pending_write := self.openproject_writes.claim():
            task, card, plan = pending_write
            state = self.openproject_writes.publish(self.op, task, plan)
            try:
                self.messages.update_card(
                    card, openproject_write_card(plan, state=state)
                )
            except BridgeError as error:
                print(f"任务 #{task} 的工单更新卡未刷新。{error}", file=sys.stderr)

    def deliver_mattermost_draft(self, task, result, source, blocked, manual):
        state = "blocked" if blocked else ("rewrite" if manual else "draft")
        card = mattermost_reply_card(result, source, state, manual=manual)
        if not mattermost_card_fits(card):
            state = "blocked"
            card = mattermost_reply_card(
                f"任务 #{task} 的结果超过飞书卡片大小上限。请缩小范围后重新处理。",
                source,
                state,
            )
        with self.delivery_lock:
            try:
                card_id = self.messages.send("interactive", card)
            except BridgeError as error:
                self.dialogs.mark_reply_unconfirmed(task, str(error))
                print(
                    f"任务 #{task} 的飞书草稿送达未确认。{error}",
                    file=sys.stderr,
                    flush=True,
                )
                return
            if state in ("draft", "rewrite"):
                self.mattermost_replies.draft_delivered(task, card_id, state)
            else:
                self.approvals.result_posted(task, card_id)

    def deliver_mattermost_replies(self):
        while delivery := self.mattermost_replies.claim_reply():
            task, request, result, card_id = delivery
            manual = request.get("mattermost_manual_reply", False)
            post_id = sent_url = detail = None
            try:
                if request["topic"] == "mattermost-self":
                    api, account, channel_id = verified_self_chat()
                    root_id = None
                else:
                    api, account = verified_thread(request)
                    channel_id, root_id = request["channel_id"], request["root_id"]
            except (BridgeError, OSError, SubprocessError, ValueError) as error:
                state = "failed"
                detail = (
                    str(error)
                    if isinstance(error, BridgeError)
                    else type(error).__name__
                )
            else:
                try:
                    post_id = post(
                        api,
                        channel_id,
                        result if manual else reply_body(result),
                        root_id,
                        ai_author_id=None if manual else account["id"],
                    )
                except (BridgeError, OSError, ValueError):
                    state = "unconfirmed"
                    location = "原帖" if root_id else "Mattermost 自聊"
                    detail = f"请打开{location}核对送达情况。"
                else:
                    state = "sent"
                    sent_url = f"{MATTERMOST}/_redirect/pl/{post_id}"
            self.mattermost_replies.finish_reply(task, state, post_id)
            card = mattermost_reply_card(
                result,
                request["source"],
                state,
                sent_url=sent_url,
                detail=detail,
                manual=manual,
            )
            try:
                self.messages.update_card(card_id, card)
            except BridgeError as error:
                print(
                    f"任务 #{task} 的飞书草稿状态更新失败。{error}",
                    file=sys.stderr,
                    flush=True,
                )

    def deliver_mattermost_receipts(self):
        while pending := self.mattermost_replies.claim_receipt():
            task, request = pending
            state = "sent"
            try:
                acknowledge(request)
            except (BridgeError, OSError, SubprocessError, ValueError) as error:
                state = "unconfirmed"
                print(
                    f"Mattermost 收到标记 #{task} 未确认：{type(error).__name__}",
                    file=sys.stderr,
                )
            self.mattermost_replies.finish_receipt(task, state)

    def refresh_mattermost_notices(self):
        for (
            task,
            revision,
            card_id,
            payload,
            status,
            blocked,
            reply,
            receipt,
        ) in self.mattermost_replies.notices_to_refresh():
            if self.notice_retry_after.get(task, 0) > monotonic():
                continue
            status = ("reply_sent" if reply == "sent" else reply) or (
                "blocked" if blocked else status
            )
            try:
                self.messages.update_card(
                    card_id,
                    ticket_card(
                        task,
                        json.loads(payload),
                        mattermost_status=status,
                        receipt=receipt,
                    ),
                )
            except ProgressCardUnavailable as error:
                print(
                    f"任务 #{task} 的 Mattermost 提醒卡更新失败。{error}",
                    file=sys.stderr,
                )
            except BridgeError as error:
                self.notice_retry_after[task] = monotonic() + 60
                print(
                    f"任务 #{task} 的 Mattermost 提醒卡将重试更新。{error}",
                    file=sys.stderr,
                )
                continue
            self.notice_retry_after.pop(task, None)
            self.mattermost_replies.notice_refreshed(task, revision)


async def run(pilot, exited):
    def mattermost_health(key, message):
        pilot.messages.send("text", {"text": message}, uuid=f"mattermost-{key}")

    async def poll():
        first_success = True
        while True:
            try:
                await asyncio.to_thread(pilot.poll_openproject)
            except BridgeError as error:
                print(
                    f"OpenProject 本轮检查失败，60 秒后再查（{error}）。",
                    file=sys.stderr,
                )
            else:
                if first_success:
                    print("OpenProject 首轮检查已完成。", flush=True)
                    first_success = False
            await asyncio.sleep(60)

    async def execute(quick=False):
        while True:
            await pilot.execute(quick=quick)
            await asyncio.sleep(0.5)

    async def refresh_board():
        while True:
            await asyncio.to_thread(pilot.board.refresh)
            await asyncio.sleep(REFRESH_SECONDS)

    worker = asyncio.create_task(execute())
    quick_worker = asyncio.create_task(execute(quick=True))
    board_task = asyncio.create_task(refresh_board())
    poll_task = asyncio.create_task(poll()) if pilot.op is not None else None
    mm_task = asyncio.create_task(
        watch_mattermost(
            pilot.cursor_path.with_name("mattermost-session.json"),
            pilot.approvals,
            account_connected=pilot.mattermost_replies.upgrade_notices,
            health_notice=mattermost_health,
        )
    )
    try:
        while not exited.is_set():
            if poll_task is not None and poll_task.done():
                await poll_task
            if worker.done():
                await worker
            if quick_worker.done():
                await quick_worker
            if board_task.done():
                await board_task
            if mm_task is not None and mm_task.done():
                error = mm_task.exception()
                detail = f"（{type(error).__name__}）" if error else ""
                print(f"Mattermost 监听已停止{detail}。", file=sys.stderr, flush=True)
                mm_task = None
            await asyncio.to_thread(pilot.deliver)
            await asyncio.sleep(1)
        raise BridgeError("Lark 长连接已停止。")
    finally:
        tasks = [
            task
            for task in (poll_task, worker, quick_worker, mm_task, board_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def import_checkpoint(state_dir):
    # The caller holds the shared run lock. Keep the OP position from the last MM run.
    if (state_dir / "approvals.sqlite3").exists():
        return
    previous = MATTERMOST_STATE / "approvals.sqlite3"
    if previous.exists():
        with closing(
            sqlite3.connect(f"{previous.as_uri()}?mode=ro", uri=True)
        ) as database:
            pending = database.execute(
                "SELECT id FROM task WHERE status NOT IN ('sent', 'cancelled') ORDER BY id"
            ).fetchall()
        if pending:
            labels = "、".join(f"审批{row[0]}" for row in pending)
            raise BridgeError(f"Mattermost 仍有待处理的任务（{labels}）。")
    for filename in ("assigned-tickets.json", "op-cursor.json"):
        original = MATTERMOST_STATE / filename
        target = state_dir / filename
        if original.exists() and not target.exists():
            write_state(target, json.loads(original.read_text()))


def migrate_mattermost(state_dir, owner, inbox):
    # Both services use the same run lock. Publish the database only after the
    # complete snapshot and both OpenProject checkpoints are ready.
    target = state_dir / "approvals.sqlite3"
    if target.exists():
        raise BridgeError("Lark 审批库已存在。")
    previous = MATTERMOST_STATE / target.name
    checkpoints = {
        filename: json.loads((MATTERMOST_STATE / filename).read_text())
        for filename in ("op-cursor.json", "assigned-tickets.json")
    }
    with tempfile.TemporaryDirectory(dir=state_dir) as directory:
        snapshot = Path(directory) / target.name
        with (
            closing(
                sqlite3.connect(f"{previous.as_uri()}?mode=ro", uri=True)
            ) as source,
            closing(sqlite3.connect(snapshot)) as database,
        ):
            source.backup(database)
            with database:
                pending = database.execute(
                    """
                    SELECT id, topic, request, status FROM task
                    WHERE status NOT IN ('sent', 'cancelled') ORDER BY id
                    """
                ).fetchall()
                migrated = []
                for task, topic, payload, status in pending:
                    if status not in {"queued", "awaiting"}:
                        raise BridgeError(f"审批{task} 正处于 {status}，需要先核对。")
                    if topic == "diagnostic":
                        database.execute(
                            "UPDATE task SET status = 'cancelled' WHERE id = ?", (task,)
                        )
                        continue
                    request = json.loads(payload)
                    ticket = re.fullmatch(r"ticket:([1-9][0-9]*)", topic)
                    if (
                        not ticket
                        or request["source"]
                        != f"{OPENPROJECT}/work_packages/{ticket[1]}"
                        or request["channel_id"]
                        or request["root_id"]
                        or request.get("recipient")
                    ):
                        raise BridgeError(
                            f"审批{task} 关联 Mattermost 消息，需要先核对。"
                        )
                    database.execute(
                        "UPDATE task SET status = 'queued', approval_post_id = NULL WHERE id = ?",
                        (task,),
                    )
                    migrated.append((task, ticket[1]))
                if (
                    database.execute(
                        "UPDATE owner SET user_id = ?, inbox_id = ? WHERE singleton = 1",
                        (owner, inbox),
                    ).rowcount
                    != 1
                ):
                    raise BridgeError("无法核对原审批库的绑定信息。")
        for filename, checkpoint in checkpoints.items():
            write_state(state_dir / filename, checkpoint)
        os.chmod(snapshot, 0o600)
        os.replace(snapshot, target)
    return migrated


def configure_parser(parser):
    parser.add_argument(
        "mode",
        choices=(
            "pair",
            "check",
            "migrate",
            "bind-mm",
            "bind-mm-token",
            "pin-progress",
            "run",
        ),
    )


def start(args, *, run_job: RunJob):
    STATE_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    require_private(STATE_DIR)
    config_path = STATE_DIR / "app.json"
    if args.mode in ("bind-mm", "bind-mm-token"):
        read_config(config_path)
        with (STATE_DIR / "mattermost-bind.lock").open("a+b") as bind_lock:
            acquire_lock(bind_lock)
            enable_mattermost(
                STATE_DIR / "mattermost-session.json",
                access_token=args.mode == "bind-mm-token",
            )
        return
    if args.mode == "pin-progress":
        read_config(config_path)
        (STATE_DIR / PIN_MARKER).touch(mode=0o600, exist_ok=True)
        print("已启用 Lark 看板置顶，后台服务将在下次启动时发布。")
        return
    with (STATE_DIR / "lock").open("a+b") as lark_lock:
        acquire_lock(lark_lock)
        if args.mode == "pair":
            pair(config_path)
            return
        config = read_config(config_path)
        messages = LarkMessages(config)
        if args.mode == "check":
            check(config, messages)
            return
        with (MATTERMOST_STATE / "lock").open("a+b") as run_lock:
            try:
                acquire_lock(run_lock)
            except BlockingIOError:
                raise BridgeError(
                    "Mattermost 审批服务仍在运行，请先停掉它再切换。"
                ) from None
            op = None
            if (
                args.mode == "migrate"
                or OPENPROJECT
                or OPENPROJECT_USER_ID is not None
                or SETTINGS.openproject_api_key
            ):
                op = VerifiedOpenProject(openproject_client())
                if args.mode == "migrate":
                    op.verify()
            inbox = f"{INBOX}:{config['app_id']}"
            if args.mode == "migrate":
                for task, ticket in migrate_mattermost(
                    STATE_DIR, messages.owner, inbox
                ):
                    print(
                        f"已迁移审批{task}（工单 #{ticket}），等待 Lark 发卡。",
                        flush=True,
                    )
                return
            import_checkpoint(STATE_DIR)
            approvals = Approvals(
                STATE_DIR / "approvals.sqlite3", messages.owner, inbox
            )
            pilot = LarkChannel(
                op,
                messages,
                approvals,
                STATE_DIR / "op-cursor.json",
                run_job=run_job,
                pin_progress=(STATE_DIR / PIN_MARKER).is_file(),
            )
            pilot.mattermost_replies.recover_interrupted()
            pilot.dialogs.recover_dialog_choices()
            pilot.dialogs.recover_tasks()
            handler = (
                dispatcher()
                .register_p2_card_action_trigger(pilot.receive)
                .register_p2_im_message_receive_v1(pilot.receive_message)
                .build()
            )
            with (STATE_DIR / "worker.lock").open("a+b") as running:
                acquire_lock(running, blocking=True)
                with long_connection(config, handler) as exited:
                    print(
                        "Lark 对话服务已启动。"
                        + ("OpenProject 每 60 秒检查一次。" if op is not None else ""),
                        flush=True,
                    )
                    asyncio.run(run(pilot, exited))
