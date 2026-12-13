# -*- coding: utf-8 -*-
"""
司法院「裁判書查詢」(https://judgment.judicial.gov.tw/FJUD/) 自動查詢核心模組

功能：
  - 依條件查詢（法院、類別、年度/字別/號、日期、案由、主文、全文關鍵字）
  - 取得查詢結果列表（含分頁）
  - 下載單筆裁判：官方 PDF 檔，以及網頁上的全部文字 (.txt)

網站有 bot-defense，直接用 requests 會被擋，所以這裡用 Playwright 開一個
真正的（無頭）瀏覽器去操作，行為跟人用瀏覽器查是一樣的。

也可以單獨當指令列工具用：
  python fjud.py --kw 詐欺 --court TPH --limit 3 --pdf --txt
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from dataclasses import dataclass, asdict, field
from urllib.parse import urljoin, unquote

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE = "https://judgment.judicial.gov.tw/FJUD/"
SITE = "https://judgment.judicial.gov.tw"

# 法院代碼（與網站下拉選單相同）
COURTS = [
    ("", "所有法院"),
    ("JCC", "憲法法庭"),
    ("TPC", "司法院刑事補償法庭"),
    ("TPU", "司法院－訴願決定"),
    ("TPS", "最高法院"),
    ("TPA", "最高行政法院(含改制前行政法院)"),
    ("TPP", "懲戒法院－懲戒法庭"),
    ("TPJ", "懲戒法院－職務法庭"),
    ("TPH", "臺灣高等法院"),
    ("001", "臺灣高等法院－訴願決定"),
    ("TPB", "臺北高等行政法院 高等庭"),
    ("TPT", "臺北高等行政法院 地方庭"),
    ("TCB", "臺中高等行政法院 高等庭"),
    ("TCT", "臺中高等行政法院 地方庭"),
    ("KSB", "高雄高等行政法院 高等庭"),
    ("KST", "高雄高等行政法院 地方庭"),
    ("IPC", "智慧財產及商業法院"),
    ("TCH", "臺灣高等法院 臺中分院"),
    ("TNH", "臺灣高等法院 臺南分院"),
    ("KSH", "臺灣高等法院 高雄分院"),
    ("HLH", "臺灣高等法院 花蓮分院"),
    ("TPD", "臺灣臺北地方法院"),
    ("SLD", "臺灣士林地方法院"),
    ("PCD", "臺灣新北地方法院"),
    ("ILD", "臺灣宜蘭地方法院"),
    ("KLD", "臺灣基隆地方法院"),
    ("TYD", "臺灣桃園地方法院"),
    ("SCD", "臺灣新竹地方法院"),
    ("MLD", "臺灣苗栗地方法院"),
    ("TCD", "臺灣臺中地方法院"),
    ("CHD", "臺灣彰化地方法院"),
    ("NTD", "臺灣南投地方法院"),
    ("ULD", "臺灣雲林地方法院"),
    ("CYD", "臺灣嘉義地方法院"),
    ("TND", "臺灣臺南地方法院"),
    ("KSD", "臺灣高雄地方法院"),
    ("CTD", "臺灣橋頭地方法院"),
    ("HLD", "臺灣花蓮地方法院"),
    ("TTD", "臺灣臺東地方法院"),
    ("PTD", "臺灣屏東地方法院"),
    ("PHD", "臺灣澎湖地方法院"),
    ("KMH", "福建高等法院金門分院"),
    ("KMD", "福建金門地方法院"),
    ("LCD", "福建連江地方法院"),
    ("KSY", "臺灣高雄少年及家事法院"),
]

# 案件類別（網站的 jud_sys 勾選框）
SYSTEMS = [
    ("C", "憲法"),
    ("V", "民事"),
    ("U", "家事"),
    ("M", "刑事"),
    ("A", "行政"),
    ("P", "懲戒"),
]

# 這些網址跟查詢無關（統計、網頁字型），擋掉可加快速度
_BLOCK = ("googletagmanager", "google-analytics", "tpjwebfont")


class FjudError(Exception):
    pass


@dataclass
class Query:
    kw: str = ""            # 全文檢索語詞（可用 & | - 等，同網站語法）
    court: str = ""         # 法院代碼，例如 TPS、TPH、TPD
    systems: list = field(default_factory=list)  # 類別代碼，例如 ["M"] 刑事
    year: str = ""          # 裁判年度（民國），例如 112
    case_word: str = ""     # 字別，例如 台上、訴、易
    no: str = ""            # 案號起
    no_end: str = ""        # 案號迄
    date_from: str = ""     # 裁判期間起，民國 yyy-mm-dd 或 yyy/mm/dd，例如 112-01-01
    date_to: str = ""       # 裁判期間迄
    title: str = ""         # 裁判案由
    jmain: str = ""         # 裁判主文

    def is_empty(self) -> bool:
        return not any([self.kw, self.court, self.systems, self.year, self.case_word,
                        self.no, self.no_end, self.date_from, self.date_to,
                        self.title, self.jmain])


@dataclass
class Item:
    seq: int
    title: str      # 裁判字號
    url: str        # 裁判書網址
    date: str       # 裁判日期 (民國)
    reason: str     # 裁判案由
    size: str = ""  # 內容大小
    summary: str = ""


@dataclass
class SearchResult:
    total: int
    page: int
    pages: int
    list_url: str           # 結果列表網址（翻頁用）
    items: list
    note: str = ""          # 例如「超出 500 筆只顯示前 500 筆」


@dataclass
class Judgment:
    url: str
    title: str
    date: str
    reason: str
    text: str               # 網頁上看到的全部文字
    pdf: bytes | None = None
    pdf_source: str = ""    # official（官方轉存PDF）/ text（官方取不到時，由全文文字轉製）


def _split_date(s: str):
    """'112-01-05' / '112/1/5' / '1120105' -> ('112','01','05')"""
    s = (s or "").strip()
    if not s:
        return ("", "", "")
    m = re.match(r"^(\d{2,3})\D+(\d{1,2})\D+(\d{1,2})$", s)
    if m:
        y, mo, d = m.groups()
    else:
        m = re.match(r"^(\d{2,3})(\d{2})(\d{2})$", s)
        if not m:
            raise FjudError(f"日期格式看不懂：{s}（請用民國，例如 112-01-05）")
        y, mo, d = m.groups()
    return (str(int(y)), f"{int(mo):02d}", f"{int(d):02d}")


def safe_filename(name: str, maxlen: int = 120) -> str:
    name = re.sub(r"\s+", "", name)
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    return name[:maxlen] or "judgment"


class FjudClient:
    """用法：
        with FjudClient() as c:
            r = c.search(Query(kw="詐欺", court="TPH"))
            j = c.fetch(r.items[0].url)
    """

    def __init__(self, headless: bool = True, timeout_ms: int = 45000, slow: float = 0.6):
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.slow = slow          # 每次請求間隔秒數，避免太快被網站阻擋
        self._pw = None
        self._browser = None
        self._ctx = None
        self._page = None
        self._last = 0.0

    # ---------- 生命週期 ----------
    def start(self):
        if self._page:
            return self
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=self.headless)
        except Exception as e:
            self._pw.stop()
            self._pw = None
            raise FjudError(
                "無法啟動瀏覽器。請先執行一次：  python -m playwright install chromium\n"
                f"（原始錯誤：{e}）")
        self._ctx = self._browser.new_context(locale="zh-TW", accept_downloads=True)
        self._ctx.set_default_timeout(self.timeout_ms)
        self._ctx.route("**/*", self._route)
        self._page = self._ctx.new_page()
        return self

    def close(self):
        for obj in (self._ctx, self._browser):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._pw = self._browser = self._ctx = self._page = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *a):
        self.close()

    @staticmethod
    def _route(route):
        if any(b in route.request.url for b in _BLOCK):
            return route.abort()
        return route.continue_()

    def _throttle(self):
        wait = self.slow - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _goto(self, url: str, retries: int = 2):
        self.start()
        last_err = None
        for i in range(retries + 1):
            self._throttle()
            try:
                self._page.goto(url, wait_until="domcontentloaded")
                self._check_rejected(self._page)
                return self._page
            except (PWTimeout, FjudError) as e:
                last_err = e
                time.sleep(2 * (i + 1))
        raise FjudError(f"連線失敗：{url}\n{last_err}")

    @staticmethod
    def _check_rejected(frame):
        try:
            body = frame.inner_text("body", timeout=5000)
        except Exception:
            return
        if "Request Rejected" in body or "bot-defense" in body:
            raise FjudError("被網站的防機器人機制擋下，請稍後再試。")

    # ---------- 查詢 ----------
    def search(self, q: Query) -> SearchResult:
        if q.is_empty():
            raise FjudError("請至少輸入一個查詢條件。")
        pg = self._goto(BASE + "Default_AD.aspx")

        # 網站會把「上一次的查詢條件」自動帶回表單，必須先全部清空，
        # 否則上一次的日期、案由、類別會混進這次的查詢。
        pg.evaluate("""() => {
            const f = document.querySelector('#form1');
            f.querySelectorAll('input[type=text], textarea').forEach(e => { if (e.id !== 'txtPageZoomSize') e.value = ''; });
            f.querySelectorAll('input[type=checkbox]').forEach(e => e.checked = false);
            const c = document.querySelector('#jud_court');
            [...c.options].forEach(o => o.selected = false);
            c.options[0].selected = true;
            const w = document.querySelector('#sel_judword'); if (w) w.selectedIndex = 0;
        }""")

        if q.court:
            pg.select_option("#jud_court", q.court)
        for s in q.systems or []:
            pg.check(f'input[name="jud_sys"][value="{s}"]')
        fills = {
            "#jud_year": q.year, "#jud_case": q.case_word,
            "#jud_no": q.no, "#jud_no_end": q.no_end,
            "#jud_title": q.title, "#jud_jmain": q.jmain, "#jud_kw": q.kw,
        }
        y1, m1, d1 = _split_date(q.date_from)
        y2, m2, d2 = _split_date(q.date_to)
        fills.update({"#dy1": y1, "#dm1": m1, "#dd1": d1, "#dy2": y2, "#dm2": m2, "#dd2": d2})
        for sel, val in fills.items():
            if val:
                pg.fill(sel, str(val).strip())

        self._throttle()
        # 網站送出前會用 JavaScript 檢查欄位，若有錯會跳 alert
        alerts = []

        def on_dialog(d):
            alerts.append(d.message)
            d.accept()
        pg.on("dialog", on_dialog)
        try:
            with pg.expect_navigation(wait_until="domcontentloaded"):
                pg.click("#btnQry")
        except PWTimeout:
            pass
        finally:
            pg.remove_listener("dialog", on_dialog)
        if alerts:
            raise FjudError("網站回覆：" + "；".join(alerts))

        # 結果在 iframe 裡；若完全符合只有一筆，網站可能直接跳到裁判書頁
        if "data.aspx" in pg.url:
            return self._single_result(pg)
        try:
            pg.wait_for_selector("#iframe-data", timeout=15000)
        except PWTimeout:
            body = pg.inner_text("body")
            msg = re.search(r"(查無資料[^\n]*|[^\n]*錯誤[^\n]*)", body)
            if msg:
                return SearchResult(0, 0, 0, "", [], note=msg.group(1).strip())
            raise FjudError("查詢沒有回應結果頁，請稍後再試。")
        src = pg.get_attribute("#iframe-data", "src")
        list_url = urljoin(BASE, src)
        return self.open_list(list_url)

    def open_list(self, list_url: str, page: int | None = None) -> SearchResult:
        url = list_url
        if page and page > 1:
            url = re.sub(r"([?&])page=\d+", r"\1", url)
            url += ("&" if "?" in url else "?") + f"page={page}"
        pg = self._goto(url)
        html = pg.content()
        return self._parse_list(html, list_url, pg)

    def _single_result(self, pg) -> SearchResult:
        meta = self._read_meta(pg)
        item = Item(1, meta["title"], pg.url, meta["date"], meta["reason"])
        return SearchResult(1, 1, 1, "", [item])

    @staticmethod
    def _parse_list(html: str, list_url: str, pg=None) -> SearchResult:
        soup = BeautifulSoup(html, "lxml")
        text = soup.get_text(" ", strip=True)
        if "查無資料" in text:
            return SearchResult(0, 0, 0, list_url, [], note="查無資料")
        total = page = pages = 0
        m = re.search(r"共\s*([\d,]+)\s*筆.*?現在第\s*(\d+)\s*/\s*(\d+)\s*頁", text)
        if m:
            total = int(m.group(1).replace(",", ""))
            page, pages = int(m.group(2)), int(m.group(3))
        note = ""
        m2 = re.search(r"本次查詢結果超出[^。\n]*?只顯示前\s*\d+\s*筆", text)
        if m2:
            note = m2.group(0)
            # 網站只開放前 N 筆（每頁 20 筆），超過的頁數其實點不到
            cap = int(re.search(r"前\s*(\d+)\s*筆", note).group(1))
            pages = min(pages, -(-cap // 20))

        items = []
        table = soup.select_one("table#jud") or soup.select_one("table")
        rows = table.select("tr") if table else []
        cur = None
        for tr in rows:
            a = tr.select_one("a#hlTitle, a.hlTitle_scroll")
            if a:
                tds = tr.find_all("td")
                seq_txt = tds[0].get_text(strip=True).rstrip(".") if tds else ""
                size = ""
                m3 = re.search(r"（([^）]*K)）", tds[1].get_text() if len(tds) > 1 else "")
                if m3:
                    size = m3.group(1)
                cur = Item(
                    seq=int(seq_txt) if seq_txt.isdigit() else len(items) + 1,
                    title=re.sub(r"\s+", " ", a.get_text(strip=True)),
                    url=urljoin(BASE, a.get("href")),
                    date=tds[2].get_text(strip=True) if len(tds) > 2 else "",
                    reason=tds[3].get_text(strip=True) if len(tds) > 3 else "",
                    size=size,
                )
                items.append(cur)
            elif cur is not None and "summary" in (tr.get("class") or []):
                cur.summary = tr.get_text("", strip=True)
        if not total and items:
            total, page, pages = len(items), 1, 1
        return SearchResult(total, page, pages, list_url, items, note)

    def search_all(self, q: Query, limit: int = 20, progress=None) -> list:
        """查詢並自動翻頁，最多取 limit 筆（網站本身最多 500 筆）。"""
        r = self.search(q)
        items = list(r.items)
        p = r.page
        while len(items) < limit and p < r.pages:
            p += 1
            if progress:
                progress(f"讀取第 {p} 頁…")
            items.extend(self.open_list(r.list_url, p).items)
        return items[:limit]

    # ---------- 單筆裁判 ----------
    @staticmethod
    def _read_meta(pg) -> dict:
        meta = {"title": "", "date": "", "reason": ""}
        try:
            ths = pg.eval_on_selector_all(
                "#jud .row",
                "rs=>rs.map(r=>[ (r.querySelector('.col-th')||{}).innerText||'',"
                " (r.querySelector('.col-td')||{}).innerText||''])")
        except Exception:
            ths = []
        for th, td in ths:
            th, td = th.strip(), re.sub(r"\s+", " ", td.strip())
            if th.startswith("裁判字號"):
                meta["title"] = td
            elif th.startswith("裁判日期"):
                meta["date"] = td
            elif th.startswith("裁判案由"):
                meta["reason"] = td
        return meta

    def fetch(self, url: str, want_pdf: bool = True, want_text: bool = True) -> Judgment:
        pg = self._goto(url)
        try:
            pg.wait_for_selector("#jud", timeout=20000)
        except PWTimeout:
            raise FjudError(f"打不開裁判書內容：{url}")
        meta = self._read_meta(pg)

        # 用瀏覽器實際呈現的文字（保留原本的換行與排版）
        text = pg.inner_text("#jud")
        text = re.sub(r"[ \t ]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
        text += f"\n（資料來源：司法院裁判書查詢 {url}）\n"

        pdf, src = None, ""
        if want_pdf:
            # 官方 PDF：網站偶爾暫時出錯，或大型判決要一分鐘以上才產生 → 最多試 3 次
            for attempt in range(3):
                if attempt:
                    time.sleep(3 * attempt)
                    pg = self._goto(url)
                    try:
                        pg.wait_for_selector("#jud", timeout=20000)
                    except PWTimeout:
                        continue
                href = pg.get_attribute("#hlExportPDF", "href") if pg.query_selector("#hlExportPDF") else None
                if not href:
                    break                      # 這筆裁判官方沒有提供 PDF
                pdf = self._download_in_page(pg, href)
                if pdf:
                    src = "official"
                    break
            if pdf is None:
                pdf, src = self._text_pdf(meta["title"], text), "text"

        return Judgment(url=url, title=meta["title"], date=meta["date"],
                        reason=meta["reason"], text=text if want_text else "",
                        pdf=pdf, pdf_source=src)

    def _download_in_page(self, pg, href: str) -> bytes | None:
        """在網頁內用 fetch 下載官方 PDF（沿用瀏覽器的 cookie，避免被擋）。
        確認拿到的真的是 PDF（網站出錯時可能回傳網頁或空白檔），否則回傳 None。"""
        self._throttle()
        js = """async (u) => {
            const ac = new AbortController(); setTimeout(() => ac.abort(), 180000);
            const r = await fetch(u, {credentials: 'include', signal: ac.signal});
            if (!r.ok) return [r.status, ''];
            const b = new Uint8Array(await r.arrayBuffer());
            let s = '';
            for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode(...b.subarray(i, i + 8192));
            return [r.status, btoa(s)];
        }"""
        try:
            status, b64 = pg.evaluate(js, href)
        except Exception:
            return None
        if status != 200 or not b64:
            return None
        data = base64.b64decode(b64)
        if data[:4] != b"%PDF" or len(data) < 3000:
            return None
        return data

    def _text_pdf(self, title: str, text: str) -> bytes:
        """取不到官方 PDF 時：把判決全文排版成 PDF（檔名會標示「非官方PDF」）。"""
        import html as _html
        doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
          body{{font-family:"標楷體","DFKai-SB","BiauKai","Noto Serif TC","Noto Serif CJK TC","PMingLiU","WenQuanYi Zen Hei",serif;
               font-size:13.5pt;line-height:1.75}}
          .note{{font-family:sans-serif;font-size:9pt;color:#777;border-bottom:1px solid #ccc;padding-bottom:4px;margin-bottom:14px}}
          pre{{white-space:pre-wrap;font-family:inherit;margin:0}}
        </style></head><body><div class="note">本檔由司法院裁判書查詢系統網頁文字轉製，非官方 PDF；正式引用請以官方版本為準。</div>
        <pre>{_html.escape(text)}</pre></body></html>"""
        opts = dict(format="A4", print_background=True,
                    margin={"top": "18mm", "bottom": "18mm", "left": "20mm", "right": "20mm"},
                    display_header_footer=True, header_template="<span></span>",
                    footer_template='<div style="font-size:8pt;width:100%;text-align:center;color:#888">'
                                    '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')
        if self.headless:
            p2 = self._ctx.new_page()
            try:
                p2.set_content(doc, wait_until="domcontentloaded")
                return p2.pdf(**opts)
            finally:
                p2.close()
        b = self._pw.chromium.launch(headless=True)      # page.pdf 只能在無頭模式使用
        try:
            p2 = b.new_page()
            p2.set_content(doc, wait_until="domcontentloaded")
            return p2.pdf(**opts)
        finally:
            b.close()

    # ---------- 存檔 ----------
    @staticmethod
    def save(j: Judgment, outdir: str, pdf: bool = True, txt: bool = True) -> list:
        os.makedirs(outdir, exist_ok=True)
        base = safe_filename(j.title or unquote(j.url.split("id=")[-1]))
        saved = []
        if pdf and j.pdf:
            p = os.path.join(outdir, base + ("（非官方PDF）" if j.pdf_source == "text" else "") + ".pdf")
            with open(p, "wb") as f:
                f.write(j.pdf)
            saved.append(p)
        if txt and j.text:
            p = os.path.join(outdir, base + ".txt")
            with open(p, "w", encoding="utf-8-sig") as f:   # 加 BOM，Windows 記事本不會亂碼
                f.write(j.text)
            saved.append(p)
        return saved


# ---------------- 指令列 ----------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="司法院裁判書自動查詢／下載")
    ap.add_argument("--kw", default="", help="全文檢索語詞")
    ap.add_argument("--court", default="", help="法院代碼，例如 TPS 最高法院、TPH 高等法院、TPD 臺北地院（--courts 可列出）")
    ap.add_argument("--sys", default="", help="類別代碼，可多個用逗號：V民事 U家事 M刑事 A行政 C憲法 P懲戒")
    ap.add_argument("--year", default="")
    ap.add_argument("--word", default="", help="字別，例如 台上")
    ap.add_argument("--no", default="")
    ap.add_argument("--no-end", default="")
    ap.add_argument("--from", dest="date_from", default="", help="民國日期 例 112-01-01")
    ap.add_argument("--to", dest="date_to", default="")
    ap.add_argument("--title", default="", help="裁判案由")
    ap.add_argument("--jmain", default="", help="裁判主文")
    ap.add_argument("--limit", type=int, default=20, help="最多處理幾筆（預設 20）")
    ap.add_argument("--pdf", action="store_true", help="下載 PDF")
    ap.add_argument("--txt", action="store_true", help="下載文字檔")
    ap.add_argument("--out", default="裁判書下載")
    ap.add_argument("--url", default="", help="直接下載某一筆裁判書網址")
    ap.add_argument("--show", action="store_true", help="顯示瀏覽器視窗（除錯用）")
    ap.add_argument("--json", action="store_true", help="以 JSON 輸出查詢結果")
    ap.add_argument("--courts", action="store_true", help="列出法院代碼")
    a = ap.parse_args(argv)

    if a.courts:
        for code, name in COURTS[1:]:
            print(f"{code}\t{name}")
        return 0

    with FjudClient(headless=not a.show) as c:
        if a.url:
            items = [Item(1, "", a.url, "", "")]
        else:
            q = Query(kw=a.kw, court=a.court, systems=[s for s in a.sys.split(",") if s],
                      year=a.year, case_word=a.word, no=a.no, no_end=a.no_end,
                      date_from=a.date_from, date_to=a.date_to, title=a.title, jmain=a.jmain)
            items = c.search_all(q, a.limit, progress=lambda m: print(m, file=sys.stderr))
            if a.json:
                print(json.dumps([asdict(i) for i in items], ensure_ascii=False, indent=1))
            else:
                print(f"取得 {len(items)} 筆：")
                for i in items:
                    print(f"{i.seq:>4}. {i.date}  {i.title}  [{i.reason}]")
        if a.pdf or a.txt:
            for i in items:
                j = c.fetch(i.url, want_pdf=a.pdf, want_text=a.txt)
                for p in FjudClient.save(j, a.out, pdf=a.pdf, txt=a.txt):
                    print("已存：", p, f"({j.pdf_source})" if p.endswith(".pdf") else "")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except FjudError as e:
        print("錯誤：", e, file=sys.stderr)
        sys.exit(1)
