"""Unified multi-channel notification adapters and desktop native event queue.

Supports 9 remote delivery channels plus a local SQLite desktop event queue:
  1. feishu    - Feishu / Lark Schema 2.0 interactive cards with optional HMAC-SHA256 signing
  2. email     - SMTP (STARTTLS / SSL) via Python stdlib smtplib + EmailMessage
  3. telegram  - Telegram Bot API sendMessage with HTML-safe escaping
  4. discord   - Discord Webhook Rich Embed JSON
  5. slack     - Slack Incoming Webhook Block Kit
  6. dingtalk  - DingTalk custom robot Webhook (Markdown + optional HMAC-SHA256 signing)
  7. wecom     - WeCom group robot Webhook (Markdown)
  8. bark      - Bark iOS push (POST /push JSON)
  9. webhook   - Generic JSON Webhook with optional X-OpenReview-Tracker-Signature HMAC-SHA256

All secrets stay encrypted inside settings.enc; API serialization strictly masks sensitive fields.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.message import EmailMessage
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import smtplib
import socket
import ssl
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from .feishu_cards import decode_card, encode_card, test_card
from .i18n import all_localized_values, normalize_locale, notification_copy

log = logging.getLogger("monitor.notifiers")

SUPPORTED_CHANNEL_TYPES = (
    "feishu",
    "email",
    "telegram",
    "discord",
    "slack",
    "dingtalk",
    "wecom",
    "bark",
    "webhook",
)

CHANNEL_TYPE_LABELS = {
    "feishu": "飞书 / Lark",
    "email": "Email (SMTP)",
    "telegram": "Telegram Bot",
    "discord": "Discord Webhook",
    "slack": "Slack Webhook",
    "dingtalk": "钉钉机器人",
    "wecom": "企业微信机器人",
    "bark": "Bark (iOS)",
    "webhook": "通用 Webhook",
}

DEFAULT_FEISHU_CHANNEL_ID = "feishu-default"
MAX_CHANNELS = 32
DESKTOP_EVENTS_LIMIT = 200
HTTP_TIMEOUT = 20
SMTP_TIMEOUT = 20

SEVERITY_COLORS = {
    "success": 0x16A34A,
    "warning": 0xD97706,
    "error": 0xDC2626,
    "info": 0x2563EB,
}

FEISHU_TEMPLATE_TO_SEVERITY = {
    "green": "success",
    "orange": "warning",
    "red": "error",
    "blue": "info",
}

SECRET_CONFIG_FIELDS = {
    "feishu": ("webhook", "secret"),
    "email": ("password",),
    "telegram": ("bot_token",),
    "discord": ("webhook_url",),
    "slack": ("webhook_url",),
    "dingtalk": ("webhook_url", "secret"),
    "wecom": ("webhook_url",),
    "bark": ("device_key",),
    "webhook": ("url", "secret"),
}

OPTIONAL_SECRET_FIELDS = {
    "feishu": {"secret"},
    "email": {"password"},
    "telegram": set(),
    "discord": set(),
    "slack": set(),
    "dingtalk": {"secret"},
    "wecom": set(),
    "bark": set(),
    "webhook": {"secret"},
}


class NotificationDeliveryError(RuntimeError):
    """Redacted delivery failure with structured error category (never embeds secrets)."""

    def __init__(self, category: str, message: str, *, channel_type: str = "", http_status: int | None = None):
        super().__init__(message)
        self.category = category
        self.channel_type = channel_type
        self.http_status = http_status


# ---------------------------------------------------------------------------
# SSRF, scheme, and URL / host validation
# ---------------------------------------------------------------------------

def _is_forbidden_host(host: str) -> bool:
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return True
    if normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(
        (".localhost", ".local", ".internal", ".home.arpa")
    ):
        return True
    try:
        ip = ipaddress.ip_address(normalized)
        return not ip.is_global
    except ValueError:
        pass
    if re.fullmatch(r"[0-9a-fA-F:.]+", normalized):
        return True
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", normalized):
        return True
    return False


def validate_public_url(
    raw_url: str,
    *,
    allowed_hosts: set[str] | None = None,
    required_path_prefix: str = "",
    allow_http: bool = False,
    label: str = "Webhook URL",
) -> str:
    value = str(raw_url or "").strip()
    if not value or len(value) > 1500 or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} 格式不正确。")
    try:
        parsed = urlparse(value)
    except ValueError:
        raise ValueError(f"{label} 格式不正确。") from None
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme not in allowed_schemes:
        scheme_hint = "HTTP/HTTPS" if allow_http else "HTTPS"
        raise ValueError(f"{label} 必须使用 {scheme_hint} 协议。")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"{label} 不能包含用户名或密码，且必须有合法域名。")
    try:
        host = parsed.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError(f"{label} 域名格式不正确。") from None
    if _is_forbidden_host(host):
        raise ValueError(f"{label} 不能指向本机、内网或保留地址。")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValueError(f"{label} 域名不在允许列表内。")
    if required_path_prefix and not parsed.path.startswith(required_path_prefix):
        raise ValueError(f"{label} 路径格式不符合要求。")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(f"{label} 端口格式不正确。") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"{label} 端口超出范围。")
    return value


def validate_public_hostname(host: str, *, label: str = "SMTP 服务器地址") -> str:
    raw = str(host or "").strip()
    if not raw or len(raw) > 255 or any(ord(c) < 32 or c.isspace() for c in raw):
        raise ValueError(f"{label} 格式不正确。")
    try:
        ascii_host = raw.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError(f"{label} 格式不正确。") from None
    if _is_forbidden_host(ascii_host):
        raise ValueError(f"{label} 不能指向本机、内网或保留地址。")
    return ascii_host


def _verify_resolved_public_ip(host: str, port: int) -> None:
    """Resolve DNS at connection time and block loopback/private/link-local/reserved IPs."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise NotificationDeliveryError("dns_error", "Target host DNS resolution failed") from None
    if not infos:
        raise NotificationDeliveryError("dns_error", "Target host returned no addresses")
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise NotificationDeliveryError("ssrf_blocked", "Invalid resolved IP address") from None
        if not ip.is_global:
            raise NotificationDeliveryError("ssrf_blocked", "Blocked non-public destination address")


def _clean_header_value(value: str, *, label: str) -> str:
    text = str(value or "").strip()
    if not text or any(ch in text for ch in ("\r", "\n")):
        raise ValueError(f"{label} 格式不正确。")
    return text


def _parse_email_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw if str(item).strip()]
    elif isinstance(raw, str):
        items = [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]
    else:
        items = []
    valid = []
    for addr in items:
        if any(ch in addr for ch in ("\r", "\n")) or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr):
            raise ValueError(f"邮箱地址格式不正确：{addr[:40]}")
        valid.append(addr)
    if not valid:
        raise ValueError("请至少填写一个收件人邮箱地址。")
    if len(valid) > 20:
        raise ValueError("单渠道收件人最多 20 个。")
    return list(dict.fromkeys(valid))


# ---------------------------------------------------------------------------
# Masking & channel configuration management (100% backward-compatible)
# ---------------------------------------------------------------------------

def mask_url(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        path = parsed.path or ""
        tail = path[-4:] if len(path) > 8 else ""
        prefix = f"{parsed.scheme}://{host}"
        if parsed.port:
            prefix += f":{parsed.port}"
        return f"{prefix}/•••{tail}" if (path or parsed.query) else prefix
    except ValueError:
        return "•••"


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 6:
        return "•••"
    return f"•••{token[-4:]}"


def validate_and_normalize_channel_config(
    channel_type: str,
    incoming: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
    clear_secrets: list[str] | None = None,
) -> dict[str, Any]:
    if channel_type not in SUPPORTED_CHANNEL_TYPES:
        raise ValueError(f"不支持的通知渠道类型：{channel_type}")
    if not isinstance(incoming, dict):
        raise ValueError("渠道配置格式不正确。")

    prev = existing or {}
    clear_set = set(clear_secrets or [])

    def resolve_secret(field: str, *, required: bool) -> str:
        if field in clear_set:
            if required:
                raise ValueError(f"必填字段 {field} 不能为空。")
            return ""
        raw = incoming.get(field)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
        if prev.get(field):
            return str(prev[field]).strip()
        if required:
            raise ValueError(f"请填写必填字段：{field}。")
        return ""

    if channel_type == "feishu":
        webhook = validate_public_url(
            resolve_secret("webhook", required=True),
            allowed_hosts={"open.feishu.cn", "open.larksuite.com"},
            required_path_prefix="/open-apis/bot/v2/hook/",
            label="飞书 Webhook",
        )
        secret = resolve_secret("secret", required=False)
        if len(secret) > 500:
            raise ValueError("飞书签名密钥过长。")
        return {"webhook": webhook, "secret": secret}

    if channel_type == "email":
        host = validate_public_hostname(incoming.get("host", prev.get("host", "")), label="SMTP 服务器")
        try:
            port = int(incoming.get("port", prev.get("port", 465 if incoming.get("use_ssl", prev.get("use_ssl", True)) else 587)))
        except (TypeError, ValueError):
            raise ValueError("SMTP 端口必须为整数。") from None
        if not (1 <= port <= 65535):
            raise ValueError("SMTP 端口必须在 1～65535 之间。")
        use_ssl = bool(incoming.get("use_ssl", prev.get("use_ssl", port == 465)))
        username = str(incoming.get("username", prev.get("username", "")) or "").strip()
        if any(ch in username for ch in ("\r", "\n")) or len(username) > 255:
            raise ValueError("SMTP 用户名格式不正确。")
        password = resolve_secret("password", required=False)
        if len(password) > 500:
            raise ValueError("SMTP 密码过长。")
        from_addr = _clean_header_value(
            incoming.get("from_addr", prev.get("from_addr", username)),
            label="发件人邮箱",
        )
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", from_addr):
            raise ValueError("发件人邮箱格式不正确。")
        raw_to = incoming.get("to_addrs", prev.get("to_addrs", []))
        to_addrs = _parse_email_list(raw_to)
        return {
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "from_addr": from_addr,
            "to_addrs": to_addrs,
            "use_ssl": use_ssl,
        }

    if channel_type == "telegram":
        bot_token = resolve_secret("bot_token", required=True)
        if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{20,120}", bot_token):
            raise ValueError("Telegram Bot Token 格式不正确（应类似 123456:ABC-DEF...）。")
        chat_id = str(incoming.get("chat_id", prev.get("chat_id", "")) or "").strip()
        if not chat_id or len(chat_id) > 100 or any(ord(c) < 32 for c in chat_id):
            raise ValueError("请填写有效的 Telegram Chat ID。")
        return {"bot_token": bot_token, "chat_id": chat_id}

    if channel_type == "discord":
        webhook_url = validate_public_url(
            resolve_secret("webhook_url", required=True),
            allowed_hosts={"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"},
            required_path_prefix="/api/webhooks/",
            label="Discord Webhook",
        )
        return {"webhook_url": webhook_url}

    if channel_type == "slack":
        webhook_url = validate_public_url(
            resolve_secret("webhook_url", required=True),
            allowed_hosts={"hooks.slack.com", "hooks.gov.slack.com"},
            required_path_prefix="/services/",
            label="Slack Webhook",
        )
        return {"webhook_url": webhook_url}

    if channel_type == "dingtalk":
        webhook_url = validate_public_url(
            resolve_secret("webhook_url", required=True),
            allowed_hosts={"oapi.dingtalk.com"},
            required_path_prefix="/robot/send",
            label="钉钉 Webhook",
        )
        secret = resolve_secret("secret", required=False)
        if len(secret) > 500:
            raise ValueError("钉钉加签密钥过长。")
        return {"webhook_url": webhook_url, "secret": secret}

    if channel_type == "wecom":
        webhook_url = validate_public_url(
            resolve_secret("webhook_url", required=True),
            allowed_hosts={"qyapi.weixin.qq.com"},
            required_path_prefix="/cgi-bin/webhook/send",
            label="企业微信 Webhook",
        )
        return {"webhook_url": webhook_url}

    if channel_type == "bark":
        server_url = str(incoming.get("server_url", prev.get("server_url", "https://api.day.app")) or "").strip()
        if not server_url:
            server_url = "https://api.day.app"
        server_url = validate_public_url(server_url, label="Bark 服务器地址").rstrip("/")
        device_key = resolve_secret("device_key", required=True)
        if len(device_key) > 200 or any(ch.isspace() or ord(ch) < 32 for ch in device_key):
            raise ValueError("Bark Device Key 格式不正确。")
        group = str(incoming.get("group", prev.get("group", "OpenReview Tracker")) or "").strip()[:64]
        return {"server_url": server_url, "device_key": device_key, "group": group}

    if channel_type == "webhook":
        url = validate_public_url(resolve_secret("url", required=True), label="Webhook URL")
        secret = resolve_secret("secret", required=False)
        if len(secret) > 500:
            raise ValueError("Webhook 签名密钥过长。")
        return {"url": url, "secret": secret}

    raise ValueError(f"不支持的通知渠道类型：{channel_type}")


def mask_channel(channel: dict[str, Any]) -> dict[str, Any]:
    """Return an API-safe channel view with zero plaintext secrets."""
    ctype = channel.get("type", "")
    cfg = channel.get("config") or {}
    secret_fields = set(SECRET_CONFIG_FIELDS.get(ctype, ()))
    public_config: dict[str, Any] = {}
    masked_summary = ""

    for key, value in cfg.items():
        if key in secret_fields:
            public_config[f"{key}_configured"] = bool(value)
            if key in {"webhook", "webhook_url", "url"} and value:
                public_config[f"{key}_masked"] = mask_url(str(value))
                masked_summary = public_config[f"{key}_masked"]
            elif key in {"bot_token", "device_key"} and value:
                public_config[f"{key}_masked"] = mask_token(str(value))
        else:
            public_config[key] = value

    if ctype == "email":
        to_list = cfg.get("to_addrs") or []
        masked_summary = f"{cfg.get('host', '')}:{cfg.get('port', '')} → {', '.join(to_list[:2])}"
        if len(to_list) > 2:
            masked_summary += f" (+{len(to_list) - 2})"
    elif ctype == "telegram":
        masked_summary = f"Chat {cfg.get('chat_id', '')}"
    elif ctype == "bark":
        masked_summary = f"{cfg.get('server_url', 'https://api.day.app')} ({mask_token(str(cfg.get('device_key', '')))})"

    has_secret = any(bool(cfg.get(f)) for f in secret_fields)
    return {
        "id": channel.get("id", ""),
        "type": ctype,
        "type_label": CHANNEL_TYPE_LABELS.get(ctype, ctype),
        "name": channel.get("name") or CHANNEL_TYPE_LABELS.get(ctype, ctype),
        "enabled": bool(channel.get("enabled", True)),
        "config": public_config,
        "secret_configured": has_secret,
        "summary": masked_summary,
        "created_at": channel.get("created_at"),
        "updated_at": channel.get("updated_at"),
    }


def _legacy_feishu_webhook(cfg: dict[str, Any]) -> str:
    return str(cfg.get("webhook") or cfg.get("feishu_webhook") or "").strip()


def get_channels(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Read notification channels with seamless legacy Feishu migration."""
    if not isinstance(cfg, dict):
        return []
    raw_channels = cfg.get("notification_channels")
    if isinstance(raw_channels, list):
        return [dict(ch) for ch in raw_channels if isinstance(ch, dict) and ch.get("id") and ch.get("type") in SUPPORTED_CHANNEL_TYPES]
    webhook = _legacy_feishu_webhook(cfg)
    if webhook:
        return [{
            "id": DEFAULT_FEISHU_CHANNEL_ID,
            "type": "feishu",
            "name": "飞书机器人",
            "enabled": bool(cfg.get("feishu_enabled", True)),
            "config": {
                "webhook": webhook,
                "secret": str(cfg.get("feishu_secret") or ""),
            },
            "created_at": None,
            "updated_at": None,
        }]
    return []


def ensure_channels_list(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Materialize `config.notification_channels` in-place when mutating channels."""
    if not isinstance(cfg.get("notification_channels"), list):
        cfg["notification_channels"] = get_channels(cfg)
    return cfg["notification_channels"]


def sync_legacy_feishu_fields(cfg: dict[str, Any]) -> None:
    """Keep legacy `webhook` / `feishu_secret` / `feishu_enabled` synchronized with Feishu channels."""
    channels = get_channels(cfg)
    feishu_channels = [ch for ch in channels if ch.get("type") == "feishu"]
    primary = next((ch for ch in feishu_channels if ch.get("enabled")), feishu_channels[0] if feishu_channels else None)
    if primary:
        pcfg = primary.get("config") or {}
        cfg["webhook"] = str(pcfg.get("webhook") or "")
        cfg["feishu_secret"] = str(pcfg.get("secret") or "")
        cfg["feishu_enabled"] = any(bool(ch.get("enabled")) for ch in feishu_channels)
    else:
        cfg["webhook"] = ""
        cfg["feishu_secret"] = ""
        cfg["feishu_enabled"] = False


def sync_legacy_feishu_into_channels(cfg: dict[str, Any], webhook: str, secret: str, enabled: bool) -> None:
    """Reflect a legacy `/api/notifications` save into `config.notification_channels`."""
    channels = ensure_channels_list(cfg)
    now = time.time()
    target = next((ch for ch in channels if ch.get("id") == DEFAULT_FEISHU_CHANNEL_ID), None)
    if target is None:
        target = next((ch for ch in channels if ch.get("type") == "feishu"), None)
    if target is not None:
        target["enabled"] = bool(enabled)
        target["config"] = {"webhook": webhook, "secret": secret}
        target["updated_at"] = now
    elif webhook:
        channels.insert(0, {
            "id": DEFAULT_FEISHU_CHANNEL_ID,
            "type": "feishu",
            "name": "飞书机器人",
            "enabled": bool(enabled),
            "config": {"webhook": webhook, "secret": secret},
            "created_at": now,
            "updated_at": now,
        })
    sync_legacy_feishu_fields(cfg)


def get_enabled_channels(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return [ch for ch in get_channels(cfg) if ch.get("enabled")]


def has_enabled_channels(cfg: dict[str, Any]) -> bool:
    return bool(get_enabled_channels(cfg))


def new_channel_id(channel_type: str) -> str:
    return f"{channel_type}-{secrets.token_hex(6)}"


# ---------------------------------------------------------------------------
# Unified Notification Event extraction (works with Feishu cards & plain text)
# ---------------------------------------------------------------------------

def _strip_feishu_md(text: str) -> str:
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", str(text or ""))
    cleaned = re.sub(r"\\([\\`*_\[\]{}|~])", r"\1", cleaned)
    return html.unescape(cleaned).strip()


def _title_matches_key(title: str, key: str) -> bool:
    for val in all_localized_values(key):
        tail = val.split("·")[-1].strip() if "·" in val else val
        if val in title or (tail and tail in title):
            return True
    return False


def extract_event_from_message(message: str | dict[str, Any]) -> dict[str, Any]:
    """Decode an outbox body (notification_v1 / feishu_card_v2 / plain text) into a canonical event."""
    card_obj = None
    explicit_event = None
    envelope_lang: str | None = None

    if isinstance(message, dict):
        if message.get("kind") == "feishu_card_v2":
            card_obj = message.get("card")
            explicit_event = message.get("event")
            envelope_lang = message.get("lang")
        elif message.get("schema") == "2.0":
            card_obj = message
        elif "title" in message and "body" in message:
            explicit_event = message
    elif isinstance(message, str):
        try:
            parsed = json.loads(message)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("kind") == "feishu_card_v2":
                card_obj = parsed.get("card")
                explicit_event = parsed.get("event")
                envelope_lang = parsed.get("lang")
            elif parsed.get("schema") == "2.0":
                card_obj = parsed
            elif "title" in parsed and "body" in parsed:
                explicit_event = parsed

    if isinstance(explicit_event, dict):
        ev_lang = explicit_event.get("lang") or envelope_lang
        return {
            "kind": str(explicit_event.get("kind") or "update"),
            "title": str(explicit_event.get("title") or "OpenReview Tracker"),
            "body": str(explicit_event.get("body") or ""),
            "paper_id": str(explicit_event.get("paper_id") or ""),
            "paper_title": str(explicit_event.get("paper_title") or ""),
            "venue": str(explicit_event.get("venue") or ""),
            "url": str(explicit_event.get("url") or ""),
            "route": str(explicit_event.get("route") or "/"),
            "severity": str(explicit_event.get("severity") or "info"),
            "fields": list(explicit_event.get("fields") or []),
            "timestamp": float(explicit_event.get("timestamp") or time.time()),
            **({"lang": normalize_locale(ev_lang)} if ev_lang else {}),
        }

    if isinstance(card_obj, dict):
        header = card_obj.get("header") or {}
        title = str((header.get("title") or {}).get("content") or "OpenReview Tracker")
        template = str(header.get("template") or "blue")
        severity = FEISHU_TEMPLATE_TO_SEVERITY.get(template, "info")
        lines: list[str] = []
        fields: list[dict[str, str]] = []
        url = ""
        ignored_footers = set(all_localized_values("footer_snapshot"))

        def collect(elements):
            nonlocal url
            for el in elements or []:
                if not isinstance(el, dict):
                    continue
                tag = el.get("tag")
                if tag == "markdown":
                    txt = _strip_feishu_md(el.get("content", ""))
                    if (
                        txt
                        and txt not in ignored_footers
                        and not txt.startswith("OpenReview Tracker · 基于")
                        and not txt.startswith("OpenReview Monitor · 基于")
                    ):
                        lines.append(txt)
                elif tag == "column_set":
                    for col in el.get("columns") or []:
                        col_lines = []
                        for sub in col.get("elements") or []:
                            if isinstance(sub, dict) and sub.get("tag") == "markdown":
                                col_lines.append(_strip_feishu_md(sub.get("content", "")))
                        if col_lines:
                            joined = "\n".join(col_lines)
                            parts = joined.split("\n", 1)
                            if len(parts) == 2:
                                fields.append({"name": parts[0][:80], "value": parts[1][:500]})
                            else:
                                lines.append(joined)
                elif tag == "button":
                    for beh in el.get("behaviors") or []:
                        if isinstance(beh, dict) and beh.get("default_url"):
                            url = str(beh["default_url"])
                            break

        collect((card_obj.get("body") or {}).get("elements"))
        paper_id_match = re.search(r"forum\?id=([A-Za-z0-9_-]+)", url)
        pid = paper_id_match.group(1) if paper_id_match else ""
        body_text = "\n\n".join(lines).strip()
        if _title_matches_key(title, "title_score_update"):
            kind = "score_change"
        elif _title_matches_key(title, "title_decision_update"):
            kind = "decision"
        elif _title_matches_key(title, "title_milestone"):
            kind = "milestone_reminder"
        elif _title_matches_key(title, "title_baseline"):
            kind = "baseline"
        elif _title_matches_key(title, "title_check_error"):
            kind = "check_error"
        else:
            kind = "update"
        return {
            "kind": kind,
            "title": title,
            "body": body_text,
            "paper_id": pid,
            "paper_title": lines[0].splitlines()[0] if lines else "",
            "venue": lines[0].splitlines()[1] if lines and len(lines[0].splitlines()) > 1 else "",
            "url": url or (f"https://openreview.net/forum?id={pid}" if pid else ""),
            "route": f"/papers/{pid}" if pid else "/",
            "severity": severity,
            "fields": fields,
            "timestamp": time.time(),
            **({"lang": normalize_locale(envelope_lang)} if envelope_lang else {}),
        }

    text = str(message or "").strip()
    first_line = text.splitlines()[0] if text else "OpenReview Tracker"
    urls = re.findall(r"https://openreview\.net/(?:forum\?id=|pdf\?id=)[A-Za-z0-9_-]+", text)
    url = urls[-1] if urls else ""
    pid_match = (
        re.search(r"forum\?id=([A-Za-z0-9_-]+)", url)
        or re.search(r"(?:论文|論文|Paper|논문|Beitrag)[：:]\s*([A-Za-z0-9_-]+)", text)
    )
    pid = pid_match.group(1) if pid_match else ""
    is_err = _title_matches_key(text, "title_check_error")
    is_ready = _title_matches_key(text, "title_baseline")
    severity = "error" if is_err else ("success" if is_ready else "info")
    kind = "mfa_required" if "2FA" in text else ("check_error" if is_err else "notice")
    return {
        "kind": kind,
        "title": first_line[:120],
        "body": text,
        "paper_id": pid,
        "paper_title": "",
        "venue": "",
        "url": url or (f"https://openreview.net/forum?id={pid}" if pid else ""),
        "route": "/settings" if kind == "mfa_required" else (f"/papers/{pid}" if pid else "/"),
        "severity": severity,
        "fields": [],
        "timestamp": time.time(),
    }


def make_test_message(channel_name: str = "", *, lang: str | None = None) -> str:
    """Build a localized test notification message encoded compatibly with all channels."""
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    card_obj = test_card(lang=norm_lang)
    body = (
        t["test_channel_body_named"].format(name=channel_name)
        if channel_name
        else t["test_channel_body_plain"]
    )
    event = {
        "kind": "test",
        "lang": norm_lang,
        "title": t["title_test_channel"],
        "body": body,
        "paper_id": "",
        "paper_title": "Sample Paper (Test Notification)",
        "venue": "OpenReview Tracker",
        "url": "https://openreview.net",
        "route": "/settings",
        "severity": "info",
        "fields": [
            {"name": t["test_field_reviewer"], "value": "4 → 6 (↑ 2)"},
            {"name": t["test_field_avg"], "value": t["test_field_avg_val"]},
        ],
        "timestamp": time.time(),
    }
    return json.dumps(
        {"kind": "feishu_card_v2", "lang": norm_lang, "card": card_obj, "event": event},
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Channel payload builders (pure & unit-testable)
# ---------------------------------------------------------------------------

def build_feishu_payload(message: str | dict[str, Any], secret: str = "", *, now: float | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"msg_type": "interactive", "card": decode_card(message)}
    if secret:
        timestamp = str(int(time.time() if now is None else now))
        key = f"{timestamp}\n{secret}".encode("utf-8")
        sign = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode("ascii")
        payload.update(timestamp=timestamp, sign=sign)
    return payload


def build_email_message(event: dict[str, Any], cfg: dict[str, Any]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = event["title"].replace("\r", " ").replace("\n", " ")[:200]
    msg["From"] = cfg["from_addr"]
    msg["To"] = ", ".join(cfg["to_addrs"])

    plain_parts = [event["title"], "=" * min(40, max(12, len(event["title"]))), ""]
    if event.get("body"):
        plain_parts.append(event["body"])
    for field in event.get("fields") or []:
        plain_parts.append(f"\n[{field['name']}]\n{field['value']}")
    if event.get("url"):
        plain_parts.append(f"\nOpenReview: {event['url']}")
    plain_text = "\n".join(plain_parts).strip()
    msg.set_content(plain_text)

    escaped_title = html.escape(event["title"])
    escaped_body = html.escape(event.get("body") or "").replace("\n", "<br>")
    field_html = "".join(
        f"<div style='margin:10px 0;padding:10px;background:#f8fafc;border-radius:6px'>"
        f"<strong>{html.escape(f['name'])}</strong><br>{html.escape(f['value']).replace(chr(10), '<br>')}</div>"
        for f in (event.get("fields") or [])
    )
    link_label = notification_copy(event.get("lang"))["link_view_openreview"]
    link_html = (
        f"<p style='margin-top:16px'><a href='{html.escape(event['url'], quote=True)}' "
        f"style='display:inline-block;padding:8px 14px;background:#2563eb;color:#fff;text-decoration:none;border-radius:6px'>"
        f"{html.escape(link_label)}</a></p>"
        if event.get("url")
        else ""
    )
    html_body = (
        "<!doctype html><html><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;color:#0f172a;line-height:1.6'>"
        f"<h2 style='margin:0 0 12px'>{escaped_title}</h2>"
        f"<div>{escaped_body}</div>"
        f"{field_html}"
        f"{link_html}"
        "<hr style='border:none;border-top:1px solid #e2e8f0;margin:20px 0'>"
        "<p style='font-size:12px;color:#64748b'>OpenReview Tracker</p>"
        "</body></html>"
    )
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_telegram_payload(event: dict[str, Any], chat_id: str) -> dict[str, Any]:
    parts = [f"<b>{html.escape(event['title'])}</b>"]
    if event.get("body"):
        parts.append(html.escape(event["body"]))
    for field in event.get("fields") or []:
        parts.append(f"<b>{html.escape(field['name'])}</b>\n{html.escape(field['value'])}")
    if event.get("url"):
        safe_url = html.escape(event["url"], quote=True)
        parts.append(f"<a href=\"{safe_url}\">OpenReview</a>")
    text = "\n\n".join(parts)
    if len(text) > 3900:
        text = text[:3900] + "…"
    return {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def build_discord_payload(event: dict[str, Any]) -> dict[str, Any]:
    color = SEVERITY_COLORS.get(event.get("severity", "info"), SEVERITY_COLORS["info"])
    embed: dict[str, Any] = {
        "title": event["title"][:256],
        "description": (event.get("body") or "")[:3800],
        "color": color,
        "timestamp": datetime.fromtimestamp(event.get("timestamp") or time.time(), timezone.utc).isoformat(),
        "footer": {"text": "OpenReview Tracker"},
    }
    if event.get("url"):
        embed["url"] = event["url"]
    fields = [
        {"name": str(f["name"])[:256], "value": str(f["value"])[:1024], "inline": True}
        for f in (event.get("fields") or [])[:10]
        if f.get("name") and f.get("value")
    ]
    if fields:
        embed["fields"] = fields
    return {"embeds": [embed]}


def build_slack_payload(event: dict[str, Any]) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": event["title"][:150], "emoji": True},
        }
    ]
    if event.get("body"):
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": event["body"][:2900]},
        })
    fields = event.get("fields") or []
    if fields:
        blocks.append({
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*{f['name'][:80]}*\n{f['value'][:500]}"}
                for f in fields[:10]
            ],
        })
    if event.get("url"):
        link_label = notification_copy(event.get("lang"))["link_view_openreview"]
        blocks.append({"type": "divider"})
        blocks.append({
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"<{event['url']}|{link_label}> · OpenReview Tracker"}
            ],
        })
    return {"text": event["title"], "blocks": blocks}


def sign_dingtalk_url(webhook_url: str, secret: str, *, now: float | None = None) -> str:
    if not secret:
        return webhook_url
    timestamp = str(int((time.time() if now is None else now) * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    sign = base64.b64encode(hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()).decode("ascii")
    parsed = urlparse(webhook_url)
    query_items = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in {"timestamp", "sign"}]
    query_items.extend([("timestamp", timestamp), ("sign", sign)])
    return urlunparse(parsed._replace(query=urlencode(query_items)))


def build_dingtalk_payload(event: dict[str, Any]) -> dict[str, Any]:
    lines = [f"### {event['title']}", ""]
    if event.get("body"):
        lines.append(event["body"])
    for field in event.get("fields") or []:
        lines.append(f"\n**{field['name']}**\n{field['value']}")
    if event.get("url"):
        link_label = notification_copy(event.get("lang"))["link_view_openreview"]
        lines.append(f"\n[{link_label}]({event['url']})")
    text = "\n".join(lines)[:4000]
    return {"msgtype": "markdown", "markdown": {"title": event["title"][:120], "text": text}}


def build_wecom_payload(event: dict[str, Any]) -> dict[str, Any]:
    lines = [f"### {event['title']}"]
    if event.get("body"):
        lines.append(event["body"])
    for field in event.get("fields") or []:
        lines.append(f"> **{field['name']}**\n> " + field["value"].replace("\n", "\n> "))
    if event.get("url"):
        link_label = notification_copy(event.get("lang"))["link_view_openreview"]
        lines.append(f"[{link_label}]({event['url']})")
    content = "\n\n".join(lines)[:3800]
    return {"msgtype": "markdown", "markdown": {"content": content}}


def build_bark_payload(event: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    body = event.get("body") or event["title"]
    if event.get("fields"):
        extra = "\n".join(f"{f['name']}: {f['value']}" for f in event["fields"][:4])
        body = f"{body}\n{extra}".strip()
    payload: dict[str, Any] = {
        "device_key": cfg["device_key"],
        "title": event["title"][:120],
        "body": body[:2000],
    }
    if cfg.get("group"):
        payload["group"] = cfg["group"]
    if event.get("url"):
        payload["url"] = event["url"]
    return payload


def build_webhook_payload(event: dict[str, Any], secret: str = "", *, now: float | None = None) -> tuple[bytes, dict[str, str]]:
    ts = int(time.time() if now is None else now)
    body_obj = {
        "source": "openreview-tracker",
        "event": event["kind"],
        "severity": event.get("severity", "info"),
        "title": event["title"],
        "body": event.get("body", ""),
        "paper_id": event.get("paper_id", ""),
        "paper_title": event.get("paper_title", ""),
        "venue": event.get("venue", ""),
        "url": event.get("url", ""),
        "fields": event.get("fields") or [],
        "timestamp": ts,
    }
    raw_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "OpenReview-Tracker/2.0",
        "X-OpenReview-Tracker-Event": event["kind"],
        "X-OpenReview-Tracker-Timestamp": str(ts),
    }
    if secret:
        digest = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
        headers["X-OpenReview-Tracker-Signature"] = f"sha256={digest}"
    return raw_bytes, headers


# ---------------------------------------------------------------------------
# Transport helpers & channel dispatch
# ---------------------------------------------------------------------------

def _http_post_json(
    url: str,
    body_bytes: bytes,
    *,
    headers: dict[str, str] | None = None,
    channel_type: str,
    timeout: int = HTTP_TIMEOUT,
    urlopen_fn=None,
    verify_dns: bool = True,
) -> tuple[int, bytes]:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if verify_dns:
        _verify_resolved_public_ip(host, port)
    req_headers = {"Content-Type": "application/json", "User-Agent": "OpenReview-Tracker/2.0"}
    if headers:
        req_headers.update(headers)
    req = Request(url, data=body_bytes, headers=req_headers, method="POST")
    opener = urlopen_fn or urlopen
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            return int(status), resp.read()
    except HTTPError as exc:
        raise NotificationDeliveryError(
            "http_error",
            f"{channel_type} endpoint returned HTTP {exc.code}",
            channel_type=channel_type,
            http_status=exc.code,
        ) from None
    except URLError:
        raise NotificationDeliveryError(
            "network_error",
            f"{channel_type} transport failed",
            channel_type=channel_type,
        ) from None
    except TimeoutError:
        raise NotificationDeliveryError(
            "timeout",
            f"{channel_type} request timed out",
            channel_type=channel_type,
        ) from None
    except NotificationDeliveryError:
        raise
    except Exception:
        raise NotificationDeliveryError(
            "transport_error",
            f"{channel_type} transport failed",
            channel_type=channel_type,
        ) from None


def send_channel(
    channel: dict[str, Any],
    message: str | dict[str, Any],
    *,
    urlopen_fn=None,
    smtp_ssl_cls=smtplib.SMTP_SSL,
    smtp_cls=smtplib.SMTP,
    verify_dns: bool = True,
    now: float | None = None,
) -> None:
    """Deliver a notification through the specified channel with safe timeout and redacted errors."""
    ctype = channel.get("type", "")
    cfg = channel.get("config") or {}
    event = extract_event_from_message(message)

    if ctype == "feishu":
        webhook = validate_public_url(
            cfg.get("webhook", ""),
            allowed_hosts={"open.feishu.cn", "open.larksuite.com"},
            required_path_prefix="/open-apis/bot/v2/hook/",
            label="飞书 Webhook",
        )
        payload = build_feishu_payload(message, cfg.get("secret", ""), now=now)
        _, raw = _http_post_json(
            webhook,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="feishu",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NotificationDeliveryError("invalid_response", "Feishu returned invalid JSON", channel_type="feishu") from None
        code = result.get("code", result.get("StatusCode"))
        if code != 0:
            raise NotificationDeliveryError("api_rejected", f"Feishu rejected message (code={code})", channel_type="feishu")
        return

    if ctype == "email":
        host = validate_public_hostname(cfg.get("host", ""), label="SMTP 服务器")
        port = int(cfg.get("port", 465))
        if verify_dns:
            _verify_resolved_public_ip(host, port)
        msg = build_email_message(event, cfg)
        ctx = ssl.create_default_context()
        try:
            if cfg.get("use_ssl", True):
                with smtp_ssl_cls(host, port, timeout=SMTP_TIMEOUT, context=ctx) as client:
                    if cfg.get("username") and cfg.get("password"):
                        client.login(cfg["username"], cfg["password"])
                    client.send_message(msg)
            else:
                with smtp_cls(host, port, timeout=SMTP_TIMEOUT) as client:
                    client.ehlo()
                    if client.has_extn("starttls"):
                        client.starttls(context=ctx)
                        client.ehlo()
                    if cfg.get("username") and cfg.get("password"):
                        client.login(cfg["username"], cfg["password"])
                    client.send_message(msg)
        except smtplib.SMTPAuthenticationError:
            raise NotificationDeliveryError("auth_error", "SMTP authentication failed", channel_type="email") from None
        except TimeoutError:
            raise NotificationDeliveryError("timeout", "SMTP request timed out", channel_type="email") from None
        except NotificationDeliveryError:
            raise
        except Exception:
            raise NotificationDeliveryError("transport_error", "SMTP delivery failed", channel_type="email") from None
        return

    if ctype == "telegram":
        bot_token = str(cfg.get("bot_token") or "").strip()
        chat_id = str(cfg.get("chat_id") or "").strip()
        if not bot_token or not chat_id:
            raise NotificationDeliveryError("config_error", "Telegram bot token or chat_id missing", channel_type="telegram")
        url = f"https://api.telegram.org/bot{quote(bot_token, safe=':')}/sendMessage"
        payload = build_telegram_payload(event, chat_id)
        _, raw = _http_post_json(
            url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="telegram",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NotificationDeliveryError("invalid_response", "Telegram returned invalid JSON", channel_type="telegram") from None
        if not result.get("ok"):
            code = result.get("error_code", "unknown")
            raise NotificationDeliveryError("api_rejected", f"Telegram rejected message (code={code})", channel_type="telegram")
        return

    if ctype == "discord":
        webhook_url = validate_public_url(
            cfg.get("webhook_url", ""),
            allowed_hosts={"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"},
            required_path_prefix="/api/webhooks/",
            label="Discord Webhook",
        )
        payload = build_discord_payload(event)
        status, _ = _http_post_json(
            webhook_url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="discord",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        if not (200 <= status < 300):
            raise NotificationDeliveryError("http_error", f"Discord returned HTTP {status}", channel_type="discord", http_status=status)
        return

    if ctype == "slack":
        webhook_url = validate_public_url(
            cfg.get("webhook_url", ""),
            allowed_hosts={"hooks.slack.com", "hooks.gov.slack.com"},
            required_path_prefix="/services/",
            label="Slack Webhook",
        )
        payload = build_slack_payload(event)
        status, raw = _http_post_json(
            webhook_url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="slack",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        if not (200 <= status < 300):
            raise NotificationDeliveryError("http_error", f"Slack returned HTTP {status}", channel_type="slack", http_status=status)
        text = raw.decode("utf-8", errors="ignore").strip().lower()
        if text and text != "ok":
            raise NotificationDeliveryError("api_rejected", "Slack rejected message", channel_type="slack")
        return

    if ctype == "dingtalk":
        webhook_url = validate_public_url(
            cfg.get("webhook_url", ""),
            allowed_hosts={"oapi.dingtalk.com"},
            required_path_prefix="/robot/send",
            label="钉钉 Webhook",
        )
        signed_url = sign_dingtalk_url(webhook_url, cfg.get("secret", ""), now=now)
        payload = build_dingtalk_payload(event)
        _, raw = _http_post_json(
            signed_url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="dingtalk",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NotificationDeliveryError("invalid_response", "DingTalk returned invalid JSON", channel_type="dingtalk") from None
        if result.get("errcode") != 0:
            raise NotificationDeliveryError(
                "api_rejected",
                f"DingTalk rejected message (errcode={result.get('errcode')})",
                channel_type="dingtalk",
            )
        return

    if ctype == "wecom":
        webhook_url = validate_public_url(
            cfg.get("webhook_url", ""),
            allowed_hosts={"qyapi.weixin.qq.com"},
            required_path_prefix="/cgi-bin/webhook/send",
            label="企业微信 Webhook",
        )
        payload = build_wecom_payload(event)
        _, raw = _http_post_json(
            webhook_url,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="wecom",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NotificationDeliveryError("invalid_response", "WeCom returned invalid JSON", channel_type="wecom") from None
        if result.get("errcode") != 0:
            raise NotificationDeliveryError(
                "api_rejected",
                f"WeCom rejected message (errcode={result.get('errcode')})",
                channel_type="wecom",
            )
        return

    if ctype == "bark":
        server_url = validate_public_url(cfg.get("server_url") or "https://api.day.app", label="Bark 服务器地址").rstrip("/")
        payload = build_bark_payload(event, cfg)
        _, raw = _http_post_json(
            f"{server_url}/push",
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            channel_type="bark",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NotificationDeliveryError("invalid_response", "Bark returned invalid JSON", channel_type="bark") from None
        if result.get("code") not in {200, 0}:
            raise NotificationDeliveryError(
                "api_rejected",
                f"Bark rejected message (code={result.get('code')})",
                channel_type="bark",
            )
        return

    if ctype == "webhook":
        url = validate_public_url(cfg.get("url", ""), label="Webhook URL")
        raw_bytes, headers = build_webhook_payload(event, cfg.get("secret", ""), now=now)
        status, _ = _http_post_json(
            url,
            raw_bytes,
            headers=headers,
            channel_type="webhook",
            urlopen_fn=urlopen_fn,
            verify_dns=verify_dns,
        )
        if not (200 <= status < 300):
            raise NotificationDeliveryError("http_error", f"Webhook returned HTTP {status}", channel_type="webhook", http_status=status)
        return

    raise NotificationDeliveryError("config_error", f"Unsupported channel type: {ctype}", channel_type=ctype)


# ---------------------------------------------------------------------------
# Desktop Native Notification Event Queue (SQLite `desktop_events`)
# ---------------------------------------------------------------------------

def initialize_desktop_events(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS desktop_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at REAL NOT NULL,
            paper_id TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            route TEXT NOT NULL DEFAULT '/',
            lifecycle_id INTEGER NOT NULL DEFAULT 0,
            revoked INTEGER NOT NULL DEFAULT 0
        )"""
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(desktop_events)").fetchall()}
    for col, ddl in (
        ("lifecycle_id", "ALTER TABLE desktop_events ADD COLUMN lifecycle_id INTEGER NOT NULL DEFAULT 0"),
        ("revoked", "ALTER TABLE desktop_events ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in cols:
            try:
                db.execute(ddl)
            except Exception as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    db.commit()


def record_desktop_event(
    db,
    *,
    paper_id: str = "",
    kind: str = "update",
    title: str,
    body: str,
    route: str = "/",
    lifecycle_id: int = 0,
    created_at: float | None = None,
    commit: bool = False,
) -> int:
    """Append a desktop event and retain only the latest DESKTOP_EVENTS_LIMIT rows."""
    ts = float(time.time() if created_at is None else created_at)
    eff_lc = int(lifecycle_id) if lifecycle_id and int(lifecycle_id) > 0 else 0
    try:
        cur = db.execute(
            "INSERT INTO desktop_events(created_at, paper_id, kind, title, body, route, lifecycle_id, revoked) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (ts, str(paper_id or ""), str(kind or "update"), str(title)[:240], str(body)[:1200], str(route or "/"), eff_lc),
        )
    except Exception:
        cur = db.execute(
            "INSERT INTO desktop_events(created_at, paper_id, kind, title, body, route) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, str(paper_id or ""), str(kind or "update"), str(title)[:240], str(body)[:1200], str(route or "/")),
        )
    event_id = int(cur.lastrowid)
    db.execute(
        "DELETE FROM desktop_events WHERE id NOT IN (SELECT id FROM desktop_events ORDER BY id DESC LIMIT ?)",
        (DESKTOP_EVENTS_LIMIT,),
    )
    if commit:
        db.commit()
    return event_id


def record_desktop_event_from_message(
    db,
    message: str | dict[str, Any],
    *,
    paper_id: str = "",
    kind: str = "",
    route: str = "",
    lifecycle_id: int = 0,
    created_at: float | None = None,
    commit: bool = False,
) -> int:
    event = extract_event_from_message(message)
    pid = paper_id or event.get("paper_id") or ""
    ev_kind = kind or event.get("kind") or "update"
    ev_route = route or event.get("route") or (f"/papers/{pid}" if pid else "/")
    return record_desktop_event(
        db,
        paper_id=pid,
        kind=ev_kind,
        title=event["title"],
        body=event["body"] or event["title"],
        route=ev_route,
        lifecycle_id=lifecycle_id,
        created_at=created_at,
        commit=commit,
    )


def fetch_desktop_events(db, *, since_id: int = 0, limit: int = 50) -> dict[str, Any]:
    """Read deliverable desktop events and confirmable cursor inside one atomic SQLite read snapshot.

    - Never falls back to unfiltered queries on DB errors (revoked/inactive/paused events cannot leak).
    - Separates `next_cursor` (safe confirmable cursor: stops at last returned row when page is full
      and strictly before `min_paused_id` when a reversible Tx1 delete is pending) from `high_watermark`
      (table MAX(id), used only on initial startup bootstrap).
    """
    capped_limit = max(1, min(int(limit), DESKTOP_EVENTS_LIMIT))
    since = max(0, int(since_id))
    started_tx = not bool(getattr(db, "in_transaction", False))
    if started_tx:
        db.execute("BEGIN")
    try:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "desktop_events" not in tables:
            return {
                "events": [],
                "latest_event_id": since,
                "next_cursor": since,
                "bootstrap_cursor": 0,
                "high_watermark": 0,
            }
        latest_row = db.execute("SELECT COALESCE(MAX(id), 0) FROM desktop_events").fetchone()
        high_watermark = int(latest_row[0]) if latest_row else 0

        has_pending_table = "pending_paper_deletes" in tables
        has_sync_meta = "paper_sync_meta" in tables

        min_paused_id: int | None = None
        min_paused_id_all: int | None = None
        if has_pending_table:
            paused_row = db.execute(
                """SELECT MIN(e.id)
                   FROM desktop_events e
                   WHERE e.id > ?
                     AND COALESCE(e.revoked, 0) = 0
                     AND e.paper_id != ''
                     AND EXISTS (SELECT 1 FROM pending_paper_deletes p WHERE p.paper = e.paper_id)""",
                (since,),
            ).fetchone()
            if paused_row and paused_row[0] is not None:
                min_paused_id = int(paused_row[0])
            paused_all_row = db.execute(
                """SELECT MIN(e.id)
                   FROM desktop_events e
                   WHERE COALESCE(e.revoked, 0) = 0
                     AND e.paper_id != ''
                     AND EXISTS (SELECT 1 FROM pending_paper_deletes p WHERE p.paper = e.paper_id)""",
            ).fetchone()
            if paused_all_row and paused_all_row[0] is not None:
                min_paused_id_all = int(paused_all_row[0])

        where_parts = ["e.id > ?", "COALESCE(e.revoked, 0) = 0"]
        params: list[Any] = [since]
        if min_paused_id is not None:
            where_parts.append("e.id < ?")
            params.append(min_paused_id)
        if has_sync_meta:
            where_parts.append(
                "(e.paper_id = '' OR NOT EXISTS (SELECT 1 FROM paper_sync_meta m WHERE m.paper = e.paper_id) "
                "OR EXISTS (SELECT 1 FROM paper_sync_meta m WHERE m.paper = e.paper_id AND m.active = 1 "
                "AND (COALESCE(e.lifecycle_id, 0) = 0 OR e.lifecycle_id = m.lifecycle_id)))"
            )
        sql = (
            "SELECT e.id, e.created_at, e.paper_id, e.kind, e.title, e.body, e.route, COALESCE(e.lifecycle_id, 0) "
            "FROM desktop_events e "
            f"WHERE {' AND '.join(where_parts)} "
            "ORDER BY e.id ASC LIMIT ?"
        )
        params.append(capped_limit)
        rows = db.execute(sql, tuple(params)).fetchall()
    finally:
        if started_tx and getattr(db, "in_transaction", False):
            try:
                db.rollback()
            except Exception:
                pass

    events = [
        {
            "id": int(r[0]),
            "created_at": float(r[1]),
            "paper_id": r[2],
            "kind": r[3],
            "title": r[4],
            "body": r[5],
            "route": r[6],
            "lifecycle_id": int(r[7] or 0),
        }
        for r in rows
    ]
    if len(events) >= capped_limit:
        # Page filled: advance confirmable cursor ONLY to the last returned row (never skip remaining rows).
        next_cursor = max(since, events[-1]["id"])
    elif min_paused_id is not None:
        # Reversible Tx1 pending delete barrier: never cross min_paused_id.
        last_ev = events[-1]["id"] if events else since
        next_cursor = max(since, last_ev, min_paused_id - 1)
    else:
        # All deliverable rows returned and zero paused events in this consistent snapshot:
        # safe to advance past permanently revoked/deleted rows up to high_watermark.
        next_cursor = max(since, high_watermark)
    bootstrap_cursor = max(0, min_paused_id_all - 1) if min_paused_id_all is not None else high_watermark
    return {
        "events": events,
        "latest_event_id": next_cursor,
        "next_cursor": next_cursor,
        "bootstrap_cursor": bootstrap_cursor,
        "high_watermark": high_watermark,
    }


class ManagedSettingsMissingError(FileNotFoundError):
    """Raised in managed mode when settings.enc does not currently exist on disk."""


def load_runtime_channels(
    *,
    raise_on_error: bool = False,
    raise_on_missing: bool = False,
) -> list[dict[str, Any]]:
    """Load enabled notification channels from MONITOR_SETTINGS_DIR or legacy env vars.

    In managed mode (MONITOR_SETTINGS_DIR set), NEVER fall back to startup FEISHU_WEBHOOK_URL env var
    when settings.enc cannot be read or decrypted.
    """
    directory = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
    if directory:
        try:
            from .monitor_accounts import read_settings_payload
            data, sig = read_settings_payload(directory, strict=True)
            if sig is None:
                if raise_on_missing:
                    raise ManagedSettingsMissingError(f"Managed settings.enc missing in {directory}")
                return []
            if not isinstance(data, dict):
                raise ValueError("Invalid settings payload")
            raw_cfg = data.get("config")
            if raw_cfg is not None and not isinstance(raw_cfg, dict):
                raise ValueError("Invalid settings config")
            cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
            return get_enabled_channels(cfg)
        except ManagedSettingsMissingError:
            raise
        except Exception:
            if raise_on_error:
                raise
            return []
    webhook = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if webhook:
        return [{
            "id": DEFAULT_FEISHU_CHANNEL_ID,
            "type": "feishu",
            "name": "飞书机器人",
            "enabled": True,
            "config": {"webhook": webhook, "secret": os.getenv("FEISHU_SECRET", "")},
        }]
    return []
