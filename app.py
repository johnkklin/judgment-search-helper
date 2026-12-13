# -*- coding: utf-8 -*-
"""
裁判書查詢小幫手

執行：python app.py（會自動在瀏覽器打開 http://127.0.0.1:8765）

用法一（快捷鍵）：在任何程式選取含裁判字號的文字，例如「最高法院110年度台上字第1號」，
  按 Ctrl+Alt+J → 自動查詢並打開全文，可再下載 PDF 或文字。
  也可以選取整篇文章：會找出所有字號、自動一一查完，再勾選一次下載。
用法二：把文字（或整篇文章）貼到「快速查字號」框框，按 Enter。
用法三：展開「進階條件查詢」，用法院、日期、關鍵字等條件查。
檔案會存到本程式旁的「裁判書下載」資料夾，同時也會由瀏覽器下載。
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import traceback
import uuid
import webbrowser
import zipfile
from dataclasses import asdict
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import quote, urlparse

from fjud import FjudClient, FjudError, Query, COURTS, SYSTEMS, safe_filename
from cite import find_citations
import hotkey

HOST, PORT = "127.0.0.1", int(os.environ.get("FJUD_PORT", "8765"))
HERE = os.path.dirname(os.path.abspath(__file__))
OUTDIR = os.environ.get("FJUD_OUT", os.path.join(HERE, "裁判書下載"))
MAX_BATCH = 50
HOTKEY = os.environ.get("FJUD_HOTKEY", hotkey.DEFAULT_HOTKEY)
HOTKEY_STATE = {"ok": False, "msg": ""}

# 快捷鍵抓到的文字可能是一整篇文章，太長不能放在網址裡 → 先存在記憶體，網址只帶代號
STASH: dict[str, str] = {}


def stash(text: str) -> str:
    key = uuid.uuid4().hex[:12]
    STASH[key] = text[:300000]
    while len(STASH) > 30:
        STASH.pop(next(iter(STASH)))
    return key


def best_matches(cite: dict, items: list) -> tuple[list[int], bool]:
    """找出最符合字號的那幾筆，回傳 (索引, 是否為推定)。
    - 只有一筆結果 → 就是它
    - 字號寫了「民事/刑事」「判決/裁定」→ 依此比對
    - 都沒寫、而同字號只有一筆「判決」→ 推定是那筆判決（引用字號未註明時多指判決）"""
    if len(items) == 1:
        return [0], False
    kind, typ = cite.get("kind") or "", cite.get("type") or ""
    scores = [(1 if kind and kind in it.title else 0) + (1 if typ and typ in it.title else 0) for it in items]
    if scores and max(scores) > 0:
        return [i for i, sc in enumerate(scores) if sc == max(scores)], False
    if not typ:
        judg = [i for i, it in enumerate(items) if "判決" in it.title]
        if len(judg) == 1:
            return judg, True
    return [], False

# Playwright 的同步 API 只能在同一個執行緒用；HTTPServer 是單執行緒，剛好。
client = FjudClient(headless=os.environ.get("FJUD_SHOW") != "1")


def build_page() -> str:
    court_opts = "".join(f'<option value="{c}">{n}</option>' for c, n in COURTS)
    sys_boxes = "".join(
        f'<label class="chk"><input type="checkbox" name="sys" value="{c}">{n}</label>' for c, n in SYSTEMS)
    if HOTKEY_STATE["ok"]:
        hk = f"在任何地方選取含裁判字號的文字，按 <kbd>{hotkey.describe(HOTKEY)}</kbd> 就會自動查詢。"
    else:
        hk = "快捷鍵未啟用（原因見程式視窗），請把文字貼到上面的框框。"
    return (PAGE.replace("{{COURTS}}", court_opts).replace("{{SYSTEMS}}", sys_boxes)
            .replace("{{OUTDIR}}", OUTDIR.replace("&", "&amp;").replace("<", "&lt;"))
            .replace("{{HOTKEY}}", hk))


class Handler(BaseHTTPRequestHandler):
    server_version = "FjudHelper/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- 工具 ----
    def _send(self, code, body: bytes, ctype: str, headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def _local_only(self) -> bool:
        # 只接受本機網頁呼叫，避免其他網站藉由瀏覽器操控本程式
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
            self._json({"error": "forbidden"}, 403)
            return False
        return True

    # ---- 路由 ----
    def do_GET(self):
        if urlparse(self.path).path in ("/", "/index.html"):
            return self._send(200, build_page().encode("utf-8"), "text/html; charset=utf-8")
        if self.path == "/favicon.ico":
            return self._send(204, b"", "text/plain")
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._local_only():
            return
        try:
            data = self._body()
            if self.path == "/api/parse":
                cites = find_citations(data.get("text", ""))
                return self._json({"citations": [c.to_dict() for c in cites]})
            if self.path == "/api/stash":
                return self._json({"text": STASH.get(data.get("t", ""), "")})
            if self.path == "/api/resolve":
                return self._resolve(data.get("cite") or {})
            if self.path == "/api/search":
                return self._search(data)
            if self.path == "/api/text":
                return self._text(data)
            if self.path == "/api/download":
                return self._download(data)
            if self.path == "/api/open-folder":
                return self._open_folder()
            self._json({"error": "not found"}, 404)
        except FjudError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            # 瀏覽器可能卡住了，重開一個
            client.close()
            self._json({"error": f"發生錯誤：{e}"}, 500)

    def _search(self, d):
        if d.get("list_url") and d.get("page"):
            r = client.open_list(d["list_url"], int(d["page"]))
        else:
            q = Query(
                kw=d.get("kw", ""), court=d.get("court", ""), systems=d.get("systems") or [],
                year=d.get("year", ""), case_word=d.get("case_word", ""),
                no=d.get("no", ""), no_end=d.get("no_end", ""),
                date_from=d.get("date_from", ""), date_to=d.get("date_to", ""),
                title=d.get("title", ""), jmain=d.get("jmain", ""))
            r = client.search(q)
        self._json(asdict(r))

    def _resolve(self, c):
        """查一個字號（批次模式用）。"""
        if not (c.get("year") and c.get("word") and c.get("no")):
            raise FjudError("字號不完整")
        r = client.search(Query(court=c.get("court", ""), year=c["year"], case_word=c["word"],
                                no=c["no"], no_end=c.get("no_end", "")))
        d = asdict(r)
        d["best"], d["guess"] = best_matches(c, r.items)
        self._json(d)

    def _text(self, d):
        j = client.fetch(d["url"], want_pdf=False, want_text=True)
        self._json({"title": j.title, "date": j.date, "reason": j.reason, "text": j.text})

    def _download(self, d):
        urls = d.get("urls") or []
        want_pdf, want_txt = bool(d.get("pdf")), bool(d.get("txt"))
        if not urls or not (want_pdf or want_txt):
            raise FjudError("沒有選擇要下載的項目。")
        if len(urls) > MAX_BATCH:
            raise FjudError(f"一次最多下載 {MAX_BATCH} 筆，請分批。")
        files, errors = [], []          # (檔名, bytes)
        merged_txt = []
        for u in urls:
            try:
                j = client.fetch(u, want_pdf=want_pdf, want_text=want_txt)
            except FjudError as e:
                errors.append(f"{u}\n  {e}")
                continue
            for p in FjudClient.save(j, OUTDIR, pdf=want_pdf, txt=want_txt):
                with open(p, "rb") as f:
                    files.append((os.path.basename(p), f.read()))
            if want_txt and j.text:
                merged_txt.append(j.text)
        if not files:
            raise FjudError("全部下載失敗：\n" + "\n".join(errors))

        if len(files) == 1 and not errors:
            name, body = files[0]
            ctype = "application/pdf" if name.endswith(".pdf") else "text/plain; charset=utf-8"
        else:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                used = set()
                for n, b in files:
                    k = n
                    i = 2
                    while k in used:
                        root, ext = os.path.splitext(n)
                        k = f"{root}_{i}{ext}"
                        i += 1
                    used.add(k)
                    z.writestr(k, b)
                if want_txt and len(merged_txt) > 1:
                    sep = "\n" + "=" * 40 + "\n\n"
                    z.writestr("全部文字合併.txt", ("﻿" + sep.join(merged_txt)).encode("utf-8"))
                if errors:
                    z.writestr("下載失敗清單.txt", ("﻿" + "\n".join(errors)).encode("utf-8"))
            name, body, ctype = f"裁判書_{len(urls)}筆.zip", buf.getvalue(), "application/zip"
        self._send(200, body, ctype, {
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "X-Saved-Count": str(len(files)),
            "X-Error-Count": str(len(errors)),
        })

    def _open_folder(self):
        os.makedirs(OUTDIR, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(OUTDIR)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                os.system(f'open "{OUTDIR}"')
            else:
                os.system(f'xdg-open "{OUTDIR}" >/dev/null 2>&1 &')
        except Exception:
            pass
        self._json({"ok": True, "path": OUTDIR})


PAGE = r"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>裁判書查詢小幫手</title>
<style>
 :root{--c:#1f5f8b;--bg:#f5f7fa;--line:#d9dee5}
 *{box-sizing:border-box} body{margin:0;font-family:"Microsoft JhengHei","PingFang TC","Noto Sans TC",sans-serif;background:var(--bg);color:#222}
 header{background:var(--c);color:#fff;padding:14px 24px;font-size:20px;font-weight:bold}
 header small{font-weight:normal;font-size:13px;opacity:.85;margin-left:10px}
 main{max-width:1150px;margin:18px auto;padding:0 16px}
 .card{background:#fff;border:1px solid var(--line);border-radius:8px;padding:16px 18px;margin-bottom:16px}
 .grid{display:grid;grid-template-columns:110px 1fr 110px 1fr;gap:10px 12px;align-items:center}
 .grid label.k{text-align:right;color:#555;font-size:14px}
 input[type=text],select{width:100%;padding:7px 9px;border:1px solid #bcc4ce;border-radius:5px;font-size:15px}
 .row{display:flex;gap:6px;align-items:center} .row input{width:auto;flex:1;min-width:0}
 .chk{margin-right:12px;font-size:15px;white-space:nowrap} .span3{grid-column:2 / span 3}
 button{font-size:15px;padding:8px 16px;border-radius:5px;border:1px solid #9aa5b1;background:#fff;cursor:pointer}
 button.p{background:var(--c);color:#fff;border-color:var(--c)} button.g{background:#2e7d32;color:#fff;border-color:#2e7d32}
 button:disabled{opacity:.5;cursor:wait} button.s{padding:4px 9px;font-size:13px}
 .bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}
 .hint{color:#777;font-size:13px}
 table{width:100%;border-collapse:collapse;font-size:14px} th,td{border-bottom:1px solid var(--line);padding:7px 6px;text-align:left;vertical-align:top}
 th{background:#eef2f6;position:sticky;top:0} tr:hover td{background:#fafcff}
 .sum{color:#666;font-size:12.5px;margin-top:3px;line-height:1.45} td a{color:var(--c);text-decoration:none} td a:hover{text-decoration:underline}
 #status{min-height:22px;font-size:14px;margin:6px 0} .err{color:#c62828;white-space:pre-wrap} .ok{color:#2e7d32}
 .spin{display:inline-block;width:14px;height:14px;border:2px solid #ccc;border-top-color:var(--c);border-radius:50%;animation:r 0.8s linear infinite;vertical-align:-2px;margin-right:6px}
 @keyframes r{to{transform:rotate(360deg)}}
 #modal{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;align-items:center;justify-content:center;z-index:9}
 #modal .box{background:#fff;width:min(900px,94vw);height:86vh;border-radius:8px;display:flex;flex-direction:column}
 #modal .hd{padding:10px 14px;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}
 #modal .hd b{flex:1} #modal pre{flex:1;overflow:auto;margin:0;padding:14px 18px;white-space:pre-wrap;font-family:inherit;font-size:15px;line-height:1.7}
 textarea{width:100%;padding:8px 10px;border:1px solid #bcc4ce;border-radius:5px;font-size:15px;font-family:inherit;resize:vertical}
 .quick{border:2px solid var(--c)} .quick h3{margin:0 0 8px;font-size:16px;color:var(--c)}
 kbd{background:#eef2f6;border:1px solid #bcc4ce;border-bottom-width:2px;border-radius:4px;padding:1px 6px;font-family:inherit;font-size:13px}
 tr.best td{background:#fff8e1}
 tr.grp td{background:#eef4fa;border-top:2px solid #c9d6e3;font-size:14.5px} .st{margin-left:10px;font-size:13px}
 .st.ok{color:#2e7d32} .st.warn{color:#b26a00} .st.bad{color:#c62828} .st.skip{color:#888} .st.run{color:var(--c)}
 tr.sub td:first-child{padding-left:14px} tr.best td:nth-child(3) a{font-weight:bold}
 details.adv>summary{cursor:pointer;color:var(--c);font-weight:bold;margin-bottom:10px}
 @media (max-width:760px){.grid{grid-template-columns:90px 1fr}.span3{grid-column:2}}
</style></head><body>
<header>裁判書查詢小幫手<small>資料來源：司法院裁判書查詢系統</small></header>
<main>
<div class="card quick">
 <h3>⚡ 快速查字號</h3>
 <textarea id="cite" rows="2" placeholder="貼上或輸入含裁判字號的文字，例如：最高法院110年度台上字第1號判決。也可以整篇文章貼進來，會自動找出並查完所有字號。"></textarea>
 <div class="bar" style="margin-top:8px">
  <button class="p" id="btnCite">🔎 找字號並查詢</button>
  <span class="hint">{{HOTKEY}}</span>
 </div>
</div>

<details class="card adv" id="advBox"><summary>進階條件查詢（法院、類別、日期、關鍵字…）</summary>
 <div class="grid">
  <label class="k">全文關鍵字</label>
  <div class="span3"><input type="text" id="kw" placeholder="例如：詐欺&amp;車手（&amp;=且、|=或、-=排除，同司法院語法）"></div>
  <label class="k">法院</label><div><select id="court">{{COURTS}}</select></div>
  <label class="k">案件類別</label><div>{{SYSTEMS}}</div>
  <label class="k">裁判字號</label>
  <div class="span3 row"><input type="text" id="year" placeholder="年度 如112" style="max-width:110px">年度
   <input type="text" id="case_word" placeholder="字別 如台上" style="max-width:130px">字第
   <input type="text" id="no" placeholder="號" style="max-width:100px">—<input type="text" id="no_end" placeholder="迄號(可空)" style="max-width:110px">號</div>
  <label class="k">裁判期間</label>
  <div class="span3 row">民國<input type="text" id="date_from" placeholder="起 如 112-01-01" style="max-width:170px">至
   <input type="text" id="date_to" placeholder="迄 如 112-12-31" style="max-width:170px"></div>
  <label class="k">裁判案由</label><div><input type="text" id="title" placeholder="例如：損害賠償"></div>
  <label class="k">裁判主文</label><div><input type="text" id="jmain" placeholder="例如：上訴駁回"></div>
 </div>
 <div class="bar">
  <button class="p" id="btnSearch">🔍 查詢</button>
  <button id="btnClear">清除條件</button>
  <span class="hint">任一欄位有填即可查詢；按 Enter 也會查詢。</span>
 </div>
</details>

<div id="status"></div>

<div class="card" id="batchCard" style="display:none">
 <div class="bar" style="margin-top:0">
  <b id="bInfo"></b><span style="flex:1"></span>
  <button id="bStop" style="display:none">⏹ 停止查詢</button>
 </div>
 <div class="bar">
  <button class="g" id="bPdf">⬇ 勾選的下載 PDF</button>
  <button class="g" id="bTxt">⬇ 勾選的下載文字</button>
  <button class="g" id="bBoth">⬇ PDF＋文字</button>
  <button id="bAll">全部勾選</button><button id="bNone">全部取消</button>
 </div>
 <div class="hint" style="margin-top:6px">黃底＝程式判斷最符合的；能確定唯一一筆時會自動勾選，其餘請自行勾選。PDF 取不到官方版時，會由全文轉製並在檔名標示「非官方PDF」。多筆下載的 zip 內附「全部文字合併.txt」。</div>
 <div style="margin-top:10px;max-height:66vh;overflow:auto">
 <table><thead><tr><th style="width:34px"></th><th>文章中的字號／查到的裁判</th><th style="width:88px">日期</th><th style="width:150px">案由</th><th style="width:150px">操作</th></tr></thead>
 <tbody id="btb"></tbody></table></div>
</div>

<div class="card" id="resCard" style="display:none">
 <div class="bar" style="margin-top:0">
  <b id="resInfo"></b>
  <span style="flex:1"></span>
  <button id="prev">‹ 上一頁</button><span id="pageInfo"></span><button id="next">下一頁 ›</button>
 </div>
 <div class="bar">
  <label class="chk"><input type="checkbox" id="all">全選本頁</label>
  <button class="g" id="dlPdf">⬇ 勾選的下載 PDF</button>
  <button class="g" id="dlTxt">⬇ 勾選的下載文字</button>
  <button class="g" id="dlBoth">⬇ PDF＋文字</button>
  <button id="openDir">📂 開啟下載資料夾</button>
 </div>
 <div class="hint" style="margin-top:6px">檔案同時存到：{{OUTDIR}}</div>
 <div style="margin-top:10px;max-height:62vh;overflow:auto">
 <table><thead><tr><th style="width:34px"></th><th style="width:44px">序</th><th>裁判字號／摘要</th><th style="width:88px">日期</th><th style="width:150px">案由</th><th style="width:200px">單筆操作</th></tr></thead>
 <tbody id="tb"></tbody></table></div>
</div>
</main>

<div id="modal"><div class="box"><div class="hd"><b id="mTitle"></b>
 <button class="s" id="mCopy">複製全文</button><button class="s" id="mSave">存成文字檔</button><button class="s" id="mClose">關閉 ✕</button></div>
 <pre id="mText"></pre></div></div>

<script>
const $=s=>document.querySelector(s);
let state={list_url:'',page:1,pages:1,items:[]}, busy=false, curUrl='';
const F=['kw','court','year','case_word','no','no_end','date_from','date_to','title','jmain'];

function status(msg,cls){ $('#status').innerHTML = msg ? `<span class="${cls||''}">${msg}</span>` : ''; }
function loading(msg){ status(`<span class="spin"></span>${esc(msg)}`); }
function esc(s){ return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function setBusy(b){ busy=b; document.querySelectorAll('button').forEach(x=>{ if(!x.closest('#modal') && x.id!=='bStop') x.disabled=b; }); }

async function api(path, body, binary){
  const r = await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if(!r.ok){ let e; try{ e=(await r.json()).error }catch(_){ e='HTTP '+r.status } throw new Error(e); }
  return binary ? r : r.json();
}

async function search(page, fromCite){
  if(busy) return;
  if(!fromCite) curCite=null;
  $('#batchCard').style.display='none';
  const q={}; F.forEach(k=>q[k]=$('#'+k).value.trim());
  q.systems=[...document.querySelectorAll('input[name=sys]:checked')].map(x=>x.value);
  if(page){ q.list_url=state.list_url; q.page=page; }
  setBusy(true); loading(page?`讀取第 ${page} 頁…`:'查詢中，請稍候（第一次會比較久，需啟動瀏覽器）…');
  try{
    const r = await api('/api/search', q);
    state=r; render(); status('');
    if(!r.total) status((r.note||'查無資料')+(fromCite?`：${esc(fromCite.label)}（請確認字號，或該裁判未公開）`:''),'err');
  }catch(e){ status(esc(e.message),'err'); }
  setBusy(false);
  // 快速查字號：只有一筆最符合時，直接打開全文
  if(fromCite && state.total){
    const b=bestIdx(fromCite);
    if(state.items.length===1) view(0); else if(b.length===1) view(b[0]);
  }
}

let cites=[], curCite=null;
async function lookup(text){
  if(busy) return;
  text=(text??$('#cite').value).trim();
  if(!text){ status('請先貼上含裁判字號的文字。','err'); return; }
  $('#cite').value=text;
  let r; try{ r=await api('/api/parse',{text}); }catch(e){ status(esc(e.message),'err'); return; }
  cites=r.citations;
  if(!cites.length){ status('這段文字裡找不到裁判字號。字號格式例如：110年度台上字第1號','err'); return; }
  if(cites.length===1 && !cites[0].skip){ $('#batchCard').style.display='none'; runCite(0); }
  else batch();
}

// ---------- 批次模式：一整段文章裡的所有字號 ----------
let bItems=[], stopFlag=false;
async function batch(){
  if(busy) return;
  $('#resCard').style.display='none'; $('#batchCard').style.display='block';
  bItems=[]; stopFlag=false;
  $('#btb').innerHTML = cites.map((c,i)=>`<tr class="grp" id="g${i}"><td></td><td colspan="4"><b>${i+1}. ${esc(c.label)}</b><span class="st" id="s${i}">待查詢</span></td></tr>`).join('');
  const todo=cites.filter(c=>!c.skip).length;
  setBusy(true); $('#bStop').style.display='inline-block'; $('#bStop').disabled=false;
  let n=0, cnt={ok:0,warn:0,bad:0,skip:0,err:0};
  for(let i=0;i<cites.length;i++){
    const c=cites[i];
    if(c.skip){ setSt(i,'skip',`略過：${c.skip}`); cnt.skip++; continue; }
    if(stopFlag){ setSt(i,'skip','未查詢（已停止）'); continue; }
    n++; $('#bInfo').textContent=`查詢中… ${n} / ${todo}`; setSt(i,'run','查詢中…');
    try{
      const r=await api('/api/resolve',{cite:c});
      if(!r.total){ setSt(i,'bad','查無資料（字號可能有誤，或裁判未公開）'); cnt.bad++; continue; }
      const best=new Set(r.best), sure=r.best.length===1;   // 只有唯一最符合的才自動勾選
      const rows=r.items.map((it,k)=>{ const idx=bItems.push(it)-1; const hl=best.has(k), on=hl&&sure;
        return `<tr class="sub ${hl?'best':''}"><td><input type="checkbox" class="bpick" data-b="${idx}" ${on?'checked':''}></td>
          <td><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a> <span class="hint">${esc(it.size)}</span></td>
          <td>${esc(it.date)}</td><td>${esc(it.reason)}</td>
          <td style="white-space:nowrap"><button class="s" onclick="viewItem(bItems[${idx}])">看全文</button></td></tr>`; }).join('');
      $('#g'+i).insertAdjacentHTML('afterend', rows);
      const more = r.total>r.items.length ? `（共 ${r.total} 筆，只列前 ${r.items.length} 筆）` : '';
      if(sure && !r.guess){ setSt(i,'ok','✔ 找到'+more); cnt.ok++; }
      else if(sure){ setSt(i,'warn',`✔ 推定為其中唯一的判決（原文未註明判決/裁定，同字號共 ${r.total} 筆，請確認）`+more); cnt.ok++; }
      else { setSt(i,'warn',`同字號有 ${r.total} 筆${best.size?'，黃底為較符合的':''}，請勾選需要的`+more); cnt.warn++; }
    }catch(e){ setSt(i,'bad','查詢失敗：'+e.message); cnt.err++; }
  }
  setBusy(false); $('#bStop').style.display='none';
  $('#bInfo').textContent = `文章中共 ${cites.length} 個字號：找到 ${cnt.ok}、需選擇 ${cnt.warn}、查無 ${cnt.bad}`+(cnt.err?`、失敗 ${cnt.err}`:'')+(cnt.skip?`、略過 ${cnt.skip}`:'')+(stopFlag?'（已停止）':'');
  status('');
}
function setSt(i,cls,msg){ const e=$('#s'+i); e.className='st '+cls; e.textContent=msg; }
function bPicked(){ const seen=new Set(); return [...document.querySelectorAll('.bpick:checked')].map(x=>bItems[+x.dataset.b]).filter(it=>!seen.has(it.url)&&seen.add(it.url)); }
async function runCite(i){
  if(busy) return;
  const c=cites[i]; curCite=c;
  // 把字號填進進階表單，用同一套查詢
  F.forEach(k=>$('#'+k).value=''); document.querySelectorAll('input[name=sys]').forEach(x=>x.checked=false);
  $('#court').value=c.court||''; $('#year').value=c.year; $('#case_word').value=c.word; $('#no').value=c.no; $('#no_end').value=c.no_end||'';
  await search(0, c);
}
// 若字號有寫「民事/刑事」「判決/裁定」，找出最符合的那一筆
function bestIdx(c){
  if(!c || !state.items.length) return [];
  const score=it=>(c.kind&&it.title.includes(c.kind)?1:0)+(c.type&&it.title.includes(c.type)?1:0);
  const max=Math.max(...state.items.map(score));
  const idx=state.items.map((it,i)=>score(it)===max?i:-1).filter(i=>i>=0);
  return idx.length<state.items.length?idx:[];
}

function render(){
  $('#resCard').style.display='block';
  $('#resInfo').textContent = `共 ${state.total.toLocaleString()} 筆` + (state.note?`（${state.note}）`:'');
  $('#pageInfo').textContent = state.pages?` 第 ${state.page} / ${state.pages} 頁 `:'';
  $('#prev').style.visibility = state.page>1?'visible':'hidden';
  $('#next').style.visibility = state.page<state.pages?'visible':'hidden';
  $('#all').checked=false;
  const best=new Set(bestIdx(curCite));
  $('#tb').innerHTML = state.items.map((it,i)=>`<tr class="${best.has(i)?'best':''}">
    <td><input type="checkbox" class="pick" data-i="${i}"></td><td>${it.seq}</td>
    <td><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a> <span class="hint">${esc(it.size)}</span>
        ${it.summary?`<div class="sum">${esc(it.summary)}</div>`:''}</td>
    <td>${esc(it.date)}</td><td>${esc(it.reason)}</td>
    <td style="white-space:nowrap"><button class="s" onclick="one(${i},1,0)">PDF</button> <button class="s" onclick="one(${i},0,1)">文字</button> <button class="s" onclick="view(${i})">看全文</button></td></tr>`).join('');
}

function picked(){ return [...document.querySelectorAll('.pick:checked')].map(x=>state.items[+x.dataset.i]); }

async function download(items,pdf,txt){
  if(busy) return;
  if(!items.length){ status('請先勾選要下載的裁判。','err'); return; }
  setBusy(true); loading(`下載中（${items.length} 筆）…一般每筆數秒；大型判決網站產生 PDF 可能要一分鐘以上，請耐心等候`);
  try{
    const r = await api('/api/download',{urls:items.map(x=>x.url),pdf,txt},true);
    const blob = await r.blob();
    const cd = r.headers.get('Content-Disposition')||''; const m = cd.match(/filename\*=UTF-8''(.+)$/);
    const name = m?decodeURIComponent(m[1]):'download';
    const a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download=name; document.body.appendChild(a); a.click();
    setTimeout(()=>{URL.revokeObjectURL(a.href);a.remove();},5000);
    const ec=+(r.headers.get('X-Error-Count')||0);
    status(`完成：${name}`+(ec?`（${ec} 筆失敗，見壓縮檔內清單）`:''), ec?'err':'ok');
  }catch(e){ status(esc(e.message),'err'); }
  setBusy(false);
}
function one(i,pdf,txt){ download([state.items[i]],!!pdf,!!txt); }

function view(i){ return viewItem(state.items[i]); }
async function viewItem(it){
  if(busy) return; curUrl=it.url;
  setBusy(true); loading('讀取全文…');
  try{
    const r=await api('/api/text',{url:it.url});
    $('#mTitle').textContent=r.title||it.title; $('#mText').textContent=r.text; $('#modal').style.display='flex'; status('');
  }catch(e){ status(esc(e.message),'err'); }
  setBusy(false);
}
$('#mClose').onclick=()=>$('#modal').style.display='none';
$('#modal').onclick=e=>{ if(e.target.id==='modal') $('#modal').style.display='none'; };
$('#mCopy').onclick=async()=>{ try{ await navigator.clipboard.writeText($('#mText').textContent); $('#mCopy').textContent='已複製 ✓'; setTimeout(()=>$('#mCopy').textContent='複製全文',1500);}catch(_){ alert('無法自動複製，請手動選取。'); } };
$('#mSave').onclick=()=>{ $('#modal').style.display='none'; download([{url:curUrl}],false,true); };

$('#btnSearch').onclick=()=>search();
$('#btnClear').onclick=()=>{ F.forEach(k=>$('#'+k).value=''); document.querySelectorAll('input[name=sys]').forEach(x=>x.checked=false); };
$('#prev').onclick=()=>search(state.page-1); $('#next').onclick=()=>search(state.page+1);
$('#all').onchange=e=>document.querySelectorAll('.pick').forEach(x=>x.checked=e.target.checked);
$('#dlPdf').onclick=()=>download(picked(),true,false);
$('#dlTxt').onclick=()=>download(picked(),false,true);
$('#dlBoth').onclick=()=>download(picked(),true,true);
$('#openDir').onclick=()=>api('/api/open-folder',{}).catch(()=>{});
document.querySelectorAll('.card input[type=text]').forEach(x=>x.addEventListener('keydown',e=>{ if(e.key==='Enter') search(); }));
$('#btnCite').onclick=()=>lookup();
$('#bStop').onclick=()=>{ stopFlag=true; $('#bStop').disabled=true; $('#bInfo').textContent+='（停止中，完成目前這筆後停止）'; };
$('#bPdf').onclick=()=>download(bPicked(),true,false);
$('#bTxt').onclick=()=>download(bPicked(),false,true);
$('#bBoth').onclick=()=>download(bPicked(),true,true);
$('#bAll').onclick=()=>document.querySelectorAll('.bpick').forEach(x=>x.checked=true);
$('#bNone').onclick=()=>document.querySelectorAll('.bpick').forEach(x=>x.checked=false);
$('#cite').addEventListener('keydown',e=>{ if(e.key==='Enter' && !e.shiftKey){ e.preventDefault(); lookup(); } });
// 由快捷鍵開啟時，網址帶 ?t=代號（文字暫存在程式裡）；也接受 ?q=文字
(async()=>{ const P=new URLSearchParams(location.search); let q=P.get('q');
  if(P.get('t')!==null){ try{ q=(await api('/api/stash',{t:P.get('t')})).text; }catch(_){ q=''; } }
  if(q!==null){ history.replaceState(null,'','/'); if(q.trim()) lookup(q); else status('沒有取得選取的文字：請先用滑鼠選取裁判字號（或整篇文章），再按快捷鍵。','err'); }
  else $('#cite').focus(); })();
</script></body></html>"""


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    try:
        srv = HTTPServer((HOST, PORT), Handler)
    except OSError:
        print(f"連接埠 {PORT} 已被使用，可能程式已經在執行。請直接開啟 http://{HOST}:{PORT}")
        webbrowser.open(f"http://{HOST}:{PORT}")
        return
    url = f"http://{HOST}:{PORT}"
    if os.environ.get("FJUD_NO_HOTKEY") != "1":
        try:
            hotkey.start(lambda text: webbrowser.open(f"{url}/?t={stash(text)}"), HOTKEY)
            HOTKEY_STATE["ok"] = True
        except Exception as e:
            HOTKEY_STATE["msg"] = str(e)[:80]
    print(f"裁判書查詢小幫手已啟動：{url}\n下載資料夾：{OUTDIR}")
    if HOTKEY_STATE["ok"]:
        print(f"快捷鍵：選取含裁判字號的文字後按 {hotkey.describe(HOTKEY)}")
    else:
        print(f"（快捷鍵未啟用：{HOTKEY_STATE['msg']}）")
    print("（關閉此視窗即可結束程式）")
    if os.environ.get("FJUD_NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        client.close()
        srv.server_close()


if __name__ == "__main__":
    main()
