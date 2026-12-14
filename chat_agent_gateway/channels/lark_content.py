"""Read the text and attached image keys from Lark message events."""

import json
import re
from dataclasses import dataclass

from ..notify import BridgeError

IMAGE_KEY = re.compile(r"img_[a-zA-Z0-9_-]+")
FILE_KEY = re.compile(r"file_[a-zA-Z0-9_-]+")


@dataclass(frozen=True)
class MessageContent:
    text: str
    image_keys: tuple[str, ...] = ()
    file_key: str | None = None
    file_name: str | None = None


def image_key(node):
    key = node.get("image_key")
    if not isinstance(key, str) or not IMAGE_KEY.fullmatch(key):
        raise BridgeError("飞书消息中的图片标识无效，请重新发送截图。")
    return key


def rich_text(body):
    rows = body.get("content")
    if not isinstance(rows, list) or not all(isinstance(row, list) for row in rows):
        raise BridgeError("无法读取飞书图文消息，请重新发送。")
    title = body.get("title") or ""
    if not isinstance(title, str):
        raise BridgeError("飞书图文消息的标题格式不正确。")
    lines = [title] if title else []
    images = []
    for row in rows:
        parts = []
        for node in row:
            if not isinstance(node, dict):
                raise BridgeError("飞书图文消息中有无法读取的内容。")
            tag = node.get("tag")
            if tag == "img":
                images.append(image_key(node))
                continue
            if tag in ("text", "a", "code_block") and isinstance(node.get("text"), str):
                text = node["text"]
                if (
                    tag == "a"
                    and isinstance(node.get("href"), str)
                    and text != node["href"]
                ):
                    text = f"{text} ({node['href']})" if text else node["href"]
                if tag == "code_block":
                    text = f"\n```\n{text}\n```\n"
                styles = node.get("style")
                if isinstance(styles, list) and "lineThrough" in styles:
                    text = f"~~{text}~~"
                parts.append(text)
            elif tag == "at":
                name = node.get("user_name") or node.get("user_id") or ""
                if not isinstance(name, str):
                    raise BridgeError("飞书图文消息中的提及对象格式不正确。")
                parts.append(f"@{name.lstrip('@')}")
            elif tag == "hr":
                parts.append("---")
            elif tag == "emotion":
                parts.append(f"[{node.get('emoji_type', '表情')}]")
            else:
                raise BridgeError(
                    "这条飞书图文含有无法读取的内容。请单独发送文字和截图。"
                )
        lines.append("".join(parts))
    return MessageContent("\n".join(lines).strip(), tuple(images))


def parse_message(kind, raw):
    if kind not in ("text", "image", "post", "file"):
        raise BridgeError("这类飞书消息暂时无法直接读取。请发文字、截图或文件。")
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        body = None
    if not isinstance(body, dict):
        if kind == "text":
            return None
        raise BridgeError("无法读取飞书图片或图文消息，请重新发送。")
    if kind == "image":
        return MessageContent("", (image_key(body),))
    if kind == "file":
        key = body.get("file_key")
        name = body.get("file_name")
        if not isinstance(key, str) or not FILE_KEY.fullmatch(key):
            raise BridgeError("无法核对飞书文件标识。")
        if not isinstance(name, str) or not name.strip():
            raise BridgeError("无法核对飞书文件名。")
        return MessageContent("", file_key=key, file_name=name)
    if kind == "post":
        return rich_text(body)
    text = body.get("text")
    return MessageContent(text) if isinstance(text, str) and text.strip() else None
