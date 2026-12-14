"""Read personal Mattermost mentions and direct messages for Lark."""

import asyncio
import json
import re
import subprocess
import sys
from dataclasses import replace
from email.utils import parsedate_to_datetime
from getpass import GetPassWarning, getpass
from time import time
from urllib.parse import urlencode
from warnings import catch_warnings, simplefilter

from websockets.exceptions import WebSocketException

from ..credentials import read_secret, write_secret
from ..notify import (
    MATTERMOST,
    RECIPIENT_EMAIL,
    Api,
    ApiError,
    BridgeError,
    write_state,
)
from .mattermost import (
    mattermost_identity,
    mattermost_request,
    mattermost_socket,
    mm_id,
    sign_in_mattermost,
)
from .mattermost_intent import Intent, classify

KEYCHAIN_SERVICE = "chat-agent-gateway-lark-mattermost-session"
TOKEN = re.compile(r"[A-Za-z0-9._~-]+")
SYNC_INTERVAL = 180
POST_PAGE_SIZE = 100


def stored_token():
    token = read_secret(KEYCHAIN_SERVICE, RECIPIENT_EMAIL)
    if not TOKEN.fullmatch(token):
        raise BridgeError("Mattermost 会话凭据格式有误。")
    return token


def enable_mattermost(path, *, access_token=False):
    if access_token:
        try:
            with catch_warnings():
                simplefilter("error", GetPassWarning)
                token = getpass("Mattermost 个人访问令牌（隐藏输入）: ").strip()
        except GetPassWarning:
            raise BridgeError("当前终端无法安全隐藏令牌输入。") from None
        if not TOKEN.fullmatch(token):
            raise BridgeError("Mattermost 个人访问令牌格式不正确。")
        mm, expires = Api(MATTERMOST, f"Bearer {token}"), None
    else:
        mm, expires = sign_in_mattermost()
    person = mattermost_identity(mm)

    async def check_connection():
        async with mattermost_socket(mm):
            pass

    asyncio.run(check_connection())
    token = mm.authorization.removeprefix("Bearer ")
    write_secret(KEYCHAIN_SERVICE, RECIPIENT_EMAIL, token)
    if stored_token() != token:
        raise BridgeError("Mattermost 会话凭据写入后无法核验。")
    write_state(path, {"expires": expires.timestamp() if expires else None})
    deadline = expires.strftime("%Y-%m-%d %H:%M:%S %Z") if expires else "服务器未提供"
    print(
        f"Mattermost 已绑定为 @{person['username']}。会话到期时间 {deadline}。",
        flush=True,
    )


def generation(path):
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def enqueue_notification(event, person, approvals):
    if event.get("event") != "posted":
        return
    data = event["data"]
    record = json.loads(data["post"])
    direct_message = data.get("channel_type") == "D"
    if direct_message:
        sender = mm_id(record["user_id"])
        expected_channel = "__".join(sorted((person["id"], sender)))
        if data.get("channel_name") != expected_channel:
            return
    mentions = json.loads(data.get("mentions") or "[]")
    enqueue_post(
        record, person, approvals, direct_message=direct_message, mentions=mentions
    )


def enqueue_post(record, person, approvals, *, direct_message, mentions):
    request = mattermost_request(
        record,
        mentions,
        person["id"],
        person["username"],
        None,
        direct_message=direct_message,
    )
    if request:
        intent = classify(
            request.summary, recipient=person["username"], direct_message=direct_message
        )
        approvals.enqueue(replace(request, mattermost_task=intent is Intent.WORK))


def catch_up(mm, person, approvals, path):
    owner = mm_id(person["id"])
    channels, headers = mm.request_with_headers(f"/api/v4/users/{owner}/channels")
    try:
        # Include the whole server timestamp second in the next scan.
        through = int(parsedate_to_datetime(headers["Date"]).timestamp() * 1000) - 1
    except (KeyError, TypeError, ValueError, OverflowError):
        raise BridgeError("Mattermost 补收缺少可核对的服务器时间。") from None
    if not isinstance(channels, list):
        raise BridgeError("Mattermost 补收无法核对成员频道列表。")
    if path.exists():
        checkpoint = json.loads(path.read_text())
        since = checkpoint.get("through")
        if (
            checkpoint.get("owner") != owner
            or type(since) is not int
            or since > through
        ):
            raise BridgeError("Mattermost 补收检查点与当前账号或服务器时间不符。")
        for channel in channels:
            if not isinstance(channel, dict):
                raise BridgeError("Mattermost 补收返回了无效的频道。")
            resume_channel(mm, person, approvals, channel, since, through)
    else:
        # The first installation establishes a baseline without sending old history.
        print("Mattermost 已建立离线补收起点。", flush=True)
    write_state(path, {"owner": owner, "through": through})


def resume_channel(mm, person, approvals, channel, since, through):
    channel_id = mm_id(channel.get("id"))
    last_post_at = channel.get("last_post_at")
    if type(last_post_at) is not int:
        raise BridgeError("Mattermost 补收无法核对频道的最新消息时间。")
    if last_post_at <= since:
        return
    direct = channel.get("type") == "D"
    previous = None
    previous_time = None
    seen = set()
    posts = []
    while True:
        params = {"per_page": POST_PAGE_SIZE, "collapsed_threads": "false"}
        if previous:
            params["before"] = previous
        page = mm.request(f"/api/v4/channels/{channel_id}/posts?{urlencode(params)}")
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("order"), list)
            or not isinstance(page.get("posts"), dict)
        ):
            raise BridgeError("Mattermost 补收无法核对消息分页。")
        order = page["order"]
        if not order:
            break
        if any(post_id in seen for post_id in order) or len(set(order)) != len(order):
            raise BridgeError("Mattermost 补收的消息分页重复，检查点未推进。")
        seen.update(order)
        for post_id in order:
            post = page["posts"].get(mm_id(post_id))
            if (
                not isinstance(post, dict)
                or post.get("id") != post_id
                or post.get("channel_id") != channel_id
                or type(post.get("create_at")) is not int
            ):
                raise BridgeError("Mattermost 补收无法核对原消息。")
            created = post["create_at"]
            if previous_time is not None and created > previous_time:
                raise BridgeError("Mattermost 补收的消息顺序无法核对。")
            previous_time = created
            if since < created <= through and not post.get("delete_at"):
                posts.append(post)
        if all(page["posts"][post_id]["create_at"] <= since for post_id in order):
            break
        previous = order[-1]
    for post in reversed(posts):
        if direct and channel.get("name") != "__".join(
            sorted((person["id"], mm_id(post["user_id"])))
        ):
            continue
        enqueue_post(
            post, person, approvals, direct_message=direct, mentions=[person["id"]]
        )


async def watch_mattermost(
    path, approvals, *, account_connected=None, health_notice=None
):
    if not MATTERMOST or not RECIPIENT_EMAIL:
        return
    paused = None
    had_connection = False
    sync_path = path.with_name("mattermost-sync.json")
    sent_alerts = set()
    paused_alert = None

    async def alert(key, text):
        if health_notice is None or key in sent_alerts:
            return
        try:
            await asyncio.to_thread(health_notice, key, text)
        except BridgeError as error:
            print(
                f"Mattermost 状态提醒发送失败（{error}）。", file=sys.stderr, flush=True
            )
        else:
            sent_alerts.add(key)

    while True:
        stamp = generation(path)
        if stamp is None or stamp == paused:
            if stamp is not None and paused_alert is not None:
                await alert(*paused_alert)
            await asyncio.sleep(5)
            continue
        paused_alert = None
        try:
            expires = json.loads(path.read_text())["expires"]
            if expires is not None and time() >= expires:
                paused_alert = (
                    f"expired-{stamp}",
                    "Mattermost 会话已到期，转发和回帖已暂停。请重新绑定后恢复。",
                )
                raise BridgeError("Mattermost 会话已到期，请重新绑定。")
            token = await asyncio.to_thread(stored_token)
        except (
            BridgeError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as error:
            print(f"Mattermost 监听暂停（{error}）。", file=sys.stderr, flush=True)
            paused = stamp
            continue

        mm = Api(MATTERMOST, f"Bearer {token}")
        try:
            person = await asyncio.to_thread(mattermost_identity, mm)
            if account_connected is not None:
                await asyncio.to_thread(account_connected, person["username"])
            async with mattermost_socket(mm) as socket:
                next_sync = 0
                recovering = False
                had_connection = True
                print("Mattermost 私聊与 @ 提醒监听已连接。", flush=True)
                while generation(path) == stamp:
                    if expires is not None and time() >= expires:
                        raise ApiError(MATTERMOST, 401)
                    if expires is not None and expires - time() <= 3 * 86400:
                        await alert(
                            f"expiring-{stamp}",
                            "Mattermost 会话将在 3 天内到期，请提前重新绑定。",
                        )
                    if time() >= next_sync:
                        try:
                            await asyncio.to_thread(
                                catch_up, mm, person, approvals, sync_path
                            )
                        except (BridgeError, ValueError, OSError) as error:
                            print(
                                f"Mattermost 历史消息补收失败（{error}），检查点保持原位。",
                                file=sys.stderr,
                                flush=True,
                            )
                            recovering = True
                            await alert(
                                f"sync-{stamp}",
                                "Mattermost 离线消息补收遇到问题，当前消息仍在监听。网关会继续核对离线记录。",
                            )
                            next_sync = time() + 30
                        else:
                            if recovering:
                                await alert(
                                    f"synced-{int(time())}",
                                    "Mattermost 离线消息补收已恢复。",
                                )
                            recovering = False
                            next_sync = time() + SYNC_INTERVAL
                    try:
                        raw = await asyncio.wait_for(socket.recv(), timeout=10)
                    except TimeoutError:
                        continue
                    await asyncio.to_thread(
                        enqueue_notification, json.loads(raw), person, approvals
                    )
        except ApiError as error:
            if error.status in (401, 403):
                print(
                    "Mattermost 会话已失效，请重新绑定。", file=sys.stderr, flush=True
                )
                paused_alert = (
                    f"invalid-{stamp}",
                    "Mattermost 会话已失效，转发和回帖已暂停。请重新绑定。",
                )
                paused = stamp
                continue
            print(
                f"Mattermost 访问失败（HTTP {error.status}），15 秒后重新连接。",
                file=sys.stderr,
                flush=True,
            )
        except (
            BridgeError,
            OSError,
            TimeoutError,
            ValueError,
            KeyError,
            WebSocketException,
        ) as error:
            if had_connection:
                message = "Mattermost 连接已断开，重新连接后会补收私聊和 @ 消息"
                had_connection = False
            else:
                message = "Mattermost 连接失败"
            print(
                f"{message}（{type(error).__name__}），15 秒后重新连接。",
                file=sys.stderr,
                flush=True,
            )
        else:
            continue
        await asyncio.sleep(15)
