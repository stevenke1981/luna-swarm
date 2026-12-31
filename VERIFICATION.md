# Luna Swarm 0.3.0 驗證

2026-12-31，Windows 11 x64。獨立合成專案 GridIndex，GCC 16.2、C++23、CMake 4.4.2、Ninja、CTest。以與全域安裝相同的 luna.pyz 執行一次實際付費介面測試，使用 OpenAI API 金鑰，無訂閱回退。其餘回歸、安裝與效能驗證均未呼叫模型。未公開工作區帳本、金鑰、請求識別碼或組織 CSV。

| 驗收項目 | 狀態 | 觀察 |
|---|---|---|
| 自動選擇程式實作 | PASS | CLI auto 指定三個 --file，21 位工作者各自成功執行 edit_file，整合者用 select_changes 選取三份候選。僅三個標頭寫回，測試及 CMakeLists.txt 與基準逐位元組一致。 |
| 22 人與六路上限 | PASS | 21 位工作者加一位整合者。51 個不同的 HTTP 請求 ID 雜湊，全部 HTTP 200，依送出和回應時間計算的同時在途峰值為 6。 |
| 截斷與自動恢復 | PASS | 測試程式只把 W01 第一筆送出的 cap 從預留 1,536 降為 16，API 確實回傳 incomplete。自動重試上限 3,072 並完成。共 50 筆 completed，1 筆 incomplete。 |
| 故障隔離與部分續跑 | PASS | 離線模擬單一工作者和整合者各自中斷。新服務實例讀取帳本，僅重跑缺少的角色。檔案變更和預算耗盡會阻擋續跑。拒答、失敗狀態及內容過濾不自動重送。 |
| C++23 建置與測試 | PASS | 原始版本 3 組皆失敗，共 8,631 個錯誤。兩輪修正各自經過設定、編譯、Ninja 相依確認與 CTest。獨立重新建置後 3/3 組、41,198/41,198 個斷言通過。離線驗證也拒絕未編譯的目標、空集合與跳過測試。 |
| Problem Solver 與 RSI | PASS | 第一輪修復索引、負數取餘和線性搜尋。第二輪根據分數改用二分下界搜尋，同一批 30,780 筆搜尋檢查的回呼總次數從 9,712,148 降為 141,676，減少 98.54%。此指標衡量資料讀取次數，未測量執行時間加速比。 |
| 用量與帳本 | PASS | 51 筆請求均列入最上層統計。平台逐分鐘匯出與本機請求數、輸入、輸出、快取讀取及寫入完全相符。完成後帳本只留摘要。 |
| 全域 Skill 與 MCP | PASS | Codex 桌面版執行檔與 CLI 的新 app-server、agy ACP、Claude Code 都辨識一份 Skill 和 16 個工具。以各端實際設定在獨立專案起動 stdio，均通過 doctor、22/6 plan、usage 查詢。 |
| 回歸和獨立審查 | PASS | Python 3.12.10 工具鏈 check、build、104 項測試通過。獨立審查發現續跑額度、未編入目標和失敗重試三個問題，修正後重新驗證通過。 |

## 重現方式

在獨立目錄準備受信任的 CMake 專案。目標為 include/index.hpp、include/wrap.hpp、include/find.hpp。測試由 tests.cpp 編譯並註冊三個 CTest 案例，僅搜尋案例印出 LUNA_SCORE。測試使用固定輸入，檢查整數極值、空序列、重複值、找不到目標和索引越界。下例示意同一工作流程，需另行授權 API 用量與本機執行。一般執行不注入截斷，模型產生的差異和費用可能變動。

~~~powershell
python -I $L auto --file include/index.hpp --file include/wrap.hpp --file include/find.hpp --cpp --extra tests.cpp --write --score --iterations 2 --agents 22 --parallel 6 --max-steps 4 --retries 1 --max-requests 110 --max-output-tokens 3072 --max-total-output-tokens 337920 --timeout 120 --json '第一輪修正列優先索引、週期欄位及線性下界搜尋。第二輪只將搜尋改為二分法，降低讀取次數。'
python -I $L usage --json
~~~

實測 23.821 秒。輸入 88,286 tokens，快取讀取 41,518、寫入 40,761。快取輸入占比 47.027%，命中請求 27/51（52.941%）。輸出 4,059 tokens，內含推理 1,710。以每百萬 tokens 一般輸入 US$0.10、快取讀 US$0.01、快取寫 US$0.125、輸出 US$0.50 計算，標準估價為 US$0.008140505。[OpenAI API 用量與費用說明](https://help.openai.com/en/articles/10306912-sharing-feedback-evaluation-and-fine-tuning-data-and-api-inputs-and-outputs-with-openai)解釋了免費用量和成本的差異。模型回覆的 default 無法證明實際扣款，須另查平台用量和帳單。

## 本機效能

獨立複測使用 Windows 11、Python 3.15.2。以 3052fef 為基準，各預熱一次，取 12 組中位數。doctor 啟動從 225.23 ms 增至 240.04 ms。模擬 22 人、六路、固定模型回覆及相同 512 tokens 上限，舊版 2.07 ms，新版停用持久化 3.50 ms，啟用持久化 209.06 ms。此為本機額外成本，包含每次派送前持久化與檔案同步，未包含網路。主機負載會影響測量。

---

## 舊版紀錄 · Luna Swarm 0.1.0

2026-12-31，Windows 11 x64、Python 3.12.10 與 3.15.2。使用本機未提交的工作樹。OpenAI 測試僅送出合成資料，後續修正使用離線測試。未上傳其他專案的原始碼。

| 項目 | 狀態 | 觀察及檔案 |
|---|---|---|
| OpenAI Responses，8 名 high | PASS | [8 名結果](checks/live-8.json) 的 7 個工作者與整合者皆回覆 102。平行上限 4，耗時 3.017 秒。 |
| OpenAI 原生編輯 | PASS | [實測紀錄](checks/live-code.json) 及 [請求大小](checks/live-usage.json)。8 人，平行上限 4，24 次請求，耗時 14.952 秒。讀取、編輯、新建與整合均有工具紀錄。3 次跨角色目標編輯被拒絕。 |
| 獨立專案 | PASS | 獨立測試專案 luna-swarm-verification。3 項測試原先有 2 failures、1 error，[修改前](checks/fixture-before.log) 為退出碼 1，[修改後](checks/fixture-after.log) 為退出碼 0、3/3。獨立重跑使用 python-deterministic。 |
| RSI 迭代 | PASS | 第一輪選 W05.1、W02.1，兩檔共 75 bytes。第二輪由 W01 擔任 Problem Solver，整合者選 W01.1、W01.2，兩檔共 67 bytes。兩輪各自 3/3，第二輪主要縮短空白。 |
| 失敗修正、退步保留與自訂指標 | PASS | [編輯測試](tests/test_coding.py) 與 [整合測試](tests/test_integration.py) 使用模擬模型呼叫和真實暫存檔、Python 測試。包括首輪錯誤、次輪修正，及 10 → 1 的合成分數。自訂 score 模式未再付費測試。 |
| 22 人 | PASS（離線） | 21 位工作者與 1 位整合者的排序、併發上限和使用量彙總。22 人付費測試 NOT_RUN。 |
| MCP、Skill | PASS（本機） | 從含中文與空格的獨立目錄啟動封裝 CLI、Skill 和 stdio MCP。驗證 14 項工具、預設拒寫、模擬模型經 MCP 實際建立檔案。MCP 的寫檔模型路徑未再付費測試。 |
| 舊版 Codex CLI 推理（API 專用版已移除） | PASS（歷史單次探測） | 0.177.3 已登入，單一 high 程序回覆 LUNA_HIGH_OK。出現一項技能上下文容量警告。Codex 後端限 run，多人推理由離線測試覆蓋。 |
| .env | PASS | 空白設定範本，真實 .env 已被 Git 排除。封裝不含 .env，測試金鑰未出現在 doctor 輸出。 |
| 其他作業系統與長期壓力測試 | NOT_RUN | 僅此 Windows 主機有實測資料。 |

### 效能

- [排程對照](checks/bench.json) 固定 22 人，每人模擬 20 ms I/O。各做 5 次，平行上限 1、4、8、21 的中位數分別是 449、143、83、44 毫秒。不可換算為 OpenAI 線上吞吐量。
- [等價加總比較](checks/bench-series.json) 使用 [基準檔](checks/series-before.txt) 並先將 range(n) 修正為 range(n + 1)，以相同輸入比對 [Luna 寫回結果](checks/series-after.txt)。固定 n=1000，10 組交替，每組 1000 次。每次中位數 17016.15 ns 和 99.8 ns。主要差異為逐項相加與整數公式，只有此合成案例適用。
- [新建檔](checks/scale-after.txt) 與 [未更動的驗證模組](checks/test-series.txt)。測試檔 SHA-256 為 33fb554da4fdb55e8c1e4a935000d5aaf7b9aa2fd5553c8a8ac67f1c9f5632ad。

### 計費與範圍

依 [模型頁標準文字價](https://developers.openai.com/api/docs/models/gpt-6-luna) 估算，每百萬輸入、快取輸入、輸出 tokens 分別按 US$0.10、0.01、0.50 計。算式測試 1,032 入、258 出，估 US$0.0002322。編輯測試 25,018 入（含快取 5,197）、3,367 出，估 US$0.00371757。未含可能的不同計價、稅或其他調整，實際帳單以平台為準。兩次皆未自動重播。

實測後增加 --score、自動清理測試程序群組、.env，以及調整 CLI 報告與角色提示。未再次呼叫付費模型。開發時的獨立審查發現取消與測試程序清理風險，已加入回歸測試。未指定 --test 的執行只驗證檔案與 Python 語法，不能據此推論功能正確。

### 最終本機驗證

以 本機 Python deterministic 工具 的 python check、build、test --root G:\luna-swarm --execute 驗證完整 Python 專案，未修改全域 PATH。Python 3.12.10 三者均退出 0。下列為寫入本報告前的本機紀錄。

| 動作 | 狀態 | 輸入指紋 |
|---|---|---|
| check | PASS | e6efb36dc19cd511d053562b3f8053dc29fedb425a174af0883a910c0743fbfd |
| build | PASS | 6c5d92a59373b9cdc4116ea0cd34b6645393406b5f7289953f9de66a0a9aa691 |
| test | PASS 58/58 | 362f1b8229f5bad19d6aefb7fa1f7e060c376ecc470dcea80a4ad28d6d55f213 |

Python 3.15.2 另以 python -m unittest discover 通過 58/58，退出 0。先前 Python 3.12.10 遇到 WinError 32，修正為確認測試 Job 中所有程序結束，再清除暫存目錄。已重跑驗證。此紀錄對應 v0.1.0 的開發測試。
