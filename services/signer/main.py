"""
TokTracker - Self-Hosted Playwright Sign-Service
Erzeugt signierte TikTok-Webcast-Abrufe (X-Bogus, X-Gnarly, msToken, Cookies)
direkt über einen lokalen Headless-Chromium-Kontext als Fallback für EulerStream.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request, Response
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright
from pydantic import BaseModel

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="[%(asctime)s] [%(levelname)s] [signer] %(message)s",
)
logger = logging.getLogger("signer")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
PAGE_REFRESH_SECONDS = int(os.getenv("SIGNER_PAGE_REFRESH_SECONDS", "1800"))
TIKTOK_WEB_PROXY = os.getenv("TIKTOK_WEB_PROXY", "").strip() or None
DEFAULT_SESSION_ID = os.getenv("TIKTOK_SESSION_ID", "").strip()
DEFAULT_TARGET_IDC = os.getenv("TIKTOK_TARGET_IDC", "eu-ttp2").strip() or "eu-ttp2"


class SignUrlRequest(BaseModel):
    """Request-Body für POST /webcast/sign_url (TikTokSigner.webcast_sign)."""

    url: str
    user_agent: Optional[str] = None
    method: str = "GET"
    type: str = "xhr"
    payload: Optional[str] = None
    session_id: Optional[str] = None
    tt_target_idc: Optional[str] = None


class PlaywrightSigner:
    """Verwaltet eine persistente Chromium-Instanz für signierte TikTok-Requests."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._page_loaded_at: float = 0.0
        self._last_session_id: str = ""

    @property
    def is_ready(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    async def start(self) -> None:
        async with self._lock:
            await self._ensure_page_locked()

    async def close(self) -> None:
        async with self._lock:
            await self._reset_locked()

    async def _reset_locked(self) -> None:
        for obj, method in (
            (self._page, "close"),
            (self._context, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._page_loaded_at = 0.0

    async def _ensure_page_locked(self, force_reload: bool = False) -> Page:
        now = time.monotonic()
        if (
            not force_reload
            and self._page is not None
            and not self._page.is_closed()
            and (now - self._page_loaded_at) < PAGE_REFRESH_SECONDS
        ):
            return self._page

        if self._browser is None or not self._browser.is_connected():
            await self._reset_locked()
            self._playwright = await async_playwright().start()
            launch_kwargs: Dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            }
            if TIKTOK_WEB_PROXY:
                launch_kwargs["proxy"] = {"server": TIKTOK_WEB_PROXY}
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
            self._context = await self._browser.new_context(
                user_agent=DEFAULT_USER_AGENT,
                viewport={"width": 1280, "height": 720},
                locale="en-US",
            )
            await self._context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            self._page = await self._context.new_page()
            self._last_session_id = ""
        elif self._page is None or self._page.is_closed():
            assert self._context is not None
            self._page = await self._context.new_page()

        logger.info("Lade TikTok-Webkontext für Signierung...")
        await self._page.goto("https://www.tiktok.com/live", wait_until="domcontentloaded", timeout=30000)
        # Kurz warten, damit webmssdk/byted_acrawler initialisiert und Cookies gesetzt werden.
        await self._page.wait_for_timeout(2000)
        self._page_loaded_at = time.monotonic()
        return self._page

    async def _apply_session_cookies_locked(
        self,
        session_id: Optional[str],
        tt_target_idc: Optional[str],
    ) -> None:
        if self._context is None:
            return
        sid = (session_id or DEFAULT_SESSION_ID or "").strip()
        idc = (tt_target_idc or DEFAULT_TARGET_IDC or "eu-ttp2").strip()
        if not sid or sid == self._last_session_id:
            return
        cookies: List[Dict[str, Any]] = [
            {"name": "sessionid", "value": sid, "domain": ".tiktok.com", "path": "/"},
            {"name": "sessionid_ss", "value": sid, "domain": ".tiktok.com", "path": "/"},
            {"name": "sid_tt", "value": sid, "domain": ".tiktok.com", "path": "/"},
            {"name": "tt-target-idc", "value": idc, "domain": ".tiktok.com", "path": "/"},
        ]
        await self._context.add_cookies(cookies)  # type: ignore[arg-type]
        self._last_session_id = sid

    async def fetch_webcast(
        self,
        *,
        room_id: Optional[str],
        unique_id: Optional[str],
        cursor: str = "",
        session_id: Optional[str] = None,
        tt_target_idc: Optional[str] = None,
    ) -> tuple[bytes, str]:
        async with self._lock:
            page = await self._ensure_page_locked()
            await self._apply_session_cookies_locked(session_id, tt_target_idc)

            effective_room_id = (room_id or "").strip()
            if not effective_room_id and unique_id:
                clean_user = unique_id.strip().lstrip("@")
                effective_room_id = await page.evaluate(
                    """async (uname) => {
                        const r = await fetch(`https://www.tiktok.com/@${encodeURIComponent(uname)}`, {credentials: 'include'});
                        const txt = await r.text();
                        const m = txt.match(/"roomId"\\s*:\\s*"(\\d+)"/);
                        return m ? m[1] : "";
                    }""",
                    clean_user,
                )
            if not effective_room_id:
                raise HTTPException(status_code=400, detail="room_id oder gültige unique_id erforderlich")

            params = {
                "aid": "1988",
                "app_language": "en",
                "app_name": "tiktok_web",
                "browser_language": "en-US",
                "browser_name": "Mozilla",
                "browser_online": "true",
                "browser_platform": "Win32",
                "browser_version": DEFAULT_USER_AGENT.replace("Mozilla/", ""),
                "cookie_enabled": "true",
                "cursor": cursor or "",
                "device_platform": "web",
                "did_rule": "3",
                "fetch_rule": "1",
                "identity": "audience",
                "internal_ext": "",
                "last_rtt": "0",
                "live_id": "12",
                "resp_content_type": "protobuf",
                "room_id": effective_room_id,
                "version_code": "180800",
                "webcast_sdk_version": "1.3.0",
            }
            target_url = f"https://webcast.tiktok.com/webcast/im/fetch/?{urlencode(params)}"

            res = await page.evaluate(
                """async (url) => {
                    return await new Promise((resolve, reject) => {
                        const xhr = new XMLHttpRequest();
                        xhr.open('GET', url, true);
                        xhr.responseType = 'arraybuffer';
                        xhr.withCredentials = true;
                        xhr.timeout = 15000;
                        xhr.onload = () => {
                            const buf = xhr.response ? new Uint8Array(xhr.response) : new Uint8Array(0);
                            resolve({
                                status: xhr.status || 0,
                                finalUrl: xhr.responseURL || url,
                                bytes: Array.from(buf),
                            });
                        };
                        xhr.onerror = () => resolve({ status: xhr.status || 0, error: 'xhr_error', bytes: [] });
                        xhr.ontimeout = () => resolve({ status: 408, error: 'xhr_timeout', bytes: [] });
                        xhr.send();
                    });
                }""",
                target_url,
            )

            status = int(res.get("status", 0))
            raw_bytes = bytes(res.get("bytes") or [])
            if status != 200 or not raw_bytes:
                logger.warning(
                    "TikTok im/fetch lieferte Status %s (%d Bytes) für room_id=%s – lade Seite neu.",
                    status,
                    len(raw_bytes),
                    effective_room_id,
                )
                await self._ensure_page_locked(force_reload=True)
                raise HTTPException(
                    status_code=502,
                    detail=f"TikTok im/fetch Status {status}, {len(raw_bytes)} Bytes",
                )

            assert self._context is not None
            cookies = await self._context.cookies("https://www.tiktok.com")
            cookie_parts = [
                f"{c['name']}={c['value']}; Path=/; Domain=.tiktok.com"
                for c in cookies
                if c.get("name") and c.get("value")
            ]
            if not cookie_parts:
                cookie_parts.append(f"tt-target-idc={DEFAULT_TARGET_IDC}; Path=/; Domain=.tiktok.com")
            return raw_bytes, ", ".join(cookie_parts)

    async def sign_url(
        self,
        url: str,
        *,
        session_id: Optional[str] = None,
        tt_target_idc: Optional[str] = None,
    ) -> Dict[str, str]:
        async with self._lock:
            page = await self._ensure_page_locked()
            await self._apply_session_cookies_locked(session_id, tt_target_idc)

            assert self._context is not None
            cookies = await self._context.cookies("https://www.tiktok.com")
            ms_token = next((c["value"] for c in cookies if c.get("name") == "msToken"), "")

            sep = "&" if "?" in url else "?"
            url_with_ms = f"{url}{sep}msToken={ms_token}" if ms_token and "msToken=" not in url else url

            signed = await page.evaluate(
                """(targetUrl) => {
                    if (window.byted_acrawler && typeof window.byted_acrawler.sign === 'function') {
                        const sig = window.byted_acrawler.sign({ url: targetUrl });
                        if (sig) {
                            const s = targetUrl.includes('?') ? '&' : '?';
                            return `${targetUrl}${s}X-Bogus=${encodeURIComponent(sig)}`;
                        }
                    }
                    return targetUrl;
                }""",
                url_with_ms,
            )
            return {
                "signed_url": str(signed),
                "user_agent": DEFAULT_USER_AGENT,
            }


signer = PlaywrightSigner()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        await signer.start()
    except Exception as exc:
        logger.warning("Initialer Browser-Start verzögert sich (wird bei Bedarf nachgeholt): %s", exc)
    yield
    await signer.close()


app = FastAPI(title="TokTracker Playwright Signer", lifespan=lifespan)


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"status": "ok", "browser_ready": signer.is_ready}


@app.get("/webcast/fetch")
async def webcast_fetch(
    room_id: Optional[str] = Query(default=None),
    unique_id: Optional[str] = Query(default=None),
    cursor: str = Query(default=""),
    session_id: Optional[str] = Query(default=None),
    tt_target_idc: Optional[str] = Query(default=None),
) -> Response:
    raw_bytes, cookie_header = await signer.fetch_webcast(
        room_id=room_id,
        unique_id=unique_id,
        cursor=cursor,
        session_id=session_id,
        tt_target_idc=tt_target_idc,
    )
    return Response(
        content=raw_bytes,
        status_code=200,
        media_type="application/octet-stream",
        headers={"X-Set-TT-Cookie": cookie_header},
    )


@app.post("/webcast/sign_url")
async def webcast_sign_url(req: SignUrlRequest, _request: Request) -> Dict[str, Any]:
    signed = await signer.sign_url(
        req.url,
        session_id=req.session_id,
        tt_target_idc=req.tt_target_idc,
    )
    return {
        "code": 200,
        "message": "ok",
        "response": signed,
    }
