# Bilibili 黑名單工具（本機單機版）

一個**免 WorkBuddy、純 Python 標準庫**的本機工具：啟動後自動開啟瀏覽器介面，從 Bilibili 黑名單 API 匯出 UP 主名稱（以 `|` 串接成單行），可直接貼到 **BiliBlock** 的「UP主關鍵詞」；並提供安全的解封流程（試算 → 先測 10 位 → 全量）。

> Cookie 只在本機記憶體中組裝，透過 `127.0.0.1` 傳給本機後端，**不寫入任何檔案**、不進 log。

---

## 搭配 BiliBlock 使用

**[BiliBlock - 通過關鍵詞屏蔽B站視頻](https://chromewebstore.google.com/detail/biliblock-%E9%80%9A%E8%BF%87%E5%85%B3%E9%94%AE%E8%AF%8D%E5%B1%8F%E8%94%BDb%E7%AB%99%E8%A7%86%E9%A2%91/fhpfjgpkileoggjbochgnjcafenljcdg?hl=zh-TW)**（Chrome 擴充功能，提供者 diyun，v1.4.4）支援：標題關鍵詞、分區關鍵詞、**UP主關鍵詞**、視頻時長、網頁淨化，並支援捲動載入的新影片。

**兩者為什麼搭配：**

|  | BiliBlock | 本工具 |
| :--- | :--- | :--- |
| 作用範圍 | 瀏覽器端，隱藏符合關鍵詞的影片 | 從 B 站帳號的黑名單匯出 UP 主名稱 |
| 屏蔽對象 | 關鍵詞（含 UP 主暱稱） | 黑名單裡的 `uname` |
| 資料來源 | 你手動輸入的關鍵詞 | 你的 B 站黑名單 API |

你已拉黑的 UP 主不會自動出現在 BiliBlock 的關鍵詞欄。本工具把黑名單一次匯出成 `甲|乙|丙` 格式，貼到 BiliBlock 的 **UP主關鍵詞**，就能在瀏覽器端也把這些 UP 主的影片隱藏；之後若想清理黑名單，再用本工具的解封功能。

### 關鍵格式（已核對擴充功能原始碼）

* BiliBlock 的 `parseKeywordString()` 使用 `split(/[|｜]/)`，即**半形 `|` 或全形 `｜` 都能分隔**。
* 貼上含 `|` 的內容會**自動拆分並去重**，轉成一個個關鍵詞標籤。
* 比對規則是「UP 主暱稱**包含**該關鍵詞」，且不分大小寫。
* 本工具匯出的正是 `uname1|uname2|uname3`，**可直接貼上，不需要任何轉換**。

### 操作流程

1. 安裝並開啟本工具（見下節），貼上 Cookie、選好頁碼範圍，按「開始抓取」。
2. 抓取完成後，在「④ 匯出 uname」區塊按「複製」（或下載 `.txt`）。
3. 打開 Chrome 工具列 → BiliBlock 圖示 → 在「**UP主关键词**」欄位貼上 → 按「保存设置」。
4. 重新整理 B 站頁面，確認黑名單 UP 主的影片已被隱藏。

> **大量關鍵詞提醒：** 若一次貼上數千筆，BiliBlock 的 popup 會即時渲染對應數量的標籤，可能短暫卡頓；建議分幾批貼（例如每批 200–500 筆）。另外該擴充功能的雲端同步有 **8KB 上限**（原始碼 `dataSize > 8192` 即跳過），大量名單只會存在本機 `chrome.storage.local`，不會同步到雲端——這不影響屏蔽功能，但換裝置時需重新匯入。

---

## 需求與執行

* Python 3（僅標準庫，無須 `pip install`）
* 可連到 `api.bilibili.com`
* 已登入 Bilibili（需要有效的 `SESSDATA`）

```bash
python bili_blacklist_local.py
```

程式會啟動本機伺服器（`http://127.0.0.1:8766`）並自動用預設瀏覽器開啟介面。按 `Ctrl+C` 關閉。

---

## 介面功能

### ① 輸入參數

* **Cookie / 參數**：貼任一種格式皆可，會自動解析到下方兩欄：
  * `SESSDATA=xxx; bili_jct=yyy`
  * `SESSDATA=xxx, bili_jct=yyy`
  * `SESSDATA,bili_jct`（純值，逗號分隔）
  * 也可直接分開填 `SESSDATA`、`bili_jct` 兩欄
* **頁碼範圍**：`from` / `to`，支援倒序（例如 `250 → 240`）；超出總頁數的空頁會自動略過。
* **每頁 ps**：最大 50。
* **解封間隔**：預設 1.2 秒。

> 取得 Cookie：登入 `bilibili.com` → `F12` → Network → 重新整理 → 點任一請求 → Request Headers → 複製整行 `cookie`。**Cookie 等同帳號憑證，請勿貼到公開場合。**

### ② 抓取

即時顯示每頁抓取進度、黑名單總數、已收集數量與狀態，完成後匯出 `uname`（以 `|` 串接單行），可複製或下載 `blacklist_uname_<from>_<to>.txt`。

### ③ 解封（會實際修改帳號）

請依序操作：

1. **試算** — 顯示將解封幾位，不更動帳號。
2. **測試 10 位** — 彈出確認後，實際解封前 10 位，完成後自動呼叫 API 覆核黑名單總數。請先用 B 站重新抓取第 1 頁，確認人數下降且前 10 位消失。
3. **全量解封** — 再次確認後逐筆解封，每 25 筆印一次進度。

安全機制：遇到 `-412 / -403 / -101` 自動停止；可隨時按「停止抓取」；解封使用中時所有解封按鈕會停用。

### ④ 匯出

`uname1|uname2|uname3` 單行字串，可直接貼到 BiliBlock；按「複製」或「下載 .txt」。

---

## API 與限制（供參考）

| 項目 | 說明 |
| :--- | :--- |
| 查黑名單 | `GET https://api.bilibili.com/x/relation/blacks?pn=<頁>&ps=<筆數>`，回傳 `data.list[].mid`、`data.list[].uname`、`data.total` |
| 取消拉黑 | `POST https://api.bilibili.com/x/relation/modify`，表單 `fid=<mid>&act=6&csrf=<bili_jct>&re_src=11` |
| 批量限制 | `/x/relation/batch/modify` 只支援 `act=1`（關注）與 `act=5`（拉黑），**不能解封**，因此必須逐筆 POST |
| 頁數換算 | `總頁數 = ceil(data.total / ps)` |

常見錯誤碼：`-101` 未登入（Cookie 失效或缺少 `SESSDATA`）、`-400` 請求/Cookie 錯誤、`-412` 風控限流（停止程式，等 10–30 分鐘並加大 `--delay`/間隔後重試）。

---

## 常見問題

**Q：貼上 `SESSDATA,bili_jct` 後兩欄沒自動帶入？**\
格式需為「值,值」或「SESSDATA=..., bili_jct=...」；若失敗，直接手動填兩欄即可，功能相同。

**Q：BiliBlock 貼上 key 後沒生效？**\
確認貼在「**UP主关键词**」欄（不是「标题关键词」），並按「保存设置」；再重新整理 B 站頁面。免費 BiliBlock 比對的是暱稱「包含」關係，若想更精準，貼完整 uname 而非片段。

**Q：抓到的數量與 B 站頁面不一致？**\
以重新抓取的 `data.total` 為準；解封或新增黑名單後請重新抓取，不要用快取值。

**Q：可以只匯出不解封嗎？**\
可以。只做「② 抓取」→「④ 複製」即可，完全不碰解封按鈕。

---

## 檔案

* `bili_blacklist_local.py` — 單檔程式（內嵌 HTML + 本機 HTTP 伺服器 + 背景抓取/解封任務）
* `README.md` — 本說明

## 免責

本工具僅供你個人管理自己的 B 站帳號使用。請遵守 Bilibili 服務條款，勿高頻率操作以免觸發風控；解封為不可逆操作，請先試算與小規模驗證。