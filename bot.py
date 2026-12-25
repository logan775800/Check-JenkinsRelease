# -*- coding: utf-8 -*-
"""
jenkins-bot：在 Slack 里按站点发布 Jenkins 服务。

用法（频道里 @jenkins-bot）：
    @jenkins-bot 服务            后面贴发布单的「服务 → 分支」那几行（也可以整份发布单）
    @jenkins-bot AR047           出 AR047 的发布计划，下面带 [确认发布] [取消]
    @jenkins-bot AR047 中台      站点分组不明时手动指定（指定一次会记住）
    @jenkins-bot 当前            看现在记着的服务清单
    @jenkins-bot 帮助

流程（Logan 定的）：先 @服务 → 再 @站点 → 核对计划 → 点确认 → 发完回 成功/失败/发错 → 接着 @下一个站。
只有 BOT_ALLOWED_USERS 里的人点「确认发布」才有效，别人点只会收到一条仅自己可见的提示。

后台 Admin：build_admin 同一版本只打一次（没打过机器人打一次），有包后才发本站后台部署 job。
后端 8 个服务 + 后台 Admin（12-24 起）：走 Jenkins「全站发布」父 job —— 保证 <服务>-Build 最近一次成功 = 发布单 TAG（不是就编），
父 job 先 DRY_RUN 打印、和计划比对，对上了才真发；从父 job 日志认领下游构建跟踪核对。Old-* 那套不发不核对。
别人在用父 job 时不让确认；H5Web 仍由机器人直接发。

解析发布单、站点/组件识别、分支简写比对全部复用 app.py，两边口径一致。
跑在 Socket Mode：机器人主动连 Slack，服务器不需要开端口、不需要公网回调地址。
"""
import base64
import html
import http.cookiejar
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import app
import pages_check
import release_link
from slack_bolt import App
# 12-17 他定：Socket 客户端换 websocket-client 版（slack_sdk 自带版 12-13/12-17 两次 BrokenPipe 死循环）。
# BOT_SOCKET_IMPL=builtin 切回旧版（不用重打镜像）。看门狗两种都适用：日志同记在 app.logger、关键词相同。
if os.environ.get("BOT_SOCKET_IMPL", "websocket_client") == "builtin":
    from slack_bolt.adapter.socket_mode import SocketModeHandler
else:
    from slack_bolt.adapter.socket_mode.websocket_client import SocketModeHandler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("jenkins-bot")

STATE_FILE = os.environ.get("BOT_STATE", "/state/state.json")
J_USER, J_TOKEN = app.JENKINS_USER, app.JENKINS_TOKEN
INDEX_TTL = 120
PARAM_NAMES = ("TAG", "BRANCH_NAME", "BRANCH")   # 同 app.read_build：各类 job 参数名不统一
# 能点「确认发布」的 Slack user id。默认空 = 谁都不能发（安全的默认值），在 /data/release-bot/.env 里配
ALLOWED = {u.strip() for u in os.environ.get("BOT_ALLOWED_USERS", "").split(",") if u.strip()}
# 只读频道（发布单所在的频道）：机器人进去只为了读发布单，那里有人 @ 它也不响应（12-25 他定），逗号分隔
READONLY_CHANNELS = {c.strip() for c in os.environ.get("BOT_READONLY_CHANNELS", "").split(",") if c.strip()}
# 前端开发（Slack @ym_web 的人）：他们说「ar013发一下feature/v3-uat」没写服务 = H5Web（12-25 他定：看是谁说的，不看哪个群）。
# 格式 `U123:Roland,U456:Alex`，按 id 认人（有同名的停用账号）；机器人没有读用户组的权限，组里换人要手动改
H5_USERS = dict((x.strip().split(":", 1) + [""])[:2] for x in os.environ.get("BOT_H5_USERS", "").split(",") if x.strip())
PLAN_TTL = 15 * 60          # 计划出了 15 分钟没确认就作废：Jenkins 状态可能已经变了
STALE_SERVICES = float(os.environ.get("BOT_STALE_HOURS", "12")) * 3600   # 服务清单多久没更新算「可能过期」
POLL_EVERY = 8
RUN_TIMEOUT = 40 * 60       # 单个站点发布最长等多久，超了报「超时」而不是一直挂着
# 发完检查后台能不能打开（11-06 AR088 后台发完崩了，Jenkins 照样报成功）。
# 后台前面的 Cloudflare 只放白名单 IP，机器人这台不在里面 → 经反向隧道借 Logan 固定 IP 电脑上的
# tools/admin_probe_agent.py 去访问。空字符串 = 关掉检测。
ADMIN_PROBE = os.environ.get("BOT_ADMIN_PROBE", "http://127.0.0.1:18765")
class _ProbeOff(Exception):
    """BOT_ADMIN_PROBE 为空 = 后台检查关闭，发完直接出结论。"""


PROBE_TRIES, PROBE_GAP = 3, 20  # 刚部署完 IIS 要预热，不正常就隔 20 秒再看，最多 3 次
# Web-Pages 发完检查前端产物（11-14 AR064 黑屏：CF success + 全 200，但首页 chunk 引用没打包进去）。"0" 关掉
PAGES_CHECK = os.environ.get("BOT_PAGES_CHECK", "1") != "0"

# 11-17 他说结论里 Pages 链接被 Slack 展开成整张站点大图预览 → 全局关掉链接/媒体预览。
# Bolt 每个请求会新建 WebClient（listener 里的 client、say 都是），所以补在类上而不是 bolt.client 实例上。
from slack_sdk import WebClient as _WC
_orig_post = _WC.chat_postMessage


def _post_no_unfurl(self, *a, **kw):
    kw.setdefault("unfurl_links", False)
    kw.setdefault("unfurl_media", False)
    return _orig_post(self, *a, **kw)


_WC.chat_postMessage = _post_no_unfurl

# BOT_OFFLINE=1：本地测试 handle() 时不去 Slack 校验 token
bolt = App(token=os.environ["SLACK_BOT_TOKEN"],
           token_verification_enabled=os.environ.get("BOT_OFFLINE") != "1")

# ---------------------------------------------------------------- 状态（服务清单、站点分组）
_state_lock = threading.Lock()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"channels": {}, "site_groups": {}}


def save_state(st):
    # 12-24：一轮父 job 几十个站时，别的线程正往各站 targets 里写字段，json 遍历会撞上「dictionary changed size」。
    # 先整体序列化成字符串（撞上就重试），成功了才写文件；一直撞就跳过这次（下次状态变化还会再存），绝不让发布跟踪因此中断
    for i in range(10):
        try:
            data = json.dumps(st, ensure_ascii=False, indent=1)
            break
        except RuntimeError:
            time.sleep(0.01 * (i + 1))
    else:
        log.warning("save_state: 状态一直在变，这次没存")
        return
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)      # 先写临时文件再改名：写到一半崩了不会留下半截 JSON


STATE = load_state()
PLANS = {}                  # plan_id -> 计划（只在内存：机器人重启后旧按钮自然失效）
RUNNING = set()             # 正在发布的站点，防止同一站点并发两次
LIVE = {}                   # 站点 -> 正在跟踪的 targets（「马上重发」把失败的 job 塞回这一轮，由 run_release 重新触发+跟踪）
PAGES_RUN = set()           # 正在发布、且这一轮含 H5Web（前端）job 的站点 —— 「今天第一个前端」闸门用
_plans_lock = threading.Lock()

# 12-07 小灰：每天第一次发前端不能批量，要先发一个，不然 k8s 出口流量丢包、影响线上业务。
# Logan 定：亚美时间（UTC+4，和迪拜同一时区、都没有夏令时）每天 06:00 起算新的一天，
# 当天第一个 H5Web job「成功结束」之前，同一时间只允许一个站在发前端；成功后恢复批量。
# 写死 UTC+4，不跟容器 TZ 走（BOT_TZ 改了也不影响这条规则）。BOT_PAGES_WARM_HOUR=-1 关掉。
WARM_TZ = timezone(timedelta(hours=4))
WARM_HOUR = int(os.environ.get("BOT_PAGES_WARM_HOUR", "6"))

# ---------------------------------------------------------------- Jenkins 访问
AR, ADMIN = "ar", "admin"


def _cred(which):
    if which == ADMIN:
        return app.ADMIN_URL, app.ADMIN_USER, app.ADMIN_TOKEN
    return app.JENKINS_URL, J_USER, J_TOKEN


def jget(which, path, timeout=60):
    base, u, t = _cred(which)
    return app.jenkins_get(path, u, t, timeout=timeout, base=base)


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# 报错行：dotnet 的 error CSxxxx/MSBxxxx、各种 Exception、npm ERR!、git fatal 等；warning 行一律不要
_ERR = re.compile(r"(\berror\b|Exception\b|\bFAILED\b|\bfatal:|npm ERR!|\bERROR\b|Traceback)", re.I)
_WARN = re.compile(r"\bwarning\b|\b0 Error\(s\)", re.I)     # 「0 Error(s)」是编译汇总，不是报错
# 中文报错（12-02 AR041 打包仓库：「批量预检失败」「ar041: H5 目录缺少有效的 h5-build.json」英文关键词全没命中）
_ERR_CN = re.compile(r"失败|错误|缺少|异常|未找到|找不到|不存在")
# 失败落点：命令以非 0 退出的那一行。真正原因通常就在它前面几行，不管是中文/英文/自定义格式
_FAIL_POINT = re.compile(r"Command failed with exit code|script returned exit code|exited with code [1-9]"
                         r"|returned non-zero exit status", re.I)   # 不含 dotnet 的 Build FAILED：它前面全是 warning，error 行①已抓到
_GENERIC_FAIL = re.compile(r"^ERROR: script returned exit code", re.I)   # Jenkins 收尾那句，最后兜底才用
_TS = re.compile(r"^\[\d{4}-\d\d-\d\dT[\d:.]+Z\]\s*")                    # timestamps 插件加的时间前缀


def _is_err(ln):
    body = _TS.sub("", ln)
    if body.startswith("+ "):                    # shell 回显的命令本身（如 echo "npm ci 失败…"）不是报错
        return False
    if _WARN.search(body):
        return False
    return bool(_ERR.search(body) or _ERR_CN.search(body))


def pick_errors(lines, max_err=8, ctx=5, tail=3, budget=3300):
    """
    从（已去 ANSI 的）日志行里挑失败原因，按日志原顺序返回：
      ① 报错行：英文关键词 + 中文关键词（shell 回显行除外）
      ② 失败落点前 ctx 行：12-02 AR041 真正报错是中文、正好在倒数第 4 行，①②任一都能兜住
      ③ 最后 tail 行
    总长控制在 budget 内（Slack 那边还会截 3500）：超了先丢最早的报错行，离失败点近的保留。
    """
    lines = [ln.rstrip() for ln in lines]
    lines = [ln for ln in lines if _TS.sub("", ln).strip() and not ln.lstrip().startswith("[Pipeline]")]
    if not lines:
        return []
    err_idx, seen = [], set()
    for i, ln in enumerate(lines):
        if _is_err(ln) and ln not in seen:
            seen.add(ln)
            err_idx.append(i)
    err_idx = err_idx[-max_err:]                 # 报错多时取最后几条（越靠后越接近真正失败点）

    ctx_idx = []
    fps = [i for i, ln in enumerate(lines) if _FAIL_POINT.search(_TS.sub("", ln))]
    specific = [i for i in fps if not _GENERIC_FAIL.search(_TS.sub("", lines[i]))]
    fp = specific[-1] if specific else (fps[-1] if fps else None)
    if fp is not None:                           # 往前取 ctx 行有内容的（warning 不算）
        j = fp - 1
        while j >= max(0, fp - 30) and len(ctx_idx) < ctx:     # 最多往前看 30 行，免得跑到不相干的地方
            if not _WARN.search(lines[j]) and not _FAIL_POINT.search(_TS.sub("", lines[j])):
                ctx_idx.append(j)
            j -= 1
        ctx_idx.append(fp)

    if not err_idx and not ctx_idx:              # 啥都没认出 → 退回看尾巴
        return [ln[:300] for ln in lines[-20:]]

    keep = sorted(set(err_idx) | set(ctx_idx))
    keep_set = set(keep)
    last = [i for i in range(max(0, len(lines) - tail), len(lines)) if i not in keep_set]

    def cut(i):
        return lines[i][:800] if i in keep_set else lines[i][:300]

    def total(ks):
        return sum(len(cut(i)) + 1 for i in ks) + sum(len(cut(i)) + 1 for i in last) + 2
    must = set(ctx_idx)
    while total(keep) > budget and any(i not in must for i in keep):
        keep.remove(next(i for i in keep if i not in must))   # 先丢最早的、非失败点附近的报错行

    out, prev = [], None
    for i in keep:
        if prev is not None and i != prev + 1:
            out.append("…")
        out.append(cut(i))
        prev = i
    if last:
        if last[0] != prev + 1:
            out.append("…")
        out += [cut(i) for i in last]
    return out


def console_errors(which, job, num, max_bytes=8 * 1024 * 1024, **kw):
    """
    失败原因：整份日志里挑报错行 + 失败落点前几行 + 最后几行（见 pick_errors）。
    10-17 AR035 WebExtendApi：最后 20 行里 19 行是编译警告，真正的报错只有一行
    「error MSB3030 …nlog.config not found」，还被截在 200 字符看不到是哪个文件 —— 只取尾巴不够。
    12-02 AR041 Pages：真正报错是中文「H5 目录缺少有效的 h5-build.json」，只显示了 ELIFECYCLE/exit code —— 补中文+落点前文。
    """
    base, u, t = _cred(which)
    req = urllib.request.Request(base + "/job/%s/%s/consoleText" % (q(job), num))
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{u}:{t}".encode()).decode())
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JenkinsReleaseBot/1.0")
    with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx()) as r:
        raw = r.read(max_bytes)
    return pick_errors([_ANSI.sub("", ln) for ln in raw.decode("utf-8", "replace").splitlines()], **kw)


def console_text(which, job, num, max_bytes=8 * 1024 * 1024):
    base, u, t = _cred(which)
    req = urllib.request.Request(base + "/job/%s/%s/consoleText" % (q(job), num))
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{u}:{t}".encode()).decode())
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JenkinsReleaseBot/1.0")
    with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx()) as r:
        return _ANSI.sub("", r.read(max_bytes).decode("utf-8", "replace"))


def console_tail(which, job, num, n=20, max_bytes=8 * 1024 * 1024):
    """失败构建日志的最后 n 行。整份 consoleText 拉下来取尾巴：失败不常见，换来的是不依赖 progressiveText 的边界行为。"""
    base, u, t = _cred(which)
    req = urllib.request.Request(base + "/job/%s/%s/consoleText" % (q(job), num))
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{u}:{t}".encode()).decode())
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JenkinsReleaseBot/1.0")
    with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx()) as r:
        raw = r.read(max_bytes)
    lines = [_ANSI.sub("", ln).rstrip() for ln in raw.decode("utf-8", "replace").splitlines()]
    # Pipeline 日志结尾是一长串「[Pipeline] }」「[Pipeline] // node」收尾行，不滤掉的话
    # 最后 20 行全是它们，真正的报错反而被挤出去
    lines = [ln[:200] for ln in lines if ln.strip() and not ln.lstrip().startswith("[Pipeline]")]
    return lines[-n:]


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def jpost(which, path):
    """POST 触发构建，返回 Location（队列项地址）。

    API Token 认证一般豁免 CSRF；万一这台开了强制 crumb（403 且带 X-Jenkins），
    就用同一个 cookie 会话取 crumb 再发一次 —— 新版 Jenkins 的 crumb 绑会话，不带 cookie 取了也白取。
    """
    base, u, t = _cred(which)
    auth = "Basic " + base64.b64encode(f"{u}:{t}".encode()).decode()
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) JenkinsReleaseBot/1.0"   # WAF 按 UA 拦
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),
                                         urllib.request.HTTPSHandler(context=_ssl_ctx()))

    def _do(extra):
        req = urllib.request.Request(base + path, data=b"", method="POST")
        req.add_header("Authorization", auth)
        req.add_header("User-Agent", ua)
        for k, v in extra.items():
            req.add_header(k, v)
        with opener.open(req, timeout=60) as r:
            return r.headers.get("Location", "")

    try:
        return _do({})
    except urllib.error.HTTPError as e:
        if e.code != 403 or not e.headers.get("X-Jenkins"):
            raise
    req = urllib.request.Request(base + "/crumbIssuer/api/json")
    req.add_header("Authorization", auth)
    req.add_header("User-Agent", ua)
    with opener.open(req, timeout=30) as r:
        c = json.loads(r.read().decode())
    return _do({c["crumbRequestField"]: c["crumb"]})


def q(s):
    return urllib.parse.quote(s, safe="")


_idx = {"ts": 0, "jobs": None, "bhist": {}}
_idx_lock = threading.Lock()
BUILD_HIST = 30             # 每个 <服务>-Build 拉最近几次编译（Jenkins 留 20 次、包只留 10 次）
_BUILD_TREE = ("builds[number,result,building,timestamp,duration,url,artifacts[fileName],"
               "actions[parameters[name,value],lastBuiltRevision[SHA1,branch[name]],causes[userName,shortDescription]]]"
               "{0,%d}" % BUILD_HIST)


def _read_bhist(builds):
    """Build job 的构建列表 -> read_build 结果（新→旧），多一个 arts（这次还留着几个包）。"""
    out = []
    for b in builds or []:
        x = app.read_build(b)
        x["arts"] = len(b.get("artifacts") or [])
        out.append(x)
    return sorted(out, key=lambda x: x["ts"], reverse=True)


def build_history(build_job, force=False):
    """<服务>-Build 的编译历史。force=True 现拉（确认/触发时用），否则用索引里那份（2 分钟内）。"""
    if not force:
        h = (_idx.get("bhist") or {}).get(build_job)
        if h is not None and time.time() - _idx["ts"] < INDEX_TTL:
            return h
    d = jget(AR, "/job/%s/api/json" % q(build_job) + app._q(_BUILD_TREE), timeout=60)
    h = _read_bhist(d.get("builds"))
    with _idx_lock:
        _idx.setdefault("bhist", {})[build_job] = h
    return h


def jenkins_index(force=False, max_age=None):
    """一次拉 AR 那套全部 job 的参数定义 + 最后一次构建的参数。返回 {job名: {...}}。
    12-24 起后端只收 Fast job（ARxxx-服务，参数 BUILD_NO），Old-* 排除（app.keep_job）；
    Fast job 的「上次发的版本」= 它上次用的那次 <服务>-Build 编译拉到的分支。"""
    with _idx_lock:
        if not force and _idx["jobs"] is not None and time.time() - _idx["ts"] < INDEX_TTL:
            return _idx["jobs"]
        if max_age is not None and _idx["jobs"] is not None and time.time() - _idx["ts"] < max_age:
            return _idx["jobs"]          # 批量一轮几十个站同时开始：几秒前刚拉过就复用，别串行拉几十遍
        tree = ("jobs[name,url,property[parameterDefinitions[name,defaultParameterValue[value]]],"
                "lastBuild[number,result,building,timestamp,actions[parameters[name,value],"
                "lastBuiltRevision[branch[name]]]]]")
        data = jget(AR, "/api/json" + app._q(tree), timeout=180)
        bhist = {}
        for bj in sorted(set(app.BUILD_JOB_OF.values())):
            try:
                d = jget(AR, "/job/%s/api/json" % q(bj) + app._q(_BUILD_TREE), timeout=60)
                bhist[bj] = _read_bhist(d.get("builds"))
            except Exception as e:
                log.warning("build history %s: %s", bj, e)
        jobs = {}
        for j in data.get("jobs") or []:
            name = j.get("name") or ""
            if not app.keep_job(j):          # Old-* 后端 job 不进计划（12-24 他定 Old 不发）
                continue
            site, comp = app.site_of(name), app.component_of(name)
            if not site or not comp:
                continue
            fast = app.is_fast_job(j)
            names = (app.FAST_PARAM,) if fast else PARAM_NAMES
            pname, default = "", ""
            for p in j.get("property") or []:
                for d in (p or {}).get("parameterDefinitions") or []:
                    if d.get("name") in names and not pname:
                        pname = d["name"]
                        default = ((d.get("defaultParameterValue") or {}).get("value")) or ""
            lb = j.get("lastBuild") or {}
            last, got = "", ""
            for a in lb.get("actions") or []:
                for p in (a or {}).get("parameters") or []:
                    if p.get("name") == pname:
                        last = p.get("value") or ""
                rev = (a or {}).get("lastBuiltRevision")
                if rev and not got:
                    got = app.normalize_ref(((rev.get("branch") or [{}])[0]).get("name") or "")
            ent = {"site": site, "comp": comp, "pname": pname, "got": got,
                   "default": default, "last": last or got, "num": lb.get("number"),
                   "result": lb.get("result"), "building": bool(lb.get("building")),
                   "ts": (lb.get("timestamp") or 0) / 1000.0}
            if fast:
                bj = app.BUILD_JOB_OF[comp]
                art, _ = app.build_ref(bhist.get(bj) or [], last, ent["ts"]) if lb else (None, "")
                ent.update(fast=bj, default="",          # 默认值 lastSuccessfulBuild 不是版本，别进简写字典
                           last=app.normalize_ref((art or {}).get("got") or (art or {}).get("want") or ""),
                           got=(art or {}).get("got") or "", last_bno=last)
            jobs[name] = ent
        _idx.update(ts=time.time(), jobs=jobs, bhist=bhist)
        return jobs


# ---------------------------------------------------------------- 每天第一个前端单独发（12-07）
def warm_cutoff(now=None):
    """「今天」从哪一刻算起：最近一个亚美时间 06:00（06:00 之前算前一天）。"""
    d = datetime.fromtimestamp(now if now is not None else time.time(), WARM_TZ)
    c = d.replace(hour=WARM_HOUR, minute=0, second=0, microsecond=0)
    if d < c:
        c -= timedelta(days=1)
    return c.timestamp()


def has_pages(targets):
    return any(t.get("which") == AR and t.get("view") in app.PAGES_VIEWS for t in targets or [])


def warm_mark(job, ts, src):
    """记下今天已经有前端成功发过（之后就能批量）。只记当天第一次，后面的不覆盖。"""
    with _state_lock:
        w = STATE.get("pages_warm") or {}
        if w.get("ts", 0) >= warm_cutoff():
            return
        STATE["pages_warm"] = {"ts": ts, "job": job, "src": src}
        save_state(STATE)
    log.info("pages warm: %s %s (%s)", job, fmt_ts(ts), src)


def pages_warm(jobs=None):
    """今天（06:00 起）有没有前端成功发过。返回 (True, 说明) / (False, Jenkins 上正在构建的前端 job 列表)。
    机器人自己发成功的会记在 state；有人在 Jenkins 上手点的，从各 H5Web job 最后一次构建里找
    （只看 lastBuild：它后面又在构建就看不到前一次，所以一旦查到就记进 state，不再依赖它）。"""
    if WARM_HOUR < 0:
        return True, "规则已关闭"
    cut = warm_cutoff()
    w = STATE.get("pages_warm") or {}
    if w.get("ts", 0) >= cut:
        return True, "%s %s" % (w.get("job", ""), fmt_ts(w["ts"]))
    if jobs is None:
        try:
            jobs = jenkins_index()
        except Exception as e:
            log.warning("pages_warm index: %s", e)
            jobs = {}                  # 查不到 Jenkins 就按「还没发过」处理（宁可多拦一次）
    pages = [(n, j) for n, j in jobs.items() if j["comp"] == "Pages" and j["ts"] >= cut]
    hit = sorted((j["ts"], n) for n, j in pages if not j["building"] and j["result"] == "SUCCESS")
    if hit:
        warm_mark(hit[0][1], hit[0][0], "jenkins")
        return True, "%s %s" % (hit[0][1], fmt_ts(hit[0][0]))
    return False, sorted(n for n, j in pages if j["building"])


def _warm_why(site, running, busy):
    """今天还没发成功过前端时：别的站（机器人在发的 running，或 Jenkins 上正在构建的前端 job busy）
    已经在发第一个了 → 返回拦下的原因；没人在发 → None（放行，它就是第一个）。不加锁，调用方自己管。"""
    mine = sorted(s for s in running if s != site)
    who = mine + [n for n in busy if app.site_of(n) not in mine and app.site_of(n) != site]
    if not who:
        return None
    return ("⛔ 今天（亚美时间 %02d:00 起）还没有前端发成功过，第一个前端必须单独发，不然 k8s 出口流量丢包影响线上。\n"
            "现在 %s 的前端正在发，等它 *成功* 后再确认 %s（计划 15 分钟内有效，过期了重新 @我）。"
            % (WARM_HOUR, "、".join(who), site))


def resolve_value(expect, comp, jobs):
    """
    发布单里的值 -> 真正要传给 Jenkins 的参数值。
    核对时 v3-uat 能对上 feature/v3-uat，但**触发构建必须传全名**，传简写 Jenkins 会去拉一个不存在的分支。
    拿该组件所有 job 的历史参数值和默认值做字典：
      - 有完全相同的 -> 原样
      - 只有一个「/ 尾段相同」的 -> 用它（v3-uat -> feature/v3-uat）
      - 多个 -> 拿不准，返回 None 让人确认
      - 一个都没有 -> 新 tag 之类，原样传，但标注出来
    返回 (值或None, 说明)
    """
    seen = set()
    for j in jobs.values():
        if j["comp"] == comp:
            for v in (j["last"], j["default"]):
                if v:
                    seen.add(app.normalize_ref(v))
    # Fast 那套：编译 job 填过的 TAG 也算（部署 job 自己的参数是构建号，不是分支）
    for x in (_idx.get("bhist") or {}).get(app.BUILD_JOB_OF.get(comp, ""), []):
        for v in (x.get("want"), x.get("got")):
            if v:
                seen.add(app.normalize_ref(v))
    e = app.normalize_ref(expect)
    if e in seen:
        return e, ""
    hits = sorted(v for v in seen if v.endswith("/" + e))
    if len(hits) == 1:
        return hits[0], "简写 %s 已展开" % e
    if len(hits) > 1:
        return None, "简写 %s 对应多个分支：%s，请写全名" % (e, " / ".join(hits))
    return e, "Jenkins 历史里没出现过，按原样传（新 tag？）"


_TAG = re.compile(r"_V\d+\.\d+_\d+$")


def branch_switch(last, val):
    """上次和本次不是同一个东西，且不是 tag 升版本（master_V3.11_012 -> 015）= 换了分支，要提醒。"""
    a, b = app.normalize_ref(last), app.normalize_ref(val)
    if not a or app.ref_matches(a, b):
        return False
    return not (_TAG.search(a) and _TAG.search(b))


# build_admin 一个版本只打一次包，后面的站点直接用。
# _admin_lock 保证「查状态 + 触发」是原子的：两个站前后脚确认，只有第一个会触发，第二个看到在途就等。
# _admin_inflight 记机器人自己触发、还没出结果的那次（刚进队列时 lastBuild 还看不到它，光查 Jenkins 会重复触发）。
_admin_lock = threading.Lock()
_admin_inflight = {}        # version -> {"queue": 队列路径, "num": 构建号}


def admin_status(expect):
    """
    build_admin 相对发布单版本的状态，返回 (状态, 说明, 构建号)：
      ready  最近一次成功构建就是这个版本 —— 不用再打包
      wait   正在打这个版本（他手点的或机器人触发的）—— 等它
      build  还没打过这个版本 —— 需要执行一次
      error  读不到
    """
    exp = app.normalize_ref(expect)
    try:
        d = jget(ADMIN, "/job/%s/api/json" % q(app.ADMIN_BUILD_JOB) + app._q(
            "lastBuild[number,building,actions[parameters[name,value]]],lastSuccessfulBuild[number,timestamp,"
            "actions[parameters[name,value],lastBuiltRevision[SHA1,branch[name]]]]"))
    except Exception as e:
        return "error", "读不到 %s：%s" % (app.ADMIN_BUILD_JOB, str(getattr(e, "reason", e))[:120]), None
    lb = d.get("lastBuild") or {}
    if lb.get("building") and app.ref_matches(app.read_build(lb)["want"], exp):
        return "wait", "%s #%s 正在打包 `%s`" % (app.ADMIN_BUILD_JOB, lb.get("number"), exp), lb.get("number")
    inf = _admin_inflight.get(exp)
    if inf:
        return "wait", "%s 已排队打包 `%s`" % (app.ADMIN_BUILD_JOB, exp), inf.get("num")
    ls = d.get("lastSuccessfulBuild")
    if ls:
        b = app.read_build(ls)
        ver = b["want"] or b["got"]
        if app.ref_matches(ver, exp):
            return "ready", "%s #%s（%s）已是 `%s`，不用再打包" % (
                app.ADMIN_BUILD_JOB, b["num"], b["time"][:11], ver), b["num"]
        return "build", "%s 最新成功 #%s 是 `%s`，要先打一次 `%s`" % (
            app.ADMIN_BUILD_JOB, b["num"], ver or "?", exp), None
    return "build", "%s 还没有成功过的构建，要先打一次 `%s`" % (app.ADMIN_BUILD_JOB, exp), None


def _wait_build(which, job, queue=None, num=None, deadline=None, on_progress=None):
    """等一次构建结束。queue 和 num 至少给一个。返回 read_build 结果；超时/取消返回 None 和原因。"""
    while time.time() < deadline:
        try:
            if num is None:
                qi = jget(which, queue.rstrip("/") + "/api/json" + app._q("cancelled,executable[number,url]"))
                if qi.get("cancelled"):
                    return None, "在队列里被取消"
                if qi.get("executable"):
                    num = qi["executable"]["number"]
                    if on_progress:
                        on_progress(num)
            if num is not None:
                b = jget(which, "/job/%s/%s/api/json" % (q(job), num) + app._q(
                    "number,result,building,timestamp,duration,url,actions[parameters[name,value],"
                    "lastBuiltRevision[SHA1,branch[name]]]"))
                if not b.get("building") and b.get("result"):
                    return app.read_build(b), ""
        except urllib.error.HTTPError as e:
            if not (e.code == 404 and num is None):
                log.warning("wait %s: %s", job, e)
        except Exception as e:
            log.warning("wait %s: %s", job, e)
        time.sleep(POLL_EVERY)
    return None, "超时"


def ensure_admin_build(expect, deadline, on_progress):
    """保证 build_admin 有一次成功的 expect 版本。需要时触发一次（同版本全局只触发一次）。返回 (ok, 说明)。"""
    exp = app.normalize_ref(expect)
    job = app.ADMIN_BUILD_JOB
    with _admin_lock:
        st, note, num = admin_status(exp)
        if st == "ready":
            return True, note
        if st == "error":
            return False, note
        queue = None
        if st == "build":
            loc = jpost(ADMIN, "/job/%s/buildWithParameters?TAG=%s" % (q(job), q(exp)))
            queue = urllib.parse.urlparse(loc).path if loc else ""
            if not queue:
                return False, "触发了 %s 但 Jenkins 没返回队列地址，请去页面确认" % job
            _admin_inflight[exp] = {"queue": queue, "num": None}
            log.info("triggered %s TAG=%s -> %s", job, exp, loc)
            rlog(event="trigger", site="", job=job, param="TAG", value=exp, queue=queue)
            note = "已触发 %s 打包 `%s`" % (job, exp)
        else:
            queue = (_admin_inflight.get(exp) or {}).get("queue")
    on_progress(note)
    try:
        def prog(n):
            if exp in _admin_inflight:
                _admin_inflight[exp]["num"] = n
            on_progress("%s #%s 正在打包 `%s`" % (job, n, exp))
        b, why = _wait_build(ADMIN, job, queue=queue, num=num, deadline=deadline, on_progress=prog)
    finally:
        with _admin_lock:
            _admin_inflight.pop(exp, None)
    if not b:
        return False, "%s 打包 `%s` %s" % (job, exp, why)
    if b["result"] != "SUCCESS":
        return False, "%s #%s 打包 `%s` 失败（%s）" % (job, b["num"], exp, b["result"])
    return True, "%s #%s 打包 `%s` 成功" % (job, b["num"], exp)


# ---------------------------------------------------------------- 新那套：<服务>-Build + 「全站发布」父 job（12-24）
# 他们的流程（12-24 他讲的）：先在 <服务>-Build 填 TAG 编译 → 到「全站发布」父 job 勾 站点:服务，先 DRY_RUN 打印核对 → 再真实发布。
# 父 job 开始时取各 <服务>-Build 的**最近一次成功**编译（不认 TAG），所以机器人要保证「最近一次成功」就是发布单的版本：
#   最近一次成功已是这个 TAG（且包还在、没在编别的）→ 直接用；否则编一次（同版本全局只编一次）。
# 浮动分支（master/uat/feature/xxx）同名不代表同代码：最近一次成功早于 since（服务清单记下的时刻）就重编。
_svc_lock = threading.Lock()
_svc_inflight = {}          # (编译job, 版本) -> {"queue": 队列路径, "num": 构建号}


def is_tag(v):
    return bool(_TAG.search(app.normalize_ref(v or "")))


def svc_build_status(bj, expect, since, force=False):
    """返回 (状态, 说明, 构建号)。状态：ready 最近一次成功就是它 / wait 正在编（这个版本或别的版本，编完再看）/
    build 要编一次 / error 读不到。"""
    exp = app.normalize_ref(expect)
    try:
        hist = build_history(bj, force=force)
    except Exception as e:
        return "error", "读不到 %s：%s" % (bj, str(getattr(e, "reason", e))[:120]), None
    for x in hist:
        if x["result"] == "BUILDING":
            if app.ref_matches(x["want"], exp):
                return "wait", "%s #%s 正在编译 `%s`" % (bj, x["num"], exp), x["num"]
            # 别的版本在编：编完它就成了「最近一次成功」，父 job 会拿它 → 等它编完再判断
            return "wait", "%s #%s 正在编译别的版本 `%s`，等它编完再看" % (bj, x["num"], x["want"] or "?"), x["num"]
    inf = _svc_inflight.get((bj, exp))
    if inf:
        return "wait", "%s 已排队编译 `%s`" % (bj, exp), inf.get("num")
    last = next((x for x in hist if x["result"] == "SUCCESS"), None)
    if not last:
        return "build", "%s 还没有成功的编译，要先编一次 `%s`" % (bj, exp), None
    ver = last["got"] or last["want"]
    if not app.ref_matches(ver, exp):
        return "build", "%s 最近成功 #%s 是 `%s`，要先编一次 `%s`（父 job 只取最近一次成功）" % (
            bj, last["num"], ver or "?", exp), None
    if not last.get("arts"):
        return "build", "%s #%s 是 `%s` 但包已被清，要重编一次" % (bj, last["num"], exp), None
    if not is_tag(exp) and last["ts"] < since:
        return "build", ("%s #%s（%s）是 `%s`，但浮动分支在那之后可能有新提交，要重编一次" % (
            bj, last["num"], fmt_ts(last["ts"]), ver)), None
    return "ready", "%s #%s（%s，%s）已是 `%s`，不用再编" % (bj, last["num"], fmt_ts(last["ts"]), last["sha"], ver), \
        last["num"]


def ensure_svc_build(bj, expect, since, deadline, on_progress):
    """保证 bj 的「最近一次成功」就是 expect 版本（同版本全局只触发一次；别的版本在编就先等它）。返回 (ok, 说明, 构建号)。"""
    exp = app.normalize_ref(expect)
    built = None                                  # 这一轮机器人自己触发的那次
    for _ in range(6):                            # 正常 1 到 2 轮；防止有人一直在编别的版本时死循环
        with _svc_lock:
            st, note, num = svc_build_status(bj, exp, since, force=True)
            if st == "ready":
                return True, note, num
            if st == "error":
                return False, note, None
            if st == "build" and built is not None:
                # 自己刚编成功、再看却不是它（被别人后编的版本顶掉了）：不再编第二次，交给人
                return False, "%s 刚编好 #%s，但最近一次成功又变了：%s" % (bj, built, note), None
            queue = None
            if st == "build":
                loc = jpost(AR, "/job/%s/buildWithParameters?TAG=%s" % (q(bj), q(exp)))
                queue = urllib.parse.urlparse(loc).path if loc else ""
                if not queue:
                    return False, "触发了 %s 但 Jenkins 没返回队列地址，请去页面确认" % bj, None
                _svc_inflight[(bj, exp)] = {"queue": queue, "num": None}
                log.info("triggered %s TAG=%s -> %s", bj, exp, loc)
                rlog(event="trigger", site="", job=bj, param="TAG", value=exp, queue=queue)
                note = "已触发 %s 编译 `%s`" % (bj, exp)
            elif num is None:
                queue = (_svc_inflight.get((bj, exp)) or {}).get("queue")
        on_progress(note)
        mine = st == "build"
        try:
            def prog(n):
                if (bj, exp) in _svc_inflight:
                    _svc_inflight[(bj, exp)]["num"] = n
                on_progress("%s #%s 正在编译 `%s`" % (bj, n, exp))
            b, why = _wait_build(AR, bj, queue=queue, num=num, deadline=deadline, on_progress=prog)
        finally:
            if mine:
                with _svc_lock:
                    _svc_inflight.pop((bj, exp), None)
        if not b:
            return False, "%s 编译 %s" % (bj, why), None
        if mine:
            if b["result"] != "SUCCESS":
                return False, "%s #%s 编译 `%s` 失败（%s）" % (bj, b["num"], exp, b["result"]), None
            if b["got"] and not app.ref_matches(b["got"], exp):
                return False, "%s #%s 编译成功但 Git 实际拉到 `%s`，不是 `%s`，不发" % (bj, b["num"], b["got"], exp), None
            built = b["num"]
        # 等完了（自己编的或别人在编的）→ 回到上面重新判断「最近一次成功」
    return False, "%s 一直有别的编译在跑，等不到 `%s` 成为最近一次成功，请人工看" % (bj, exp), None


_COPIED = re.compile(r'Copied \d+ artifacts? from "([^"]+)" build number (\d+)')


def fast_fill(t):
    """Fast job 构建结束后：从日志「Copied 1 artifact from "X-Build" build number N」取它**实际**拷的哪次编译，
    再去那次编译上取 Git 实际拉的分支和 SHA 填进 t["build"]（got/sha），结论和「发错」都按它判。
    读不到就留 art_err，判「版本没核对成」，绝不当成功。"""
    b = t.get("build") or {}
    try:
        m = _COPIED.search(console_text(t["which"], t["job"], t["num"]))
    except Exception as e:
        t["art_err"] = "读不到构建日志：%s" % str(getattr(e, "reason", e))[:100]
        return
    if not m:
        t["art_err"] = "日志里没找到拷包那行（Copied … from %s）" % t["fast"]
        return
    bj, n = m.group(1), int(m.group(2))
    try:
        x = jget(AR, "/job/%s/%s/api/json" % (q(bj), n) + app._q(
            "number,result,timestamp,actions[parameters[name,value],lastBuiltRevision[SHA1,branch[name]]]"))
        art = app.read_build(x)
    except Exception as e:
        t["art_err"] = "读不到 %s #%s：%s" % (bj, n, str(getattr(e, "reason", e))[:100])
        return
    b.update(got=art["got"], want=art["want"], sha=art["sha"], art=n, art_job=bj)
    t["build"] = b


PARENT_JOB = os.environ.get("BOT_PARENT_JOB", "全站发布-真实发布到各个站点")


_parent_lock = threading.Lock()   # 机器人一次只跑一轮父 job（DRY_RUN→真发→跑完）：两站之间不会互相改「最近一次成功」
_parent_mine = set()             # 机器人自己触发的父 job 构建号（别把自己当成「别人在跑」）
_parent_mine_q = set()           # 机器人自己触发、还在排队的队列号
PARENT_SVC_OF = {comp: suffix for suffix, comp in app.FAST_COMP.items()}   # 组件 -> 父 job DEPLOY 里的服务名
PARENT_TIMEOUT = 60 * 60          # 一轮父 job（含排队等别人）最长等多久
_VER_LINE = re.compile(r"^(\w+): #(\d+)(?:（TAG ([^）]*)）)?\s*$")


def parent_busy():
    """Jenkins 上「全站发布」父 job **被别人**占用（在跑或排队）→ 返回说明；空闲或只有机器人自己的 → None；
    查不到也返回说明（宁可多拦一次）。12-24 他定：父 job 在跑就拦。"""
    if not PARENT_JOB:
        return None
    try:
        d = jget(AR, "/job/%s/api/json" % q(PARENT_JOB) + app._q(
            "inQueue,lastBuild[number,building,timestamp,actions[causes[userName]]]"))
        lb = d.get("lastBuild") or {}
        foreign_q = False
        if d.get("inQueue"):
            qd = jget(AR, "/queue/api/json" + app._q("items[id,task[name]]"))
            foreign_q = any((it.get("task") or {}).get("name") == PARENT_JOB and it.get("id") not in _parent_mine_q
                            for it in qd.get("items") or [])
    except Exception as e:
        return "查不到「%s」现在有没有在跑（%s），先别发；确认它没在跑后再点" % (
            PARENT_JOB, str(getattr(e, "reason", e))[:100])
    if (lb.get("building") and lb.get("number") not in _parent_mine) or foreign_q:
        who = ""
        for a in lb.get("actions") or []:
            for c in (a or {}).get("causes") or []:
                who = who or c.get("userName") or ""
        if lb.get("building") and lb.get("number") not in _parent_mine:
            return "Jenkins 上「%s」#%s 正在跑（%s%s 开始），等它结束再点确认（计划 15 分钟内有效）" % (
                PARENT_JOB, lb.get("number"), ("%s " % who) if who else "", fmt_ts((lb.get("timestamp") or 0) / 1000.0))
        return "Jenkins 上「%s」有别人的构建在排队，等它跑完再点确认（计划 15 分钟内有效）" % PARENT_JOB
    return None


# 父 job 参数一律明确传（不靠它的默认值）。默认照他们手点批量的习惯（12-24 查 #45 到 #73）：并发 5（主 Jenkins 只有 2 个执行器，
# 实际同时 2 个，其余排队）、admin-jenkins 5 个执行器、H5 5；ON_FAIL=停止（21 次真发 20 次用「停止」，12-24 他定）
PARENT_PARAMS = {"CONCURRENCY": os.environ.get("BOT_PARENT_CONCURRENCY", "5"),
                 "ADMIN_CONCURRENCY": os.environ.get("BOT_PARENT_ADMIN_CONCURRENCY", "5"),
                 "H5_CONCURRENCY": os.environ.get("BOT_PARENT_H5_CONCURRENCY", "5"),
                 "ON_FAIL": os.environ.get("BOT_PARENT_ON_FAIL", "停止")}
PARENT_PER_SITE = 3 * 60          # 一轮父 job 每个站多给的等待时间（12-24 查：74 站一轮 65 到 76 分钟，约 1 分钟一站）


def parent_trigger(deploy, dry, h5=""):
    """触发父 job。返回队列路径。DRY_RUN 只有明确传 false 才真发（父 job 脚本：params.DRY_RUN != false）。"""
    qs = dict(DEPLOY=deploy, DRY_RUN="true" if dry else "false", H5_BRANCH=h5 or "", **PARENT_PARAMS)
    loc = jpost(AR, "/job/%s/buildWithParameters?%s" % (q(PARENT_JOB), urllib.parse.urlencode(qs)))
    queue = urllib.parse.urlparse(loc).path if loc else ""
    m = re.search(r"/queue/item/(\d+)", queue)
    if m:
        _parent_mine_q.add(int(m.group(1)))
    log.info("triggered %s DEPLOY=%s DRY_RUN=%s H5_BRANCH=%s -> %s", PARENT_JOB, deploy[:200], dry, h5, loc)
    return queue


def parent_build(num):
    """父 job 某次构建：结果、描述、日志（去掉 [Pipeline] 行）。"""
    b = jget(AR, "/job/%s/%s/api/json" % (q(PARENT_JOB), num) + app._q(
        "number,result,building,timestamp,url,description"))
    return b


def _parent_url(num):
    return "%s/job/%s/%s/" % ((app.JENKINS_URL or "").rstrip("/"), q(PARENT_JOB), num)


def parent_console(num):
    return [ln for ln in console_text(AR, PARENT_JOB, num).splitlines()
            if ln.strip() and not ln.startswith("[Pipeline]")]


_H5_LINE = re.compile(r"^H5Web: (\S+)\s*$")


def dry_versions(desc):
    """父 job 构建描述里的版本：{服务: (TAG, 构建号)}，H5Web 是 (分支, "")。"""
    got = {}
    for ln in (desc or "").splitlines():
        m = _VER_LINE.match(ln.strip())
        if m:
            got[m.group(1)] = (m.group(3) or "", m.group(2))
            continue
        m = _H5_LINE.match(ln.strip())
        if m:
            got["H5Web"] = (m.group(1), "")
    return got


def verify_dry_multi(desc, lines, sites, want):
    """DRY_RUN 打印和期望比对。want = {父 job 服务名: (版本, 构建号)}（H5Web 构建号为 None）。
    返回 (全局问题, {站: [本站问题]})：全局问题（版本/构建号不对、认不出的勾选、不提站名的 ⚠）整轮不发；
    只涉及个别站的（站点列表里没有、⚠/跳过 行里提到它）剔掉这些站再 DRY 一次。"""
    got, glob, per = dry_versions(desc), [], {}
    for svc, (ver, no) in want.items():
        g = got.get(svc)
        if not g:
            glob.append("打印里没有 %s" % svc)
            continue
        if svc == "H5Web":
            if not app.ref_matches(g[0], ver):
                glob.append("H5Web 父 job 用的是 `%s`，发布单要求 `%s`" % (g[0], ver))
            continue
        if no and str(g[1]) != str(no):
            glob.append("%s 父 job 要用 #%s，机器人核对的是 #%s" % (svc, g[1], no))
        if ver and g[0] and not app.ref_matches(g[0], ver):
            glob.append("%s 父 job 用的是 `%s`，发布单要求 `%s`" % (svc, g[0], ver))
    listed = set()
    for m in re.finditer(r"站点列表: ([^\n]*)", desc or ""):
        listed |= {x.strip() for x in m.group(1).split(",")}
    for s in sites:
        if s not in listed:
            per.setdefault(s, []).append("打印的站点列表里没有 %s" % s)
    for ln in lines:
        t = _TS.sub("", ln).strip()
        if not (t.startswith("⚠") or "认不出的勾选" in t or "跳过" in t):
            continue
        hit = [s for s in sites if re.search(r"\b%s\b" % s, t)]
        for s in hit:
            per.setdefault(s, []).append(t[:200])
        if not hit and (t.startswith("⚠") or "认不出的勾选" in t):
            glob.append(t[:200])
    return glob, per


def verify_dry(desc, lines, site, want):
    """单站版：全局问题 + 本站问题合在一起。"""
    glob, per = verify_dry_multi(desc, lines, [site], want)
    return glob + per.get(site, [])


def dry_printout(desc, lines):
    """贴到线程里的 DRY_RUN 打印：描述 + 计划那几行（和他们手点时看的一样）。"""
    keep, on = [], False
    for ln in lines:
        t = _TS.sub("", ln).rstrip()
        if t.startswith("==") or on:
            on = True
            if t.startswith("这次是 DRY_RUN") or t.startswith("Finished"):
                break
            keep.append(t)
    return "\n".join([(desc or "").strip()] + keep)[:2800]


_STARTED = re.compile(r"^Starting building: (\S+) #(\d+)")          # Pipeline build 步骤：下游 Fast job
_ADMIN_STARTED = re.compile(r"admin-jenkins：(\S+) #(\d+)")         # 父 job 远程触发 admin-jenkins 时打的行


def parent_claims(lines):
    """父 job 日志里它实际触发了哪些下游构建：{(which, job): 构建号}。"""
    got = {}
    for ln in lines:
        t = _TS.sub("", ln).strip()
        m = _STARTED.match(t)
        if m:
            got[(AR, m.group(1))] = int(m.group(2))
            continue
        m = _ADMIN_STARTED.search(t)
        if m:
            got[(ADMIN, m.group(1))] = int(m.group(2))
    return got


def parent_find_after(deploy, since, dry):
    """since 之后、参数是 DEPLOY=deploy 且 DRY_RUN=dry 的父 job 构建号（重启后找回「已触发没记下」的那次）。"""
    d = jget(AR, "/job/%s/api/json" % q(PARENT_JOB) + app._q(
        "builds[number,timestamp,actions[parameters[name,value]]]{0,10}"))
    for b in d.get("builds") or []:
        if (b.get("timestamp") or 0) / 1000.0 < since - 5:
            continue
        ps = {}
        for a in b.get("actions") or []:
            for x in (a or {}).get("parameters") or []:
                ps[x.get("name")] = x.get("value")
        if ps.get("DEPLOY") == deploy and (ps.get("DRY_RUN") is not False) == dry:
            return b["number"]
    return None


def parent_wait_num(queue, deadline):
    """等父 job 的队列项拿到构建号。返回 (构建号, 原因)。"""
    while time.time() < deadline:
        try:
            qi = jget(AR, queue.rstrip("/") + "/api/json" + app._q("cancelled,executable[number]"))
            if qi.get("cancelled"):
                return None, "在队列里被取消"
            if qi.get("executable"):
                return qi["executable"]["number"], ""
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log.warning("parent queue: %s", e)
        except Exception as e:
            log.warning("parent queue: %s", e)
        time.sleep(POLL_EVERY)
    return None, "排队超时"


_STOP_AT = re.compile(r"队列停在 (AR\d+)")


def _act(members):
    return [t for m in members for t in m["pts"] if t["state"] == "wait_parent"]


def _round_key(m):
    """同一轮父 job 只能有一个 H5_BRANCH、每个服务一个包：H5 分支 + 后端/Admin 版本都一样的站才能放一轮。"""
    ts = _act([m])
    h5 = next((t["value"] for t in ts if t.get("psvc") == "H5Web"), "")
    be = tuple(sorted({(t["psvc"], t["admin_ver"] if t["which"] == ADMIN else t["value"])
                       for t in ts if t.get("psvc") != "H5Web"}))
    return h5, be


def _subrounds(members):
    """按 H5 分支（中台/非中台）+ 版本分成几轮；不发 H5 的站并进后端版本相同的那一轮。"""
    groups = {}
    for m in members:
        if _act([m]):
            groups.setdefault(_round_key(m), []).append(m)
    for k in [k for k in groups if not k[0]]:
        other = next((k2 for k2 in groups if k2[0] and k2[1] == k[1]), None)
        if other:
            groups[other] += groups.pop(k)
    return list(groups.items())


def _set(ts, **kw):
    for t in ts:
        if t["state"] == "wait_parent":
            t.update(**kw)


def _fail(ts, why):
    _set(ts, state="admin_err", why=why)


def _render(members):
    for m in members:
        try:
            m["render"]()
        except Exception:
            log.exception("render %s", m["site"])


def _claim(members, pnum, dl, progress=None):
    """父 job 日志里「Starting building: X #N」/「admin-jenkins：X #N」→ 交给各站主循环；父 job 结束时还没认领到的判没发，
    并分清是「队列停了没轮到」还是别的原因。认领完也等父 job 整轮结束才返回（调用方持锁）。"""
    _parent_mine.add(pnum)
    for m in members:
        _set(_act([m]), parent_num=pnum, why="父 job #%s 真实发布中，等它发到这个服务" % pnum)
    _render(members)
    last_prog = 0
    while True:
        pb = parent_build(pnum)
        over = not pb.get("building") and pb.get("result")
        lines = parent_console(pnum)
        got = parent_claims(lines)
        for t in _act(members):
            n = got.get((t["which"], t["job"]))
            if n:
                try:
                    url = jget(t["which"], "/job/%s/%s/api/json" % (q(t["job"]), n) + app._q("url")).get("url", "")
                except Exception:
                    url = ""
                t.update(state="running", num=n, url=url, why="")
        if progress and (over or time.time() - last_prog > 20):
            last_prog = time.time()
            try:
                progress(pnum, pb)
            except Exception:
                log.exception("round progress")
        if over:
            stops = sorted({m.group(1) for ln in lines for m in [_STOP_AT.search(ln)] if m})
            link = "<%s|#%s>" % (pb.get("url", "") or _parent_url(pnum), pnum)
            for m in members:
                ts = _act([m])
                if not ts:
                    continue
                if stops and m["site"] not in stops:
                    _fail(ts, "父 job %s 的队列在 %s 失败后停了（ON_FAIL=停止），没轮到这个站" % (link, "、".join(stops)))
                else:
                    _fail(ts, "父 job %s 结束（%s）但没发它，去父 job 日志看原因" % (link, pb.get("result")))
            return
        if time.time() > dl:
            _fail(_act(members), "父 job #%s 一直没发到它（超时），去父 job 日志看" % pnum)
            return
        time.sleep(POLL_EVERY if _act(members) else POLL_EVERY * 2)


def _one_round(ms, h5, post, user, started, progress):
    """一轮父 job：编译 → 等父 job 空 → DRY_RUN 比对（个别站有问题剔掉再 DRY，最多 3 次）→ 真发 → 认领。"""
    sites = [m["site"] for m in ms]
    dl = time.time() + PARENT_TIMEOUT + PARENT_PER_SITE * len(sites)
    tag = sites[0] if len(sites) == 1 else "%d 个站" % len(sites)
    # ① 编译：每个 (Build job, 版本) 只做一次，所有站共用
    groups = {}
    for t in _act(ms):
        if t.get("psvc") == "H5Web":
            continue
        key = (ADMIN, t["admin_ver"]) if t["which"] == ADMIN else (t["fast"], t["value"])
        groups.setdefault(key, []).append(t)
    want = {}
    for (bj, ver), g in groups.items():
        prog = lambda m_, g=g: _set(g, why=m_)
        if bj == ADMIN:
            ok, note = ensure_admin_build(ver, dl, prog)
            num = None
            if ok:
                st, note2, num = admin_status(ver)
                if st != "ready":
                    ok, note = False, "打完包再看 build_admin 又变了：%s" % note2
        else:
            ok, note, num = ensure_svc_build(bj, ver, g[0].get("since") or started, dl, prog)
        if not ok:
            _fail(g, note)
            continue
        for t in g:
            t.update(bno=num, build_note=note)
            if bj == ADMIN:
                t["admin_note"] = note
        want[g[0]["psvc"]] = (ver, num)
    if h5:
        want["H5Web"] = (h5, None)
    live = lambda: [m for m in ms if _act([m])]
    deploy_of = lambda mm: ",".join(sorted({"%s:%s" % (m["site"], t["psvc"]) for m in mm for t in _act([m])}))
    # ② 父 job 被别人占着（在跑/排队）就等，不插队
    while True:
        busy = parent_busy()
        if not busy:
            break
        if time.time() > dl:
            _fail(_act(ms), "等「%s」空出来超时：%s" % (PARENT_JOB, busy))
            return
        _set(_act(ms), why="等父 job：" + busy)
        time.sleep(POLL_EVERY * 2)
    # ③ DRY_RUN
    ok = False
    for attempt in range(3):
        mm = live()
        if not mm:
            return
        deploy = deploy_of(mm)
        _set(_act(mm), why="父 job DRY_RUN 打印中（%s%s）" % (
            "DEPLOY=%s" % deploy if len(mm) == 1 else "%d 个站" % len(mm), "，H5_BRANCH=%s" % h5 if h5 else ""))
        dq = parent_trigger(deploy, True, h5)
        dnum, why = parent_wait_num(dq, dl) if dq else (None, "Jenkins 没返回队列地址")
        if not dnum:
            _fail(_act(mm), "父 job DRY_RUN 没跑起来：%s" % why)
            return
        _parent_mine.add(dnum)
        while True:
            db = parent_build(dnum)
            if not db.get("building") and db.get("result"):
                break
            if time.time() > dl:
                _fail(_act(mm), "父 job DRY_RUN #%s 超时没结束" % dnum)
                return
            time.sleep(POLL_EVERY)
        dlines = parent_console(dnum)
        glob, per = verify_dry_multi(db.get("description"), dlines, [m["site"] for m in mm], want)
        if db.get("result") != "SUCCESS":
            glob.insert(0, "DRY_RUN #%s 结果是 %s" % (dnum, db.get("result")))
        msg = ("：和发布单对上了，接着真实发布" if not glob and not per else
               "：*没对上，不真发*\n• " + "\n• ".join(glob) if glob else
               "：%d 个站有问题，先剔出这一轮（其余站重新 DRY_RUN 再发）\n• " % len(per) +
               "\n• ".join("%s：%s" % (k, "；".join(v)) for k, v in sorted(per.items())))
        post("%s 父 job DRY_RUN <%s|#%s>%s\n```%s```" % (tag, db.get("url", ""), dnum, msg,
                                                          dry_printout(db.get("description"), dlines)))
        rlog(event="parent_dry", site=",".join(m["site"] for m in mm), num=dnum, deploy=deploy, h5=h5 or None,
             ok=not glob and not per, problems=(glob + ["%s：%s" % (k, "；".join(v)) for k, v in per.items()]) or None)
        if glob:
            _fail(_act(mm), ("父 job DRY_RUN #%s 核对没过：%s" % (dnum, "；".join(glob)))[:300])
            return
        if not per:
            ok = True
            break
        for m in mm:
            if m["site"] in per:
                _fail(_act([m]), ("父 job DRY_RUN #%s 里这个站有问题，已剔出这一轮：%s" % (
                    dnum, "；".join(per[m["site"]])))[:300])
    if not ok:
        _fail(_act(ms), "父 job DRY_RUN 连续 3 次都有站有问题，这一轮不发")
        return
    mm = live()
    deploy = deploy_of(mm)
    # ④ 真发前再看一眼：DRY_RUN 之后有人又编了，父 job 拿到的就不是刚核对的那次
    for (bj, ver), g in groups.items():
        if not any(t["state"] == "wait_parent" for t in g):
            continue
        st, note, num = (admin_status(ver) if bj == ADMIN
                         else svc_build_status(bj, ver, g[0].get("since") or started, force=True))
        if st != "ready" or str(num) != str(g[0].get("bno")):
            _fail(_act(mm), "DRY_RUN 之后变了，没真发：%s" % note)
            return
    # ⑤ 真发。触发前先落盘「要真发了」，触发后马上落盘队列号：任何时刻重启都不会再发第二遍
    _set(_act(mm), parent_deploy=deploy, parent_pre=True, parent_h5=h5)
    _render(mm)
    rq = parent_trigger(deploy, False, h5)
    _set(_act(mm), parent_q=rq or "?", why="父 job 真实发布排队中")
    _render(mm)
    rlog(event="trigger", site=",".join(m["site"] for m in mm), job=PARENT_JOB, param="DEPLOY", value=deploy,
         user=user, queue=rq, dry=False, h5=h5 or None)
    if not rq:
        _fail(_act(mm), "触发了父 job 真实发布但 Jenkins 没返回队列地址，请去页面确认，别直接重发")
        return
    pnum, why = parent_wait_num(rq, dl)
    if not pnum:
        _fail(_act(mm), "父 job 真实发布没跑起来：%s" % why)
        return
    # ⑥ 认领
    _claim(mm, pnum, max(dl, time.time() + RUN_TIMEOUT + PARENT_PER_SITE * len(mm)), progress)


def parent_round(members, post, user, started, claim_only=False, progress=None):
    """后端 Fast / Admin / H5Web 走 Jenkins「全站发布」父 job（和他们手点一样）。members = [{site, pts, render}]，
    一个站也行、几十个站也行：按 H5 分支 + 版本分成几轮，一轮一次 DRY_RUN、一次真发。
    claim_only = 重启后已真发过：只认领，绝不再触发。全程持锁：同一时刻机器人只跑一轮父 job。"""
    if _parent_lock.locked():
        _set(_act(members), why="排队：机器人正在跑别的父 job，跑完轮到这里")
    try:
        with _parent_lock:
            if claim_only:
                for m in members:
                    ts = _act([m])
                    if not ts:
                        continue
                    pnum = ts[0].get("parent_num")
                    if not pnum:
                        # 重启前已经真发了但没记下构建号：按队列号找，找不到按「确认之后、同一 DEPLOY 的那次」找
                        q0 = ts[0].get("parent_q")
                        if q0 and q0 != "?":
                            pnum, _ = parent_wait_num(q0, time.time() + POLL_EVERY * 3)
                        pnum = pnum or parent_find_after(ts[0].get("parent_deploy") or "", started, dry=False)
                    if not pnum:
                        _fail(ts, "机器人重启时正在触发父 job 真实发布，找不到是哪一次（可能还在排队或没发出去）；"
                                  "没有补发，请去 Jenkins 看「%s」" % PARENT_JOB)
                        continue
                    _claim([m], pnum, time.time() + RUN_TIMEOUT + PARENT_PER_SITE * 80, progress)
                return
            subs = _subrounds(members)
            for i, ((h5, _), ms) in enumerate(subs):
                if len(subs) > 1:
                    post("父 job 分 %d 轮发（H5_BRANCH 一轮只能一个、每个服务一轮只能一个包）：第 %d 轮 %d 个站%s" % (
                        len(subs), i + 1, len(ms), "，H5 `%s`" % h5 if h5 else ""))
                _one_round(ms, h5, post, user, started, progress)
    except Exception as e:
        log.exception("parent round")
        _fail(_act(members), "父 job 流程出错：%s: %s" % (type(e).__name__, str(getattr(e, "reason", e))[:150]))


# ---- 多站合成一轮：各站 run_release 走到「等父 job」时把自己交给这一轮，人齐了（或等满 ROUND_GATHER 秒）一起发
ROUNDS = {}
_rounds_lock = threading.Lock()
ROUND_GATHER = 120


def round_new(sites, post, user, progress=None):
    rid = uuid.uuid4().hex[:10]
    with _rounds_lock:
        ROUNDS[rid] = {"expect": set(sites), "members": [], "post": post, "user": user, "at": time.time(),
                       "started": False, "progress": progress}
    tm = threading.Timer(ROUND_GATHER, _round_go, args=(rid,))
    tm.daemon = True
    tm.start()
    return rid


def round_submit(rid, m):
    """返回 False = 这一轮已经开始（或不存在），调用方自己单独走。"""
    with _rounds_lock:
        r = ROUNDS.get(rid)
        if not r or r["started"]:
            return False
        r["expect"].discard(m["site"])
        if _act([m]):
            r["members"].append(m)
            _set(_act([m]), why="等同一轮的其它站准备好，一起发父 job（还差 %d 个站）" % len(r["expect"]))
        go = not r["expect"]
    if go:
        _round_go(rid)
    return True


def _round_go(rid):
    with _rounds_lock:
        r = ROUNDS.get(rid)
        if not r or r["started"]:
            return
        r["started"] = True
        ms = list(r["members"])
    if ms:
        threading.Thread(target=parent_round, args=(ms, r["post"], r["user"], r["at"]),
                         kwargs={"progress": r["progress"]}, daemon=True).start()


# ---- 验证站（12-24 他定要拦）：这次的版本还没在任何一个站发成功过，就不许批量 —— 先单发一个站验证
_phist = {"ts": 0.0, "v": None}


def parent_history(force=False):
    """父 job 最近 60 次真实发布：每次的版本、DEPLOY 勾选、已发完的站。30 秒缓存。"""
    if not force and _phist["v"] is not None and time.time() - _phist["ts"] < 30:
        return _phist["v"]
    d = jget(AR, "/job/%s/api/json" % q(PARENT_JOB) + app._q(
        "builds[number,timestamp,description,actions[parameters[name,value]]]{0,60}"))
    out = []
    for b in d.get("builds") or []:
        ps = {}
        for a in b.get("actions") or []:
            for x in (a or {}).get("parameters") or []:
                ps[x.get("name")] = x.get("value")
        if ps.get("DRY_RUN") is not False:
            continue
        desc = b.get("description") or ""
        fm = re.search(r"已发完的站（\d+/\d+）: ([^\n]*)", desc)
        fin = [] if not fm or fm.group(1).strip() == "无" else [x.strip() for x in fm.group(1).split(",") if x.strip()]
        picks = {}
        for x in (ps.get("DEPLOY") or "").split(","):
            if ":" in x:
                k, v = x.strip().split(":", 1)
                picks.setdefault(k, set()).add(v)
        out.append({"num": b.get("number"), "ts": (b.get("timestamp") or 0) / 1000.0, "vers": dry_versions(desc),
                    "fin": fin, "picks": picks})
    _phist.update(ts=time.time(), v=out)
    return out


def deployed_map(since_h5):
    """{站: {(服务, 构建号或 H5 分支)}}：父 job 真发里这个站已发完的服务。H5 只算 since_h5（服务清单时刻）之后的。"""
    got = {}
    for b in parent_history():
        for s in b["fin"]:
            svcs = b["picks"].get(s, set()) | b["picks"].get("*", set())
            if "*" in svcs:
                svcs = set(b["vers"])
            for v in svcs:
                if v not in b["vers"]:
                    continue
                if v == "H5Web":
                    if b["ts"] >= since_h5:
                        got.setdefault(s, set()).add(("H5Web", b["vers"][v][0]))
                else:
                    got.setdefault(s, set()).add((v, str(b["vers"][v][1])))
    return got


def plan_needs(p, memo=None):
    """这份计划要发的 (服务, 构建号) —— 现查：构建号 None = 还没有能用的包（要编/在编），肯定没验证过。"""
    memo = {} if memo is None else memo
    out = set()
    for t in p["targets"]:
        if not t.get("via_parent"):
            continue
        if t["psvc"] == "H5Web":
            out.add(("H5Web", None))
            continue
        key = (ADMIN, t["admin_ver"]) if t["which"] == ADMIN else (t["fast"], t["value"])
        if key not in memo:
            memo[key] = admin_status(t["admin_ver"]) if t["which"] == ADMIN else \
                svc_build_status(t["fast"], t["value"], t.get("since") or 0)
        st, _, num = memo[key]
        out.add((t["psvc"], str(num) if st == "ready" and num else None))
    return out


def unverified(plans, since_h5):
    """几份计划合起来，还有哪些版本没在任何站发成功过。返回 (说明列表, 已验证的站举例)。"""
    memo, needs = {}, set()
    for p in plans:
        needs |= plan_needs(p, memo)
    dep = deployed_map(since_h5)
    done = set().union(*dep.values()) if dep else set()
    h5_ok = any(k == "H5Web" for k, _ in done)
    miss, where = [], []
    for svc, no in sorted(needs, key=lambda x: (x[0], x[1] or "")):
        if svc == "H5Web":
            if not h5_ok:
                miss.append("H5Web 服务清单之后还没有站发成功过")
            continue
        if no is None:
            miss.append("%s 要先编新包（编完还没在任何站发过）" % svc)
        elif (svc, no) not in done:
            miss.append("%s #%s 还没在任何站发成功过" % (svc, no))
        else:
            where += [s for s, v in dep.items() if (svc, no) in v][:1]
    return miss, sorted(set(where))


def admin_site_jobs(site):
    names, _ = app.admin_deploy_jobs()
    return sorted(n for n in names if app.site_of(n) == site and n != app.ADMIN_BUILD_JOB)


# ---------------------------------------------------------------- 文本工具
HELP = """*jenkins-bot 操作用法*  （频道里 @jenkins-bot 加指令；私聊机器人不用 @）

*一、整轮发版*  （多个站、每个站发全部服务）
*最省事：直接贴发布单链接* 　`@jenkins-bot https://…slack.com/archives/…`
　 → 机器人读出 V1 的站点、服务、分支，逐站核对后列出来 → 你点 *确认清单* （只记清单，不发布）→ 再 `@jenkins-bot ar036` 逐站发。用了链接就不用做下面 1、2
　 只取 V1；支付中台/工单/SQL 只列出来提醒。有看不懂的行就不给确认按钮
　 链接指向一句话的也行（如「ar013发一下feature/v3-uat」）→ 直接出发布计划，点 *确认发布* 才发。要贴 *那一句* 的链接，不是线程开头的
1. 记服务清单（每次发版先发一次）：`@jenkins-bot 服务` 换行贴「服务 → 分支」几行
　 例：`Web → 分支：非中台 uat ／ 中台 feature/v3-uat` （`非中台：uat / 中台：feature/v3-uat` 这样带冒号也行）；整份发布单贴进来也行，站点清单和分组会一起记住
　 贴完看机器人回的「已记下」：H5Web 应该是 *（非中台）uat* 和 *（中台）feature/v3-uat* 两条，分组名不对就别往下发
2. 记站点清单：`@jenkins-bot 站点` 换行贴站点清单（带「中台站 / 非中台站」标题）
　 → 频道里出一条 📋 发版看板，发布中每 60 秒自动刷新
3. *先发一个验证站* ：`@jenkins-bot ar055` → 点 *确认发布* （这次的版本没在任何站发成功过时，不许批量）
4. 验证站成功后批量：
　 • 站点清单里剩下的全部：`@jenkins-bot all` （跳过这次版本已发成功的站，只出一条汇总计划 + 一个确认按钮）
　 • 开发指定的几个站：`@jenkins-bot ar107 ar108 ar110` （站数不限；10 个以内每站一条计划 + *全部确认发布* ，超过 10 个出一条汇总计划）
　 • 确认后几个站合成 *一轮* 「全站发布」父 job：一次 DRY_RUN 比对、一次真发，并发由父 job 排队
5. 发完线程里回结论表（每个服务的实际分支、构建号、时间、代码版本）→ 接着 @ 下一个站
　 一次 @ 多个站的，全部发完线程末尾再汇总一行：🎉 *AR045 AR044 AR099 部署更新完成*（有失败/取消会列出是哪个站）

*二、单独发某个视图*  （临时需求；写法：视图名 + 站点 + 分支，分支只这一次有效，不改服务清单）
视图名照 Jenkins 现在的叫法写（前面的 Fast- 可省）；后端发的是 Fast-xxx 视图，分支/TAG 填给对应的 xxx-Build：
`@jenkins-bot agentapi ar107 master` ← 也可以写 fast-agentapi
`@jenkins-bot agentweb ar107 master` ← 也可以写 fast-agentweb / agent_web
`@jenkins-bot lotteryapi ar107 master_V3.13_013`
`@jenkins-bot rebatejob ar107 master` ← 12-24 起也要写分支（RebateJob-Build 有 TAG 参数了）
`@jenkins-bot thirdapi ar107 uat`
`@jenkins-bot thirdjob ar107 uat`
`@jenkins-bot h5web ar107 feature/v3-uat` ← 也可以写 web / web-pages
`@jenkins-bot webextendapi ar107 master_V3.13_013`
`@jenkins-bot webintranetapi ar107 master_V3.13_013`
`@jenkins-bot admin ar107 master_V3.13_012` ← 后台那套 Jenkins
• 写 `old-xxx` 会被拒绝：Old-* 视图机器人不再发
• 不写分支：用当前服务清单里这个视图的分支　`@jenkins-bot lotteryapi ar107`
• 多个视图：逗号隔开　`@jenkins-bot lotteryapi,webextendapi,webintranetapi ar107 master_V3.11_017`
• 多个站：写在后面　`@jenkins-bot web ar107 ar108 feature/v3-uat`

*三、查看*
`@jenkins-bot 进度` 把发版看板重新发到频道最下面（哪些站发完了 + 按服务核对表，自动刷新；写 `看板` 也一样）
`@jenkins-bot 当前` 看记着的服务清单
`@jenkins-bot 记录 ar107` 这个站机器人发过的记录（手点的不在里面）
`@jenkins-bot help` 看用法

*四、遇到这些情况*
• 机器人问站点是中台还是非中台 → `@jenkins-bot ar107 中台` （会记住）
• 计划没有确认按钮 → 看计划里的 ❓/⚠：分组未知、服务清单超过 12 小时没更新（重发服务清单）、找不到 job
• 站点正在发布时再 @ 它 → 直接回当前进度，不会重复发
• 构建失败 → *马上* 在线程里贴报错行 + *重发 XX* 按钮，不用等同站其它 job 跑完；点了就在原计划消息里重新跟踪
　 不点也行：全站发完的结论下面还有 *重发失败的* 按钮（这时前面那些单个按钮自动作废，免得发两遍）；都是 15 分钟内有效
• 报错是 `MSB4166 Child node exited prematurely` → 编译进程中途退出，不是代码错误（日志里 0 Error），部署也没执行，重发即可
• 每个站发完自动打开本站后台地址检查：崩了（服务器错误/打不开）→ Admin 判 ❌ 并给重发按钮；结论里 🌐 那行就是检查结果
• 发了 H5Web（Pages）的站自动检查前端：把这次部署的 JS 全部走一遍，有文件缺失/引用没打包进去（打开会黑屏白屏）→ H5Web 判 ❌，给出最后一个正常版本方便回滚；结论里 🌐 前端 那行就是检查结果。这种重发没用，要前端修代码

*五、规则*
• *后端 8 个服务和后台 Admin 走 Jenkins「全站发布-真实发布到各个站点」父 job* （和大家手点的流程一样，12-24 起）：① 保证 `xxx-Build` / build_admin 的 *最近一次成功* 就是发布单的 TAG（父 job 只认最近一次成功），不是就编一次（同一 TAG 只编一次）；② 勾 `站点:服务` 先跑 *DRY_RUN*，打印贴到线程，和计划逐项比对（构建号、TAG、站点、⚠ 行）；③ 对上了才真实发布，对不上不发并说明哪里不对。master/uat 这类浮动分支只复用服务清单之后编的包，更早的会重编
• *H5Web 也走父 job* ：一轮只能填一个 H5_BRANCH，中台（feature/v3-uat）和非中台（uat）自动分两轮接着发；只发后端的站并进其中一轮
• 父 job 参数机器人明确传：CONCURRENCY 5、ADMIN_CONCURRENCY 5、H5_CONCURRENCY 5、ON_FAIL=停止（和大家手点批量一样；主 Jenkins 只有 2 个执行器，实际同时 2 个站）
• DRY_RUN 里个别站有问题（job 已停用会跳过、站点列表里没有）→ 剔掉这些站、其余重新 DRY_RUN 再发；版本/构建号不对 → 整轮不发
• ON_FAIL=停止：一个站失败，它那个队列后面的站不发（汇总里标「没轮到」），其它队列照发；汇总下面有 *重发失败的（N 个站）* ，合成一轮重发
• 机器人同一时刻只跑一轮父 job；别人在用父 job 时等它跑完
• 发完核对：从日志里看 Fast job *实际拷的* 是哪次编译，比那次编译 Git 实际拉到的分支；拷错包/查不到 → ⚠；父 job 没发到的服务 → ❌ 并给父 job 链接
• Old-xxx 视图（带国家后缀，如 `AR001-LotteryApi-印度-82Bet`）机器人不发也不核对；前端还是 *H5Web* 的 job
• Jenkins 上「全站发布-真实发布到各个站点」在跑或排队时，确认会被拦下（两边同时发会互相打架），等它结束再点
• *验证站* ：这次的版本（每个服务用的那次编译、H5 服务清单之后）没在任何站发成功过 → 不给批量按钮；单站可以发，但同时只能一个站在发
• 只有授权的人点「确认发布」「重发」才生效；计划 15 分钟内有效，点一次就失效
• *每天第一个前端单独发* ：亚美时间每天 06:00 起算，当天第一个 H5Web（前端）job 发 *成功* 之前，同一时间只能一个站发前端（批量会让 k8s 出口流量丢包、影响线上）；这时一次 @ 多个站不给「全部确认」，别的站点确认会被拦下；第一个成功后恢复批量。Jenkins 上手点的前端成功了也算
• 参数明确传入，不用 Jenkins 默认值；分支简写自动展开（v3-uat → feature/v3-uat）
• 后台 build_admin 同一版本只打一次包，版本对上就直接发本站后台
• 结论标记：✅ 成功　❌ 失败　⚠ 发错（构建成功但实际分支不对）　⏭ 跳过（触发时正在构建）
• 时间按 UTC+4 显示
"""
MAX_PLAN_SITES = 10         # 超过这么多个站不逐站出计划，只出一条汇总计划（12-24 他定取消站数上限；12-03 定的 10 改成这个用途）


def strip_mention(text):
    """
    Slack 发过来的文本要先还原再解析：
      - 粘贴多行会被自动包成代码块，首行变成 ```V1-LotteryApi、末行值变成 feature/v3-uat```
        （10-17 实测：LotteryApi 整行没认出、Pages 期望值带了三个反引号）
      - < > & 会被转成 &lt; &gt; &amp;，「->」到这里是「-&gt;」
    """
    t = re.sub(r"<@[A-Z0-9]+>", "", text or "")
    t = html.unescape(t)
    t = t.replace("```", "\n").replace("`", "")
    return t.strip()


def fmt_ts(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "—"


def comp_line(c):
    view = app.COMPONENT_VIEW.get(c["name"], app.ADMIN_VIEW if c["name"] == app.ADMIN_COMP else c["name"])
    scope = ("（%s）" % c["group"]) if c["group"] else (("（仅 %s）" % c["site"]) if c["site"] else "")
    return "• *%s* %s → `%s`　_发布单写的「%s」_" % (view, scope, c["expect"], c["raw"])


# ---------------------------------------------------------------- 命令：服务 / 当前
def cmd_services(channel, text, user):
    comps, warns = app.parse_components(text)
    if not comps:
        return ("没从这段里认出任何服务。格式像这样：\n```V1-LotteryApi   →  分支：master_V3.11_015\n"
                "Web             →  分支：非中台 uat ／ 中台 v3-uat```" +
                ("\n" + "\n".join("⚠ " + w for w in warns) if warns else ""))
    groups = {k: v for k, v in app.parse_groups(text).items() if v}
    sites = app.parse_sites(text)
    with _state_lock:
        old = STATE["channels"].get(channel) or {}
        ch = {"comps": comps, "by": user, "at": time.time(), "text": text,
              # 整份发布单里带了站点就顺便记下站点清单；没带就沿用之前 @站点 记的
              "sites": sites or old.get("sites", []), "sites_text": text if sites else old.get("sites_text", "")}
        if old.get("board"):
            ch["board"] = old["board"]          # 10-21：整份替换时看板 ts 丢了，之后看板再也不更新且不报错
        STATE["channels"][channel] = ch
        STATE["site_groups"].update(groups)
        save_state(STATE)
    n_raw = len({c["raw"] for c in comps})
    split = [c["raw"] for c in comps if c["group"] or c["site"]]
    out = ["已记下 %d 个服务%s（之后 @我 站点编号就按这份出计划）：" % (
        n_raw, ("，其中 %s 按分组拆成 %d 条" % ("、".join(sorted(set(split))), len(split))) if split else "")]
    out += [comp_line(c) for c in comps]
    if groups:
        out.append("站点分组也记住了：" + "、".join("%s=%s" % kv for kv in sorted(groups.items())))
    if sites:
        board_async(channel, create=True, new_round=True)
        out.append("站点清单也记下了：%d 个站。📋 发版看板已发在频道里，有站点在发布时每分钟自动刷新" % len(sites))
    out += ["⚠ " + w for w in warns]
    return "\n".join(out)


def cmd_sites(channel, text, user):
    sites = app.parse_sites(text)
    if not sites:
        return "没认出站点编号。格式像发布单里那样：`（印度）AR001→SiteA`，一行一个。"
    groups = {k: v for k, v in app.parse_groups(text).items() if v}
    with _state_lock:
        ch = STATE["channels"].setdefault(channel, {"comps": [], "by": user, "at": time.time(), "text": ""})
        ch.update(sites=sites, sites_text=text)
        STATE["site_groups"].update(groups)
        save_state(STATE)
    gs = {}
    for s in sites:
        gs.setdefault(groups.get(s) or "未分组", []).append(s)
    board_async(channel, create=True, new_round=True)          # 新一轮发版：频道里发一条看板，之后有站点在发布时每分钟自动刷新
    return ("已记下这次发版的 %d 个站点（%s）。\n📋 发版看板已发在频道里，有站点在发布时每分钟自动刷新；"
            "也可以随时 `@jenkins-bot 进度`。" % (len(sites), "、".join("%s %d" % (g, len(v)) for g, v in gs.items())))


# ---------------------------------------------------------------- 发布单链接（12-25 他要的）：读原文 → 审核 → 确认后记成清单，不发布
LISTS = {}                      # 审核 id -> {"post", "ref", "raw", "at", "channel", "text"}


def fetch_post(ref):
    """读链接指向的那条消息和它的线程回复。返回 (消息, 回复列表)；读不到抛 RuntimeError（说人话）。"""
    ch, ts, th = ref
    try:
        msgs, cur = [], None
        for _ in range(5):
            r = bolt.client.conversations_replies(channel=ch, ts=th or ts, limit=200, **({"cursor": cur} if cur else {}))
            msgs += r.get("messages") or []
            cur = (r.get("response_metadata") or {}).get("next_cursor")
            if not cur:
                break
    except Exception as e:
        resp = getattr(e, "response", None)
        err = (resp.get("error") if resp is not None else "") or str(e)[:120]
        why = {"not_in_channel": "机器人不在那个频道里，先在那个频道发 `/invite @jenkins-bot`",
               "channel_not_found": "找不到那个频道（私有频道要先把机器人拉进去）",
               "thread_not_found": "那条消息不存在或已删除"}.get(err, err)
        raise RuntimeError("读不到这条 Slack 消息：%s" % why)
    m = next((x for x in msgs if x.get("ts") == ts), None)
    if not m:
        raise RuntimeError("读不到这条 Slack 消息：可能已删除")
    return m, [x for x in msgs if x.get("ts") != ts]


def _thread_hints(replies):
    """线程里人写的、像是在改发布内容的回复（提到站点编号+动作，或分支/tag）。只提醒，不自动采纳。"""
    out = []
    for x in replies:
        t = release_link.clean(x.get("text"))
        t = re.sub(r"\s+", " ", t).strip()
        if x.get("bot_id") or not t:
            continue
        if re.search(r"(?i)master_|feature/|masterBranch|分支|\btag\b", t) or (
                re.search(r"(?i)\bar\s*-?\d{2,3}", t) and re.search(r"不发|先不|加上|加个|漏|改成|换成|撤|回滚|暂停", t)):
            out.append("%s %s" % (fmt_ts(float(x["ts"])), t[:100]))
    return out[-3:]


def _older(last, val):
    """同一系列 tag，这次的版本比站上现在的旧（贴错旧发布单 = 版本倒退）。"""
    f = lambda v: re.match(r"^(.*_V)(\d+)\.(\d+)_(\d+)$", app.normalize_ref(v or ""))
    a, b = f(last), f(val)
    return bool(a and b and a.group(1) == b.group(1) and
                tuple(map(int, b.groups()[1:])) < tuple(map(int, a.groups()[1:])))


def audit_post(post, post_ts, jobs):
    """逐站对 Jenkins。返回 (站点行, 问题, 提醒, 已发过的站)。「已发过」= 发布单发出之后，每个 job 都成功构建过同一分支。"""
    rows, bad, warn, done_sites, switched, older = [], [], [], [], {}, {}
    vals = {}
    for c in post["comps"]:
        if c["name"] == app.ADMIN_COMP:
            continue
        v, note = resolve_value(c["expect"], c["name"], jobs)
        vals[c["key"]] = v
        if v is None:
            bad.append("「%s」%s" % (c["raw"], note))
        elif note:
            warn.append("「%s」`%s`：%s" % (c["raw"], c["expect"], note))
    known = {j["site"] for j in jobs.values()}
    detail = len(post["sites"]) * len(post["comps"]) <= 20        # 站多服务多时只写数量，job 名等出计划再看
    for s in post["sites"]:
        site = s["site"]
        if site not in known:
            bad.append("%s：Jenkins 上没有这个站点的任何 job，编号写错或已下线" % site)
            continue
        n = done = 0
        names_out = []
        for c in post["comps"]:
            if c["group"] and c["group"] != s["group"]:
                continue
            view = _view_name(c["name"])
            if c["name"] == app.ADMIN_COMP:
                names = admin_site_jobs(site)
                if not names:
                    bad.append("%s：后台 Jenkins 里没找到它的部署 job（没有，或后台 Jenkins 连不上）" % site)
                n += len(names)
                names_out += ["`%s` （是否已发请看后台 Jenkins，这里不核对）" % x for x in names]
                continue
            names = sorted(k for k, j in jobs.items() if j["site"] == site and j["comp"] == c["name"])
            if not names:
                bad.append("%s：没有 %s 的 job" % (site, view))
            for k in names:
                j, v = jobs[k], vals[c["key"]]
                n += 1
                same = bool(v and j["last"]) and app.ref_matches(j["last"], v)
                mark = ""
                if j["building"]:
                    mark = " ⏳正在构建"
                elif same and j["result"] == "SUCCESS" and j["ts"] > post_ts:
                    done += 1
                    mark = " ✅%s 已发" % fmt_ts(j["ts"])
                elif v and branch_switch(j["last"], v):
                    switched.setdefault((view, app.normalize_ref(j["last"]), v), []).append(site)
                    mark = " ↔换分支"
                elif v and _older(j["last"], v):
                    older.setdefault((view, v), []).append("%s 现在是 `%s`" % (site, app.normalize_ref(j["last"])))
                    mark = " ⬇版本倒退"
                names_out.append("`%s`%s" % (k, mark))
        full = n > 0 and done == n
        if full:
            done_sites.append(site)
        head = "• *%s* %s%s　%s" % (site, s["name"], "（%s）" % s["group"] if s["group"] else "",
                                    "✅ 发布单之后已发过" if full else "%d 个 job%s" % (
                                        n, "，其中 %d 个已发过" % done if done else ""))
        rows.append((s["batch"], head + ("\n　　" + "、".join(names_out) if detail and names_out else "")))
    for (view, v), ss in older.items():
        warn.append("*版本倒退* ：%s 本次 `%s` 比站上现有的旧，是不是贴了旧发布单？%s%s" % (
            view, v, "、".join(ss[:3]), " 等 %d 个站" % len(ss) if len(ss) > 3 else ""))
    for (view, a, b), ss in switched.items():
        warn.append("%s 换分支：上次 `%s` → 本次 `%s`（%s）" % (view, a, b, "、".join(ss)))
    for s in post["sites"]:
        g = STATE["site_groups"].get(s["site"], "")
        if s["group"] and g in release_link.GROUPS and g != s["group"]:
            warn.append("%s 发布单写的是「%s」，机器人之前记的是「%s」" % (s["site"], s["group"], g))
    return rows, bad, warn, done_sites


def _branch_users(branch, jobs):
    """哪些服务最近在用这个分支（各站最近一次 + 各 -Build 编过的）。"""
    got = {j["comp"] for j in jobs.values() if j["last"] and app.ref_matches(j["last"], branch)}
    for comp, bj in app.BUILD_JOB_OF.items():
        if any(v and app.ref_matches(v, branch) for x in (_idx.get("bhist") or {}).get(bj, [])
               for v in (x.get("want"), x.get("got"))):
            got.add(comp)
    return got


def cmd_oneline(channel, ref, m, replies, thread, say):
    """链接指向一句话发版（不是【发布…】格式的发布单）→ 直接出发布计划，照旧要点「确认发布」才发。
    只看链接指向的那一条，不去线程里找别的话；看不准就说原因，不猜。"""
    raw, ts = m.get("text") or "", float(ref[1])
    quote = re.sub(r"\s+", " ", release_link.clean(raw)).strip()[:200]
    p = release_link.parse_oneline(raw)
    names = p.get("names")
    who = H5_USERS.get(m.get("user") or "")      # None = 不在前端名单
    if not p.get("why"):
        jobs = jenkins_index(force=True)
        if names:
            src = "服务是原话写的"
        elif who is None:
            p["why"] = "没写发哪个服务，发消息的人也不在前端开发名单里"
        else:
            # 前端开发默认 H5Web；但这个分支只有别的服务在用 → 多半是写错了，不套默认
            users = _branch_users(p["branch"], jobs)
            if users and "Pages" not in users:
                p["why"] = "没写服务，而 `%s` 是 %s 在用、H5Web 没用过" % (
                    p["branch"], "、".join(sorted(app.COMPONENT_VIEW.get(u, u) for u in users)))
            names, src = [("Pages", "web")], "没写服务，%s 是前端开发 → H5Web" % (who or "发消息的人")
        if not p.get("why"):
            miss = [s for s in p["sites"] if not any(j["site"] == s for j in jobs.values())]
            if miss:
                p["why"] = "Jenkins 上没有 %s" % "、".join(miss)
    if p.get("why"):
        say(text="这条消息不是发布单，按一句话发版也看不准：*%s* 。没有发布任何东西。\n> %s\n"
                 "可以直接写：`@jenkins-bot web ar013 feature/v3-uat` （服务 + 站点 + 分支）" % (p["why"], quote), thread_ts=thread)
        return
    warn = list(p["notes"])
    done = []
    for s in p["sites"]:
        js = [j for j in jobs.values() if j["site"] == s and j["comp"] in [n for n, _ in names]]
        if js and all(j["ts"] > ts and j["result"] == "SUCCESS" and app.ref_matches(j["last"], p["branch"]) for j in js):
            done.append(s)
    if done:
        warn.append("*这条消息之后已经发过*：%s，再确认就是重发" % "、".join(done))
    if m.get("edited"):
        warn.append("这条消息编辑过，按编辑后的内容")
    if time.time() - ts > STALE_SERVICES:
        warn.append("这是 %s 的消息（%s前），确认是不是这一条" % (fmt_ts(ts), _ago(ts)))
    for x in replies:                            # 只提醒，不采纳
        t = re.sub(r"\s+", " ", release_link.clean(x.get("text"))).strip()
        if float(x["ts"]) > ts and not x.get("bot_id") and re.search(
                r"不发|别发|先别|先不|不要|暂停|回滚|撤回|取消|分支|feature/|master", t):
            warn.append("后面有人说（没采纳，自己核对）：%s %s" % (fmt_ts(float(x["ts"])), t[:100]))
    say(text="*读到的发版消息*　%s\n> %s\n识别为：*%s* 　%s　`%s`　_%s_%s" % (
        fmt_ts(ts), quote, "、".join(_view_name(n) for n, _ in names), " ".join(p["sites"]), p["branch"], src,
        "".join("\n⚠ " + w for w in warn[:6])), thread_ts=thread)
    cmd_plan(channel, " ".join(p["sites"]), thread, say, view=(names, p["sites"], p["branch"]), sites=p["sites"],
             bulk=len(p["sites"]) > MAX_PLAN_SITES)


def cmd_link(channel, ref, thread, say):
    """`@jenkins-bot <发布单链接>`：只读 + 审核；确认按钮只记清单。"""
    try:
        m, replies = fetch_post(ref)
    except RuntimeError as e:
        say(text=str(e), thread_ts=thread)
        return
    raw, post_ts = m.get("text") or "", float(ref[1])
    if not release_link.split_sections(release_link.clean(raw)):      # 一个【发布…】段都没有 → 一句话发版
        return cmd_oneline(channel, ref, m, replies, thread, say)
    post = release_link.parse_post(raw)
    if not post["comps"]:
        out = ["这张发布单里没有机器人能发的 V1 服务，清单没动。"]
        out += ["• ❌ " + p for p in post["problems"]] + ["• 不归机器人发：%s" % x for x in post["others"][:12]]
        say(text="\n".join(out), thread_ts=thread)
        return
    rows, bad, warn, done = audit_post(post, post_ts, jenkins_index(force=True))
    bad = post["problems"] + bad
    if m.get("edited"):
        warn.append("发布单在 %s 编辑过，这里按编辑后的内容" % fmt_ts(float(m["edited"].get("ts") or post_ts)))
    if len(post["batches"]) > 1:
        warn.append("发布单分 %d 批发，机器人不会自动等批次，按批 @ 站点、别用 all" % len(post["batches"]))
    if time.time() - post_ts > STALE_SERVICES:
        warn.append("这是 %s 的发布单（%s前），确认是不是这一张" % (fmt_ts(post_ts), _ago(post_ts)))
    warn += ["线程里有人提到分支/站点调整，机器人没采纳，请自己核对：%s" % h for h in _thread_hints(replies)]
    out = ["*发布单审核*　%s 发出　*%d 个站、%d 个服务*" % (
        fmt_ts(post_ts), len(post["sites"]), len({c["name"] for c in post["comps"]})), "", "*服务和分支*"]
    out += [comp_line(c) for c in post["comps"]]
    out += ["", "*站点*"]
    last = None
    for b, r in rows:
        if b and b != last:
            out.append("_%s_" % b)
        last = b
        out.append(r)
    if bad:
        out += ["", "*❌ 要先处理（%d）*" % len(bad)] + ["• " + x for x in bad]
    if warn:
        out += ["", "*⚠ 请留意*"] + ["• " + x for x in warn]
    if post["others"] or post["notes"]:
        out += ["", "*不由机器人发，注意先后顺序*"]
        rest = post["notes"] + post["others"]
        out += ["• " + re.sub(r"\s+", " ", x)[:120] for x in rest[:15]]
        if len(rest) > 15:
            out.append("• …还有 %d 行，看原文" % (len(rest) - 15))
    if done:
        out += ["", "✅ 发布单之后已经发过：%s%s" % (
            "、".join(done), "（全部发完了，不用再发）" if len(done) == len(post["sites"]) else "")]
    old = STATE["channels"].get(channel) or {}
    text = "\n".join(out)
    if bad:
        text += "\n\n*没给确认按钮*：处理完上面的 ❌（让开发改发布单，或你手动 `@jenkins-bot 服务` 贴正确的清单）后重新发链接。"
        say(text=text, blocks=_sections(text), thread_ts=thread)
        return
    lid = uuid.uuid4().hex[:12]
    with _plans_lock:
        for k in [k for k, v in LISTS.items() if time.time() - v["at"] > PLAN_TTL]:
            LISTS.pop(k)
        LISTS[lid] = {"post": post, "ref": ref, "raw": raw, "at": time.time(), "text": text}
    foot = "确认只记清单，*不会触发发布*%s。15 分钟内有效。" % (
        "；会替换 %s 记的旧清单（%d 个站）" % (fmt_ts(old.get("at", 0)), len(old.get("sites") or [])) if old.get("comps") else "")
    say(text=text, thread_ts=thread, blocks=_sections(text) + [
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "confirm_list", "style": "primary", "value": lid,
             "text": {"type": "plain_text", "text": "确认清单（%d 个站）" % len(post["sites"])}},
            {"type": "button", "action_id": "cancel_list", "value": lid,
             "text": {"type": "plain_text", "text": "取消"}}]},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": foot}]}])


# ---------------------------------------------------------------- 发版看板：频道里一条消息，发布中每分钟自动刷新
_board_lock = threading.Lock()
_board_busy = set()                 # 正在刷新的频道：上一次还没算完就跳过，不叠着打 Jenkins
BOARD_EVERY = int(os.environ.get("BOT_BOARD_EVERY", "60"))


def refresh_board(channel, create=False, force=True, new_round=False):
    """内容就是「进度」。create=True 发一条新的（新一轮发版 / 他要求重发看板），否则原地更新那一条。
    force=False 走 run_check 的缓存（有效期约 1 分钟），给定时刷新用，免得每分钟全量打一次 Jenkins。"""
    ch = STATE["channels"].get(channel)
    if not ch or not ch.get("sites") or not ch.get("comps"):
        return
    if not create and not ch.get("board"):
        return                                   # 没开过看板就不自动开，免得频道里冒出意料外的消息
    with _board_lock:
        if channel in _board_busy:
            return
        _board_busy.add(channel)
    try:
        try:
            body = cmd_progress(channel, force=force)
        except Exception as e:
            log.exception("board progress failed")
            body = "看板刷新失败：%s: %s" % (type(e).__name__, str(e)[:200])
        now = time.strftime("%m-%d %H:%M:%S")
        text = "📋 *发版看板*  有站点在发布时每 %d 秒自动刷新 · 最后更新 %s\n\n%s" % (BOARD_EVERY, now, body)
        try:
            if create or not (STATE["channels"].get(channel) or {}).get("board"):
                old = ((STATE["channels"].get(channel) or {}).get("board") or {}).get("ts")
                r = bolt.client.chat_postMessage(channel=channel, text=text, blocks=_sections(text))
                if old:                          # 旧看板停更了，留着原样会让人以为进度卡住
                    try:
                        ob = (STATE["channels"].get(channel) or {}).get("board") or {}
                        if new_round and ob.get("text"):
                            # 11-17 他要：贴新站点清单开新一轮时，上一轮的看板保留最后的内容，只标「已停更」
                            moved = "📋 *上一轮发版看板*  已停更 · 最后更新 %s（新一轮看板在频道下面）\n\n%s" % (
                                ob.get("text_at", ""), ob["text"])
                        else:                    # 同一轮「看板/进度」重发：内容一样，旧的只留一句免得重复
                            moved = "📋 看板已移到频道下面最新一条，这条不再更新。"
                        bolt.client.chat_update(channel=channel, ts=old, text=moved, blocks=_sections(moved))
                    except Exception:
                        log.warning("retire old board failed")
                with _state_lock:
                    # 写进频道「当前」的记录：算看板要几秒，这期间清单可能被整份替换，写旧对象等于丢了
                    STATE["channels"].setdefault(channel, {})["board"] = {"ts": r["ts"], "at": time.time(),
                                                                          "text": body, "text_at": now}
                    save_state(STATE)
            else:
                ts = (STATE["channels"].get(channel) or {}).get("board", {}).get("ts")
                bolt.client.chat_update(channel=channel, ts=ts, text=text, blocks=_sections(text))
                with _state_lock:                # 记下最后内容：开新一轮时旧看板要保留它（写时现取当前记录）
                    b = (STATE["channels"].get(channel) or {}).get("board")
                    if b and b.get("ts") == ts:
                        b.update(text=body, text_at=now)
                        save_state(STATE)
        except Exception:
            log.exception("board post/update failed")
    finally:
        with _board_lock:
            _board_busy.discard(channel)


def board_async(channel, create=False, force=True, new_round=False):
    threading.Thread(target=refresh_board, args=(channel, create, force, new_round), daemon=True).start()


def board_ticker():
    """10-21 他嫌看板慢：原来只在一个站整个发完（5~6 分钟）才更新。
    现在只要有站点在发布，就每 BOARD_EVERY 秒刷新一次；没有在发的就不刷，不白打 Jenkins。"""
    while True:
        time.sleep(BOARD_EVERY)
        try:
            if not RUNNING:
                continue
            for cid, ch in list(STATE["channels"].items()):
                if ch.get("board"):
                    refresh_board(cid, force=False)
        except Exception:
            log.exception("board ticker")


# ---------------------------------------------------------------- 发布记录：每次确认/触发/结果都追加一行，永久保留
RELEASE_LOG = os.path.join(os.path.dirname(STATE_FILE), "releases.jsonl")
_rlog_lock = threading.Lock()


def rlog(**kw):
    """容器日志满 10MB 就轮转掉了；追查「这个站上次是谁、什么时候、用什么参数发的」要靠这个文件。"""
    kw = dict(at=time.strftime("%Y-%m-%d %H:%M:%S"), **kw)
    try:
        with _rlog_lock, open(RELEASE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(kw, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("release log write failed")


def cmd_history(text):
    sites = app.parse_sites(text)
    if not sites:
        return "格式：`@jenkins-bot 记录 AR035`（看这个站最近的发布记录）"
    try:
        with open(RELEASE_LOG, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
    except FileNotFoundError:
        rows = []
    out = []
    for s in sites:
        rs = [r for r in rows if r.get("site") == s and r.get("event") in ("confirm", "result")][-25:]
        if not rs:
            out.append("*%s* ：机器人还没发过这个站（记录从 10-17 开始）" % s)
            continue
        out.append("*%s 最近的发布记录*  （机器人发的；手点的不在这里）" % s)
        lines = []
        for r in rs:
            if r["event"] == "confirm":
                lines.append("%s  %s确认 %d 个 job" % (r["at"][5:16], "重发 " if r.get("retry") else "", len(r.get("jobs", []))))
            else:
                lines.append("%s    %s %-16s %-18s #%s %s %s" % (
                    r["at"][5:16], {"ok": "✅", "bad": "❌", "wrong": "⚠", "skip": "⏭"}.get(r.get("verdict"), "·"),
                    r.get("view", ""), r.get("branch") or "—", r.get("num") or "—", r.get("result") or "", r.get("sha") or ""))
        out.append("```" + "\n".join(lines) + "```")
    return "\n".join(out)


def comps_to_text(comps):
    """已识别的服务清单 -> 发布单格式的服务行（parse_components 能原样认回来）。
    用发布单原写法 raw 而不是组件名：组件 Web(代理后台) 的名字按别名会被认成 Pages。"""
    by = {}
    for c in comps:
        by.setdefault(c["raw"], []).append(c)
    out = []
    for raw, cs in by.items():
        if len(cs) == 1 and not cs[0]["group"] and not cs[0]["site"]:
            out.append("%s → 分支：%s" % (raw, cs[0]["expect"]))
        else:
            out.append("%s → 分支：%s" % (raw, " ／ ".join(
                "%s %s" % (c["group"] or c["site"].lower(), c["expect"]) if (c["group"] or c["site"]) else c["expect"]
                for c in cs)))
    return "\n".join(out)


def _pad(s, n):
    """按显示宽度补空格：等宽代码块里中文占 2 格，用 %-17s 会把「Web-Pages 非中台」那行挤歪。"""
    w = sum(2 if ord(ch) > 0x2E80 else 1 for ch in s)
    return s + " " * max(1, n - w)


def service_table(r):
    """
    按服务（中台/非中台分开）汇总 run_check 的结果：要求分支、对上几个站、几个 job、实际 SHA。
    同一服务出现多个 SHA = 浮动分支在发版期间被推了新提交，先发的站代码是旧的 —— 单看分支名发现不了，
    这里把少数派的站点点名出来。tag（master_V3.11_015）理论上只会有一个 SHA。
    """
    from collections import Counter
    order, svc = [], {}
    for x in r["rows"]:
        if x["state"] == "NOJOB" or not re.match(r"^AR\d+$", x["site"]):
            continue
        k = x["compKey"]
        if k not in svc:
            order.append(k)
            name = "Admin" if x["comp"] == app.ADMIN_COMP else (x.get("view") or x["comp"])
            svc[k] = {"name": name + ((" " + x["group"]) if x.get("group") else ""), "expect": x["expect"],
                      "jobs": 0, "okjobs": 0, "sites": {}, "shas": Counter(), "shasites": {}, "actual": Counter()}
        s = svc[k]
        s["jobs"] += 1
        ok = x["state"] == "OK"
        s["sites"][x["site"]] = s["sites"].get(x["site"], True) and ok
        if x["state"] in ("VER", "FAIL", "NOVER"):
            s["bad"] = s.get("bad", 0) + 1     # 真有问题才标 ❌；还没发到的只是 ⏳
        elif x["state"] == "ADHOC":
            s["adhoc"] = s.get("adhoc", 0) + 1  # 单独发了别的分支：⚠，不算发错
        if ok:
            s["okjobs"] += 1
            if x.get("actual"):
                s["actual"][app.normalize_ref(x["actual"])] += 1
            if x.get("sha"):
                s["shas"][x["sha"]] += 1
                s["shasites"].setdefault(x["sha"], set()).add(x["site"])
                s.setdefault("shats", {})[x["sha"]] = max(s.get("shats", {}).get(x["sha"], 0), x.get("ts") or 0)
    lines, warns = [], []
    for k in order:
        s = svc[k]
        n_site, ok_site = len(s["sites"]), sum(1 for v in s["sites"].values() if v)
        br = s["actual"].most_common(1)[0][0] if s["actual"] else s["expect"]
        if not s["shas"]:
            ver = "—"
        elif len(s["shas"]) == 1:
            ver = next(iter(s["shas"]))
        else:
            ver = "%d 个版本" % len(s["shas"])
        ico = "✅" if ok_site == n_site else ("❌" if s.get("bad") else ("⚠" if s.get("adhoc") else "⏳"))
        lines.append("%s %s %-18s %3d/%-3d站 %3d job  %s" % (ico, _pad(s["name"], 17), br, ok_site, n_site, s["jobs"], ver))
        if len(s["shas"]) > 1:
            # 以「最后一次构建拿到的」为最新（同网页版「代码落后」口径），不是看哪个 SHA 站多：
            # 发版后半段分支被推了新提交时，最新的反而是少数派
            newest = max(s["shats"], key=lambda h: s["shats"][h])
            old = ["`%s` %s" % (h, " ".join(sorted(s["shasites"][h]))) for h in s["shas"] if h != newest]
            warns.append("⚠ *%s* 代码版本不一致：最新是 `%s`（%d 站）；落后的：%s —— 分支名一样但代码旧，"
                         "构建那一刻分支上还没有后来的提交。要不要重发落后的站你定" % (
                             s["name"], newest, len(s["shasites"][newest]), "；".join(old)))
    return lines, warns


def _adhoc_builds():
    """机器人「按视图发 + 临时分支」发成功的构建：{(job, 构建号): 分支}。11-13 之前的记录没有 adhoc 标记，不算。"""
    out = {}
    try:
        with open(RELEASE_LOG, encoding="utf-8") as f:
            for ln in f:
                if '"adhoc": true' not in ln:
                    continue
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("event") == "result" and r.get("job") and r.get("num") and r.get("branch"):
                    out[(r["job"], r["num"])] = r["branch"]
    except FileNotFoundError:
        pass
    return out


def cmd_progress(channel, force=True):
    """
    这次发版的站点进度：哪些站全部发完、哪些有问题、哪些发了一部分、哪些还没开始。
    直接用网页版的 run_check（同一套解析、同一套判定），时间窗从记下服务清单那天到今天。
    """
    ch = STATE["channels"].get(channel)
    if not ch or not ch.get("comps"):
        return "这个频道还没记服务清单。先 `@jenkins-bot 服务` 贴发布单。"
    if not ch.get("sites"):
        return ("我不知道这次要发哪些站。发 `@jenkins-bot 站点` 换行贴站点清单（或者把整份发布单贴进 `@jenkins-bot 服务`），"
                "我才能算出还有哪些没发。")
    # 不用存下来的原文，用已识别的服务清单重拼：10-17 早上记的清单是旧版存的、没有原文，
    # 「进度」直接报「没解析出组件行」。站点清单在前：分组标题要先于站点行出现
    text = (ch.get("sites_text") or "") + "\n" + comps_to_text(ch["comps"])
    d0 = datetime.fromtimestamp(ch["at"]).date()
    days = (datetime.now().date() - d0).days + 1
    r = app.run_check(text, d0.strftime("%Y-%m-%d"), days, ["AR000"], False, force, J_USER, J_TOKEN)
    if not r.get("ok"):
        return "算进度失败：" + "；".join(r.get("warnings") or ["没解析出内容"])
    # 11-13 他定：清单内的站「单独 @ 发了别的分支」→ ⚠ 单独发了 X，和真正发错的 ❌ 分开，不隐藏。
    # 只认机器人用「按视图发 + 临时分支」触发的那次构建（job+构建号对得上，且拉到的就是那个分支）
    adhoc = _adhoc_builds()
    for x in r["rows"]:
        a = adhoc.get((x.get("job"), x.get("num")))
        if x["state"] == "VER" and a and x.get("actual") and app.ref_matches(x["actual"], a):
            x["state"] = "ADHOC"
    by = {}
    for x in r["rows"]:
        if x["state"] == "NOJOB" or not re.match(r"^AR\d+$", x["site"]):
            continue                                     # 「后台构建」那种汇总行不算站点
        s = by.setdefault(x["site"], {"name": x.get("siteName") or "", "n": 0, "ok": 0, "run": 0,
                                       "miss": [], "bad": [], "adhoc": [], "last": 0})
        view = "Admin" if x["comp"] == app.ADMIN_COMP else (x.get("view") or x["comp"])
        s["n"] += 1
        if x["state"] == "ADHOC":
            s["adhoc"].append("%s 单独发了 `%s`" % (view, app.normalize_ref(x["actual"])))
        elif x["state"] == "OK":
            s["ok"] += 1
            s["last"] = max(s["last"], x.get("ts") or 0)
        elif x["state"] == "MISS":
            s["miss"].append(view)
        elif x["state"] == "RUN":
            s["run"] += 1
            s["miss"].append(view + " 构建中")
        else:
            s["bad"].append("%s %s" % (view, {"VER": "版本不符", "FAIL": "构建失败", "NOVER": "版本未知"}.get(
                x["state"], x["state"])))
    S = sorted(by.items())
    svc_lines, sha_warn = service_table(r)
    done = sorted([kv for kv in S if kv[1]["ok"] == kv[1]["n"]], key=lambda kv: -kv[1]["last"])
    bad = [kv for kv in S if kv[1]["bad"]]
    adh = [kv for kv in S if not kv[1]["bad"] and kv[1]["adhoc"]]
    part = [kv for kv in S if not kv[1]["bad"] and not kv[1]["adhoc"] and kv[1]["ok"] < kv[1]["n"]
            and (kv[1]["ok"] or kv[1]["run"])]
    none = [kv for kv in S if not kv[1]["bad"] and not kv[1]["adhoc"] and not kv[1]["ok"] and not kv[1]["run"]]
    nm = lambda k, s: "%s %s" % (k, s["name"]) if s["name"] else k
    out = ["*发版进度：全部发完 %d / %d 站*  （时间窗 %s 起 %d 天）" % (len(done), len(S), d0.strftime("%m-%d"), days),
           "判定：每个服务最近一次构建成功 + 实际拉的分支对 → 该站发完",
           "", "*按服务核对*  （要求分支 · 对上的站/该服务总站数 · job 数 · 代码版本）",
           "```" + "\n".join(svc_lines) + "```"]
    out += sha_warn
    if done:                                  # 他要的：全部发完的放最前，最近发完的在前
        out.append("\n✅ *全部发完（%d）*" % len(done))
        out.append("　" + "　".join("%s(%s)" % (k, fmt_ts(s["last"])[6:]) for k, s in done))
    if bad:
        out.append("\n❌ *有问题（%d）*" % len(bad))
        out += ["• %s：%s" % (nm(k, s), "、".join(s["bad"])) for k, s in bad]
    if adh:
        out.append("\n⚠ *单独发了别的分支（%d）*  不是本次发版分支；是你有意单独发的就不用管" % len(adh))
        out += ["• %s：%s" % (nm(k, s), "、".join(s["adhoc"])) for k, s in adh]
    if part:
        out.append("\n⏳ *发了一部分（%d）*" % len(part))
        out += ["• %s %d/%d，缺 %s" % (nm(k, s), s["ok"], s["n"], "、".join(s["miss"])) for k, s in part]
    if none:
        out.append("\n○ *还没开始（%d）*" % len(none))
        out.append("　" + "　".join(k for k, _ in none))
    miss_sites = [s for s in ch["sites"] if s not in by]
    if miss_sites:
        out.append("\n❓ 清单里有、但 Jenkins 上没有这些服务的 job：" + "　".join(miss_sites))
    out += ["⚠ " + w.replace("**", "") for w in (r.get("warnings") or [])]   # 网页版的 **加粗** 在 Slack 显示成星号
    return "\n".join(out)


def cmd_current(channel):
    ch = STATE["channels"].get(channel)
    if not ch:
        return "这个频道还没记服务清单。先 `@jenkins-bot 服务` 贴发布单。"
    return ("当前服务清单（%s 设置）：\n" % fmt_ts(ch["at"]) +
            "\n".join(comp_line(c) for c in ch["comps"]))


# ---------------------------------------------------------------- 计划
def build_plan(site, comps, group_hint, jobs, since=None, memo=None):
    """返回 dict：head / lines（展示）/ targets（确认后要触发的）/ extra（提示）。
    since = 浮动分支编译能复用的最早时刻（服务清单记下的时间）；memo 多站共用 Build 状态，少打几次 Jenkins。"""
    since = time.time() - PLAN_TTL if since is None else since
    memo = {} if memo is None else memo
    site_jobs = {n: j for n, j in jobs.items() if j["site"] == site}
    if not site_jobs:
        return {"site": site, "head": "*%s*  Jenkins 上没有这个站点的任何 job，编号写错了？" % site,
                "lines": [], "targets": [], "extra": []}
    disp = ""
    for n in sorted(site_jobs):
        if site_jobs[n]["comp"] == "Pages":
            disp = n.split("-")[-1]
            break
    disp = disp or sorted(site_jobs)[0].split("-")[-1]

    need_group = any(c["group"] for c in comps)
    group = group_hint or STATE["site_groups"].get(site, "")
    gsrc = "本次指定" if group_hint else ("记住的" if group else "")

    lines, targets, extra = [], [], []
    for c in comps:
        view = app.COMPONENT_VIEW.get(c["name"], c["name"])
        if c["site"] and c["site"] != site:
            continue                                    # 站点级特例，不是这个站
        if c["group"] and (not group or c["group"] != group):
            continue                                    # 分组未知的在下面统一提示
        if c["name"] == app.ADMIN_COMP:
            if ("__admin__", c["expect"]) not in memo:            # 多站共用：一个版本只查一次 build_admin
                memo[("__admin__", c["expect"])] = admin_status(c["expect"])
            st, note, anum = memo[("__admin__", c["expect"])]
            ajobs = admin_site_jobs(site) if st != "error" else []
            if st == "error":
                lines.append("• *后台 Admin* → ❌ %s，不发" % note)
            elif not ajobs:
                lines.append("• *后台 Admin* → ❓ 后台 Jenkins 的 %s 视图里没有 %s 的部署 job"
                             % (app.ADMIN_DEPLOY_VIEW, site))
            step = {"ready": "✓ " + note,
                    "wait": "⏳ %s，打完再发本站后台" % note,
                    "build": "① %s（只打这一次，后面的站直接用）② 成功后再发本站后台" % note}.get(st, "")
            for n in ajobs:
                lines.append("• *后台 Admin* `%s`\n　　%s" % (n, step))
                targets.append({"which": ADMIN, "view": "后台 Admin", "job": n, "pname": "", "value": "",
                                "admin_ver": app.normalize_ref(c["expect"]), "via_parent": True, "psvc": "Admin",
                                "plan_bno": anum if st == "ready" else None})
            continue
        # 同一站点同组件可能有多个 job（AR013 的 Pages 有两个），全部列出，一个都不能漏
        names = sorted(n for n, j in site_jobs.items() if j["comp"] == c["name"])
        if not names:
            lines.append("• *%s* → ❓ 本站没有 %s 的 job（这个站不发这个服务？）" % (view, c["name"]))
            continue
        val, note = resolve_value(c["expect"], c["name"], jobs)
        for n in names:
            j = site_jobs[n]
            if not j["pname"]:
                # 没有分支参数的（RebateJob 全是：分支写死在流水线里）：要求的分支和它实际拉的一致才发，
                # 不传参数直接 build；发完照样按 Git 实际分支核对。不一致就不发——传不进去，硬发等于发错
                fixed = j.get("got")
                want = val if val is not None else app.normalize_ref(c["expect"])
                if fixed and (c.get("fixed") or app.ref_matches(fixed, want)):   # fixed=没写分支，按它固定拉的发
                    lines.append("• *%s* `%s`　不传参数（流水线固定拉 `%s`）" % (view, n, fixed))
                    targets.append({"which": AR, "view": view, "job": n, "pname": "", "value": fixed,
                                    "last": fixed, "same": True})
                elif fixed:
                    lines.append("• *%s* `%s` → ❌ 没有分支参数，流水线固定拉 `%s`，发不了 `%s`；要改得去改 job 配置"
                                 % (view, n, fixed, want))
                else:
                    lines.append("• *%s* `%s` → ❓ 没有分支参数，也读不到它上次拉的分支，不发" % (view, n))
                continue
            if val is None:
                lines.append("• *%s* `%s` → ❌ %s，不发" % (view, n, note))
                continue
            if j.get("fast"):
                # 新那套：<服务>-Build 编 TAG（同版本只编一次）→ 构建号显式传给 BUILD_NO
                bj = j["fast"]
                if (bj, val) not in memo:
                    memo[(bj, val)] = svc_build_status(bj, val, since)
                st, bnote, bno = memo[(bj, val)]
                if st == "error":
                    lines.append("• *%s* `%s` → ❌ %s，不发" % (view, n, bnote))
                    continue
                flags = [note] if note else []
                if branch_switch(j["last"], val):
                    flags.append("↔ *换分支*  上次 `%s`，本次 `%s`" % (app.normalize_ref(j["last"]), val))
                elif j["last"] and app.ref_matches(j["last"], val):
                    flags.append("上次 #%s（%s）发的也是它" % (j["num"], fmt_ts(j["ts"])))
                if j["building"]:
                    flags.append("⏳ 正在构建 #%s，确认时会跳过" % j["num"])
                step = {"ready": "✓ %s" % bnote,
                        "wait": "⏳ %s" % bnote,
                        "build": "① %s（同版本只编这一次，后面的站直接用）" % bnote}[st]
                lines.append("• *%s* `%s`　TAG=`%s`\n　　%s%s" % (
                    view, n, val, step, ("\n　　" + "；".join(flags)) if flags else ""))
                targets.append({"which": AR, "view": view, "job": n, "pname": app.FAST_PARAM, "value": val,
                                "fast": bj, "since": since, "via_parent": True, "psvc": PARENT_SVC_OF[c["name"]],
                                "plan_bno": bno if st == "ready" else None,
                                "last": app.normalize_ref(j["last"]) if j["last"] else None,
                                "same": bool(j["last"]) and app.ref_matches(j["last"], val)})
                continue
            flags = [note] if note else []
            if branch_switch(j["last"], val):
                flags.append("↔ *换分支*  上次 `%s`，本次 `%s`" % (app.normalize_ref(j["last"]), val))
            elif j["last"] and app.ref_matches(j["last"], val):
                flags.append("上次 #%s（%s）发的也是它" % (j["num"], fmt_ts(j["ts"])))
            if j["building"]:
                flags.append("⏳ 正在构建 #%s，确认时会跳过" % j["num"])
            lines.append("• *%s* `%s`　%s=`%s`%s" % (
                view, n, j["pname"], val, ("\n　　" + "；".join(flags)) if flags else ""))
            tg = {"which": AR, "view": view, "job": n, "pname": j["pname"], "value": val,
                  # 11-17 他要「全部确认」汇总里标出分支 + 是否和上次一致
                  "last": app.normalize_ref(j["last"]) if j["last"] else None,
                  "same": bool(j["last"]) and app.ref_matches(j["last"], val)}
            if c["name"] == "Pages" and PARENT_JOB:
                # 12-24：H5Web 也走父 job（H5_BRANCH + H5_CONCURRENCY 控并发），批量时不再由机器人一口气点几十个 Pages job
                tg.update(via_parent=True, psvc="H5Web", since=since)
            targets.append(tg)
    if any(t.get("via_parent") for t in targets):
        svcs = [t["psvc"] for t in targets if t.get("via_parent")]
        h5 = next((t["value"] for t in targets if t.get("psvc") == "H5Web"), "")
        lines.append("　_走 Jenkins「%s」：勾 %s%s → 先 DRY_RUN 打印、和上面逐项比对 → 对上了自动真实发布_"
                     % (PARENT_JOB, "、".join("%s:%s" % (site, x) for x in dict.fromkeys(svcs)),
                        "，H5_BRANCH=`%s`" % h5 if h5 else ""))
    head ="*%s %s*" % (site, disp)
    if need_group:
        head += "（%s%s）" % (group or "分组未知", "，" + gsrc if gsrc else "")
    head += " — 共 %d 个 job" % len(targets)
    if need_group and not group:
        pages = [j for j in site_jobs.values() if j["comp"] == "Pages" and j["last"]]
        hint = ("上次 Pages 发的是 `%s`" % app.normalize_ref(pages[0]["last"])) if pages else ""
        extra.append("❓ 有服务按中台/非中台分别发，但我不知道 %s 属于哪组%s。回复 `@jenkins-bot %s 中台` 或 `%s 非中台`"
                     % (site, "（" + hint + "，仅供参考，不拿它推断）" if hint else "", site, site))
    return {"site": site, "disp": disp, "head": head, "lines": lines, "targets": targets, "extra": extra}


def plan_text(p):
    return "\n".join([p["head"]] + p["lines"] + p["extra"])


def _sections(text):
    """Slack section 文本上限 3000 字符，长计划按行切块。
    expand=True：不让 Slack 折叠成「显示更多」（他每次都要点开看，11-06 提的）。"""
    blocks, buf = [], ""
    for ln in text.split("\n"):
        if len(buf) + len(ln) + 1 > 2900:
            blocks.append({"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": buf}})
            buf = ""
        buf += ln + "\n"
    if buf.strip():
        blocks.append({"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": buf}})
    return blocks


def plan_blocks(p, pid):
    blocks = _sections(plan_text(p))
    if p["targets"] and not p["extra"]:
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "action_id": "confirm", "style": "primary", "value": pid,
             "text": {"type": "plain_text", "text": "确认发布 %d 个" % len(p["targets"])},
             "confirm": {"title": {"type": "plain_text", "text": "确认发布"},
                         "text": {"type": "mrkdwn", "text": "触发 *%s* 的 %d 个 job？" % (p["site"], len(p["targets"]))},
                         "confirm": {"type": "plain_text", "text": "发布"},
                         "deny": {"type": "plain_text", "text": "再看看"}}},
            {"type": "button", "action_id": "cancel", "value": pid,
             "text": {"type": "plain_text", "text": "取消"}}]})
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                       "text": "计划 15 分钟内有效；只有授权的人点确认才会发布。"}]})
    elif p["targets"]:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                       "text": "先处理上面的 ❓/⚠，我再给你确认按钮。"}]})
    return blocks


def _ago(ts):
    s = time.time() - ts
    return "%d 天" % (s // 86400) if s >= 86400 else "%d 小时" % (s // 3600)


def running_status(site):
    """正在发布的站被再次 @ 时：直接给它现在的进度（来自持久化的 running 记录，每次状态变化都会更新）。"""
    r = (STATE.get("running") or {}).get(site)
    if not r:
        return "%s 正在发布中，结束后会在原来的线程里回结论。" % site
    done = sum(1 for t in r["targets"] if t.get("state") not in ("queued", "running", "wait_admin", "wait_build", "wait_parent", "triggering"))
    return "\n".join(["*%s %s* 正在发布中（%s 确认，已结束 %d/%d），当前进度：" % (
        site, r.get("disp", ""), fmt_ts(r["started"]), done, len(r["targets"]))] +
        [_line(t) for t in r["targets"]] + ["_结束后会在原来的线程里回结论，不用再 @。_"])


def parse_view_cmd(t):
    """
    「按视图发」：`web ar107` / `web ar107 feature/v3-uat` / `web,thirdjob ar107 ar108`。
    返回 (视图[(组件名, 写法)], 站点, 分支或None)；不是这种写法返回 None；视图名不在这套 Jenkins 返回错误文本。
    只认精确别名（不做近似匹配）：认错一个视图就是发错服务。
    """
    names, sites = [], app.parse_sites(t)
    if not sites:
        return None
    # 带箭头/冒号的是贴发布单（服务清单），不是按视图发，交给原来的逻辑
    if re.search(r"→|->|=>|➔|⇒|➜|[:：]", t):
        return None
    seen, dup, others = set(), [], []
    for tok in [x for x in re.split(r"[\s,，、；;]+", t) if x]:
        code = app.parse_sites(tok)
        if code:
            if code[0] in seen:
                dup.append(tok)
            seen.add(code[0])
            continue
        if tok in ("中台", "非中台"):
            continue
        name, not_here, _ = app.resolve_component(tok)
        if name and name in app.BACKEND_COMPS and app.canon(tok).startswith("old"):
            # 12-24 他定 Old 不发：写了 old-xxx 却悄悄发成 Fast，等于发了他没要的东西 → 直接拒绝
            return ("机器人已不发 Old-* 视图（12-24 起后端只发 Fast-* 那套）。要发新的写 `%s`（去掉 old-）" %
                    re.sub(r"(?i)^old[-_ ]?", "", tok))
        if not_here:
            return "「%s」在后台那套 Jenkins，但这里没配后台 Jenkins，发不了" % tok
        if name:
            if name not in [n for n, _ in names]:
                names.append((name, tok))
        else:
            others.append(tok)
    if not names:
        return None
    # 11-13 事故：写了视图名但没解析成功时退回「按服务清单发全部服务」——他要发 Web-Pages，计划里出了 8 个服务。
    # 写了视图名就一定是按视图发：看不懂就拒绝，绝不退回全部服务。
    if len(others) > 1:
        return ("没看懂：按视图发只能写一个分支，这里多出了 %s。\n写法：`@jenkins-bot web ar107 ar108 feature/v3-uat`"
                "（视图 + 站点 + 可选一个分支）" % "、".join("`%s`" % x for x in others))
    branch = others[0] if others else None
    if branch is None and dup:
        # 新站分支名就叫 ar110 → `web ar110 ar110`：没写别的分支时，重复出现的站点编号 = 分支名
        if len(dup) > 1:
            return "没看懂：%s 重复出现了，分不清哪个是分支。站点编号别重复写" % "、".join(dup)
        branch = dup[0]
    return (names, sites, branch)


def _view_name(n):
    return "Admin" if n == app.ADMIN_COMP else app.COMPONENT_VIEW.get(n, n)


def cmd_plan(channel, text, thread, say, view=None, sites=None, bulk=False, only_new=False):
    """view = parse_view_cmd 的结果时：只发指定视图；带分支就临时用这个分支（不改服务清单、不受过期限制）。
    bulk = 站多（超过 MAX_PLAN_SITES 或 `all`）：不逐站发计划，只出一条汇总计划 + 一个确认按钮，确认后合成一轮父 job；
    only_new = `all`：跳过这次版本已经发成功过的站。"""
    ch = STATE["channels"].get(channel)
    names, vbranch = (view[0], view[2]) if view else (None, None)
    used_list = False                     # 有没有从服务清单取分支（取了才做 12 小时过期检查）
    if vbranch:
        comps = [{"key": "%s@@" % n, "name": n, "raw": raw, "expect": vbranch, "group": "", "site": ""}
                 for n, raw in names]
    elif names:
        listed = (ch or {}).get("comps") or []
        comps, missing, idx = [], [], None
        for n, raw in names:
            got = [c for c in listed if c["name"] == n]
            if got:
                comps += got
                used_list = True
                continue
            # 没有分支参数的视图（RebateJob：流水线写死 master）不用写分支，按它固定拉的发（10-21 他要求）
            idx = idx or jenkins_index()
            js = [j for j in idx.values() if j["comp"] == n]
            if js and all(not j["pname"] for j in js):
                comps.append({"key": "%s@@" % n, "name": n, "raw": raw, "expect": "", "group": "", "site": "",
                              "fixed": True})
            else:
                missing.append(raw)
        if missing:
            say(text="当前服务清单里没有 %s，不知道发哪个分支。在后面写上分支：`@jenkins-bot %s %s 分支名`"
                     % ("、".join(missing), " ".join(r for _, r in names), " ".join(app.parse_sites(text))),
                thread_ts=thread)
            return
    else:
        if not ch:
            say(text="这个频道还没记服务清单。先 `@jenkins-bot 服务` 换行贴发布单；"
                     "或者按视图发：`@jenkins-bot web ar107 feature/v3-uat`", thread_ts=thread)
            return
        comps = ch["comps"]
        used_list = True
    sites = app.parse_sites(text) if sites is None else sites
    g = "非中台" if re.search(r"非中台", text) else ("中台" if re.search(r"中台", text) else "")
    if g:
        with _state_lock:
            for s in sites:
                STATE["site_groups"][s] = g
            save_state(STATE)
    # 服务清单一直用最后一次发的，不会自己过期 —— 下次发版忘了重发，就会按上一版的分支发，
    # 而且一切看起来都正常。超过 STALE_SERVICES 没更新就先不给确认按钮，必须重发清单
    # （10-17 他把「沿用」去掉了：每次发版都重发清单）。
    stale = used_list and time.time() - ch.get("at", 0) > STALE_SERVICES
    # 浮动分支（master/uat）的编译能不能复用：按服务清单发的 = 清单记下之后编的才算；临时指定分支的 = 15 分钟内编的
    since = ch.get("at", 0) if used_list else time.time() - PLAN_TTL
    memo = {}                                 # 多个站共用同一个 <服务>-Build 的状态
    jobs = None
    warm = None                               # 今天（亚美 06:00 起）有没有前端发成功过；第一次用到时再查
    parent = None                             # 「全站发布」父 job 在不在跑；第一次用到时再查
    ready, blocked = [], []                   # 多站时汇总「全部确认」用
    skipped = []                              # bulk：(站, 原因) 不进这一轮的
    for s in sites:                           # 一个站一条消息、一组按钮，各确认各的
        if s in RUNNING:                      # 正在发的站：直接给当前进度，不出新计划
            if bulk:
                skipped.append((s, "正在发布中"))
            else:
                say(text=running_status(s), thread_ts=thread)
            continue
        if jobs is None:
            jobs = jenkins_index(force=True)  # 出计划用最新状态：要据此判断「正在构建」
        p = build_plan(s, comps, g, jobs, since=since, memo=memo)
        if p["targets"]:
            if parent is None:
                parent = parent_busy() or ""
            if parent:
                p["head"] += "\n⛔ _%s_" % parent
        if has_pages(p["targets"]):
            if warm is None:
                warm = pages_warm(jobs)
            if not warm[0]:
                with _plans_lock:
                    why = _warm_why(s, PAGES_RUN, warm[1])
                p["head"] += ("\n⛔ _今天（亚美时间 %02d:00 起）还没有前端发成功过，现在别的站正在发第一个前端：等它成功后再点确认_"
                              % WARM_HOUR) if why else \
                    ("\n☝ _今天（亚美时间 %02d:00 起）第一次发前端：先单独发这一个站，前端成功后才能批量_" % WARM_HOUR)
        if vbranch:
            p["head"] += "\n_只发：%s · 临时指定分支 `%s`（不改服务清单）_" % (
                "、".join(_view_name(n) for n, _ in names), vbranch)
            p["adhoc"] = True                 # 看板据此把「清单内的站单独发了别的分支」标 ⚠ 而不是 ❌
        elif names:
            p["head"] += "\n_只发：%s · %s_" % (
                "、".join(_view_name(n) for n, _ in names),
                ("分支取自服务清单（%s 设置）" % fmt_ts(ch["at"])) if used_list else "流水线固定分支，不用指定")
        else:
            p["head"] += "\n_服务清单：%s 设置_" % fmt_ts(ch["at"])
        if stale:
            p["extra"].append("⚠ *服务清单是 %s 设置的（%s前）*  不确定还是不是这次发版的分支。"
                              "请重发 `@jenkins-bot 服务` + 发布单，再 @我 站点编号，我再给确认按钮。"
                              % (fmt_ts(ch["at"]), _ago(ch["at"])))
        pid = uuid.uuid4().hex[:12]
        p.update(at=time.time(), channel=channel, thread=thread, since=since)
        if bulk:
            p.update(quiet=True, ts=None)
            if not p["targets"] or p["extra"]:
                why = (p["extra"] or [l for l in p["lines"] if "❌" in l or "❓" in l] or ["没有可发的 job"])[0]
                skipped.append((s, re.sub(r"[*_`]", "", why).strip("• ")[:120]))
                continue
            with _plans_lock:
                PLANS[pid] = p
            ready.append((pid, p))
            continue
        with _plans_lock:
            PLANS[pid] = p
        r = say(text=plan_text(p), blocks=plan_blocks(p, pid), thread_ts=thread)
        p["ts"] = r.get("ts") if r else None
        if p["targets"] and not p["extra"]:
            ready.append((pid, p))
        else:
            blocked.append(s)
    if bulk:
        return bulk_plan(channel, thread, ready, skipped, say, ch, only_new, stale)
    # 11-30 他要的：一条 @ 发几个站，全部发完在线程末尾汇总一行，不用逐条看各站结论
    if len(ready) >= 2:
        bid = _batch_new(channel, thread, ready, blocked)
        with _plans_lock:
            for _, p in ready:
                p["batch"] = bid
    # 12-24 他定：这次的版本还没在任何站发成功过（没有验证站）→ 不给「全部确认」，先单发一个站
    if len(ready) >= 2:
        try:
            miss, _ = unverified([p for _, p in ready], ch.get("at", 0) if ch else 0)
        except Exception as e:
            miss = ["查不到父 job 发布记录（%s），按没验证处理" % str(getattr(e, "reason", e))[:80]]
        if miss:
            say(text="⛔ *这次的版本还没有验证站，不能批量*（12-24 定：先单发一个站验证）\n• %s\n"
                     "① 先点上面 *%s* 的「确认发布」单独发一个\n② 它发成功后，再点其它站的确认，或重新 `@jenkins-bot %s` 批量发"
                     "（计划 15 分钟内有效）\n_验证站没发完时点别的站会被拦下_"
                     % ("\n• ".join(miss), ready[0][1]["site"], " ".join(p["site"] for _, p in ready[1:])),
                thread_ts=thread)
            return
    # 12-07 每天第一个前端单发：今天还没前端发成功过、又有 ≥2 个站要发前端 → 不给「全部确认」
    pages_ready = [p["site"] for _, p in ready if has_pages(p["targets"])]
    if len(ready) >= 2 and len(pages_ready) >= 2 and warm is not None and not warm[0]:
        say(text="⛔ *今天（亚美时间 %02d:00 起）还没有前端发成功过，这次不能批量*（小灰：每天第一次发前端批量发会让 "
                 "k8s 出口流量丢包，影响线上）\n① 先点上面 *%s* 的「确认发布」单独发一个\n"
                 "② 等它前端（H5Web）发布成功，再点其它站的确认，或重新 `@jenkins-bot %s` 批量发（计划 15 分钟内有效）\n"
                 "_第一个没发完时点别的站会被拦下；不含前端的计划不受影响_"
                 % (WARM_HOUR, pages_ready[0], " ".join(pages_ready[1:])), thread_ts=thread)
        return
    # 11-13 他要的：一条消息多个站（如 web-pages 重发几个站）一个个点太慢 → 末尾给「全部确认」
    if len(ready) >= 2:
        lines = ["*%d 个站的计划都没问题，可以一起确认*" % len(ready)]
        for _, p in ready:
            lines += _confirm_all_lines(p)
        if blocked:
            lines.append("_不含 %s（计划里有 ❓/⚠ 或没有可发的 job，单独处理）_" % "、".join(blocked))
        val = ",".join("%s:%s" % (pid, p["site"]) for pid, p in ready)   # 带站点名：已单独点过的也能说清是哪个站
        detail = "\n".join("%s：%d 个 job" % (p["site"], len(p["targets"])) for _, p in ready)
        blocks = _sections("\n".join(lines)) + [{"type": "actions", "elements": [
            {"type": "button", "action_id": "confirm_all", "style": "primary", "value": val,
             "text": {"type": "plain_text", "text": "全部确认发布（%d 个站）" % len(ready)},
             "confirm": {"title": {"type": "plain_text", "text": "全部确认发布"},
                         "text": {"type": "mrkdwn", "text": "一起触发这 %d 个站？\n%s" % (len(ready), detail)},
                         "confirm": {"type": "plain_text", "text": "全部发布"},
                         "deny": {"type": "plain_text", "text": "再看看"}}},
            {"type": "button", "action_id": "cancel_all", "value": val,
             "text": {"type": "plain_text", "text": "全部取消"}}]},
            {"type": "context", "elements": [{"type": "mrkdwn",
             "text": "上面每个站的按钮也还能单独点；点过的站不会被重复触发。15 分钟内有效。"}]}]
        say(text="\n".join(lines), blocks=blocks, thread_ts=thread)


# ---------------------------------------------------------------- 批量（12-24）：一条汇总计划 → 一轮父 job
BULKS = {}                      # 汇总计划 id -> {"pids", "at", "channel", "thread", "sites"}


def _site_done(p, have, memo):
    """这个站这次的版本是不是都已经发成功过（`all` 跳过它）。have = deployed_map()[站]。"""
    needs = plan_needs(p, memo)
    if not needs:
        return False
    for svc, no in needs:
        if svc == "H5Web":
            br = next((t["value"] for t in p["targets"] if t.get("psvc") == "H5Web"), "")
            if not any(k == "H5Web" and app.ref_matches(v, br) for k, v in have):
                return False
        elif no is None or (svc, no) not in have:
            return False
    return True


def bulk_plan(channel, thread, ready, skipped, say, ch, only_new, stale):
    """站多（`all` 或超过 MAX_PLAN_SITES 个）：一条汇总计划 + 一个确认按钮，不逐站刷屏。"""
    since_h5 = (ch or {}).get("at", 0)
    done = []
    if only_new and ready:
        try:
            dep = deployed_map(since_h5)
        except Exception as e:
            log.warning("deployed_map: %s", e)
            dep = {}
        memo, keep = {}, []
        for pid, p in ready:
            if _site_done(p, dep.get(p["site"], set()), memo):
                done.append(p["site"])
                with _plans_lock:
                    PLANS.pop(pid, None)
            else:
                keep.append((pid, p))
        ready = keep
    tail = []
    if done:
        tail.append("✔ 已发过这次版本，跳过 %d 个站：%s" % (len(done), " ".join(done)))
    if skipped:
        tail.append("⏭ 不在这一轮 %d 个站：" % len(skipped) + "；".join("%s %s" % x for x in skipped[:25]) +
                    ("……还有 %d 个" % (len(skipped) - 25) if len(skipped) > 25 else ""))
    if not ready:
        say(text="没有要发的站。\n" + "\n".join(tail), thread_ts=thread)
        return
    plans = [p for _, p in ready]
    lines = ["*批量发布 %d 个站*%s　_服务清单：%s 设置_" % (
        len(ready), "（`all`：站点清单里还没发这次版本的站）" if only_new else "", fmt_ts(since_h5) if since_h5 else "?")]
    svc, stat = {}, {}                         # (视图, 版本) -> 站 / 编译状态
    for p in plans:
        for t in p["targets"]:
            view = "后台 Admin" if t["which"] == ADMIN else t["view"]
            ver = t.get("admin_ver") or t["value"]
            svc.setdefault((view, ver), set()).add(p["site"])
            if (view, ver) not in stat:
                if t["which"] == ADMIN:
                    stat[(view, ver)] = admin_status(ver)
                elif t.get("fast"):
                    stat[(view, ver)] = svc_build_status(t["fast"], ver, t.get("since") or 0)
    for (view, ver), ss in sorted(svc.items()):
        lines.append("• *%s* `%s` → %d 个站%s" % (view, ver, len(ss), "" if len(ss) == len(ready) else "：" + " ".join(sorted(ss))))
        if (view, ver) in stat:
            st, note, _ = stat[(view, ver)]
            lines.append("　　%s %s" % ({"ready": "✓", "wait": "⏳", "build": "①"}.get(st, "❌"), note))
    h5s = sorted({t["value"] for p in plans for t in p["targets"] if t.get("psvc") == "H5Web"})
    if len(h5s) > 1:
        lines.append("_H5Web 分支不同（%s）：父 job 一轮只能填一个 H5_BRANCH，会按分支分 %d 轮接着发_" % (
            " / ".join("`%s`" % x for x in h5s), len(h5s)))
    lines.append("_走 Jenkins「%s」：一轮勾全部站，先 DRY_RUN 打印比对（个别站有问题剔掉再 DRY），对上了真发；"
                 "并发 %s / Admin %s / H5 %s，ON_FAIL=%s_" % (PARENT_JOB, PARENT_PARAMS["CONCURRENCY"],
                                                       PARENT_PARAMS["ADMIN_CONCURRENCY"], PARENT_PARAMS["H5_CONCURRENCY"],
                                                       PARENT_PARAMS["ON_FAIL"]))
    ok = True
    try:
        miss, where = unverified(plans, since_h5)
    except Exception as e:
        miss, where = ["查不到父 job 发布记录（%s），按没验证处理" % str(getattr(e, "reason", e))[:80]], []
    if miss:
        ok = False
        lines.append("⛔ *还没有验证站，不能批量*（12-24 定）：\n　　• %s\n　先单发一个站：`@jenkins-bot %s`，成功后再 `@jenkins-bot all`"
                     % ("\n　　• ".join(miss), plans[0]["site"].lower()))
    else:
        lines.append("✅ 验证站：%s 已发成功过这次的版本" % ("、".join(where) or "有"))
    busy = parent_busy()
    if busy:
        lines.append("⛔ _%s_" % busy)
    if stale:
        ok = False
        lines.append("⚠ *服务清单是 %s 设置的（%s前）*，请重发 `@jenkins-bot 服务` + 发布单" % (fmt_ts(since_h5), _ago(since_h5)))
    lines += tail
    bid_b = _batch_new(channel, thread, ready, [x[0] for x in skipped])
    with _plans_lock:
        for _, p in ready:
            p["batch"] = bid_b
    text = "\n".join(lines)
    blocks = _sections(text)
    if ok:
        bid = uuid.uuid4().hex[:10]
        with _plans_lock:
            BULKS[bid] = {"pids": [pid for pid, _ in ready], "at": time.time(), "channel": channel, "thread": thread,
                          "sites": [p["site"] for p in plans], "text": text}
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "action_id": "confirm_round", "style": "primary", "value": bid,
             "text": {"type": "plain_text", "text": "确认发布（%d 个站）" % len(ready)},
             "confirm": {"title": {"type": "plain_text", "text": "批量发布"},
                         "text": {"type": "mrkdwn", "text": "一轮父 job 发这 %d 个站？" % len(ready)},
                         "confirm": {"type": "plain_text", "text": "发布"},
                         "deny": {"type": "plain_text", "text": "再看看"}}},
            {"type": "button", "action_id": "cancel_round", "value": bid,
             "text": {"type": "plain_text", "text": "取消"}}]})
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "15 分钟内有效，点一次就失效。"}]})
    say(text=text, blocks=blocks, thread_ts=thread)


def _round_progress(client, channel, ts, head):
    """批量的汇总消息原地刷新：父 job 构建描述里的「已发完的站（n/N）」「没发完的站」。"""
    def upd(pnum, pb):
        desc = pb.get("description") or ""
        keep = [ln for ln in desc.splitlines() if ln.startswith(("已发完的站", "没发完的站"))]
        text = "%s\n父 job <%s|#%s> %s\n%s" % (head, pb.get("url") or _parent_url(pnum), pnum,
                                              "发布结束（%s）" % pb.get("result") if pb.get("result") else "真实发布中…",
                                              "\n".join(keep))
        client.chat_update(channel=channel, ts=ts, text=text, blocks=_sections(text))
    return upd


def round_drop(rid, site):
    with _rounds_lock:
        r = ROUNDS.get(rid)
        if not r or r["started"]:
            return
        r["expect"].discard(site)
        go = not r["expect"]
    if go:
        _round_go(rid)


def start_round(pids, user, ch, client, thread, msg_ts=None, head=""):
    """多份计划合成一轮父 job。闸门：计划有效 + 有验证站 + 父 job 没被别人占 + 今天第一个前端已发过（含前端时）。
    返回 (开始的站, 没开始的原因)。"""
    with _plans_lock:
        live = [(pid, PLANS.get(pid)) for pid in pids]
    live = [(pid, p) for pid, p in live if p and time.time() - p["at"] <= PLAN_TTL]
    if not live:
        return [], ["计划已失效（超过 15 分钟、已确认过、或机器人重启过），请重新 @jenkins-bot"]
    plans = [p for _, p in live]
    try:
        miss, _ = unverified(plans, min(p.get("since") or 0 for p in plans))
    except Exception as e:
        miss = ["查不到父 job 发布记录（%s），按没验证处理" % str(getattr(e, "reason", e))[:80]]
    if miss:
        return [], ["⛔ 没发：这次的版本还没有验证站（%s）。先单独发一个站（`@jenkins-bot arNNN`），成功后再批量" % "；".join(miss)]
    busy = parent_busy()
    if busy:
        return [], ["⛔ 没发：" + busy]
    if any(has_pages(p["targets"]) for p in plans):
        warm = pages_warm()
        if not warm[0]:
            return [], ["⛔ 没发：今天（亚美时间 %02d:00 起）还没有前端发成功过，先单发一个站的前端" % WARM_HOUR]

    def post(text):
        try:
            client.chat_postMessage(channel=ch, thread_ts=thread, text=text)
        except Exception as e:
            log.warning("round post: %s", e)
    progress = _round_progress(client, ch, msg_ts, head) if msg_ts else None
    rid = round_new([p["site"] for p in plans], post, user, progress)
    started, failed = [], []
    for pid, p in live:
        why = _start_plan(pid, user, ch, client, in_round=rid)
        if why:
            failed.append(why)
            round_drop(rid, p["site"])
        else:
            started.append(p["site"])
    return started, failed


# ---------------------------------------------------------------- 一条 @ 多个站：全部发完汇总一行
BATCH_KEEP = 2 * 86400          # 批次记录留 2 天（重发后还能更新汇总），过期的出新批次时顺手清掉


def _batch_new(channel, thread, ready, blocked):
    """ready = [(pid, plan)]：有确认按钮的站才算批次成员（没按钮的点不了，等它只会卡住汇总）。"""
    bid = uuid.uuid4().hex[:10]
    now = time.time()
    with _state_lock:
        bs = STATE.setdefault("batches", {})
        for k in [k for k, v in bs.items() if now - v.get("at", 0) > BATCH_KEEP]:
            bs.pop(k)
        bs[bid] = {"sites": [p["site"] for _, p in ready], "pids": {p["site"]: pid for pid, p in ready},
                   "blocked": list(blocked), "channel": channel, "thread": thread, "at": now,
                   "res": {}, "sig": ""}
        save_state(STATE)
    return bid


def batch_mark(bid, site, res, client, note="", fail="", rp=None):
    """某站结束：res = ok 全部成功 / bad 有失败或发错 / cancel 点了取消。记下后看整批是不是都结束了。
    出错也不影响发版本身：汇总只是附加的一行。"""
    if not bid:
        return
    try:
        with _state_lock:
            b = (STATE.get("batches") or {}).get(bid)
            if not b or site not in b["sites"]:
                return
            b["res"][site] = {"r": res, "note": note, "fail": fail, "rp": rp}
            save_state(STATE)
        batch_check(bid, client)
    except Exception:
        log.exception("batch_mark %s %s", bid, site)


def batch_check(bid, client):
    """成员都有了结果（或计划过期/没确认）→ 线程末尾发一行汇总。
    同一份结果只发一次（两个站同时结束也只发一条）；重发后结果变了再发一条「重发后更新」。"""
    with _plans_lock:
        running, plans = set(RUNNING), dict(PLANS)
    now = time.time()
    with _state_lock:
        b = (STATE.get("batches") or {}).get(bid)
        if not b:
            return
        res, idle = b["res"], []
        for s in b["sites"]:
            if s in running:
                return                                   # 还有站在发（含重发中）
            if s not in res:
                pp = plans.get(b["pids"].get(s))
                if pp and now - pp["at"] <= PLAN_TTL:
                    # 还有站的确认按钮有效、没点：等它。它要是一直不点，过期时没有任何事件会再叫我 → 定个时到点再查
                    due = pp["at"] + PLAN_TTL + 5
                    if res and b.get("recheck_at") != due:
                        b["recheck_at"] = due
                        tm = threading.Timer(max(1, due - now), batch_check, args=(bid, client))
                        tm.daemon = True
                        tm.start()
                    return
                idle.append(s)                           # 没点确认、计划已失效
        if not any(v["r"] in ("ok", "bad") for v in res.values()):
            return                                       # 一个站都没真发（全取消/全过期）就不发
        sig = json.dumps([res, idle], sort_keys=True, ensure_ascii=False)
        if sig == b.get("sig"):
            return
        again = bool(b.get("sig"))
        b["sig"] = sig
        save_state(STATE)
        sites, channel, thread, blocked = list(b["sites"]), b["channel"], b["thread"], b.get("blocked") or []
    text = batch_text(sites, res, idle, blocked, again)
    blocks = _sections(text)
    with _plans_lock:
        rps = [res[s]["rp"] for s in sites if (res.get(s) or {}).get("r") == "bad" and res[s].get("rp") in PLANS]
    if rps and len(rps) >= 2:
        # 多个站失败：一个按钮把它们合成一轮父 job 重发（各站结论下面的单站按钮照样能点；点过的站不会重复触发）
        blocks.append({"type": "actions", "elements": [{
            "type": "button", "action_id": "retry_batch", "style": "danger", "value": ",".join(rps),
            "text": {"type": "plain_text", "text": "重发失败的（%d 个站）" % len(rps)},
            "confirm": {"title": {"type": "plain_text", "text": "重发失败的站"},
                        "text": {"type": "mrkdwn", "text": "把这 %d 个站合成一轮父 job 重发？" % len(rps)},
                        "confirm": {"type": "plain_text", "text": "重发"},
                        "deny": {"type": "plain_text", "text": "再看看"}}}]})
    client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks)


def batch_text(sites, res, idle, blocked, again=False):
    ok = [s for s in sites if (res.get(s) or {}).get("r") == "ok"]
    bad = [s for s in sites if (res.get(s) or {}).get("r") == "bad"]
    cancel = [s for s in sites if (res.get(s) or {}).get("r") == "cancel"] + list(idle)
    names = " ".join(sites) if len(sites) <= 10 else "%d 个站" % len(sites)
    pre = "（重发后更新）" if again else ""
    if len(ok) == len(sites):
        lines = ["🎉 *%s 部署更新完成*  %d/%d 站全部发布成功%s" % (names, len(ok), len(sites), pre)]
    else:
        lines = ["⚠ *%s 批量发版结束*  没有全部成功%s" % (names, pre)]
        if ok:
            lines.append("✅ 成功 %d：%s" % (len(ok), "、".join(ok)))
        if bad:
            lines.append("❌ 有失败/发错 %d：%s" % (len(bad), "、".join(bad)))
            fails = [(s, res[s].get("fail")) for s in bad if res[s].get("fail")]
            for s, f in fails[:40]:
                lines.append("　　%s：%s" % (s, f))
            if len(fails) > 40:
                lines.append("　　……还有 %d 个站，看 Jenkins 父 job 日志" % (len(fails) - 40))
        if cancel:
            lines.append("⏹ 取消或没确认 %d：%s　没有触发" % (len(cancel), "、".join(cancel)))
    notes = ["%s%s" % (s, res[s]["note"]) for s in sites if (res.get(s) or {}).get("note")]
    if notes:
        lines.append("ℹ 成功但有检查没查成（❓）：%s　要手动看一眼" % "；".join(notes))
    if blocked:
        lines.append("_不含 %s（计划有问题没给确认按钮）_" % "、".join(blocked))
    return "\n".join(lines)


def _unchecked_note(targets, probe):
    """结论是成功、但前端/后台检查没查成（❓）的，汇总里提一句，别让「全部成功」盖住。"""
    bits = []
    n = len([t for t in targets if (t.get("fe") or {}).get("verdict") == "unknown"])
    if n:
        bits.append("前端 %d 个" % n)
    if probe and probe[0] in ("unknown", "unavailable"):
        bits.append("后台")
    return ("（%s没查成）" % "、".join(bits)) if bits else ""


def _same_tag(t):
    """和上次实际发的分支比：✅ 同上次 / ↔ 换分支 / 上次无记录。"""
    if t["which"] == ADMIN:
        return "后台包 `%s`" % (t.get("admin_ver") or "?")
    if t.get("same"):
        return "✅ 和上次一致"
    if t.get("last") and not branch_switch(t["last"], t["value"]):
        return "⬆ 升版本  上次 `%s`" % t["last"]
    if t.get("last"):
        return "↔ *换分支*  上次 `%s`" % t["last"]
    return "❔ 上次分支没记录"


def _confirm_all_lines(p):
    """11-17 他要的：全部确认汇总里每站标出分支 + 是否和上次发版一致。
    一站一个 job（或多个 job 同分支且都一致）一行写完；否则每个 job 一行。"""
    ts = p["targets"]
    head = "• %s %s" % (p["site"], p.get("disp", ""))
    ar = [t for t in ts if t["which"] != ADMIN]
    if len(ts) == 1 or (ar and len(ar) == len(ts) and len({t["value"] for t in ar}) == 1
                        and all(t.get("same") for t in ar)):
        t = ts[0]
        if t["which"] == ADMIN:
            return ["%s　%s" % (head, _same_tag(t))]
        name = t["view"] if len(ts) == 1 else "%d 个 job" % len(ts)
        return ["%s　%s `%s`　%s" % (head, name, t["value"], _same_tag(t))]
    out = ["%s　%d 个 job" % (head, len(ts))]
    for t in ts:
        if t["which"] == ADMIN:
            out.append("　　后台 Admin　%s" % _same_tag(t))
        else:
            out.append("　　%s `%s`　%s" % (t["view"], t["value"], _same_tag(t)))
    return out


# ---------------------------------------------------------------- 发布
def _verdict(t):
    """单个 job 的最终结论：(图标, 文字, 类别 ok/bad/wrong/skip)"""
    st = t.get("state")
    if st == "skip":
        return "⏭", "跳过：" + t.get("why", ""), "skip"
    if st == "trigger_err":
        return "❌", "触发失败：" + t.get("why", ""), "bad"
    if st == "admin_err":
        return "❌", "没发：" + t.get("why", ""), "bad"
    if st == "cancelled":
        return "❌", "在队列里被取消", "bad"
    if st == "timeout":
        return "⏱", "超时仍未结束（#%s）" % t.get("num", "?"), "bad"
    b = t.get("build") or {}
    res = b.get("result") or ""
    if res != "SUCCESS":
        return "❌", "构建%s" % {"FAILURE": "失败", "ABORTED": "被中止", "UNSTABLE": "不稳定（多半是 SSH 推送失败）"}.get(
            res, res or "失败"), "bad"
    if t.get("fast"):
        # Fast job 自己不拉代码：拷的那次编译查不到 = 版本没核对，不能当成功
        if t.get("art_err") or not b.get("art"):
            return "⚠", "构建成功但版本没核对成：%s" % (t.get("art_err") or "不知道拷的哪次编译"), "wrong"
        if t.get("bno") and str(b["art"]) != str(t["bno"]):
            return "⚠", "发错包：应拷 %s #%s，实际拷了 #%s" % (t["fast"], t["bno"], b["art"]), "wrong"
    if t["value"]:
        # 比 Git 实际拉到的（got），不比参数（want）—— 参数是我们自己传的，比它永远相等，等于没核对
        got, want = b.get("got"), b.get("want")
        if got and not app.ref_matches(got, t["value"]):
            return "⚠", "发错：应为 `%s`，Git 实际拉到 `%s`" % (t["value"], got), "wrong"
        if not got and want and not app.ref_matches(want, t["value"]):
            return "⚠", "发错：实际参数 `%s`，应为 `%s`" % (want, t["value"]), "wrong"
    if t.get("probe_bad"):
        return "❌", "部署成功但后台打不开：%s" % t["probe_bad"], "bad"
    if t.get("fe_bad"):
        return "❌", "部署成功但页面会加载失败，见上面 🌐 前端", "bad"
    if t.get("admin_note"):
        return "✅", "成功（%s）" % t["admin_note"], "ok"
    if t.get("fast"):
        return "✅", "成功 %s（%s #%s）" % (b.get("sha") or "", t["fast"], b.get("art")), "ok"
    return "✅", "成功 %s" % (b.get("sha") or ""), "ok"


def _line(t):
    link = t.get("url")
    num = ("<%s|#%s>" % (link, t["num"])) if link and t.get("num") else ("#%s" % t["num"] if t.get("num") else "")
    st = t.get("state")
    if st == "wait_admin":
        return "⏸ *%s* `%s` 等打包：%s" % (t["view"], t["job"], t.get("why") or "检查 build_admin…")
    if st == "wait_build":
        return "⏸ *%s* `%s` 等编译：%s" % (t["view"], t["job"], t.get("why") or "检查 %s…" % t.get("fast"))
    if st == "wait_parent":
        pn = (" <%s|#%s>" % (_parent_url(t["parent_num"]), t["parent_num"])) if t.get("parent_num") else ""
        return "⏸ *%s* `%s` 父 job%s：%s" % (t["view"], t["job"], pn, t.get("why") or "检查编译…")
    if st in ("queued", "triggering", "retry_req"):
        return "⏸ *%s* `%s` %s排队中…" % (t["view"], t["job"], "重发 " if t.get("retried") else "")
    if st == "running":
        return "⏳ *%s* `%s` %s 构建中…" % (t["view"], t["job"], num)
    ico, txt, _ = _verdict(t)
    dur = (" %ss" % t["build"]["dur"]) if t.get("build") and t["build"].get("dur") else ""
    return "%s *%s* `%s` %s %s%s" % (ico, t["view"], t["job"], num, txt, dur)


def _persist(p, user, started, targets):
    """正在发布的站点写进状态文件：①部署前据此判断能不能重启 ②重启后据此接着跟踪。"""
    with _state_lock:
        STATE.setdefault("running", {})[p["site"]] = {
            "site": p["site"], "disp": p.get("disp", ""), "channel": p["channel"], "ts": p.get("ts"),
            "thread": p.get("thread"), "user": user, "started": started, "targets": targets,
            "adhoc": bool(p.get("adhoc")), "batch": p.get("batch"), "quiet": bool(p.get("quiet"))}
        save_state(STATE)


def _unpersist(site):
    with _state_lock:
        if STATE.get("running", {}).pop(site, None) is not None:
            save_state(STATE)


def _build_after(t, since):
    """这个 job 在 since 之后开始的最近一次构建号（重启后找回「已触发但没记下构建号」的那次）。"""
    try:
        lb = jget(t["which"], "/job/%s/api/json" % q(t["job"]) + app._q("lastBuild[number,timestamp,url]"))
        b = lb.get("lastBuild") or {}
        if (b.get("timestamp") or 0) / 1000.0 >= since - 5:
            return b.get("number"), b.get("url", "")
    except Exception as e:
        log.warning("build_after %s: %s", t["job"], e)
    return None, ""


def _end_ts(t):
    b = t.get("build") or {}
    return (b.get("ts") or 0) + (b.get("dur") or 0)


def _retryable(t):
    """哪些值得一键重发：构建失败/被中止、触发失败、在队列被取消、后台没发成。
    不含：发错（重发大概率还是错，要先查原因）、超时（可能还在跑，重发会叠一次）、跳过（本来就在构建）。"""
    st = t.get("state")
    if st in ("trigger_err", "cancelled", "admin_err"):
        return True
    return st == "done" and ((t.get("build") or {}).get("result") != "SUCCESS" or bool(t.get("probe_bad")))


def admin_probe(site):
    """发完访问本站后台地址。返回 (状态, 每个地址的结果, 出错原因)。
    状态：ok 全部正常 / bad 有地址崩了或打不开 / unknown 被拦、看不出 / none 清单里没这个站 / unavailable 探测程序连不上。
    不正常的隔 PROBE_GAP 秒再试，最多 PROBE_TRIES 次（IIS 刚换包第一次请求可能慢或 503）。"""
    if not ADMIN_PROBE:
        return "unavailable", [], "检测已关闭（BOT_ADMIN_PROBE 为空）"
    last = ("unknown", [], "")
    for i in range(PROBE_TRIES):
        try:
            with urllib.request.urlopen(ADMIN_PROBE.rstrip("/") + "/check?site=" + q(site), timeout=150) as r:
                d = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            return "unavailable", [], str(getattr(e, "reason", e))[:150]
        res = d.get("results") or []
        if not res:
            return "none", [], ""
        vs = {x.get("verdict") for x in res}
        last = ("bad" if "bad" in vs else "unknown" if "unknown" in vs else "ok", res, "")
        if last[0] == "ok":
            break
        if i < PROBE_TRIES - 1:
            time.sleep(PROBE_GAP)
    return last


def probe_lines(site, probe, has_admin):
    """结论里「后台检查」那几行。"""
    if not probe:
        return []
    st, res, err = probe
    if st == "unavailable":
        return ["🌐 *后台检查做不了* ：探测程序连不上（Logan 电脑上的 AdminProbeTunnel 没在跑或隧道断了：%s）"
                "，请手动打开 %s 后台看一眼" % (err, site)]
    if st == "none":
        return ["🌐 后台检查：清单里没有 %s 的后台地址，没检查（在 admin_urls.csv 里补上）" % site]
    ico = {"ok": "✅", "bad": "❌", "unknown": "❓"}
    out = []
    for x in res:
        out.append("🌐 后台 %s %s  %s" % (ico.get(x.get("verdict"), "❓"), x.get("why", ""), x.get("url", "")))
    if st == "bad":
        out.append("   ↳ 隔 %d 秒重试了 %d 次仍不正常。%s" % (
            PROBE_GAP, PROBE_TRIES, "Admin 已标成失败，可以点下面的重发" if has_admin
            else "这次没发 Admin，后台可能本来就有问题，请手动看"))
    elif st == "unknown":
        out.append("   ↳ 看不出好坏，请手动打开确认")
    return out


def pages_probe(t):
    """Web-Pages job 发完：从本次和之前成功构建的日志里取部署地址，交给 pages_check。
    结果写 t["fe"]；本次新增问题 → t["fe_bad"]（判 ❌，不进重发：同样代码重发还是坏的，要修代码或回滚）。"""
    txt = console_text(t["which"], t["job"], t["num"])
    url = pages_check.deploy_url(txt)
    if not url:
        low = (txt or "").lower()
        if "wrangler" not in low and "pages.dev" not in low:
            # 11-30 他定：没推到 CF Pages 的（如 nginx-高防 走 SSH 传高防机）不查、结论里也不显示
            t["fe_skip"] = True
            return
        # 推了 CF Pages 却没取到地址才是真异常，照旧 ❓ 提示
        t["fe"] = {"verdict": "unknown", "why": "构建日志里没找到部署地址（Deployment complete 那行）"}
        return
    prev = []        # [(构建号, 部署地址)] 新→旧
    try:
        bl = jget(t["which"], "/job/%s/api/json" % q(t["job"]) + app._q("builds[number,result]{0,12}"))
        for b in bl.get("builds") or []:
            if b.get("number", 0) < t["num"] and b.get("result") == "SUCCESS" and len(prev) < 5:
                u = pages_check.deploy_url(console_text(t["which"], t["job"], b["number"]))
                if u:
                    prev.append((b["number"], u))
    except Exception as e:
        log.warning("pages prev builds %s: %s", t["job"], e)
    # Jenkins 只留最近几次构建（AR064 只留 3 次），回滚目标再从机器人自己记的「检查通过」里补
    try:
        with open(RELEASE_LOG, encoding="utf-8") as f:
            oks = [json.loads(ln) for ln in f if '"pages_check"' in ln and t["job"] in ln]
        for e in reversed(oks):
            if e.get("job") == t["job"] and e.get("verdict") == "ok" and e.get("url") and \
                    e.get("num") != t["num"] and e["url"] not in [u for _, u in prev]:
                prev.append((e.get("num"), e["url"]))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("pages history %s: %s", t["job"], e)
    r = pages_check.run(url, [u for _, u in prev])
    if r.get("live") is False:
        # 主地址偶尔比部署地址晚几秒切过去，再看一次
        time.sleep(15)
        a = pages_check.check_entries(pages_check.project_alias(url))
        c = pages_check.check_entries(url)
        r["live"] = (set(a) == set(c)) if a is not None and c is not None else None
    r["baseline_num"] = next((n for n, u in prev if u == r.get("baseline")), None)
    t["fe"] = r
    if r["verdict"] == "bad":
        allp = r["new"] + r["known"]
        t["fe_bad"] = allp[0] + (" 等 %d 个" % len(allp) if len(allp) > 1 else "")


def fe_lines(targets):
    """结论里「前端检查」那几行。"""
    out = []
    many = len([t for t in targets if t.get("fe")]) > 1      # AR013 这种一站两个 Pages 才写 job 名
    for t in targets:
        r = t.get("fe")
        if not r:
            continue
        # 11-14 他定：和后台那行同一格式「🌐 后台 ✅ xx  链接」→「🌐 前端 ✅ 访问页正常  Pages 链接」
        name = ("（%s）" % t["job"]) if many else ""
        v = r.get("verdict")
        url = r.get("url") or ""
        if v == "unknown":
            out.append("🌐 前端%s ❓ 没查成：%s，请手动打开看一眼  %s" % (name, r.get("why", ""), url))
        elif v == "ok":
            out.append("🌐 前端%s ✅ 访问页正常%s  %s" % (
                name, "" if r.get("live") is not False else "（⚠ 线上还不是这一版）", url))
        else:
            # 他嫌啰嗦（11-14）：一行结论 + 一行问题 + 一行回滚，明细只留第一条
            out.append("🌐 前端%s ❌ 打开会黑屏/白屏  %s" % (name, url))
            out.append("   ↳ %s%s" % (_short_problem((r["new"] + r["known"])[0]),
                                       "" if r["new"] else "（上一版就有）"))
            if r.get("baseline"):
                out.append("   ↳ 可回滚到 #%s %s" % (r.get("baseline_num") or "?", r["baseline"]))
    return out


def _short_problem(x):
    """引用没打包进去:"@/assets/.../headerMessage.png" 在 js/okwinHome2-C7B5Vv8A.js → okwinHome2 引用的 headerMessage.png 没打包进去"""
    m = re.match(r'引用没打包进去:"([^"]+)" 在 (?:js/)?([^/]+?)(?:-[A-Za-z0-9_\-]{8})?\.js$', x)
    if m:
        return "%s 引用的 %s 没打包进去" % (m.group(2), m.group(1).rsplit("/", 1)[-1])
    m = re.match(r"(缺文件\(HTTP \d+\)|文件不存在\(返回的是 [^)]*\)):(\S+)", x)
    if m:
        return "%s 缺失" % m.group(2).rsplit("/", 1)[-1]
    return x


def retry_blocks(rp, pid):
    names = "、".join(t["view"] for t in rp["targets"])
    return [{"type": "actions", "elements": [
                {"type": "button", "action_id": "confirm", "style": "primary", "value": pid,
                 "text": {"type": "plain_text", "text": "重发失败的 %d 个" % len(rp["targets"])},
                 "confirm": {"title": {"type": "plain_text", "text": "重发"},
                             "text": {"type": "mrkdwn", "text": "重新触发 *%s* 的：%s？" % (rp["site"], names)},
                             "confirm": {"type": "plain_text", "text": "重发"},
                             "deny": {"type": "plain_text", "text": "先不"}}},
                {"type": "button", "action_id": "cancel", "value": pid,
                 "text": {"type": "plain_text", "text": "不重发"}}]},
            {"type": "context", "elements": [{"type": "mrkdwn",
             "text": "参数和刚才一样；15 分钟内有效。先看上面的日志确认原因再点。"}]}]


def retry_one_blocks(pid, site, t):
    """11-14 他要的：失败了马上给按钮，不用等同站其它 job 全部跑完。只重发这一个 job。"""
    return [{"type": "actions", "elements": [
                {"type": "button", "action_id": "retry_one", "style": "primary", "value": pid,
                 "text": {"type": "plain_text", "text": "重发 %s" % t["view"]},
                 "confirm": {"title": {"type": "plain_text", "text": "重发"},
                             "text": {"type": "mrkdwn", "text": "重新触发 *%s* 的 `%s`？参数和刚才一样" % (site, t["job"])},
                             "confirm": {"type": "plain_text", "text": "重发"},
                             "deny": {"type": "plain_text", "text": "先不"}}}]},
            {"type": "context", "elements": [{"type": "mrkdwn",
             "text": "同站其它 job 还在跑，不用等它们；15 分钟内有效。不点也行，全站发完的结论下面还会有「重发失败的」按钮。"}]}]


def _early_fail(t):
    """跟踪中就能判定失败、值得马上给重发按钮的 job（后台那套另有打包流程，留到结论里统一处理）。"""
    if t["which"] == ADMIN:
        return False
    st = t.get("state")
    return st in ("trigger_err", "cancelled") or (
        st == "done" and (t.get("build") or {}).get("result") not in (None, "SUCCESS"))


def summary_text(site, disp, targets, user, started, probe=None):
    """发完后的结论：像 release 机器人那样一张表列出本次每个服务的实际分支，问题项再单独列链接。"""
    cats = {}
    for t in targets:
        cats.setdefault(_verdict(t)[2], []).append(t)
    n_ok, n_bad, n_wrong, n_skip = (len(cats.get(k, [])) for k in ("ok", "bad", "wrong", "skip"))
    if n_ok == len(targets):
        # 注意：Slack 粗体的右 * 后面必须是空格/行尾，紧跟中文标点（，：（）就不认，会原样显示星号
        title = "✅ *%s %s 全部发布成功 %d/%d*  分支已逐个核对" % (site, disp, n_ok, len(targets))
    else:
        title = "*%s %s 发布结果*  ✅ 成功 %d　❌ 失败 %d　⚠ 发错 %d　⏭ 跳过 %d" % (
            site, disp, n_ok, n_bad, n_wrong, n_skip)
    rows = []
    for t in targets:
        ico, _, _ = _verdict(t)
        b = t.get("build") or {}
        # 表里写 Git 实际拉到的分支（核对用的就是它）；后台部署 job 自己不拉代码，写它装的包版本
        br = t.get("admin_ver") or b.get("got") or b.get("want") or t.get("value") or "—"
        name = "Admin" if t["which"] == ADMIN else t["view"]
        if len([x for x in targets if x["view"] == t["view"]]) > 1:   # 一站多 job（AR013 的两个 Pages）
            name += "(" + t["job"].split("-")[-1] + ")"
        rows.append("%s %-16s %-20s %-6s %-12s %s" % (
            ico, name, br, ("#%s" % t["num"]) if t.get("num") else "—",
            fmt_ts(_end_ts(t)) if t.get("build") else "—", b.get("sha") or ""))
    lines = [title, "```" + "\n".join(rows) + "```"]
    lines += probe_lines(site, probe, any(t["which"] == ADMIN for t in targets))
    lines += fe_lines(targets)
    for k in ("bad", "wrong", "skip"):
        lines += [_line(t) for t in cats.get(k, [])]
    lines.append("用时 %d 分钟（%s 起）。可以接着 @我 下一个站。" % (
(time.time() - started) // 60, fmt_ts(started)))
    return "\n".join(lines)


def run_release(p, user, client, resume=None):
    """resume 不为空 = 机器人重启后接着跟踪（resume 是持久化的那份记录）。"""
    site, channel = p["site"], p["channel"]
    if resume:
        targets, started = resume["targets"], resume["started"]
    else:
        targets, started = [dict(t) for t in p["targets"]], time.time()
    outcome = ["bad", "发布过程出错"]          # 批量汇总用；正常走完会改成真实结论

    def render(final=False):
        head = "*%s %s* %s（%s 确认）" % (site, p.get("disp", ""), "发布结束" if final else "发布中",
                                       fmt_ts(started))
        body = "\n".join([head] + [_line(t) for t in targets])
        if not final:
            _persist(p, user, started, targets)
        if not p.get("ts"):
            return                       # 批量（quiet）：没有单站消息，进度看那一轮的汇总消息
        try:
            client.chat_update(channel=channel, ts=p["ts"], text=body, blocks=_sections(body))
        except Exception:
            log.exception("chat_update failed")

    def trigger(t):
        # Fast job：传的是编译构建号（bno），t["value"] 留着发布单版本给核对用
        pval = str(t["bno"]) if t.get("fast") else t["value"]
        if t.get("fast") and not t.get("bno"):
            t.update(state="trigger_err", why="没拿到 %s 的构建号，没触发" % t["fast"])
            return
        path = "/job/%s/" % q(t["job"])
        path += ("buildWithParameters?%s=%s" % (t["pname"], q(pval))) if t["pname"] else "build"
        try:
            loc = jpost(t["which"], path)
            t.update(state="queued", queue=urllib.parse.urlparse(loc).path if loc else "")
            log.info("triggered %s %s=%s -> %s", t["job"], t["pname"], pval, loc)
        except urllib.error.HTTPError as e:
            t.update(state="trigger_err", why=app.friendly_http(e, t["job"]))
        except Exception as e:
            t.update(state="trigger_err", why=str(getattr(e, "reason", e))[:150])
        rlog(event="trigger", site=site, job=t["job"], param=t["pname"], value=pval, user=user,
             tag=t["value"] if t.get("fast") else None,
             queue=t.get("queue"), error=t.get("why") if t["state"] == "trigger_err" else None)

    def build_flow(bts):
        """同一个 <服务>-Build + 同一版本的 Fast job：先保证有包（同版本全局只编一次），再逐个带构建号触发。"""
        def prog(msg):
            for t in bts:
                if t["state"] == "wait_build":
                    t["why"] = msg
        try:
            ok, note, num = ensure_svc_build(bts[0]["fast"], bts[0]["value"], bts[0].get("since") or started,
                                             started + RUN_TIMEOUT, prog)
        except Exception as e:
            log.exception("svc build failed")
            ok, note, num = False, "%s 出错：%s" % (bts[0]["fast"], str(getattr(e, "reason", e))[:150]), None
        for t in bts:
            if t["state"] != "wait_build":
                continue
            if ok:
                t.update(bno=num, build_note=note, state="triggering")
                trigger(t)
                time.sleep(1)
            else:
                t.update(state="admin_err", why=note)

    def start_build_flows():
        groups = {}
        for t in targets:
            if t["state"] == "wait_build":
                groups.setdefault((t["fast"], t["value"]), []).append(t)
        for bts in groups.values():
            threading.Thread(target=build_flow, args=(bts,), daemon=True).start()

    def admin_flow(admin_ts):
        def prog(msg):
            for t in admin_ts:
                if t["state"] == "wait_admin":
                    t["why"] = msg
        try:
            ok, note = ensure_admin_build(admin_ts[0]["admin_ver"], started + RUN_TIMEOUT, prog)
        except Exception as e:
            log.exception("admin build failed")
            ok, note = False, "%s 出错：%s" % (app.ADMIN_BUILD_JOB, str(getattr(e, "reason", e))[:150])
        for t in admin_ts:
            if t["state"] != "wait_admin":
                continue
            if ok:
                t["admin_note"] = note
                trigger(t)
            else:
                t.update(state="admin_err", why=note)

    thread = p.get("thread") or p.get("ts")

    def post(text):
        try:
            client.chat_postMessage(channel=channel, thread_ts=thread, text=text)
        except Exception as e:
            log.warning("post %s: %s", site, e)

    def start_parent_flow(pts, claim_only=False, solo=False):
        """走父 job 的 target。属于一轮批量（p["round"]）的交给那一轮一起发（空列表也要交：让那一轮知道本站不用等）；
        单站、重发、重启续跟都单独走一轮。"""
        m = {"site": site, "pts": pts, "render": render}
        if p.get("round") and not claim_only and not solo and round_submit(p["round"], m):
            return
        if pts:
            threading.Thread(target=parent_round, args=([m], post, user, started),
                             kwargs={"claim_only": claim_only}, daemon=True).start()

    try:
        if resume:
            # 重启前没走完的：已触发但没拿到构建号的，按「确认之后开始的那次构建」找回来；
            # 找不到就如实说没触发，绝不补触发（不确定的时候重复发版比漏发更糟）
            log.info("resume %s", site)
            for t in targets:
                if t["state"] in ("triggering", "queued"):
                    num, url = _build_after(t, started)
                    if num:
                        t.update(state="running", num=num, url=url)
                    elif t["state"] == "triggering":
                        t.update(state="trigger_err", why="机器人重启时它还没触发，没有补发，需要的话重新 @我")
            admin_ts = [t for t in targets if t["state"] == "wait_admin"]
            if admin_ts:
                threading.Thread(target=admin_flow, args=(admin_ts,), daemon=True).start()
            start_build_flows()           # 重启前还在等编译的：重新查（在编就等、编好就用、没编再编）
            # 走父 job 的：已到真发那步的只认领不重发；还在编译/DRY_RUN 的整轮重来（DRY_RUN 不发布，重来无害）
            wp = [t for t in targets if t["state"] == "wait_parent"]
            start_parent_flow([t for t in wp if t.get("parent_pre")], claim_only=True)
            start_parent_flow([t for t in wp if not t.get("parent_pre")], solo=True)
            render()
        else:
            # 1. 触发前再看一眼：正在构建的不重复触发（批量那一轮 20 秒内拉过就复用）
            jobs = jenkins_index(force=True) if not p.get("round") else jenkins_index(max_age=20)
            for t in targets:
                if t["which"] == AR and (jobs.get(t["job"]) or {}).get("building"):
                    t.update(state="skip", why="触发前发现它正在构建，没重复触发")
                    continue
                if t["which"] == ADMIN:
                    try:
                        lb = jget(ADMIN, "/job/%s/api/json" % q(t["job"]) + app._q("lastBuild[number,building]"))
                        if (lb.get("lastBuild") or {}).get("building"):
                            t.update(state="skip", why="触发前发现它正在构建，没重复触发")
                            continue
                    except Exception:
                        pass
                # 后台部署要等 build_admin 有这个版本的包，先挂起，由 admin_flow 放行；
                # Fast job 要等 <服务>-Build 有这个版本的包，由 build_flow 放行（重发的已带构建号，直接发）
                if t.get("via_parent"):
                    t["state"] = "wait_parent"
                elif t.get("admin_ver"):
                    t["state"] = "wait_admin"
                elif t.get("fast") and not t.get("bno"):
                    t["state"] = "wait_build"
                else:
                    t["state"] = "triggering"
            render()
            # 2a. 后台：确保 build_admin 有这个版本（同版本全局只打一次），单独线程跑，不挡其它服务
            admin_ts = [t for t in targets if t["state"] == "wait_admin"]
            if admin_ts:
                threading.Thread(target=admin_flow, args=(admin_ts,), daemon=True).start()
            # 2a'. Fast：每个 <服务>-Build 一个线程，编好就发，不互相等
            start_build_flows()
            # 2a''. 后端 + Admin 走父 job：一个站一轮（编译 → DRY_RUN 核对 → 真发 → 认领）
            start_parent_flow([t for t in targets if t["state"] == "wait_parent"])
            # 2b. 其它服务逐个触发（间隔 1 秒，别一瞬间打满 WAF）
            for t in targets:
                if t["state"] == "triggering":
                    trigger(t)
                    render()          # 每触发一个就落盘：此刻重启也知道哪些已经发出去了
                    time.sleep(1)
        # 3. 跟踪：队列 -> 拿到构建号 -> 等构建结束
        snap = lambda: [(t["state"], t.get("num"), t.get("why")) for t in targets]
        last = None          # 不在这里取基线：后台线程可能已经改过状态，第一轮一律刷新一次
        q404 = {}
        ACTIVE = ("queued", "running", "wait_admin", "wait_build", "wait_parent", "triggering", "retry_req")
        deadline = started + RUN_TIMEOUT
        with _plans_lock:
            LIVE[site] = targets
        while True:
            with _plans_lock:
                if not any(t["state"] in ACTIVE for t in targets):
                    # 在锁里摘掉：retry_one 要么赶在这之前把 job 塞回来（本轮接着跟），要么看不到 LIVE 走单独发布
                    LIVE.pop(site, None)
                    break
            if any(t["state"] == "wait_parent" for t in targets):
                # 父 job 那轮有自己的时限（排队等别人也算），它在走就别按站点时限判超时；
                # 留足一个 RUN_TIMEOUT：一轮几十个站时，后面的站刚认领到，构建还要跑几分钟
                deadline = max(deadline, time.time() + RUN_TIMEOUT)
            if time.time() > deadline:
                for t in targets:
                    if t["state"] in ACTIVE:
                        t["state"] = "timeout"
                with _plans_lock:
                    LIVE.pop(site, None)
                break
            time.sleep(POLL_EVERY)
            # 3a. 点了「马上重发」的：清掉上次结果重新触发，跟踪时限从现在起重新算
            #     走父 job 的不直接点 job，重新走一轮父 job（编译 → DRY_RUN 核对 → 真发）
            rp_ts = []
            for t in targets:
                if t["state"] == "retry_req":
                    for k in ("num", "url", "build", "why", "queue", "early_posted", "art_err",
                              "parent_q", "parent_num", "parent_pre", "parent_deploy"):
                        t.pop(k, None)
                    if t.get("via_parent"):
                        t.pop("bno", None)              # 重新走一轮会重新定构建号
                        t["retried"] = t.get("retried", 0) + 1
                        t["state"] = "wait_parent"
                        rp_ts.append(t)
                        continue
                    t["retried"] = t.get("retried", 0) + 1
                    try:
                        lb = jget(t["which"], "/job/%s/api/json" % q(t["job"]) + app._q("inQueue,lastBuild[building]"))
                        busy = lb.get("inQueue") or (lb.get("lastBuild") or {}).get("building")
                    except Exception:
                        busy = False
                    if busy:
                        t.update(state="skip", why="重发前发现它已在构建/排队（可能有人手动点了），没重复触发")
                        render()
                        continue
                    t["state"] = "triggering"
                    trigger(t)
                    deadline = max(deadline, time.time() + RUN_TIMEOUT)
                    render()
            if rp_ts:
                start_parent_flow(rp_ts, solo=True)
                deadline = max(deadline, time.time() + RUN_TIMEOUT)
                render()
            for t in targets:
                try:
                    if t["state"] == "queued":
                        if not t.get("queue"):
                            num, url = _build_after(t, started)
                            if num:
                                t.update(state="running", num=num, url=url)
                            continue
                        qi = jget(t["which"], t["queue"].rstrip("/") + "/api/json" +
                                  app._q("cancelled,executable[number,url]"))
                        if qi.get("cancelled"):
                            t["state"] = "cancelled"
                        elif qi.get("executable"):
                            t.update(state="running", num=qi["executable"]["number"],
                                     url=qi["executable"].get("url", ""))
                    if t["state"] == "running":
                        b = jget(t["which"], "/job/%s/%s/api/json" % (q(t["job"]), t["num"]) + app._q(
                            "number,result,building,timestamp,duration,url,actions[parameters[name,value],"
                            "lastBuiltRevision[SHA1,branch[name]],causes[userName,shortDescription]]"))
                        if not b.get("building") and b.get("result"):
                            t["build"] = app.read_build(b)
                            if t.get("fast"):
                                fast_fill(t)          # 实际拷的哪次编译 → 分支/SHA（结论和「发错」按它判）
                            t["state"] = "done"
                            # 前端一成功就放开批量，不用等同站其它服务（12-07 每天第一个前端单发）
                            if t["which"] == AR and t["view"] in app.PAGES_VIEWS and b.get("result") == "SUCCESS":
                                warm_mark(t["job"], time.time(), "bot %s" % site)
                except urllib.error.HTTPError as e:
                    if e.code == 404 and t["state"] == "queued":
                        # 队列项刚被回收、构建号还没写回；连着几轮都 404 就按开始时间去 job 上找
                        q404[t["job"]] = q404.get(t["job"], 0) + 1
                        if q404[t["job"]] >= 3:
                            num, url = _build_after(t, started)
                            if num:
                                t.update(state="running", num=num, url=url)
                        continue
                    log.warning("poll %s: %s", t["job"], e)
                except Exception as e:
                    log.warning("poll %s: %s", t["job"], e)
            if snap() != last:                # 后台线程也会改状态，按快照比
                render()
                last = snap()
            # 3c. 有 job 失败、但同站还有别的在跑：马上贴报错+「重发这个」按钮，不用等全站结束
            if any(x["state"] in ACTIVE for x in targets) and not p.get("quiet"):
                for t in targets:
                    if _early_fail(t) and not t.get("early_posted"):
                        t["early_posted"] = True
                        _post_early_fail(p, site, t, thread, client)
        # 3b. 发完检查后台能不能打开；Admin 部署「成功」但后台崩了 → Admin 改判失败，进重发
        probe = None
        try:
            if not ADMIN_PROBE:
                # 检测关掉（BOT_ADMIN_PROBE 为空）就整段不做，结论里也不出 🌐 行
                raise _ProbeOff()
            if not any(t["which"] == ADMIN for t in targets):
                # 11-13 Logan：只有这次发了 Admin 才检查后台；只发 Web-Pages 等其它服务的不查
                raise _ProbeOff()
            probe = admin_probe(site)
            if probe[0] == "bad":
                why = "；".join(x.get("why", "") for x in probe[1] if x.get("verdict") == "bad")
                for t in targets:
                    if t["which"] == ADMIN and t.get("state") == "done" and \
                            (t.get("build") or {}).get("result") == "SUCCESS":
                        t["probe_bad"] = why or "打不开"
            rlog(event="admin_probe", site=site, status=probe[0], error=probe[2] or None,
                 results=[{k: x.get(k) for k in ("url", "verdict", "why", "code")} for x in probe[1]])
        except _ProbeOff:
            probe = None
        except Exception as e:
            log.exception("admin probe failed")
            probe = ("unavailable", [], "%s: %s" % (type(e).__name__, str(e)[:120]))
        # 3c. Web-Pages 发完检查前端产物；Jenkins/CF 都报成功也可能黑屏（11-14 AR064）
        if PAGES_CHECK:
            for t in targets:
                if t["which"] == AR and t["view"] in app.PAGES_VIEWS and t.get("state") == "done" and \
                        (t.get("build") or {}).get("result") == "SUCCESS" and t.get("num"):
                    try:
                        pages_probe(t)
                    except Exception as e:
                        log.exception("pages check %s", t["job"])
                        t["fe"] = {"verdict": "unknown", "why": "%s: %s" % (type(e).__name__, str(e)[:120])}
                    if t.get("fe_skip"):
                        continue                 # 不是 CF Pages 部署，不记检查
                    fe = t.get("fe") or {}
                    rlog(event="pages_check", site=site, job=t["job"], num=t.get("num"), verdict=fe.get("verdict"),
                         url=fe.get("url"), new=fe.get("new"), known=fe.get("known"), live=fe.get("live"),
                         baseline=fe.get("baseline"), why=fe.get("why"))
        render(final=True)
        # 4a. 构建失败的附日志最后几行：多数时候看这几行就知道原因，省得点进 Jenkins 翻
        #     跟踪中已经马上贴过的（early_posted）不再贴第二遍
        for t in targets:
            b = t.get("build") or {}
            if t.get("state") == "done" and b.get("result") != "SUCCESS" and t.get("num") \
                    and not t.get("early_posted") and not p.get("quiet"):
                try:
                    lines = console_errors(t["which"], t["job"], t["num"])
                    client.chat_postMessage(channel=channel, thread_ts=thread,
                                            text="❌ *%s* `%s` #%s 报错：\n```%s```" % (
                                                t["view"], t["job"], t["num"], "\n".join(lines)[:3500]))
                except Exception as e:
                    log.warning("console tail %s: %s", t["job"], e)
        # 4b. 结论单独发一条，@ 确认人，方便手机上看到推送；有失败的带「重发失败的」按钮
        text = summary_text(site, p.get("disp", ""), targets, user, started, probe)
        if all(_verdict(t)[2] == "ok" for t in targets):
            outcome[:] = ["ok", _unchecked_note(targets, probe)]
        else:
            # 批量汇总里列出这个站哪些没成（quiet 时各站不单发结论，全靠这一行）
            outcome[:] = ["bad", "；".join("%s %s" % (t["view"], _verdict(t)[1][:120])
                                           for t in targets if _verdict(t)[2] != "ok")[:400]]
        blocks = _sections(text)
        retry = [t for t in targets if _retryable(t)]
        with _plans_lock:
            # 跟踪中贴的「重发 XX」按钮到此作废，统一用结论下面的按钮，免得两个按钮各点一次发两遍
            for k in [k for k, v in PLANS.items() if v.get("early") and v["site"] == site]:
                PLANS.pop(k)
        if retry:
            pid = uuid.uuid4().hex[:12]
            rp = {"site": site, "disp": p.get("disp", ""), "channel": channel, "thread": thread,
                  "at": time.time(), "batch": p.get("batch"), "quiet": bool(p.get("quiet")),
                  "head": "*%s %s 重发失败的 %d 个*" % (site, p.get("disp", ""), len(retry)),
                  "targets": [{k: t[k] for k in ("which", "view", "job", "pname", "value", "admin_ver", "fast", "bno", "since", "via_parent", "psvc") if k in t}
                              for t in retry]}
            if not p.get("quiet"):
                rp["summary"] = text
            with _plans_lock:
                PLANS[pid] = rp
            outcome.append(pid)                  # 批量汇总的「重发失败的」按钮用
            blocks += retry_blocks(rp, pid)
        if not p.get("quiet"):
            client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks)
        for t in targets:
            b = t.get("build") or {}
            rlog(event="result", site=site, job=t["job"], view="Admin" if t["which"] == ADMIN else t["view"],
                 num=t.get("num"), result=b.get("result") or t.get("state"), verdict=_verdict(t)[2],
                 branch=t.get("admin_ver") or b.get("got") or b.get("want"), sha=b.get("sha"), user=user,
                 adhoc=bool(p.get("adhoc")))
        refresh_board(channel)                   # 看板原地更新（没开过看板就什么都不做）
    except Exception as e:
        log.exception("run_release failed")
        client.chat_postMessage(channel=channel, thread_ts=thread,
                                text="❗ %s 发布过程出错，已停止跟踪（已触发的 job 仍在 Jenkins 上跑）：%s: %s"
                                     % (site, type(e).__name__, str(e)[:300]))
    finally:
        _unpersist(site)
        with _plans_lock:
            LIVE.pop(site, None)
            RUNNING.discard(site)
            PAGES_RUN.discard(site)
        # 先摘 RUNNING 再记结果：两个站同时结束时，后记的那个一定看得到对方已结束
        batch_mark(p.get("batch"), site, outcome[0], client, outcome[1] if outcome[0] == "ok" else "",
                   fail=outcome[1] if outcome[0] == "bad" else "", rp=outcome[2] if len(outcome) > 2 else None)


def _post_early_fail(p, site, t, thread, client):
    """失败的 job：线程里贴报错行 + 「重发 XX」按钮。"""
    head = "❌ *%s* `%s` %s" % (t["view"], t["job"], _verdict(t)[1])
    if t.get("num"):
        head += " #%s" % t["num"]
        try:
            head += "，报错：\n```%s```" % "\n".join(console_errors(t["which"], t["job"], t["num"]))[:3500]
        except Exception as e:
            log.warning("console tail %s: %s", t["job"], e)
    pid = uuid.uuid4().hex[:12]
    with _plans_lock:
        PLANS[pid] = {"site": site, "disp": p.get("disp", ""), "channel": p["channel"], "thread": thread,
                      "at": time.time(), "early": True, "job": t["job"], "head": head,
                      "targets": [{k: t[k] for k in ("which", "view", "job", "pname", "value", "admin_ver", "fast", "bno", "since", "via_parent", "psvc") if k in t}]}
    try:
        client.chat_postMessage(channel=p["channel"], thread_ts=thread, text=head,
                                blocks=_sections(head) + retry_one_blocks(pid, site, t))
    except Exception:
        log.exception("early fail post %s", t["job"])


def resume_all(client):
    """机器人启动时接着跟踪重启前没发完的站点。"""
    for site, r in list((STATE.get("running") or {}).items()):
        p = {"site": site, "disp": r.get("disp", ""), "channel": r["channel"], "ts": r["ts"], "thread": r.get("thread"),
             "adhoc": r.get("adhoc", False), "batch": r.get("batch"), "quiet": r.get("quiet", False)}
        with _plans_lock:
            RUNNING.add(site)
            if has_pages([t for t in r.get("targets") or []
                          if t.get("state") in ("queued", "running", "triggering", "retry_req", "wait_parent")]):
                PAGES_RUN.add(site)
        try:
            client.chat_postMessage(channel=r["channel"], thread_ts=r.get("thread") or r["ts"],
                                    text="ℹ 机器人刚重启过，接着跟踪 %s 的发布结果。" % site)
        except Exception:
            log.exception("resume notice failed")
        threading.Thread(target=run_release, args=(p, r["user"], client, r), daemon=True).start()


def _job_desc(t):
    """发布记录里一个 job 的写法。Fast job 记版本 TAG（BUILD_NO 触发时才定，在 trigger 记录里）。"""
    if t.get("fast"):
        return "%s TAG=%s%s" % (t["job"], t["value"], (" BUILD_NO=%s" % t["bno"]) if t.get("bno") else "")
    return "%s %s=%s" % (t["job"], t["pname"], t["value"]) if t.get("pname") else t["job"]


def _start_plan(pid, user, ch, client, msg_ts=None, in_round=None):
    """确认一份计划并开始发布。返回 None=已开始；否则返回没开始的原因（给人看的）。
    单站「确认」和多站「全部确认」都走这里：失效/同站并发/点过即摘/今天第一个前端 的规则只有一份。"""
    with _plans_lock:
        p0 = PLANS.get(pid)
    pages = bool(p0) and has_pages(p0["targets"])
    # 查 Jenkins 要联网，放在锁外先查；锁里再看 PAGES_RUN（两个确认几乎同时点，也只放行一个）
    warm, busy = (True, []) if not pages else pages_warm()
    # 12-24 他定：Jenkins 上「全站发布」父 job 在跑/排队 → 拦下，计划保留（它结束后 15 分钟内还能点）
    parent = parent_busy() if p0 and p0.get("targets") and not in_round else None
    # 12-24 他定：版本没验证过时只许一个站在发（它就是验证站）；批量那一轮在 start_round 里已经查过
    miss = []
    if p0 and not in_round and any(t.get("via_parent") for t in p0["targets"]):
        try:
            miss, _ = unverified([p0], p0.get("since") or 0)
        except Exception as e:
            miss = ["查不到父 job 发布记录（%s）" % str(getattr(e, "reason", e))[:80]]
    with _plans_lock:
        p = PLANS.get(pid)
        if not p or time.time() - p["at"] > PLAN_TTL:
            PLANS.pop(pid, None)
            return "%s 的计划已失效（超过 15 分钟、已确认过、或机器人重启过），请重新 @jenkins-bot %s" % (
                (p["site"],) * 2 if p else ("这个站", "站点编号"))
        if p["site"] in RUNNING:
            return "%s 正在发布中，等这次结束再来。" % p["site"]
        if parent:
            return "⛔ %s 没发：%s" % (p["site"], parent)
        others = sorted(RUNNING - {p["site"]})
        if miss and others:
            return ("⛔ %s 没发：这次的版本还没有验证站（%s），%s 正在发 —— 先等一个站发成功（验证），再发别的站"
                    % (p["site"], "；".join(miss), "、".join(others)))
        if pages and not warm and not in_round:
            why = _warm_why(p["site"], PAGES_RUN, busy)
            if why:
                return why
        PLANS.pop(pid)                 # 先摘掉：连点两下 / 单站和全部确认各点一次，都不会触发两遍
        RUNNING.add(p["site"])
        if in_round:
            p["round"] = in_round
        if pages:
            PAGES_RUN.add(p["site"])
        if msg_ts:
            p["ts"] = msg_ts
    _run_confirmed(p, user, ch, client)
    return None


@bolt.action("confirm")
def on_confirm(ack, body, client):
    ack()
    user = body["user"]["id"]
    pid = body["actions"][0]["value"]
    ch = body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    why = _start_plan(pid, user, ch, client, body["message"]["ts"])
    if why:
        client.chat_postEphemeral(channel=ch, user=user, text=why)


@bolt.action("retry_one")
def on_retry_one(ack, body, client):
    """跟踪中「重发 XX」：把这个 job 塞回本站正在跟踪的这一轮，由 run_release 重新触发，结果并进同一份结论。"""
    ack()
    user = body["user"]["id"]
    ch = body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    pid = body["actions"][0]["value"]
    note = None
    with _plans_lock:
        rp = PLANS.get(pid)
        if not rp or time.time() - rp["at"] > PLAN_TTL:
            PLANS.pop(pid, None)
            why = ("这个按钮已失效（超过 15 分钟、已点过、机器人重启过，或这个站已经发完）。"
                   "站点发完的话用结论下面的「重发失败的」按钮；没有的话重新 @jenkins-bot")
        else:
            live = LIVE.get(rp["site"])
            t = next((x for x in (live or []) if x["job"] == rp["job"]), None)
            if t is None:
                why = "%s 这一轮已经在收尾，等结论出来用结论下面的「重发失败的」按钮。" % rp["site"]
            elif not _early_fail(t):
                PLANS.pop(pid, None)
                why = "`%s` 现在不是失败状态（已经重发过或在跑），没有重复触发。" % rp["job"]
            else:
                PLANS.pop(pid, None)           # 先摘：连点两下只触发一次
                t["state"] = "retry_req"
                why = None
                note = rp
    if why:
        client.chat_postEphemeral(channel=ch, user=user, text=why)
        return
    log.info("retry_one %s %s by %s", note["site"], note["job"], user)
    rlog(event="confirm", site=note["site"], user=user, retry=True, early=True,
         jobs=[_job_desc(x) for x in note["targets"]])
    try:
        client.chat_update(channel=ch, ts=body["message"]["ts"], text=note["head"],
                           blocks=_sections(note["head"]) + [{"type": "context", "elements": [
                               {"type": "mrkdwn", "text": "已点重发，进度看上面的计划消息（几秒内变成「重发 排队中」）"}]}])
    except Exception:
        log.exception("retry_one update failed")


@bolt.action("confirm_all")
def on_confirm_all(ack, body, client):
    ack()
    user = body["user"]["id"]
    ch = body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    pids, failed = [], []
    for item in body["actions"][0]["value"].split(","):
        pid, _, site = item.partition(":")
        if pid not in PLANS:
            failed.append("%s：已经单独确认过（或计划已失效），没有重复触发" % site)
            continue
        pids.append(pid)
    # 12-24：几个站合成一轮父 job（一次 DRY_RUN、一次真发），不再一站一轮
    thread = (body.get("message") or {}).get("thread_ts") or body["message"]["ts"]
    started, why = start_round(pids, user, ch, client, thread) if pids else ([], [])
    failed += why
    if not started and pids and why and why[0].startswith("⛔"):
        client.chat_postEphemeral(channel=ch, user=user, text="\n".join(why) + "\n（计划还在，处理好后 15 分钟内可以再点）")
        return
    txt = ("已全部确认：%s 合成一轮父 job 发布，各站进度和结论在各自的计划消息里。" % "、".join(started)) if started else "一个都没开始。"
    if failed:
        txt += "\n没开始的：\n" + "\n".join("• " + w for w in failed)
    client.chat_update(channel=ch, ts=body["message"]["ts"], text=txt, blocks=_sections(txt))


@bolt.action("confirm_round")
def on_confirm_round(ack, body, client):
    """批量汇总计划的「确认发布（N 个站）」：一轮父 job。闸门没过时计划保留（15 分钟内可再点）。"""
    ack()
    user = body["user"]["id"]
    ch = body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    bid = body["actions"][0]["value"]
    with _plans_lock:
        b = BULKS.pop(bid, None)                 # 先摘：连点两下只发一次
    if not b or time.time() - b["at"] > PLAN_TTL:
        client.chat_postEphemeral(channel=ch, user=user, text="这份批量计划已失效（超过 15 分钟或已点过），请重新 @jenkins-bot all")
        return
    head = "*批量发布 %d 个站* 发布中（<@%s> %s 确认）" % (len(b["pids"]), user, fmt_ts(time.time()))
    started, failed = start_round(b["pids"], user, ch, client, b["thread"], body["message"]["ts"], head)
    if not started:
        with _plans_lock:
            BULKS[bid] = b                       # 闸门没过：放回去，处理好后还能点
        client.chat_postEphemeral(channel=ch, user=user, text="\n".join(failed) or "一个都没开始。")
        return
    log.info("confirm_round %d sites by %s", len(started), user)
    rlog(event="confirm", site=",".join(started), user=user, round=True)
    txt = "%s\n%d 个站合成一轮父 job，DRY_RUN 比对后真发；全部结束后线程里出汇总%s" % (
        head, len(started), ("\n没开始的：\n" + "\n".join("• " + w for w in failed)) if failed else "")
    client.chat_update(channel=ch, ts=body["message"]["ts"], text=txt, blocks=_sections(txt))
    board_async(ch)


@bolt.action("cancel_round")
def on_cancel_round(ack, body, client):
    ack()
    with _plans_lock:
        b = BULKS.pop(body["actions"][0]["value"], None)
        for pid in (b or {}).get("pids", []):
            PLANS.pop(pid, None)
    txt = "已取消批量发布，没有触发任何构建。"
    client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=txt, blocks=_sections(txt))


@bolt.action("retry_batch")
def on_retry_batch(ack, body, client):
    """批量汇总下面的「重发失败的（N 个站）」：这些站合成一轮父 job 重发。"""
    ack()
    user = body["user"]["id"]
    ch = body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    pids = body["actions"][0]["value"].split(",")
    thread = (body.get("message") or {}).get("thread_ts") or body["message"]["ts"]
    r = client.chat_postMessage(channel=ch, thread_ts=thread, text="重发失败的 %d 个站…" % len(pids))
    head = "*重发失败的 %d 个站* 发布中（<@%s> %s 确认）" % (len(pids), user, fmt_ts(time.time()))
    started, failed = start_round(pids, user, ch, client, thread, r.get("ts"), head)
    txt = ("%s\n开始：%s" % (head, "、".join(started)) if started else "一个都没开始。") + \
        (("\n没开始的：\n" + "\n".join("• " + w for w in failed)) if failed else "")
    client.chat_update(channel=ch, ts=r["ts"], text=txt, blocks=_sections(txt))
    try:
        orig = body["message"].get("text") or ""
        client.chat_update(channel=ch, ts=body["message"]["ts"], text=orig,
                           blocks=_sections(orig) + [{"type": "context", "elements": [
                               {"type": "mrkdwn", "text": "已点重发"}]}])
    except Exception:
        log.exception("retry_batch update")


@bolt.action("cancel_all")
def on_cancel_all(ack, body, client):
    ack()
    sites = []
    with _plans_lock:
        for item in body["actions"][0]["value"].split(","):
            p = PLANS.pop(item.partition(":")[0], None)
            if p:
                sites.append((p["site"], p.get("batch")))
                try:
                    client.chat_update(channel=body["channel"]["id"], ts=p["ts"], text="已取消 %s" % p["site"],
                                       blocks=_sections("~%s~\n已取消，没有触发任何构建。" % p["head"]))
                except Exception:
                    log.exception("cancel_all update failed")
    txt = "已全部取消%s，没有触发任何构建。" % (("：" + "、".join(s for s, _ in sites)) if sites else "")
    client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=txt, blocks=_sections(txt))
    for s, bid in sites:
        batch_mark(bid, s, "cancel", client)


def _run_confirmed(p, user, ch, client):
    if p.get("summary"):
        # 重发：结论消息保留原样（只去掉按钮），进度另起一条消息，别把结论覆盖掉
        try:
            client.chat_update(channel=ch, ts=p["ts"], text=p["summary"],
                               blocks=_sections(p["summary"]) + [{"type": "context", "elements": [
                                   {"type": "mrkdwn", "text": "已点重发"}]}])
            r = client.chat_postMessage(channel=ch, thread_ts=p["thread"], text=p["head"] + " 开始…")
            p["ts"] = r["ts"]
        except Exception:
            log.exception("retry message failed")
    log.info("confirm %s by %s: %s", p["site"], user, [t["job"] for t in p["targets"]])
    rlog(event="confirm", site=p["site"], user=user, retry=bool(p.get("summary")),
         jobs=[_job_desc(t) for t in p["targets"]])
    threading.Thread(target=run_release, args=(p, user, client), daemon=True).start()
    board_async(ch)                     # 站点一确认，看板马上显示它在「构建中」


@bolt.action("cancel")
def on_cancel(ack, body, client):
    ack()
    pid = body["actions"][0]["value"]
    with _plans_lock:
        p = PLANS.pop(pid, None)
    if p and p.get("summary"):        # 「不重发」：保留结论，只去掉按钮
        client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=p["summary"],
                           blocks=_sections(p["summary"]) + [{"type": "context", "elements": [
                               {"type": "mrkdwn", "text": "已选不重发"}]}])
        return
    txt = "已取消%s，没有触发任何构建。" % ((" " + p["site"]) if p else "")
    client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=txt,
                       blocks=_sections("~%s~\n%s" % (p["head"] if p else "", txt) if p else txt))
    if p:
        batch_mark(p.get("batch"), p["site"], "cancel", client)


@bolt.action("confirm_list")
def on_confirm_list(ack, body, client):
    """发布单审核的「确认清单」：重新读一遍原文，没变才记成服务+站点清单。不触发任何构建。"""
    ack()
    user, ch = body["user"]["id"], body["channel"]["id"]
    if user not in ALLOWED:
        client.chat_postEphemeral(channel=ch, user=user, text="你没有发布权限，这个按钮只对授权的人有效。")
        return
    lid = body["actions"][0]["value"]
    with _plans_lock:
        a = LISTS.pop(lid, None)                 # 先摘：连点两下只记一次
    if not a or time.time() - a["at"] > PLAN_TTL:
        client.chat_postEphemeral(channel=ch, user=user, text="这份审核已失效（超过 15 分钟、已点过，或机器人重启过），请重新发链接。")
        return
    try:
        m, _ = fetch_post(a["ref"])
    except RuntimeError as e:
        with _plans_lock:
            LISTS[lid] = a                       # 没读到不算确认过，按钮还能点
        client.chat_postEphemeral(channel=ch, user=user, text="没记清单：%s" % e)
        return
    mts = body["message"]["ts"]
    if (m.get("text") or "") != a["raw"]:
        txt = a["text"] + "\n\n*没记清单*：审核之后发布单被改过，请重新发链接再审一遍。"
        client.chat_update(channel=ch, ts=mts, text=txt, blocks=_sections(txt))
        return
    post = a["post"]
    with _state_lock:
        old = STATE["channels"].get(ch) or {}
        new = {"comps": post["comps"], "by": user, "at": time.time(), "text": comps_to_text(post["comps"]),
               "sites": sorted(s["site"] for s in post["sites"]), "sites_text": release_link.sites_text(post["sites"]),
               "src": {"channel": a["ref"][0], "ts": a["ref"][1]}}
        if old.get("board"):
            new["board"] = old["board"]
        STATE["channels"][ch] = new
        STATE["site_groups"].update({s["site"]: s["group"] for s in post["sites"] if s["group"]})
        save_state(STATE)
    log.info("confirm_list %s by %s: %s", a["ref"][1], user, new["sites"])
    rlog(event="list", site=",".join(new["sites"]), user=user, src=a["ref"][1],
         comps=["%s %s %s" % (c["name"], c["group"], c["expect"]) for c in post["comps"]])
    txt = a["text"] + "\n\n*清单已记下*（<@%s> %s 确认），没有触发发布。接着 `@jenkins-bot %s` 逐站发。" % (
        user, fmt_ts(time.time()), new["sites"][0].lower())
    client.chat_update(channel=ch, ts=mts, text=txt, blocks=_sections(txt))
    board_async(ch, create=True, new_round=True)


@bolt.action("cancel_list")
def on_cancel_list(ack, body, client):
    ack()
    with _plans_lock:
        a = LISTS.pop(body["actions"][0]["value"], None)
    txt = (a["text"] + "\n\n" if a else "") + "已取消，清单没动。"
    client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text=txt, blocks=_sections(txt))


# ---------------------------------------------------------------- 入口
def handle(text, channel, user, thread=None, say=None):
    """返回要回复的文本；出计划这种带按钮的由 cmd_plan 自己 say，返回 None。"""
    t = strip_mention(text)
    if not t or t.lower() in ("帮助", "help", "?", "？", "用法", "指令", "命令", "说明"):
        return HELP
    # 发布单链接：必须排最前。「web ar035 <链接>」会把链接当成分支，所以带链接又带别的单行指令一律拒绝；
    # 整份发布单（多行）里夹着 Slack 链接的，照旧当发布单处理
    lk = release_link.find_link(t)
    if lk == "many" and "\n" not in t:
        return "一次只能贴一条发布单链接。"
    if lk and lk != "many":
        if not re.sub(r"(服务|站点|清单|发布单|审核|[:：\s])", "", lk[3]):
            cmd_link(channel, lk[:3], thread, say)
            return None
        if "\n" not in t:
            return "贴发布单链接时别带其它指令，只发 `@jenkins-bot <链接>`；清单确认后再 @ 站点。"
    if t.startswith("当前"):
        return cmd_current(channel)
    if t.startswith("记录"):
        return cmd_history(t)
    if t.startswith("进度") or t.startswith("看板"):
        # 10-22 他指出「进度」和「看板」重复：内容一样，看板还会自动刷新。合并成一个——都把看板重发到最下面
        rest = re.sub(r"^(进度|看板)[:：]?", "", t)
        pre, created = "", False
        if app.parse_components(rest)[0]:          # 后面顺手贴了服务清单 → 先更新清单（带站点的会自己开看板）
            pre = cmd_services(channel, rest, user).split("\n")[0] + "\n"
            created = bool(app.parse_sites(rest))
        elif app.parse_sites(rest):                # 后面贴的是站点清单 → 先记站点（会自己开看板）
            pre = cmd_sites(channel, rest, user).split("\n")[0] + "\n"
            created = True
        if not (STATE["channels"].get(channel) or {}).get("sites"):
            return pre + "还没记这次发版的站点清单。先 `@jenkins-bot 站点` 换行贴站点清单，看板会发在频道里。"
        if not created:
            board_async(channel, create=True)
        return pre + "📋 看板已发在频道最下面，有站点在发布时每 60 秒自动刷新。"
    if t.startswith("站点"):
        return cmd_sites(channel, re.sub(r"^站点(清单)?[:：]?", "", t), user)
    if re.fullmatch(r"(?i)all", t.strip()):
        # 12-24 他要的：站点清单里还没发这次版本的站，一条汇总计划 → 一轮父 job（要先有验证站）
        sl = (STATE["channels"].get(channel) or {}).get("sites") or []
        if not sl:
            return "还没记这次发版的站点清单。先 `@jenkins-bot 站点` 换行贴站点清单，再 `@jenkins-bot all`。"
        cmd_plan(channel, t, thread, say, sites=list(sl), bulk=True, only_new=True)
        return None
    # 「按视图发」必须排在「服务」判断前：`web ar107` 会被发布单解析当成一行「web → ar107」，
    # 把服务清单改成 Web=ar107
    view = None if t.startswith("服务") else parse_view_cmd(t)
    if isinstance(view, str):
        return view
    if not view and (t.startswith("服务") or app.parse_components(t)[0]):
        return cmd_services(channel, re.sub(r"^服务[:：]?", "", t), user)
    sites = app.parse_sites(t)
    if sites:
        # 12-24 他定取消站数上限：超过 MAX_PLAN_SITES 个站只出一条汇总计划（不逐站刷屏），确认后一轮父 job
        cmd_plan(channel, t, thread, say, view=view, bulk=len(sites) > MAX_PLAN_SITES)
        return None
    return "没看懂。\n" + HELP


SLOW_NOTICE = float(os.environ.get("BOT_SLOW_NOTICE", "5"))     # 几秒没回话就先说一声；0 = 关


def _reply(event, say, thread):
    done, lock = [False], threading.Lock()       # done=已经回过话（或处理完了），不用再提示

    def say_(**kw):
        with lock:
            done[0] = True
        return say(**kw)

    def notice():
        with lock:                               # 锁里发：保证「稍等」不会跑到正式回复后面
            if done[0]:
                return
            done[0] = True
            try:
                say(text="⏳ 正在读 Jenkins，稍等。", thread_ts=thread)
            except Exception as e:
                log.warning("slow notice: %s", e)

    tm = threading.Timer(SLOW_NOTICE, notice) if SLOW_NOTICE > 0 else None
    if tm:
        tm.daemon = True
        tm.start()
    t0 = time.time()
    try:
        msg = handle(event.get("text", ""), event.get("channel"), event.get("user"), thread, say_)
    except Exception as e:                  # 任何异常都要回话：静默 = 他以为机器人坏了或在跑
        log.exception("handle failed")
        msg = "出错了：%s: %s" % (type(e).__name__, str(e)[:300])
    finally:
        if tm:
            tm.cancel()
        if time.time() - t0 > 5:
            log.warning("这条指令处理了 %.1f 秒", time.time() - t0)
    if msg:
        say_(text=msg, thread_ts=thread)


@bolt.event("app_mention")
def on_mention(event, say):
    if event.get("channel") in READONLY_CHANNELS:
        log.info("只读频道 %s 里被 @，不响应", event.get("channel"))
        return
    _reply(event, say, event.get("thread_ts") or event.get("ts"))


@bolt.event("message")
def on_message(event, say):
    # 私聊：不用 @ 也能用。频道里的普通消息不理（app_mention 那边处理）
    if event.get("channel_type") != "im" or event.get("bot_id") or event.get("subtype"):
        return
    _reply(event, say, None)


class _SocketWatchdog(logging.Handler):
    """Socket Mode 卡死自愈（12-13 事故：BrokenPipe 每 10 秒重连 40 小时，容器一直 Up、@ 全收不到）。

    slack_sdk 自带客户端出错只打日志不抛异常，所以在日志上数：WATCH_WINDOW 秒内
    连接出错（on_error invoked / Reconnecting）达到 WATCH_MAX 次 → 频道里说一声 → 进程退出，
    compose restart: always 拉起，resume_all 续跟在发的站。正常情况几小时才重连一次，远到不了阈值。
    BOT_SOCKET_WATCH_MAX=0 关闭。
    """
    WATCH_MAX = int(os.environ.get("BOT_SOCKET_WATCH_MAX", "10"))
    WATCH_WINDOW = int(os.environ.get("BOT_SOCKET_WATCH_WINDOW", "300"))
    _PAT = ("on_error invoked", "seems to be already closed. Reconnecting")

    def __init__(self, client=None, channel=None, exit_fn=None):
        super().__init__(level=logging.INFO)
        self.client, self.channel = client, channel
        self.exit_fn = exit_fn or (lambda: os._exit(3))
        self.hits = []
        self.fired = False

    def emit(self, record):
        if self.fired or self.WATCH_MAX <= 0:
            return
        try:
            msg = record.getMessage()
        except Exception:
            return
        if not any(p in msg for p in self._PAT):
            return
        now = time.time()
        self.hits = [t for t in self.hits if now - t < self.WATCH_WINDOW] + [now]
        if len(self.hits) < self.WATCH_MAX:
            return
        self.fired = True
        threading.Thread(target=self._bail, args=(msg,), daemon=True).start()

    def _bail(self, last):
        why = (f"Slack 连接 {self.WATCH_WINDOW // 60} 分钟内出错 {len(self.hits)} 次"
               f"（最近一次：{last[:120]}），自动重启机器人")
        log.error("socket watchdog: %s", why)
        # 一直连不上会反复重启：频道通知 1 小时最多一次，防刷屏（时间戳存 state 目录，重启不丢）
        stamp = os.path.join(os.path.dirname(STATE_FILE) or ".", "socket_watchdog.last")
        try:
            quiet = time.time() - os.path.getmtime(stamp) < 3600
        except OSError:
            quiet = False
        if quiet:
            log.error("socket watchdog: 1 小时内已通知过，这次不发频道")
        elif self.client and self.channel:
            try:
                open(stamp, "w").close()
            except OSError:
                pass
            try:   # Web API 走 HTTP，不依赖坏掉的 Socket 连接
                self.client.chat_postMessage(
                    channel=self.channel,
                    text=f"⚠️ jenkins-bot：{why}。期间 @ 我的消息可能没收到，重启后请重新 @ 一次。")
            except Exception as e:
                log.error("socket watchdog: 频道通知失败 %s", e)
        logging.shutdown()
        self.exit_fn()


if __name__ == "__main__":
    if not (J_USER and J_TOKEN and app.JENKINS_URL):
        raise SystemExit("缺 JENKINS_URL / JENKINS_USER / JENKINS_API_TOKEN")
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    log.info("jenkins-bot starting, state=%s, allowed=%s, readonly=%s, socket=%s", STATE_FILE, sorted(ALLOWED),
             sorted(READONLY_CHANNELS), SocketModeHandler.__module__)
    resume_all(bolt.client)
    threading.Thread(target=board_ticker, daemon=True).start()
    # 通知发到 BOT_ALERT_CHANNEL；没配就发到 state 里最近用过的发版频道（频道 ID 不写进公开仓库）
    _alert_ch = os.environ.get("BOT_ALERT_CHANNEL") or next(
        iter(sorted(STATE.get("channels", {}).items(),
                    key=lambda kv: -(kv[1] or {}).get("at", 0))), (None,))[0]
    logging.getLogger().addHandler(_SocketWatchdog(bolt.client, _alert_ch))
    SocketModeHandler(bolt, os.environ["SLACK_APP_TOKEN"]).start()
