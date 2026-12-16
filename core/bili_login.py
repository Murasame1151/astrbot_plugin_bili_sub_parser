from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

import aiohttp
import qrcode
import qrcode.constants

from .constant import BROWSER_USER_AGENT, CREDENTIAL_FIELDS

QR_GENERATE_URL = (
    "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
)
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
_LOGIN_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "Referer": "https://www.bilibili.com/",
}
_REQUIRED_CREDENTIAL_KEYS = ("sessdata", "bili_jct", "dedeuserid")
_CROSS_DOMAIN_HOSTS = {"passport.biligame.com", "passport.bilibili.com"}


class BiliLoginError(Exception):
    """Bilibili 扫码登录失败。"""


@dataclass(frozen=True)
class QrCodeInfo:
    url: str
    qrcode_key: str
    image_path: str


@dataclass(frozen=True)
class LoginPollResult:
    login_state_code: int
    message: str
    credential: dict[str, Any] | None = None

    @property
    def is_done(self) -> bool:
        return self.login_state_code == 0 and self.credential is not None

    @property
    def is_timeout(self) -> bool:
        return self.login_state_code == 86038


def is_cross_domain_login_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname in _CROSS_DOMAIN_HOSTS
        and parsed.path.endswith("/crossDomain")
        and bool(parse_qs(parsed.query).get("ticket"))
    )


def extract_credential_from_url(url: str) -> dict[str, Any]:
    query = parse_qs(urlparse(url).query)
    return build_credential(
        {
            key: (query.get(key) or [""])[0]
            for key in ("SESSDATA", "bili_jct", "buvid3", "buvid4", "DedeUserID")
        }
    )


def parse_set_cookie_headers(set_cookie_headers: Iterable[str]) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for header in set_cookie_headers:
        parsed = SimpleCookie()
        parsed.load(header)
        cookies.update({key: morsel.value for key, morsel in parsed.items()})
    return cookies


def build_credential(cookies: dict[str, str], refresh_token: str = "") -> dict[str, Any]:
    return {
        "sessdata": cookies.get("SESSDATA", ""),
        "bili_jct": cookies.get("bili_jct", ""),
        "buvid3": cookies.get("buvid3") or "",
        "buvid4": cookies.get("buvid4") or "",
        "dedeuserid": cookies.get("DedeUserID", ""),
        "ac_time_value": refresh_token,
    }


def credential_has_required_cookies(credential: dict[str, Any] | None) -> bool:
    if not credential:
        return False
    return all(str(credential.get(key) or "") for key in _REQUIRED_CREDENTIAL_KEYS)


def _create_qrcode_image(url: str) -> str:
    path = os.path.join(tempfile.gettempdir(), "bili_sub_login_qrcode.png")
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#fb7299", back_color="white")
    image.save(path)
    return path


def _collect_response_cookies(
    response: aiohttp.ClientResponse, session: aiohttp.ClientSession
) -> dict[str, str]:
    cookies: dict[str, str] = {}
    # 1) Set-Cookie 响应头（含重定向历史）
    for resp in (*response.history, response):
        headers = resp.headers.getall("Set-Cookie", [])
        cookies.update(parse_set_cookie_headers(headers))
        for key, morsel in resp.cookies.items():
            if morsel.value:
                cookies[key] = morsel.value
    # 2) 会话 CookieJar
    for cookie in session.cookie_jar:
        if cookie.value:
            cookies[cookie.key] = cookie.value
    return cookies


class BiliQrLoginClient:
    """基于 aiohttp 的轻量 B站扫码登录客户端（兼容 url 参数、Set-Cookie 与 crossDomain）。"""

    def __init__(self, proxy: str | None = None, timeout_secs: int = 10) -> None:
        self.proxy = (proxy or "").strip() or None
        self.timeout_secs = timeout_secs
        self.qrcode_key = ""

    def _create_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            headers=_LOGIN_HEADERS,
            timeout=aiohttp.ClientTimeout(total=self.timeout_secs),
        )

    async def generate_qrcode(self) -> QrCodeInfo:
        async with self._create_session() as session:
            async with session.get(QR_GENERATE_URL, proxy=self.proxy) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)

        if payload.get("code") != 0:
            raise BiliLoginError(payload.get("message") or "生成二维码失败")

        data = payload.get("data") or {}
        url = str(data.get("url") or "")
        qrcode_key = str(data.get("qrcode_key") or "")
        if not url or not qrcode_key:
            raise BiliLoginError("生成二维码失败：响应缺少 url 或 qrcode_key。")

        self.qrcode_key = qrcode_key
        return QrCodeInfo(
            url=url,
            qrcode_key=qrcode_key,
            image_path=_create_qrcode_image(url),
        )

    async def poll(self) -> LoginPollResult:
        if not self.qrcode_key:
            raise BiliLoginError("尚未生成二维码。")

        async with self._create_session() as session:
            async with session.get(
                QR_POLL_URL,
                params={"qrcode_key": self.qrcode_key},
                proxy=self.proxy,
            ) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
                poll_cookies = _collect_response_cookies(response, session)

            if payload.get("code") != 0:
                raise BiliLoginError(payload.get("message") or "轮询登录状态失败")

            data = payload.get("data") or {}
            poll_code = int(data.get("code", -1))
            message = str(data.get("message") or "")
            if poll_code != 0:
                return LoginPollResult(login_state_code=poll_code, message=message)

            credential = await self._extract_success_credential(
                session, data, poll_cookies
            )
            if not credential_has_required_cookies(credential):
                raise BiliLoginError(
                    "扫码已确认，但未能获取完整凭据（缺少 SESSDATA/bili_jct/DedeUserID）。"
                )
            return LoginPollResult(
                login_state_code=0, message=message, credential=credential
            )

    async def _extract_success_credential(
        self,
        session: aiohttp.ClientSession,
        data: dict[str, Any],
        poll_cookies: dict[str, str],
    ) -> dict[str, Any]:
        login_url = str(data.get("url") or "")
        refresh_token = str(data.get("refresh_token") or "")

        # 1) 优先处理 crossDomain 票据跳转
        if is_cross_domain_login_url(login_url):
            cred = await self._credential_from_cross_domain_url(
                session, login_url, refresh_token, poll_cookies
            )
            if credential_has_required_cookies(cred):
                return cred

        # 2) 合并 url 查询参数与 poll Set-Cookie / CookieJar（url 优先）
        url_cred = extract_credential_from_url(login_url)
        url_cred["ac_time_value"] = refresh_token
        cookie_cred = build_credential(poll_cookies, refresh_token)
        merged = {
            key: url_cred.get(key) or cookie_cred.get(key) or ""
            for key in CREDENTIAL_FIELDS
        }
        return merged

    async def _credential_from_cross_domain_url(
        self,
        session: aiohttp.ClientSession,
        url: str,
        refresh_token: str,
        base_cookies: dict[str, str],
    ) -> dict[str, Any]:
        cookies = dict(base_cookies)
        async with session.get(
            url, allow_redirects=True, proxy=self.proxy
        ) as response:
            await response.read()
            cookies.update(_collect_response_cookies(response, session))
        return build_credential(cookies, refresh_token)
