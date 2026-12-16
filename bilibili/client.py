from __future__ import annotations

import sys
from typing import Any, Dict, Optional, Tuple

from astrbot.api import logger
from bilibili_api import (
    Credential,
    get_selected_client,
    request_settings,
    select_client,
    user,
)
from bilibili_api.utils.network import Api

from ..core.constant import CREDENTIAL_FIELDS


def _ensure_safe_http_client() -> None:
    """在 Windows 下避免 bilibili-api 误选 curl_cffi 导致 IPv4 连通性问题。"""
    try:
        selected = get_selected_client()
        if selected and selected[0] == "curl_cffi" and sys.platform == "win32":
            select_client("aiohttp")
    except Exception as exc:
        logger.debug(f"检查 bilibili-api 客户端类型失败: {exc}")


class BiliClient:
    """
    负责订阅监听与解析所需的 Bilibili API 交互（凭据管理、动态、直播状态、用户信息、登出）。
    """

    def __init__(
        self,
        sessdata: Optional[str] = None,
        credential_dict: Optional[Dict[str, Any]] = None,
        proxy: Optional[str] = None,
    ) -> None:
        _ensure_safe_http_client()
        self.proxy = (proxy or "").strip()
        self._apply_proxy()
        self.credential: Optional[Credential] = None
        if credential_dict:
            self.credential = self._build_credential(credential_dict)
        elif sessdata:
            self.credential = self._build_credential({"sessdata": sessdata})

    def _apply_proxy(self) -> None:
        """仅在显式配置 proxy 时应用全局请求代理，避免覆盖其他插件的代理设置。"""
        if not self.proxy:
            return
        try:
            request_settings.set_proxy(self.proxy)
        except Exception as exc:
            logger.warning(f"设置 Bilibili 请求代理失败: {exc}")

    def _build_credential(self, credential_data: Dict[str, Any]) -> Credential:
        """构建 Credential，优先尝试携带 proxy 参数，失败时自动回退。"""
        allowed = (*CREDENTIAL_FIELDS, "proxy")
        payload = {
            k: v
            for k, v in credential_data.items()
            if k in allowed and v is not None and v != ""
        }
        if self.proxy:
            payload.setdefault("proxy", self.proxy)
        try:
            return Credential(**payload)
        except TypeError:
            payload.pop("proxy", None)
            return Credential(**payload)

    def set_credential(self, credential_dict: Optional[Dict[str, Any]]) -> None:
        """设置或清空凭据。"""
        if not credential_dict:
            self.credential = None
            return
        self.credential = self._build_credential(credential_dict)

    def get_credential_dict(self) -> Optional[Dict[str, Any]]:
        """获取当前凭据的字典形式。"""
        if not self.credential:
            return None
        return {k: getattr(self.credential, k, None) for k in CREDENTIAL_FIELDS}

    async def logout(self) -> bool:
        """调用 Bilibili 退出登录接口 (login/exit/v2)，在服务端注销 SESSDATA。"""
        if not self.credential:
            return False
        self._apply_proxy()
        try:
            self.credential.raise_for_no_bili_jct()
            resp = await Api(
                url="https://api.bilibili.com/login/exit/v2",
                method="POST",
                no_csrf=True,
                data={"biliCSRF": self.credential.bili_jct},
                credential=self.credential,
                ignore_code=True,
            ).result
            return isinstance(resp, dict) and "redirectUrl" in resp
        except Exception as exc:
            logger.error(f"调用退出登录接口失败: {exc}")
            return False

    @staticmethod
    def _verify_result(
        status: str,
        valid: Optional[bool],
        message: str,
        *,
        uid: str = "",
        name: str = "",
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "valid": valid,
            "logged_in": valid,
            "uid": uid,
            "name": name,
            "message": message,
        }

    async def verify_credential(
        self, credential_dict: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """实时校验凭据（Cookie）是否处于有效登录态，返回脱敏结构化结果。"""
        cred = (
            self._build_credential(credential_dict)
            if credential_dict is not None
            else self.credential
        )
        if cred is None or not str(getattr(cred, "sessdata", "") or "").strip():
            return self._verify_result("missing", False, "未配置 B站 Cookie / SESSDATA")

        self._apply_proxy()
        try:
            get_self_info = getattr(user, "get_self_info", None)
            if not callable(get_self_info):
                return self._verify_result(
                    "error", None, "当前 bilibili-api 版本不支持 get_self_info 校验"
                )
            info = await get_self_info(cred)
            if isinstance(info, dict) and info.get("mid"):
                uid = str(info.get("mid"))
                name = str(info.get("name") or info.get("uname") or "").strip()
                msg = f"已登录：{name} (UID {uid})" if name else f"已登录 (UID {uid})"
                return self._verify_result("valid", True, msg, uid=uid, name=name)
            return self._verify_result(
                "invalid", False, "B站未返回账号信息，Cookie 可能已失效"
            )
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code is None and exc.args and isinstance(exc.args[0], dict):
                code = exc.args[0].get("code")
            if code == -101:
                return self._verify_result(
                    "invalid", False, "Cookie 已失效或未登录（错误码 -101）"
                )
            logger.warning(f"校验 Bilibili 登录态异常: {type(exc).__name__}: {exc}")
            return self._verify_result(
                "error", None, f"校验请求异常（{type(exc).__name__}）"
            )

    def get_user(self, uid: int) -> user.User:
        return user.User(uid=uid, credential=self.credential)

    async def get_latest_dynamics(self, uid: int) -> Optional[Dict[str, Any]]:
        """获取用户的最新动态列表。"""
        try:
            self._apply_proxy()
            u = self.get_user(uid)
            return await u.get_dynamics_new()
        except Exception as exc:
            logger.error(f"获取用户动态失败 (UID: {uid}): {exc}")
            return None

    async def get_live_info_by_uids(self, uids: list[int]) -> Optional[Dict[str, Any]]:
        """通过主播 UID 列表获取直播间状态信息。"""
        self._apply_proxy()
        api_config = {
            "url": "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids",
            "method": "GET",
            "verify": False,
            "params": {"uids[]": "list<int>: 主播uid列表"},
            "comment": "通过主播uid列表获取直播间状态信息",
        }
        params: Dict[str, list[int]] = {"uids[]": uids}
        resp = await Api(**api_config, no_csrf=True).update_params(**params).result
        if not isinstance(resp, dict) or not resp:
            return None
        return next(iter(resp.values()))

    async def get_user_info(self, uid: int) -> Tuple[Dict[str, Any] | None, str]:
        """获取用户的基本信息。"""
        try:
            self._apply_proxy()
            u = self.get_user(uid)
            info = await u.get_user_info()
            return info, ""
        except Exception as exc:
            if (
                exc.args
                and isinstance(exc.args[0], dict)
                and exc.args[0].get("code") == -404
            ):
                logger.warning(f"无法找到用户 (UID: {uid})")
                return None, "啥都木有 (´;ω;`)"
            logger.error(f"获取用户信息失败 (UID: {uid}): {exc}")
            return None, f"获取 UP 主信息失败: {str(exc)}"
