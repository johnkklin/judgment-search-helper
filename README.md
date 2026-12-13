# 裁判書查詢小幫手

用點選的方式查詢司法院「裁判書查詢系統」(judgment.judicial.gov.tw)，
勾選後一鍵下載 **官方 PDF**（排版漂亮）或 **全文文字檔 .txt**（方便複製、分析、丟給 AI）。

## 安裝與啟動（只需第一次安裝）

1. 安裝 Python 3.9 以上（https://www.python.org/ ，Windows 安裝時記得勾選 **Add Python to PATH**）。
2. Windows：雙擊 **`啟動.bat`**；Mac/Linux：執行 `./start.sh`。
   第一次會自動安裝套件與瀏覽器核心（約 1～3 分鐘），之後秒開。
3. 瀏覽器會自動打開 `http://127.0.0.1:8765`。

## 使用

| 步驟 | 說明 |
|---|---|
| 1. 填條件 | 全文關鍵字、法院、類別（民/刑/行政…）、年度＋字別＋號、裁判期間（民國，如 112-01-01）、案由、主文，任填一項即可 |
| 2. 查詢 | 按「🔍 查詢」或 Enter，結果分頁顯示（網站上限 500 筆） |
| 3. 下載 | 每筆可按「PDF」「文字」「看全文」；或勾選多筆後按「勾選的下載 PDF／文字／PDF＋文字」 |

- 單筆直接下載檔案；多筆會打包成 zip，裡面另有「全部文字合併.txt」。
- 所有檔案也會存一份在程式旁的 **`裁判書下載`** 資料夾。
- 文字檔是 UTF-8（含 BOM），Windows 記事本、Word 直接開不會亂碼。
- 少數舊裁判官方沒有 PDF 時，會改用網站「友善列印」頁面自動印成 PDF。

## 指令列用法（進階）

```bash
python fjud.py --courts                                    # 列出法院代碼
python fjud.py --court TPS --year 112 --word 台上 --no 1000 --pdf --txt
python fjud.py --kw "詐欺&車手" --court TPH --sys M --from 113-01-01 --limit 30 --txt
python fjud.py --url "https://judgment.judicial.gov.tw/FJUD/data.aspx?ty=JD&id=..." --pdf
python fjud.py --kw 酒駕 --limit 50 --json > 結果.json     # 只要清單
```

也可以在自己的程式裡使用：

```python
from fjud import FjudClient, Query
with FjudClient() as c:
    for it in c.search_all(Query(kw="不當得利", court="TPS"), limit=10):
        j = c.fetch(it.url)
        FjudClient.save(j, "out")
```

## 說明

- 司法院網站有防機器人機制，一般 requests 會被擋，所以本程式用 Playwright 開一個無頭瀏覽器，跟人工操作相同。
- 每次請求之間會自動間隔約 0.6 秒，請勿大量、長時間連續下載，以免造成網站負擔或被暫時封鎖。
- 若要看到瀏覽器實際操作過程（除錯用）：設定環境變數 `FJUD_SHOW=1` 再啟動，或指令列加 `--show`。
- 變更下載資料夾：環境變數 `FJUD_OUT=路徑`；變更連接埠：`FJUD_PORT=8888`。
