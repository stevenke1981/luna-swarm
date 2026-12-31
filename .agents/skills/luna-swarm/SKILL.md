---
name: luna-swarm
description: 只用 OpenAI API 金鑰執行 GPT-6 Luna High 的 8～22 人代理群分析、交叉驗證與整合結果。適用於明確要求 Luna Swarm、luna_run 或本機驗證工具的任務。一般任務不自動啟動推理。
---

# Luna Swarm

Luna 只用 OPENAI_API_KEY 連線至 OpenAI Responses API。禁止用 Codex 登入、訂閱或宿主的子代理代替 Luna。金鑰缺少、無權限或額度不足時停止，回報錯誤。宿主對話本身的計費與 Luna 分開。

優先查找 luna-swarm 的原生 MCP 工具 luna_doctor 與 luna_plan。若對話沒有列出工具，請在目標專案工作目錄，用本技能同層的 scripts/mcp_call.py 啟動同一套 stdio MCP。以本技能所在目錄的絕對路徑設定 $skill，勿切換到安裝目錄。

~~~powershell
$bridge = Join-Path $skill 'scripts/mcp_call.py'
'{}' | python -I $bridge luna_doctor
'{"agents":22,"parallel":6}' | python -I $bridge luna_plan
~~~

執行推理前確認 doctor 的 workspace、access、provider=openai、billing=openai_api、subscription_fallback=false、ready=true。doctor 不驗證線上權限。檢查 plan 的 agents 與 parallel。依授權將 JSON 參數物件以 UTF-8 stdin 交給同一腳本的 luna_run 或 luna_code。此入口唯讀，輸出 structuredContent，退出碼非零時停止。宿主若已送出請求或結果不明，禁止自動改走另一入口重送。

CLI 請以本技能的 scripts/run.py 絕對路徑作為 $luna，保留目標專案工作目錄。支援 Python 3.11 以上。

~~~powershell
python -I $luna doctor --json
python -I $luna plan --agents 8 --parallel 4 --json
'{"expression":"19.9*3"}' | python -I $luna call decimal_calc --json
~~~

可用本機工具驗證時，優先使用 call。僅在已獲模型用量、任務與外傳範圍授權時呼叫 luna_run 或 run。傳給模型的資料包括任務、指定的 context_file 內容及提供給整合者的報告。省略檔案時不自動掃描專案。數量含一名整合者。只給模型必要資料，不傳金鑰。

~~~powershell
'請列出此介面可能漏掉的邊界測試' | python -I $luna run --agents 8 --parallel 4 --context-file interface.txt --max-output-tokens 2048 --json
~~~

檢查 CLI 退出碼與 ok，或 MCP 的 isError、structuredContent。要求 completed 等於 agents，核對 reports、usage 和 answer。錯誤時檢查 error.details 或 MCP 的 details，未確認費用和已完成結果前避免重播。推理輸出是建議，主 Agent 需另行核對。只在已授權時用 --write、最新 sha256 與 dry_run=false 明確套用編輯，重讀並執行專案測試。

## 實際修改與迭代

需要改檔時選 OpenAI 的 luna_code，或用 CLI code。先確認使用者授權的路徑、API 用量及可傳出的內容。全域安裝從啟動環境或安裝的 pyz 同層 .env 取得 OPENAI_API_KEY，不掃描工作目錄的 .env。請勿讀出或回傳金鑰。已有環境變數優先。doctor 的 key_source 只標示來源。

~~~powershell
python -I $luna code --file calc.py --agents 8 --parallel 4 --iterations 2 --max-requests 32 --json '修正加總邊界'
~~~

這會傳送指定檔案及診斷並在暫存區實作。確認授權後才加 --write。MCP 的 paths 是路徑陣列，apply 預設 false。啟動時必須已有 --write，才能用 apply=true。檢查 changes、applied、verification、reports[].actions、iterations 和 best_iteration，並在目標工作區獨立驗證。

若需除錯，使用 Problem Solver 的後續輪次。若要 RSI 最佳化，可用 --optimize 最小化 bytes，或用 --score --test test_calc.py 最小化可信任驗證模組的 luna_score()。只有 CLI 的 --test 會實際載入候選 Python，僅限已獲准執行且可信任或已妥善隔離的環境。MCP 無任意命令或測試執行入口，必須另用符合目標語言的 deterministic skill 進行編譯和非空測試。沒有功能測試時不可宣告通過。

## OpenAI 提示快取

luna_run 和 luna_code 預設 cache_mode=auto。優先重用相同檔案、工具與任務前綴。每位工作者會獨立推理。若重視延遲可用 CLI --cache-mode parallel 或 MCP 的 cache_mode=parallel，不等待第一筆預熱。從 result.cache 檢查 cached_input_pct、hit_request_pct、cache_write_tokens 及 warmup_wait_limit_reached，搭配 elapsed_ms 判讀。部分欄位為 null 表示資料不足。不要為了拉高比例而重送付費請求、填充內容或引用過期答案。
