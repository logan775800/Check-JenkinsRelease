# jenkins-bot（Slack 发版机器人）

在 Slack 频道里按站点发布 Jenkins 服务：贴发布单 → @ 站点编号 → 核对计划 → 点「确认发布」→ 机器人逐个触发 job、跟踪到结束、按 **Git 实际拉到的分支** 核对并回结论。

和网页版（`app.py`）共用同一套解析与核对代码，两边口径一致。

---

## 文件

| 文件 | 作用 |
|---|---|
| `bot.py` | 机器人本体（Slack 事件、计划、触发、跟踪、看板、记录） |
| `app.py` | 网页版；机器人 `import app` 复用发布单解析、站点/组件识别、`run_check` 核对、Jenkins 访问 |
| `release_link.py` | 发布单链接的解析（纯文本处理，不连 Slack/Jenkins）；`Dockerfile.bot` 里要一起 COPY |
| `Dockerfile.bot` | 机器人镜像（网页版坚持零依赖，机器人要 `slack_bolt`，所以单独一个镜像） |
| `docker-compose.yml` | 两个服务：`jenkins-check`（网页）、`jenkins-bot`（机器人） |

## 依赖

- Python 3.12、`slack_bolt>=1.18,<2`（镜像里装）
- Slack App：**Socket Mode**（机器人主动连 Slack，服务器不开端口、不需要公网回调）
  - Bot scopes：`app_mentions:read` `chat:write` `channels:history` `groups:history` `im:history`
  - Events：`app_mention` `message.im`；Interactivity 打开（按钮）
  - **不要开 Distribute App（公开分发）**
- Jenkins：AR 那套 + 后台（Admin）那套，凭据沿用网页版 `.env`；触发用的账号需要 Build 权限
- 服务器出口 IP 要在两套 Jenkins 前面的 WAF 白名单里

## 配置

两份 env，都**不进仓库**：

| 变量 | 放在 | 说明 |
|---|---|---|
| `JENKINS_URL` `JENKINS_USER` `JENKINS_API_TOKEN` | 仓库目录 `.env` | 和网页版共用 |
| `ADMIN_JENKINS_URL` `ADMIN_JENKINS_USER` `ADMIN_JENKINS_TOKEN` | 仓库目录 `.env` | 后台那套；不配则后台服务不发 |
| `SLACK_APP_TOKEN`（xapp-）`SLACK_BOT_TOKEN`（xoxb-） | 仓库外 `/data/release-bot/.env` | chmod 600 |
| `BOT_ALLOWED_USERS` | 仓库外 `/data/release-bot/.env` | 能点「确认发布」的 Slack user id，逗号分隔。**空 = 谁都不能发**（安全默认）。加人 = 给他生产发布权限 |
| `BOT_READONLY_CHANNELS` | 仓库外 `/data/release-bot/.env` | 只读频道 ID，逗号分隔：机器人进去只为了读发布单，那里有人 @ 它不响应 |
| `BOT_H5_USERS` | 仓库外 `/data/release-bot/.env` | 前端开发名单 `U123:名字,U456:名字`（= Slack 用户组 @ym_web）：他们的一句话发版没写服务时按 H5Web。组里换人要手动改 |
| `BOT_TZ` | compose | 消息里的时间时区，默认 `Asia/Dubai`（UTC+4） |
| `BOT_STALE_HOURS` | 环境变量 | 服务清单多久没更新就不给确认按钮，默认 12 |
| `BOT_BOARD_EVERY` | 环境变量 | 有站点在发布时看板刷新间隔（秒），默认 60 |
| `BOT_SLOW_NOTICE` | 环境变量 | 几秒没回话就先在线程里说「正在读 Jenkins，稍等」，默认 5；0 = 关 |
| `BOT_STATE` | compose | 状态文件路径，容器内 `/state/state.json` |
| `BOT_OFFLINE` | **只在本地测试用** | =1 时不向 Slack 校验 token；线上别设 |

## 状态与数据（容器内 `/state` = 宿主机 `/data/release-bot/state`）

| 文件 | 内容 | 丢了会怎样 |
|---|---|---|
| `state.json` | 每个频道的服务清单、站点清单、看板消息 ts；站点分组（中台/非中台）；**正在发布的站点 `running`**；多站批次 `batches` | 要重发服务/站点清单；正在发布的站重启后无法续跟 |
| `releases.jsonl` | 每次确认/触发/结果一行，追加写，永久保留（`@jenkins-bot 记录 AR035` 读它） | 历史记录没了，不影响发布 |

只在内存里的：未确认的计划（重启后旧按钮失效，重新 @ 即可）、build_admin 在途锁。

## 关键行为（改代码前先知道）

- **触发构建一律显式传参**（`buildWithParameters?TAG=…` / `BRANCH_NAME=…`），不用 job 默认值；分支简写（`v3-uat`）先在 Jenkins 历史值里唯一匹配成全名（`feature/v3-uat`），匹配不上或多个就拒发。
- **核对比 Git 实际拉到的分支**（`lastBuiltRevision`），不比自己传的参数（比参数永远相等）。
- **发布单链接**（`@jenkins-bot <Slack 链接>`，12-25）：`cmd_link` 读原文（`conversations.replies`，机器人要在那个频道里）→ `release_link.parse_post` → `audit_post` 逐站对 Jenkins → 「确认清单」按钮（`confirm_list`）只写 `state.json` 的服务+站点清单，**不触发发布**；之后照旧 `@jenkins-bot ar036`。
  - 只取 V1：站点只从【发布环境】取（发布内容里提到的站号不算），服务只从【发布步骤】取；支付中台/工单/GameSaas/SQL 行列在「不由机器人发」。
  - 每一行都要有去处，看不懂就不给按钮、不猜：不认识的服务、分支写法看不懂、标题站数和实际不符、某组没写分支、同一服务两个分支、删除线/「先不发」、`ar077-web` 单站写法、缺 job。新写法确认是哪个服务后加进 `app.COMPONENT_ALIAS`。
  - 只提醒不拦：换分支、版本倒退、分批、编辑过、超过 12 小时、线程里提到分支/站点调整。
  - 点确认时重新读原文，和审核时不一样就不记。审核 15 分钟有效，只在内存里（重启失效）。
  - 链接必须单独发：`web ar035 <链接>` 直接拒绝，否则链接会被当成分支。
  - **一句话发版**（12-25）：链接指向的消息没有任何【发布…】段时走 `cmd_oneline`，如「ar013发一下feature/v3-uat」→ 贴出原话和识别结果 → 直接出发布计划，照旧点「确认发布」才发。只读链接指向的那一条，不去线程里找。没写服务时**看是谁说的**：在 `BOT_H5_USERS` 里 → H5Web（分支只有别的服务在用则拒绝）；不在 → 拒绝，要求写明服务。提问、否定、多个分支、没站点/分支一律拒绝并说原因。测试 `local/t_oneline.py`。
  - 测试：`local/t_release_link.py`（含真实发布单回放、和旧解析器对比）、`local/live_audit.py`（真 Jenkins 只读审核）。
- **按视图发**（`web ar107 [分支]`）：`parse_view_cmd` 只认精确别名；必须在「服务清单」判断**之前**解析——发布单解析会把 `web ar107` 当成一行「web → ar107」把清单改坏。带分支 = 临时用，不改清单、不受过期限制。分支名长得像站点编号（新站分支叫 `ar110`）时，同一个编号第二次出现当分支：`web ar110 ar110`。
- **后端只发 Fast-* 那套（12-24 起，取代 11-25 的「只发 Old」）**：Fast job 名 `ARxxx-服务`（无国家后缀，参数 `BUILD_NO` = `服务-Build` 的构建号，从那次编译拷包部署）。`app.keep_job` 把 Old-* 后端 job（带国家后缀）从计划和核对里排除；H5Web（Pages）和后台 Admin 不变。
  - 发版（12-24 改走父 job，和团队手点流程一致）：后端 Fast job 和后台 Admin 不再由机器人直接点，而是驱动 Jenkins「全站发布-真实发布到各个站点」父 job（`BOT_PARENT_JOB`）。一个站一轮 `parent_flow`：
    1. 编译：父 job 开始时取各 `服务-Build` / build_admin 的**最近一次成功**（不认 TAG），所以机器人先保证最近一次成功 = 发布单版本（`svc_build_status` / `ensure_svc_build`）：最近一次成功不是这个 TAG、包被清、浮动分支早于服务清单时刻 → 编一次（同版本全局只编一次）；有别的版本在编 → 等它编完再判断；自己编完又被别人顶掉 → 报失败，不编第二次。
    2. 父 job 被别人占着（在跑/排队）→ 等，最多 `PARENT_TIMEOUT`（1 小时）。
    3. `DEPLOY=站:服务,...&DRY_RUN=true` 打印，`verify_dry` 比对：描述里每个服务的构建号/TAG = 第 1 步核对的、站点列表有本站、日志没有 ⚠/认不出的勾选/本站会跳过。打印贴到线程；对不上 → 全部判「没发」，带原因和重发按钮。
    4. 真发前再查一次最近一次成功没变；先落盘 `parent_pre`，再 `DRY_RUN=false` 真发，马上落盘队列号/构建号。
    5. 认领：从父 job 日志 `Starting building: X #N`（Fast）/ `admin-jenkins：X #N`（Admin）拿下游构建号交给主循环跟踪；父 job 结束还没认领到的判「父 job 没发它」。认领完也持锁到父 job 整轮结束（它的 Admin 队列每个站都核对 build_admin 没变，下一站这时打包会让它中途停）。
    - 全程 `_parent_lock`：同一时刻机器人只跑一轮父 job，多站按顺序。机器人自己触发的父 job 构建号/队列号在 `_parent_mine(_q)`，确认拦截只拦别人的。
    - 重启：已 `parent_pre` 的只认领（按队列号 → 按「确认后、同 DEPLOY、DRY_RUN=false」的构建找），找不到如实报「没有补发」；没到真发那步的整轮重来（DRY_RUN 不发布，重来无害）。
    - 重发：走父 job 的 target 重发 = 再走一轮父 job（只勾失败的服务），不直接点 Fast job。
    - （12-24 第二版）H5Web 也走父 job（`psvc=H5Web`，`H5_BRANCH`=计划里的分支）。
- **批量 = 一轮父 job（12-24 他定：验证站要拦、ON_FAIL 用停止、取消站数上限、`all` 指令、多站写法保留）**
  - 依据（父 job 最近 21 次真发）：团队每次先单站验证再批量（#62→#63、#47→#48、#64→#65、#70→#73），一轮发全部（#61 59 站 56 分钟、#49 74 站 76 分钟）；ON_FAIL 20 次「停止」；主 Jenkins 只有 Built-In 2 个执行器（CONCURRENCY=5 实际同时 2 个），admin-jenkins 5 个。
  - 指令：`@jenkins-bot all` = 站点清单里还没发这次版本的站（`deployed_map` 按父 job「已发完的站」+ DEPLOY + 构建描述版本判断）；`@jenkins-bot ar001 ar002 …` 不限站数，≤`MAX_PLAN_SITES`(10) 逐站计划 + 全部确认，超过出一条汇总计划（`bulk_plan`，确认按钮 `confirm_round`）。
  - 验证站闸门 `unverified()`：每个后端/Admin 服务要用的那次编译号在父 job 真发里至少一个站发完过；H5Web 服务清单时刻之后至少一个站发完过（团队验证站常是非中台 uat、批量是中台 v3-uat，不要求同分支）。没过：不给批量按钮、`start_round` 拦；单站放行但同时只许一个站在发（`_start_plan`）。
  - 一轮：`start_round` → `round_new` 建一轮 → 各站 `run_release` 走到 wait_parent 时 `round_submit` 交进来，人齐（或 `ROUND_GATHER` 120 秒）`parent_round` 一起跑；`_subrounds` 按 H5 分支 + 后端版本分轮（不发 H5 的并进后端版本相同的那轮）。DRY 用 `verify_dry_multi` 分全局问题（整轮不发）和个别站问题（剔掉、其余重 DRY，最多 3 次）。认领后持锁到父 job 结束；没认领到的分「队列停在 X、没轮到」和「没发它」。
  - 参数一律明确传 `PARENT_PARAMS`（环境变量 BOT_PARENT_CONCURRENCY / _ADMIN_CONCURRENCY / _H5_CONCURRENCY / _ON_FAIL 可改）。超时按站数：`PARENT_TIMEOUT + PARENT_PER_SITE(3 分钟)×站数`；主循环在等父 job 时一直留一个 RUN_TIMEOUT。
  - 汇总计划的批量是 quiet：各站不发计划/结论/单个报错，批量汇总列每个失败站原因 + 「重发失败的（N 个站）」（`retry_batch`，合成一轮重发）；汇总消息按父 job 描述「已发完的站」原地刷新。
  - 一轮几十站同时开始时 `jenkins_index(max_age=20)` 复用索引，别串行拉几十遍。
  - 测试：`local/t_round.py`（39 项）；真 Jenkins：只读出 `all` 汇总计划（76 站跳过已发 #14 的 4 站 → 72）、DRY_RUN #75（72 站 + 3 站 H5，只打印）解析正确并自动认出 AR109 已停用会跳过。
  - 核对：Fast job 自己不拉代码。机器人从构建日志 `Copied 1 artifact from "X-Build" build number N` 取**实际**拷的那次编译，比它 Git 实际拉到的分支；拷的和传的不一致 → ⚠ 发错包；日志里找不到 → ⚠ 版本没核对成（不当成功）。网页版按 BUILD_NO 参数找那次编译；BUILD_NO 不是数字（有人手点没填）→ 按部署前最后一次成功编译推断并注明。
  - Jenkins 上「全站发布-真实发布到各个站点」（`BOT_PARENT_JOB`）在跑或排队时，计划带 ⛔，确认被拦（计划保留）；查不到它的状态也拦。
  - 指令写 `old-xxx` 直接拒绝（不会悄悄发成 Fast）；`fast-xxx` / `xxx` 都认。`rebatejob ar107` 现在要写分支（RebateJob-Build 有 TAG 参数了）。
  - 测试：`local/t_parent.py`（假 Jenkins + 假父 job，32 项：正常一轮/两站串行同版本只编一次/DRY 对不上不真发/DRY 有 ⚠ 不真发/父 job 没发某服务/等别人/确认拦截只拦别人/重启 4 种/重发走父 job/拷错包）；`local/t_fast.py` 剩索引、拦截、指令解析。
- **没有分支参数的 job**（RebateJob 全部 78 个，分支写死在流水线里）：要求的分支 = 它上次实际拉的分支才发（POST `/build` 不传参），发完照样按 Git 实际分支核对；不一致就拒发并说明。
- **中台/非中台不靠猜**：来自站点清单的分组标题；没有就问。标题后面可以带说明（`中台站（34个）   feature/v3-uat …`）。
- **build_admin 同一版本只打一次**：最近成功构建已是该版本就跳过；否则机器人触发一次（参数 `TAG`），全局锁 + 在途记录防两站并发重复打包；有包后才发本站后台部署 job。
- **发布中重启**：`running` 每触发一个 job 就落盘；启动时 `resume_all` 接着跟踪。已触发但没记下构建号的按「确认之后开始的构建」找回；**还没触发的不补触发**（宁可漏报不重复发版）。
- 失败只附报错行（排除 warning、`0 Error(s)`、`[Pipeline]` 收尾行）；「重发失败的」只包含构建失败/触发失败/被取消/后台没发成，不含发错、超时、跳过。
- **失败马上给按钮**：跟踪中某个 job 失败、同站还有别的在跑 → 立刻在线程贴报错行 + 「重发 XX」按钮（action `retry_one`），点了把这个 job 塞回本站这一轮（`LIVE[site]`，状态 `retry_req`），由 run_release 重新触发、跟踪时限重算，结果并进同一份结论；重发前 job 已在构建/排队就标跳过不叠触发。失败的是最后一个就不出单个按钮，直接走结论的「重发失败的」。结论一出，本站没点过的单个按钮全部作废（防两个按钮各点一次发两遍）。后台 Admin 不走这条（有打包流程），留到结论。测试 `local/t_retry_one.py`。
- **发完检查后台**：每站发完调 `BOT_ADMIN_PROBE`（默认 `http://127.0.0.1:18765/check?site=ARnnn`）。后台前面的 Cloudflare 只放白名单 IP，机器人服务器不在里面，所以探测程序 `tools/admin_probe_agent.py` 跑在一台在白名单里的电脑上，由那台电脑 `ssh -N -R 127.0.0.1:18765:127.0.0.1:18765` 反向隧道连过来（因此 compose 里 jenkins-bot 用 `network_mode: host`）。站点→后台地址清单是那台电脑上的 `local/admin_urls.csv`（不进仓库）。判定：登录页 / IP 限制页 = 正常；5xx 或页面有「服务器错误/CodeDom/Runtime Error」= 崩了 → Admin 改判 ❌ 并进「重发失败的」；被 Cloudflare 拦 = 看不出。不正常隔 20 秒重试，最多 3 次。探测程序连不上时结论里明说「后台检查做不了」，不静默跳过。`BOT_ADMIN_PROBE` 设成空 = 关闭检查（结论里不出 🌐 行）（在 compose 的 environment 里加 `BOT_ADMIN_PROBE: ""`）。一个站可以有多个后台地址，清单里每个地址一行，逐个检查。**只有这次计划里包含 Admin 才检查**，只发其它服务（如 Web-Pages）不查。
- **发完检查前端（Web-Pages）**：（11-30）构建日志里没有 wrangler / pages.dev 的 job（如 `-nginx-高防` 走 SSH 传高防机）不是 CF Pages 部署 → 跳过，结论里不出 🌐 行；推了 CF 却取不到地址才报 ❓。只要计划里有 Web-Pages 且构建成功，就从本次构建日志里取 wrangler 打印的部署地址（`Take a peek over at https://<hash>.<项目>.pages.dev`，不需要 CF API），用 `pages_check.py` 把首页 → 入口 JS → 全部 chunk 走一遍：每个文件要 200 且真是 JS（Pages 缺文件会回首页 HTML，也是 200），产物里不许有未解析的模块路径（如 `import "@/assets/x.png"`——打开即失败、路由起不来、整页黑屏；状态码和 CF 部署状态都看不出）。**有问题一律判 ❌**（不放行「上一版就有」的问题，Jenkins 只留最近几次构建，连发两次坏版本时前一版也是坏的），文案区分「这次新引入 / 上一版就有」，并给出最后一个检查通过的版本作回滚目标（从之前的成功构建日志 + releases.jsonl 里 `pages_check` 记录找）。不进「重发」（同样代码重发还是坏的）。顺带比对 `<项目>.pages.dev` 的入口 JS，判断线上是否已切到这一版。部署地址开了 CF Access 的项目改查 `<项目>.pages.dev`。测试域名有 IP 白名单，机器人这台访问是 403，不用它。`BOT_PAGES_CHECK=0` 关闭。测试 `local/t_pages_check.py`（用真实构建，只读）。
- **一次 @ 多个站的批量汇总（11-30）**：一条消息出了 ≥2 个可确认计划 → 记一个批次（`state.json` 的 `batches`，留 2 天；`running` 记录带 `batch` 供重启续跟）。每站结束（run_release finally，先摘 RUNNING 再记）/ 点取消时记结果；成员都结束（或计划过期没确认，过期时由定时器补查）就在线程末尾发一行：全成功 `🎉 AR045 AR044 AR099 部署更新完成`，否则列出成功/失败/取消的站。同一份结果只发一次；点「重发失败的」后结果变了再发一条「重发后更新」。成功但前端/后台检查 ❓ 没查成的会单独提一句。全取消/全过期不发。没有确认按钮的站（计划有 ❓/⚠）不算成员。测试 `local/t_batch_done.py`。
- **每天第一个前端单独发（12-07）**：每天第一次发前端批量发会让 k8s 出口流量丢包、影响线上。以 UTC+4 每天 06:00 为一天的起点（写死，不跟容器 TZ），当天第一个 H5Web job **成功结束**之前，同一时间只允许一个站发前端：一次 @ 多个含前端的站不给「全部确认」（提示先单发第一个）；确认时如果有别的站正在发前端（机器人在发的 `PAGES_RUN`，或 Jenkins 上手点、正在构建的 H5Web job）就拦下，计划保留（15 分钟内可再点）。成功后记进 `state.json` 的 `pages_warm`（机器人发成功的当场记；手点成功的从各 H5Web job 的 lastBuild 发现后记），之后恢复批量。第一个失败不算，下一个仍要单发。只管含 H5Web 的计划，其它视图不受影响。`BOT_PAGES_WARM_HOUR=-1` 关闭。测试 `local/t_pages_warm.py`（读真实 Jenkins，只读）。
- **读 Jenkins 慢（12-25）**：CF 把一次全量 `/api/json` 绕到东京节点，1.6MB 卡了 89 秒。`app.jenkins_get` 现在要 gzip（1.6MB → 42KB），并按**总时长**断开、换新连接重试：`GET_TRIES` = 10 / 15 / 60 秒，最多 3 次，不超过调用方给的 timeout（urllib 自带的 timeout 只管单次收包，慢慢滴数据永远不超时）。HTTP 4xx/5xx 不重试；触发构建的 POST（`jpost`）**不重试**，免得重复发布。每次失败和超过 5 秒的指令都有 WARNING 日志。测试 `local/t_slow.py`（离线，含旧代码复现）。
- **Socket Mode 卡死自愈（12-14）**：slack_sdk 自带的 Socket 客户端偶尔会陷入「连上即 BrokenPipe、10 秒后重连」死循环，不抛异常、容器一直 Up，但 @ 全收不到（12-13 出过一次，持续约 40 小时）。`_SocketWatchdog` 挂在根 logger 上数 `on_error invoked` / `Reconnecting` 日志：`BOT_SOCKET_WATCH_WINDOW`（默认 300 秒）内达到 `BOT_SOCKET_WATCH_MAX`（默认 10）次 → 用 Web API 往频道发一条提醒（`BOT_ALERT_CHANNEL`，没配就发 state 里最近用过的频道；1 小时最多发一次，时间戳 `/state/socket_watchdog.last`）→ 进程退出码 3，compose `restart: always` 拉起，`resume_all` 续跟在发的站。正常例行重连几小时一次，到不了阈值。`BOT_SOCKET_WATCH_MAX=0` 关闭。测试 `local/t_socket_watchdog.py`（离线）。管不到的：连接静默断开却不报任何错。
- **Socket 客户端换 websocket-client（12-17）**：自带客户端 12-13、12-17 两次陷入 BrokenPipe 死循环，改用 `slack_bolt.adapter.socket_mode.websocket_client`（依赖 `websocket-client`，镜像里 slack_bolt/slack_sdk 锁版本）。看门狗照旧生效（日志同在 app.logger、关键词相同）。`BOT_SOCKET_IMPL=builtin` 切回自带客户端，不用重打镜像。
- **看板「单独发了别的分支」**：清单内的站被「按视图发 + 临时分支」发成别的分支 → ⚠（不是 ❌）。依据 releases.jsonl 里 result 事件的 `adhoc: true` + job + 构建号 + 分支三者对得上；11-13 之前的记录没有这个标记。清单外的站不进看板。
- Slack 文本坑：粘贴多行会被包成代码块（首末行带 ```）、`>` 变 `&gt;`，`strip_mention` 已处理；**粗体右边 `*` 后紧跟中文标点（，：（）不生效**，显示成星号，写文案留空格。

## 部署（安全做法）

**部署前必须确认没有站点在发布**，否则重启会打断跟踪（虽然能续跟，别赌）：

```sh
cd /data/Check-JenkinsRelease
python -c "import json;print(json.load(open('/data/release-bot/state/state.json')).get('running',{}).keys())"   # 必须是空
git pull
docker compose build jenkins-bot          # 先构建，不影响正在跑的容器
docker compose up -d jenkins-bot          # 切换只要几秒
docker logs --tail 5 jenkins-bot          # 看到 "Bolt app is running"
```

发版高峰一直有站点在发时：先 `build`，再用一个循环每 30 秒查一次 `running`，空了立刻 `up -d`。

只改了网页版（`app.py` 页面部分）时用 `docker compose up -d --build jenkins-check`，不碰机器人。**注意：机器人镜像里也有一份 `app.py`**，改了解析/核对逻辑要两个都重建。

## 测试

```sh
python tools/selftest.py      # 网页版/解析的离线回归（改 app.py 必跑）
python tools/checkjs.py       # 网页内联 JS 检查
```

机器人没有自动化测试，本地这样测（不连 Slack，可只读访问真实 Jenkins）：

```python
import os
os.environ.update(SLACK_BOT_TOKEN="xoxb-fake", BOT_OFFLINE="1", BOT_STATE="local/botstate/t.json")
# JENKINS_* 按需填；把 bot.jpost / bot.jget / bot.jenkins_index 换成假的就能离线跑完整发布流程
import bot
print(bot.handle("<@X> 服务\nV1-LotteryApi → 分支：master_V3.11_015", "C", "U"))
```

**别在测试里把 `jpost` 留成真的**——那会真的触发生产构建。

## 回滚

```sh
cd /data/Check-JenkinsRelease
# 先确认 running 为空（同上）
cp /data/release-bot/state/state.json /data/release-bot/state/state.json.bak-$(date +%m%d%H%M)
git log --oneline -8 -- bot.py            # 找要回到的提交
git checkout <提交号>                       # 进入 detached HEAD
docker compose up -d --build jenkins-bot
# 回到最新：git checkout main && git pull && docker compose up -d --build jenkins-bot
```

回滚救不了的：**已经触发的构建撤不回来**——发错的站只能用正确分支再发一次；`state.json` 结构如果被新版本改过，旧版本读不了时用备份恢复。
