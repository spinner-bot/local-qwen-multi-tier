# local-qwen-multi-tier

sqs_A100 服务器上的**五档位本地 Qwen 备用服务**：模型权重预先下载到本地，服务按需启动，用完停止，不长期占用共享 GPU。

## 多用户管理工作台

在服务器仓库目录运行以下命令。第一条命令创建账号并输出主令牌，请单独保存。管理进程仅监听回环地址。默认空闲 60 秒后释放它启动的模型。

```bash
scripts/qwen-manager issue alice
scripts/qwen-manager serve
```

本机浏览器打开 `http://127.0.0.1:8120`。其他电脑先执行 `ssh -N -L 8120:127.0.0.1:8120 sqs_A100`，再用同一地址打开工作台。登录后选模型，按需填写项目，点「新建会话」。会话和显式记忆保存在服务器，换终端后用同一账号的主令牌或设备令牌即可继续。浏览器刷新后需重新输入令牌。

点「查看所选模型的启动条件」可核对权重名称、格式、上下文长度和同组卡数。权重已备齐表示下载标记、索引、所需分片及配置文件通过本地检查。网关会单独显示已加载或正在加载的实例。冷启动空闲卡根据最近一次观测显示，最长复用 5 秒，正式启动时会重新选卡。查看详情不会加载模型。

兼容客户端的 Base URL 为 `http://127.0.0.1:8120/v1`，API Key 使用该账号的主令牌或设备令牌，模型填 `l1` 等层级名。`GET /v1/models` 列出层级，`POST /v1/chat/completions` 支持文本消息、常用采样参数和 SSE 流式回复。工作台使用独立的有状态会话接口。可在已启动网关的 `/openapi.json` 查看请求和响应结构。

### 给每台设备单独签发令牌

在服务器上运行以下管理命令。签发和换发只在成功时输出一次新令牌，把它交给对应设备。设备名在该用户内唯一，可以用中文或带内部空格的名称。

```bash
scripts/qwen-manager device issue alice '办公室电脑'
scripts/qwen-manager device issue alice '手机'
scripts/qwen-manager device list alice
scripts/qwen-manager device revoke alice '手机'
scripts/qwen-manager device rotate alice '手机'
```

设备凭据可以直接用于网页、远程命令行和兼容 API。工作台与 `qwen-remote status` 显示本次使用的设备名。程序可读 `GET /api/status` 的 `device` 字段，主令牌对应 `null`。同一账号的所有凭据共享会话、记忆、授权模型和并发名额。

单独撤销或换发后，该设备旧令牌的新请求收到 HTTP 401，其他设备继续使用。已经接纳的推理按原请求处理。设备名标识签发的凭据，复制同一凭据的客户端会一起失效。

`qwen-manager rotate alice` 换发主令牌并停用该账号全部旧设备令牌，`qwen-manager revoke alice` 停用整个账号。以前给多台设备复制了同一个主令牌，可先整体换发，再给各台设备独立签发。设备列表保留已停用的名称，重新启用已有名称用 `device rotate`。已撤销账号先由管理员换发主令牌。

### 个人工作区

管理数据默认位于 `/data/Users/zrh/run/llm/manager`，可通过 `QWEN_MANAGER_HOME` 指定。个人数据按内部用户 ID 分库保存，原有 CLI 的历史库独立保留。项目记忆限同一用户、同名项目；个人记忆用于该用户的所有会话。项目同名记忆优先。

在两台设备上编辑同一条记忆时，网页会检查上次读到的内容。发生冲突会保留草稿并显示服务器现值。核对后可保存草稿，或点列表中的「编辑」采用服务器现值。删除前也会检查内容。个人和各项目的容量分别为 32 条，在已满的范围仍可修改已有记忆。

自动化客户端可通过 `GET /api/memories` 读取条目的 `revision`，在 `PUT` 或 `DELETE /api/memories` 时传入请求头 `X-Memory-Revision`。版本为已保存内容的 SHA-256，相同内容的版本相同。新建时传 `absent` 表示要求该名称为空缺。条件不满足返回 HTTP 412。命令行的 `remember` 和 `forget` 支持 `--if-revision`，省略时沿用原有直接写入行为。

网关每次保留一个活动模型，处理中的请求结束后才切换层级。每个身份默认最多 4 个在途请求，全局最多 32 个。本机管理员用 `scripts/qwen-manager users` 查看账号，用 `scripts/qwen-manager access alice --models l1,l2 --limit 2` 分配层级和额度。`--models none` 保留查阅个人数据的权限，`--models all` 开放全部层级。超额返回 HTTP 429，GPU 不足返回 503。可用 `--idle-seconds` 调整回收时间，`--port` 和 `--backend-port` 调整管理及后台端口。管理员可用 `LLM_GPU_POOL` 缩小空闲卡候选范围。

远端命令行只需 Python 3，可以将 `scripts/qwen-remote` 单独复制到其他电脑。建立同一 SSH 隧道后执行以下命令；每次从终端隐藏输入令牌，也可以指定 `--token-file` 或设置 `QWEN_MANAGER_TOKEN`。

```bash
scripts/qwen-remote models
scripts/qwen-remote models --details
scripts/qwen-remote check l1 l3q
scripts/qwen-remote --json check --all > model-check.json
scripts/qwen-remote status
scripts/qwen-remote status --session <会话ID>
scripts/qwen-remote withdraw <请求ID>
scripts/qwen-remote chat --model l2 --project 研发
scripts/qwen-remote sessions
scripts/qwen-remote sessions --search '误差系数'
scripts/qwen-remote projects
scripts/qwen-remote sessions --project '测站' --search '误差系数'
scripts/qwen-remote sessions --project ''
scripts/qwen-remote rename <会话ID> '实验复核记录'
scripts/qwen-remote chat --session <会话ID> --prompt '继续刚才的话题'
scripts/qwen-remote chat --stream --session <会话ID> --max-tokens 2048 --prompt '逐步解释结果'
scripts/qwen-remote history <会话ID>
read -r -p '输入已有会话 ID：' source_session
branch=$(scripts/qwen-remote fork "$source_session" --model l2)  # 把已保存的对话交给 L2
scripts/qwen-remote chat --session "$branch" --stream
scripts/qwen-remote export <会话ID> --output 对话.txt
scripts/qwen-remote --json export <会话ID> --output 对话.json
scripts/qwen-remote remember --project 研发 术语 '本项目对该术语的说明' --if-revision absent
scripts/qwen-remote --json memories --project 研发
```

程序使用个人令牌请求 `GET /api/models` 可获得同一份详情。返回中的 `sampled_at` 是 GPU 观测时间（UTC），`data` 仅包含本账号获准的层级。`weights` 为 `ready`、`incomplete` 或 `unknown`，`gpu_capacity` 为 `enough`、`insufficient` 或 `unknown`，`runtime` 为 `standby`、`loading` 或 `warm`。已加载的模型可以复用当前实例，切换模型时也可能释放原实例占用的卡。

在交互终端运行 `chat` 时，回答随生成逐段显示。`--no-stream` 可改为整段显示。单次 `--prompt` 或管道调用默认整段返回，加 `--stream` 可逐段接收。`--json chat --stream` 在服务器确认保存后输出完整的一条 JSON。Ctrl+C 或网络中断后，终端会显示会话 ID 和请求键；用相同的 `--session`、`--request-key`、原文 `--prompt` 和原来的 `--max-tokens` 可恢复这一轮。已提交的回答会直接重放，网页历史中只保留一份。

网页可在发送前修改「本轮输出上限」，远程终端可给 `chat` 加 `--max-tokens`。取值为 1 至 8192 个 token，默认 1024。网页在成功发送后恢复默认值，命令行的设置适用于本次进程发出的每一轮。当模型报告达到上限，助手消息旁会显示提示。要补完回答，可在同一会话再发一条“请从刚才停下的地方继续”。同键重试只会取回已提交的回答。

`check` 会依次通过网关执行普通算术问答和多轮流式回忆，可能触发冷启动或模型切换。它使用当前账号的权限，不写入会话和记忆。未点名层级时需显式使用 `--all`。`models --details` 可单独查看启动条件。

报告按层级保存实际回答、请求编号、端到端毫秒数及流式首段正文到达时间。普通请求的耗时可能含排队和冷启动。所有指定层级均完成两项检查时退出码为 0。若仅含通过和资源待测且至少一个待测，退出码为 3。有模型启动失败、回答不符或流提前中断时退出码为 1。验收过程中按 Ctrl+C 会输出已完成的分项和未开始的层级，退出码为 130。程序可从 503 的 `insufficient_gpus` 和 429 的 `queue_full` 识别待测原因。

工作台等待首段回答时，会显示本次请求的排队序号或模型加载状态。在另一终端使用同一账号运行 `scripts/qwen-remote status` 也能查看进度。API 的 `GET /api/status` 保留全站活动数和等待数，`requests` 仅列出当前账号的在途请求。

要从另一台设备撤回自己的排队请求，在工作台展开「我的推理请求」，核对模型和编号后点「撤回排队」。命令行可从 `status` 复制请求编号，执行 `qwen-remote withdraw <请求ID>`。撤回成功即释放该请求的并发名额，原终端收到 HTTP 409（`request_withdrawn`）。会话保留已有问答，稍后可用原请求键重试。

程序集成可调用 `DELETE /api/queue/{request_id}`。成功返回 HTTP 200 和 `state=withdrawn`。若已开始加载或推理，控制端收到 HTTP 409（`request_already_admitted`）和实际阶段，原请求继续执行。其他账号的编号、已结束的请求和未知编号统一返回 HTTP 404。

| 请求字段 | 含义 |
|---|---|
| `id`、`model` | 本次请求编号与层级。无状态推理的响应头 `X-Request-ID` 使用同一编号 |
| `session_id` | 有状态会话的 ID，无状态推理为 `null` |
| `state` | `queued` 等待调度，`loading` 正在切换或启动模型，`running` 已取得推理资源 |
| `queue_position` | 在全站排队请求中的序号，从 1 开始。其他阶段为 `null` |
| `elapsed_seconds` | 从网关接纳此请求开始经过的秒数 |

可用 `--json` 输出机器可读结果。发送失败时，客户端输出会话 ID 和请求键；对同一会话和问题使用相同的 `--request-key` 可以取回已保存的回答。网页和远程命令行共用同一份会话记录。有状态会话先取最近 20 轮问答。如果模型报告超出窗口，网关会逐步移除较早的完整问答，保留显式记忆和当前问题。发生省略时，网页、终端和纯文本导出的助手标签显示实际范围。例如“带入历史 5/24 轮”表示回答只参考了此前 24 轮中的最近 5 轮。全部历史仍可查看。

在工作台侧栏的「查找会话」输入标题、项目名或记得的一段原文，点击结果可继续对话。远程命令行使用 `sessions --search`，API 使用 `GET /api/sessions?q=关键词`。最多输入 128 个字符，按字面子串查找，英文字母忽略 ASCII 大小写，`%` 和 `_` 也可以直接查找。结果仅来自当前账号，按最近活动排序。正文命中时显示最近一次匹配附近的文字。

在「会话所属项目」选择项目后，列表只显示该项目的会话。可以同时搜索正文，选「未分项目」查看创建时留空的会话。「清除」恢复全部项目和空关键词。切换范围会保留右侧已打开的对话和未发送草稿。「更多项目」继续载入项目名，「更多会话」继续读取当前条件下的结果。另一台设备新增项目后，点击「查找」可刷新目录。

API 使用 `GET /api/sessions?project=测站&q=误差系数`。项目名逐字匹配并区分大小写，选定的范围在关键词匹配和分页之前生效。省略 `project` 查看全部，显式 `project=` 只查未分项目。传入项目时成功响应带 `X-Qwen-Project-Filter: exact`；独立终端据此确认网关支持筛选。终端可用 `--offset` 翻会话页。

`GET /api/projects` 按名称返回当前账号的项目及会话数。例如 `{"project":"测站","session_count":3}` 表示该项目有 3 个会话，空名称表示未分项目。项目目录只统计存在的会话，删除最后一个会话后该项目从目录消失，项目记忆仍可使用。每页默认 100 项，`limit` 范围为 1–200。把上页最后一个完整项目名原样传入查询参数 `after` 继续读取，`after=` 从空名称之后开始。终端对应 `projects --limit 50 --after '测站'`。查阅目录和历史无需启动模型。

点击会话标题旁的「改名」可在第一次提问前或之后命名。网页、搜索结果、导出和从该会话新建的分支都会使用新标题。其他设备上已打开的同一会话在下一次前台同步时更新。两端同时编辑时，网页保留你的草稿并显示当前服务器标题，可核对后再保存。改名保留最近问答的排列顺序。

自动化程序可向 `PATCH /api/sessions/{id}` 发送 `{"title":"实验复核记录","expected_title":"此前读到的标题"}`。新标题去除首尾空白后应为 1–100 个字符的单行文本。未命名会话的原名为 `""`。成功返回 `id` 和 `title`。当前已经是目标标题时，重试也成功。其他设备改成不同标题时返回 HTTP 412、`code=title_changed` 和 `current_title`。远程命令行可用 `rename <会话ID> '新标题' --if-title '原名'` 指定这一条件，省略时会在提交前读取现名。

网页点「删除会话」会显示当前标题和页面最后一条消息。确认期间，若另一台设备改名或追加了问答，网页会保留输入草稿并调出最新记录，供你重新核对。确认删除只移除选中的会话及其中的消息，已经创建的分支和个人、项目记忆仍可使用。

终端运行 `scripts/qwen-remote delete <会话ID>`，核对标题与最新一条消息后输入 `y` 确认，直接回车可取消。非交互程序先用 `status --session <会话ID>` 读取标题和最新消息编号，经核对后同时传入 `--if-title '核对时的标题' --if-latest 编号`。未命名的空会话使用空标题和编号 0。

API 客户端可向 `POST /api/sessions/{id}/delete` 发送 `{"title":"核对时的标题","latest_id":42}`。条件匹配返回 204。发生变化时返回 412、`code=session_changed` 和当前会话的 `id`、`title`、`latest_id`（在 `current` 对象内）。读取最新问答并重新核对后再发起删除。当前网关正在写入该会话时返回 409，会话不存在或属于其他账号时返回 404。旧版 `DELETE /api/sessions/{id}` 是无条件操作；新网页和终端只使用核对接口。

打开会话时，网页先读取最近 40 条消息。「更早消息」可以往前翻。点击正文搜索结果会定位并高亮原文，可以查看较新消息或直接回到最新。翻页保留当前草稿，从旧记录发送消息会回到最近的对话。

其他客户端可调用 `GET /api/sessions/{id}/history`。默认取最新一页，`limit` 范围为 1–200。`before` 或 `after` 读取指定消息之前或之后的一页，`through` 读取截至指定消息的记录并包含该消息。一次使用一个游标，值为当前会话的消息 ID。页面中的消息始终按时间升序，`has_older` 和 `has_newer` 表示两端是否还有记录。正文搜索结果的 `match_id` 可直接作为 `through` 使用。

同一个人工作区有写事务时，其他终端可以读取此前已提交的历史、搜索结果、导出文件和记忆。实际写入等待 SQLite 锁超时时，网关返回 HTTP 503、`code=database_busy` 和 `Retry-After`。已经开始的会话流通过 `type=error` 通知客户端。重试同一问答时继续使用原请求键，服务端可取回已保存的回答。

同一账号在其他终端发言后，前台网页每 5 秒检查当前会话的最新提交。正在追读时会补上新问答，阅读较早记录时可以用「回到最新」查看新增内容。切换设备发言、翻页和同步都保留网页里的未发送草稿。如果另一端删除了会话，网页会清除旧历史，草稿可以带到新建会话中发送。

程序可通过 `GET /api/status?session_id=<会话ID>` 读取 `session.id`、`title` 和 `latest_id`。空会话的编号为 0，账号无法访问的会话返回 `session: null`。编号变化时用 `GET /api/sessions/{id}?after=<已读编号>&limit=40` 读取增量。远端脚本也可以运行 `qwen-remote --json status --session <会话ID>`。

工作台会随生成显示回答。「停止等待」保留输入框中的问题，可以直接重发。已完成的问答会同步到其他终端。如果恰好在保存时断线，用相同请求键重试可取回服务器已经保存的回答。

其他界面也可调用 `POST /api/sessions/{id}/turns`，发送 `{"content":"问题","max_tokens":2048}`，其中 `max_tokens` 可省略。默认返回整段 JSON。需要实时回答时设置 `Accept: application/x-ndjson`，并为每次新提问生成唯一的 `Idempotency-Key`。按 UTF-8 逐行读取以下事件。

| 事件 | 客户端处理 |
|---|---|
| `{"type":"delta","text":"文字"}` | 追加到正在显示的回答 |
| `{"type":"done","omitted_history_turns":0}` | 问答已保存，可清空草稿 |
| `{"type":"error","detail":"…"}` | 显示错误，保留草稿供重试 |

普通 JSON 回复、流式 `done` 和历史助手消息仅在模型明确报告截断时带有 `"finish_reason":"length"`。纯文本导出在助手标签中说明截断。旧记录缺少结束原因。

新回答还包含 `history_context`。例如 `{"total_turns":24,"included_turns":5}` 表示准备输入时共有 24 轮，实际向模型发送最近 5 轮。当前问题、系统提示和显式记忆另外传入。普通回复、流式 `done`、历史消息、JSON 导出、分支及同键重放共享这份记录。较早版本没有记录的回答省略此对象。原有的 `omitted_history_turns` 只统计因模型窗口不足额外移除的轮数。要计算全部未带入的历史，用 `total_turns - included_turns`。

未收到终止事件就断线时，保留原问题、输出上限和请求键。重新发送后，服务器会返回已保存的同一回答或重新生成。生成期间，另一终端仍能查看原历史，向同一会话发言或删除会话会收到 HTTP 409。

### 下载自己的全部显式记忆

在工作台「记忆」标题旁点击「导出全部记忆 (.json)」，或在已经配置网关和令牌的终端执行以下命令。省略 `--output` 会把 JSON 写到标准输出。指定文件时，终端只在完整接收后发布新文件；目标已存在会报错。

```bash
scripts/qwen-remote export-memories --output ./我的记忆.json
```

API 为 `GET /api/memories/export`，接受本人主令牌或设备令牌。一个文件包含个人记忆和每个项目的已保存记忆，包括没有会话的项目。每条记录保留范围、名称和原文，个人范围的 `project` 为空字符串。个人和项目里同名的条目会分别保留。导出无需加载模型；文件代表开始导出时已提交的数据，下载期间仍可从其他设备保存记忆。

```json
{"format":"local-qwen-memories","schema_version":1,"memories":[{"project":"","key":"偏好语言","value":"中文"},{"project":"整理资料","key":"偏好语言","value":"英文"}]}
```

### 从记忆文件补回缺失条目

工作台「记忆」区展开「从 JSON 恢复记忆」，选择文件并点击「预览差异」。核对新增、相同和冲突的数量，再点击「确认补回缺失记忆」。同名而内容不同的条目保留目标账号原值。个人与各项目分别处理，项目可以没有会话。预览不会建立或升级目标工作区。

```bash
scripts/qwen-remote import-memories ./我的记忆.json
# 把上一步显示的 64 位预览版本填入 revision
scripts/qwen-remote import-memories ./我的记忆.json --apply "$revision"
```

加全局 `--json` 可获得机器可读结果。终端在确认时将请求键写到标准错误。连接中断后用同一文件、同一 `--apply` 参数及 `--request-key 原键` 重试，可取回原回执。即使另一设备随后主动删除了某条记忆，重放仍然只返回该次结果。网页会为当前确认保留同一请求键，遇到断线可再次点击确认。

| API 操作 | 请求和结果 |
| --- | --- |
| 预览 | `POST /api/memories/import`，使用本人或设备令牌和 `Content-Type: application/json`，请求体是完整 v1 记忆文件。返回 `revision`、`missing`、`same`、`conflicts`、`can_apply` 及超额范围数。冲突和超额范围分别最多列出前 20 项，计数涵盖全部条目。 |
| 确认 | 用同一文件请求 `POST /api/memories/import?mode=apply&revision=预览版本`，提供 `Idempotency-Key`。成功返回原预览计数和本次 `added`。范围配额为 32，若一处无法容纳新增记忆，整批保持原状。 |
| 重核 | 影响预览的目标内容、文件字节或额度变化返回 412。容量不足、同键用于另一文件或预览返回 409。格式错误返回 422，大小超过网关 `--import-max-mib` 设置返回 413。 |

导入仅处理当前账号的显式记忆，模型待机时可用。管理员的工作区备份同时保留已保存记忆和确认回执，异位恢复后仍可凭原键核对。[验收记录](docs/管理系统迭代/035-预览并恢复个人记忆文件/)

### 查看个人推理用量

在工作台侧栏展开「我的推理用量」。选择天数和 UTC 截止日期，或保留空日期查看截至今天的数据。面板列出完成次数、有有效用量回执的次数，以及按模型和入口汇总的输入、输出 token。其他设备完成推理后可点击「刷新用量」。工作区新回答带有用量时，助手标签也会显示该轮的数字。

```bash
scripts/qwen-remote usage --days 7
scripts/qwen-remote --json usage --days 31 --through 2026-10-31
```

使用个人或设备令牌请求 `GET /api/usage?days=7`。天数范围为 1–365，默认 30。查询参数 `through=YYYY-MM-DD` 指定包含的最后一天，可查询任意往期区间。响应包含 `from_date`、`through_date`、`timezone`、`totals` 及 `by_model`。每项明细包含模型层级与入口 `workspace` 或 `api`。同一账号的多台设备共用汇总。

例如，`requests=3`、`reported_requests=2`、`prompt_tokens=32`、`completion_tokens=8`、`total_tokens=40` 表示完成了三次推理，后端为其中两次报告了共 40 个 token，第三次的用量未知。只有后端给出完整、一致的三项计数时才纳入 token 合计。原生 `/v1/chat/completions` 流式客户端如需实际 token 数，请在请求中传 `"stream_options":{"include_usage":true}`。网页和工作区流式客户端会自动请求回执。

统计从升级后开始。工作区回答保存时同步记账，重试取回原回答只计一次。拒绝、首段断开或工作区保存失败的请求不会记为完成。分支保留已有回答的单轮回执，分支、导入和删除操作均不会改变累计推理量。个人第 1 版 JSON 导出继续使用原有字段；管理员的工作区备份包含用量统计和本地单轮回执。原生接口如在模型完成后遇到统计库写入失败，网关保留生成结果，并将该次统计失败及请求编号写入服务器日志。

### 本机管理员查询用量

可以在网关运行或关闭时直接查询管理目录。命令使用当前操作系统账号的文件权限，支持恢复后尚未换发凭据的账号。默认统计截至 UTC 今天的 30 天。加 `--user` 精确选择一个账号，加 `--through` 指定包含的截止日，`--days` 接受 1–365。

```bash
scripts/qwen-manager usage --days 7
scripts/qwen-manager usage --user alice --days 31 --through 2026-10-31 --json
```

报告包含各账号的启用状态、完成次数、有效回执数、输入和输出 token，以及按模型和入口合并的明细。JSON 的 `accounts` 也包含每个可统计账号自己的 `by_model`。查询只访问现有 SQLite 文件，按账号读取各自已经提交的数据，支持在线 WAL。各账号的读取时刻可能不同。查询无需令牌、网关或模型进程。

| 工作区状态 | 如何解读 |
| --- | --- |
| `ready` | 有账本。完成次数为 0 表示区间内没有已记账的完成请求。 |
| `no_workspace` | 找不到该账号的工作区文件。仅签发凭据、尚未建立工作区的账号也属此类。 |
| `legacy` | 识别到旧工作区，还没有用量账本。报告不会迁移旧库或从对话倒推数字。 |
| `unavailable` | 工作区忙、无法读取或结构与数据异常。账号行给出原因，省略计数。 |

`coverage` 给出四种状态的账号数，`totals` 和 `by_model` 只累计 `ready` 账号。退出码 0 表示所有选中账号的工作区状态均已识别，历史用量的覆盖仍取决于各自开始记账的时间。退出码 3 表示存在读取失败，已读小计仍输出，`complete` 为 `false`。退出码 2 表示参数、用户名或注册表错误，没有报告输出。[验收记录](docs/管理系统迭代/033-本机管理员只读用量汇总/)

### 分支续聊与导出自己的会话

要从小模型切到大模型继续讨论，在已打开的会话点「分支续聊」，选择目标模型后点「创建并打开」。新分支继承全部已保存的问答、标题和项目，后续发言各自保存。原会话中正在生成的回答会在提交后进入原会话。未发送的网页草稿可以带到新分支。创建分支期间模型可保持待机，发送下一条消息时才需要显卡。

终端的 `fork` 在标准输出返回新会话 ID，可直接传给 `chat --session`。连接中断后将标准错误显示的分支请求键填入 `--request-key` 重试。API 使用 `POST /api/sessions/{id}/fork`，正文为 `{"model":"l2"}`。提供 `Idempotency-Key` 时首次创建返回 201，重试取得同一分支返回 200。同一源会话的同一键用于不同目标返回 409，分支已删除则返回 410。跨账号访问源会话返回 404，对目标模型缺少授权返回 403。分支保留原消息的角色和时间，分配独立的消息 ID。网页、终端与导出文件会标注继承回答的原始模型，多次分支仍能追溯。JSON 对继承的助手消息附带 `origin_tier`，本会话新生成的回答由 `session.tier` 标识。后续提问应用目标模型的上下文窗口和当前个人、项目记忆。

在网页打开目标会话，点「导出会话」选择纯文本或 JSON。下载的是开始生成文件时已经保存的全部消息，即使页面只加载了最近 40 条。导出期间可以继续输入；切换会话或退出会取消本页尚未完成的下载。终端的 `export` 命令使用相同数据，省略 `--output` 时写到标准输出，指定文件时会在完整接收后保存为新文件。

API 使用个人令牌请求 `GET /api/sessions/{id}/export?format=txt` 或 `format=json`。TXT 适合阅读。JSON 的 `schema_version` 为 1，`session` 含会话 ID、模型层级、标题、项目和创建更新时间，`messages` 按顺序保留消息 ID、角色、正文及时间。内容限当前账号选中的会话，数据源是已经提交的问答；记忆被回答引用时，引文也会随正文保存。导出已有历史无需启动模型。

### 从个人 JSON 导出恢复会话

在工作台的会话侧栏展开「从 JSON 导入会话」，选择文件和有权使用的模型，点「导入为新会话」。默认沿用文件中的模型。导入会打开一份独立副本，保留标题、项目和全部问答。输入框中的草稿会带到副本，点「发送」才会提交。临时断网时，在同一页面保留文件和模型选择，再点一次即可取回同一份副本。

终端可使用下面的命令。第一行备份个人会话，第二行在当前账号下恢复到 L2，第三行用新会话编号续聊。可从另一台设备执行后两行。

```bash
scripts/qwen-remote --json export "$session" --output 交接.json
restored=$(scripts/qwen-remote import 交接.json --model l2 --request-key handoff-01)
scripts/qwen-remote chat --session "$restored" --prompt '继续上次的讨论'
```

程序集成可向 `POST /api/sessions/import` 发送原始 UTF-8 JSON 文件，设置 `Content-Type: application/json` 和个人或设备令牌。可用查询参数 `?model=l2` 指定续聊模型。首次返回 201 和新会话信息。可选的 `Idempotency-Key` 在当前账号内生效，重试须使用相同文件字节和目标模型。成功重试返回 200 和同一编号，键已用于其他文件或模型返回 409，原副本已删除返回 410。CLI 会在上传前将请求键写到标准错误。再次主动导入另一份副本可换新键。

导入接受 `schema_version: 1` 的工作台 JSON，兼容早期未记录截断与历史范围的导出。会话与消息使用当前工作区分配的编号。创建时间、更新时间、消息时间、正文以及文件内已有的助手来源和生成信息会保存。切换模型时，此前回答会标出原模型。后续提问只读取当前账号的个人及同名项目记忆。单条历史消息超过推理接口的 200,000 字符上限时，完整原文仍可查看和导出；下一问带入该轮之后可容纳的最近完整问答，并记录实际参考轮数。

导入只写工作区，模型保持原运行状态。默认文件上限为 256 MiB，可用 `scripts/qwen-manager serve --import-max-mib 512` 调整。普通 API 的请求体上限仍为 1 MiB。超过文件上限返回 413，媒体类型错误返回 415，文件损坏或格式不符返回 422。服务器校验文件后才在一笔事务中保存会话。

### 备份和恢复工作区

本机管理员可在线备份账号配置、个人和项目记忆、会话历史及请求回执。每个 SQLite 库都有一致的快照，不同账号的快照可能取自备份期间的不同时间。正式迁移需要全站同一时点时，先让在途请求结束，停止源网关并暂停账号配置变更，再做最终备份。

```bash
private=/data/Users/zrh/run/llm/backups
mkdir -p -m 700 "$private"
archive="$private/workspace-$(date +%Y%m%d-%H%M%S).zip"
scripts/qwen-manager backup "$archive"
restored=$(scripts/qwen-manager restore "$archive" --into "$private")
QWEN_MANAGER_HOME="$restored" scripts/qwen-manager users
QWEN_MANAGER_HOME="$restored" scripts/qwen-manager rotate alice
QWEN_MANAGER_HOME="$restored" scripts/qwen-manager serve --port 8121 --backend-port 8130
```

`restore` 检查归档清单、各文件的 SHA-256、数据库完整性和账号归属，在指定父目录下建立新的私有工作区，并输出路径。上例在独立端口启动恢复副本。备份保留账号 ID、模型范围和额度。备份保留命名设备的名称。恢复后所有旧令牌均失效，管理员先用 `rotate` 换发主令牌，再用 `device rotate 用户名 设备名` 启用所需的设备。归档里含有可直接读取的对话和记忆，应存放在管理员能控制的存储位置。

开发过程、验收记录与复验脚本保存在 [管理系统迭代](docs/管理系统迭代)。

## 分级

| 级别 | 模型 | 量化 | 权重 | 卡 | 端口 | 上下文 | 定位 |
|---|---|---|---:|---|---:|---:|---|
| L1 极速 | Qwen3.5-4B | bf16 | 9.3 GB | 动态 1 卡 | 8101 | 32k | 冒烟、分类、路由、短摘要 |
| L2 日常 | Qwen3.5-9B | bf16 | 19.3 GB | 动态 1 卡 | 8102 | 32k | 问答、翻译、抽取、改写 |
| L3 质量 | Qwen3.5-27B | GPTQ-Int4 | 30.2 GB | 动态 1 卡 | 8103 | 16k | 代码、复杂指令、长文档 |
| L3Q 质量+ | Qwen3.5-27B | bf16 (TP2) | 55.6 GB | 动态 2 卡 | 8103 | 32k | 质量优先，替换 L4 时使用 |
| L4 吞吐 | Qwen3.5-35B-A3B | GPTQ-Int4 | 24.4 GB | 动态 1 卡 | 8104 | 32k | 高并发、agent、批量标注 |
| L5 旗舰 | Qwen3.5-122B-A10B | GPTQ-Int4 (TP4) | 78.9 GB | 动态 4 卡 | 8110 | 64k | 最难任务，慢但最强 |

五个常用档位的登记大小合计约 162 GB，含 L3Q 的六套合计约 218 GB，统一放在 `/data/Users/zrh/models/`（不入库）。

## GPU 布局

网关和本机启动器在取得分配锁后动态选择空闲卡。L1、L2、L3、L4 各需任意一张，L3Q 需同组两张，L5 需同组四张。当前主机的两组设备是 0–3 和 4–7。即使全机有四张空闲卡，分散在两组时 L5 仍需等待。可用 `LLM_GPU_POOL` 缩小候选范围。未设置时检查服务器可见的设备，显式设为空时可分配设备数为零。

`config/gpu-groups` 每行用空格列出一个物理组的设备编号。模型目录读取同一份分组。卡被其他计算进程使用、显存已用超过 2000 MiB、已有本项目租约或探测失败时，默认启动会跳过这张卡。多个本项目启动器共享每卡租约，模型进程退出后释放。

```
L1 4B        :8101  TP=1
L2 9B        :8102  TP=1
L3 27B       :8103  TP=1
L4 35B-A3B   :8104  TP=1
L3Q 27B BF16 :8103  TP=2
L5 122B      :8110  TP=4
```

默认采用备用模式：只将权重保存在磁盘，所有推理服务停止。使用时启动器动态选择空闲 GPU，结束后停止服务。L5 的两个旧模式名都停止其他层级并动态选择 4 张空闲卡：

| 模式 | L5 用卡 | 前提 | L1–L4 |
|---|---|---|---|
| `flagship` / `flagship-local` | 动态选择同一组的 4 张空闲卡 | 至少一个组内有 4 张空闲卡 | 其他层级停止 |

## 运行模式

```bash
scripts/llm-mode standby         # 默认：停止所有服务，保留磁盘权重
scripts/llm-up l2                # 按需启动 L2（自动选择一张空闲卡）
scripts/llm-down l2              # 用完释放显存
scripts/llm-chat l2              # 按需启动 L2，退出对话时自动停止
scripts/llm-chat l2 --prompt '你好'  # 单轮调用，完成后自动停止
scripts/llm-mode flagship-local  # 停其他层级，L5 自动选 4 张空闲卡
scripts/llm-mode flagship        # 与 flagship-local 一样，L5 自动选 4 张空闲卡
scripts/llm-mode quality         # 停其他层级，L3Q 自动选 2 张空闲卡
scripts/llm-mode stop            # 全部停止（与 standby 一样保留权重）
scripts/llm-status               # 查看状态
```

`standby`/`stop` 只停止本项目的推理服务，不会删除模型权重、运行环境、对话记录或记忆库。权重应在需要使用前下载并校验完成；服务启动不会自动访问 Hugging Face 下载权重。

## 对话客户端与记忆

```bash
scripts/llm-chat l2                    # 自动启动/连接 L2，退出时释放本次启动的服务
scripts/llm-chat l2 --prompt '你好'     # 单轮对话
scripts/chat l2 --session <会话ID>      # 连接已运行的 API 并继续会话
scripts/chat --list-sessions            # 查看本地会话
scripts/chat --list-memories            # 查看显式保存的记忆
scripts/download-models l2              # 提前准备指定层级，支持断点续传
scripts/download-models --deep l2       # 逐文件检查已有 L2，需要时从下载源修复
scripts/verify-models                   # 快速检查计划内权重标记、索引和分片是否齐备
scripts/verify-models --deep l2         # 离线按下载摘要核对 L2 的每个分片
nice -n 10 ionice -c3 scripts/verify-models --deep --all --json > weights-audit.json
scripts/llm-test-cpu l1                 # 不用 GPU，加载 L1 并跑三组推理检查
scripts/llm-test-tier l2                # 空卡时自动启动 L2、跑在线检查并释放服务
scripts/test                            # 运行本地逻辑测试
scripts/test --live l2                  # 另对已运行的 L2 API 做推理冒烟测试
```

`scripts/download-models` 默认按 `DOWNLOAD_ORDER` 准备五个常用层级。可指定一个或多个层级，也可用 `--all` 包含可选的 L3Q。已有就绪标记时默认做本地快速检查。若只丢失标记，保留 `.cache/huggingface/download` 就能离线核对并恢复。带 `--deep` 时，准备程序也会逐字节核对已标记的目录。若发现缺件或摘要不符，准备程序会尝试下载修复。有有效的索引下载记录时，会沿用记录中的版本。重复执行可续传，两个终端同时准备同一目录会共用同一份结果。全部就绪退出 0，有失败退出 1，参数有误退出 2。

仅需检查时使用 `scripts/verify-models`。维护时可用 `--deep --all` 顺序读完六套已下载权重（包括 L3Q），同时核对权重索引、分词器和推理配置。终端会显示逐分片进度。重定向日志时可加 `--progress` 保留这些行。`--json` 将逐文件报告写到标准输出，进度走标准错误。退出码 0 表示全部核对成功，1 表示有文件缺失、摘要不同或无法核验，2 表示参数有误。基线来自模型目录里的 `.cache/huggingface/download/*.metadata`，迁移权重时需一起保留。网关查询和按需启动继续使用快速检查。[六层实测](docs/管理系统迭代/020-已下载权重的离线逐字节核验/)

交互中可用 `/remember 键: 内容` 添加记忆、`/forget 键` 删除记忆、`/memories` 查看记忆、`/clear` 清除当前会话历史。记忆不会自动从对话中提取。会话和记忆保存在 `/data/Users/zrh/run/llm/chat.sqlite3`，仅本机使用；数据库文件权限为 600。停止模型服务不会删除这些记录。

对话客户端默认禁用模型思考过程，使用 OpenAI 兼容的 `/v1/chat/completions` 接口。API 地址按 `models.tsv` 中的层级端口选择；可用 `LLM_API_BASE_URL` 覆盖地址。

## 决策规则

1. 权重 + 目标上下文 KV ≤ 单卡 ~36 GiB → 单卡，不拆 TP；吞吐不够加副本。
2. 装不下或需要更长上下文 → TP2（L3Q）；只有 L5 用满 4 卡。
3. 160 GiB 是**单任务可用容量**，不是多进程共享内存池。
4. 各层按请求动态选择卡号。权重留在磁盘，管理网关在模型空闲后回收显存。

## 路由

LiteLLM 网关（`config/litellm.yaml`）暴露 `l1`–`l5` 别名，默认质量降级链：

```
l5 → l4 → l3 → l2 → l1
l4 → l3 → l2 → l1
l3 → l2 → l1
```

网关未部署时，客户端可直接按端口访问各档位（OpenAI 兼容接口）。

## 目录

| 路径 | 内容 | 入库 |
|---|---|---|
| `models.tsv` | 模型注册表（层级/路径/卡/端口/上下文） | 是 |
| `config/tiers.env` | 启动器分级参数 | 是 |
| `config/gpu-groups` | 主机物理卡组，每行一组 | 是 |
| `config/litellm.yaml` | 网关路由与降级 | 是 |
| `scripts/llm-up` / `llm-down` / `llm-status` / `llm-mode` | 启停与状态 | 是 |
| `scripts/llm-chat` / `scripts/chat` | 按需启动和本地会话对话 | 是 |
| `scripts/verify-models` / `scripts/test` / `scripts/llm-test*` | 权重与模型验证 | 是 |
| `scripts/llm-test-cpu` | L1/L2 CPU 加载与离线推理检查 | 是 |
| `src/local_qwen/` | API 客户端、会话与记忆存储 | 是 |
| `/data/Users/zrh/models/` | 权重 | 否 |
| `/data/Users/zrh/.envs/envs/vllm/` | 运行环境 | 否 |
| `/data/Users/zrh/run/llm/` | PID 与日志 | 否 |

## 快速开始

```bash
# 环境（一次性）
/data/Users/zrh/.envs/bin/micromamba create -p /data/Users/zrh/.envs/envs/vllm python=3.11 -y
/data/Users/zrh/.envs/envs/vllm/bin/pip install vllm ijson "huggingface_hub[cli]"

# 提前准备权重，下载后核对内容再写入就绪标记（可断点续传，不占 GPU）
scripts/download-models

# 确认服务全部停止；需要时再单独启动目标层级
scripts/llm-mode standby
scripts/llm-status

# 自动化逻辑测试（不启动模型或占用 GPU）
/data/Users/zrh/.envs/envs/vllm/bin/python -m unittest discover -s tests -v
```

## 安全与共享

- 服务一律绑定 `127.0.0.1`，外部访问走 SSH 隧道：`ssh -L 8101:127.0.0.1:8101 sqs_A100`
- API key 放 `/data/Users/zrh/.secrets/llm_api_key`（600 权限），不入库
- 启停脚本只操作自己的 PID 文件，不按进程名 kill，不碰他人任务
- 共享 root 环境：任何文件对同机成员可读，勿在仓库中放凭据
