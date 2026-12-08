#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""slack_session.py — 从本机 Slack 桌面应用提取登录会话，并提供最小化的 Slack Web API 客户端。

凭据每次调用时现取，只在内存中使用：不写入文件、不打印、不出现在命令行参数里。
供同目录的 slack_local.py 使用。
"""

import base64
import ctypes
import glob
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

SLACK_DIR = os.path.expanduser("~/Library/Application Support/Slack")
COOKIES_DB = os.path.join(SLACK_DIR, "Cookies")
LEVELDB_DIR = os.path.join(SLACK_DIR, "Local Storage", "leveldb")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 30
AUTH_ERRORS = {"invalid_auth", "not_authed", "token_expired"}

TOKEN_RE = re.compile(rb"xoxc-[0-9A-Za-z-]{20,}")
TEAM_BEFORE_TOKEN_RE = re.compile(
    rb'"id":"(?P<id>[A-Z0-9]+)","name":"(?P<name>[^"]*)","url":"(?P<url>[^"]*)"'
    rb'(?:,"[A-Za-z_]+":(?:"(?:[^"\\]|\\.)*"|-?[0-9.]+|true|false|null))*'
    rb',"domain":"(?P<domain>[^"]*)"'
    rb'(?:,"[A-Za-z_]+":(?:"(?:[^"\\]|\\.)*"|-?[0-9.]+|true|false|null))*'
    rb',"token":"$'
)


class SlackLocalError(Exception):
    """可以直接展示给用户的错误。"""

    exit_code = 1


class SessionError(SlackLocalError):
    exit_code = 2


class UsageError(SlackLocalError):
    exit_code = 2


class SlackApiError(SlackLocalError):
    def __init__(self, method, code, hint=""):
        self.method = method
        self.code = code
        self.hint = hint
        text = "Slack API {} 返回错误: {}".format(method, code)
        if hint:
            text += "（{}）".format(hint)
        super(SlackApiError, self).__init__(text)


class _AuthFailure(Exception):
    """这个令牌已失效，换下一个候选令牌重试。"""


# ---------------------------------------------------------------------------
# 钥匙串密钥与会话 Cookie
# ---------------------------------------------------------------------------

def read_keychain_password():
    base = ["security", "find-generic-password", "-s", "Slack Safe Storage"]
    for extra in (["-a", "Slack Key", "-w"], ["-a", "Slack", "-w"], ["-w"]):
        proc = subprocess.run(
            base + extra, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True
        )
        value = proc.stdout.strip()
        if proc.returncode == 0 and value:
            return value
    raise SessionError(
        "无法从 macOS 钥匙串读取 Slack 的加密密钥。如果系统弹出了授权窗口，请点「允许」后重试。"
    )


def _query_cookie_db(db_bytes):
    def query(conn):
        return conn.execute(
            "SELECT encrypted_value FROM cookies WHERE host_key='.slack.com' AND name='d'"
        ).fetchone()

    if hasattr(sqlite3.Connection, "deserialize"):
        conn = sqlite3.connect(":memory:")
        try:
            conn.deserialize(db_bytes)
            return query(conn)
        finally:
            conn.close()
    # 旧版 Python 只能落一个临时文件；里面只有加密后的值，用完即删
    fd, path = tempfile.mkstemp(prefix="slack-local-cookies-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(db_bytes)
        conn = sqlite3.connect(path)
        try:
            return query(conn)
        finally:
            conn.close()
    finally:
        os.unlink(path)


def _decrypt_commoncrypto(key, iv, data):
    lib = ctypes.CDLL(None)
    create, update, final, release = (
        lib.CCCryptorCreate, lib.CCCryptorUpdate, lib.CCCryptorFinal, lib.CCCryptorRelease
    )
    create.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    create.restype = ctypes.c_int32
    update.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    update.restype = ctypes.c_int32
    final.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)
    ]
    final.restype = ctypes.c_int32
    release.argtypes = [ctypes.c_void_p]
    release.restype = ctypes.c_int32

    # kCCAlgorithmAES128 = 0, kCCOptionPKCS7Padding = 1
    cryptor = ctypes.c_void_p()
    key_buffer, iv_buffer, data_buffer = ctypes.c_char_p(key), ctypes.c_char_p(iv), ctypes.c_char_p(data)
    if create(0, 1, key_buffer, len(key), iv_buffer, ctypes.byref(cryptor)) != 0:
        raise OSError("CCCryptorCreate failed")
    try:
        out = ctypes.create_string_buffer(len(data) + 16)
        moved = ctypes.c_size_t()
        if update(cryptor, data_buffer, len(data), out, len(out), ctypes.byref(moved)) != 0:
            raise OSError("CCCryptorUpdate failed")
        produced = moved.value
        moved = ctypes.c_size_t()
        if final(cryptor, ctypes.byref(out, produced), len(out) - produced, ctypes.byref(moved)) != 0:
            raise OSError("CCCryptorFinal failed")
        return out.raw[: produced + moved.value]
    finally:
        release(cryptor)


def _decrypt_openssl(key, iv, data):
    proc = subprocess.run(
        ["openssl", "enc", "-d", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        raise OSError("openssl decrypt failed")
    return proc.stdout


def decrypt_cookie(encrypted, password):
    if encrypted[:3] not in (b"v10", b"v11"):
        raise SessionError("Slack 会话 Cookie 的加密格式无法识别，可能是 Slack 版本不兼容。")
    key = hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1003, 16)
    try:
        plain = _decrypt_commoncrypto(key, b" " * 16, encrypted[3:])
    except Exception:
        try:
            plain = _decrypt_openssl(key, b" " * 16, encrypted[3:])
        except Exception:
            raise SessionError("解密 Slack 会话 Cookie 失败。")
    # 新版桌面应用在明文前放了 32 字节的完整性校验前缀
    if len(plain) > 32 and plain[32:].startswith(b"xoxd-"):
        plain = plain[32:]
    value = plain.decode("utf-8", "replace")
    if not value.startswith("xoxd-"):
        raise SessionError("解密后的 Slack 会话 Cookie 格式异常。")
    return value


def read_cookie_value():
    try:
        with open(COOKIES_DB, "rb") as handle:
            db_bytes = handle.read()
    except OSError:
        raise SessionError(
            "找不到 Slack 桌面应用的登录数据。这个脚本依赖本机已登录的 Slack 桌面应用。"
        )
    row = _query_cookie_db(db_bytes)
    if not row or not row[0]:
        raise SessionError("Slack 桌面应用里没有登录会话。请打开 Slack 确认已登录后重试。")
    return decrypt_cookie(row[0], read_keychain_password())


# ---------------------------------------------------------------------------
# 已登录工作区的令牌（桌面应用的 LevelDB 本地存储）
# ---------------------------------------------------------------------------

def _read_varint(buf, pos):
    result, shift = 0, 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, pos


def _snappy_decompress(data):
    length, pos = _read_varint(data, 0)
    out = bytearray()
    while pos < len(data) and len(out) < length:
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:  # 字面量
            size = tag >> 2
            if size < 60:
                size += 1
            elif size == 60:
                size = data[pos] + 1
                pos += 1
            elif size == 61:
                size = int.from_bytes(data[pos:pos + 2], "little") + 1
                pos += 2
            elif size == 62:
                size = int.from_bytes(data[pos:pos + 3], "little") + 1
                pos += 3
            else:
                size = int.from_bytes(data[pos:pos + 4], "little") + 1
                pos += 4
            out += data[pos:pos + size]
            pos += size
        elif kind == 1:  # 1 字节偏移的复制
            size = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | data[pos]
            pos += 1
            for _ in range(size):
                out.append(out[-offset])
        else:  # 2 / 4 字节偏移的复制
            size = (tag >> 2) + 1
            width = 2 if kind == 2 else 4
            offset = int.from_bytes(data[pos:pos + width], "little")
            pos += width
            for _ in range(size):
                out.append(out[-offset])
    if len(out) != length:
        raise ValueError("snappy length mismatch")
    return bytes(out)


def _read_block(data, offset, size):
    payload = data[offset:offset + size]
    if len(payload) != size:
        raise ValueError("block out of range")
    compression = data[offset + size] if offset + size < len(data) else 0
    if compression == 1:
        return _snappy_decompress(payload)
    return payload


def _ldb_blobs(path):
    """返回 .ldb（LevelDB 表文件）里所有数据块解压后的内容。"""
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) < 48:
        return []
    footer = data[-48:]
    if struct.unpack("<Q", footer[-8:])[0] != 0xDB4775248B80FB57:
        return []
    _, pos = _read_varint(footer, 0)
    _, pos = _read_varint(footer, pos)
    index_offset, pos = _read_varint(footer, pos)
    index_size, pos = _read_varint(footer, pos)
    index_block = _read_block(data, index_offset, index_size)
    if len(index_block) < 8:
        return []
    restart_count = struct.unpack("<I", index_block[-4:])[0]
    entries_end = len(index_block) - 4 - restart_count * 4
    if entries_end <= 0:
        return []
    blobs, pos, last_key = [], 0, b""
    while pos < entries_end:
        try:
            shared, pos = _read_varint(index_block, pos)
            non_shared, pos = _read_varint(index_block, pos)
            value_length, pos = _read_varint(index_block, pos)
            key = last_key[:shared] + index_block[pos:pos + non_shared]
            pos += non_shared
            value = index_block[pos:pos + value_length]
            pos += value_length
            offset, inner = _read_varint(value, 0)
            size, inner = _read_varint(value, inner)
        except (IndexError, ValueError):
            break
        last_key = key
        try:
            blobs.append(_read_block(data, offset, size))
        except (IndexError, ValueError):
            continue
    return blobs


def _log_payloads(path):
    """返回 .log（LevelDB 预写日志）里拼接好的记录；还没压缩进表文件的新数据在这里。"""
    with open(path, "rb") as handle:
        data = handle.read()
    payloads, fragment, pos = [], b"", 0
    while pos + 7 <= len(data):
        block_end = min((pos // 32768 + 1) * 32768, len(data))
        if block_end - pos < 7:
            pos = block_end
            continue
        length = int.from_bytes(data[pos + 4:pos + 6], "little")
        record_type = data[pos + 6]
        payload = data[pos + 7:pos + 7 + length]
        pos += 7 + length
        if record_type == 1:  # FULL
            payloads.append(payload)
            fragment = b""
        elif record_type == 2:  # FIRST
            fragment = payload
        elif record_type == 3:  # MIDDLE
            fragment += payload
        elif record_type == 4:  # LAST
            payloads.append(fragment + payload)
            fragment = b""
    return payloads


def _squeeze_utf16(blob):
    return re.sub(rb"([\x20-\x7e])\x00", rb"\1", blob)


def _describe_token(blob, start, token, mtime):
    window = blob[max(0, start - 800):start]
    match = TEAM_BEFORE_TOKEN_RE.search(window)
    if match:
        info = {
            key: match.group(key).decode("utf-8", "replace")
            for key in ("id", "name", "url", "domain")
        }
    else:
        # 字段顺序变了就退而求其次：取令牌前最近的一个 domain
        domains = re.findall(rb'"domain":"([^"]*)"', window[-400:])
        info = {
            "id": None, "name": None, "url": None,
            "domain": domains[-1].decode("utf-8", "replace") if domains else None,
        }
    info["token"] = token.decode("ascii")
    info["mtime"] = mtime
    return info


def load_workspace_tokens():
    """从桌面应用的本地存储里找出所有已登录工作区及其令牌，按数据新旧排序。"""
    paths = glob.glob(os.path.join(LEVELDB_DIR, "*.ldb")) + glob.glob(os.path.join(LEVELDB_DIR, "*.log"))
    if not paths:
        raise SessionError(
            "找不到 Slack 桌面应用的本地数据。请确认这台 Mac 上安装了 Slack 桌面应用并且已登录。"
        )
    found = {}
    for path in sorted(paths, key=os.path.getmtime, reverse=True):
        try:
            mtime = os.path.getmtime(path)
            blobs = _ldb_blobs(path) if path.endswith(".ldb") else _log_payloads(path)
        except OSError:
            continue
        for blob in blobs:
            variants = [blob]
            if b"x\x00o\x00x\x00c\x00" in blob:
                variants.append(_squeeze_utf16(blob))
            for variant in variants:
                for match in TOKEN_RE.finditer(variant):
                    token = match.group()
                    if token not in found:
                        found[token] = _describe_token(variant, match.start(), token, mtime)
    if not found:
        raise SessionError("Slack 桌面应用的本地数据里没有已登录的工作区。请打开 Slack 登录后重试。")
    return sorted(found.values(), key=lambda item: item["mtime"], reverse=True)


def signed_in_summary(tokens):
    names = []
    for token in tokens:
        label = "{} ({})".format(
            token.get("name") or "未命名", token.get("domain") or token.get("id") or "未知域名"
        )
        if label not in names:
            names.append(label)
    return "、".join(names)


# ---------------------------------------------------------------------------
# API 客户端
# ---------------------------------------------------------------------------

class _TransportError(Exception):
    """请求没能完成。sent 为 True 表示请求已经发出，只是没拿到响应。"""

    def __init__(self, kind, hint, sent):
        super(_TransportError, self).__init__(hint)
        self.kind = kind
        self.hint = hint
        self.sent = sent


def _describe_failure(exc, sent):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        kind, hint = "timeout", "连接或等待响应超过 {} 秒".format(REQUEST_TIMEOUT)
    else:
        kind, hint = "network", "无法连接 Slack：{}".format(exc)
    if sent:
        hint += "；请求已发出，但没收到响应"
    return kind, hint, sent


class _ApiConnection(object):
    """整个运行过程复用同一条 HTTPS 连接。

    公司代理下新建连接时的 TLS 握手时快时慢，慢的时候要等二三十秒；
    一个请求一条连接的话，一次读取要赌好几次。这里也不跟随任何跳转，凭据不会被带到别处。
    """

    def __init__(self, host):
        self._host = host
        self._conn = None

    def reset(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        self._conn = None

    def _connect(self):
        conn = http.client.HTTPSConnection(self._host, 443, timeout=REQUEST_TIMEOUT)
        proxy = urllib.request.getproxies().get("https")
        if proxy and not urllib.request.proxy_bypass(self._host):
            parsed = urllib.parse.urlparse(proxy if "://" in proxy else "http://" + proxy)
            conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 80, timeout=REQUEST_TIMEOUT)
            tunnel_headers = {}
            if parsed.username:
                credentials = "{}:{}".format(
                    urllib.parse.unquote(parsed.username), urllib.parse.unquote(parsed.password or "")
                )
                encoded = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
                tunnel_headers["Proxy-Authorization"] = "Basic " + encoded
            conn.set_tunnel(self._host, 443, headers=tunnel_headers)
        return conn

    def post(self, path, body, headers):
        """返回 (状态码, 响应头, 响应体)。"""
        if self._conn is None:
            self._conn = self._connect()
        try:
            self._conn.request("POST", path, body=body, headers=headers)
        except (OSError, http.client.HTTPException) as exc:
            # 连接阶段就失败了，Slack 没有收到这个请求
            self.reset()
            raise _TransportError(*_describe_failure(exc, sent=False))
        try:
            response = self._conn.getresponse()
            data = response.read()  # 读完响应体，连接才能复用
        except (OSError, http.client.HTTPException) as exc:
            self.reset()
            raise _TransportError(*_describe_failure(exc, sent=True))
        return response.status, response.headers, data


def _error_hint(payload):
    code = payload.get("error", "unknown_error")
    parts = []
    for key in ("needed", "provided"):
        if payload.get(key):
            parts.append("{}={}".format(key, payload[key]))
    for warning in (payload.get("warnings") or (payload.get("response_metadata") or {}).get("warnings") or []):
        parts.append("warning: {}".format(warning))
    for key, value in (payload.get("errors") or {}).items():
        parts.append("{}: {}".format(key, value))
    return "、".join(parts)


class SlackClient:
    def __init__(self, workspace, cookie, tokens):
        self.workspace = workspace
        self._connection = _ApiConnection("{}.slack.com".format(workspace))
        self._cookie = cookie
        self._tokens = tokens
        self._active = None

    def call(self, method, params=None):
        """调用 Web API，返回 ok 为 true 时的响应。令牌失效时自动换下一个候选令牌。"""
        order = ([self._active] if self._active else []) + [
            token for token in self._tokens if token is not self._active
        ]
        for token in order:
            try:
                response = self._request(method, params, token)
            except _AuthFailure:
                self._active = None
                continue
            self._active = token
            return response
        raise SessionError(
            "Slack 会话已失效，无法访问工作区 {}。桌面应用里记录的工作区: {}。"
            "请打开 Slack 桌面应用确认处于登录状态（必要时重新登录）后重试。".format(
                self.workspace, signed_in_summary(self._tokens)
            )
        )

    def check_token(self, token):
        """验证某个令牌：有效时返回 auth.test 的结果，失效时返回 None。

        网络出错时照常抛出 SlackApiError，不能把「连不上」误报成「令牌失效」。
        """
        try:
            return self._request("auth.test", None, token)
        except _AuthFailure:
            return None

    def _request(self, method, params, token):
        headers = {
            "Authorization": "Bearer " + token["token"],
            "Cookie": "d=" + self._cookie,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "Accept": "application/json",
        }
        body = urllib.parse.urlencode(params or {}).encode("utf-8")
        # 写操作（发消息、编辑、删除）发出后没拿到响应时不能自动重发，否则可能重复发送
        idempotent = method.split(".")[0] in ("auth", "conversations", "users", "reactions")
        attempt, limit = 0, 3
        while True:
            attempt += 1
            try:
                status, response_headers, raw = self._connection.post("/api/" + method, body, headers)
                break
            except _TransportError as exc:
                # 请求还没发出去（握手失败、路由瞬断）时重试总是安全的
                retryable = (not exc.sent) or idempotent
                # 超时每次都要等满才失败，少试一次；连接被拒这类错误失败得快，多试两次
                if exc.kind == "timeout" and attempt >= 2:
                    retryable = False
                if attempt < limit and retryable:
                    time.sleep(1)
                    continue
                hint = exc.hint
                if exc.sent and not idempotent:
                    hint += "。发送结果未知：先用 read 确认消息是否已经发出，再决定要不要重发"
                raise SlackApiError(method, exc.kind, hint)

        if status == 429:
            raise SlackApiError(
                method, "ratelimited", "Slack 限流，{} 秒后重试".format(response_headers.get("Retry-After", "若干"))
            )
        if 300 <= status < 400:
            raise SlackApiError(
                method, "http_{}".format(status),
                "Slack 要求跳转到登录页，通常是工作区域名不对，或会话在服务端已失效",
            )
        if status != 200:
            raise SlackApiError(method, "http_{}".format(status), "Slack 返回了意料之外的 HTTP 状态码 {}".format(status))

        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise SlackApiError(method, "non_json", "Slack 返回了无法解析的内容")
        if not isinstance(payload, dict):
            raise SlackApiError(method, "non_json", "Slack 返回了无法解析的内容")
        if not payload.get("ok"):
            code = payload.get("error", "unknown_error")
            if code in AUTH_ERRORS:
                raise _AuthFailure(code)
            raise SlackApiError(method, code, _error_hint(payload))
        return payload


class Session(object):
    def __init__(self, workspace, tokens, cookie):
        self.workspace = workspace
        self.tokens = tokens
        self.client = SlackClient(workspace, cookie, tokens)


def open_session(workspace):
    """为指定工作区准备会话：优先用该工作区自己的令牌，其余令牌留作备选。"""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", workspace):
        raise UsageError("工作区域名不合法: {!r}".format(workspace))
    tokens = load_workspace_tokens()
    ordered = [token for token in tokens if (token.get("domain") or "").lower() == workspace]
    ordered += [token for token in tokens if (token.get("domain") or "").lower() != workspace]
    return Session(workspace, ordered, read_cookie_value())
