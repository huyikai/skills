#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""slack_cache.py — 用户和频道的名字缓存。

公司代理下每个 Slack 请求要零点几秒到十秒不等，逐个查名字太慢。
这里把一次完整同步（sync）拿到的「ID → 名字」存在本地，之后的读取和查找不再发请求。
缓存里只有 ID 和显示名，不含任何凭据。
"""

import json
import os
import re
import tempfile
import time

from slack_session import SlackApiError, UsageError

PAGE_SIZE = 200
MAX_PAGES = 60


def normalize_name(value):
    return re.sub(r"[\s_.\-]+", "", (value or "").lower())


class NameCache(object):
    def __init__(self, path):
        self.path = path
        self.updated = None
        self.me = None
        self.users = {}
        self.handles = {}  # 登录名，如 hu_yikai
        self.channels = {}
        self.archived = set()
        self.dms = {}
        self._dirty = False
        self._exists = False
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.updated = data.get("updated")
            self.me = data.get("me")
            self.users = {str(key): str(value) for key, value in (data.get("users") or {}).items()}
            self.handles = {str(key): str(value) for key, value in (data.get("handles") or {}).items()}
            self.channels = {str(key): str(value) for key, value in (data.get("channels") or {}).items()}
            self.archived = set(data.get("archived") or [])
            self.dms = {str(key): str(value) for key, value in (data.get("dms") or {}).items()}
            self._exists = True
        except (OSError, ValueError, AttributeError):
            pass

    @property
    def exists(self):
        return self._exists

    def remember_user(self, user_id, name, handle=None):
        if user_id and name and self.users.get(user_id) != name:
            self.users[user_id] = name
            self._dirty = True
        if user_id and handle and self.handles.get(user_id) != handle:
            self.handles[user_id] = handle
            self._dirty = True

    def remember_channel(self, channel_id, name, archived=False):
        if not channel_id or not name:
            return
        if self.channels.get(channel_id) != name:
            self.channels[channel_id] = name
            self._dirty = True
        if archived:
            self.archived.add(channel_id)

    def remember_dm(self, dm_id, user_id):
        if dm_id and user_id and self.dms.get(dm_id) != user_id:
            self.dms[dm_id] = user_id
            self._dirty = True

    def remember_me(self, user_id):
        if user_id and self.me != user_id:
            self.me = user_id
            self._dirty = True

    def find_dm(self, user_id):
        for dm_id, owner in self.dms.items():
            if owner == user_id:
                return dm_id
        return None

    def find_users(self, name):
        """先找完全匹配的显示名或登录名；找不到再按显示名做前缀匹配。"""
        wanted = normalize_name(name)
        exact = [
            user_id for user_id, value in self.users.items()
            if normalize_name(value) == wanted or normalize_name(self.handles.get(user_id)) == wanted
        ]
        if exact:
            return sorted(exact)
        return sorted(
            user_id for user_id, value in self.users.items() if normalize_name(value).startswith(wanted)
        )

    def find_channels(self, name):
        wanted = (name or "").lower().lstrip("#")
        return sorted(channel_id for channel_id, value in self.channels.items() if value.lower() == wanted)

    def save(self):
        """有变动才写；原子替换，其他进程不会读到写了一半的文件。"""
        if not self._dirty:
            return True
        directory = os.path.dirname(self.path)
        payload = {
            "version": 1,
            "updated": self.updated,
            "me": self.me,
            "users": self.users,
            "handles": self.handles,
            "channels": self.channels,
            "archived": sorted(self.archived),
            "dms": self.dms,
        }
        temp_path = None
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=".cache-", dir=directory)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=1, sort_keys=True)
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.path)
        except OSError:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            return False
        self._dirty = False
        self._exists = True
        return True


def _next_cursor(response):
    return ((response.get("response_metadata") or {}).get("next_cursor") or "").strip()


def _user_display_name(user):
    profile = user.get("profile") or {}
    return (
        profile.get("real_name") or user.get("real_name") or profile.get("display_name") or user.get("name")
    )


def sweep_users(client, cache):
    """完整拉一遍用户列表，返回人数。"""
    cursor, seen, total = "", set(), 0
    for _ in range(MAX_PAGES):
        params = {"limit": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        response = client.call("users.list", params)
        members = response.get("members") or []
        total += len(members)
        for user in members:
            cache.remember_user(user.get("id"), _user_display_name(user), user.get("name"))
        cursor = _next_cursor(response)
        if not cursor or not members or cursor in seen:
            break
        seen.add(cursor)
    cache.updated = time.time()
    return total


def sweep_channels(client, cache):
    """完整拉一遍频道列表（含已归档），返回频道数。"""
    cursor, seen, total = "", set(), 0
    for _ in range(MAX_PAGES):
        params = {"limit": PAGE_SIZE, "types": "public_channel,private_channel", "exclude_archived": "0"}
        if cursor:
            params["cursor"] = cursor
        response = client.call("conversations.list", params)
        channels = response.get("channels") or []
        total += len(channels)
        for channel in channels:
            cache.remember_channel(channel.get("id"), channel.get("name"), bool(channel.get("is_archived")))
        cursor = _next_cursor(response)
        if not cursor or not channels or cursor in seen:
            break
        seen.add(cursor)
    cache.updated = time.time()
    return total


def find_channel_by_name(client, cache, name, notice):
    hits = cache.find_channels(name)
    if not hits:
        notice("本地缓存里没有 #{}，完整同步一次频道列表（约半分钟）…".format(name))
        sweep_channels(client, cache)
        hits = cache.find_channels(name)
    live = [channel_id for channel_id in hits if channel_id not in cache.archived]
    if live:
        return live[0]
    if hits:
        return hits[0]
    raise SlackApiError(
        "conversations.list", "channel_not_found",
        "没有找到频道 #{}。可以改用频道 ID（C 开头）或消息链接。".format(name),
    )


def find_user_by_name(client, cache, name, notice):
    hits = cache.find_users(name)
    if not hits:
        notice("本地缓存里没有 @{}，完整同步一次用户列表（约一分钟）…".format(name))
        sweep_users(client, cache)
        hits = cache.find_users(name)
    if not hits:
        raise SlackApiError(
            "users.list", "user_not_found", "没有找到用户 @{}。可以改用用户 ID（U 开头）。".format(name)
        )
    if len(hits) > 1:
        listing = "、".join("{} ({})".format(cache.users.get(user_id), user_id) for user_id in hits[:10])
        more = "" if len(hits) <= 10 else " 等 {} 人".format(len(hits))
        raise UsageError(
            "用户名 @{} 不唯一: {}{}。请写得更完整一些，或改用用户 ID（U 开头）。".format(name, listing, more)
        )
    return hits[0]
