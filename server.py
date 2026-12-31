import asyncio
import random
import re
import time
import uuid
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from playwright.async_api import async_playwright

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; vivo V60) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Mobile Safari/537.36"
)
MOBILE_VIEWPORT = {"width": 412, "height": 915}
EMOJIS = ["❤️", "🧡", "💛", "💚", "💙", "💜", "🩷", "🩵"]

app = FastAPI(title="SHIVA x DRAKE Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class AccountPayload(BaseModel):
    id: Optional[str] = None
    name: str = Field(default="SHIVA_ACC", min_length=1)
    session_id: str = Field(default="")
    proxy: str = Field(default="")
    gcs: List[str] = Field(default_factory=list, max_length=5)
    nc_titles: List[str] = Field(default_factory=list)
    messages: List[str] = Field(default_factory=list)
    min_delay: float = Field(default=5.0, ge=0.5)
    max_delay: float = Field(default=10.0, ge=0.5)
    nc_after: int = Field(default=0, ge=0)
    cd_after: int = Field(default=0, ge=0)
    cd_mins: float = Field(default=5.0, ge=0.1)
    headless: bool = True


class AccountRuntime:

    def __init__(self, acc_id: str, cfg: AccountPayload):
        self.id = acc_id
        self.cfg = cfg
        self.running = False
        self.cooldown = False
        self.stop_event = asyncio.Event()
        self.task: Optional[asyncio.Task] = None
        self.started_at: Optional[float] = None
        self.sent = 0
        self.failed = 0
        self.nc = 0
        self.nc_fail = 0
        self.current_target = "-"
        self.logs: List[dict] = []

    def log(self, text: str, kind: str = ""):
        ts = time.strftime("%H:%M:%S")
        self.logs.append({"ts": ts, "text": text, "kind": kind})
        self.logs = self.logs[-150:]

    def uptime_str(self) -> str:
        if not self.started_at or not self.running:
            return "00h 00m"
        sec = int(time.time() - self.started_at)
        return f"{sec // 3600:02d}h {(sec % 3600) // 60:02d}m"

    def to_dict(self, mask_session: bool = True) -> dict:
        cfg = self.cfg.model_dump()
        if mask_session and cfg.get("session_id"):
            s = cfg["session_id"]
            cfg["session_id"] = (
                s[:4] + "..." + s[-4:] if len(s) > 8 else "****"
            )
        return {
            "id": self.id,
            **cfg,
            "running": self.running,
            "cooldown": self.cooldown,
            "uptime": self.uptime_str(),
            "sent": self.sent,
            "failed": self.failed,
            "nc": self.nc,
            "nc_fail": self.nc_fail,
            "current_target": self.current_target,
            "logs": self.logs[-40:],
        }


ACCOUNTS: Dict[str, AccountRuntime] = {}


def normalize_thread_url(gc: str) -> str:
    raw = gc.strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    digits = re.sub(r"\D", "", raw)
    if not digits:
        raise ValueError(f"Invalid GC/Thread ID: {gc}")
    return f"https://www.instagram.com/direct/t/{digits}/"


def build_storage_state(session_id: str) -> dict:
    return {
        "cookies": [
            {
                "name": "sessionid",
                "value": session_id.strip(),
                "domain": ".instagram.com",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }


def parse_proxy(proxy_str: str) -> Optional[dict]:
    p = proxy_str.strip()
    if not p:
        return None
    return {"server": p}


async def attempt_nc(page, title: str) -> bool:
    if not title.strip():
        return False
    try:
        details_btn = await page.query_selector(
            'a[aria-label*="Thread details"], button[aria-label*="Details"],'
            ' div[role="button"]:has-text("Details")'
        )
        if not details_btn:
            return False
        await details_btn.click(timeout=4000)
        await asyncio.sleep(1.0)

        change_btn = await page.query_selector(
            'button:has-text("Change group name"),'
            ' div[role="button"]:has-text("Change group name")'
        )
        if change_btn:
            await change_btn.click(timeout=4000)
            await asyncio.sleep(0.6)

        inp = await page.query_selector(
            'input[placeholder*="Group name"], input[type="text"]'
        )
        if not inp:
            return False
        await inp.fill(title.strip())

        save_btn = await page.query_selector(
            'button:has-text("Save"), div[role="button"]:has-text("Save")'
        )
        if not save_btn:
            return False
        await save_btn.click(timeout=4000)
        return True
    except Exception:
        return False


async def account_worker(rt: AccountRuntime):
    cfg = rt.cfg
    rt.running = True
    rt.cooldown = False
    rt.started_at = time.time()
    rt.stop_event.clear()

    if not cfg.session_id.strip():
        rt.log("Session ID missing — worker stopped", "log-delay")
        rt.running = False
        return

    gcs = [g.strip() for g in cfg.gcs if g.strip()][:5] or []
    if not gcs:
        rt.log("No GC / Thread ID provided", "log-delay")
        rt.running = False
        return

    msgs = [m.strip() for m in cfg.messages if m.strip()] or ["Hello (e)"]
    titles = [t.strip() for t in cfg.nc_titles if t.strip()]
    min_d = min(cfg.min_delay, cfg.max_delay)
    max_d = max(cfg.min_delay, cfg.max_delay)

    selectors = [
        'div[role="textbox"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="Message"]',
        'div[aria-label*="Message"]',
    ]

    try:
        async with async_playwright() as p:
            launch_kwargs = {
                "headless": cfg.headless,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            proxy_cfg = parse_proxy(cfg.proxy)
            if proxy_cfg:
                launch_kwargs["proxy"] = proxy_cfg

            browser = await p.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                storage_state=build_storage_state(cfg.session_id),
                user_agent=MOBILE_UA,
                viewport=MOBILE_VIEWPORT,
                color_scheme="dark",
            )
            page = await context.new_page()
            await page.route(
                "**/*.{png,jpg,jpeg,gif,webp,svg,mp4,mp3}",
                lambda route: route.abort(),
            )

            msg_idx = 0
            nc_idx = 0
            gc_idx = 0
            loaded_url = ""

            while not rt.stop_event.is_set():
                gc_raw = gcs[gc_idx % len(gcs)]
                gc_idx += 1
                rt.current_target = gc_raw

                try:
                    url = normalize_thread_url(gc_raw)
                except ValueError as e:
                    rt.failed += 1
                    rt.log(str(e), "log-delay")
                    continue

                if url != loaded_url:
                    await page.goto(url, timeout=60000)
                    loaded_url = url

                should_nc = bool(titles) and (
                    (cfg.nc_after == 0 and rt.sent == 0 and rt.nc == 0)
                    or (
                        cfg.nc_after > 0
                        and rt.sent > 0
                        and rt.sent % cfg.nc_after == 0
                    )
                )
                if should_nc:
                    title = titles[nc_idx % len(titles)]
                    nc_idx += 1
                    ok = await attempt_nc(page, title)
                    if ok:
                        rt.nc += 1
                        rt.log(f"NC done [{title}] -> {gc_raw}", "log-nc")
                    else:
                        rt.nc_fail += 1
                        rt.log(f"NC failed [{title}] -> {gc_raw}", "log-delay")

                text = msgs[msg_idx % len(msgs)].replace(
                    "(e)", random.choice(EMOJIS)
                )
                msg_idx += 1

                sent_ok = False
                for sel in selectors:
                    els = await page.query_selector_all(sel)
                    if not els:
                        continue
                    box = els[-1]
                    await box.click()
                    await box.fill(text)
                    await box.press("Enter")
                    sent_ok = True
                    break

                if sent_ok:
                    rt.sent += 1
                    rt.log(f"Sent -> {gc_raw} ({text[:28]})")
                else:
                    rt.failed += 1
                    rt.log(f"Failed input -> {gc_raw}", "log-delay")

                if (
                    cfg.cd_after > 0
                    and rt.sent > 0
                    and rt.sent % cfg.cd_after == 0
                ):
                    rt.cooldown = True
                    cd_sec = cfg.cd_mins * 60.0
                    rt.log(
                        f"Cooldown {cfg.cd_mins}m after {cfg.cd_after} msgs",
                        "log-delay",
                    )
                    try:
                        await asyncio.wait_for(
                            rt.stop_event.wait(), timeout=cd_sec
                        )
                        break
                    except asyncio.TimeoutError:
                        rt.cooldown = False

                delay = round(random.uniform(min_d, max_d), 1)
                rt.log(f"Delay: {delay}s", "log-delay")
                try:
                    await asyncio.wait_for(rt.stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    pass

            await context.close()
            await browser.close()
    except Exception as e:
        rt.failed += 1
        rt.log(f"Worker error: {e}", "log-delay")
    finally:
        rt.running = False
        rt.cooldown = False
        rt.log(f"Stopped {cfg.name}", "log-delay")


@app.get("/")
def serve_ui():
    return FileResponse("index.html")


@app.get("/api/accounts")
def list_accounts():
    return [rt.to_dict() for rt in ACCOUNTS.values()]


@app.post("/api/accounts")
def upsert_account(payload: AccountPayload):
    acc_id = payload.id or ("acc_" + uuid.uuid4().hex[:8])
    existing = ACCOUNTS.get(acc_id)
    if existing:
        if not payload.session_id or "..." in payload.session_id:
            payload.session_id = existing.cfg.session_id
        existing.cfg = payload
        existing.log(f"Saved config for {payload.name}", "log-nc")
        return existing.to_dict()

    rt = AccountRuntime(acc_id, payload)
    rt.log(f"Account {payload.name} connected & saved (ready)")
    ACCOUNTS[acc_id] = rt
    return rt.to_dict()


@app.post("/api/accounts/{acc_id}/start")
async def start_account(acc_id: str):
    rt = ACCOUNTS.get(acc_id)
    if not rt:
        raise HTTPException(404, "Account not found")
    if rt.running:
        return rt.to_dict()
    rt.stop_event.clear()
    rt.task = asyncio.create_task(account_worker(rt))
    return rt.to_dict()


@app.post("/api/accounts/{acc_id}/stop")
async def stop_account(acc_id: str):
    rt = ACCOUNTS.get(acc_id)
    if not rt:
        raise HTTPException(404, "Account not found")
    rt.stop_event.set()
    rt.running = False
    rt.cooldown = False
    return rt.to_dict()


@app.delete("/api/accounts/{acc_id}")
async def delete_account(acc_id: str):
    rt = ACCOUNTS.pop(acc_id, None)
    if not rt:
        raise HTTPException(404, "Account not found")
    rt.stop_event.set()
    if rt.task and not rt.task.done():
        rt.task.cancel()
    return {"ok": True}
