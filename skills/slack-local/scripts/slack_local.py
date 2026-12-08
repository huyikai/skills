#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""slack_local.py — 通过本机 Slack 桌面应用的登录会话读写 Slack。

用法见上一级目录的 SKILL.md，或运行 `python3 slack_local.py -h`。
"""

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime

sys.dont_write_bytecode = True  # 不在 skill 目录里留下 __pycache__

from slack_cache import (
    NameCache, find_channel_by_name, find_user_by_name, sweep_channels, sweep_users,
)
from slack_session import (
    SlackApiError, SlackLocalError, UsageError, load_workspace_tokens, open_session,
)

# 配置和缓存放在用户目录下，不放 skill 目录：skill 被整目录替换（重装、更新）或装了多份时都还在
STATE_DIR = os.path.expanduser("~/.config/slack-local")
CONFIG_PATH = os.path.join(STATE_DIR, "config.json")
CACHE_DIR = os.path.join(STATE_DIR, "cache")

PAGE_SIZE = 200
THREAD_CAP = 1000

CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{8,}$")
USER_ID_RE = re.compile(r"^U[A-Z0-9]{8,}$")
TS_RE = re.compile(r"^\d+(\.\d+)?$")
PERMALINK_RE = re.compile(
    r"https?://([a-z0-9-]+)\.slack\.com/archives/([A-Z][A-Z0-9]+)/p(\d+)(?:\?(\S+))?", re.IGNORECASE
)
CLIENT_LINK_RE = re.compile(
    r"https?://app\.slack\.com/client/([A-Z][A-Z0-9]+)/([A-Z][A-Z0-9]+)/"
    r"(?:p(\d+)|thread_ts-([\d.]+)|[A-Z][A-Z0-9]+-([\d.]+))"
)
LINK_CHANNEL_RE = re.compile(r"slack\.com/(?:archives|client)/[A-Z0-9]+/([A-Z][A-Z0-9]+)")
# 频道历史里没有阅读价值的系统事件
NOISE_SUBTYPES = {
    "channel_join", "channel_leave", "channel_name", "channel_topic", "channel_purpose",
    "channel_archive", "channel_unarchive", "group_join", "group_leave", "group_name",
    "group_topic", "group_purpose", "group_archive", "group_unarchive", "message_changed",
    "message_deleted", "message_replied", "pinned_item", "unpinned_item",
}
BROADCAST_ALIASES = {"here": "@here", "channel": "@channel", "everyone": "@everyone"}
ERROR_HINTS = {
    "channel_not_found": "频道不存在，或不属于当前工作区；其他工作区需要加 --workspace",
    "thread_not_found": "没有找到这个话题",
    "message_not_found": "没有找到这条消息，可能已被删除",
    "no_permission": "当前账号没有权限执行这个操作",
    "cant_delete_message": "当前账号不能删除这条消息",
    "cant_update_message": "当前账号不能编辑这条消息，只能编辑自己发的消息",
    "msg_too_long": "消息超过 Slack 的长度上限",
    "is_archived": "频道已归档，不能写入",
    "restricted_action": "当前账号受限，不能执行这个操作",
    "invalid_name": "表情名称无效",
}
NEED_MESSAGE = "需要指明是哪条消息：给出消息链接，或 --channel 加 --ts。"


def notice(text):
    """进度类信息走标准错误输出，不混进命令结果。"""
    print("提示: " + text, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# 参数解析：链接、时间、频道、用户
# ---------------------------------------------------------------------------

def parse_message_ref(value):
    """接受消息 ts 或 Slack 消息链接，返回 workspace / channel / ts / thread_ts / team_id。"""
    value = value.strip().rstrip("））》>;,")
    if TS_RE.match(value):
        return {"workspace": None, "channel": None, "ts": value, "thread_ts": None, "team_id": None}

    def to_message_ts(digits):
        if len(digits) < 7:
            raise UsageError("消息链接里的时间戳不完整: {!r}".format(value))
        return "{}.{}".format(digits[:-6], digits[-6:])

    match = PERMALINK_RE.search(value)
    if match:
        domain, channel, digits, query = match.groups()
        ts = to_message_ts(digits)
        thread_ts = None
        if query:
            candidate = urllib.parse.parse_qs(urllib.parse.unquote(query)).get("thread_ts", [None])[0]
            if candidate and candidate != ts:
                thread_ts = candidate
        return {
            "workspace": domain.lower(), "channel": channel, "ts": ts,
            "thread_ts": thread_ts, "team_id": None,
        }
    match = CLIENT_LINK_RE.search(value)
    if match:
        team_id, channel, digits, thread_ts, dotted = match.groups()
        return {
            "workspace": None, "channel": channel, "team_id": team_id,
            "ts": thread_ts or dotted or to_message_ts(digits), "thread_ts": None,
        }
    raise UsageError(
        "无法识别的消息链接或 ts: {!r}。请使用 Slack 里「复制链接」得到的消息链接，或消息的 ts。".format(value)
    )


def to_ts(value):
    """把 ts 或本地时间（2026-11-20、2026-11-20 10:30）转成 Slack 的 ts。"""
    value = value.strip()
    if TS_RE.match(value):
        return value
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
                    "%Y/%m/%d %H:%M", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            parsed = datetime.strptime(value, pattern)
        except ValueError:
            continue
        return "{:.6f}".format(parsed.timestamp())
    raise UsageError(
        "无法识别的时间: {!r}。可以用消息 ts（如 1795117832.993359），"
        "或 2026-11-20、2026-11-20 10:30 这样的本地时间。".format(value)
    )


def format_ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def human_size(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return "{:.0f} {}".format(size, unit)
            return "{:.1f} {}".format(size, unit)
        size /= 1024


def build_permalink(workspace, channel, ts, thread_ts=None):
    link = "https://{}.slack.com/archives/{}/p{}".format(workspace, channel, str(ts).replace(".", ""))
    if thread_ts:
        link += "?thread_ts={}".format(thread_ts)
    return link


def default_workspace():
    """config.json 里的默认工作区；没配置时，桌面应用里只登录了一个工作区就用它。"""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            value = json.load(handle).get("default_workspace")
            if value:
                return value
    except (OSError, ValueError, AttributeError):
        pass
    domains = []
    for token in load_workspace_tokens():
        domain = (token.get("domain") or "").lower()
        if domain and domain not in domains:
            domains.append(domain)
    if len(domains) == 1:
        return domains[0]
    how_to = "请加 --workspace <域名>，或在 {} 里设置 default_workspace。".format(CONFIG_PATH)
    if domains:
        raise UsageError("桌面应用里登录了多个工作区（{}），无法确定用哪一个。{}".format("、".join(domains), how_to))
    raise UsageError("无法确定工作区。{}".format(how_to))


def resolve_workspace(args):
    """链接里带域名就用链接的；否则依次用 --workspace、环境变量、config.json，都没给时见 default_workspace。"""
    explicit = args.workspace or os.environ.get("SLACK_LOCAL_WORKSPACE")
    if explicit:
        return explicit.strip().lower()
    team_id = None
    for name in ("link", "thread_ts", "ts", "channel"):
        value = getattr(args, name, None)
        if not value or TS_RE.match(value.strip()):
            continue
        try:
            ref = parse_message_ref(value)
        except SlackLocalError:
            continue
        if ref.get("workspace"):
            return ref["workspace"]
        team_id = team_id or ref.get("team_id")
    if team_id:
        # app.slack.com 的链接不带域名，按工作区 ID 反查桌面应用里记录的域名
        for token in load_workspace_tokens():
            if token.get("id") == team_id and token.get("domain"):
                return token["domain"].lower()
    return default_workspace()


# ---------------------------------------------------------------------------
# 频道与消息定位
# ---------------------------------------------------------------------------

def own_user_id(client, cache):
    if not cache.me:
        cache.remember_me(client.call("auth.test").get("user_id"))
    return cache.me


def resolve_channel(client, cache, target):
    """把频道 ID、#频道名、@用户、用户 ID、me、消息链接 解析成频道 ID。"""
    target = (target or "").strip()
    if CHANNEL_ID_RE.match(target):
        return target
    match = LINK_CHANNEL_RE.search(target)
    if match:
        return match.group(1)
    if target.lower() in ("me", "self"):
        user_id = own_user_id(client, cache)
    elif target.startswith("#"):
        return find_channel_by_name(client, cache, target[1:], notice)
    elif target.startswith("@"):
        user_id = target[1:]
        if not USER_ID_RE.match(user_id):
            user_id = find_user_by_name(client, cache, user_id, notice)
    elif USER_ID_RE.match(target):
        user_id = target
    else:
        raise UsageError(
            "无法识别的频道: {!r}。可用频道 ID（C 开头）、#频道名、@用户名、me 或消息链接。".format(target)
        )
    cached = cache.find_dm(user_id)
    if cached:
        return cached
    response = client.call("conversations.open", {"users": user_id})
    channel = response.get("channel") or {}
    if not channel.get("id"):
        raise SlackApiError("conversations.open", "no_channel", "无法打开与该用户的私聊")
    cache.remember_dm(channel["id"], user_id)
    return channel["id"]


def locate_message(client, cache, args):
    """从链接 / --channel / --ts / --thread-ts 解析出（频道 ID、消息 ts、话题 ts）。"""
    channel = getattr(args, "channel", None)
    thread_ts = None
    thread_arg = getattr(args, "thread_ts", None)
    if thread_arg:
        ref = parse_message_ref(thread_arg)
        thread_ts = ref["thread_ts"] or ref["ts"]
        channel = channel or ref["channel"]
    ts = None
    ts_arg = getattr(args, "ts", None) or getattr(args, "link", None)
    if ts_arg:
        ref = parse_message_ref(ts_arg)
        ts = ref["ts"]
        channel = channel or ref["channel"]
        thread_ts = thread_ts or ref["thread_ts"]
    if not channel:
        raise UsageError("缺少目标：请给出 --channel（频道 ID、#频道名、@用户名或 me），或直接给消息链接。")
    return resolve_channel(client, cache, channel), ts, thread_ts


def read_text(value):
    if value == "-":
        return sys.stdin.read()
    return value


def fetch_thread(client, channel_id, thread_ts):
    """取回话题主消息和全部回复；主消息在最前，回复按时间正序。"""
    messages, seen_cursors, cursor = [], set(), ""
    while True:
        params = {"channel": channel_id, "ts": thread_ts, "limit": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        response = client.call("conversations.replies", params)
        page = response.get("messages") or []
        messages.extend(page)
        cursor = ((response.get("response_metadata") or {}).get("next_cursor") or "").strip()
        # 游标为空、重复或空页时再翻也不会有新内容
        if (not response.get("has_more") or not page or not cursor or cursor in seen_cursors
                or len(messages) >= THREAD_CAP):
            return messages
        seen_cursors.add(cursor)


def fetch_history(client, channel_id, limit, oldest=None, latest=None, include_system=False):
    """按时间从新到旧翻页，返回（按时间正序的可见消息，是否还有更早的消息）。"""
    visible, fetched, has_more = [], 0, False
    cursor, seen_cursors = "", set()
    max_fetch = max(PAGE_SIZE, limit * 3)
    while len(visible) < limit and fetched < max_fetch:
        params = {"channel": channel_id, "limit": min(PAGE_SIZE, max_fetch - fetched)}
        if oldest:
            params["oldest"] = oldest
        if latest:
            params["latest"] = latest
        if cursor:
            params["cursor"] = cursor
        response = client.call("conversations.history", params)
        messages = response.get("messages") or []
        fetched += len(messages)
        for message in messages:
            if include_system or message.get("subtype") not in NOISE_SUBTYPES:
                visible.append(message)
        has_more = bool(response.get("has_more"))
        cursor = ((response.get("response_metadata") or {}).get("next_cursor") or "").strip()
        if not has_more or not messages or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    return list(reversed(visible[:limit])), has_more


# ---------------------------------------------------------------------------
# 渲染：把 Slack 的原始消息变成适合直接阅读的文本
# ---------------------------------------------------------------------------

class Renderer(object):
    def __init__(self, client, cache):
        self.client = client
        self.cache = cache
        self._mentions = []

    def user_name(self, user_id):
        if not user_id:
            return "未知用户"
        if user_id in self.cache.users:
            return self.cache.users[user_id]
        user = {}
        try:
            user = self.client.call("users.info", {"user": user_id}).get("user") or {}
        except SlackApiError:
            pass
        profile = user.get("profile") or {}
        name = (
            profile.get("real_name") or user.get("real_name") or profile.get("display_name")
            or user.get("name") or user_id
        )
        if user.get("id"):
            self.cache.remember_user(user_id, name, user.get("name"))
        return name

    def channel_label(self, channel_id):
        if channel_id in self.cache.channels:
            return "#" + self.cache.channels[channel_id]
        if channel_id in self.cache.dms:
            return "与 {} 的私聊".format(self.user_name(self.cache.dms[channel_id]))
        info = {}
        try:
            info = self.client.call("conversations.info", {"channel": channel_id}).get("channel") or {}
        except SlackApiError:
            pass
        if info.get("is_im") and info.get("user"):
            self.cache.remember_dm(channel_id, info["user"])
            return "与 {} 的私聊".format(self.user_name(info["user"]))
        if info.get("is_im") or info.get("is_mpim"):
            return "群聊 " + channel_id
        if info.get("name"):
            self.cache.remember_channel(channel_id, info["name"], bool(info.get("is_archived")))
            return "#" + info["name"]
        return channel_id

    def header(self, channel_id, workspace):
        return "{} ({}) · {}".format(self.channel_label(channel_id), channel_id, workspace)

    def convert_text(self, text):
        def replace(match):
            inner = match.group(1)
            label = None
            if "|" in inner:
                inner, label = inner.split("|", 1)
            if inner.startswith("@") and USER_ID_RE.match(inner[1:]):
                user_id = inner[1:]
                name = self.user_name(user_id)
                if all(uid != user_id for uid, _ in self._mentions):
                    self._mentions.append((user_id, name))
                return "@" + (label or name)
            if inner.startswith("#"):
                if label:
                    return "#" + label
                return "#" + self.channel_label(inner[1:]).lstrip("#")
            if inner.startswith("!"):
                if label:
                    return label
                return BROADCAST_ALIASES.get(inner[1:].split("^")[0], match.group(0))
            if inner.startswith(("mailto:", "tel:")):
                return label or inner
            if inner.startswith(("http://", "https://")):
                if not label or label == inner:
                    return inner
                return "{} ({})".format(label, inner)
            return match.group(0)

        return html.unescape(re.sub(r"<([^<>]+)>", replace, text or ""))

    def mention_legend(self):
        if not self._mentions:
            return ""
        return "提及的用户: " + "、".join("{} ({})".format(name, uid) for uid, name in self._mentions)

    def render_message(self, message, marker=""):
        user_id = message.get("user")
        if user_id:
            author = "{} ({})".format(self.user_name(user_id), user_id)
        else:
            bot = message.get("bot_profile") or {}
            author = "🤖 " + (message.get("username") or bot.get("name") or "bot")
        head = "{}{} · {} (ts={})".format(marker, author, format_ts(message.get("ts")), message.get("ts", ""))
        flags = []
        if message.get("edited"):
            flags.append("已编辑")
        if message.get("subtype") == "thread_broadcast":
            flags.append("从话题同时发到了频道")
        if flags:
            head += " · " + " · ".join(flags)

        lines = [head]
        rich_blocks = [block for block in message.get("blocks") or [] if block.get("type") == "rich_text"]
        if rich_blocks:
            # 新版编辑器写的消息：text 只是有损的降级副本（链接会丢），以 rich_text 块为准
            text = "\n".join(self._block_text(rich_blocks))
        else:
            text = message.get("text") or ""
            if not text and message.get("blocks"):
                text = "\n".join(self._block_text(message.get("blocks")))
        text = self.convert_text(text)
        if text:
            lines.append(text)
        for attachment in message.get("attachments") or []:
            lines.extend(self._attachment_lines(attachment))
        for file in message.get("files") or []:
            if file.get("mode") == "tombstone":
                lines.append("[文件已删除]")
                continue
            name = file.get("title") or file.get("name") or file.get("id") or "文件"
            size = " · " + human_size(file.get("size")) if file.get("size") else ""
            lines.append("[文件] {}{}".format(name, size))
        reactions = message.get("reactions") or []
        if reactions:
            lines.append("回应: " + "  ".join(
                ":{}:×{}".format(item.get("name"), item.get("count", 1)) for item in reactions
            ))
        if message.get("reply_count"):
            tail = "，最后回复于 {}".format(format_ts(message.get("latest_reply"))) if message.get("latest_reply") else ""
            lines.append("↳ 共 {} 条话题回复{}".format(message.get("reply_count"), tail))
        return "\n".join(lines)

    def _attachment_lines(self, attachment):
        lines = []
        title, link = attachment.get("title"), attachment.get("title_link")
        if title:
            lines.append(self.convert_text("▸ {}{}".format(title, " · " + link if link else "")))
        if attachment.get("text"):
            lines.append(self.convert_text(attachment["text"]))
        for field in attachment.get("fields") or []:
            value = "{}：{}".format(field.get("title"), field.get("value")) if field.get("title") else "{}".format(field.get("value") or "")
            lines.append("  " + self.convert_text(value))
        lines.extend(self.convert_text(line) for line in self._block_text(attachment.get("blocks")))
        if not lines and attachment.get("fallback"):
            lines.append("▸ " + self.convert_text(attachment["fallback"]))
        return lines

    def _block_text(self, blocks):
        """从 Block Kit 里抽出可读的文本（原样返回，由调用方统一转换）。"""
        lines = []
        for block in blocks or []:
            kind = block.get("type")
            if kind == "section":
                if block.get("text"):
                    lines.append((block["text"] or {}).get("text", ""))
                for field in block.get("fields") or []:
                    lines.append((field or {}).get("text", ""))
            elif kind == "header":
                lines.append("【{}】".format((block.get("text") or {}).get("text", "")))
            elif kind == "context":
                lines.append("  ".join(
                    (element.get("text") or "") for element in block.get("elements") or []
                    if element.get("type") in ("mrkdwn", "plain_text")
                ))
            elif kind == "divider":
                lines.append("―――")
            elif kind == "image":
                lines.append("[图片] {} {}".format(block.get("alt_text", ""), block.get("image_url", "")).strip())
            elif kind == "file":
                lines.append("[文件] {}".format((block.get("file") or {}).get("name") or block.get("external_id") or ""))
            elif kind == "actions":
                buttons = [
                    (element.get("text") or {}).get("text", "")
                    for element in block.get("elements") or [] if element.get("text")
                ]
                if buttons:
                    lines.append("按钮: " + " | ".join(buttons))
            elif kind == "input":
                lines.append((block.get("label") or {}).get("text", ""))
            elif kind == "rich_text":
                rich = self._rich_text(block)
                if rich:
                    lines.append(rich)
            else:
                lines.extend(self._collect_text(block))
        return [line for line in lines if line]

    def _rich_text(self, block):
        # 各元素自带换行，直接拼接；空行之后的编号列表重新从 1 开始
        counters, parts = {}, []
        for element in block.get("elements") or []:
            if element.get("type") == "rich_text_list":
                parts.append(self._rich_list(element, counters))
            else:
                part = self._rich_element(element)
                if part.endswith("\n\n"):
                    counters = {}
                parts.append(part)
        return "".join(parts)

    def _rich_list(self, element, counters):
        indent = element.get("indent", 0)
        ordered = element.get("style") == "ordered"
        rows = []
        for item in element.get("elements") or []:
            if isinstance(item, dict):
                content = self._rich_element(item)
            else:
                content = "".join(self._rich_element(child) for child in item or [])
            if ordered:
                counters[indent] = counters.get(indent, 0) + 1
                marker = "{}. ".format(counters[indent])
            else:
                marker = "• "
            rows.append("    " * indent + marker + content)
        return "\n".join(rows)

    def _styled(self, element, text):
        style = element.get("style") or {}
        if style.get("code"):
            text = "`{}`".format(text)
        if style.get("bold"):
            text = "**{}**".format(text)
        if style.get("italic"):
            text = "_{}_".format(text)
        if style.get("strike"):
            text = "~~{}~~".format(text)
        return text

    def _rich_element(self, element):
        kind = element.get("type")
        if kind in ("text", "mrkdwn", "plain_text"):
            return self._styled(element, element.get("text", ""))
        if kind == "link":
            text, url = element.get("text"), element.get("url") or ""
            body = "{} ({})".format(text, url) if text and text != url else url
            return self._styled(element, body)
        if kind == "emoji":
            return ":{}:".format(element.get("name", ""))
        if kind == "user":
            return "<@{}>".format(element.get("user_id", ""))
        if kind == "channel":
            return "<#{}>".format(element.get("channel_id", ""))
        if kind == "broadcast":
            return "@{}".format(element.get("range", ""))
        if kind == "color":
            return element.get("value", "")
        if kind == "date":
            if element.get("timestamp"):
                return format_ts(element["timestamp"])
            return element.get("fallback") or ""
        if kind in ("rich_text_section", "rich_text_quote", "rich_text_preformatted"):
            return "".join(self._rich_element(child) for child in element.get("elements") or [])
        if kind == "rich_text_list":
            return "\n" + self._rich_list(element, {})
        return "".join(self._collect_text(element))

    def _collect_text(self, node):
        found = []
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                found.append(node["text"])
            for key, value in node.items():
                if key != "text":
                    found.extend(self._collect_text(value))
        elif isinstance(node, list):
            for item in node:
                found.extend(self._collect_text(item))
        return found


def print_messages(renderer, channel_id, workspace, messages, summary, highlight=None, threaded=False):
    print(renderer.header(channel_id, workspace))
    print(summary)
    print()
    blocks = []
    for index, message in enumerate(messages):
        label = ("主消息" if index == 0 else "回复 {}".format(index)) if threaded else str(index + 1)
        marker = "▶ " if highlight and message.get("ts") == highlight else ""
        blocks.append("[{}] {}{}".format(label, marker, renderer.render_message(message)))
    print("\n\n".join(blocks))
    legend = renderer.mention_legend()
    if legend:
        print()
        print(legend)


def emit_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_whoami(args, session, cache):
    client = session.client
    response = client.call("auth.test")
    cache.remember_me(response.get("user_id"))
    workspaces, seen = [], set()
    for token in session.tokens:
        key = (token.get("id"), token.get("domain"))
        if key in seen:
            continue
        seen.add(key)
        try:
            valid = client.check_token(token) is not None
        except SlackApiError:
            valid = None  # 网络出错，验证不了
        workspaces.append({
            "id": token.get("id"), "name": token.get("name"), "domain": token.get("domain"),
            "valid": valid,
        })
    cache_info = {
        "users": len(cache.users), "channels": len(cache.channels), "updated": cache.updated,
    }
    if args.json:
        emit_json({"auth": response, "workspaces": workspaces, "cache": cache_info})
        return
    renderer = Renderer(client, cache)
    user_id = response.get("user_id")
    print("身份: {} ({})".format(renderer.user_name(user_id), user_id))
    print("工作区: {} ({}) · {}".format(response.get("team"), response.get("team_id"), session.workspace))
    if response.get("enterprise_id"):
        print("组织 ID: {}".format(response.get("enterprise_id")))
    print("桌面应用里记录的工作区:")
    for item in workspaces:
        if item["valid"] is None:
            mark, note = "?", "  网络出错，这次没能验证"
        elif item["valid"]:
            mark, note = "✓", ""
        else:
            mark, note = "✗", "  令牌已失效"
        print("  {} {} ({}){}".format(mark, item["name"] or "未命名", item["domain"] or item["id"], note))
    if cache.updated is not None:
        print("本地名字缓存: 用户 {} 人、频道 {} 个，更新于 {}".format(
            len(cache.users), len(cache.channels), format_ts(cache.updated)))
    else:
        learned = len(cache.users) + len(cache.channels)
        tail = "（已顺手记住 {} 个名字）".format(learned) if learned else ""
        print("本地名字缓存: 尚未完整同步{}。运行 sync 后，按 #频道名、@用户名 查找和消息渲染不再逐个发请求（首次约一两分钟）".format(tail))


def cmd_sync(args, session, cache):
    """完整拉一遍用户和频道列表，写进本地缓存。"""
    client = session.client
    started = time.time()
    users = channels = None
    if not args.channels_only:
        notice("正在同步用户列表…")
        users = sweep_users(client, cache)
    if not args.users_only:
        notice("正在同步频道列表…")
        channels = sweep_channels(client, cache)
    cache.remember_me(client.call("auth.test").get("user_id"))
    saved = cache.save()
    if args.json:
        emit_json({
            "workspace": session.workspace, "users": users, "channels": channels,
            "updated": cache.updated, "saved": saved,
        })
        return
    parts = []
    if users is not None:
        parts.append("用户 {} 人".format(users))
    if channels is not None:
        parts.append("频道 {} 个".format(channels))
    tail = "缓存已写入本地。" if saved else "但缓存文件写入失败，本次运行内的后续命令仍会用到内存里的结果。"
    print("已同步 {}: {}，用时 {:.0f} 秒。{}".format(
        session.workspace, "、".join(parts), time.time() - started, tail))


def cmd_read(args, session, cache):
    client = session.client
    highlight = None
    if args.link:
        ref = parse_message_ref(args.link)
        channel_id, ts, parent = ref["channel"], ref["ts"], ref["thread_ts"]
    else:
        if not args.ts:
            raise UsageError("read 需要一个消息链接，或同时给出 --channel 和 --ts。")
        channel_id, ts, parent = locate_message(client, cache, args)
    if parent and parent != ts:
        # 链接指向话题里的某条回复：取整个话题，并标出被指向的那条
        messages = fetch_thread(client, channel_id, parent)
        highlight = ts
    else:
        try:
            messages = fetch_thread(client, channel_id, ts)
        except SlackApiError as exc:
            if exc.code != "thread_not_found":
                raise
            # ts 本身是话题里的回复而不是主消息时走这里
            response = client.call("conversations.history", {
                "channel": channel_id, "latest": ts, "oldest": ts, "inclusive": True, "limit": 1,
            })
            messages = response.get("messages") or []
            if not messages:
                raise SlackApiError("conversations.history", "message_not_found", ERROR_HINTS["message_not_found"])
    if args.json:
        emit_json({"channel": channel_id, "workspace": session.workspace, "messages": messages})
        return
    renderer = Renderer(client, cache)
    if len(messages) > 1:
        summary = "主消息 1 条 + 话题回复 {} 条".format(len(messages) - 1)
    else:
        summary = "单条消息，没有话题回复"
    if highlight:
        summary += "；▶ 标记的是链接指向的那条"
    print_messages(renderer, channel_id, session.workspace, messages, summary, highlight, threaded=True)


def cmd_history(args, session, cache):
    client = session.client
    channel_id = resolve_channel(client, cache, args.channel)
    limit = max(1, min(args.limit, 999))
    oldest = to_ts(args.since) if args.since else None
    latest = to_ts(args.until) if args.until else None
    messages, has_more = fetch_history(client, channel_id, limit, oldest, latest, args.all)
    if args.json:
        emit_json({"channel": channel_id, "workspace": session.workspace, "has_more": has_more, "messages": messages})
        return
    renderer = Renderer(client, cache)
    if not messages:
        print(renderer.header(channel_id, session.workspace))
        print("这个范围内没有消息")
        return
    summary = "共 {} 条消息".format(len(messages))
    if len(messages) > 1:
        summary += " · {} 至 {}".format(format_ts(messages[0].get("ts")), format_ts(messages[-1].get("ts")))
    if len(messages) == limit and has_more:
        summary += "（更早的消息没有取，可加大 --limit 或调整 --since）"
    print_messages(renderer, channel_id, session.workspace, messages, summary)


def cmd_send(args, session, cache):
    client = session.client
    channel_id, _, thread_ts = locate_message(client, cache, args)
    text = read_text(args.text)
    if not text.strip():
        raise UsageError("消息内容为空。")
    params = {"channel": channel_id, "text": text}
    if thread_ts:
        params["thread_ts"] = thread_ts
    response = client.call("chat.postMessage", params)
    if args.json:
        emit_json(response)
        return
    ts = response.get("ts")
    permalink = build_permalink(session.workspace, response.get("channel") or channel_id, ts, thread_ts)
    target = Renderer(client, cache).channel_label(channel_id)
    print("已发送 → {}{}".format(target, "（话题回复）" if thread_ts else ""))
    print(permalink)
    print("---")
    print(text)


def cmd_edit(args, session, cache):
    client = session.client
    channel_id, ts, _ = locate_message(client, cache, args)
    if not ts:
        raise UsageError(NEED_MESSAGE)
    text = read_text(args.text)
    if not text.strip():
        raise UsageError("消息内容为空。")
    response = client.call("chat.update", {"channel": channel_id, "ts": ts, "text": text})
    new_ts = response.get("ts") or ts
    if args.json:
        emit_json(response)
        return
    print("已编辑 → " + build_permalink(session.workspace, channel_id, new_ts))
    print("---")
    print(text)


def cmd_delete(args, session, cache):
    client = session.client
    channel_id, ts, _ = locate_message(client, cache, args)
    if not ts:
        raise UsageError(NEED_MESSAGE)
    response = client.call("chat.delete", {"channel": channel_id, "ts": ts})
    if args.json:
        emit_json(response)
        return
    print("已删除 → " + build_permalink(session.workspace, channel_id, ts))


def cmd_react(args, session, cache):
    client = session.client
    channel_id, ts, _ = locate_message(client, cache, args)
    if not ts:
        raise UsageError(NEED_MESSAGE)
    name = args.emoji.strip().strip(":")
    if not re.fullmatch(r"[0-9a-z_+-]+", name):
        raise UsageError("表情名称只能是字母、数字、下划线等，例如 thumbsup。")
    removing = args.remove
    try:
        response = client.call(
            "reactions.remove" if removing else "reactions.add",
            {"channel": channel_id, "timestamp": ts, "name": name},
        )
    except SlackApiError as exc:
        # 重复添加、删除不存在的回应都当作已经达成了目标
        if exc.code not in (("no_reaction",) if removing else ("already_reacted",)):
            raise
        response = {"ok": True, "note": exc.code}
    if args.json:
        emit_json(response)
        return
    action = "已取消回应" if removing else "已添加回应"
    print("{} :{}: → {}".format(action, name, build_permalink(session.workspace, channel_id, ts)))


COMMANDS = {
    "whoami": cmd_whoami, "read": cmd_read, "history": cmd_history, "send": cmd_send,
    "edit": cmd_edit, "delete": cmd_delete, "react": cmd_react, "sync": cmd_sync,
}


def build_parser():
    # 通用选项既可放在子命令前，也可放在子命令后；没给时不覆盖已有的值
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--workspace", default=argparse.SUPPRESS, help="工作区域名；默认取消息链接里的域名，其次 config.json")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 Slack 的原始 JSON")

    parser = argparse.ArgumentParser(
        prog="slack_local.py",
        description="通过本机 Slack 桌面应用的登录会话读写 Slack（凭据只在内存中使用）。",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("whoami", help="确认当前身份，并列出桌面应用里已登录的工作区", parents=[common])

    p = sub.add_parser("sync", help="把用户和频道的名字同步到本地缓存，让读取和按名字查找变快", parents=[common])
    p.add_argument("--users-only", action="store_true", help="只同步用户")
    p.add_argument("--channels-only", action="store_true", help="只同步频道")

    p = sub.add_parser("read", help="读取一条消息及其话题回复", parents=[common])
    p.add_argument("link", nargs="?", help="slack.com 消息链接")
    p.add_argument("--channel", help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--ts", help="消息 ts")
    p.add_argument("--thread-ts", help="话题主消息的 ts；链接指向的回复所在的话题")

    p = sub.add_parser("history", help="查看频道历史（按时间正序输出）", parents=[common])
    p.add_argument("--channel", required=True, help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--limit", type=int, default=20, help="最多显示多少条，默认 20")
    p.add_argument("--since", help="起始时间（含）：ts、2026-11-20 或 2026-11-20 10:30")
    p.add_argument("--until", help="结束时间（不含）：同上")
    p.add_argument("--all", action="store_true", help="连加入/退出频道等系统消息也显示")

    p = sub.add_parser("send", help="发消息或话题回复", parents=[common])
    p.add_argument("--channel", help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--text", required=True, help="消息内容；填 - 表示从标准输入读取")
    p.add_argument("--thread-ts", help="话题主消息的 ts 或消息链接：给出时作为话题回复发送")

    p = sub.add_parser("edit", help="编辑一条已发出的消息", parents=[common])
    p.add_argument("link", nargs="?", help="消息链接；也可以改用 --channel 加 --ts")
    p.add_argument("--channel", help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--ts", help="消息 ts")
    p.add_argument("--text", required=True, help="新内容；填 - 表示从标准输入读取")

    p = sub.add_parser("delete", help="删除一条消息", parents=[common])
    p.add_argument("link", nargs="?", help="消息链接；也可以改用 --channel 加 --ts")
    p.add_argument("--channel", help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--ts", help="消息 ts")

    p = sub.add_parser("react", help="给消息加或取消表情回应", parents=[common])
    p.add_argument("link", nargs="?", help="消息链接；也可以改用 --channel 加 --ts")
    p.add_argument("--channel", help="频道 ID、#频道名、@用户、me 或消息链接")
    p.add_argument("--ts", help="消息 ts")
    p.add_argument("--emoji", required=True, help="表情名称，如 thumbsup")
    p.add_argument("--remove", action="store_true", help="取消这个回应而不是添加")

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.workspace = getattr(args, "workspace", None)
    args.json = bool(getattr(args, "json", False))
    cache = None
    try:
        session = open_session(resolve_workspace(args))
        cache = NameCache(os.path.join(CACHE_DIR, "{}.json".format(session.workspace)))
        COMMANDS[args.command](args, session, cache)
    except SlackLocalError as exc:
        print("错误: {}".format(exc), file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:
        return 0
    finally:
        # 运行途中新学到的名字（哪怕命令后来出错）也留下来
        if cache is not None:
            cache.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
