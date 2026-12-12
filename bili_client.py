from typing import Any, Dict, Optional, Tuple

from astrbot.api import logger
from bilibili_api import Credential, request_settings, user
from bilibili_api.utils.network import Api


class BiliClient:
    """
    负责订阅监听所需的 Bilibili API 交互（动态、直播状态、用户信息、登出）。
    """

    def __init__(
        self,
        sessdata: Optional[str] = None,
        credential_dict: Optional[Dict[str, Any]] = None,
        proxy: Optional[str] = None,
    ) -> None:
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
        except Exception as e:
            logger.warning(f"设置 Bilibili 请求代理失败: {e}")

    def _build_credential(self, credential_data: Dict[str, Any]) -> Credential:
        """构建 Credential，优先尝试携带 proxy 参数，失败时自动回退。"""
        payload = {
            k: v
            for k, v in credential_data.items()
            if k
            in (
                "sessdata",
                "bili_jct",
                "buvid3",
                "buvid4",
                "dedeuserid",
                "ac_time_value",
                "proxy",
            )
            and v is not None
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
        return {
            "sessdata": self.credential.sessdata,
            "bili_jct": self.credential.bili_jct,
            "buvid3": self.credential.buvid3,
            "buvid4": self.credential.buvid4,
            "dedeuserid": self.credential.dedeuserid,
            "ac_time_value": self.credential.ac_time_value,
        }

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
        except Exception as e:
            logger.error(f"调用退出登录接口失败: {e}")
            return False

    async def verify_credential(
        self, credential_dict: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        调用 Bilibili 账号信息接口实时校验凭据（Cookie）是否处于有效登录态。
        返回不含任何敏感凭据明文的结构化结果。
        """
        cred = (
            self._build_credential(credential_dict)
            if credential_dict is not None
            else self.credential
        )
        if cred is None or not str(getattr(cred, "sessdata", "") or "").strip():
            return {
                "status": "missing",
                "valid": False,
                "logged_in": False,
                "uid": "",
                "name": "",
                "message": "未配置 B站 Cookie / SESSDATA",
            }

        self._apply_proxy()
        try:
            get_self_info = getattr(user, "get_self_info", None)
            if not callable(get_self_info):
                return {
                    "status": "error",
                    "valid": None,
                    "logged_in": None,
                    "uid": "",
                    "name": "",
                    "message": "当前 bilibili-api 版本不支持 get_self_info 校验",
                }
            info = await get_self_info(cred)
            if isinstance(info, dict) and info.get("mid"):
                uid = str(info.get("mid"))
                name = str(info.get("name") or info.get("uname") or "").strip()
                return {
                    "status": "valid",
                    "valid": True,
                    "logged_in": True,
                    "uid": uid,
                    "name": name,
                    "message": (
                        f"已登录：{name} (UID {uid})" if name else f"已登录 (UID {uid})"
                    ),
                }
            return {
                "status": "invalid",
                "valid": False,
                "logged_in": False,
                "uid": "",
                "name": "",
                "message": "B站未返回账号信息，Cookie 可能已失效",
            }
        except Exception as e:
            code = getattr(e, "code", None)
            if code is None and e.args and isinstance(e.args[0], dict):
                code = e.args[0].get("code")
            if code == -101:
                return {
                    "status": "invalid",
                    "valid": False,
                    "logged_in": False,
                    "uid": "",
                    "name": "",
                    "message": "Cookie 已失效或未登录（错误码 -101）",
                }
            logger.warning(f"校验 Bilibili 登录态异常: {type(e).__name__}: {e}")
            return {
                "status": "error",
                "valid": None,
                "logged_in": None,
                "uid": "",
                "name": "",
                "message": f"校验请求异常（{type(e).__name__}）",
            }

    def get_user(self, uid: int) -> user.User:
        """根据 UID 获取一个 User 对象。"""
        return user.User(uid=uid, credential=self.credential)

    async def get_latest_dynamics(self, uid: int) -> Optional[Dict[str, Any]]:
        """获取用户的最新动态。"""
        try:
            self._apply_proxy()
            u: user.User = self.get_user(uid)
            return await u.get_dynamics_new()
        except Exception as e:
            logger.error(f"获取用户动态失败 (UID: {uid}): {e}")
            return None

    async def get_live_info_by_uids(self, uids: list[int]) -> Optional[Dict[str, Any]]:
        """通过主播 UID 列表获取直播间状态信息（是否在直播、房间号等）。"""
        self._apply_proxy()
        api_config = {
            "url": "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids",
            "method": "GET",
            "verify": False,
            "params": {"uids[]": "list<int>: 主播uid列表"},
            "comment": "通过主播uid列表获取直播间状态信息（是否在直播、房间号等）",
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
            u: user.User = self.get_user(uid)
            info = await u.get_user_info()
            return info, ""
        except Exception as e:
            if (
                e.args
                and isinstance(e.args[0], dict)
                and e.args[0].get("code") == -404
            ):
                logger.warning(f"无法找到用户 (UID: {uid})")
                return None, "啥都木有 (´;ω;`)"
            logger.error(f"获取用户信息失败 (UID: {uid}): {e}")
            return None, f"获取 UP 主信息失败: {str(e)}"
