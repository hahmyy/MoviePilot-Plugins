from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
from datetime import datetime
from enum import Enum
from typing import Any

from fastapi import Request

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
except Exception:  # pragma: no cover - 运行期由 _build_service_account_jwt 报错
    hashes = None
    serialization = None
    padding = None

from app.plugins import _PluginBase
from app.sdk.config import settings
from app.schemas.types import EventType, NotificationType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.network import AsyncRequestUtils


PUSH_HTTP_TIMEOUT = 15


def _push_http_options() -> dict:
    """把宿主代理与超时统一传给推送 HTTP 客户端，避免网络不可达时长时间挂起。"""
    return {"timeout": PUSH_HTTP_TIMEOUT, "proxies": getattr(settings, "PROXY", None)}


def _coerce_str(value: Any) -> str:
    """把任意事件值转成可推送的字符串。"""
    if value is None:
        return ""
    if isinstance(value, Enum):
        value = value.value
    return str(value).strip()

def _mask_token(token: Any) -> str:
    """把目标 Alias 脱敏后用于页面展示。"""
    value = _coerce_str(token)
    if not value:
        return "未配置"
    if len(value) <= 6:
        return value[0] + "***"
    return value[:4] + "***" + value[-2:]

def _now_str() -> str:
    """返回本地时间字符串。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _default_stats() -> dict:
    """推送统计的默认结构。"""
    return {
        "push_total": 0,
        "push_success": 0,
        "push_failure": 0,
        "test_calls": 0,
        "notice_total": 0,
        "last_push_time": "",
        "last_push_ok": None,
        "last_push_message": "",
        "last_test_time": "",
        "last_test_code": 0,
        "last_test_message": "",
    }


def _truncate(value: Any, limit: int = 60) -> str:
    """截断长文本，避免仪表盘行过长。"""
    text = _coerce_str(value)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _append_history(history: Any, entry: dict, limit: int = 20) -> list:
    """把新记录插入历史并只保留最近 limit 条。"""
    items = [item for item in history if isinstance(item, dict)] if isinstance(history, list) else []
    items.insert(0, entry)
    return items[:limit]


def _trim_receipts(cache: dict, limit: int | None = None) -> dict:
    """回执缓存只留最近 limit 条，避免插件数据越滚越大。

    默认值在调用时取 RECEIPT_CACHE_LIMIT（常量定义在本函数之后，不能写在默认参数里）。
    """
    size = RECEIPT_CACHE_LIMIT if limit is None else limit
    items = [(key, value) for key, value in cache.items() if isinstance(value, dict)]
    items.sort(key=lambda pair: int(pair[1].get("at") or 0), reverse=True)
    return {key: value for key, value in items[:size]}


INSTALL_IDENTITY_KEY = "install_identity"
BOUND_DEVICES_KEY = "bound_devices"
MAX_BOUND_DEVICES = 20


def _new_install_identity() -> dict:
    """生成站点级安装标识。

    install_id 用于页面展示与中转路由，install_secret 供后续中转鉴权预留，
    不在页面或接口响应中明文出现。
    """
    return {
        "install_id": "mp_{}".format(secrets.token_hex(4)),
        "install_secret": secrets.token_urlsafe(24),
        "created_at": _now_str(),
    }


def _coerce_bool(value: Any, default: bool = True) -> bool:
    """把配置/接口里的布尔值统一成 bool，缺省按 default。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off"):
            return False
    return default


def _device_status_text(device: dict) -> str:
    """设备状态的中文描述，页面与接口共用。"""
    status = _coerce_str(device.get("status")) or "active"
    if status == "invalid":
        return "已失效"
    if not _coerce_bool(device.get("notify_enabled"), True):
        return "通知已关闭"
    return "通知已开启"


def _device_public(device: dict) -> dict:
    """设备对外视图：Push Token 必须脱敏，不返回原始值。"""
    if not isinstance(device, dict):
        return {}
    return {
        "device_id": _coerce_str(device.get("device_id")),
        "name": _coerce_str(device.get("name")) or "未命名设备",
        "user_name": _coerce_str(device.get("user_name"))
        or _coerce_str(device.get("user_id"))
        or "-",
        "masked_token": _mask_token(device.get("push_token")),
        "status": _coerce_str(device.get("status")) or "active",
        "status_text": _device_status_text(device),
        "notify_enabled": _coerce_bool(device.get("notify_enabled"), True),
        "created_at": _coerce_str(device.get("created_at")),
        "last_push_at": _coerce_str(device.get("last_push_at")),
        "last_message": _coerce_str(device.get("last_message")),
        "last_ok": device.get("last_ok"),
    }


def _token_claims(request: Any) -> dict:
    """从 Bearer 令牌读取用户声明。

    宿主已通过 auth=bear 完成验签，这里只做 payload 解码取 sub/username，
    不重复校验签名，也不信任请求体里的用户字段。
    """
    try:
        header = request.headers.get("authorization") or ""
        if not header.lower().startswith("bearer "):
            return {}
        parts = header[7:].strip().split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _is_token_invalid(message: str) -> bool:
    """判断失败信息是否表示 Push Token 已失效（华为 80300007）。"""
    text = _coerce_str(message)
    return "80300007" in text or "全部无效" in text or "都无效" in text


def _event_data_to_dict(data: Any) -> dict:
    """把广播事件携带的数据统一成字典，兼容 dict / Pydantic / 旧对象。"""
    if isinstance(data, dict):
        return data
    if hasattr(data, "model_dump") and callable(data.model_dump):
        return data.model_dump(mode="python") or {}
    if hasattr(data, "to_dict") and callable(data.to_dict):
        return data.to_dict() or {}
    if hasattr(data, "__dict__"):
        return dict(data.__dict__)
    return {}


def _build_extras(
    event_data: dict, title: str = "", text: str = "", msgtype: str = ""
) -> dict:
    """构建推送附加字段契约（极光 extras 与华为 clickAction.data 共用）。

    固定字段：page / title / text / msgtype / channel / source / userid / ts；
    type 为兼容旧版别名，值与 msgtype 一致。text 截断到 300 字，避免超出
    华为 4096 字节消息体限制。
    """
    data = event_data if isinstance(event_data, dict) else {}
    raw_title = _coerce_str(title) or _coerce_str(data.get("title"))
    raw_text = _coerce_str(text) or _coerce_str(data.get("text"))
    type_name = (
        _coerce_str(msgtype)
        or _notification_type_name(data.get("type"))
        or _coerce_str(data.get("msgtype"))
    )
    extras: dict[str, Any] = {
        "page": "system-message",
        "title": _truncate(raw_title, MAX_EXTRAS_TITLE_LENGTH),
        "text": _truncate(raw_text, MAX_EXTRAS_TEXT_LENGTH),
        "ts": int(time.time()),
    }
    if type_name:
        extras["msgtype"] = type_name
        extras["type"] = type_name
    for key in ("channel", "source", "userid"):
        value = _coerce_str(data.get(key))
        if value:
            extras[key] = value
    return extras


NOTIFICATION_TYPE_FALLBACK = [
    ("Download", "资源下载"),
    ("Organize", "整理入库"),
    ("Subscribe", "订阅"),
    ("SiteMessage", "站点消息"),
    ("MediaServer", "媒体服务器通知"),
    ("Manual", "手动处理通知"),
    ("Plugin", "插件消息"),
]


def _notification_type_options() -> list:
    """枚举宿主消息类型，供配置页多选；宿主枚举缺失时用内置清单兜底。"""
    options = []
    seen = set()
    try:
        for item in NotificationType:
            options.append({"title": item.value, "value": item.name})
            seen.add(item.name)
    except Exception:  # noqa: BLE001
        options = []
    for name, title in NOTIFICATION_TYPE_FALLBACK:
        if name not in seen:
            options.append({"title": title, "value": name})
    return options


def _notification_type_name(value: Any) -> str:
    """把事件里的消息类型统一成 NotificationType 的成员名。"""
    if value is None:
        return ""
    name = getattr(value, "name", "")
    if name:
        return str(name)
    text = _coerce_str(value)
    for item in NotificationType:
        if text in (item.name, item.value):
            return item.name
    return ""


# 华为 Push Kit v3 直连（服务账号 JWT / PS256）
# 以下常量与请求结构依据华为官方文档核对（2026-09）：
# - 基于服务账号生成鉴权令牌：PS256 JWT，claims aud/iss/iat/exp
# - 推送场景化消息：POST /v3/{projectId}/messages:send，Header push-type: 0
# - 请求体：payload.notification{category,title,body} + target.token + pushOptions
HUAWEI_PUSH_URL_TEMPLATE = "https://push-api.cloud.huawei.com/v3/{project_id}/messages:send"
HUAWEI_DEFAULT_TOKEN_URI = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"
HUAWEI_JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
HUAWEI_SUCCESS_CODE = "80000000"
# 内置中转：所有推送统一走这里，用户无需配置渠道与服务端凭据
GATEWAY_BASE_URL = "https://push.hahp.cn"
GATEWAY_MESSAGES_URL = GATEWAY_BASE_URL + "/v1/messages/"
# 历史消息里的送达回执：批量查本站点自己发出去的消息，网关按 install 隔离
GATEWAY_MESSAGES_STATUS_URL = GATEWAY_BASE_URL + "/v1/messages/status/"
RECEIPTS_KEY = "push_receipts"
RECEIPT_CACHE_LIMIT = 60
RECEIPT_REFRESH_DELAYS = (4, 16, 45)
MAX_EXTRAS_TITLE_LENGTH = 120
MAX_EXTRAS_TEXT_LENGTH = 300
MAX_HUAWEI_BODY_LENGTH = 1000


# 华为 Push Kit 业务错误码与 HTTP 状态码的可读化说明（依据官方响应参数文档整理）
HUAWEI_ERROR_HINTS = {
    "80100000": "部分 Token 发送成功（单设备推送一般视为失败）：请检查 Push Token 是否属于当前 projectId、是否申请了 push-type 场景权益、Token 是否有效。",
    "80100001": "请求参数部分错误：请检查 projectId、target.token 与请求体字段。",
    "80100003": "消息结构体错误：请检查 payload.notification 的 category/title/body 等字段。",
    "80100004": "消息过期时间非法：请检查 pushOptions.ttl。",
    "80100022": "消息携带图片未通过风控验签：请检查图片地址与图片风控配置。",
    "80200001": "认证错误：请检查服务账号 JSON（key_id/sub_account/private_key）与 Authorization 是否正确。",
    "80200005": "JWT Token 过期：插件会自动刷新后重试；若持续出现请检查服务器时间。",
    "80300002": "当前应用无权限下发推送消息：请在 AGC 开通 Push Kit 以及对应的场景权益。",
    "80300007": "所有 Push Token 都无效：请在 App 重新获取 Push Token，并确认应用属于当前 projectId 的项目。",
    "80300008": "消息体超过 4096 Bytes：请缩短通知标题或正文。",
    "80300010": "Token 数量超过系统默认上限。",
    "80300029": "测试消息流量受限：请降低测试频率后重试。",
    "80300030": "测试消息单次携带的 Token 数量超过上限。",
    "80300036": "JWT 有效期超过 1 天：插件按 1 小时生成，若出现请检查服务账号配置。",
    "80300037": "应用存在违规处罚，暂时无法发送推送消息。",
    "81000001": "华为推送服务内部错误：请稍后重试。",
}

HUAWEI_HTTP_HINTS = {
    400: "请求参数错误，请结合业务错误码排查",
    401: "鉴权失败，请检查 Authorization 与服务账号配置",
    403: "没有访问权限，请检查 AGC 项目与应用配置",
    404: "接口地址或 projectId 不存在，请检查 project_id 配置",
    429: "请求被限流，请降低发送频率后重试",
    500: "华为推送服务内部错误，请稍后重试",
    502: "网关连接异常，请稍后重试",
    503: "服务限流，请降低发送频率后重试",
}


def _huawei_error_detail(code: str, status: int, message: str) -> str:
    """把华为业务错误码转换为可读的中文说明。"""
    detail = _truncate(message or "推送失败", 160)
    if code == "80100000":
        try:
            payload = json.loads(message or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        if isinstance(payload, dict):
            success = payload.get("success", "-")
            failure = payload.get("failure", "-")
            illegal = payload.get("illegalTokens")
            reasons = ",".join(sorted(illegal.keys())) if isinstance(illegal, dict) else ""
            detail = "部分 Token 发送成功（成功 {} / 失败 {}{}）".format(
                success, failure, "；原因：" + reasons if reasons else ""
            )
    hint = HUAWEI_ERROR_HINTS.get(code) or HUAWEI_HTTP_HINTS.get(int(status or 0)) or ""
    if hint:
        return "{}；建议：{}".format(detail, hint)
    return detail
HUAWEI_CATEGORIES = [
    "IM",
    "VOIP",
    "MISS_CALL",
    "SUBSCRIPTION",
    "TRAVEL",
    "HEALTH",
    "WORK",
    "ACCOUNT",
    "EXPRESS",
    "FINANCE",
    "DEVICE_REMINDER",
    "MAIL",
    "PLAY_VOICE",
    "MARKETING",
]


def _b64url(data: bytes) -> str:
    """JWT 使用的无填充 Base64URL 编码。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _parse_service_account(raw: Any):
    """解析服务账号 JSON，成功返回 dict，否则返回 None。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None
    return None


def _mask_service_account(account: Any) -> str:
    """服务账号脱敏描述，仅展示非敏感标识。"""
    if not isinstance(account, dict):
        return "未配置"
    sub = _truncate(account.get("sub_account"), 12) or "-"
    key_id = _truncate(account.get("key_id"), 12) or "-"
    return "sub_account={} key_id={}".format(sub, key_id)


def _build_service_account_jwt(account: dict, now: int = None) -> str:
    """按华为官方文档生成服务账号鉴权 JWT（PS256）。"""
    if hashes is None or serialization is None or padding is None:
        raise RuntimeError("缺少 cryptography 依赖，无法生成华为服务账号令牌")
    if not isinstance(account, dict):
        raise ValueError("未配置华为服务账号 JSON")
    key_id = _coerce_str(account.get("key_id"))
    sub_account = _coerce_str(account.get("sub_account"))
    private_key = account.get("private_key")
    if not key_id or not sub_account or not private_key:
        raise ValueError("服务账号 JSON 缺少 key_id / sub_account / private_key")
    issued_at = int(now if now is not None else time.time())
    token_uri = _coerce_str(account.get("token_uri")) or HUAWEI_DEFAULT_TOKEN_URI
    header = {"kid": key_id, "typ": "JWT", "alg": "PS256"}
    claims = {
        "aud": token_uri,
        "iss": sub_account,
        "iat": issued_at,
        "exp": issued_at + 3600,
    }
    signing_input = "{}.{}".format(
        _b64url(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")),
        _b64url(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode("utf-8")),
    )
    key = serialization.load_pem_private_key(str(private_key).encode("utf-8"), password=None)
    signature = key.sign(
        signing_input.encode("ascii"),
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=hashes.SHA256().digest_size,
        ),
        hashes.SHA256(),
    )
    return "{}.{}".format(signing_input, _b64url(signature))


def _build_huawei_payload(
    title: str, text: str, category: str, push_token: str, data: dict = None
) -> dict:
    """按官方 v3 场景化消息结构拼装通知体；点击数据放 clickAction.data。"""
    title = _coerce_str(title) or "MoviePilot"
    body = _coerce_str(text) or title
    category = _coerce_str(category) if _coerce_str(category) in HUAWEI_CATEGORIES else "MARKETING"
    extras = data if isinstance(data, dict) else {}
    return {
        "payload": {
            "notification": {
                "category": category,
                "title": title,
                "body": body,
                "clickAction": {"actionType": 0, "data": extras},
            }
        },
        "target": {"token": [push_token]},
        "pushOptions": {"testMessage": False, "ttl": 86400},
    }


def _parse_huawei_response(status: int, body: Any) -> tuple:
    """解析华为响应，返回 (是否成功, 结果描述)。"""
    body = body if isinstance(body, dict) else {}
    code = _coerce_str(body.get("code")) or str(status or "")
    message = _coerce_str(body.get("msg")) or _coerce_str(body.get("message")) or "推送失败"
    request_id = _coerce_str(body.get("requestId"))
    if int(status or 0) < 400 and code == HUAWEI_SUCCESS_CODE:
        return True, "推送成功，requestId={}".format(request_id or "-")
    detail = _huawei_error_detail(code, status, message)
    text = "推送失败（{}）：{}".format(code or status or "-", detail)
    if request_id:
        text += "（requestId={}）".format(request_id)
    return False, text


def _compose_notification(title: str, text: str, extras: dict) -> dict:
    """按极光 v3 结构拼装多平台通知体，保证 extras 在通用与各平台节点都下发。"""
    title = _coerce_str(title)
    text = _coerce_str(text)
    extras = extras if isinstance(extras, dict) else {}
    alert = text or title
    android = {"alert": alert, "extras": extras}
    hmos = {"alert": alert, "category": "IM", "extras": extras}
    if title:
        android["title"] = title
        hmos["title"] = title
    return {
        "alert": alert,
        "extras": extras,
        "android": android,
        "ios": {
            "alert": "{}\n{}".format(title, text) if title and text else alert,
            "extras": extras,
        },
        "hmos": hmos,
    }


class MoviePilotAppPush(_PluginBase):
    """把 MoviePilot 通知推送到鸿蒙/Android/iOS 客户端（系统级推送）。

    设计约定：
    - 插件 ID 必须为 MoviePilotAppPush（App 端据此渲染专用配置页并调用 /run 测试接口）。
    - App Push Token 即极光 Alias，App 端点“应用”后写入设备。
    - 服务端凭据 appkey / mastersecret 只在服务端配置，不下发、不打印。
    """

    plugin_name = "MP tool推送"
    plugin_desc = "将 MoviePilot 通知推送到鸿蒙/Android/iOS 客户端（系统级推送）。"
    plugin_icon = "MoviePilotAppPush.png"
    plugin_version = "1.0.23"
    plugin_author = "hahmyy"
    author_url = "https://github.com/hahmyy"
    plugin_config_prefix = "moviepilotapppush_"
    plugin_order = 50
    auth_level = 1

    JPUSH_PUSH_URL = "https://api.jpush.cn/v3/push"
    TEST_TITLE = "App 推送测试"
    TEST_TEXT = "这是一条来自 MoviePilot 的测试通知"

    _enabled = False
    _token = ""
    _appkey = ""
    _mastersecret = ""
    _msgtypes = []
    _onlyonce = False
    _test_title = ""
    _test_text = ""
    _channel = "jpush"
    _appid = ""
    _project_id = ""
    _hw_category = "MARKETING"
    _hw_service_account = None
    _hw_token = ""
    _hw_token_mode = ""
    _hw_token_key = ""
    _hw_token_expire_at = 0.0
    _install_id = ""
    _install_secret = ""

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def init_plugin(self, config: dict | None = None) -> None:
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._token = str(config.get("token") or "").strip()
        self._appkey = str(config.get("appkey") or "").strip()
        self._mastersecret = str(config.get("mastersecret") or "").strip()
        self._msgtypes = list(config.get("msgtypes") or [])
        self._onlyonce = bool(config.get("onlyonce"))
        self._test_title = str(config.get("testtitle") or "").strip()
        self._test_text = str(config.get("testtext") or "").strip()
        # 所有推送统一走内置中转：忽略历史配置里的 channel（旧值 jpush/huawei 不再直连），
        # 否则老站点会继续拿本地服务账号直连华为，出现 80200001 之类的认证错误。
        self._channel = "gateway"
        self._appid = str(config.get("appid") or "").strip()
        self._project_id = str(config.get("project_id") or "").strip()
        self._hw_category = str(config.get("huawei_category") or "MARKETING").strip() or "MARKETING"
        sanitize_account = False
        raw_account = config.get("service_account_json")
        if isinstance(raw_account, str) and raw_account.strip():
            account = _parse_service_account(raw_account)
            if account:
                self._hw_service_account = account
                self._store_service_account(account)
                sanitize_account = True
            else:
                logger.error("MoviePilotAppPush 华为服务账号 JSON 解析失败（内容不记录）")
                self._hw_service_account = None
        else:
            stored = self._read_data("huawei_service_account")
            self._hw_service_account = stored if isinstance(stored, dict) else None
        self._hw_token = ""
        self._hw_token_mode = ""
        self._hw_token_key = ""
        self._hw_token_expire_at = 0.0
        self._ensure_install_identity()
        if sanitize_account:
            try:
                self.update_config(self._current_config())
            except Exception as exc:  # noqa: BLE001
                logger.debug("MoviePilotAppPush 清洗服务账号配置失败: {}".format(exc))
        if self._onlyonce:
            self._onlyonce = False
            try:
                self.update_config(self._current_config())
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"MoviePilotAppPush 重置测试开关失败: {exc}")
            self._send_test_now()

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self) -> None:
        # 停用/重载时取消还没跑完的回执查询任务
        tasks = getattr(self, "_receipt_task_set", None)
        if tasks:
            for task in list(tasks):
                task.cancel()
            tasks.clear()

    # ------------------------------------------------------------------ #
    # 页面与配置
    # ------------------------------------------------------------------ #
    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return []

    def _current_config(self) -> dict:
        """导出当前配置，供保存与重置测试开关使用。"""
        return {
            "enabled": self._enabled,
            "token": self._token,
            "appkey": self._appkey,
            "mastersecret": self._mastersecret,
            "msgtypes": list(self._msgtypes or []),
            "testtitle": self._test_title,
            "testtext": self._test_text,
            "onlyonce": self._onlyonce,
            "channel": self._channel,
            "appid": self._appid,
            "project_id": self._project_id,
            "service_account_json": "",
            "huawei_category": self._hw_category,
        }

    async def _send_test_async(self) -> None:
        """按自定义内容立即发送一条测试通知。"""
        title = self._test_title or self.TEST_TITLE
        text = self._test_text or self.TEST_TEXT
        extras = _build_extras({}, title, text)
        msg_ids: list[str] = []
        ok, message = await self._push(title, text, extras=extras, collect=msg_ids)
        await self._record_event(
            "测试", title, text, {"code": 0 if ok else 1, "msg": message}, True, msg_ids
        )
        self._schedule_receipt_refresh(msg_ids)

    def _send_test_now(self) -> None:
        """在同步的 init_plugin 中执行或调度一次测试发送。"""
        coro = self._send_test_async()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
        else:
            loop.create_task(coro)

    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """配置页只留开关、消息类型与测试内容：推送统一走华为官方推送。"""
        bound = len(self._load_devices())
        content = [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "density": "compact",
                    "class": "mb-2",
                    "text": (
                        "推送统一走华为官方推送服务（HarmonyOS Push Kit），无需填写渠道、"
                        "AppKey 或任何服务端凭据。设备在 App「设置 → 通知」开启后自动绑定，"
                        "当前已绑定 {} 台（安装 ID：{}）。"
                    ).format(bound, self._install_id or "-"),
                },
            },
            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}},
            {
                "component": "VSelect",
                "props": {
                    "multiple": True,
                    "chips": True,
                    "clearable": True,
                    "model": "msgtypes",
                    "label": "推送哪些通知（不选则全部推送）",
                    "items": _notification_type_options(),
                },
            },
            {
                "component": "VTextField",
                "props": {"model": "testtitle", "label": "测试标题（留空用默认）"},
            },
            {
                "component": "VTextarea",
                "props": {
                    "model": "testtext",
                    "label": "测试内容（留空用默认）",
                    "rows": 2,
                    "auto-grow": True,
                },
            },
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "density": "compact",
                    "class": "mt-2",
                    "text": "测试已移到插件详情页：点击「发送测试推送」按钮即可测试，不需要保存后再测。",
                },
            },
        ]
        return [{"component": "VForm", "content": content}], {
            "enabled": False,
            "msgtypes": [],
            "testtitle": "",
            "testtext": "",
            "onlyonce": False,
        }

    def get_page(self) -> list[dict]:
        """插件详情页：设备绑定、一键测试、成功率/失败率环形仪表与最近消息。"""
        return (
            self._build_device_card()
            + self._build_last_test_card()
            + [self._build_test_action_card()]
            + self._build_dashboard_elements()
        )

    def _build_device_card(self) -> list[dict]:
        """详情页设备卡片：展示哪几台设备会收到通知，并提供删除入口。"""
        devices = self._load_devices()
        enabled = len([item for item in devices if _device_status_text(item) == "通知已开启"])
        rows = []
        for device in devices:
            line = "{} · {} · {} · 最近：{}".format(
                _truncate(device.get("name"), 16) or "未命名设备",
                _coerce_str(device.get("user_name")) or "-",
                _device_status_text(device),
                _coerce_str(device.get("last_push_at")) or "尚未推送",
            )
            rows.append(
                {
                    "component": "div",
                    "props": {"class": "d-flex align-center justify-space-between py-1"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "text-body-2"},
                            "text": line,
                        },
                        {
                            "component": "VBtn",
                            "props": {
                                "size": "small",
                                "color": "error",
                                "variant": "text",
                                "prepend-icon": "mdi-delete",
                            },
                            "text": "删除",
                            "events": {
                                "click": {
                                    "api": "/plugin/MoviePilotAppPush/device/remove",
                                    "method": "GET",
                                    "params": {
                                        "device_id": _coerce_str(device.get("device_id"))
                                    },
                                }
                            },
                        },
                    ],
                }
            )
        if not rows:
            rows.append(
                {
                    "component": "div",
                    "props": {"class": "text-body-2 text-medium-emphasis py-2"},
                    "text": "暂无绑定设备：打开 App → 我的 → 设置 → 通知，开启后本机会出现在这里。",
                }
            )
        return [
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mt-2"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "text-subtitle-1 font-weight-bold pb-1"},
                        "text": "已绑定设备（{} 台，通知开启 {} 台）".format(
                            len(devices), enabled
                        ),
                    },
                    {
                        "component": "VCardText",
                        "props": {"class": "py-2"},
                        "content": [
                            {
                                "component": "div",
                                "props": {
                                    "class": "text-caption text-medium-emphasis mb-2"
                                },
                                "text": "安装 ID：{}".format(self._install_id or "-"),
                            }
                        ]
                        + rows,
                    },
                ],
            }
        ]

    def _build_test_action_card(self) -> dict:
        """详情页一键测试卡片：直接调用固定 /run 接口，无需先保存。"""
        ready, ready_message = self._channel_ready()
        if not ready:
            return {
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "class": "mt-2",
                    "text": "暂不可测试：{}".format(ready_message),
                },
            }
        return {
            "component": "VCard",
            "props": {"variant": "tonal", "class": "mt-2"},
            "content": [
                {
                    "component": "VCardTitle",
                    "props": {"class": "text-subtitle-1 font-weight-bold pb-1"},
                    "text": "一键测试（无需保存）",
                },
                {
                    "component": "VCardText",
                    "props": {"class": "py-2"},
                    "content": [
                        {
                            "component": "div",
                            "props": {"class": "text-body-2 mb-3"},
                            "text": "点击按钮立即调用 /api/v1/plugin/MoviePilotAppPush/run，使用配置页已保存的测试标题与内容，完成后本页统计会自动刷新。",
                        },
                        {
                            "component": "VBtn",
                            "props": {
                                "color": "primary",
                                "variant": "tonal",
                                "prepend-icon": "mdi-send",
                                "block": True,
                            },
                            "text": "发送测试推送",
                            "events": {
                                "click": {
                                    "api": "/plugin/MoviePilotAppPush/run",
                                    "method": "GET",
                                    "params": {
                                        "title": self._test_title or self.TEST_TITLE,
                                        "text": self._test_text or self.TEST_TEXT,
                                    },
                                }
                            },
                        },
                    ],
                },
            ],
        }

    @staticmethod
    def _rate_values(stats: dict) -> tuple:
        """计算成功率、失败率（百分比）与总尝试次数。"""
        success = int(stats.get("push_success") or 0)
        failure = int(stats.get("push_failure") or 0)
        attempts = success + failure
        if attempts <= 0:
            return 0.0, 0.0, 0
        return success * 100.0 / attempts, failure * 100.0 / attempts, attempts

    @staticmethod
    def _rate_ring(title: str, rate: float, color: str, subtitle: str) -> dict:
        """构建环形仪表盘卡片（VProgressCircular）。"""
        return {
            "component": "VCol",
            "props": {"cols": 12, "sm": 6},
            "content": [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "h-100"},
                    "content": [
                        {
                            "component": "VCardText",
                            "props": {"class": "d-flex flex-column align-center justify-center py-4"},
                            "content": [
                                {
                                    "component": "VProgressCircular",
                                    "props": {
                                        "model-value": round(max(0.0, min(100.0, rate)), 1),
                                        "size": 120,
                                        "width": 12,
                                        "color": color,
                                    },
                                    "text": "{:.0f}%".format(rate),
                                },
                                {
                                    "component": "div",
                                    "props": {"class": "text-subtitle-2 mt-3"},
                                    "text": title,
                                },
                                {
                                    "component": "div",
                                    "props": {"class": "text-caption text-medium-emphasis"},
                                    "text": subtitle,
                                },
                            ],
                        }
                    ],
                }
            ],
        }

    def _build_last_test_card(self) -> list[dict]:
        """构建最近一次测试结果卡片。"""
        result = self._read_data("last_test_result")
        if not isinstance(result, dict) or not result:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "variant": "tonal",
                        "class": "mt-2",
                        "text": "暂无测试记录，请在配置页点击「发送测试消息」",
                    },
                }
            ]
        success = result.get("code") == 0
        lines = [
            "测试时间：{}".format(result.get("time") or "-"),
            "推送目标：{}".format(result.get("token") or "未配置"),
            "返回结果：{}".format(result.get("msg") or "-"),
        ]
        return [
            {
                "component": "VCard",
                "props": {
                    "variant": "tonal",
                    "color": "success" if success else "error",
                    "class": "mt-2",
                },
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "text-subtitle-1 font-weight-bold pb-1"},
                        "text": "最近一次测试结果：{}".format("成功" if success else "失败"),
                    },
                    {
                        "component": "VCardText",
                        "props": {"class": "py-2"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 py-1"},
                                "text": line,
                            }
                            for line in lines
                        ],
                    },
                ],
            }
        ]
    # ------------------------------------------------------------------ #
    # 仪表盘：调用次数、连接状态与历史消息
    # ------------------------------------------------------------------ #
    def _build_dashboard_elements(self) -> list[dict]:
        """构建仪表盘与详情页共用的统计元素。"""
        stats = self._load_stats()
        history = self._read_data("push_history")
        if not isinstance(history, list):
            history = []
        success_rate, failure_rate, attempts = self._rate_values(stats)
        return [
            self._dashboard_status_alert(stats),
            {
                "component": "VRow",
                "props": {"class": "mt-1"},
                "content": [
                    self._rate_ring(
                        "成功率",
                        success_rate,
                        "success",
                        "成功 {} / 共 {} 次".format(stats.get("push_success", 0), attempts)
                        if attempts else "暂无推送记录",
                    ),
                    self._rate_ring(
                        "失败率",
                        failure_rate,
                        "error",
                        "失败 {} / 共 {} 次".format(stats.get("push_failure", 0), attempts)
                        if attempts else "暂无推送记录",
                    ),
                ],
            },
            {
                "component": "VRow",
                "content": [
                    self._dashboard_stat_card(
                        "调用次数",
                        str(stats["push_total"]),
                        "mdi-send",
                        "primary",
                        "测试 {} · 通知 {}".format(stats["test_calls"], stats["notice_total"]),
                    ),
                    self._dashboard_stat_card(
                        "成功",
                        str(stats["push_success"]),
                        "mdi-check-circle",
                        "success",
                        "最近 {}".format(stats["last_push_time"] or "-"),
                    ),
                    self._dashboard_stat_card(
                        "失败",
                        str(stats["push_failure"]),
                        "mdi-alert-circle",
                        "error" if stats["push_failure"] else "success",
                        stats["last_push_message"] or "暂无失败记录",
                    ),
                    self._dashboard_stat_card(
                        "最近测试",
                        stats["last_test_time"] or "暂无",
                        "mdi-test-tube",
                        "info",
                        "code {} · {}".format(stats["last_test_code"], stats["last_test_message"] or "-"),
                    ),
                ],
            },
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mt-3"},
                "content": [
                    {
                        "component": "VCardTitle",
                        "props": {"class": "text-subtitle-1 font-weight-bold pb-1"},
                        "text": "历史消息（最近 {} 条）".format(len(history)),
                    },
                    {
                        "component": "VCardText",
                        "props": {"class": "py-2"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 py-1"},
                                "text": line,
                            }
                            for line in self._history_lines(history)
                        ],
                    },
                ],
            },
        ]

    def get_dashboard_meta(self) -> list[dict[str, str]]:
        """声明仪表盘入口，供宿主仪表盘列表展示。"""
        return [{"key": "moviepilotapppush_dashboard", "name": "App 推送统计"}]

    def get_dashboard(self, key: str | None = None, **kwargs):
        """返回插件仪表盘：调用统计、连接状态与最近消息。"""
        elements = self._build_dashboard_elements()
        cols = {"cols": 12, "md": 6}
        attrs = {
            "refresh": 30,
            "border": True,
            "title": "App 推送统计",
            "subtitle": "调用次数、连接状态与最近消息",
        }
        return cols, attrs, elements

    def _dashboard_status_alert(self, stats: dict) -> dict:
        ready, ready_message = self._channel_ready()
        configured = bool(self._enabled and ready)
        channel_name = {
            "gateway": "官方推送",
            "huawei": "华为 Push Kit",
        }.get(self._channel, "官方推送")
        if not self._enabled:
            alert_type = "warning"
            text = "未就绪：插件未启用"
        elif not configured:
            alert_type = "warning"
            text = "未就绪（{}）：{}".format(channel_name, ready_message)
        elif stats.get("last_push_ok") is True:
            alert_type = "success"
            text = "连接正常：最近一次推送成功（{}）".format(stats.get("last_push_time") or "-")
        elif stats.get("last_push_ok") is False:
            alert_type = "error"
            text = "连接异常：最近一次推送失败（{}）：{}".format(
                stats.get("last_push_time") or "-",
                stats.get("last_push_message") or "-",
            )
        else:
            alert_type = "info"
            text = "暂无推送记录，连接状态待验证"
        return {
            "component": "VAlert",
            "props": {
                "type": alert_type,
                "variant": "tonal",
                "density": "compact",
                "class": "mb-3",
            },
            "text": text,
        }

    @staticmethod
    def _dashboard_stat_card(label: str, value: str, icon: str, color: str, subtitle: str = "") -> dict:
        return {
            "component": "VCol",
            "props": {"cols": 12, "sm": 6, "md": 3},
            "content": [
                {
                    "component": "VCard",
                    "props": {"variant": "tonal", "class": "h-100"},
                    "content": [
                        {
                            "component": "VCardText",
                            "props": {"class": "d-flex align-center ga-3"},
                            "content": [
                                {
                                    "component": "div",
                                    "props": {"class": "flex-grow-1", "style": "min-width: 0;"},
                                    "content": [
                                        {
                                            "component": "span",
                                            "props": {"class": "text-caption text-medium-emphasis text-truncate d-block"},
                                            "text": label,
                                        },
                                        {
                                            "component": "div",
                                            "props": {"class": "text-h6 text-truncate"},
                                            "text": value,
                                        },
                                        {
                                            "component": "span",
                                            "props": {"class": "text-caption text-medium-emphasis text-truncate d-block"},
                                            "text": subtitle or "-",
                                        },
                                    ],
                                },
                                {
                                    "component": "VIcon",
                                    "props": {"color": color, "size": "28", "class": "flex-shrink-0"},
                                    "text": icon,
                                },
                            ],
                        }
                    ],
                }
            ],
        }

    # ------------------------------------------------------------------ #
    # 送达回执：只查本站点自己发出去的消息（网关按 install_id 隔离）
    # ------------------------------------------------------------------ #
    def _receipt_cache(self) -> dict:
        data = self._read_data(RECEIPTS_KEY)
        return data if isinstance(data, dict) else {}

    def _receipt_tasks(self) -> set:
        tasks = getattr(self, "_receipt_task_set", None)
        if tasks is None:
            tasks = set()
            self._receipt_task_set = tasks
        return tasks

    def _schedule_receipt_refresh(self, msg_ids: list[str]) -> None:
        """推送刚发出时预约几次回执查询（华为送达回执通常几秒到几十秒才到）。"""
        ids = [mid for mid in (msg_ids or []) if mid]
        if not ids:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("MoviePilotAppPush 没有事件循环，跳过回执刷新")
            return
        task = loop.create_task(self._refresh_receipts_later(ids))
        tasks = self._receipt_tasks()
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _refresh_receipts_later(self, ids: list[str]) -> None:
        for delay in RECEIPT_REFRESH_DELAYS:
            await asyncio.sleep(delay)
            try:
                if await self._refresh_receipts(ids):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("MoviePilotAppPush 查询回执失败: {}".format(exc))

    async def _refresh_receipts(self, ids: list[str]) -> bool:
        """拉一次批量状态并写进本地缓存；返回是否已全部到终态。"""
        items = await self._fetch_receipts(ids)
        if items is None:
            return False
        cache = self._receipt_cache()
        pending = 0
        for mid in ids:
            item = items.get(mid)
            if not isinstance(item, dict):
                continue
            status = _coerce_str(item.get("status"))
            cache[mid] = {
                "status": status,
                "label": _coerce_str(item.get("label")),
                "receipt_code": int(item.get("receipt_code") or -1),
                "level": _coerce_str(item.get("level")),
                "at": int(time.time()),
            }
            if status in ("queued", "sent"):
                pending += 1
        await self._write_data(RECEIPTS_KEY, _trim_receipts(cache))
        return pending == 0

    async def _fetch_receipts(self, ids: list[str]) -> dict | None:
        if not self._install_secret or not self._install_id:
            return None
        payload = {"install_id": self._install_id, "ids": list(ids)[:50]}
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer {}".format(self._install_secret),
            "X-Install-Id": self._install_id,
        }
        try:
            response = await AsyncRequestUtils(**_push_http_options()).post(
                GATEWAY_MESSAGES_STATUS_URL, json=payload, headers=headers, raise_exception=True
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("MoviePilotAppPush 回执接口异常: {}".format(exc))
            return None
        if response is None:
            return None
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            return None
        items = body.get("items") if isinstance(body, dict) else None
        return items if isinstance(items, dict) else None

    def _receipt_suffix(self, item: dict) -> str:
        """把一条历史消息的多台设备回执合成一句话：已送达 2/2 / 送达 1/2 · 失败 1。"""
        ids = item.get("msg_ids")
        if not isinstance(ids, list) or not ids:
            return ""
        cache = self._receipt_cache()
        ids = [mid for mid in ids if _coerce_str(mid)]
        total = len(ids)
        if total == 0:
            return ""
        done = 0
        bad = 0
        labels = []
        for mid in ids:
            one = cache.get(_coerce_str(mid))
            if not isinstance(one, dict):
                labels.append("")
                continue
            label = _coerce_str(one.get("label"))
            labels.append(label)
            status = _coerce_str(one.get("status"))
            try:
                rcode = int(one.get("receipt_code"))
            except (TypeError, ValueError):
                rcode = -1
            if rcode == 0 or status == "delivered":
                done += 1
            elif rcode > 0 or status in ("failed", "expired"):
                bad += 1
        known = [label for label in labels if label]
        # 全部设备同一个回执码时直接显示它的含义（已送达 / 用户关闭通知 / Token 无效…）
        if len(known) == total and len(set(known)) == 1:
            return " · {}".format(known[0]) if total == 1 else " · {}（{} 台）".format(known[0], total)
        if not known:
            return " · 待回执"
        if done == total:
            return " · 已送达 {}/{}".format(done, total)
        if bad == total:
            return " · 全部未送达（{}）".format(total)
        return " · 送达 {}/{}".format(done, total)

    def _history_lines(self, history: list) -> list:
        if not history:
            return ["暂无历史消息"]
        lines = []
        for item in history[:10]:
            if not isinstance(item, dict):
                continue
            lines.append(
                "[{}] {} · {} · {} · {}：{}{}".format(
                    item.get("time") or "-",
                    "华为" if item.get("channel") == "huawei" else "官方推送",
                    item.get("kind") or "推送",
                    "成功" if item.get("ok") else "失败",
                    _truncate(item.get("title") or "-", 20),
                    _truncate(item.get("summary") or item.get("message") or "-", 60),
                    self._receipt_suffix(item),
                )
            )
        return lines or ["暂无历史消息"]

    # ------------------------------------------------------------------ #
    # API：App 配置页“测试”按钮调用
    # 最终路径：/api/v1/plugin/MoviePilotAppPush/run
    # ------------------------------------------------------------------ #
    def get_api(self) -> list[dict[str, Any]]:
        return [
            {
                "path": "/run",
                "endpoint": self.run,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "发送一条测试推送",
                "description": "App 配置页「测试」按钮调用。向已绑定设备推送一条测试通知。",
            },
            {
                "path": "/device/bind",
                "endpoint": self.device_bind,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "绑定一台设备",
                "description": "App 开启通知后调用，登记 device_id、华为 Push Token 与设备名。",
            },
            {
                "path": "/device/unbind",
                "endpoint": self.device_unbind,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "解除设备绑定",
            },
            {
                "path": "/device/notify",
                "endpoint": self.device_notify,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "开关单台设备的通知",
            },
            {
                "path": "/device/list",
                "endpoint": self.device_list,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "已绑定设备列表",
            },
            {
                "path": "/device/remove",
                "endpoint": self.device_remove,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "删除绑定设备（插件详情页按钮调用）",
            },
        ]

    async def run(
        self, apikey: str | None = None, title: str | None = None, text: str | None = None
    ) -> dict[str, Any]:
        """测试接口：发送一条测试通知，并记录最近一次结果。

        `apikey` 只为兼容旧调用方保留，不再参与校验（接口本身要求登录态）。
        """
        try:
            send_title = _coerce_str(title) or self._test_title or self.TEST_TITLE
            send_text = _coerce_str(text) or self._test_text or self.TEST_TEXT
            result, attempted = await self._execute_test(title, text)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 测试接口执行异常: {type(exc).__name__}")
            return {"code": 1, "msg": "测试执行异常，请查看 MoviePilot 日志"}
        try:
            await self._record_event("测试", send_title, send_text, result, attempted)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 测试结果记录异常: {type(exc).__name__}")
        return result

    # ------------------------------------------------------------------ #
    # 设备绑定接口（App 设置页 / 插件详情页调用）
    # ------------------------------------------------------------------ #
    async def device_bind(self, request: Request) -> dict:
        """绑定设备：用户身份取自宿主已验签的 Bearer 令牌，不信任请求体。"""
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return {"code": 1, "msg": "请求体不是合法 JSON"}
        if not isinstance(payload, dict):
            return {"code": 1, "msg": "请求体格式不正确"}
        claims = _token_claims(request)
        user_id = _coerce_str(claims.get("sub"))
        user_name = _coerce_str(claims.get("username")) or user_id
        try:
            return self._bind_device(payload, user_id, user_name)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 绑定设备异常: {type(exc).__name__}")
            return {"code": 1, "msg": "绑定失败，请查看服务端日志"}

    async def device_unbind(self, request: Request) -> dict:
        """解除绑定：只删除本机 device_id 对应的记录。"""
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return {"code": 1, "msg": "请求体不是合法 JSON"}
        if not isinstance(payload, dict):
            return {"code": 1, "msg": "请求体格式不正确"}
        try:
            return self._remove_device(_coerce_str(payload.get("device_id")))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 解绑设备异常: {type(exc).__name__}")
            return {"code": 1, "msg": "解绑失败，请查看服务端日志"}

    async def device_notify(self, request: Request) -> dict:
        """开关单台设备的通知，供 App 设置页同步。"""
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return {"code": 1, "msg": "请求体不是合法 JSON"}
        if not isinstance(payload, dict):
            return {"code": 1, "msg": "请求体格式不正确"}
        try:
            return self._set_device_notify(
                _coerce_str(payload.get("device_id")),
                _coerce_bool(payload.get("notify_enabled"), True),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 更新通知开关异常: {type(exc).__name__}")
            return {"code": 1, "msg": "更新失败，请查看服务端日志"}

    async def device_list(self) -> dict:
        """返回已绑定设备（Push Token 脱敏）。"""
        devices = self._load_devices()
        return {
            "code": 0,
            "msg": "",
            "data": {
                "install_id": self._install_id,
                "devices": [_device_public(device) for device in devices],
            },
        }

    async def device_remove(self, device_id: str = "") -> dict:
        """详情页删除按钮：走 GET 查询参数，便于页面直接绑定点击事件。"""
        try:
            return self._remove_device(device_id)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 删除设备异常: {type(exc).__name__}")
            return {"code": 1, "msg": "删除失败，请查看服务端日志"}

    def _channel_ready(self) -> tuple[bool, str]:
        """检查当前渠道的最小可用配置。"""
        if self._channel == "gateway":
            if not self._install_secret:
                return False, "站点标识未初始化，请重新保存插件配置"
            if not self._active_devices():
                return False, "暂无绑定设备：请在 App「设置 → 通知」中开启"
            return True, ""
        if self._channel == "huawei":
            if not self._has_target():
                return False, "未绑定设备，且未配置华为 Push Token"
            account = self._hw_service_account
            project_id = self._project_id or (
                _coerce_str(account.get("project_id")) if isinstance(account, dict) else ""
            )
            if not project_id:
                return False, "未配置华为项目 ID（projectId）"
            if not isinstance(account, dict):
                return False, "未配置华为服务账号 JSON"
            return True, ""
        if not self._has_target():
            return False, "未绑定设备，且未配置 App Push Token"
        if not self._appkey or not self._mastersecret:
            return False, "未配置 JPush 服务端凭据"
        return True, ""

    async def _execute_test(
        self, title: str | None = None, text: str | None = None
    ):
        if not self._enabled:
            return {"code": 1, "msg": "插件未启用"}, False
        ready, ready_message = self._channel_ready()
        if not ready:
            return {"code": 1, "msg": ready_message}, False
        send_title = _coerce_str(title) or self._test_title or self.TEST_TITLE
        send_text = _coerce_str(text) or self._test_text or self.TEST_TEXT
        ok, message = await self._push(
            send_title, send_text, extras=_build_extras({}, send_title, send_text)
        )
        return {"code": 0 if ok else 1, "msg": message}, True


    def _read_data(self, key: str):
        """读插件数据，宿主数据层不可用时返回空。"""
        try:
            return self.get_data(key)
        except Exception:  # noqa: BLE001
            return None

    async def _write_data(self, key: str, value) -> None:
        """写插件数据，失败只记日志、不影响推送主流程。"""
        try:
            await self.async_save_data(key, value)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"MoviePilotAppPush 写入插件数据失败: {exc}")

    def _store_service_account(self, account: dict) -> None:
        """服务账号 JSON 只落到插件数据，避免出现在配置响应中。"""
        try:
            self.save_data("huawei_service_account", account)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"MoviePilotAppPush 保存华为服务账号失败: {exc}")

    # ------------------------------------------------------------------ #
    # 站点标识与绑定设备
    # ------------------------------------------------------------------ #
    def _ensure_install_identity(self) -> None:
        """首次启用时生成安装标识；之后每次加载沿用同一份。"""
        identity = self._read_data(INSTALL_IDENTITY_KEY)
        if isinstance(identity, dict) and _coerce_str(identity.get("install_id")):
            self._install_id = _coerce_str(identity.get("install_id"))
            self._install_secret = _coerce_str(identity.get("install_secret"))
            if not self._install_secret:
                self._install_secret = secrets.token_urlsafe(24)
                identity["install_secret"] = self._install_secret
                try:
                    self.save_data(INSTALL_IDENTITY_KEY, identity)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"MoviePilotAppPush 补写安装密钥失败: {exc}")
            return
        identity = _new_install_identity()
        self._install_id = identity["install_id"]
        self._install_secret = identity["install_secret"]
        try:
            self.save_data(INSTALL_IDENTITY_KEY, identity)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"MoviePilotAppPush 保存安装标识失败: {exc}")

    def _load_devices(self) -> list:
        """读取绑定设备；脏数据直接忽略，不影响推送。"""
        stored = self._read_data(BOUND_DEVICES_KEY)
        if not isinstance(stored, list):
            return []
        return [
            item
            for item in stored
            if isinstance(item, dict) and _coerce_str(item.get("device_id"))
        ]

    def _save_devices(self, devices: list) -> None:
        try:
            self.save_data(BOUND_DEVICES_KEY, devices[:MAX_BOUND_DEVICES])
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 保存绑定设备失败: {exc}")

    def _active_devices(self) -> list:
        """参与推送的设备：状态正常且通知开关为开。"""
        return [
            device
            for device in self._load_devices()
            if (_coerce_str(device.get("status")) or "active") == "active"
            and _coerce_bool(device.get("notify_enabled"), True)
        ]

    def _has_target(self) -> bool:
        """是否至少有一个可推送目标。"""
        if self._channel == "gateway":
            return bool(self._active_devices())
        return bool(self._active_devices()) or bool(self._token)

    def _bind_device(self, payload: dict, user_id: str, user_name: str) -> dict:
        """新增或更新一台绑定设备；同一 device_id 重复绑定只刷新信息。"""
        if not self._enabled:
            return {"code": 1, "msg": "插件未启用"}
        device_id = _coerce_str(payload.get("device_id"))
        push_token = _coerce_str(payload.get("push_token"))
        if not device_id or len(device_id) > 64:
            return {"code": 1, "msg": "device_id 缺失或过长"}
        if len(push_token) < 8 or len(push_token) > 2048:
            return {"code": 1, "msg": "Push Token 缺失或格式不正确"}

        devices = self._load_devices()
        record = None
        for item in devices:
            if _coerce_str(item.get("device_id")) == device_id:
                record = item
                break
        if record is None:
            if len(devices) >= MAX_BOUND_DEVICES:
                return {"code": 1, "msg": "绑定设备已达上限（{} 台）".format(MAX_BOUND_DEVICES)}
            record = {"device_id": device_id, "created_at": _now_str()}
            devices.append(record)

        now = _now_str()
        record.update(
            {
                "push_token": push_token,
                "name": _truncate(payload.get("device_name"), 40) or "未命名设备",
                "user_id": user_id,
                "user_name": user_name,
                "notify_enabled": _coerce_bool(payload.get("notify_enabled"), True),
                "status": "active",
                "updated_at": now,
            }
        )
        record.pop("invalid_at", None)
        self._save_devices(devices)
        logger.info(
            "MoviePilotAppPush 设备已绑定: {}（{}）".format(
                record.get("name"), device_id[:8]
            )
        )
        return {
            "code": 0,
            "msg": "已绑定",
            "data": {
                "device_id": device_id,
                "install_id": self._install_id,
                "user_name": user_name,
                "notify_enabled": record.get("notify_enabled"),
            },
        }

    def _remove_device(self, device_id: str) -> dict:
        """删除绑定设备：之后不再向该设备推送。"""
        target = _coerce_str(device_id)
        if not target:
            return {"code": 1, "msg": "缺少 device_id"}
        devices = self._load_devices()
        remain = [item for item in devices if _coerce_str(item.get("device_id")) != target]
        if len(remain) == len(devices):
            return {"code": 1, "msg": "设备不存在"}
        self._save_devices(remain)
        logger.info("MoviePilotAppPush 设备已删除: {}".format(target[:8]))
        return {"code": 0, "msg": "已删除"}

    def _set_device_notify(self, device_id: str, enabled: bool) -> dict:
        """开关单台设备的通知，不删除绑定关系。"""
        target = _coerce_str(device_id)
        if not target:
            return {"code": 1, "msg": "缺少 device_id"}
        devices = self._load_devices()
        for device in devices:
            if _coerce_str(device.get("device_id")) != target:
                continue
            device["notify_enabled"] = bool(enabled)
            device["updated_at"] = _now_str()
            if enabled and _coerce_str(device.get("status")) == "invalid":
                device["status"] = "active"
            self._save_devices(devices)
            return {"code": 0, "msg": "已开启" if enabled else "已关闭"}
        return {"code": 1, "msg": "设备不存在，请重新绑定"}

    def _update_device_result(self, device: dict, ok: bool, message: str) -> None:
        """回写单台设备的最近一次投递结果；连续失败或 Token 失效时标记不可用。"""
        now = _now_str()
        device["last_push_at"] = now
        device["last_ok"] = ok
        device["last_message"] = _truncate(message, 120)
        if ok:
            device["fail_count"] = 0
            device["last_ok_at"] = now
            return
        count = int(device.get("fail_count") or 0) + 1
        device["fail_count"] = count
        if _is_token_invalid(message) or count >= 5:
            device["status"] = "invalid"
            device["invalid_at"] = now

    def _load_stats(self) -> dict:
        data = _default_stats()
        stored = self._read_data("push_stats")
        if isinstance(stored, dict):
            for key in data:
                if key in stored:
                    data[key] = stored[key]
        return data

    async def _record_event(
        self,
        kind: str,
        title: str,
        text: str,
        result: dict,
        attempted: bool,
        msg_ids: list[str] | None = None,
    ) -> None:
        """记录一次测试或通知推送，更新统计与历史（带上网关分配的消息 ID）。"""
        stats = self._load_stats()
        now = _now_str()
        success = int(result.get("code") or 0) == 0
        if kind == "测试":
            stats["test_calls"] = int(stats.get("test_calls") or 0) + 1
            stats["last_test_time"] = now
            stats["last_test_code"] = int(result.get("code") or 0)
            stats["last_test_message"] = str(result.get("msg") or "")
        else:
            stats["notice_total"] = int(stats.get("notice_total") or 0) + 1
        if attempted:
            stats["push_total"] = int(stats.get("push_total") or 0) + 1
            stats["last_push_time"] = now
            stats["last_push_ok"] = success
            stats["last_push_message"] = str(result.get("msg") or "")
            if success:
                stats["push_success"] = int(stats.get("push_success") or 0) + 1
            else:
                stats["push_failure"] = int(stats.get("push_failure") or 0) + 1
        history = _append_history(
            self._read_data("push_history"),
            {
                "time": now,
                "kind": kind,
                "channel": self._channel,
                "title": _truncate(title, 40),
                "summary": _truncate(text, 80),
                "ok": success,
                "message": _truncate(result.get("msg"), 120),
                # 网关消息 ID：历史消息据此拉送达回执
                "msg_ids": list(msg_ids or [])[:10],
            },
        )
        await self._write_data("push_stats", stats)
        await self._write_data("push_history", history)
        if kind == "测试":
            await self._write_data(
                "last_test_result",
                {
                    "time": now,
                    "code": stats["last_test_code"],
                    "msg": stats["last_test_message"],
                    "token": (
                        _mask_token(self._token)
                        if self._token
                        else "{} 台已绑定设备".format(len(self._load_devices()))
                    ),
                },
            )

    # ------------------------------------------------------------------ #
    # 事件：转发服务端消息通知
    # 宿主 V3 eventmanager 对异步 handler 在主事件循环中 await（见
    # app/runtime/event/dispatch.py dispatch_broadcast），无需 create_task。
    # ------------------------------------------------------------------ #
    @eventmanager.register(EventType.NoticeMessage)
    async def _on_notice(self, event: Event) -> None:
        if not self._enabled or not self._has_target():
            return
        data = _event_data_to_dict(event.event_data)
        title = _coerce_str(data.get("title"))
        text = _coerce_str(data.get("text"))
        if not title and not text:
            return
        type_name = _notification_type_name(data.get("type"))
        if type_name and self._msgtypes and type_name not in self._msgtypes:
            logger.debug("MoviePilotAppPush 消息类型 {} 未开启转发，已跳过".format(type_name))
            return
        msg_ids: list[str] = []
        ok, message = await self._push(
            title, text, extras=_build_extras(data, title, text), collect=msg_ids
        )
        await self._record_event(
            "通知",
            title,
            text,
            {"code": 0 if ok else 1, "msg": message},
            True,
            msg_ids,
        )
        self._schedule_receipt_refresh(msg_ids)

    # ------------------------------------------------------------------ #
    # 极光推送 v3
    # ------------------------------------------------------------------ #
    async def _push(
        self,
        title: str,
        text: str,
        extras: dict | None = None,
        collect: list[str] | None = None,
    ) -> tuple[bool, str]:
        """按绑定设备分发推送；内置中转优先，旧渠道按设备回退。

        collect 传入列表时会把网关分配的消息 ID 追加进去，供之后拉送达回执。
        """
        if self._channel == "gateway":
            ok, message, msg_ids = await self._push_via_gateway(title, text, extras)
            if collect is not None:
                collect.extend(msg_ids)
            return ok, message
        devices = self._active_devices()
        if not devices:
            if not self._token:
                return False, "没有可推送的设备：请在 App 设置中开启通知，或配置 Push Token"
            return await self._push_target(self._token, title, text, extras)

        success = 0
        details = []
        for device in devices:
            token = _coerce_str(device.get("push_token"))
            if not token:
                continue
            ok, message = await self._push_target(token, title, text, extras)
            self._update_device_result(device, ok, message)
            if ok:
                success += 1
            details.append(
                "{}：{}".format(
                    _truncate(device.get("name"), 12) or "设备",
                    "成功" if ok else _truncate(message, 40),
                )
            )
        await self._write_data(BOUND_DEVICES_KEY, devices)
        summary = "；".join(details)
        if success > 0:
            return True, "{}/{} 台成功（{}）".format(success, len(devices), summary)
        return False, "全部失败（{}）".format(summary)

    async def _push_via_gateway(
        self, title: str, text: str, extras: dict | None = None
    ) -> tuple[bool, str, list[str]]:
        """逐台设备提交到内置中转，保留每台设备的最近投递结果与消息 ID。"""
        devices = self._active_devices()
        if not devices:
            return False, "没有可推送的设备：请在 App「设置 → 通知」中开启", []
        success = 0
        details = []
        msg_ids: list[str] = []
        for device in devices:
            ok, message, msg_id = await self._push_gateway(device, title, text, extras)
            if msg_id:
                msg_ids.append(msg_id)
            self._update_device_result(device, ok, message)
            if ok:
                success += 1
            details.append(
                "{}：{}".format(
                    _truncate(device.get("name"), 12) or "设备",
                    "成功" if ok else _truncate(message, 40),
                )
            )
        await self._write_data(BOUND_DEVICES_KEY, devices)
        summary = "；".join(details)
        if success > 0:
            return True, "{}/{} 台成功（{}）".format(success, len(devices), summary), msg_ids
        return False, "全部失败（{}）".format(summary), msg_ids

    async def _push_gateway(
        self, device: dict, title: str, text: str, extras: dict | None = None
    ) -> tuple[bool, str, str]:
        """把一条消息交给内置中转，由中转完成华为推送。返回 (是否受理, 说明, msg_id)。"""
        token = _coerce_str(device.get("push_token"))
        if not token:
            return False, "设备缺少 Push Token", ""
        if not self._install_secret:
            return False, "站点标识未初始化，请重新保存插件配置", ""
        category = self._hw_category if self._hw_category != "MARKETING" else "SUBSCRIPTION"
        payload = {
            "install_id": self._install_id,
            "device_id": _coerce_str(device.get("device_id")),
            "target": {"type": "token", "value": token},
            "notification": {
                "category": category,
                "title": _truncate(title, MAX_EXTRAS_TITLE_LENGTH) or "MoviePilot",
                "body": _truncate(text, MAX_HUAWEI_BODY_LENGTH)
                or _truncate(title, MAX_HUAWEI_BODY_LENGTH),
                "click": {"actionType": 0, "data": extras or {}},
            },
            "client_msg_id": "mp-{}-{}".format(self._install_id, int(time.time() * 1000)),
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer {}".format(self._install_secret),
            "X-Install-Id": self._install_id,
        }
        try:
            response = await AsyncRequestUtils(**_push_http_options()).post(
                GATEWAY_MESSAGES_URL, json=payload, headers=headers, raise_exception=True
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 中转请求异常: {exc}")
            return False, "中转请求异常: {}".format(exc), ""
        if response is None:
            return False, "中转无响应（网络不可达或超时）", ""
        status = int(getattr(response, "status_code", 0) or 0)
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        code = body.get("code")
        message = _coerce_str(body.get("msg")) or _coerce_str(body.get("message"))
        # 网关回的是 message_id，留着用于之后拉送达回执
        msg_id = _coerce_str(body.get("message_id")) or _coerce_str(body.get("id"))
        if status < 400 and (code is None or str(code) in ("0", "200", "202")):
            return True, "已受理" + ("（{}）".format(message) if message else ""), msg_id
        return False, "中转返回失败（{}）：{}".format(
            code if code is not None else status, message or "无详细信息"
        ), msg_id

    async def _push_target(
        self, target: str, title: str, text: str, extras: dict | None = None
    ) -> tuple[bool, str]:
        """按渠道向单个目标（华为 Push Token 或极光 Alias）投递。"""
        if not _coerce_str(target):
            return False, "推送目标为空"
        if self._channel == "huawei":
            return await self._push_huawei(title, text, extras, target=target)
        return await self._push_jpush(title, text, extras, alias=target)

    async def _push_huawei(
        self, title: str, text: str, extras: dict | None = None, target: str | None = None
    ) -> tuple[bool, str]:
        """华为 Push Kit v3 直连推送。"""
        push_token = _coerce_str(target) or self._token
        if not push_token:
            return False, "未配置华为 Push Token"
        account = self._hw_service_account
        project_id = self._project_id or (
            _coerce_str(account.get("project_id")) if isinstance(account, dict) else ""
        )
        if not project_id:
            return False, "未配置华为项目 ID（projectId）"
        if not isinstance(account, dict):
            return False, "未配置华为服务账号 JSON"
        try:
            token, mode = await self._get_huawei_token()
        except Exception as exc:  # noqa: BLE001
            logger.error("MoviePilotAppPush 华为鉴权失败: {}".format(exc))
            return False, "华为鉴权失败: {}".format(exc)
        url = HUAWEI_PUSH_URL_TEMPLATE.format(project_id=project_id)
        extras = extras if isinstance(extras, dict) and extras else _build_extras({}, title, text)
        payload = _build_huawei_payload(
            _truncate(title, MAX_EXTRAS_TITLE_LENGTH) or title,
            _truncate(text, MAX_HUAWEI_BODY_LENGTH) or text,
            self._hw_category,
            push_token,
            extras,
        )
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer {}".format(token),
            "push-type": "0",
        }
        try:
            response = await AsyncRequestUtils(**_push_http_options()).post(
                url, json=payload, headers=headers, raise_exception=True
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("MoviePilotAppPush 华为推送请求异常: {}".format(exc))
            return False, "推送请求异常: {}".format(exc)
        if response is None:
            return False, "推送网关无响应（网络不可达或超时，请检查服务器网络/代理配置）"
        status = int(getattr(response, "status_code", 0) or 0)
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        ok, message = _parse_huawei_response(status, body)
        if ok:
            logger.info("MoviePilotAppPush 华为推送成功（{}）: {}".format(mode, message))
        else:
            logger.error("MoviePilotAppPush 华为推送失败: {}".format(message))
        return ok, message

    async def _get_huawei_token(self) -> tuple[str, str]:
        """获取华为鉴权令牌：优先 JWT 换 access_token，失败回退官方 JWT 直连。"""
        account = self._hw_service_account
        if not isinstance(account, dict):
            raise ValueError("未配置华为服务账号 JSON")
        cache_key = "{}|{}|{}".format(
            _coerce_str(account.get("key_id")),
            _coerce_str(account.get("sub_account")),
            self._project_id,
        )
        now = time.time()
        if (
            self._hw_token
            and self._hw_token_key == cache_key
            and now < float(self._hw_token_expire_at or 0)
        ):
            return self._hw_token, self._hw_token_mode
        assertion = _build_service_account_jwt(account)
        exchanged = await self._exchange_huawei_access_token(account, assertion)
        if exchanged:
            mode = "access_token"
            value, expires_in = exchanged
            ttl = max(60, int(expires_in or 3600) - 60)
        else:
            mode = "jwt"
            value, ttl = assertion, 3300
        self._hw_token = value
        self._hw_token_mode = mode
        self._hw_token_key = cache_key
        self._hw_token_expire_at = now + ttl
        logger.info("MoviePilotAppPush 华为鉴权令牌已刷新（{}）".format(mode))
        return value, mode

    async def _exchange_huawei_access_token(self, account: dict, assertion: str):
        """用服务账号 JWT 换取 access_token；不可用时返回 None（回退 JWT 直连）。"""
        token_uri = _coerce_str(account.get("token_uri")) or HUAWEI_DEFAULT_TOKEN_URI
        try:
            response = await AsyncRequestUtils(**_push_http_options()).post(
                token_uri,
                data={"grant_type": HUAWEI_JWT_BEARER_GRANT, "assertion": assertion},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                raise_exception=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("MoviePilotAppPush 华为 access_token 换取失败，回退 JWT 直连: {}".format(exc))
            return None
        if response is None:
            return None
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(body, dict):
            return None
        access_token = _coerce_str(body.get("access_token"))
        if not access_token:
            return None
        return access_token, body.get("expires_in") or 3300

    async def _push_jpush(
        self, title: str, text: str, extras: dict | None = None, alias: str | None = None
    ) -> tuple[bool, str]:
        if not self._appkey or not self._mastersecret:
            logger.warning("MoviePilotAppPush: 未配置 JPush AppKey / Master Secret")
            return False, "未配置 JPush 服务端凭据"

        audience_alias = _coerce_str(alias) or self._token
        if not audience_alias:
            return False, "未配置 App Push Token"

        credentials = base64.b64encode(
            f"{self._appkey}:{self._mastersecret}".encode("utf-8")
        ).decode("ascii")
        headers = {"Authorization": f"Basic {credentials}"}
        payload = {
            "platform": ["android", "ios", "hmos"],
            "audience": {"alias": [audience_alias]},
            "notification": _compose_notification(title, text, extras or {}),
            # apns_production 仅影响 iOS；鸿蒙/Android 走厂商通道不受影响。
            "options": {"apns_production": True},
        }

        try:
            # app.sdk.network.AsyncRequestUtils.post(url, data=None, json=None, **kwargs)
            # raise_exception=True 时网络异常向上抛（httpx2.RequestError 等），
            # HTTP 4xx/5xx 不抛，通过 response.status_code 判定。
            response = await AsyncRequestUtils(**_push_http_options()).post(
                self.JPUSH_PUSH_URL,
                json=payload,
                headers=headers,
                raise_exception=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"MoviePilotAppPush 推送请求异常: {exc}")
            return False, f"推送请求异常: {exc}"

        if response is None:
            return False, "推送网关无响应（网络不可达或超时，请检查服务器网络/代理配置）"

        status = int(getattr(response, "status_code", 0) or 0)
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}

        if status < 400:
            msg_id = body.get("msg_id") or ""
            logger.info(f"MoviePilotAppPush 推送成功 msg_id={msg_id}")
            return True, f"推送成功，msg_id={msg_id}"

        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = error.get("code") or status
        message = error.get("message") or "推送失败"
        logger.error(f"MoviePilotAppPush 推送失败: {code} {message}")
        return False, f"推送失败（{code}）：{message}"
