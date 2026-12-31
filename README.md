# Luna Swarm v0.2.0

把 [OpenAI GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) 設為 high，交給 7～21 位工作者和一位整合者。Python 3.11 以上，執行時只用標準函式庫。可從其他專案呼叫 CLI、stdio MCP 或專案 Skill。

## 先在本機試用

以下以 PowerShell 與 G 槽為例，其他系統請改用自己的專案路徑。

~~~powershell
git clone https://github.com/stevenke1981/luna-swarm.git G:\luna-swarm
~~~

在原始碼目錄執行建置即可產生 CLI 及可攜式 Skill，不需要另外下載執行檔。

~~~powershell
Set-Location G:\luna-swarm
python build.py
$L = 'G:\luna-swarm\dist\luna.pyz'
python -I $L help code
python -I $L plan --agents 22 --parallel 8 --json
python -I $L tools
'{"expression":"(12.50+0.25)*8"}' | python -I $L call decimal_calc --json
~~~

最後一行得到 102。以上命令不呼叫模型。也可以在專案根目錄執行 `python -m luna` 或 `.\luna.ps1`。

### 設定金鑰

1. 到 [OpenAI Platform](https://platform.openai.com/api-keys) 建立或使用自己的 API key。
2. 在專案根目錄的 `.env` 填寫 `OPENAI_API_KEY=` 的右側。新複製的專案若沒有此檔案，先執行 `Copy-Item .env.example .env`。請勿把真實金鑰寫入範例檔。
3. 執行 `python -I $L doctor --json`。確認 ready、provider、workspace 和 key_source。若有常駐 MCP，要重新啟動該程序才能讀取新值。

優先順序為明確的 `--env-file G:\luna-swarm\.env`、程序環境變數、專案根目錄的 .env。獨立移出的 pyz 會在同層尋找，放在 dist 目錄則用其上層。明確指定空檔或錯誤檔案時會停止。僅讀取 OPENAI_API_KEY，不做 shell 展開。doctor 不驗證連線、額度或模型權限。CLI 不會將金鑰寫入報告或啟動參數。

## 分析與編輯

`run` 執行一次平行分析與整合。下面的模型指令會使用額度。只透過 [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create) 以 store=false 呼叫 gpt-6-luna，推理等級固定 high。此 API 專用建置已停用 Codex 訂閱。缺少金鑰或 API 失敗時會停止。doctor、plan、run、code 的 JSON 結果會標示 billing=openai_api 與 subscription_fallback=false。

~~~powershell
'比較兩種快取策略並說明取捨' | python -I $L run --agents 8 --parallel 4 --no-files --json
python -I $L run --provider openai --context-file interface.txt '列出此介面漏掉的邊界條件'
~~~

`code` 使用 OpenAI 原生 [function calling](https://developers.openai.com/api/docs/guides/function-calling) 編輯檔案。每個 `--file` 都是相對於 --root 的明確目標。未指定 --root 時使用啟動目錄。模型會收到目標內容、任務、工具結果及必要的診斷，整合者還會收到候選差異與報告。請先確認資料可傳給 OpenAI。只支援 UTF-8 文字，最多 21 個目標，合計上限 64,000 bytes。新檔的上層目錄需已存在。以 / 分隔路徑。

~~~powershell
# 預覽差異，仍會呼叫模型
python -I $L code --root G:\my-project --file calc.py --agents 8 '修正負值邊界並保留公開介面'

# 僅在可信任的程式與測試環境中執行
python -I $L code --root G:\my-project --file calc.py --file helper.py --test test_calc.py --write --iterations 3 --max-requests 32 --max-output-tokens 1024 --json '修正計算並實作 helper.py'
~~~

每個角色在自己的暫存目錄呼叫 read_file、edit_file、create_file、python_syntax、decimal_calc、json_query、text_stats、text_diff。程式檢查角色的可寫範圍，依當前雜湊修改副本。整合者用 select_changes 為每個檔案最多選一份修改。未選取的版本留在暫存區並隨任務清除。不要直接執行模型產生的文字指令。

預設只回傳差異。加上 --write 才會套用。寫回前重查目標與測試檔，逐檔比對 SHA-256，替換後再讀回。新增檔案不覆寫既有檔。跨檔寫入無整批交易保證，外部程序也可能同時變更檔案。遇到錯誤先核對 applied 清單與磁碟內容，避免盲目重播。

### Problem Solver 與 RSI

- 第一輪先量基準，再平行產生候選修改，由整合者選取並驗證。失敗時，下一輪由既有成員擔任 Problem Solver，接收失敗摘要，再交給整合者審查。每次使用獨立請求，迭代只修改指定的專案檔案，不會更新模型權重或全域設定。
- --iterations 為 1～6，含初始輪，預設 2。一般模式通過就停止。--optimize 以 UTF-8 總 bytes 越小越好，--score 則以驗證模組提供的數值越小越好。保留通過檢查且嚴格改善的版本，同分或退步不覆蓋。若基準已通過且沒有改善，回報 NO_IMPROVEMENT。API 失敗或取消時不套用暫存候選。
- --test 指向工作區根目錄內獨立且可信任的 Python unittest 模組。使用暫存副本執行，限時 20 秒。零項、跳過或失敗均不能通過。程式只複製選定目標及該測試模組，未複製的相依檔案無法使用。執行時不繼承 API 金鑰。**這會以本機使用者身分執行候選程式。暫存目錄與程序群組不能隔離作業系統或網路，處理不可信程式時請在隔離環境執行。**
- --score 需要 --test。請在測試模組定義 `def luna_score():`，回傳有限的非負整數或浮點數。建議採固定案例與重複量測中位數，並在任務說明指標意義。驗證失敗時不採用分數。未指定 --test 時只驗證檔案和 Python 語法，功能測試標示 NOT_RUN。
- 專案測試須由可信任的上層 Agent 另行執行。可在目標專案使用其既有工具鏈，例如 python -m unittest discover -v。請遵循該專案的規則。MCP 不提供任意 shell。

### 用量與證據

agents 為 8～22 人，預設 8，含一位整合者。parallel 為 1～21，預設 8 且不超過工作者人數。一般 run 每人一次推理。code 預設每人每輪最多 4 次模型請求，整團最多 4 × agents + 8 次請求，單次最多 2,048 輸出 tokens。可用 --max-steps、--max-requests、--max-output-tokens 調整。--max-total-output-tokens 會平均分配給最大請求數，含推理 tokens，餘數不使用。這些限制不含輸入費用，沒有美元硬上限。--timeout 為每角色每輪的秒數。無自動重試。已送出的請求即使中斷仍可能計費。

--json 會輸出 ok 與 result 或 error。檢查退出碼、completed、reports、iterations、verification、best_iteration、changes、applied 與 usage。模型文字可能有誤，以實際工具結果與專案測試為準。錯誤可能只含部分用量。

## 其他 Agent 使用

Windows 用戶可將建置後的 dist/luna-swarm.zip 解壓到下列使用者技能目錄，保留 luna-swarm 子資料夾。已有同名技能時先比對或備份。用戶端重啟後可從其他專案呼叫。勿把 API 金鑰填進 MCP 參數或提交到 Git。

| 用戶端 | 使用者技能目錄 | MCP 設定位置 |
|---|---|---|
| Codex | %USERPROFILE%/.agents/skills | %USERPROFILE%/.codex/config.toml |
| Antigravity CLI | %USERPROFILE%/.gemini/config/skills | %USERPROFILE%/.gemini/config/mcp_config.json |
| Claude Code | %USERPROFILE%/.claude/skills | %USERPROFILE%/.claude.json 的 user scope |

Codex 的 TOML 範例使用全域 Skill 內的 pyz。將 USER 和 Python 路徑換成本機實際位置。env_vars 的內容只是環境變數名稱。

~~~toml
[mcp_servers.luna-swarm]
command = "C:/Python315/python.exe"
args = ["-I", "C:/Users/USER/.agents/skills/luna-swarm/scripts/luna.pyz", "mcp", "--provider", "openai"]
env_vars = ["OPENAI_API_KEY"]
tool_timeout_sec = 900
~~~

agy 和 Claude Code 可在 PowerShell 使用各自的 CLI 完成全域 MCP 註冊。以下假設已將 Skill 解壓到各自的使用者技能目錄。

~~~powershell
$python = (Get-Command python.exe).Source
agy mcp add --type stdio luna-swarm -- $python -I "$HOME/.gemini/config/skills/luna-swarm/scripts/luna.pyz" mcp --provider openai
claude mcp add --transport stdio --scope user luna-swarm -- $python -I "$HOME/.claude/skills/luna-swarm/scripts/luna.pyz" mcp --provider openai
~~~

若原生工具清單尚未更新，可用下列方式直接呼叫安裝的 stdio MCP。從目標專案執行，以下兩個檢查不呼叫模型。將 $skill 換成所用平台的 Skill 目錄。此入口只提供唯讀權限。傳入 UTF-8 JSON，檢查退出碼與輸出的 structuredContent。已送出或狀態不明的付費工作請勿重送。

~~~powershell
$skill = "$HOME/.agents/skills/luna-swarm"
'{}' | python -I "$skill/scripts/mcp_call.py" luna_doctor
'{"agents":22,"parallel":6}' | python -I "$skill/scripts/mcp_call.py" luna_plan
~~~

使用全域 Skill 時，請讓啟動用戶端的程序繼承 OPENAI_API_KEY，或將金鑰設定在所安裝 pyz 同層的 .env。其他工作目錄內的 .env 不會自動讀取。

建置後，解壓 dist/luna-swarm.zip 可取得含 scripts/luna.pyz 的 Skill。專案內另有 .agents/skills/luna-swarm/SKILL.md。若使用 MCP，在用戶端依下列參數註冊，依本機安裝位置調整 Python 路徑。

~~~json
{
  "mcpServers": {
    "luna-swarm": {
      "command": "C:/Python315/python.exe",
      "args": ["-I", "G:/luna-swarm/dist/luna.pyz", "mcp", "--provider", "openai"]
    }
  }
}
~~~

先執行 luna_doctor 確認工作區。必要時在 mcp 後追加 --root 和目標專案路徑。預設唯讀，允許寫入時需在伺服器啟動參數增加 --write，且 luna_code 呼叫中明確提供 apply=true。模型不能透過參數更換伺服器根目錄、授權、驗證指令或 API 端點。

~~~json
{"name":"luna_code","arguments":{"task":"修正整數加總","paths":["series.py"],"agents":8,"parallel":4,"iterations":2,"apply":false}}
~~~

預設 OpenAI MCP 含 luna_doctor、luna_plan、luna_run、luna_code 和 10 個本機工具。以 tools 或 tools NAME 查詢。--no-files 關閉檔案工具及 luna_code。call 僅接受本機工具，edit_file、create_file 預設 dry_run=true。

## 開發與驗證

~~~powershell
python -m unittest discover -v
python -I checks/bench.py
python -I checks/bench_series.py
python build.py
~~~

[驗證紀錄](VERIFICATION.md) 包含真實 API、模擬測試及限制。工具與 MCP 傳輸層改編自[hy41flash 22d6247](https://github.com/stevenke1981/hy41flash/tree/22d6247636daacfd6c84cb077b591c7ab076e316)。

## v0.2.0 提示快取

OpenAI 的 run 與 code 預設採用 --cache-mode auto。MCP 在 luna_run 或 luna_code 的 arguments 內設定 cache_mode。

- **auto** 依共同提示與工具定義的 UTF-8 大小估計可重用範圍。超過或等於 3,584 bytes 且平行度大於 1 時，由第一筆必要的工作者請求先開始，其他工作者等候第一筆回覆。等待上限約為 3 秒或該角色可用時間的 1/4，取短者。不會額外發出預熱請求。
- **parallel** 保留相同的前綴安排和快取邊界，直接開始平行處理。對已頻繁使用相同上下文、或較在意第一輪延遲的工作可選此模式。
- 建議重用相同檔案內容、工具定義和任務描述。日期、隨機編號等易變內容盡量放在任務末尾。穩定的指令與參考資料優先，任務在其後，再附上角色、迭代狀態、驗證回饋及整合報告。模型永遠收到本次的實際輸入。每份報告仍由獨立推理產生，不會重用舊答案或上次的寫入結果。
- 依 [OpenAI 提示快取指南](https://developers.openai.com/api/docs/guides/prompt-caching)，GPT-6 Luna 的可快取前綴至少要有 1,024 tokens，實際門檻以 API 計算為準。位元組估計只用於調度。保留平台預設保存期間，無 12h 延長設定，不補入無用字串。程式碼工作者保留工具歷史的隱式快取，並標示共用段落。單輪分析與程式碼整合者只標示可重用段落。模型和工具定義不同時不假設能共享快取。

~~~powershell
$L = 'G:\luna-swarm\dist\luna.pyz'
# 下列只檢查設定，不會執行推理
python -I $L doctor --json
python -I $L tools luna_code --json

# 以下會送出 README.md 和任務，請先確認內容可外傳
$r = python -I $L run --context-file README.md --agents 8 --parallel 4 --cache-mode auto --json '列出三項改進建議' | ConvertFrom-Json
$r.result.cache
~~~

cache.cached_input_pct 將全部請求的快取輸入 tokens 相加，再除以總輸入 tokens。cache.hit_request_pct 是有重用 tokens 的請求占比。cache.cache_write_tokens 為另計價的快取寫入量。當回報不完整時相應欄位為 null。requests 表示進入供應商呼叫的次數，reported_requests 僅含回報有效快取及輸入量的請求。warmup 和 warmup_wait_limit_reached 分別表示啟用第一筆優先調度及等待達上限。閱讀 [實測報告](CACHE.md) 了解限制與耗時。
