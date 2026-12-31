# GPT-6 Luna High 提示快取 A/B 測試

2026-12-31，Windows 11。以 Python 3.15.2 載入兩份 pyz，各用 8 名 Agent（含整合者）、4 位平行工作者，固定 gpt-6-luna、high、store=false。只傳合成文字和程式，測試前沒有另外發送暖機請求。每項工作每個版本跑一次。數字代表這批實際請求，不能保證下一批的命中率或延遲。

| 模式與版本 | 快取讀取／輸入 tokens | 快取輸入占比 | 命中請求 | 快取寫入 tokens | 總耗時 | 估計輸入費用 USD |
|---|---:|---:|---:|---:|---:|---:|
| [run 原版](checks/cache-before-run.json) | 0 / 15,119 | 0% | 0/8 | 15,095 | 3.076 s | 0.001889275 |
| [run 新版](checks/cache-after-run.json) | 12,817 / 15,174 | 84.467% | 7/8 | 1,831 | 3.424 s | 0.000409645 |
| [code 原版](checks/cache-before-code.json) | 17,343 / 38,974 | 44.499% | 7/15 | 21,463 | 3.958 s | 0.002873105 |
| [code 新版](checks/cache-after-code.json) | 31,901 / 39,005 | 81.787% | 13/15 | 6,261 | 4.232 s | 0.001185935 |

兩項工作合計的估計輸入費用從 US$0.00476238 降至 US$0.00159558，降幅約 66.50%。run 和 code 各增加 348 ms 和 274 ms。單次樣本無法排除網路、服務負載和模型輸出差異。較重視延遲時可選 --cache-mode parallel，不等首位工作者，同樣保留共同前綴。parallel 未另做付費 A/B。

## 方法與限制

- [測試程式](checks/cache_ab.py) 比較同一份合成庫存查詢和 Python 編輯。每次最多 512 個輸出 tokens，使用 [請求紀錄](checks/cache-requests.jsonl) 核對四組逐筆回傳。共 46 次，請求內容合計 348,381 bytes。輸出與快取讀寫統計來自 API。沒有保存金鑰、原始請求標頭或完整提示。
- 兩版 run 均回覆 5193。新版 code 的修改結果與預期 SHA-256 一致。**舊版 code 的內容驗證為 FAIL**，原比較程式把記憶體中的 LF 字串當成預期輸出，而實際寫入採 Windows CRLF。舊版只留下 ok=false，沒有保存輸出雜湊，因此無法判定是否另有差異。修正後取落盤 bytes 作為預期基準，保留新版雜湊。兩版皆完成 8 名角色，原始 API 快取用量仍可核算。fixture_sha256 指 LF 來源文字，後續腳本另記錄落盤雜湊。沒有重送舊版。
- 按 [官方提示快取指南](https://developers.openai.com/api/docs/guides/prompt-caching) 及 [GPT-6 Luna 模型頁](https://developers.openai.com/api/docs/models/gpt-6-luna) 的標準文字費率，每百萬一般輸入、快取讀取、預設寫入和輸出分別以 US$0.10、0.01、0.125、0.50 計。一般輸入量等於總輸入減快取讀取及寫入。含輸出的四組費用估算為 US$0.00713446，實際以 OpenAI 帳單為準。
- 付費測試版本的 bundle SHA-256 已記在各組 JSON。實測後限定首筆等待上限、修正取消時的請求計數並補充 doctor 和文件，這些收尾變更使用離線測試。只在 OpenAI 直接 API 啟用此調度，Codex CLI 後端維持既有行為。

## 本機測試

Python 3.12.10 使用 本機 Python deterministic 工具 執行 python check、build、test，皆為全專案範圍，退出碼 0。下列為寫入本報告前的本機紀錄。Python 3.15.2 的 python -m unittest discover 也通過 67/67。新增 9 項提示快取回歸測試，包含 22 名角色共用前綴、工具回合、等待時限與 429 取消計數。獨立審查回報的 4 名等待者被計為 4 次請求，已修正並驗證僅計 1 次。

| 動作 | 結果 | 輸入指紋 |
|---|---|---|
| check | PASS | a370841bdc0808d40c74168cb7b19a1876ea754f7049fadea739bc023b34b742 |
| build | PASS | 64043576c608aa128c68c9de5e0aec539464763de9f0366f66f477f1b183768a |
| test | PASS 67/67 | 70aff05cae97590bad925f08cb860bb6149f4a2dc6b14e2b69bf7492afd31745 |
