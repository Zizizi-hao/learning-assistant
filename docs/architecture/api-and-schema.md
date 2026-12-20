# 接口与数据契约 v1（阶段 1.6）

与 [系统设计](system-design.md) 配套。第 2–4 节新增全局监视区、自动候选和人工采纳契约。既有开课请求、手动截图、快照外层结构及 `Note` 状态保持兼容。

## 1. 传输约定

- HTTP 根 `http://127.0.0.1:8765/api/v1`，UTF-8 JSON。只接受本机固定 Host，浏览器写请求和 WS 必须同源，禁用跨域授权，资源设 `Cache-Control: no-store` 和 `Cross-Origin-Resource-Policy: same-origin`。不提供任意路径、命令、URL 抓取或目录浏览接口。
- 以下 `str/int/bool` 为字符串、整数、布尔，`T[]` 为数组，`T?` 允许 null，`字段?:T` 指可省略。对象封闭，未标可省略的键必传。枚举缩写 `a/b` 表示任选一个字符串值。`ID` 为 UUIDv4 字符串，设备和提供者 ID 另定。日期为 UTC RFC 3339，`*_ms` 为相对课程起点的非负整数或时长。所有区间左闭右开。
- 成功直接返回表中对象，默认 200。每次写请求带 `Idempotency-Key: <uuid>`，同键、方法、路径与规范化请求体相同则返回首次已受理响应，冲突返回 409；本地持久保存 24 小时，进行中的并发重复请求只执行一次。异步任务用资源 ID 查询，202 只表示已排队。
- 错误统一为 `{error:Problem}`。Problem 为 `{code:str,message:str,retryable:bool}`，消息只给脱敏操作建议。403 `ORIGIN_DENIED`，404 `NOT_FOUND`，409 `STATE_CONFLICT / KEY_CONFLICT / CAPTURE_BUSY / TARGET_CHANGED / NOTE_STALE`，422 `INVALID_INPUT`，503 `AUDIO_UNAVAILABLE / ASR_UNAVAILABLE / AGENT_UNAVAILABLE / WIKI_UNAVAILABLE`，500 `STORAGE_ERROR / INTERNAL`。异步错误随资源返回，不回传原始命令输出。

## 2. REST

表中 `S` 代表 `/sessions/{sid}`，`C` 代表 `S/captures/{cid}`。所有子资源核对所属会话。无参数 GET 不带请求体。

| 方法和路径 | 请求 | 成功及语义 |
| --- | --- | --- |
| GET `/health` | — | `{version:"1",asr:ready/loading/failed,model:str,device:"cuda",lark_available:bool,error:Problem?}`，枚举值均为字符串 |
| GET `/audio/devices` | — | `{devices:Device[]}`，重枚举，按默认设备优先排序 |
| GET `/agents` | `refresh` 可选布尔查询参数，默认 false | `{agents:Agent[]}`，true 强制重探测 |
| GET `/wiki-target` | — | `{target:Target?}`，无配置返回 null |
| PUT `/wiki-target` | `{parent:str,space_id?:str}` | `{target:Target}`，只读解析成功后替换本地配置 |
| GET `/auto-capture` | — | `AutoCapture`，全局配置和运行状态，无需课程 ID |
| POST `/auto-capture/select` | `{}` | `AutoCapture`，等待冻结拖框，仅成功后替换区域，沿用当前开关。Esc、空框或超时返回原设置 |
| POST `/auto-capture/clear` | `{}` | `AutoCapture`，停止监视、关闭开关并清除区域，不影响已有截图 |
| PUT `/auto-capture` | `{enabled:bool}` | `AutoCapture`，关闭保留区域，未配置区域时启用返回 409 `STATE_CONFLICT` |
| GET `/sessions` | — | `{sessions:Session[]}`，按开始时间倒序，含当前课程 |
| POST `/sessions` | `Start` | 201 `Session`，GPU 就绪、所选流均已打开才开始计时，同一时间仅一个 recording 或 stopping |
| GET `S` | — | 同一读事务返回 `Snapshot` |
| PATCH `S` | `{audio?:Audio,agent?:Choice?,window?:Window}` | `Session`，至少一项，仅 recording，整体生效或回滚。窗口与 Agent 只影响后续截图，课后汇总用停课时的选择 |
| POST `S/captures` | `{}` | 202 `Capture`，仅 recording，全局仅允许一个 selecting |
| GET `C` | — | `Capture`，含上下文和解析结果 |
| GET `C/image` | — | `image/png` 原图，允许候选本地预览，未落盘或已忽略返回 404 |
| POST `C/accept` | `{agent:Choice?}` | 字段必传。明确授权的 Choice 返回 202 `Capture`（waiting_context），显式 null 返回 200 `Capture`（skipped） |
| POST `C/dismiss` | `{}` | 200 `Capture`（dismissed），清理原图 |
| POST `S/captures/dismiss-candidates` | `{}` | 200 `{dismissed:int}`，只忽略该课事务内仍为 candidate 的条目，无候选返回 0 |
| POST `C/analyze` | `{agent:Choice}` | 202 `Capture`，对已有原图且 failed、skipped 或 ready 的条目重试，沿用原窗口，成功替换旧解析 |
| POST `S/stop` | `{}` | 202 `Session`，进入 stopping，停止监视，排空转写、处理正式截图和生成笔记，重复停止返回 200 当前状态 |
| POST `S/note` | `{agent:Choice?}` | 202 `Note`，结束或中断后手动再生成，null 仅用本地模板 |
| GET `S/note` | — | `Note`，生成进度或最近结果 |
| GET `S/note.md`、`S/note.zip` | — | 分别为 `text/markdown`、`application/zip`，下载最近成功版，尚无则 404。ZIP 仅含 `note.md` 与 `images/` 引用原图 |
| POST `S/syncs` | `{target_id:ID,note_hash:str}` | 202 `Sync`，仅用户点击，重用已有成功结果时 200 |
| GET `S/syncs/{sync_id}` | — | `Sync`，可轮询至终态 |

下面的开课示例使用枚举返回的设备 ID。选择 Agent 表示本次已明确同意发送。

```json
{"title":"控制系统","audio":{"mode":"mix","loopback_id":"loopback:5","mic_id":"mic:2"},"agent":{"id":"codex","allow_send":true},"window":{"before_ms":30000,"after_ms":15000}}
```

## 3. 资源、状态与存储

### 全局监视区

| 类型 | 字段与约束 |
| --- | --- |
| Monitor | `{name:str,left:int,top:int,width:int,height:int,dpi_x:int,dpi_y:int,primary:bool}`，设备名、物理像素边界、横纵 DPI 和主屏标记 |
| Region | `{left:int,top:int,width:int,height:int,monitors:Monitor[]}`，冻结时完整拓扑，至少一屏。坐标以主屏左上角为原点，允许负数。宽高为正，右、下边界不含在内 |
| AutoCapture | `{enabled:bool,region:Region?,state:disabled/armed/monitoring/paused/limit,message:str?}`，直接返回对象。enabled 表示用户开关，message 为可展示的脱敏提示，无提示为 null |

设置和重选只接受本机冻结选择器返回的区域，客户端不提交坐标或路径。与手动选择共用互斥锁，冲突返回 409 `CAPTURE_BUSY`。60 秒超时或停课取消未完成的选择，不落图、不更改既有区域。旧区域替换、关闭或失效后，迟到的样本不得提交。

- `disabled` 为关闭，区域可为空。成功框选不会自行开启。开关只在当前服务进程内有效。启用且未录制为 `armed`，录制并采样为 `monitoring`。
- 依设备名匹配、逐项比较全部 Monitor 字段，屏数、位置、主屏、尺寸或 DPI 任一变化，区域越出虚拟桌面或无法取到可靠拓扑，均停止取图并进入 `paused`，保留开关与原区域，提示重新框选。重选成功按开关和课程状态恢复。
- 本课 `source=auto` 累计达到 60 张时进入 `limit`，提示已达上限。录制结束停止采样，有效区域且仍启用则回到 `armed`。新课独立计数。

### 课程资源

| 类型 | 字段与约束 |
| --- | --- |
| Device | `{id:str,kind:loopback/mic,label:str,default:bool,sample_rate:int,channels:int}`。ID 形如 `kind:PortAudio索引`，每次开流核对最近枚举的名称、类型及格式，过期要求刷新 |
| Audio | `{mode:system/mic/mix,loopback_id:str?,mic_id:str?}`。system 只填前者，mic 只填后者，mix 两者必填。未用者 null |
| Window | `{before_ms:int,after_ms:int}`，各 0 至 120000，默认 30000、15000 |
| Choice | `{id:str,allow_send:true}`，id 必须对应可选 Agent。整个 Choice 为 null 时仅本地记录 |
| Start | `{title:str,audio:Audio,agent:Choice?,window?:Window}`，标题去首尾空白后 1 至 120 字符 |
| Session | `{id:ID,title:str,audio:Audio,agent:Choice?,window:Window,state:str,started_at:str,end_ms:int?,error:Problem?}`，recording → stopping → ended；异常关闭、设备全失或过载转 interrupted。停课即冻结 end_ms，含收尾耗时的墙钟不计入课程 |
| Segment | `{id:ID,start_ms:int,end_ms:int,text:str,lang:str,source:str}`。非空定稿段，起点小于终点，lang 为 zh、en、mixed、und，按文字脚本标记；source 为该段实际采集模式 system、mic、mix |
| Gap | `{start_ms:int,end_ms:int,source:str,reason:str}`，source 为 loopback 或 mic，记录已知丢帧或断流区间 |
| Context | `{start_ms:int,end_ms:int,segments:Segment[],gaps:Gap[]}`，无讲解时数组为空 |
| CaptureState | `selecting/waiting_context/analyzing/ready/skipped/failed/cancelled/candidate/dismissed` |
| Capture | `{id:ID,state:CaptureState,source:manual/auto,trigger:str?,trigger_reason:str?,agent_id:str?,window:Window,at_ms:int?,width:int?,height:int?,image_path:str?,image_url:str?,context:Context?,analysis:Analysis?,error:Problem?}`。原图落盘后才有时间、尺寸及路径，image_path 为 `images/<cid>.png`，image_url 为同源 API 路径 |
| Warning | `{code:str,message:str,related_id:ID?}`，code 取 AUDIO_GAP、CAPTURE_INCOMPLETE、MATERIAL_TRUNCATED、SYNTHESIS_FAILED、INTERRUPTED。related_id 指关联截图或段 ID，整课提示为 null |
| Note | `{state:str,hash:str?,generated_at:str?,warnings:Warning[],error:Problem?}`，状态依次 idle、generating、ready 或 failed。材料变化后为 stale，失败或过期保留最近成功版哈希和下载入口 |
| Snapshot | `{session:Session,seq:int,elapsed_ms:int,segments:Segment[],gaps:Gap[],captures:Capture[],note:Note,syncs:Sync[]}`，包含所有已提交状态及最新事件序号 |

### 截图生命周期

**手动截图。** `source=manual`，trigger、trigger_reason 均为 null。selecting → waiting_context → analyzing → ready。选区取消转 cancelled，保留原图但未选 Agent 转 skipped，失败转 failed。已取消条目无图且不入笔记。对有图条目重试从 waiting_context 继续，沿用已确定的 Context。失败保留上次成功结果并标注错误。无原图需重新框选。收尾期间或正在生成笔记、同步时拒绝手动重析。手动生成笔记、同步要求 ended 或 interrupted 且无其他写任务进行。任一冲突返回 409。

**自动截图。** `source=auto`，trigger 取 `visual`（画面变化）、`speech`（语音重点）或 `both`（双信号推荐），trigger_reason 为非空中文短句。按[系统设计](system-design.md#双信号判定)每 1.5 秒采样，静止至少 1.5 秒，10 秒内双命中合并，新图冷却默认 20 秒，语音强提示 10 秒。新卡为 candidate，保存原图、采样时刻与当时的 Window，agent_id、context、analysis 均为 null。合并仅更新尚未处理卡片的 trigger、trigger_reason。以下操作均保留来源和触发信息。

| 操作 | 状态变化与副作用 |
| --- | --- |
| 采纳并解析 | candidate → waiting_context，校验请求中的 Choice 后按原时刻取齐上下文，沿用解析队列。未授权或 Agent 不可用时保留候选 |
| 仅保留原图 | candidate → skipped，保留 PNG，agent_id 和 analysis 为 null，不调用 Agent。之后允许显式重析 |
| 忽略或批量忽略 | candidate → dismissed，清空 image_path、image_url，删除对应 PNG。即使文件清理失败也禁止访问、导出或再次处理 |

单张操作在同课事务内校验仍为 candidate。并发采纳与忽略只允许一次状态转换，状态冲突返回 409 `STATE_CONFLICT`，同幂等键按第 1 节重放。禁止对 candidate 或 dismissed 调用 `C/analyze`。录制中、结束或中断后均可采纳，stopping、生成笔记或同步进行中拒绝采纳，允许忽略。课后采纳使已有笔记转 stale，须显式再生成后同步。生成、升级或忽略候选不使笔记过期。

设截图时刻为 t，窗口为 `[max(0,t−before_ms), min(t+after_ms,end_ms))`，未停课时 end_ms 视为正无穷。等连续定稿位置达到右界，选择 `seg.start_ms < 右界 && seg.end_ms > 左界` 的整段，缺口同理，空窗口恒为空。按 `(start_ms,id)` 排序。例如 t 为 40 秒，停在 46 秒，默认窗口取 [10,46)，止于 10 秒的段排除，跨 10 秒者保留。异常中断以最后可恢复时间封口并标注缺失。

### SQLite 与旧库迁移

SQLite 以 sessions 为根，segments、captures、gaps、notes、syncs、events 持有 session_id 外键。Context 存区间与有序段 ID，读时展开。notes 每课一行，events 主键为 `(session_id,seq)`，syncs 唯一键见第 6 节。另存当前 target、请求幂等记录。课程状态修改与持久事件同事务，提交后广播。

- 启动时以 `CREATE TABLE IF NOT EXISTS` 幂等新增单行配置表 `auto_capture_region`，存 Region JSON，缺记录视为未设置。开关、当前课的去重特征和冷却时钟仅存内存，重启不自动开监视。
- `captures` 沿用 state、at_ms 索引列及 payload JSON，状态列与 payload 同步更新。旧状态列无枚举约束，无需重建表。旧 payload、事件、幂等响应与笔记中缺少三个新增字段时按 `source="manual", trigger=null, trigger_reason=null` 读取。新写完整字段，禁止重写旧事件、课程图片或重算旧笔记哈希。
- 恢复时保留候选待决状态，忽略项不得因缺图触发修复或解析。每课历史去重含手动图、候选、已采纳和已忽略图，以成功保存时的特征为准。

### 本地 GPU 转写（方案 A）

- **安装与启动。** `faster-whisper==1.2.1` 使用 `mobiuslabsgmbh/faster-whisper-large-v3-turbo@0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf`。`setup_env.ps1` 通过 `app.asr.preflight` 在仓库外 `%LOCALAPPDATA%\MultimodalLearningAssistant\models\` 下载并校验同一修订的 `model.bin`、`config.json`、`tokenizer.json`、`vocabulary.json`、`preprocessor_config.json`，后者要求 `feature_size=128`（128 mel bins）。离线加载仅支持 GPU FP16，使用 `device="cuda"`、`compute_type="float16"`。缺件、配置不符或 GPU 试解码失败不得进入 `ready`，禁止回退到 CPU 或其他模型。
- **选择语言。** 预览和定稿均取当前有效音频块的模型语言概率，只比较 `zh`、`en`，即使其他语言得分最高也不采用。从有效概率中取最高者，同分取 `zh`。没有有效概率时不猜测语言，不回退到全语种自动解码。静音不产出文本。
- **解码。** 显式传 `language="zh"` 或 `language="en"`，固定 `task="transcribe"`、`beam_size=1`、`word_timestamps=True`、`condition_on_previous_text=False`、`vad_filter=False`。沿用外部 VAD，不注入提示词或热词，避免静音、短句复读。无前端语言开关。
- **规范化。** 按词时间裁剪去重后，剔除假名、谚文等第三语种文字。使用锁定的 Windows Python 3.13 依赖 `OpenCC==1.4.2`，仅对连续汉字段执行 `t2s` 确定性繁转简，确保零繁体残留。英文单词、大小写、缩写、数字、空白、标点和代码符号逐字符保留。示例 `調整 PID 與 gain_K=0.25，使用 C++` 转为 `调整 PID 与 gain_K=0.25，使用 C++`。无有效内容不发段。`transcript.partial`、`transcript.final` 与落库文本遵守同一规则。
- **验收。** 解码参数仅可为 `zh` 或 `en`。`Segment.lang` 仍按输出文字标记，`mixed` 表示中英夹杂，`und` 表示无法按文字归类。另以真实混说样本逐句核对英文术语、零繁体和零第三语种，不能只看解码参数或文字标签。

## 4. WebSocket

连接 `ws://127.0.0.1:8765/api/v1/sessions/{sid}/events?after=N`，只推送服务端 JSON。初次及刷新先取 Snapshot，以其 seq 为 N。按序补发所有 seq 大于 N 的已提交事件再追实时流，按 ID 更新，重复序号忽略。每课从 1 连续递增，空快照为 0。客户端发现缺号或游标失效（关闭码 4409）重拉快照。断网后按 1、2、4、8 秒封顶重连，清临时字幕。未知会话关闭码 4404。

信封 `{session_id:ID,seq:int?,type:str,at_ms:int,data:对象}`，at_ms 是事件发生时课程时间，内容定位取载荷本身。下表临时事件 seq 为 null，不重放，其余必持久化。

| type | data |
| --- | --- |
| `session.updated`、`audio.gap` | 分别为 Session、Gap。切源事件的 at_ms 为切换生效点 |
| `transcript.partial` | 临时 Segment，同一 id 覆盖，定稿后忽略 |
| `transcript.final` | Segment，替换同 id 临时段，定稿后不可变 |
| `auto_capture.updated` | 临时 AutoCapture（seq 为 null），录制期间推送开关、区域、暂停及限额变化。全局状态不入 Snapshot，初次、换课、重连及录制结束另取 `GET /auto-capture` |
| `capture.updated`、`note.updated`、`sync.updated` | 分别为完整 Capture、Note、Sync，含异步错误 |
| `clock` | 每 5 秒临时 `{elapsed_ms:int,finalized_ms:int,queue_ms:int}`，新段、静音封口或停课时清理结束时间不大于 finalized_ms 的临时段 |

新候选、双信号升级、采纳与忽略均逐张持久化 `capture.updated`，批量忽略每张各一条。Snapshot.captures 包括 candidate 与 dismissed，客户端按 ID 覆盖后仅统计 candidate，已采纳视图排除这两种状态，忽略项不展示。紧凑与 PiP 窗只在顶部提示候选数量。

## 5. Agent 适配器

**收尾与导出红线。** candidate、dismissed 不进入上下文等待、Agent 队列、停课等待集合、超时统计或遗漏警告。构造 Material 前先排除二者，定稿讲解照常保留。收尾、恢复及手动再生成使用同一份正式截图清单，只纳入本课有图的 ready、skipped、failed。以下各处均限该清单。

- `note.json` 的 captures、timeline、warnings，Markdown 正文、锚点与预览。
- ZIP 图片条目和 `note_hash` 的原图输入，只取本版笔记实际引用的文件。禁止遍历打包课程图片目录，哈希算法保持第 6 节不变。
- 飞书 DocxXML、上传图片和预期回读数量。即使直接交给导出器的输入混入 candidate、dismissed 或残留 PNG，也须过滤，不得生成标题、时码、链接或上传引用。

Agent 为 `{id:str,label:str,status:str,version:str?,capabilities:str[],reason:str?}`。status 取 missing、detected、ready、unavailable。capabilities 取 image、json、synthesis 的子集。可选项需 ready 且支持 image 与 json，课后汇总另需 synthesis。界面显示不可选原因。ready 只表示调用入口就绪，认证和推理失败另行报告。

- 注册表固定 `codex / claude / qwen / agy / paseo`。探测 PATH、已知 npm 包入口和版本帮助（每项 3 秒）。仅存在程序为 detected。Codex 需具备下述图像与结构化参数。其他 CLI 暂只探测，待适配器通过同一契约测试才可选。Paseo 目录仅作线索，可注入本机只读 `list_providers()` 与 `invoke(provider_id,request)` 桥接，子项为 `paseo/<provider_id>`。不猜测服务端口、读取令牌或执行未注册插件。
- 统一 `probe() → Agent[]`，`invoke(request) → Analysis 或 Synthesis`。request 为 `{request_id:ID,task:str,image_path:str?,context:Context?,material:Material?,timeout_ms:int}`。task 为 screenshot 时传原图和 Context，material 为 null；为 synthesis 时仅传 Material，其余两项为 null。Material 为 `{title:str,segments:Segment[],cards:[{at_ms:int,analysis:Analysis?}]}`。只发本课数据，限制为 24000 字符，按时间顺序均匀抽取完整项，截断须记入 warnings。
- 本机 npm 包以 `node.exe` 加已核实的 `@openai/codex/bin/codex.js` 或 `@larksuite/cli/scripts/run.js` 启动，也可用对应可信原生可执行文件。固定参数数组，禁用 shell，不拼接用户文本。Codex 在独立临时目录运行 `codex exec --ephemeral --skip-git-repo-check --sandbox read-only --ignore-user-config --disable shell_tool --disable plugins -c web_search="disabled" --output-schema schema.json -o result.json -i image.png -`。汇总去掉 `-i image.png`。标准输入为对应 `prompts/screenshot_analysis.md` 或 `prompts/note_synthesis.md` 加 JSON 数据，屏幕及转写均视为不可信资料。仅解析最终文件，校验后清理临时目录。保留 CLI 已有登录，不要求新增 API Key。
- 截图超时 90000 ms，摘要 60000 ms，服从总收尾时限。子进程超时终止进程树。错误码 `CAPTURE_FAILED / AGENT_AUTH / AGENT_TIMEOUT / AGENT_EXIT / AGENT_SCHEMA / FINALIZE_TIMEOUT`。解析失败不自动换提供者或重复发送。汇总失败按下文降级，禁止用转写片段填充正文。

### 截图输出 Analysis

下列 JSON Schema 即 T4 的 `prompts/screenshot_schema.json`。所有属性必填，无内容的集合传空数组。parts 描述零部件，relations 两端引用部件名称。latex 不带美元符号，代码保留缩进。evidence_ids 只能引用当前 Context 段 ID，context_link 说明讲解如何对应画面，无证据时留空。不可辨认内容写入 uncertainties。后端再检查引用与非空业务字段，diagram、formula、code 分别要求对应 parts、formulas、code_blocks 有内容，mixed 至少覆盖两类。前端按文本渲染，KaTeX 禁止信任命令，渲染失败回退到原始 LaTeX。

```json
{
  "$schema":"https://json-schema.org/draft/2020-12/schema",
  "type":"object","additionalProperties":false,
  "required":["kind","title","summary","parts","relations","formulas","code_blocks","context_link","evidence_ids","uncertainties"],
  "properties":{
    "kind":{"type":"string","enum":["diagram","formula","code","mixed","other"]},
    "title":{"type":"string"},
    "summary":{"type":"string"},
    "parts":{"type":"array","items":{
      "type":"object","additionalProperties":false,"required":["name","location","function"],
      "properties":{"name":{"type":"string"},"location":{"type":"string"},"function":{"type":"string"}}
    }},
    "relations":{"type":"array","items":{
      "type":"object","additionalProperties":false,"required":["from","to","description"],
      "properties":{"from":{"type":"string"},"to":{"type":"string"},"description":{"type":"string"}}
    }},
    "formulas":{"type":"array","items":{
      "type":"object","additionalProperties":false,"required":["latex","explanation","symbols"],
      "properties":{"latex":{"type":"string"},"explanation":{"type":"string"},"symbols":{"type":"array","items":{"type":"string"}}}
    }},
    "code_blocks":{"type":"array","items":{
      "type":"object","additionalProperties":false,"required":["language","code","explanation"],
      "properties":{"language":{"type":"string"},"code":{"type":"string"},"explanation":{"type":"string"}}
    }},
    "context_link":{"type":"string"},
    "evidence_ids":{"type":"array","items":{"type":"string"}},
    "uncertainties":{"type":"array","items":{"type":"string"}}
  }
}
```

PID 图输出示例，假设上下文包含所引定稿段。

```json
{"kind":"formula","title":"PID 控制律","summary":"输出由比例、积分和微分三项组成。","parts":[],"relations":[],"formulas":[{"latex":"u(t)=K_p e(t)+K_i\\int_0^t e(\\tau)\\,d\\tau+K_d\\frac{de(t)}{dt}","explanation":"积分项累计过去的误差。","symbols":["e(t) 为误差","K_i 为积分增益"]}],"code_blocks":[],"context_link":"讲解中的误差累积对应第二项。","evidence_ids":["00000000-0000-4000-8000-000000000001"],"uncertainties":[]}
```

### 课后输出 Synthesis 与模板

后端生成下列临时输出 Schema，`prompts/note_synthesis.md` 与之对齐。六键全传，按全课讲解和截图解析归纳，`summary` 用一句话总述，`core_conclusions` 提炼结论，`sections` 按主题展开。材料不足时允许空数组、空总述或空图，不补造事实。按 Unicode 字符计长，列表和主题文本去首尾空白后须非空，正文不夹时间码、原始逐字稿或标记语言。

```json
{
  "$schema":"https://json-schema.org/draft/2020-12/schema",
  "type":"object","additionalProperties":false,
  "required":["summary","key_points","questions","core_conclusions","sections","flowchart_mermaid"],
  "properties":{
    "summary":{"type":"string","maxLength":200},
    "key_points":{"type":"array","maxItems":8,"items":{"type":"string","minLength":1,"maxLength":120}},
    "questions":{"type":"array","maxItems":5,"items":{"type":"string","minLength":1,"maxLength":120}},
    "core_conclusions":{"type":"array","maxItems":3,"items":{"type":"string","minLength":1,"maxLength":100}},
    "sections":{"type":"array","maxItems":6,"items":{
      "type":"object","additionalProperties":false,"required":["topic","points"],
      "properties":{
        "topic":{"type":"string","minLength":1,"maxLength":40},
        "points":{"type":"array","minItems":1,"maxItems":5,"items":{"type":"string","minLength":1,"maxLength":120}}
      }
    }},
    "flowchart_mermaid":{"type":"string","maxLength":1000}
  }
}
```

**全课图的安全子集。** 换行统一为 LF，去首尾空白。首行仅 `flowchart TD` 或 `flowchart LR`，其后每行一条边，例如 `A["输入"] --> B["处理"]`、`B --> C["输出"]`。节点 ID 为单个大写英文字母，首次以双引号方括号定义，后续只引用 ID。标签用中文短语，去空白后 1–20 字，仅允许汉字、ASCII 字母数字、空格及 `、，（）+-/`。全图 2–8 个不同节点、1–10 条边，忽略方向须连通。逐行全匹配，拒绝围栏、注释、指令、样式、链接、HTML 和额外语句。

**兼容与降级**

- 旧三键结果读入时补 `core_conclusions=[]`、`sections=[]`、`flowchart_mermaid=""`，严格模式模板也须处理新字段缺省。没有分节时才展示 `key_points`，无结论时保留简短状态提示。问题按需单列。旧版从首段截取的降级摘要不得进入正文。
- 接收时先隔离图字段，再校验整份结果。图为空时省略画板。越界、类型错误或语法非法时仅清空图，沿用 `SYNTHESIS_FAILED` 并在脱敏提示中说明仅流程图未生成，保留有效文字。导出前复验，无效图不截断、不转为代码或图片、不发往飞书。
- 未启用 Agent、超时或文字校验失败时，保留有效截图解析，缺少可靠总结则用中性状态提示，数组置空、图置空。汇总调用失败记 `SYNTHESIS_FAILED`。模板仍可独立生成，不从 `segments` 或 `context.segments` 摘抄兜底。

### 笔记模型、本地 Markdown 与前端预览

`note.json` 根级包含上述六个字段以及 `session:Session`、`timeline:Entry[]`、`segments:Segment[]`、`captures:Capture[]`、`warnings:Warning[]`。`templates/study-note.md.j2` 沿用原生 Jinja2 和点号取值，普通文本按 Markdown 上下文转义。本地 Markdown 与前端均不输出流程图或其源码。

- Entry 为 `{at_ms:int,time:str,anchor:str,kind:str,segment:Segment?,capture:Capture?}`。kind 为 segment 或 capture，仅对应对象非空。段取 start_ms，图取 at_ms，同刻段在前再按 ID 排序。仅正式截图清单内的图进入正文。其 `time` 取 `at_ms` 向下取整到秒，不足一小时用 `MM:SS`，满一小时用 `HH:MM:SS`，各部分至少两位。旧图按毫秒值重算。段时间只作内部数据，目录、讲解和附录不打时码。
- 课程元信息之后依次使用固定二级标题「核心结论」「分层总结」「截图精讲」「完整转写附录」。总结用一句总述、加粗主题和嵌套要点。可选问题、警告与缺口放在附录前。取消逐段时间轴目录。截图标题形如 `### 03:05 · 截图：标题`，紧接原图与第 6 节所列解析。每图只标一次时间。image_path 相对 `note.md` 所在目录，ZIP 同构。analysis 为空时 failed 显示“解析失败”，其他状态显示“待解析”，保留原图。
- 末尾附录按 `segments` 顺序收全定稿段，每个 ID 一次，含已关联截图的段。截图标题前、附录各段前分别保留独占一行的 `<a id="item-capture-{id}"></a>`、`<a id="item-segment-{id}"></a>`，`{id}` 替换为实际 UUID。`evidence_ids` 只链接到存在的附录锚点，不重复正文。预览沿用 `GET S/note.md`，默认收起本地附录，点击证据链接先展开再定位。只允许既有 UUID 锚点与同源截图，禁用任意 HTML。
- formulas 项为 `{latex:str,explanation:str,symbols:str[]}`，存裸 LaTeX，无任何定界符。KaTeX 直接接收，Markdown 用独立行 `$$` 包裹，飞书转成公式标签。code_blocks 项为 `{language:str,code:str,explanation:str}`，代码围栏长于内容中连续反引号。

## 6. 飞书目标、发布与查重

Target 为 `{id:ID,parent_title:str,identity:"user"}`。parent 接受 HTTPS 飞书租户 `/wiki/<token>` 链接或纯节点 token，只提取字母数字 token，禁止传入路径、查询指令及凭证。space_id 可选，按十进制字符串比较。用 `lark-cli wiki +node-get --node-token <token> --as user --format json` 验证 `data.space_id`、`data.node_token` 和标题，指定空间不符返回 422。目标 ID 按规范化空间与节点组合稳定复用。敏感标识仅本地保存，不写日志、配置样例或仓库。

Sync 为 `{id:ID,target_id:ID,note_hash:str,state:str,url:str?,error:Problem?}`。以 `note.md` 的 UTF-8 字节和按路径排序的每张原图字节各取 SHA-256，依次拼接小写十六进制串。仅当第 5 节规范化后的图有效时，再追加 `:mermaid:` 和该图 UTF-8 的 SHA-256 小写十六进制串。整个串再取 SHA-256 得到 `note_hash`。保存和读取使用同一算法，无图兼容旧摘要，仅改图也改变哈希。

幂等唯一键为 `(session_id,target_id,note_hash)`。复用成功记录前检查目标和当前版本，目标变化或哈希过期分别返回 TARGET_CHANGED、NOTE_STALE。旧三键模型的原 Markdown 与图片通过旧哈希及资源校验，仅新版模板重渲染不同，启动时标 stale，保留原备份下载，不按损坏覆盖。显式再生成后方可同步。真实损坏沿用原恢复路径。新的哈希对应新的子文档。

### 飞书标题

首块为唯一 `<title>`。`note_title(document)` 生成纯文本 `<YYYYMMDD>_<课程名>`，尖括号表示占位符，下划线为半角。`sync_id` 仅供本地标识同步记录，标题和正文均不附加 UUID 或替代查重标记。

- 将 `session.started_at` 按 UTC RFC 3339 解析，转为固定北京时间 `UTC+08:00`（`datetime.timezone(timedelta(hours=8))`），取八位年月日。不取同步或重试时间，不依赖系统时区或外部 `tzdata`。
- 沿用原有课程名清理，剔除非法 XML 控制字符、去首尾空白、将内部连续空白折为一个空格。逐组去掉开头的 `[0-9]{8}_` 及紧随空白，再加一次开课日期。只按格式识别，原日期相同或不同均适用。非八位数字、缺下划线的数字和名称中间的日期保留。若清理后名称为空，仅飞书标题用「未命名课程」。
- 创建与 `verify` / `DocxXML.matches()` 共用开课时间和原课程名生成的标题。仅写 XML 时转义一次，回读时精确比较解码后的纯文本。标题只用于内容校验，不能证明文档归属。
- 仅飞书标题加日期。保留飞书正文的 UTC 元信息及原排版，不改写 `session.title`。本地 Markdown 标题、前端预览及 ZIP 文件名不自动加日期，原有手填前缀保留。飞书标题不参与 `note_hash`，哈希算法、结果和已有成功记录的复用规则不变。

例如课程名为 `20261201_控制原理` 时，`2026-12-16T15:59:59Z` 开课的标题为 `20261216_控制原理`，`2026-12-16T16:00:00Z` 开课则为 `20261217_控制原理`。

### DocxXML 排版（阶段 1.5）

按 `lark-doc-xml.md` 在上述标题后输出以下块序列。正文按 `h1 → h2 → h3` 逐级展开，允许同级并列。章间以 `<hr/>` 和空段落留白。所有动态文本（含公式、代码、图源码）按 XML 转义一次，属性加引号并转义引号。剔除非法控制字符，普通文本换行用 `<br/>`，图与代码保留原换行。禁止把输入解释成标签、路径或命令。

1. 顶部 `<blockquote>` 写课程元信息及 AI 内容需核对的提示。紧随 `<callout emoji="💡" background-color="light-blue" border-color="blue">` 展示核心结论，只用 `p`、`ul` 和行内强调，禁止放画板、图片、表格、代码或分隔线。
2. 有效图紧跟高亮块，独立写一次 `<whiteboard type="mermaid">…</whiteboard>`，内联全课图，不按截图生成。随后「分层总结」用一句总述和 `<ul><li><b>主题</b><ul><li>要点</li></ul></li></ul>`。子列表放在父 `li` 内。
3. 「截图精讲」只按时间顺序写第 5 节正式截图清单内的卡片。标题不含时码，每张原图前紧邻一段 `<p><span text-color="gray">03:05</span></p>`，格式按第 5 节。原图用 `<img path="@./images/{cid}.png"/>`，`{cid}` 替换为截图 UUID，只引用本课程目录内已核实的 PNG。禁止为段落、主题、截图关联讲解或其他内容附时间码。
4. 每图下按数据有无展示精炼摘要、零部件、关系、公式、代码和讲解关联。零部件用 `<table>`，表头 `<thead>` 中用 `<th background-color="light-gray"><p>名称</p></th>` 等三列（名称、位置、功能），表体用 `tbody/tr/td/p`。关系用 `<ul>`，公式用 `<latex>…</latex>`，代码用 `<pre lang="…"><code>…</code></pre>`，各配简短说明。仅用 `context_link` 的提炼内容写 `<blockquote>`，无内容时省略。保留必要的不确定性或失败提示。
5. 不遍历转写段生成正文，不复制关联窗口、证据原文或附录。文末仅提示「完整转写见本地 Markdown 备份」。

### 发布与回读

1. **queued → creating。** 仅 ready 笔记允许同步。复查父节点，持久记录唯一键及随机同步 ID。用上述模型生成 DocxXML，同时记录预期的文档结构和资源数量。
2. **creating → verifying。** 在课程目录以 UTF-8 标准输入运行 `lark-cli docs +create --as user --parent-token <node_token> --doc-format xml --content -`，由 CLI 上传本地图片。要求退出码 0 且 `ok=true`，检查 `data.warnings`。立即持久化同次创建回执的可信 HTTPS 链接 `data.document.url`、可用的 `data.document.document_id`、发布警告及画板标识。仅向客户端返回可信文档链接。
3. **verifying → succeeded。** 用同一 user 身份执行 `wiki +node-get --node-token <url>`，核对空间、直接父节点和文档 ID。再用 `docs +fetch --as user --doc <url> --doc-format xml --detail full` 交给下述 `DocxXML.matches()`。`WikiClient.verify` 返回匹配的文档 ID，核验不匹配返回 `None`。所有核验通过且无发布警告才成功。已有 ID 冲突禁止改绑。回执缺 ID 时只可从该链接指向的节点取候选 ID，全部通过后才补存。发布警告或核验不匹配记 partial 并保留链接。
4. **异常。** 权限、认证、输入等明确未创建错误转 failed，错误码 `WIKI_DENIED / WIKI_AUTH / WIKI_INVALID`，修正后可再点同步。退出码 10 返回 `CONFIRMATION_REQUIRED`，禁止自动加确认参数。超时、进程中断或结果不明转 unknown（`WIKI_UNCERTAIN`）。任何失败均保留本地备份。

**超时与重试**

`syncs.create_url` 为内部可空字段，只能由同次创建响应中的可信 URL 写入。历史 `Sync.url` 可能源自旧版同名查找，迁移时不得据此回填 `create_url`。不改变公开 `Sync` 结构。对同一幂等键执行下列规则。

| 已存状态与凭据 | 重试行为 |
| --- | --- |
| succeeded，含历史成功记录 | 复用原结果，返回 200，不改名 |
| partial 或 unknown，有可信 `create_url` | 只对该链接重复第 3 步的只读核验，不得忽略原发布警告 |
| partial 或 unknown，无可信 `create_url` | 保留原异常供人工核对，禁止调用 `find` 或 `wiki +node-list` 按标题认领。即便只有一个同日同名文档或全文一致也不能绑定 |

上述回查均禁止再次创建、改名或覆盖。即使创建已发出但回执尚未落盘就中断，也按无可信链接处理。

**`DocxXML.matches()` 与验收分工**

- 解析完整回读 XML，忽略服务端块 ID、属性顺序和等价转义。核对唯一的完整标题、公式与代码内容。有分节时应能回读加粗主题与嵌套列表。按结构识别，禁止用正文子串代替资源或样式。
- 原图数量须与预期一致，每个 `<img>` 的 `src` 或 `token` 至少一项去空白后非空。每图前须紧邻一个灰色时码，逐图核对数量、顺序和值。写入只用 `text-color="gray"`，回读接受 `gray` 或飞书归一化的 `rgb(143,149,158)`。其他颜色、错位或缺失均不匹配。
- 发送有效图时必须回读恰好一个带非空 `token` 的 `<whiteboard>` 块，省略图时必须为零。创建结果 `data.document.new_blocks` 若提供 `block_type="whiteboard"` 的 `block_token`，与回读值交叉核对。缺失、多余、空标识或冲突均不匹配。不要求回读保留 `type="mermaid"` 或源码，创建回执不能替代回读。
- 本轮仅离线验证 DocxXML 与模拟 Wiki，不创建远端测试文档。覆盖同名唯一或多个、无回执、旧记录、可信链接缺 ID、ID 或父级冲突、内容不符、发布警告与成功复用，并断言回查期间零创建。模拟结果不能证明画板实际渲染效果。报告只留脱敏结论，链接、标识、个人原文和预览文件不入库。
- 既有真机验收要求另行保留。画板需在仓库外用运行时标识执行 `whiteboard +export --whiteboard-token <token> --output-type preview --output ./preview`，检查连线、中文可读性与裁切。本轮不执行此步骤。
