"""发布单（Slack 消息原文）-> 站点 / V1 服务 / 分支。只解析，不连 Slack、不连 Jenkins。

`@jenkins-bot <发布单链接>` 用（12-25 他定）：只取 V1；看不懂的 V1 行一律进 problems（不给确认按钮），不猜。
和 app.parse_components 的区别：那边是「人贴进来、人当场看」，认不出的只提示；这边是机器人自己去读原文，
漏一行没人会发现，所以每一行都要有去处：V1 服务 / 别的项目 / 其余步骤 / 看不懂。
"""
import html
import re

import app

LINK = re.compile(r"<?https://[\w-]+\.slack\.com/archives/([A-Z0-9]+)/p(\d{10})(\d{6})([^\s>|]*)(?:\|[^>]*)?>?")
_HEAD = re.compile(r"【\s*(发布内容|发布时间|发布环境|发布站点|发布商户|发布步骤|发布代码|相关人员)\s*】")
_ARROW = app._ARROW
_KW = re.compile(r"(?i)(?:tag名|分支名|tag|分支|branch|标签)\s*[:：]")
_STEP = re.compile(r"^【?\s*(?:第\s*[\d一二三四五六七八九十]+\s*步|步骤\s*\d+)\s*】?\s*[:：]?\s*")
_BATCH = re.compile(r"第\s*([\d一二三四五六七八九十]+)\s*批")
_COUNT = re.compile(r"[（(]\s*(\d+)\s*个?\s*(?:站点?)?\s*[）)]")
# 别的项目的服务名前缀：LotterySaas-LotteryApi 去掉前缀就和 V1 的 LotteryApi 一样，必须先按前缀挡掉
_OTHER = re.compile(r"(?i)^\s*(v2|v3|pay-?plat|payment|lottery-?saas|game-?saas|game-|work-?order|工单|plat-?saas|saas|lotto|up-)")
_V1 = re.compile(r"(?i)v1|老彩票")
_OTHER_SEC = re.compile(r"(?i)v2|v3|中台|工单|payment|payplat|saas")
_EXCL = re.compile(r"除了|除外|排除|不发|不更新|先不|暂不|暂缓|跳过|待定|取消")
_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")
GROUPS = ("中台", "非中台")


def find_link(text):
    """返回 (频道, 消息ts, 线程ts或None, 去掉链接后剩下的文字)；没有链接返回 None；多于一个返回 "many"。"""
    ms = list(LINK.finditer(text or ""))
    if not ms:
        return None
    if len({(m.group(1), m.group(2), m.group(3)) for m in ms}) > 1:
        return "many"
    m = ms[0]
    th = re.search(r"thread_ts=(\d{10}\.\d{6})", html.unescape(m.group(4) or ""))
    return m.group(1), "%s.%s" % (m.group(2), m.group(3)), th.group(1) if th else None, LINK.sub(" ", text).strip()


def clean(raw):
    t = re.sub(r"<[!@#][^>]*>", " ", raw or "")
    t = html.unescape(t).replace("```", "\n").replace("`", "")
    return re.sub(r"\*(?=【)|(?<=】)\*", "", t)


def split_sections(t):
    ms = list(_HEAD.finditer(t))
    out = {}
    for i, m in enumerate(ms):
        body = t[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(t)]
        out.setdefault(m.group(1), []).append(body)
    return out


# 分组标题只认「中台站…」「非中台（1个）」「中台：」；「中台线上」说的是支付中台这个项目，不是站点分组
_GROUP_HEAD = re.compile(r"(非?中台)\s*(?:站|版本|[（(:：→]|$)")
# 「非中台 uat 中台 feature/v3-uat」：只用空格隔开（12-10、12-17 真实写法）。必须整行都是「分组 值」成对才认
_PAIRS = re.compile(r"^\s*(?:非?中台\s*[:：]?\s*[A-Za-z0-9][\w./\-]*\s*){2,}$")
_PAIR = re.compile(r"(非?中台)\s*[:：]?\s*([A-Za-z0-9][\w./\-]*)")


def _group_in(s):
    m = _GROUP_HEAD.search(s)
    return m.group(1) if m else ""


def parse_env(env):
    """-> (sites [{site,name,group,batch}], problems)"""
    sites, problems, heads = [], [], []
    group = batch = ""
    cur = None
    for line in env.splitlines():
        s = line.strip()
        if not s:
            continue
        codes = app.parse_sites(s)
        if "~" in s:
            problems.append("发布环境这行有删除线或 `~`，分不清还发不发：%s" % s[:80])
        b = _BATCH.search(s)
        if _EXCL.search(s) and (codes or not b):
            problems.append("发布环境这行像是排除或暂缓，机器人不替你判断：%s" % s[:80])
        if b and not codes:
            # 换批必须清掉上一批的分组，否则没写分组标题的站会继承错
            batch, group = "第%s批" % b.group(1), ""
        g = _group_in(s)
        if g or not codes:
            group = g            # 认不出的标题（「非台站」「中台线上」）清空分组：宁可报「未分组」拦下，也不继承上一组
        if not codes:
            if g or b or _COUNT.search(s):
                c = _COUNT.search(s)
                cur = {"line": s, "want": int(c.group(1)) if c else None, "n": 0}
                heads.append(cur)
            continue
        for code in codes:
            old = next((x for x in sites if x["site"] == code), None)
            if old:
                problems.append("%s 在发布环境里写了两次（「%s」和「%s」）" % (
                    code, old["group"] or "未分组", group or "未分组"))
                continue
            m = re.search(r"(?:→|->|=>|➔|⇒|➜|-)\s*([^\s,，、（(]+)\s*$", s) if len(codes) == 1 else None
            sites.append({"site": code, "name": m.group(1) if m else "", "group": group, "batch": batch})
            if cur:
                cur["n"] += 1
    for h in heads:
        if h["want"] is not None and h["want"] != h["n"]:
            problems.append("「%s」写的是 %d 个站，实际认出 %d 个" % (h["line"][:30], h["want"], h["n"]))
    return sites, problems


def parse_steps(steps):
    """-> (comps, others 别的项目的行, notes 其余步骤, problems)"""
    comps, others, notes, problems = [], [], [], []
    sec, cur, pend = "", None, None          # sec: v1 / other / ""；cur: 当前 V1 组件；pend: 写了名字还没给分支的

    def add(name, raw, expect, group):
        if not _VALUE.match(expect):
            problems.append("「%s」的分支看不懂：%s" % (raw, expect[:80]))
            return
        if group and group not in GROUPS:
            problems.append("「%s」的分组「%s」不认识（只认 中台 / 非中台）" % (raw, group))
            return
        for c in comps:
            if c["name"] == name and c["group"] == group:
                if c["expect"] != expect:
                    problems.append("「%s」%s写了两个分支：%s 和 %s" % (raw, group, c["expect"], expect))
                return
        comps.append({"key": "%s@%s@" % (name, group), "name": name, "expect": expect, "raw": raw,
                      "group": group, "site": ""})

    def flush():
        if pend:
            problems.append("「%s」没写分支" % pend)

    for line in steps.splitlines():
        s = line.strip().strip("*").strip()
        if not s:
            continue
        st = _STEP.match(s)
        if st:
            flush()
            cur = pend = None
            rest = s[st.end():].strip()
            sec = "v1" if _V1.search(rest) else ("other" if _OTHER_SEC.search(rest) else "")
            if not (_ARROW.search(rest) or _KW.search(rest)):
                notes.append(s)
                continue
            s = rest
        if "~" in s:
            problems.append("这行有删除线或 `~`，分不清还发不发：%s" % s[:80])
            continue
        # 「非中台版本分支： uat」「中台：feature/v3」：上一个组件的分组行
        arrow, kw = _ARROW.search(s), _KW.search(s)
        q = app._QUAL_LINE.match(s)
        if q and not arrow and "://" not in s:
            label = app.canon_group(re.sub(r"[（(][^）)]*[）)]", "", q.group("label")))
            if label in GROUPS and (cur or sec == "other"):
                if cur:
                    add(cur[0], cur[1], q.group("val"), label)
                    pend = None
                else:
                    others.append(s)
                continue
        if not (arrow or kw):
            bare = re.sub(r"[\s:：]+$", "", s)
            hit = None if ("://" in s or sec == "other" or _OTHER.match(bare)) else app.resolve_component(bare)[0]
            if hit:                               # 名字单独占一行，分支在下面
                flush()
                cur, pend = (hit, bare), bare
            else:
                notes.append(s)
            continue
        flush()
        cur = pend = None
        cut = min(m.start() for m in (arrow, kw) if m)
        name = re.sub(r"[\s:：]+$", "", s[:cut])
        if _OTHER.match(name):
            others.append(s)
            continue
        if sec == "other" and not re.match(r"(?i)\s*v1", name):
            others.append(s)                      # 写在「中台/工单」步骤下、又没标 V1：不是 V1 的
            continue
        if app.parse_sites(name):
            problems.append("只针对单个站的写法，请单独按视图发：%s" % s[:80])
            continue
        comp, not_here, _ = app.resolve_component(re.sub(r"[（(][^）)]*[）)]\s*$", "", name))
        if not_here:
            problems.append("「%s」在后台那套 Jenkins，机器人没配后台 Jenkins" % name)
            continue
        if not comp:
            problems.append("不认识的服务「%s」：%s" % (name or "（空）", s[:80]))
            continue
        val = _KW.sub("", _ARROW.sub("", s[cut:]), count=1)
        if _PAIRS.match(val):
            cur = (comp, name)
            for g, v in _PAIR.findall(val):
                add(comp, name, v, g)
            continue
        got, _ = app.parse_components(s)
        if got:
            cur = (comp, name)
            for c in got:
                if c["site"]:
                    problems.append("只针对单个站的写法，请单独按视图发：%s" % s[:80])
                else:
                    add(comp, name, c["expect"], c["group"])
        elif not re.sub(r"[\s:：]+", "", _KW.sub("", _ARROW.sub("", s[cut:]))):
            cur, pend = (comp, name), name        # 「web tag：」分支在下面几行
        else:
            problems.append("这行的分支看不懂：%s" % s[:80])
    flush()
    for n in dict.fromkeys(c["name"] for c in comps):
        gs = {c["group"] for c in comps if c["name"] == n}
        if "" in gs and len(gs) > 1:
            problems.append("「%s」既写了不分组的分支、又写了分组的分支" % next(c["raw"] for c in comps if c["name"] == n))
    return comps, others, notes, problems


def parse_post(raw):
    """Slack 消息原文 -> dict(comps, sites, others, notes, problems, batches)"""
    sec = split_sections(clean(raw))
    env = sec.get("发布环境", []) + sec.get("发布站点", []) + sec.get("发布商户", [])
    steps = sec.get("发布步骤", []) + sec.get("发布代码", [])
    if not env or not steps:
        return {"comps": [], "sites": [], "others": [], "notes": [], "batches": [],
                "problems": ["这条消息里没找到%s段：不是发布单，或者格式变了" % "、".join(
                    n for n, v in (("【发布环境】", env), ("【发布步骤】", steps)) if not v)]}
    sites, p1 = parse_env("\n".join(env))
    comps, others, notes, p2 = parse_steps("\n".join(steps))
    problems = p1 + p2
    if comps and not sites:
        problems.append("【发布环境】里没认出任何 AR 站点编号")
    for s in sites:
        for n in dict.fromkeys(c["name"] for c in comps):
            gs = {c["group"] for c in comps if c["name"] == n}
            if "" not in gs and s["group"] not in gs:
                problems.append("%s 是「%s」，但「%s」没写这一组的分支" % (
                    s["site"], s["group"] or "未分组", next(c["raw"] for c in comps if c["name"] == n)))
    return {"comps": comps, "sites": sites, "others": others, "notes": notes, "problems": problems,
            "batches": list(dict.fromkeys(s["batch"] for s in sites if s["batch"]))}


def sites_text(sites):
    """重拼成标准站点清单（看板/进度用 app.parse_groups 再解析）。没分组的放最前，免得继承到别的分组标题。"""
    out = []
    for g in ("",) + GROUPS:
        rows = [s for s in sites if s["group"] == g]
        if rows and g:
            out.append(g + "站")
        out += ["%s→%s" % (s["site"], s["name"] or s["site"].lower()) for s in rows]
    return "\n".join(out)


# ---------------------------------------------------------------- 一句话发版（12-25 他要的）：「ar013发一下feature/v3-uat」
# 编号后面常直接跟中文（ar013发一下），\b 在这里不成立，不能用 app.parse_sites
_SITE1 = re.compile(r"(?i)(?<![A-Za-z0-9])AR[-_ ]?0*(\d{1,4})(?!\d)")
_BARE = re.compile(r"(?<![A-Za-z0-9._/\-])(\d{3})(?=\s*(?:先|再|也|站|帮|麻烦|重新?|发))")      # 「046先发一下」
_BR1 = re.compile(r"(?i)(?<![A-Za-z0-9_./\-])((?:origin/)?(?:feature|masterBranch|release|hotfix|bugfix)/[A-Za-z0-9._/\-]+"
                  r"|(?:origin/)?master(?:_V[A-Za-z0-9._]+)?|(?:origin/)?(?:v3-)?uat|main-[0-9.]+)(?![A-Za-z0-9_/\-])")
_DO = re.compile(r"发|更新|部署")
_NO = re.compile(r"[?？]|吗|是不是|为什么|有没有|不发|别发|先别|先不|不要|不用|还没|没有?发|暂停|暂缓|回滚|撤回|取消|除了|除外")
_NOT_H5 = re.compile(r"后台|代理|工单|支付|代付|采集|开奖|中台|接口|数据库|(?i:\bsql\b)|定时")
_H5 = re.compile(r"(?i)前端|会员端|(?<![A-Za-z])h5(?![A-Za-z])")


def parse_oneline(raw):
    """一句话 -> {"sites","branch","names":[(组件,写法)],"notes"} 或 {"why": 看不懂的原因}。没写服务时 names 为空，由调用方定。"""
    t = re.sub(r"\s+", " ", clean(re.sub(r"<https?://[^>]*>", " ", raw or ""))).strip()
    notes = []
    sites = sorted({"AR" + m.group(1).zfill(3) for m in _SITE1.finditer(t)})
    brs = sorted({m.group(1).rstrip(".") for m in _BR1.finditer(t)})
    if not sites:
        bare = sorted(set(_BARE.findall(t)))
        if bare and brs:
            sites = ["AR" + x for x in bare]
            notes.append("原话只写了 %s，按 %s 处理" % ("、".join(bare), "、".join(sites)))
    if not sites:
        return {"why": "没写站点编号"}
    if not brs:
        return {"why": "没写分支"}
    if len(brs) > 1:
        return {"why": "写了多个分支（%s），分不清发哪个" % "、".join(brs)}
    if not _DO.search(t):
        return {"why": "没说要发布"}
    m = _NO.search(t)
    if m:
        return {"why": "里面有「%s」，像是提问或者不让发" % m.group(0)}
    names = []
    rest = _BR1.sub(" ", _SITE1.sub(" ", t))
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9_\-]*", rest):
        name, _, _ = app.resolve_component(tok)
        if name and name not in [n for n, _ in names]:
            names.append((name, tok))
    m = _H5.search(rest)
    if m and "Pages" not in [n for n, _ in names]:
        names.append(("Pages", m.group(0)))
    m = _NOT_H5.search(rest)
    if m:                                        # 「前端和后台都发一下」只认出一半比全认不出更危险
        return {"why": "提到了「%s」，看不准要发哪个服务" % m.group(0)}
    return {"sites": sites, "branch": brs[0], "names": names, "notes": notes}
