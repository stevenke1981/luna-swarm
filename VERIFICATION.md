# Luna Swarm 0.1.0 驗證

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
