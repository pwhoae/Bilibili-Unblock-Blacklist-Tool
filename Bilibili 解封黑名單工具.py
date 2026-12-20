#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bilibili 黑名單工具 — 本機單機版（免 WorkBuddy / 純標準庫）

用法：
    python bili_blacklist_local.py

程式會啟動本機伺服器並自動用預設瀏覽器開啟 HTML 介面。

功能：
  1) 輸入 Cookie（支援貼整行 `SESSDATA=...; bili_jct=...` 或 `SESSDATA,bili_jct`）
  2) 抓取黑名單 → 即時 process log + dashboard + 匯出 uname（以 | 串接單行）
  3) 解封：試算 → 先測 10 位 → 全量，含確認、風險停止與總數覆核

安全說明：
  - Cookie 只在本機記憶體中組裝，透過 127.0.0.1 傳給本機後端，不寫入任何檔案。
  - 解封會實際修改帳號，介面提供確認與 dry-run / 小規模驗證機制。
"""

import json
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

PORT = 8766
API_BLACKS = "https://api.bilibili.com/x/relation/blacks"
API_MODIFY = "https://api.bilibili.com/x/relation/modify"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Cookie 只在記憶體，不進 state（不會被 /api/status 回傳）
_creds = {"sessdata": "", "bili_jct": ""}
lock = threading.Lock()

state = {
    # --- 抓取 ---
    "running": False,
    "phase": "idle",          # idle | running | done | error | stopped
    "total": 0,               # API 回傳的 data.total
    "pages_done": 0,
    "pages_planned": 0,
    "collected": 0,
    "uname": "",
    "targets": [],            # [{"mid":..., "uname":...}] 供解封使用
    "logs": [],
    "error": None,
    "started_at": None,
    "finished_at": None,
    # --- 解封 ---
    "ub": {
        "running": False,
        "phase": "idle",      # idle | dry | testing | full | done | error | stopped
        "mode": "",
        "done": 0,
        "failed": 0,
        "planned": 0,
        "logs": [],
        "error": None,
        "verify_total": None,
        "started_at": None,
        "finished_at": None,
    },
}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def log(msg, level="info"):
    with lock:
        state["logs"].append({"t": time.strftime("%H:%M:%S"), "level": level, "msg": msg})
        if len(state["logs"]) > 400:
            state["logs"] = state["logs"][-400:]


def ub_log(msg, level="info"):
    with lock:
        ub = state["ub"]
        ub["logs"].append({"t": time.strftime("%H:%M:%S"), "level": level, "msg": msg})
        if len(ub["logs"]) > 400:
            ub["logs"] = ub["logs"][-400:]


def parse_creds(raw, sessdata="", bili_jct=""):
    """從貼上的字串解析 SESSDATA / bili_jct。

    支援格式：
      SESSDATA=xxx; bili_jct=yyy
      SESSDATA=xxx, bili_jct=yyy
      SESSDATA=xxx
      xxx,yyy          （純值，第一段 SESSDATA、第二段 bili_jct）
      xxx yyy
    解析不到的部分回退到個別欄位。
    """
    raw = (raw or "").strip()
    sd = bj = ""
    if raw:
        m = re.search(r"SESSDATA\s*[=:]\s*([^;\s,&]+)", raw, re.I)
        if m:
            sd = m.group(1)
        m = re.search(r"bili_jct\s*[=:]\s*([^;\s,&]+)", raw, re.I)
        if m:
            bj = m.group(1)
        if not sd or not bj:
            parts = [p.strip() for p in re.split(r"[;,，\s]+", raw) if p.strip()]
            parts = [re.sub(r"^(SESSDATA|bili_jct)\s*[=:]\s*", "", p, flags=re.I) for p in parts]
            if not sd and parts:
                sd = parts[0]
            if not bj and len(parts) > 1:
                bj = parts[1]
    return (sd or str(sessdata or "").strip(), bj or str(bili_jct or "").strip())


def cookie_header():
    return "SESSDATA=%s; bili_jct=%s" % (_creds["sessdata"], _creds["bili_jct"])


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def fetch_page(pn, ps, cookie):
    url = "%s?pn=%d&ps=%d" % (API_BLACKS, pn, ps)
    req = Request(url, headers={
        "Cookie": cookie,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
    })
    with urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError("API error %s: %s" % (data.get("code"), data.get("message", "")))
    return data.get("data") or {}


def unblock_one(mid, cookie):
    """act=6 取消拉黑；csrf 用 bili_jct。"""
    payload = urlencode({
        "fid": str(mid),
        "act": 6,
        "csrf": _creds["bili_jct"],
        "re_src": 11,
    }).encode("utf-8")
    req = Request(API_MODIFY, data=payload, headers={
        "Cookie": cookie,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError("API error %s: %s" % (data.get("code"), data.get("message", "")))
    return True


# ---------------------------------------------------------------------------
# 背景任務：抓取
# ---------------------------------------------------------------------------
def worker(sessdata, bili_jct, pfrom, pto, ps):
    cookie = "SESSDATA=%s; bili_jct=%s" % (sessdata, bili_jct)
    step = 1 if pfrom <= pto else -1
    pages = list(range(pfrom, pto + step, step))
    targets = []
    stopped = False
    with lock:
        state.update(running=True, phase="running", total=0, pages_done=0,
                     pages_planned=len(pages), collected=0, uname="", targets=[],
                     logs=[], error=None, started_at=time.time(), finished_at=None)
    log("開始抓取 pn=%d → %d，共 %d 頁，ps=%d" % (pfrom, pto, len(pages), ps))
    try:
        for pn in pages:
            if not state["running"]:
                stopped = True
                log("已由使用者停止", "warn")
                break
            try:
                d = fetch_page(pn, ps, cookie)
            except HTTPError as e:
                log("pn=%d HTTP %d" % (pn, e.code), "error")
                with lock:
                    state["error"] = "HTTP %d" % e.code
                break
            except (URLError, TimeoutError, OSError) as e:
                log("pn=%d 網路錯誤：%s" % (pn, e), "error")
                time.sleep(0.8)
                continue
            except Exception as e:
                msg = str(e)
                log("pn=%d %s" % (pn, msg), "error")
                if any(c in msg for c in ("-412", "-101", "-400")):
                    with lock:
                        state["error"] = msg
                    log("偵測到風控 / 登入錯誤，停止以避免風險", "error")
                    break
                time.sleep(0.5)
                continue

            lst = d.get("list") or []
            with lock:
                state["total"] = d.get("total", state["total"])
            if not lst:
                log("pn=%d 空頁，略過" % pn, "warn")
            else:
                added = 0
                for x in lst:
                    mid = x.get("mid")
                    name = str(x.get("uname", "")).strip()
                    if mid is None or not name:
                        continue
                    targets.append({"mid": mid, "uname": name})
                    added += 1
                log("pn=%d 取得 %d 位，累計 %d" % (pn, added, len(targets)), "ok")
            with lock:
                state["pages_done"] += 1
                state["collected"] = len(targets)
                state["targets"] = list(targets)
                state["uname"] = "|".join(t["uname"] for t in targets)
            time.sleep(0.6)
        else:
            with lock:
                state["phase"] = "done"
    finally:
        with lock:
            state["uname"] = "|".join(t["uname"] for t in targets)
            state["targets"] = list(targets)
            state["collected"] = len(targets)
            state["running"] = False
            state["finished_at"] = time.time()
            if stopped:
                state["phase"] = "stopped"
            elif state["phase"] == "running":
                state["phase"] = "error" if state["error"] else "done"
        log("結束：共 %d 位 uname" % len(targets), "ok")


# ---------------------------------------------------------------------------
# 背景任務：解封
# ---------------------------------------------------------------------------
def unblock_worker(mode, limit, delay):
    with lock:
        targets = list(state["targets"])
        ub = state["ub"]
        ub.update(running=True, phase="testing" if mode == "test" else ("full" if mode == "full" else "dry"),
                  mode=mode, done=0, failed=0, planned=0, logs=[], error=None,
                  verify_total=None, started_at=time.time(), finished_at=None)

    if mode == "dry":
        ub_log("試算（dry run）：將解封 %d 位，未更動帳號。加『測試 10 位』或『全量』才會執行。" % len(targets), "ok")
        with lock:
            state["ub"].update(phase="done", running=False, finished_at=time.time(), planned=len(targets))
        return

    if not targets:
        ub_log("沒有可解封的對象，請先完成抓取。", "warn")
        with lock:
            state["ub"].update(phase="error", error="no targets", running=False, finished_at=time.time())
        return

    todo = targets[:limit] if mode == "test" else targets
    with lock:
        state["ub"]["planned"] = len(todo)
    ub_log("開始%s解封：%d 位，間隔 %.1fs" % ("測試 " if mode == "test" else "全量 ", len(todo), delay))
    cookie = cookie_header()
    ok = failed = 0
    stopped = False
    try:
        for i, t in enumerate(todo, 1):
            if not state["ub"]["running"]:
                stopped = True
                ub_log("已由使用者停止", "warn")
                break
            try:
                unblock_one(t["mid"], cookie)
                ok += 1
                ub_log("[%d/%d] %s (mid=%s) 解封成功" % (i, len(todo), t["uname"], t["mid"]), "ok")
            except HTTPError as e:
                failed += 1
                ub_log("[%d/%d] %s HTTP %d" % (i, len(todo), t["uname"], e.code), "error")
                if e.code in (403, 412):
                    with lock:
                        state["ub"]["error"] = "HTTP %d" % e.code
                    ub_log("遇到 HTTP %d，停止以避免風險" % e.code, "error")
                    break
            except Exception as e:
                msg = str(e)
                failed += 1
                ub_log("[%d/%d] %s %s" % (i, len(todo), t["uname"], msg), "error")
                if any(c in msg for c in ("-412", "-403", "-101")):
                    with lock:
                        state["ub"]["error"] = msg
                    ub_log("偵測到風控 / 登入錯誤，停止以避免風險", "error")
                    break
            with lock:
                state["ub"]["done"] = i
                state["ub"]["failed"] = failed
            if i % 25 == 0:
                ub_log("進度 %d/%d，成功 %d，失敗 %d" % (i, len(todo), ok, failed))
            time.sleep(delay)
        # 總數覆核
        if not stopped and mode in ("test", "full"):
            try:
                d = fetch_page(1, 1, cookie)
                with lock:
                    state["ub"]["verify_total"] = d.get("total")
                ub_log("總數覆核：目前黑名單 %s 位（原 %s）" % (d.get("total"), state["total"]), "ok")
            except Exception as e:
                ub_log("總數覆核失敗：%s" % e, "warn")
    finally:
        with lock:
            ub = state["ub"]
            ub["running"] = False
            ub["finished_at"] = time.time()
            ub["done"] = ok
            ub["failed"] = failed
            if stopped:
                ub["phase"] = "stopped"
            elif ub["phase"] in ("testing", "full"):
                ub["phase"] = "error" if ub["error"] else "done"
        ub_log("結束：成功 %d，失敗 %d" % (ok, failed), "ok")


# ---------------------------------------------------------------------------
# HTML（內嵌）
# ---------------------------------------------------------------------------
HTML = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bilibili 黑名單工具 · 本機版</title>
<style>
  :root{
    --bg:#f4f6fb; --card:#fff; --ink:#1f2937; --muted:#6b7280;
    --line:#e5e7eb; --accent:#4f46e5; --accent2:#0ea5e9;
    --ok:#16a34a; --warn:#d97706; --err:#dc2626;
    --shadow:0 1px 3px rgba(16,24,40,.08),0 8px 24px rgba(16,24,40,.06);
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft JhengHei",sans-serif;
       font-size:14px;line-height:1.5}
  .wrap{max-width:1200px;margin:0 auto;padding:26px 20px 60px}
  header{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:20px}
  h1{margin:0;font-size:22px;letter-spacing:.2px}
  .sub{color:var(--muted);font-size:13px;margin-top:6px}
  .pill{display:inline-flex;align-items:center;gap:8px;background:#eef2ff;color:var(--accent);
        border:1px solid #dbe4ff;padding:6px 12px;border-radius:999px;font-size:12px;font-weight:600}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--accent)}
  .grid{display:grid;grid-template-columns:340px 1fr;gap:18px;align-items:start}
  @media(max-width:900px){.grid{grid-template-columns:1fr}}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);margin-bottom:18px}
  .card .hd{padding:13px 18px;border-bottom:1px solid var(--line);font-weight:700;font-size:14px;
            display:flex;align-items:center;justify-content:space-between;gap:8px}
  .card .bd{padding:18px}
  label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:0 0 6px}
  input[type=password],input[type=number],textarea.in{width:100%;padding:10px 12px;border:1px solid var(--line);
        border-radius:9px;font-size:14px;background:#fff;color:var(--ink);outline:none}
  input:focus,textarea.in:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(79,70,229,.12)}
  textarea.in{height:62px;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:12px}
  .field{margin-bottom:14px}
  .row{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .hint{font-size:11px;color:var(--muted);margin-top:5px}
  .btns{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:6px}
  .btns.three{grid-template-columns:1fr 1fr 1fr}
  button{border:0;border-radius:9px;padding:11px 10px;font-size:13px;font-weight:700;cursor:pointer;transition:.15s;background:#f3f4f6;color:var(--ink)}
  button:disabled{opacity:.45;cursor:not-allowed}
  .primary{background:var(--accent);color:#fff} .primary:hover:not(:disabled){background:#4338ca}
  .danger{background:#fee2e2;color:#b91c1c} .danger.solid{background:#dc2626;color:#fff}
  .ghost{background:#eef2ff;color:var(--accent)}
  .stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
  @media(max-width:700px){.stats{grid-template-columns:repeat(2,1fr)}}
  .stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:var(--shadow)}
  .stat .k{font-size:12px;color:var(--muted);font-weight:600}
  .stat .v{font-size:23px;font-weight:800;margin-top:4px;letter-spacing:.3px}
  .bar{height:9px;background:#eef2f7;border-radius:999px;overflow:hidden;margin:2px 0 16px}
  .bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent2),var(--accent));border-radius:999px;transition:width .3s}
  .bar.ub>i{background:linear-gradient(90deg,#f59e0b,#dc2626)}
  .status{display:inline-flex;align-items:center;gap:7px;font-size:12px;font-weight:700;padding:5px 10px;border-radius:999px;background:#f3f4f6;color:var(--muted)}
  .status.running{background:#dbeafe;color:#1d4ed8}.status.done{background:#dcfce7;color:#15803d}
  .status.error{background:#fee2e2;color:#b91c1c}.status.stopped{background:#fef3c7;color:#b45309}
  .status.testing,.status.full{background:#ffedd5;color:#c2410c}
  .log{background:#0b1220;color:#cbd5e1;border-radius:0 0 14px 14px;padding:14px 16px;height:190px;overflow:auto;
       font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;line-height:1.7}
  .log .t{color:#64748b;margin-right:8px}
  .log .ok{color:#86efac}.log .warn{color:#fcd34d}.log .error{color:#fca5a5}
  .result textarea{width:100%;height:92px;resize:vertical;padding:12px;border:1px solid var(--line);border-radius:9px;
           font-family:ui-monospace,Consolas,monospace;font-size:12px;color:var(--ink);white-space:pre-wrap;word-break:break-all;background:#fff}
  .footnote{font-size:11px;color:var(--muted);margin-top:12px}
  code{background:#f3f4f6;padding:1px 5px;border-radius:5px;font-size:12px}
  .warnbox{background:#fffbeb;border:1px solid #fde68a;color:#92400e;padding:10px 12px;border-radius:9px;font-size:12px;margin-bottom:14px}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Bilibili 黑名單工具</h1>
      <div class="sub">本機單機版 · 純 Python 標準庫 · 免 WorkBuddy · 抓取 + 解封（先測 10 位）</div>
    </div>
    <span class="pill"><span class="dot"></span> Cookie 不落地</span>
  </header>

  <div class="grid">
    <!-- 輸入 -->
    <section>
      <div class="card">
        <div class="hd">① 輸入參數</div>
        <div class="bd">
          <div class="field">
            <label>Cookie / 參數（貼任一種格式）</label>
            <textarea class="in" id="creds" placeholder="SESSDATA=xxx; bili_jct=yyy&#10;或：SESSDATA,bili_jct&#10;或：xxx,yyy"></textarea>
            <div class="hint">會自動解析到右下方兩欄；也可直接在下方填。</div>
          </div>
          <div class="row field">
            <div>
              <label>SESSDATA</label>
              <input type="password" id="sessdata" placeholder="自動或手動" autocomplete="off">
            </div>
            <div>
              <label>bili_jct</label>
              <input type="password" id="bili_jct" placeholder="自動或手動" autocomplete="off">
            </div>
          </div>
          <div class="row field">
            <div>
              <label>起始頁 from</label>
              <input type="number" id="pfrom" value="1" min="1">
            </div>
            <div>
              <label>結束頁 to</label>
              <input type="number" id="pto" value="1" min="1">
            </div>
          </div>
          <div class="row field">
            <div>
              <label>每頁 ps（≤50）</label>
              <input type="number" id="ps" value="50" min="1" max="50">
            </div>
            <div>
              <label>解封間隔（秒）</label>
              <input type="number" id="delay" value="1.2" min="0" step="0.1">
            </div>
          </div>
          <div class="btns">
            <button class="primary" id="btnStart">② 開始抓取</button>
            <button class="danger" id="btnStop" disabled>停止抓取</button>
          </div>
          <div class="footnote">
            取得 Cookie：登入 <code>bilibili.com</code> → F12 → Network → 任一請求 → Request Headers → 複製整行 cookie。<br>
            Cookie 請勿貼到公開場合。
          </div>
        </div>
      </div>
    </section>

    <!-- 右側 -->
    <section>
      <div class="stats">
        <div class="stat"><div class="k">黑名單總數 (API)</div><div class="v" id="sTotal">—</div></div>
        <div class="stat"><div class="k">已抓 / 預計頁數</div><div class="v" id="sPages">0 / 0</div></div>
        <div class="stat"><div class="k">已收集 uname</div><div class="v" id="sCollected">0</div></div>
        <div class="stat"><div class="k">抓取狀態</div><div class="v"><span class="status" id="sStatus">待機</span></div></div>
      </div>
      <div class="bar"><i id="progress"></i></div>

      <div class="card">
        <div class="hd">抓取 process</div>
        <div class="bd" style="padding:0"><div class="log" id="log"></div></div>
      </div>

      <!-- 解封 -->
      <div class="card">
        <div class="hd"><span>③ 解封（先測 10 位）</span><span class="status" id="ubStatus">待機</span></div>
        <div class="bd">
          <div class="warnbox">此流程會<strong>實際修改帳號</strong>。請依序：試算 → 測試 10 位 → 確認無誤後全量。</div>
          <div class="stats" style="grid-template-columns:repeat(4,1fr);margin-bottom:14px">
            <div class="stat" style="box-shadow:none"><div class="k">可解封對象</div><div class="v" id="ubTargets">0</div></div>
            <div class="stat" style="box-shadow:none"><div class="k">成功 / 失敗</div><div class="v" id="ubOK">0 / 0</div></div>
            <div class="stat" style="box-shadow:none"><div class="k">進度</div><div class="v" id="ubProg">0 / 0</div></div>
            <div class="stat" style="box-shadow:none"><div class="k">覆核總數</div><div class="v" id="ubVerify">—</div></div>
          </div>
          <div class="bar ub"><i id="ubProgress"></i></div>
          <div class="btns three">
            <button class="ghost" id="btnDry">試算</button>
            <button class="ghost" id="btnTest">測試 10 位</button>
            <button class="danger solid" id="btnFull">全量解封</button>
          </div>
          <div class="log" id="ubLog" style="margin-top:14px;border-radius:12px"></div>
        </div>
      </div>

      <!-- 結果 -->
      <div class="card result">
        <div class="hd" style="justify-content:space-between">
          <span>④ 匯出 uname（<code>|</code> 串接單行）</span>
          <span style="font-weight:600;color:var(--muted);font-size:12px" id="charCount">0 字元</span>
        </div>
        <div class="bd">
          <textarea id="result" readonly placeholder="抓取完成後顯示於此…"></textarea>
          <div class="btns">
            <button class="ghost" id="btnCopy">複製</button>
            <button class="ghost" id="btnDownload">下載 .txt</button>
          </div>
        </div>
      </div>
    </section>
  </div>
</div>

<script>
(function(){
  const $ = id => document.getElementById(id);
  let timer = null;
  const LABEL = {idle:'待機',running:'抓取中',done:'完成',error:'錯誤',stopped:'已停止'};
  const CLS   = {idle:'',running:'running',done:'done',error:'error',stopped:'stopped'};
  const UB_LABEL = {idle:'待機',dry:'試算完成',testing:'測試中',full:'全量執行中',done:'完成',error:'錯誤',stopped:'已停止'};
  const UB_CLS   = {idle:'',dry:'done',testing:'testing',full:'full',done:'done',error:'error',stopped:'stopped'};

  function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
  function parseCreds(raw){
    raw=(raw||'').trim(); if(!raw) return {sd:'',bj:''};
    let sd='',bj='';
    let m=raw.match(/SESSDATA\s*[=:]\s*([^;\s,&]+)/i); if(m) sd=m[1];
    m=raw.match(/bili_jct\s*[=:]\s*([^;\s,&]+)/i); if(m) bj=m[1];
    if(!sd||!bj){
      let parts=raw.split(/[;,，\s]+/).filter(Boolean)
                  .map(p=>p.replace(/^(SESSDATA|bili_jct)\s*[=:]\s*/i,''));
      if(!sd&&parts[0]) sd=parts[0];
      if(!bj&&parts[1]) bj=parts[1];
    }
    return {sd,bj};
  }
  $('creds').addEventListener('input',()=>{
    const p=parseCreds($('creds').value);
    if(p.sd) $('sessdata').value=p.sd;
    if(p.bj) $('bili_jct').value=p.bj;
  });

  function setStatus(phase){
    const el=$('sStatus'); el.textContent=LABEL[phase]||phase; el.className='status '+(CLS[phase]||'');
    const busy=phase==='running';
    ['sessdata','bili_jct','pfrom','pto','ps'].forEach(id=>$(id).disabled=busy);
    $('btnStart').disabled=busy; $('btnStop').disabled=!busy;
  }
  function setUBStatus(u){
    const el=$('ubStatus'); el.textContent=UB_LABEL[u.phase]||u.phase; el.className='status '+(UB_CLS[u.phase]||'');
    const busy=!!u.running;
    $('btnDry').disabled=busy; $('btnTest').disabled=busy; $('btnFull').disabled=busy;
  }
  function renderLog(id,logs){
    const box=$(id);
    box.innerHTML=logs.map(l=>'<div class="'+l.level+'"><span class="t">'+l.t+'</span>'+esc(l.msg)+'</div>').join('');
    box.scrollTop=box.scrollHeight;
  }
  async function poll(){
    try{
      const r=await fetch('/api/status',{cache:'no-store'}); const s=await r.json();
      setStatus(s.phase);
      $('sTotal').textContent=s.total?Number(s.total).toLocaleString():'—';
      $('sPages').textContent=s.pages_done+' / '+s.pages_planned;
      $('sCollected').textContent=Number(s.collected).toLocaleString();
      $('progress').style.width=(s.pages_planned?Math.min(100,s.pages_done/s.pages_planned*100):0)+'%';
      renderLog('log',s.logs||[]);
      if(s.uname!==undefined&&$('result').value!==s.uname){
        $('result').value=s.uname; $('charCount').textContent=s.uname.length.toLocaleString()+' 字元';
      }
      const u=s.ub||{};
      setUBStatus(u);
      $('ubTargets').textContent=Number(s.targets_count||0).toLocaleString();
      $('ubOK').textContent=(u.done||0)+' / '+(u.failed||0);
      $('ubProg').textContent=(u.done||0)+' / '+(u.planned||0);
      $('ubVerify').textContent=u.verify_total!=null?Number(u.verify_total).toLocaleString():'—';
      $('ubProgress').style.width=(u.planned?Math.min(100,((u.done||0)+(u.failed||0))/u.planned*100):0)+'%';
      renderLog('ubLog',u.logs||[]);
      if((s.phase==='done'||s.phase==='error'||s.phase==='stopped') && (u.phase==='done'||u.phase==='error'||u.phase==='stopped'||u.phase==='idle')){
        if(timer){clearInterval(timer);timer=null;}
      }
    }catch(e){}
  }
  function startPoll(){ if(timer)clearInterval(timer); timer=setInterval(poll,600); poll(); }

  $('btnStart').onclick=async()=>{
    const p=parseCreds($('creds').value);
    const body={creds:$('creds').value, sessdata:p.sd||$('sessdata').value.trim(),
      bili_jct:p.bj||$('bili_jct').value.trim(), from:+$('pfrom').value, to:+$('pto').value, ps:+$('ps').value};
    const r=await fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json(); if(!r.ok){alert(j.error||'啟動失敗');return;}
    $('result').value=''; $('charCount').textContent='0 字元';
    setStatus('running'); startPoll();
  };
  async function doUnblock(mode){
    if(mode==='test'&&!confirm('即將實際解封前 10 位（會修改帳號），確定繼續？')) return;
    if(mode==='full'&&!confirm('即將解封『全部』targets（會修改帳號且不可回復），確定繼續？')) return;
    const r=await fetch('/api/unblock',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({mode:mode,limit:10,delay:+$('delay').value})});
    const j=await r.json(); if(!r.ok){alert(j.error||'失敗');return;}
    startPoll();
  }
  $('btnDry').onclick=()=>doUnblock('dry');
  $('btnTest').onclick=()=>doUnblock('test');
  $('btnFull').onclick=()=>doUnblock('full');
  $('btnStop').onclick=async()=>{await fetch('/api/stop',{method:'POST'});setStatus('stopped');};
  $('btnCopy').onclick=async()=>{
    const t=$('result').value; if(!t){alert('尚無結果');return;}
    try{await navigator.clipboard.writeText(t);}catch(e){$('result').select();document.execCommand('copy');}
    $('btnCopy').textContent='已複製';setTimeout(()=>$('btnCopy').textContent='複製',1200);
  };
  $('btnDownload').onclick=()=>{
    const t=$('result').value; if(!t){alert('尚無結果');return;}
    const blob=new Blob([t],{type:'text/plain;charset=utf-8'}); const a=document.createElement('a');
    a.href=URL.createObjectURL(blob); a.download='blacklist_uname_'+$('pfrom').value+'_'+$('pto').value+'.txt';
    document.body.appendChild(a);a.click();document.body.removeChild(a);URL.revokeObjectURL(a.href);
  };
  setStatus('idle'); poll();
})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML, "text/html; charset=utf-8")
        elif path == "/api/status":
            with lock:
                snap = dict(state)
                snap["logs"] = list(state["logs"])
                snap["ub"] = dict(state["ub"])
                snap["ub"]["logs"] = list(state["ub"]["logs"])
                snap["targets_count"] = len(state["targets"])
                snap.pop("targets", None)   # 不回傳全部個資
            self._send(200, json.dumps(snap, ensure_ascii=False))
        elif path == "/api/result":
            with lock:
                snap = {k: state[k] for k in ("uname", "total", "collected",
                                              "pages_done", "phase", "error")}
            self._send(200, json.dumps(snap, ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self._json_body()
        if path == "/api/start":
            with lock:
                if state["running"]:
                    self._send(409, json.dumps({"error": "抓取進行中"}))
                    return
            sd, bj = parse_creds(body.get("creds", ""),
                                 body.get("sessdata", ""), body.get("bili_jct", ""))
            if not sd or not bj:
                self._send(400, json.dumps({"error": "請輸入 SESSDATA 與 bili_jct"}))
                return
            try:
                pfrom = int(body.get("from", 1))
                pto = int(body.get("to", 1))
                ps = max(1, min(50, int(body.get("ps", 50))))
            except Exception:
                self._send(400, json.dumps({"error": "頁碼參數錯誤"}))
                return
            _creds["sessdata"], _creds["bili_jct"] = sd, bj
            t = threading.Thread(target=worker, args=(sd, bj, pfrom, pto, ps), daemon=True)
            t.start()
            self._send(200, json.dumps({"ok": True}))
        elif path == "/api/unblock":
            with lock:
                if state["running"]:
                    self._send(409, json.dumps({"error": "請先等待抓取完成"}))
                    return
                if state["ub"]["running"]:
                    self._send(409, json.dumps({"error": "解封正在進行中"}))
                    return
                if not state["targets"]:
                    self._send(400, json.dumps({"error": "沒有 targets，請先抓取"}))
                    return
            mode = body.get("mode", "dry")
            if mode not in ("dry", "test", "full"):
                self._send(400, json.dumps({"error": "mode 錯誤"}))
                return
            try:
                limit = max(1, min(10, int(body.get("limit", 10))))
                delay = max(0.0, float(body.get("delay", 1.2)))
            except Exception:
                limit, delay = 10, 1.2
            t = threading.Thread(target=unblock_worker, args=(mode, limit, delay), daemon=True)
            t.start()
            self._send(200, json.dumps({"ok": True}))
        elif path == "/api/stop":
            with lock:
                state["running"] = False
                state["ub"]["running"] = False
            log("使用者請求停止", "warn")
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def log_message(self, *args):
        pass


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://127.0.0.1:%d/" % PORT
    print("本機工具已啟動：%s" % url)
    print("貼 Cookie → 抓取 → 試算 → 測試 10 位 → 全量。按 Ctrl+C 結束。")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已結束")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
