# VIXSCAN v2：美股極端恐慌狙擊與機構期權異動掃描系統

本系統採用 **「混合雙軌制」**，配合 **GitHub Actions + cron-job.org（自動適配美東冬／夏令）** 免費全自動運行：

* **盤中雷達模式（美東 `09:45–15:24 ET`，每 30 分鐘掃描）**：事件驅動＋去重升級機制。無大異動時靜默不洗版；一旦觸發極端超賣、VIX 預警升級、Stage 2 恐慌拐點或機構大額掃 Call，即刻推播 Discord。
* **尾盤日報模式（美東 `15:25–15:58 ET`，每日固定 1 次）**：無論有無訊號均發送完整戰報（兼作系統心跳檢查），並自動 commit 乾淨的收盤前數據至 `iv_history.json`（累積真實 1 年期 IV Percentile）與 `vixscan_log.csv`（供日後回測）。
* **核心量化升級**：
  1. **4 維正交評分**：`30%` 波動率與期限結構（VIX 252 日分位反轉 + VIX/VIX3M）＋ `20%` QQQ RSI(14) ＋ `25%` 債市信用利差（HYG/IEF）＋ `25%` 市場廣度（RSP/SPY），同時附帶原版 `40/35/25` 分數供對照。
  2. **兩段式 3 日上膛狀態機（Stage 1 → Stage 2）**：解決 T 日恐慌與 T+1 日真彈確認的時間差，並加入 `VIX < 5MA` 拐點過濾，避免急跌中段接飛刀。
  3. **純 Python BSM Midpoint IV**：捨棄 Yahoo 容易失真的原生 IV，改用 Bid/Ask 中間價以 Newton-Raphson 自算乾淨 ATM IV 與 25-Delta Skew，並自動標註 14 日內業績倒數。
  4. **單一 Strike 機構金額過濾**：優先掃描月結 OPEX（14–50 DTE），要求 `bid > 0`、`spread_pct <= 20%`，剔除彩票單與深實值套利單，只捕捉單一 Strike 成交量 ≥ 1,000、`Vol/OI` ≥ 2.0 且名義權利金 ≥ USD 250,000 的大單。

---

## 目錄結構

```text
vixscan-v2/
├── .github/
│   └── workflows/
│       └── vixscan.yml       # GitHub Actions 執行與自動 commit 設定
├── .gitignore                # 排除 .venv 與 Python 快取
├── requirements.txt          # Python 依賴套件
├── vixscan_v2.py             # 主程式（宏觀評分、BSM IV、期權掃描、Discord 推播）
├── state.json                # (執行後自動生成) 盤中去重與 3 日上膛狀態檔
├── iv_history.json           # (執行後自動生成) 每日尾盤 ATM IV 歷史庫
└── vixscan_log.csv           # (執行後自動生成) 每日尾盤訊號回測日誌（按 date 去重）
```

---

## 部署與 `cron-job.org` 排程設定

### Step 1：設定 GitHub Secret
1. 進入 GitHub Repo → **Settings → Secrets and variables → Actions → New repository secret**。
2. 新增 `DISCORD_WEBHOOK_URL`，貼入 Discord 頻道的 Webhook URL。

### Step 2：建立 GitHub Fine-grained PAT（供外部排程觸發）
1. GitHub 右上角頭像 → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**。
2. **Repository access**：選擇 `Only select repositories` → 勾選 `vixscan-v2`。
3. **Repository permissions**：將 **Actions** 設為 **`Read and write`**，其餘保持 No access。
4. 複製生成的 `github_pat_...`。

### Step 3：設定 `cron-job.org`（準時＋自動冬夏令）
登入 [cron-job.org](https://cron-job.org/) → **CREATE CRONJOB**：

* **Common 分頁**：
  * **Title**：`VIXSCAN v2 US Market`
  * **URL**：`https://api.github.com/repos/JamesssssW/vixscan-v2/actions/workflows/vixscan.yml/dispatches`
  * **Execution schedule**：選擇 **Custom**
    * Days of week：`Monday – Friday`
    * Hours：`9, 10, 11, 12, 13, 14, 15`
    * Minutes：`15, 45`
  * **Timezone**：**`America/New_York`**（自動切換 EDT/EST，無需手動調整）
* **Advanced 分頁**：
  * **Request method**：`POST`
  * **Headers**：
    * `Authorization`: `Bearer github_pat_你的Token`
    * `Accept`: `application/vnd.github+json`
    * `Content-Type`: `application/json`
    * `X-GitHub-Api-Version`: `2022-11-28`
  * **Request body**：`{"ref":"main"}`
* **測試**：點擊 **TEST RUN**，見到 **`204 No Content`** 即為成功。首次想強制檢視完整排版，可到 GitHub Actions 手動 **Run workflow** 並將 `force_mode` 填為 `EOD`。

---

## 實戰閱讀與使用手冊（10 秒速讀法）

### 第 1 步：看「綜合評分」與「兩段式狀態機」
* **`35–65` 分（⚪ 隨機震盪）**：五五波市況，直接觀望忍手。
* **`20–35` 分（🟡 偏弱觀察）**：開始留意拐點，觀察是否進一步跌破 20。
* **`<= 20` 分（🟢 極端超賣）**：進入重點狙擊區，系統自動觸發 **Stage 1 上膛警戒**。
* **`> 65` 分（🔴 偏熱超買）**：市場擁擠樂觀，忌高追，宜上移止賺或買廉價 Put 保護。
* **🎯 Stage 2 扣扳機**：近 3 日曾觸發恐慌上膛，且當日出現 `✅ 真彈確認` ＋ `VIX` 跌穿 5 日均線（或期限比率回落 `< 0.98`），代表恐慌拐點確立。

### 第 2 步：看「VIX 訊號」與「雙背馳」
* **VIX 訊號**：`⚪ 正常` → `🟠 回調警戒`（VIX ≥ 22 且倒掛／5 日升 ≥ 25%）→ `⚠️ 次級預警`（VIX ≥ 30 且 5 日升 ≥ 35%）→ `🔥 最高級別`（5 日升 ≥ 100% 或 VIX ≥ 40 且 5 日升 ≥ 50%）。
* **背馳檢查**：
  * `✅ 真彈確認`：指數升 ≥ 1% 且波幅跌 ≥ 3.5%，反彈較實在。
  * `⚡ Spot-Up/Vol-Up`：股價與波幅齊升，多為強勢追高／Gamma 擠壓。
  * `🚨 背馳警告`：指數微彈但波幅不跌（或信用利差 `HYG/IEF` 偏弱），疑似假彈忌追。
  * `🔍 低波急跌`：指數跌但波幅冷淡，恐慌未出清，防陰跌。
  * 見到 `[滯後]` 代表 Yahoo 尚未更新當日收盤數據，僅供參考。

### 第 3 步：看「個股期權名單」與策略工具選擇
* **分層對照**：**AI／高波動／成長進攻組**（`NVDA / MU / META / TSLA / AMD / AVGO / PLTR / NFLX / COIN / MSTR / TSM / ORCL / MRVL / INTC / SNDK / HOOD / BABA`）、**大市壓艙石／板塊防守組**（`AAPL / AMZN / JPM / WMT / MSFT / GOOGL / BAC / XOM / LLY / COST / PFE / F / NOK`）與 **主流 ETF 組**（`SPY / QQQ / IWM / GLD / XLF`），完整覆蓋富途／Cboe 延長時段期權標的，區分屬於科技輪動、題材波動還是全面恐慌。
* **方向輔助**：大單掃 Call 會結合正股當日收盤位置（CLV）提示 `偏主買突破` 或 `疑壓頂沽Call`，並附帶 `25-Delta Skew` 參考；見到 `📅[業績X日]` 屬正常事件定價，切忌當異常去裸賣。
* **避開 IV Crush 鐵律**：當大市處於極端恐慌、個股 `IVP >= 75%` 時，**切忌盲目追買貴價短期單邊 Call**；優先使用 **Short Put、Bull Put Credit Spread、Bull Call Spread 或直接買正股**，同時賺取方向反彈與 IV 回落。
* **歷史數據累積**：`iv_history.json` 在樣本數 `n < 20` 之前會自動以 `HV30` 替代對比；累積滿 20 日後自動啟用真實 `IVP`。
