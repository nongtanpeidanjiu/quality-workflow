"""quality-workflow 的状态和判定逻辑。只用标准库，供 flow.py 和 hook_handler.py 共用。"""
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

FLOW_DIRNAME = ".flow"
PROTECTED = {"state.json", "config.json", "user-messages.jsonl", "active"}
WRITABLE_TASK_FILES = {"任务单.md"}
WRITABLE_TASK_DIRS = {"drafts", "evidence"}
ACTIVE = {"澄清中", "待确认", "执行中", "受阻", "待关闭"}
LOCKED_WRITE = {"澄清中", "待确认", "待关闭"}
# 平台自己的目录（记忆、设置）不算成果，也不拦。
PLATFORM_DIRS = {".workbuddy", ".codebuddy", ".claude"}
SKIP_DIRS = {".git", ".flow", "node_modules", "__pycache__", ".venv"} | PLATFORM_DIRS
SKIP_FILES = (".DS_Store", "Thumbs.db", "~$*", "*.tmp", ".~lock.*")
MAX_BASELINE_BYTES = 200 * 1024 * 1024
STOP_CAP = 3
GEN_START = "<!-- qflow:generated:start -->"
GEN_END = "<!-- qflow:generated:end -->"
EMPTY_MARK = "（待填写）"
NO_FILES = "（无文件成果）"
ITEM_TYPES = ("理解", "输入", "依据", "方法", "假设", "中间成果")
ITEM_LEVELS = ("决定性", "重要", "一般")
DECISIVE = "决定性"
ITEM_OK = ("已验证", "用户已确认", "未验证（用户同意继续）")
WAIVED = "未验证（用户同意继续）"
SHORT_QUOTE = 8
RECENT_KEEP = 30
RECENT_MAX_AGE = 24 * 3600


class FlowError(Exception):
    pass


def project_root(cwd=None):
    return os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd())


def flow_root(root):
    custom = os.environ.get("QFLOW_DIR")
    return os.path.realpath(custom) if custom else os.path.join(root, FLOW_DIRNAME)


def state_home():
    return os.path.realpath(os.environ.get("QFLOW_HOME") or os.path.expanduser("~/.quality-workflow"))


def improvements_path():
    return os.path.realpath(os.path.expanduser("~/.quality-workflow/improvements.md"))


def now():
    return time.time()


def norm(s):
    """路径比较用：统一 Unicode 形式；macOS 和 Windows 默认不区分大小写。"""
    s = unicodedata.normalize("NFC", s)
    return s.casefold() if sys.platform in ("darwin", "win32") else s


@contextlib.contextmanager
def flow_lock(root):
    """同一项目的状态读写串行化，防止并行子智能体互相覆盖。"""
    fr = flow_root(root)
    if fcntl is None or not os.path.isdir(fr):
        yield
        return
    with open(os.path.join(fr, ".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def fmt_time(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_json(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_config(root):
    cfg = read_json(os.path.join(flow_root(root), "config.json"), {})
    return cfg if isinstance(cfg, dict) else {}


# ---------- 任务定位 ----------

def task_dir(root, tid):
    return os.path.join(flow_root(root), "tasks", tid)


def load_task(root, tid):
    st = read_json(os.path.join(task_dir(root, tid), "state.json"))
    if not st:
        raise FlowError("找不到任务 %s" % tid)
    return st


RECORD_FILE = "进度记录.md"
RECORD_NOTE = "<!-- 确认记录和进度已移到同目录的 进度记录.md，由程序维护。 -->"


def save_task(root, st):
    st["updated"] = now()
    write_json(os.path.join(task_dir(root, st["id"]), "state.json"), st)
    # 状态已经存好。进度记录只是把状态再展示一遍，写不进去不能让整条命令失败。
    try:
        render_generated(root, st)
    except OSError as e:
        sys.stderr.write("提示：状态已保存，命令已成功，不需要重试。只是 %s 暂时写不进去（%s），下一条 qflow 命令会自动补写；"
                         "这期间用 qflow status 和 qflow item list 看最新状态。\n" % (RECORD_FILE, e.strerror or e))
    migrate_sheet(root, st)


def active_tasks(root):
    base = os.path.join(flow_root(root), "tasks")
    if not os.path.isdir(base):
        return []
    out = []
    for name in sorted(os.listdir(base)):
        path = os.path.join(base, name, "state.json")
        if not os.path.exists(path):
            continue
        st = read_json(path)
        if not isinstance(st, dict) or "status" not in st or "items" not in st:
            raise FlowError("任务 %s 的状态文件已损坏，流程无法判断。请检查 %s。" % (name, path))
        if st.get("status") in ACTIVE:
            out.append(st)
    return out


def resolve_task(root, tid=None):
    """返回 (state, error)。多个活动任务且没有指定时不猜。"""
    if tid:
        return load_task(root, tid), None
    tasks = active_tasks(root)
    if not tasks:
        return None, None
    if len(tasks) == 1:
        return tasks[0], None
    pin = None
    try:
        with open(os.path.join(flow_root(root), "active"), encoding="utf-8") as f:
            pin = f.read().strip()
    except OSError:
        pass
    for t in tasks:
        if t["id"] == pin:
            return t, None
    return None, "有多个进行中的任务（%s），请用 qflow use <编号> 指定。" % "、".join(t["id"] for t in tasks)


# ---------- 用户原话校验 ----------

def recent_path(root):
    return os.path.join(state_home(), "recent-messages", text_hash(root)[:16] + ".jsonl")


def log_user_message(root, text, ts=None, extra=None):
    """建档后记入任务目录。建档前只在本机暂存最近几条，建档时导入，这样最初的要求也能被引用。"""
    entry = json.dumps(dict({"ts": ts if ts is not None else now(), "text": text}, **(extra or {})), ensure_ascii=False) + "\n"
    fr = flow_root(root)
    if os.path.isdir(fr):
        with open(os.path.join(fr, "user-messages.jsonl"), "a", encoding="utf-8") as f:
            f.write(entry)
        return
    path = recent_path(root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    lines = (lines + [entry])[-RECENT_KEEP:]
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def direct_path(root, kind):
    return os.path.join(state_home(), "direct", "%s-%s.json" % (text_hash(root)[:16], kind))


def mark_prompt(root):
    """记下用户最近一次发消息的时间。“直接做”的声明只对这条消息有效。"""
    write_json(direct_path(root, "prompt"), {"ts": now()})


def direct_declared(root):
    d = read_json(direct_path(root, "declared"))
    if not d:
        return None
    last = (read_json(direct_path(root, "prompt")) or {}).get("ts", 0)
    return d if d.get("ts", 0) > last else None


def find_user_quote(root, quote, after=0, literal=False):
    """在任务记录和建档前的暂存里找用户原话。"""
    for path in (os.path.join(flow_root(root), "user-messages.jsonl"), recent_path(root)):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    message = m.get("text") or ""
                    if m.get("ts", 0) <= after or not quote_matches(quote, message):
                        continue
                    # 路径里的空格、全半角有意义，不能按普通回复的宽松规则认作同一地址。
                    if literal and unicodedata.normalize("NFC", quote.strip()) not in unicodedata.normalize("NFC", message):
                        continue
                    return m.get("ts")
        except OSError:
            continue
    return None


def import_recent_messages(root):
    path = recent_path(root)
    if not os.path.isfile(path):
        return
    keep = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if now() - m.get("ts", 0) <= RECENT_MAX_AGE:
                keep.append(json.dumps(m, ensure_ascii=False) + "\n")
    fr = flow_root(root)
    os.makedirs(fr, exist_ok=True)
    with open(os.path.join(fr, "user-messages.jsonl"), "a", encoding="utf-8") as f:
        f.writelines(keep)
    os.remove(path)


QUOTE_MARKS = "\"'“”‘’「」『』《》〈〉`"


def _norm(s):
    """比较原话时忽略空白、全半角和引号写法的差别。"""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\s+", "", s).translate({ord(c): None for c in QUOTE_MARKS})


CLAUSE_SPLIT = re.compile(r"[，,。.！!？?；;：:、\n]+")


def _clauses(text):
    text = unicodedata.normalize("NFKC", text or "")
    return {_norm(p) for p in CLAUSE_SPLIT.split(text) if _norm(p)}


def quote_matches(quote, message):
    """原话必须等于整条消息，或其中一个完整分句，防止从“我不同意”里摘出“同意”。"""
    stripped = CLAUSE_SPLIT.sub("", unicodedata.normalize("NFKC", quote or ""))
    if not _norm(stripped):
        return False
    if _norm(quote) == _norm(message):
        return True
    parts = _clauses(quote)
    return bool(parts) and parts <= _clauses(message)


def verify_quote(root, quote, after, short_after=None):
    """原话必须真实出现在用户消息记录中，并且晚于 after。
    short_after：很短的话（如“好的”）必须晚于这个时间，防止拿更早的一句应答充当确认。"""
    if short_after is not None and len(_norm(CLAUSE_SPLIT.sub("", unicodedata.normalize("NFKC", quote or "")))) < SHORT_QUOTE:
        after = max(after, short_after)
    early = None
    if not _norm(quote):
        raise FlowError("需要填写用户原话（--quote），请填用户回复的完整句子。")
    # 用户分几条回答的（比如点了几个选项），可以用分号把几条连起来引用，每一条都要是用户的原话。
    parts = [x for x in re.split(r"[；;\n]+", quote) if _norm(x)]
    if len(parts) > 1:
        times = []
        for part in parts:
            try:
                times.append(verify_quote(root, part, after, short_after))
            except FlowError:
                raise FlowError("“%s”不是 %s 之后用户说过的话。几条回答用分号连起来引用时，每一条都要是用户的原话，不要加上问题的标题或自己的概括。" % (part.strip(), fmt_time(after)))
        return max(times)
    try:
        with open(os.path.join(flow_root(root), "user-messages.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if quote_matches(quote, m.get("text")):
                    if m.get("ts", 0) > after:
                        return m["ts"]
                    early = m.get("ts", 0)
    except OSError:
        pass
    if early is not None:
        raise FlowError("找到了这句话，但它是 %s 说的，早于 %s。这里要的是 %s 之后用户的新回复：把需要用户确认的内容发给用户，等用户回复后再引用。"
                        "来回切换任务状态不会让这句话重新生效。" % (fmt_time(early), fmt_time(after), fmt_time(after)))
    raise FlowError("这句话不是 %s 之后用户说的完整句子。请先得到用户的回复，再引用完整原话。"
                    "用户分几条回答的（比如点了几个选项），可以用分号把几条原话连起来引用，不要加上问题的标题。" % fmt_time(after))


# ---------- 任务单解析 ----------

def read_sheet(root, st):
    path = os.path.join(task_dir(root, st["id"]), "任务单.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


def sections(text):
    # 旧版本写在任务单末尾的记录，以及迁移后留下的那句说明，都不算任务单的内容。
    body = re.sub(re.escape(GEN_START) + r".*?" + re.escape(GEN_END), "", text, flags=re.S).replace(RECORD_NOTE, "")
    out, cur = {}, None
    for line in body.splitlines():
        m = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def section_filled(text):
    return bool(text) and EMPTY_MARK not in text


def bullets(text):
    items = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
        if m:
            items.append(m.group(1).strip("`").strip())
    return items


def parse_table(text):
    rows = [l.strip() for l in (text or "").splitlines() if l.strip().startswith("|")]
    if len(rows) < 2:
        return [], []
    split = lambda r: [c.strip() for c in r.strip("|").split("|")]
    head = split(rows[0])
    data = []
    for r in rows[1:]:
        if re.match(r"^\|[\s:|-]+\|$", r):
            continue
        cells = split(r)
        if any(c and EMPTY_MARK not in c for c in cells):
            data.append(dict(zip(head, cells)))
    return head, data


def path_items(text, label):
    """路径节只接受“- 路径”。解析不了就报错，不能悄悄当成空。"""
    if not section_filled(text or "x"):
        return []
    items = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        m = re.match(r"^\s*[-*]\s+(.+?)\s*$", line)
        raw = m.group(1).strip() if m else ""
        quoted = re.fullmatch(r"`([^`]+)`", raw)
        item = (quoted.group(1) if quoted else raw).strip()
        if not item or (not quoted and item not in (NO_FILES, "无") and re.search(r"[\s（）()，,。；;：]", item)):
            raise FlowError("“%s”每行只能写一个路径，如 - docs/guide.md，说明文字放到别处：%s" % (label, line.strip()))
        items.append(item)
    return items


def parse_items(text):
    """关键项清单：编号、要素、类型、级别、谁验证、怎么验证。"""
    _, rows = parse_table(text)
    items, seen = [], set()
    for r in rows:
        iid = (r.get("编号") or "").strip()
        if not iid:
            continue
        if not re.fullmatch(r"K\d+", iid):
            raise FlowError("关键项编号要写成 K1、K2 这样：%s" % iid)
        if iid in seen:
            raise FlowError("关键项编号重复：%s" % iid)
        seen.add(iid)
        typ, level = (r.get("类型") or "").strip(), (r.get("级别") or "").strip()
        who, how = (r.get("谁验证") or "").strip(), (r.get("怎么验证") or "").strip()
        if not (r.get("要素") or "").strip():
            raise FlowError("关键项 %s 没写要素。" % iid)
        if typ not in ITEM_TYPES:
            raise FlowError("关键项 %s 的类型只能是：%s" % (iid, "、".join(ITEM_TYPES)))
        if level not in ITEM_LEVELS:
            raise FlowError("关键项 %s 的级别只能是：%s" % (iid, "、".join(ITEM_LEVELS)))
        if level == DECISIVE:
            if who not in ("用户", "智能体"):
                raise FlowError("决定性的项 %s 要写明谁验证：用户（答案只在用户那里）或 智能体（可以客观核对）。" % iid)
            if not how:
                raise FlowError("决定性的项 %s 要写明怎么验证。" % iid)
        items.append({"id": iid, "name": r["要素"].strip(), "type": typ, "level": level, "verifier": who, "method": how})
    return items


def checklist_key(text):
    """只绑定检查员要核对的清单和步骤，不因增补进度说明而失效。"""
    sec = sections(text)
    return text_hash(json.dumps([sec.get("关键项清单"), sec.get("步骤和控制点")]))


def parse_sheet(text):
    sec = sections(text)
    _, steps = parse_table(sec.get("步骤和控制点"))
    criteria = {s.get("编号", ""): s.get("判定标准", "") for s in steps}
    uses = {s.get("编号", ""): re.findall(r"K\d+", s.get("用到的关键项", "") or "") for s in steps}
    items = parse_items(sec.get("关键项清单"))
    intermediate = {i["id"] for i in items if i["type"] == "中间成果"}
    outputs = {s.get("编号", ""): [k for k in re.findall(r"K\d+", s.get("产出", "")) if k in intermediate] for s in steps}
    allowed = path_items(sec.get("允许改动"), "允许改动")
    return {
        "goal": sec.get("目标", ""),
        "not_doing": sec.get("不做", ""),
        "success": sec.get("成功标准", ""),
        "allowed": [] if allowed == [NO_FILES] else allowed,
        "no_file_output": allowed == [NO_FILES],
        "forbidden": [b for b in path_items(sec.get("禁止改动"), "禁止改动") if b != "无"],
        "signature_extra": [sec.get("要做", ""), sec.get("必须满足", ""), sec.get("反例", "")],
        "steps": [s.get("编号", "") for s in steps if s.get("编号")],
        "criteria": criteria,
        "uses": uses,
        "outputs": outputs, "items": items, "checklist": checklist_key(text),
    }


REQUIRED_HEADINGS = ["目标", "要做", "不做", "允许改动", "成功标准", "反例", "关键项清单", "步骤和控制点"]
ALL_HEADINGS = REQUIRED_HEADINGS + ["禁止改动", "必须满足", "需要用户确认或提供的", "假设和待定", "潜在需求", "资料", "决定和变更"]


def check_sheet_complete(text):
    sec = sections(text)
    gone = [h for h in ALL_HEADINGS if h not in sec]
    if gone:
        raise FlowError("任务单缺少固定标题：%s" % "、".join(gone))
    missing = [h for h in REQUIRED_HEADINGS if not section_filled(sec.get(h, ""))]
    if missing:
        raise FlowError("任务单这些部分还没写：%s" % "、".join(missing))
    parsed = parse_sheet(text)
    if not parsed["steps"]:
        raise FlowError("“步骤和控制点”至少要有一行，并写明编号。")
    empty = [k for k, v in parsed["criteria"].items() if not v]
    if empty:
        raise FlowError("这些步骤没写判定标准：%s" % "、".join(empty))
    if not parsed["allowed"] and not parsed["no_file_output"]:
        raise FlowError("“允许改动”要列出路径；没有文件成果时写 - %s。" % NO_FILES)
    if not any(i["type"] == "理解" and i["level"] == DECISIVE and i["verifier"] == "用户" for i in parsed["items"]):
        raise FlowError("关键项清单里至少要有一项类型为“理解”、由用户验证的决定性的项：要做成什么、给谁用、用来做什么。对用户意思的理解只有用户能确认，不能自己核对通过。")
    ids = {i["id"] for i in parsed["items"]}
    for sid, ks in parsed["uses"].items():
        bad = [k for k in ks if k not in ids]
        if bad:
            raise FlowError("步骤 %s 用到的关键项不在清单里：%s" % (sid, "、".join(bad)))
    return parsed


def apply_parsed(st, parsed):
    st["checklist"] = parsed["checklist"]
    st["scope"] = {"allowed": parsed["allowed"], "forbidden": parsed["forbidden"], "no_file_output": parsed["no_file_output"]}
    st["inject"] = {"goal": parsed["goal"], "not_doing": parsed["not_doing"], "success": parsed["success"]}
    st["criteria_hash"] = text_hash(json.dumps(parsed["criteria"], ensure_ascii=False, sort_keys=True))
    existing = {s["id"]: s for s in st.get("steps", [])}
    new_steps = []
    for sid in parsed["steps"]:
        step = existing.get(sid) or {"id": sid, "status": "待开始"}
        step["uses"] = parsed["uses"].get(sid, [])
        step["outputs"] = parsed["outputs"].get(sid, [])
        new_steps.append(step)
    st["steps"] = new_steps


# ---------- 关键项 ----------

def item_ok(root, st, it):
    """已验证或已确认，并且证据文件没有被改动。"""
    if it.get("status") not in ITEM_OK:
        return False
    ev = it.get("evidence")
    if ev:
        path = os.path.join(task_dir(root, st["id"]), "evidence", ev["file"])
        if not os.path.isfile(path) or sha(path) != ev["hash"]:
            return False
    return True


def pending_decisive(root, st, ids=None):
    if ids is not None:
        # 直接使用测算表时，原始证据也必须仍然有效。
        ids = set(ids)
        while True:
            n = len(ids)
            for step in st.get("steps", []):
                if ids.intersection(step.get("outputs", [])):
                    ids.update(step["uses"])
            if n == len(ids):
                break
    return [i for i in st.get("items", []) if i["level"] == DECISIVE and (ids is None or i["id"] in ids) and not item_ok(root, st, i)]


def mark_steps_recheck(st, item_ids, failed=False):
    """沿“用到的关键项 → 产出（K编号）”追到下游。缺少关联时保守复核。"""
    dirty = set(item_ids)
    if not dirty and not failed:
        return []
    steps = st.get("steps", [])
    linked = {k for s in steps for k in s.get("uses", []) + s.get("outputs", [])}
    produced = {k for s in steps for k in s.get("outputs", [])}
    unknown = {i["id"] for i in st["items"] if i["type"] == "中间成果" and i["id"] not in produced}
    full = failed and (not dirty or not dirty <= linked or bool(unknown & linked))
    if dirty:
        dirty.update(unknown & linked)
    affected = set()
    while True:
        n = len(dirty)
        for s in steps:
            outputs = s.get("outputs", [])
            if full or dirty.intersection(s.get("uses", []) + outputs):
                affected.add(s["id"])
                dirty.update(outputs)
        if len(dirty) == n:
            break
    for i in st["items"]:
        if i["id"] in dirty:
            i["status"] = "待验证"
            for key in ("evidence", "quote", "verified_ts"):
                i.pop(key, None)
    for s in steps:
        if s["id"] in affected and s["status"] in ("待核验", "通过"):
            s["status"] = "不合格" if failed else "需复核"
    return sorted(dirty)


def sync_items(st, rows, approved=False):
    """把任务单里的关键项清单同步到状态。返回 (被重置的编号, 需要用户同意的降级或删除)。"""
    old = {i["id"]: i for i in st.get("items", [])}
    confirmed = bool(st.get("direction_confirm"))
    out, reset, need = [], [], []
    for r in rows:
        cur = old.pop(r["id"], None)
        if cur is None:
            out.append(dict(r, status="待验证", created=now()))
            continue
        if confirmed and cur["level"] == DECISIVE and r["level"] != DECISIVE:
            need.append("%s 从决定性降为%s" % (r["id"], r["level"]))
        if any(cur.get(key) != r[key] for key in ("name", "type", "level", "verifier", "method")):
            reset.append(r["id"])
            cur["created"] = now()
        cur.update(name=r["name"], type=r["type"], level=r["level"], verifier=r["verifier"], method=r["method"])
        out.append(cur)
    for iid, cur in old.items():
        if confirmed and cur["level"] == DECISIVE:
            need.append("%s 被删除" % iid)
    if need and not approved:
        raise FlowError("降低或删除决定性的项要用户同意：%s。请用 qflow change --note 说明 --quote 用户原话。" % "；".join(need))
    st["items"] = out
    return mark_steps_recheck(st, reset), need


def items_digest(st):
    rows = [[i["id"], i["name"], i["level"], i["type"], i["verifier"], i["method"], i.get("status"), (i.get("evidence") or {}).get("file"), (i.get("evidence") or {}).get("hash"), i.get("quote")] for i in st.get("items", []) if i["level"] == DECISIVE]
    return text_hash(json.dumps(rows, ensure_ascii=False, sort_keys=True))


def page_signature(parsed):
    return text_hash(json.dumps([direction_signature(parsed), parsed["checklist"]]))


def direction_signature(parsed):
    """需要用户重新确认的只有目标、范围和成功标准。步骤怎么排、每步怎么判定，由执行者调整并记录。"""
    return text_hash(json.dumps([parsed["goal"], parsed["not_doing"], parsed["success"], parsed["allowed"], parsed["forbidden"], parsed["signature_extra"]], ensure_ascii=False, sort_keys=True))


# ---------- 路径和指纹 ----------

def rel_to(root, path, cwd=None):
    p = path if os.path.isabs(path) else os.path.join(cwd or root, path)
    real = os.path.realpath(p)
    try:
        rel = os.path.relpath(real, root)
    except ValueError:
        return None, real
    if rel == ".." or rel.startswith(".." + os.sep):
        return None, real
    return unicodedata.normalize("NFC", rel.replace(os.sep, "/")), real


def match_pattern(rel, pat):
    rel = norm(rel)
    pat = norm(pat.strip())
    if pat in (".", "./", "**", "*"):
        return True
    pat = pat[2:] if pat.startswith("./") else pat
    if pat.endswith("/"):
        return rel.startswith(pat)
    if rel == pat or rel.startswith(pat + "/"):
        return True
    return fnmatch.fnmatch(rel, pat)


def localize_pattern(pat, root):
    """任务单里写了项目内的绝对路径时，换成相对项目的路径再比对。项目外路径只用于另存，不授予普通编辑权限。"""
    raw = (pat or "").strip()
    if not root or not os.path.isabs(os.path.expanduser(raw)):
        return pat
    full = os.path.realpath(os.path.expanduser(raw))
    base = os.path.realpath(root)
    if norm(full) == norm(base):
        return "."
    if not norm(full).startswith(norm(base) + os.sep):
        return pat
    out = os.path.relpath(full, base).replace(os.sep, "/")
    return out + "/" if raw.endswith(("/", "\\")) else out


def matches_any(rel, patterns, root=None):
    return any(match_pattern(rel, localize_pattern(p, root)) for p in patterns or [])


def in_temp(real):
    for base in {tempfile.gettempdir(), "/tmp", "/private/tmp"}:
        b = os.path.realpath(base)
        if real == b or real.startswith(b + os.sep):
            return True
    return False


def skip_dirs(root):
    extra = load_config(root).get("exclude") or []
    return SKIP_DIRS | {x.rstrip("/") for x in extra if isinstance(x, str)}


def scan_project(root):
    """全项目指纹，用修改时间和大小做缓存，避免每次重算。"""
    cache_path = os.path.join(flow_root(root), "hash-cache.json")
    cache = read_json(cache_path, {}) or {}
    new_cache, out = {}, {}
    skip = skip_dirs(root)
    fr = os.path.realpath(flow_root(root))
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip and os.path.realpath(os.path.join(dirpath, d)) != fr]
        for fn in filenames:
            if any(fnmatch.fnmatch(fn, p) for p in SKIP_FILES):
                continue
            full = os.path.join(dirpath, fn)
            if not os.path.isfile(full):
                continue
            rel = unicodedata.normalize("NFC", os.path.relpath(full, root).replace(os.sep, "/"))
            stat = os.stat(full)
            key = [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]
            hit = cache.get(rel)
            digest = hit[1] if hit and hit[0] == key else sha(full)
            new_cache[rel] = [key, digest]
            out[rel] = digest
    if os.path.isdir(fr):
        write_json(cache_path, new_cache)
    return out


def output_hashes(st):
    """只检查本任务实际另存的文件，不扫描外部目录，不跟随被替换的链接。"""
    current = {}
    for path in st.get("outputs", {}):
        try:
            current[path] = sha(path) if os.path.realpath(path) == path and os.path.isfile(path) else None
        except OSError:
            current[path] = None
    return current


def diff_fingerprints(root, st):
    rec = st.get("fingerprints", {})
    cur = scan_project(root)
    diffs = {}
    for rel, h in cur.items():
        if rec.get(rel) != h:
            diffs[rel] = "改动" if rel in rec else "新增"
    for rel in rec:
        if rel not in cur:
            diffs[rel] = "删除"
    for path, digest in output_hashes(st).items():
        if digest != st["outputs"][path]:
            diffs[path] = "改动" if digest else "缺失或无法读取"
    return diffs


def in_scope(st, rel, root=None):
    scope = st.get("scope", {})
    return matches_any(rel, scope.get("allowed"), root) and not matches_any(rel, scope.get("forbidden"), root)


def outcome_digest(root, st):
    """检查结论绑定范围内的成果和快照；范围外差异由差异检查单独阻止。"""
    cur = {k: v for k, v in scan_project(root).items() if in_scope(st, k, root)}
    cur.update(output_hashes(st))
    return text_hash(json.dumps([cur, st.get("snapshots", {})], sort_keys=True))


def git_head(root):
    try:
        r = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def make_baseline(root, st):
    """首次确认时记录全项目指纹。范围内文件另存副本，保证未提交的改动也能恢复。"""
    if not st.get("baseline"):
        st["fingerprints"] = scan_project(root)
    base = os.path.join(task_dir(root, st["id"]), "baseline", "v%d" % st["req_version"])
    total = 0
    skipped = []
    for rel in st["fingerprints"]:
        src = os.path.join(root, rel)
        if not in_scope(st, rel, root) or not os.path.isfile(src):
            continue
        total += os.path.getsize(src)
        if total > MAX_BASELINE_BYTES:
            skipped.append(rel)
            continue
        dst = os.path.join(base, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    st["baseline"] = {"version": st["req_version"], "git_head": git_head(root) if os.path.isdir(os.path.join(root, ".git")) else None, "too_large_to_copy": skipped}


# ---------- 检查记录 ----------

def latest_check(st, ctype):
    found = [c for c in st.get("checks", []) if c.get("type") == ctype]
    return found[-1] if found else None


def checks_valid(root, st, ctype="交付", step=None):
    if not st.get("checks"):
        return []
    if ctype == "交付" and (pending_decisive(root, st) or st.get("checklist") != checklist_key(read_sheet(root, st))):
        return []
    digest = outcome_digest(root, st)
    idigest = items_digest(st)
    out = []
    for c in st.get("checks", []):
        if c.get("type") != ctype or (step and c.get("step") != step):
            continue
        if c.get("req_version") == st["req_version"] and c.get("outcome") == digest and c.get("items") == idigest:
            out.append(c)
    return out


def latest_valid_verdict(root, st):
    valid = checks_valid(root, st)
    return valid[-1].get("verdict") if valid else None


def has_valid_pass(root, st):
    last = latest_check(st, "交付")
    return bool(last and last.get("verdict") in ("通过", "用户裁定通过") and last in checks_valid(root, st))


def steps_ready(st):
    steps = st.get("steps", [])
    if not steps:
        return False
    return all(s["status"] in ("待核验", "通过") for s in steps)


def open_blockers(st):
    """阻断问题未解决，或重要问题还没定去向，都不能关闭。"""
    out = []
    for i in st.get("issues", []):
        if i["status"] != "开放":
            continue
        if i["level"] == "阻断" or (i["level"] == "重要" and not i.get("disposition")):
            out.append(i)
    return out


# ---------- 任务单生成段 ----------

def record_text(root, st):
    lines = ["# 进度记录（程序生成，请勿修改）", "",
             "这份文件由 qflow 命令自动更新，记录确认情况、关键项的验证情况和各类变更。任务的目标、范围和关键项清单在同目录的 任务单.md 里。", "",
             "## 确认记录和当前进度", ""]
    lines.append("- 任务状态：%s" % st["status"])
    lines.append("- 需求版本：v%d" % st["req_version"])
    for key, label in (("direction_confirm", "确认页确认"), ("result_confirm", "成果确认")):
        c = st.get(key)
        if c:
            lines.append("- %s：v%d，%s，原话：%s" % (label, c["version"], fmt_time(c["ts"]), c.get("quote") or "各项已分别引用用户原话"))
    for c in st.get("checks", []):
        if c.get("type") == "清单" and c.get("verdict") == "用户裁定":
            lines.append("- 清单检查：用户裁定按当时的清单开工（%s），原话：%s。检查员报告 %s 里的问题，交付检查时要逐条再核对。"
                         % (fmt_time(c["ts"]), c.get("quote") or "—", c.get("report") or "—"))
    u = st.get("understood")
    if u:
        lines.append("- 开工前的复述：%s" % u["text"].replace("\n", " "))
        lines.append("- 用户对复述的回复：%s（%s）" % (u["quote"], fmt_time(u["ts"])))
    if st.get("steps"):
        lines.append("- 步骤：" + "；".join("%s %s" % (s["id"], s["status"]) for s in st["steps"]))
    for output in st.get("output_history", []):
        lines.append("- 另存 %d 个文件到 %s，用户原话为“%s”" % (output["count"], output["directory"], output["quote"]))
    if st.get("items"):
        lines += ["", "### 关键项验证记录", "", "| 编号 | 要素 | 级别 | 谁验证 | 状态 | 证据或用户原话 |", "|---|---|---|---|---|---|"]
        for i in st["items"]:
            proof = i.get("quote") or ((i.get("evidence") or {}).get("file") and "evidence/" + i["evidence"]["file"]) or "—"
            status = i.get("status") or "待验证"
            if i["level"] == DECISIVE and status in ITEM_OK and not item_ok(root, st, i):
                status = "需复核（证据被改动）"
            lines.append("| %s | %s | %s | %s | %s | %s |" % (i["id"], i["name"], i["level"], i.get("verifier") or "—", status if i["level"] == DECISIVE else "—", proof))
    if st.get("issues"):
        lines += ["", "### 问题记录", "", "| 编号 | 级别 | 问题 | 去向 | 状态 | 退回次数 |", "|---|---|---|---|---|---|"]
        for i in st["issues"]:
            lines.append("| %s | %s | %s | %s | %s | %d |" % (i["id"], i["level"], i["text"], i.get("disposition") or "—", i["status"], i.get("bounces", 0)))
    if st.get("light_changes"):
        lines += ["", "### 小改动记录（声明没有动决定性的项，检查员和用户要核对）", "", "| 说明 | 改动的文件 |", "|---|---|"]
        for x in st["light_changes"]:
            lines.append("| %s | %s |" % (x["note"], "、".join(x.get("files") or []) or "—"))
    if st.get("accepted_diffs"):
        lines += ["", "### 差异记录（检查员要核对）", "", "| 路径 | 来源 | 理由 | 用户原话 |", "|---|---|---|---|"]
        for x in st["accepted_diffs"]:
            lines.append("| %s | %s | %s | %s |" % (x["path"], x["source"], x["reason"], x.get("quote") or "—"))
    return "\n".join(lines) + "\n"


def render_generated(root, st):
    """把确认记录和进度写到单独的 进度记录.md。

    不写进 任务单.md：任务单是智能体和用户会打开、编辑的文件，在 Windows 上被编辑器、预览窗口
    或杀毒软件打开着时，程序覆盖写会报没有权限。进度记录只由程序写，不会有这个问题。
    """
    d = task_dir(root, st["id"])
    if not os.path.isfile(os.path.join(d, "任务单.md")):
        return
    path = os.path.join(d, RECORD_FILE)
    text = record_text(root, st)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return
    except OSError:
        pass
    last = None
    for attempt in range(4):  # 被别的程序短暂占用（比如杀毒软件正在扫描）时，等一下再试
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
            return
        except OSError as e:
            last = e
            try:
                os.remove(tmp)
            except OSError:
                pass
            time.sleep(0.25)
    raise last


def migrate_sheet(root, st):
    """旧版本把记录写在任务单末尾。升级后把那一段换成一句说明；任务单写不进去就留着，不影响使用。"""
    path = os.path.join(task_dir(root, st["id"]), "任务单.md")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if GEN_START not in text or GEN_END not in text:
            return
        new = re.sub(re.escape(GEN_START) + r".*?" + re.escape(GEN_END), lambda m: RECORD_NOTE, text, flags=re.S)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
    except OSError:
        pass
