#!/usr/bin/env python3
"""qflow：任务状态和关卡。状态只通过这个脚本修改。"""
import argparse
import json
import os
import re
import shutil
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from flowlib import *  # noqa: F401,F403
import flowlib as L

ROOT_ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "quality-workflow", "assets")
VERDICTS = {"通过", "不通过", "弃权"}
ISSUE_DISPOSITIONS = {
    "阻断": {"修复", "交用户决定"},
    "重要": {"修复", "延后", "交用户决定"},
    "建议": {"修复", "只记录"},
}


def die(msg):
    raise L.FlowError(msg)


def transition(st, target, reason=""):
    st.setdefault("history", []).append({"from": st["status"], "to": target, "ts": L.now(), "reason": reason})
    st["status"] = target
    st["last_transition"] = L.now()
    st["stop_blocks"] = 0


def get_task(root, a):
    if getattr(a, "task", None):
        return L.load_task(root, a.task)
    pin = os.path.join(L.flow_root(root), "active")
    if os.path.isfile(pin):
        with open(pin, encoding="utf-8") as f:
            tid = f.read().strip()
        candidate = L.read_json(os.path.join(L.task_dir(root, tid), "state.json"))
        if candidate and (candidate.get("status") in L.ACTIVE or candidate.get("status") == "已暂停"):
            return candidate
    st, err = L.resolve_task(root)
    if err:
        die(err)
    if not st:
        die("没有进行中的任务。用 qflow start 建档。")
    return st


def cmd_start(root, a):
    fr = L.flow_root(root)
    others = L.active_tasks(root)
    tid = time.strftime("%Y%m%d") + "-" + re.sub(r"[^\w-]+", "-", a.title or "task").strip("-")[:30]
    base = tid
    n = 1
    while os.path.exists(L.task_dir(root, tid)):
        n += 1
        tid = "%s-%d" % (base, n)
    d = L.task_dir(root, tid)
    for sub in ("evidence", "drafts"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    shutil.copy(os.path.join(ROOT_ASSETS, "任务单模板.md"), os.path.join(d, "任务单.md"))
    L.import_recent_messages(root)
    t = L.now()
    st = {
        "id": tid, "title": a.title or "", "status": "澄清中", "created": t, "last_transition": t,
        "output_since": (L.read_json(L.direct_path(root, "prompt")) or {}).get("ts", t),
        "items": [], "req_version": 1, "request": a.request or "",
        "scope": {"allowed": [], "forbidden": [], "no_file_output": False}, "inject": {},
        "understood": None, "direction_confirm": None, "result_confirm": None, "review": False, "steps": [], "issues": [], "fingerprints": {},
        "pending_diffs": {}, "checks": [], "captured": [], "history": [], "changes": [], "stop_blocks": 0, "unverified": False,
    }
    L.save_task(root, st)
    os.makedirs(fr, exist_ok=True)
    with open(os.path.join(fr, "active"), "w", encoding="utf-8") as f:
        f.write(tid)
    gitdir = os.path.join(root, ".git")
    if not os.environ.get("QFLOW_DIR") and os.path.isdir(gitdir):
        exclude = os.path.join(gitdir, "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        existing = ""
        if os.path.isfile(exclude):
            with open(exclude, encoding="utf-8") as f:
                existing = f.read()
        if ".flow/" not in existing:
            with open(exclude, "a", encoding="utf-8") as f:
                f.write("\n.flow/\n")
    print("已建档：%s\n任务单：%s\n进度记录：%s（程序自动更新，不要手改）" % (tid, os.path.join(d, "任务单.md"), os.path.join(d, L.RECORD_FILE)))
    if others:
        print("注意：还有进行中的任务（%s），现在的写入规则按新任务判断。需要切回时用 qflow use。" % "、".join(t["id"] for t in others))


NOT_SMALL = "不算小事的情况：要写文档或方案但用户没说给谁用、用来做什么；要统计或计算，而口径、范围要用户定；要依据外部规定或资料来改；要改多个文件或分几步做。这些要建档：qflow start。"


def cmd_direct(root, a):
    """声明这件事可以直接做。没有任务记录时，写文件前必须先声明，声明只对用户的这条消息有效。"""
    if L.active_tasks(root):
        die("已经有进行中的任务，按任务的流程做，不需要这个声明。")
    restate, items, checked = (a.restate or "").strip(), (a.items or "").strip(), (a.checked or "").strip()
    if len(restate) < 6:
        die("--restate 要用一句话复述用户要你做什么。")
    if not items:
        die("--items 要写这件事的结果由什么决定（数据、数字、事实、引用、算法、对用户意思的理解）；确实没有就写“无”。")
    if items != "无" and not checked:
        die("有决定结果的东西，就要写明当场怎么核对的（--checked）。当场核对不了，或者要用户来定，就不是小事。" + NOT_SMALL)
    if L.find_user_quote(root, a.quote) is None:
        die("--quote 要填用户说清这件事的那句原话（整条消息或其中完整的一句）。找不到这样一句，说明用户的意思还没说清，不能直接做。" + NOT_SMALL)
    L.write_json(L.direct_path(root, "declared"), {"ts": L.now(), "restate": restate, "items": items, "checked": checked, "quote": a.quote})
    log = os.path.join(L.state_home(), "direct", "log.jsonl")
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": L.now(), "project": root, "restate": restate, "items": items, "checked": checked, "quote": a.quote}, ensure_ascii=False) + "\n")
    print("已记录：这件事直接做。只对用户的这条消息有效。做完后用一两句话告诉用户做了什么、怎么核对的，并说明没有经过人工确认。")
    print("提醒：" + NOT_SMALL)


def cmd_quote_check(root, a):
    """核对一句话是不是用户说过的。卸载这类只能由用户决定的操作用它把关。"""
    if L.find_user_quote(root, a.quote) is None:
        die("没有找到用户说过这句话。")
    print("核对通过。")


def cmd_use(root, a):
    L.load_task(root, a.id)
    with open(os.path.join(L.flow_root(root), "active"), "w", encoding="utf-8") as f:
        f.write(a.id)
    print("当前任务：%s" % a.id)


def item_line(root, st, i):
    status = i.get("status") or "待验证"
    if i["level"] == L.DECISIVE and status in L.ITEM_OK and not L.item_ok(root, st, i):
        status = "需复核（证据被改动）"
    return "关键项 %s（%s，%s验证）：%s｜%s" % (i["id"], i["level"], i.get("verifier") or "—", i["name"], status if i["level"] == L.DECISIVE else "不单独验证")


def cmd_status(root, a):
    st = get_task(root, a)
    print("任务：%s\n状态：%s\n确认页版本：v%d" % (st["id"], st["status"], st["req_version"]))
    for i in st.get("items", []):
        print(item_line(root, st, i))
    for s in st.get("steps", []):
        print("步骤 %s：%s（用到 %s）" % (s["id"], s["status"], "、".join(s.get("uses", [])) or "无"))
    for i in st.get("issues", []):
        print("问题 %s（%s）：%s｜%s｜%s" % (i["id"], i["level"], i["text"], i.get("disposition") or "未定去向", i["status"]))
    diffs = L.diff_fingerprints(root, st) if st["status"] not in ("澄清中", "待确认") else {}
    if diffs:
        print("未记录的差异：" + "、".join("%s（%s）" % kv for kv in diffs.items()))
    if st["status"] in ("澄清中", "待确认"):
        print(before_confirm(root, st))
    print("交付检查有效：%s" % ("是" if L.has_valid_pass(root, st) else "否"))
    uncaptured = [c["path"] for c in st.get("captured", []) if not c.get("used")]
    if uncaptured:
        print("待记录的检查报告：" + "、".join(uncaptured))
    if st.get("outputs"):
        print("项目外另存文件：%s" % "、".join(st["outputs"]))
    if st.get("unverified") or st.get("stop_cap_hit"):
        print("注意：任务目前未核验。")


def before_confirm(root, st):
    """说清楚请用户确认之前到底要完成什么。智能体常以为要把所有关键项都验证完，结果在确认前空转。"""
    if not st.get("items"):
        # 进入待确认之前，关键项还没同步进状态，先从任务单读一遍（只读，不保存）
        try:
            L.sync_items(st, L.parse_items(L.sections(L.read_sheet(root, st)).get("关键项清单")))
        except Exception:  # noqa: BLE001 任务单还没写完时读不出来，照样给出其余提示
            pass
    pend = L.pending_decisive(root, st)
    user_pend = [i for i in pend if i.get("verifier") == "用户"]
    agent_pend = [i for i in pend if i.get("verifier") != "用户"]
    lines = ["确认前要完成的："]
    lines.append("  - 开工前的复述确认：%s" % ("已完成" if st.get("understood") else "还没有"))
    last = L.latest_check(st, "清单")
    lines.append("  - 清单检查通过：%s" % ("已通过" if last and last.get("verdict") in ("通过", "用户裁定") else ("最近一次是“%s”" % last.get("verdict") if last else "还没做")))
    lines.append("  - 由用户决定的项，按项引用原话（item verify <编号> --quote）：%s" % (names(user_pend) if user_pend else "都已有"))
    if agent_pend:
        lines.append("确认前不用完成的：由智能体验证的 %s，保持“待验证”即可，在用到它的步骤之前验证。不要为了确认去提前标成已验证或豁免。" % names(agent_pend))
    if st["status"] == "待确认":
        lines.append("这一版确认页是 %s 交给用户确认的，qflow confirm --quote 要引用这之后用户的回复。内容没改时，来回切换状态不会改变这个时间。" % L.fmt_time(page_since(st)))
    return "\n".join(lines)


def checklist_fail_streak(st):
    """最近连续几次清单检查没有通过。"""
    n = 0
    for c in reversed([c for c in st.get("checks", []) if c.get("type") == "清单"]):
        if c.get("verdict") in ("通过", "用户裁定"):
            break
        n += 1
    return n


def ask_user_about_checklist(n):
    return ("清单检查已经连续 %d 次没有通过。不要再自己改一轮：把检查员报告里的阻断理由原文告诉用户，由用户决定。"
            "用户要你按报告改，就改；用户同意按现在的清单开工，就运行 qflow check --user-ruling --quote \"用户的原话\"，"
            "检查员提出的问题会带到交付检查里再核对。" % n)


def sync_from_sheet(root, st, approved=False):
    """关键项以任务单为准。任务单还没写完时只同步清单。"""
    rows = L.parse_items(L.sections(L.read_sheet(root, st)).get("关键项清单"))
    return L.sync_items(st, rows, approved)


def names(items):
    return "、".join("%s %s" % (i["id"], i["name"]) for i in items)


def enter_ready(root, st, a):
    parsed = L.check_sheet_complete(L.read_sheet(root, st))
    L.sync_items(st, parsed["items"])
    if not st.get("understood"):
        die("还没有记录开工前的复述确认。先把你对需求的理解和简要步骤发给用户，得到回复后运行 qflow understand --text 复述内容 --quote 用户原话。")
    last = L.latest_check(st, "清单")
    if not last:
        die("请用户确认前，要先让独立检查员检查关键项清单，并用 qflow check 记录。")
    if last.get("verdict") not in ("通过", "用户裁定"):
        n = checklist_fail_streak(st)
        if n >= 2:
            die(ask_user_about_checklist(n))
        die("最近一次清单检查的结论是“%s”。按报告改好任务单后，要让检查员重新检查，通过了才能往下走。"
            "注意：清单检查只看清单本身；由你验证的项在确认前保持待验证即可，不需要提前验证。" % last.get("verdict"))
    if last.get("checklist") != parsed["checklist"]:
        die("清单或步骤与上次检查不一致，请重新检查当前清单并登记报告。")
    st["direction_sig"] = L.direction_signature(parsed)
    set_page(st, parsed)
    transition(st, "待确认", a.reason or "")


def set_page(st, parsed, changed=False):
    """记下这一版确认页什么时候交给用户确认。内容没变、只是状态来回切换时不更新：
    用户对这一版的回复继续有效。内容变了（含走 qflow change），之前的回复都不能再用。"""
    sig = L.page_signature(parsed)
    if changed or sig != st.get("page_sig") or not st.get("page_since"):
        st["page_since"] = L.now()
    st["page_sig"] = sig


def page_since(st):
    return st.get("page_since") or st["last_transition"]


def require_same_direction(root, st):
    """用户确认的内容不能事后替换。"""
    parsed = L.check_sheet_complete(L.read_sheet(root, st))
    if L.direction_signature(parsed) != st.get("direction_sig"):
        die("任务单的目标、范围或判定标准和用户确认的不一致。请先运行 qflow change。")
    if st.get("checklist") != parsed["checklist"]:
        die("关键项或步骤有变化。请用 qflow change 登记后再核对受影响的内容。")


def plan_replacement(root, st, a):
    """从已通过的原文预计算唯一允许的替换。只保留指纹，不复制正文。"""
    path, old, new = a.replace
    rel, real = L.rel_to(root, path)
    if (not rel or not L.in_scope(st, rel, root) or rel not in st["fingerprints"]
            or not rel.lower().endswith((".md", ".txt", ".markdown"))):
        die("只能精确替换范围内已检查的文本文件，其他情况请用普通变更。")
    if (not old.strip() or not new.strip() or old == new
            or re.search(r"[\d\r\n不未无非禁否免仅限]|不得|必须|除外|可以|允许|\b(?:not|no|never|must)\b", old + " " + new, re.I)):
        die("小改动只接受不含数字、否定或限制条件的单行文字替换。请改用普通变更。")
    block_on_diffs(root, st)
    if st["status"] != "待关闭" or not L.has_valid_pass(root, st):
        die("没有当前版本的交付检查通过记录，请用普通变更。")
    try:
        with open(real, encoding="utf-8", newline="") as f:
            original = f.read()
    except (UnicodeError, OSError):
        die("无法按 UTF-8 文本核对，请用普通变更。")
    if (L.text_hash(original) != st["fingerprints"][rel] or "\x00" in original
            or original.count(old) != 1):
        die("原文有变化，或找不到唯一的替换位置。请核对原文或用普通变更。")
    expected = dict(st["fingerprints"])
    expected[rel] = L.text_hash(original.replace(old, new, 1))
    return {"note": a.note, "path": rel, "expected": expected, "ts": L.now(),
            "snapshots": st.get("snapshots", {}), "check_ts": L.latest_check(st, "交付")["ts"]}


def settle_light_change(root, st):
    lp = st.pop("light_pending", None)
    if not lp:
        return
    last = L.latest_check(st, "交付")
    if (lp.get("expected") != st["fingerprints"] or lp.get("snapshots") != st.get("snapshots", {})
            or not last or last["ts"] != lp.get("check_ts") or last["items"] != L.items_digest(st)
            or last.get("checklist") != st.get("checklist")):
        die("实际差异超出指定替换或验证依据已变，不能沿用旧检查。先核对差异，保留用户改动。修正误改或用 qflow change --note 说明 走普通变更。")
    st.setdefault("light_changes", []).append({"note": lp["note"], "ts": lp["ts"], "files": [lp["path"]]})
    st["checks"].append(dict(last, ts=L.now(), req_version=st["req_version"],
                             outcome=L.outcome_digest(root, st), carried=True))


def decision_time(root, quote, after, short_after=None):
    """原话仍须由执行者判断含义。明显的问句、待定答复不能当作确认。"""
    ts = L.verify_quote(root, quote, after, short_after)
    if re.search(r"[?？]$|(?:还没定|尚未决定|暂不决定|待定|不同意|不确认|不对)[。！!]*$", quote.strip()):
        die("这句话是提问、否定或尚未决定。请先澄清，只给已回答的事项登记明确原话。")
    return ts


def cmd_understand(root, a):
    st = get_task(root, a)
    if st["status"] != "澄清中":
        die("复述确认在澄清中记录，当前是 %s。" % st["status"])
    if len((a.text or "").strip()) < 10:
        die("--text 要写你发给用户的复述：要做成什么、给谁用、不动什么，以及打算分哪几步做。")
    ts = decision_time(root, a.quote, st["created"])
    # 只绑定当时已经写明的单一用途。先复述后填表时由执行者逐项引用原话。
    try:
        rows = L.parse_items(L.sections(L.read_sheet(root, st)).get("关键项清单"))
    except L.FlowError:
        rows = []  # 尚未填写的模板
    purpose = [i for i in rows if i["type"] == "理解" and i["verifier"] == "用户" and i["level"] == L.DECISIVE]
    st["understood"] = {"text": a.text.strip(), "quote": a.quote, "ts": ts,
                        "purpose": purpose[0] if len(purpose) == 1 else None}
    L.save_task(root, st)
    print("已记录：用户确认了你的复述。接着做输入检验、列关键项、排步骤。只问未决定的事项，已明确的用 item verify 逐项引用原话。")


def require_items_verified(root, st, what):
    pend = L.pending_decisive(root, st)
    if pend:
        die("还有决定性的项没有验证或确认：%s。%s前要先处理：能客观核对的用 qflow item verify --evidence，答案在用户那里的用 --quote，核对不了的交用户决定后用 qflow item waive。" % (names(pend), what))


def cmd_state(root, a):
    st = get_task(root, a)
    cur, tgt = st["status"], a.target
    if tgt in ("已暂停", "已取消"):
        if cur not in L.ACTIVE and not (cur == "已暂停" and tgt == "已取消"):
            die("当前状态不能这样切换。")
        q_ts = L.verify_quote(root, a.quote, st["last_transition"])
        if tgt == "已暂停" and cur != "受阻":
            st["resume_to"] = cur
        transition(st, tgt, "用户原话：%s（%s）" % (a.quote, L.fmt_time(q_ts)))
    elif tgt == "恢复":
        if cur == "受阻":
            if not a.reason:
                die("恢复要写明原因。")
            transition(st, st.get("resume_to") or "执行中", a.reason)
        elif cur == "已暂停":
            L.verify_quote(root, a.quote, st["last_transition"])
            transition(st, st.get("resume_to") or "执行中", "用户原话：%s" % a.quote)
        else:
            die("只有受阻和已暂停的任务能恢复。")
    elif tgt == "受阻":
        if cur not in L.ACTIVE or cur == "受阻":
            die("当前状态不能进入受阻。")
        if not a.reason:
            die("受阻要写明原因。")
        st["resume_to"] = cur
        transition(st, "受阻", a.reason)
    elif tgt == "待确认" and cur == "澄清中":
        enter_ready(root, st, a)
    elif tgt == "澄清中" and cur == "待确认":
        transition(st, "澄清中", a.reason or "用户要求修改")
    elif tgt == "待关闭" and cur == "执行中":
        if not L.steps_ready(st):
            die("步骤还不满足进入待关闭的条件：全部至少待核验。")
        sync_from_sheet(root, st)
        require_items_verified(root, st, "送检")
        block_on_diffs(root, st)
        require_same_direction(root, st)
        settle_light_change(root, st)
        transition(st, "待关闭", a.reason or "")
    else:
        die("不允许从 %s 切换到 %s。" % (cur, tgt))
    L.save_task(root, st)
    print("状态：%s" % st["status"])


def cmd_confirm(root, a):
    st = get_task(root, a)
    if st["status"] != "待确认":
        die("只有待确认的任务能确认，当前是 %s。" % st["status"])
    parsed = L.check_sheet_complete(L.read_sheet(root, st))
    if L.page_signature(parsed) != st.get("page_sig"):
        transition(st, "澄清中", "任务单在用户确认前被改动")
        L.save_task(root, st)
        die("任务单和发给用户确认的内容不一致，已退回澄清中。请把最新内容重新发给用户。")
    ts = decision_time(root, a.quote, page_since(st)) if a.quote else None
    if st.get("direction_confirm") and not a.quote:
        die("这个任务确认之后又有变化，需要用户重新确认。请用 qflow confirm --quote 引用对本次变化的新回复。")
    user_items = [i for i in st["items"] if i["level"] == L.DECISIVE and i["verifier"] == "用户"]
    u = st["understood"]
    for i in user_items:
        if L.item_ok(root, st, i) or i["type"] != "理解":
            continue
        if a.quote and len(user_items) == 1:
            i.update(status="用户已确认", quote=a.quote, verified_ts=ts)
        elif not st.get("direction_confirm") and u.get("purpose") in parsed["items"] and u["purpose"]["id"] == i["id"]:
            i.update(status="用户已确认", quote=u["quote"], verified_ts=u["ts"])
    lack = [i for i in user_items if not L.item_ok(root, st, i)]
    if lack:
        die("请逐项登记已答内容，未答的仍待确认：%s。用 qflow item verify <编号> --quote 原话，已说清的不用再问。" % names(lack))
    if st.get("baseline"):
        diffs = L.diff_fingerprints(root, st)
        if diffs:
            die("有未处理的差异：%s。这些改动用户并不知情，请先用 qflow fingerprint accept 处理，再确认。" % "、".join("%s（%s）" % kv for kv in diffs.items()))
    L.apply_parsed(st, parsed)
    st["direction_confirm"] = {"version": st["req_version"], "ts": ts or L.now(), "quote": a.quote}
    if a.review:
        st["review"] = True
    L.make_baseline(root, st)
    transition(st, "执行中", "用户确认" if a.quote else "用户已确认复述，没有其他要用户决定的项")
    L.save_task(root, st)
    print("已确认 v%d，可以开始执行。\n允许改动：%s\n禁止改动：%s" % (st["req_version"], "、".join(st["scope"]["allowed"]) or "无文件成果", "、".join(st["scope"]["forbidden"]) or "无"))
    pend = L.pending_decisive(root, st)
    if pend:
        print("还要验证的决定性的项：%s。用到它们的步骤开始前要先验证。" % names(pend))


def cmd_change(root, a):
    st = get_task(root, a)
    if st["status"] not in ("执行中", "待关闭"):
        die("当前状态 %s 不走变更流程。澄清中和待确认直接改任务单。" % st["status"])
    parsed = L.check_sheet_complete(L.read_sheet(root, st))
    if a.quote:
        L.verify_quote(root, a.quote, st["last_transition"])
    reset, need = L.sync_items(st, parsed["items"], approved=bool(a.quote))
    if a.recheck:
        missing = set(a.recheck) - {i["id"] for i in st["items"]}
        if missing:
            die("没有关键项 %s。" % "、".join(sorted(missing)))
        reset = L.mark_steps_recheck(st, reset + a.recheck)
    changed = L.direction_signature(parsed) != st.get("direction_sig")
    if a.replace and not a.light:
        die("--replace 只用于 --light，替换前请先登记。")
    if a.light:
        if changed or reset or a.reconfirm or need or st.get("checklist") != parsed["checklist"]:
            die("这次改动涉及目标、范围、成功标准、步骤或关键项，请用普通变更。")
        if not a.replace:
            print("没有指定替换位置和原文，本次按普通变更处理，交付前需要重新检查。")
            a.light = False
        else:
            st["light_pending"] = plan_replacement(root, st, a)
    st["req_version"] += 1
    st["changes"].append({"version": st["req_version"], "ts": L.now(), "note": a.note, "reconfirm": bool(a.reconfirm or changed), "recheck": reset, "approved": need, "quote": a.quote})
    L.apply_parsed(st, parsed)
    if a.reconfirm or changed:
        st["direction_sig"] = L.direction_signature(parsed)
        set_page(st, parsed, changed=True)
        transition(st, "待确认", "变更：%s" % a.note)
        msg = "目标、范围或判定标准有变化，已退回待确认，请让用户确认。"
    else:
        if st["status"] != "执行中":
            transition(st, "执行中", "变更：%s" % a.note)
        msg = "确认页已升到 v%d，继续执行。" % st["req_version"]
        if a.light:
            msg += "已登记小改动。只做指定替换，运行 qflow state 待关闭 核对实际差异，完全一致才沿用原检查。"
    if st.get("light_pending") is not None and not a.light:
        st.pop("light_pending", None)
    L.save_task(root, st)
    print(msg)
    if reset:
        print("这些关键项要重新验证：%s。用到它们的步骤已标为需复核。" % "、".join(reset))


def cmd_item(root, a):
    st = get_task(root, a)
    if st["status"] not in L.ACTIVE:
        die("任务不在进行中。")
    sync_from_sheet(root, st)
    L.save_task(root, st)
    if a.action == "list":
        for i in st["items"]:
            print(item_line(root, st, i))
        return
    it = next((i for i in st["items"] if i["id"] == a.id), None)
    if not it:
        die("关键项清单里没有 %s。先把它写进任务单的“关键项清单”。" % a.id)
    if it["level"] != L.DECISIVE:
        die("%s 不是决定性的项，不需要单独验证。" % a.id)
    created = it.get("created", st["created"])
    previous = (it.get("evidence"), it.get("quote"))
    if a.action == "verify":
        if it["type"] == "中间成果":
            upstream = [i for i in L.pending_decisive(root, st, {a.id}) if i["id"] != a.id]
            if upstream:
                die("请先核对中间成果所依据的 %s。" % names(upstream))
        if a.evidence:
            if it["verifier"] == "用户":
                die("%s 的答案在用户那里，要用用户原话确认（--quote），不能自己核对。" % a.id)
            real = os.path.realpath(a.evidence if os.path.isabs(a.evidence) else os.path.join(os.getcwd(), a.evidence))
            evdir = os.path.realpath(os.path.join(L.task_dir(root, st["id"]), "evidence"))
            if not real.startswith(evdir + os.sep) or not os.path.isfile(real) or os.path.getsize(real) == 0:
                die("证据要是这个任务 evidence/ 目录下已有的、非空的文件：%s" % evdir)
            used = [i["id"] for i in st["items"] if i is not it and (i.get("evidence") or {}).get("file") == os.path.relpath(real, evdir)]
            it.update(status="已验证", evidence={"file": os.path.relpath(real, evdir), "hash": L.sha(real)}, verified_ts=L.now())
            it.pop("quote", None)
            print("%s 已验证，证据：%s" % (a.id, os.path.relpath(real, evdir)))
            if used:
                print("提醒：这份证据也用于 %s，请确认它确实分别支持这几项。" % "、".join(used))
        elif a.quote:
            since = max(created, page_since(st) if st["status"] == "待确认" else created)
            # 先确认用途再填表时，允许明示将那次短答绑定到任务用途 K1。
            u = st.get("understood") or {}
            if (a.id == "K1" and it["type"] == "理解" and not st.get("direction_confirm")
                    and a.quote == u.get("quote") and not u.get("purpose")):
                since = st["created"]
            ts = decision_time(root, a.quote, 0, short_after=since)
            it.update(status="用户已确认", quote=a.quote, verified_ts=ts)
            it.pop("evidence", None)
            print("%s 已由用户确认。" % a.id)
        else:
            die("要给出证据（--evidence 文件）或用户原话（--quote）。")
    elif a.action == "waive":
        ts = L.verify_quote(root, a.quote, created)
        it.update(status=L.WAIVED, quote=a.quote, verified_ts=ts)
        it.pop("evidence", None)
        print("%s 记为未验证，用户同意继续使用。最终交付必须声明，并由用户确认成果。" % a.id)
    elif a.action == "recheck":
        if not a.reason:
            die("要写明原因（--reason）。")
        L.mark_steps_recheck(st, [a.id])
        if st["status"] == "待关闭":
            transition(st, "执行中", "关键项 %s 要重新验证：%s" % (a.id, a.reason))
        print("%s 退回待验证。用到它的步骤已标为需复核。" % a.id)
    if a.action != "recheck" and any(previous) and previous != (it.get("evidence"), it.get("quote")):
        downstream = [k for s in st["steps"] if a.id in s["uses"] for k in s.get("outputs", [])]
        if downstream:
            reset = L.mark_steps_recheck(st, downstream)
            if st["status"] == "待关闭":
                transition(st, "执行中", "依据已变，重核中间成果")
            print("依据已变，需重核 " + "、".join(reset))
    L.save_task(root, st)


STEP_FLOW = {
    "待开始": {"进行中", "受阻"},
    "进行中": {"待核验", "受阻"},
    "待核验": {"进行中", "需复核"},
    "不合格": {"返工"},
    "返工": {"待核验", "受阻"},
    "受阻": {"进行中", "返工"},
    "通过": {"需复核"},
    "未核验": {"需复核"},
    "需复核": {"进行中", "待核验"},
}


def block_on_diffs(root, st):
    diffs = L.diff_fingerprints(root, st)
    if diffs:
        st["pending_diffs"] = {k: {"kind": v, "ts": L.now()} for k, v in diffs.items()}
        L.save_task(root, st)
        die("发现未记录的差异：%s。请先说明来源，并用 qflow fingerprint accept 处理。" % "、".join("%s（%s）" % kv for kv in diffs.items()))


def cmd_step(root, a):
    st = get_task(root, a)
    if st["status"] not in ("执行中", "受阻"):
        die("只有执行中的任务能更新步骤。")
    step = next((s for s in st["steps"] if s["id"] == a.id), None)
    if not step:
        die("没有步骤 %s。" % a.id)
    if a.status == "通过":
        die("“通过”只能来自独立检查结果，请用 qflow check。")
    allowed = STEP_FLOW.get(step["status"], set())
    if a.status not in allowed:
        die("步骤不能从 %s 变为 %s。可选：%s" % (step["status"], a.status, "、".join(sorted(allowed))))
    if a.status in ("进行中", "返工", "待核验"):
        sync_from_sheet(root, st)
        pend = L.pending_decisive(root, st, set(step.get("uses", [])))
        if pend:
            L.save_task(root, st)
            die("这一步用到的决定性的项还没有验证或确认：%s。先验证，再开始这一步。" % names(pend))
    if a.status == "待核验":
        block_on_diffs(root, st)
    step["status"] = a.status
    L.save_task(root, st)
    print("步骤 %s：%s" % (a.id, a.status))


def cmd_issue(root, a):
    st = get_task(root, a)
    if a.action == "add":
        if a.level not in ISSUE_DISPOSITIONS:
            die("级别只能是阻断、重要或建议。")
        iid = "Q%d" % (len(st["issues"]) + 1)
        st["issues"].append({"id": iid, "level": a.level, "text": a.text or "", "disposition": None, "status": "开放", "bounces": 0})
        print("已记录 %s" % iid)
    else:
        issue = next((i for i in st["issues"] if i["id"] == a.id), None)
        if not issue:
            die("没有问题 %s。" % a.id)
        if a.action == "route":
            if a.disposition not in ISSUE_DISPOSITIONS[issue["level"]]:
                die("%s问题不能选“%s”。可选：%s" % (issue["level"], a.disposition, "、".join(sorted(ISSUE_DISPOSITIONS[issue["level"]]))))
            if a.disposition in ("交用户决定", "延后"):
                L.verify_quote(root, a.quote, st["last_transition"])
                issue["status"] = "用户已决定"
                issue["user_quote"] = a.quote
            elif a.disposition == "只记录":
                issue["status"] = "已记录"
            issue["disposition"] = a.disposition
            print("%s 去向：%s" % (issue["id"], a.disposition))
            if a.disposition == "修复" and issue["level"] in ("阻断", "重要") and st["status"] == "待关闭":
                transition(st, "执行中", "问题 %s 要修复" % issue["id"])
                for s in st["steps"]:
                    if s["status"] in ("通过", "待核验", "未核验"):
                        s["status"] = "需复核"
                print("任务已退回执行中。修复后相关步骤要重新检查：qflow step <编号> 待核验。")
        elif a.action == "bounce":
            issue["bounces"] = issue.get("bounces", 0) + 1
            if issue["bounces"] >= 2:
                if st["status"] != "受阻":
                    st["resume_to"] = st["status"]
                    transition(st, "受阻", "问题 %s 退回 2 次仍未解决" % issue["id"])
                print("问题 %s 已退回 2 次，任务转为受阻，请交给用户：说明问题、试过什么、可能根因和可选方案。" % issue["id"])
            else:
                print("问题 %s 退回 %d 次。" % (issue["id"], issue["bounces"]))
    L.save_task(root, st)


ITEM_VERDICTS = ("成立", "不成立", "无法判断", "未验证")


def parse_report(text):
    def field(name):
        m = re.search(r"^\s*(?:[-*]\s*)?\**%s\**\s*[:：]\s*\**\s*(.+?)\s*\**\s*$" % name, text, flags=re.M)
        return m.group(1).strip() if m else None
    verdict = field("结论") or ""
    m = re.match(r"(不通过|通过|弃权)", verdict)
    items = {}
    for k, v in re.findall(r"^\s*(?:[-*]\s*)?\**(K\d+)\**\s*[:：]\s*\**\s*(不成立|成立|无法判断|未验证)", text, flags=re.M):
        items[k] = v
    return {"verdict": m.group(1) if m else None, "type": field("类型"), "items": items}


def cmd_check(root, a):
    st = get_task(root, a)
    if a.user_ruling and st["status"] == "澄清中":
        last = L.latest_check(st, "清单")
        if not last or last.get("verdict") in ("通过", "用户裁定"):
            die("只有清单检查没有通过时，才需要用户裁定。")
        L.verify_quote(root, a.quote, last.get("ts", st["last_transition"]))
        record_check(root, st, "清单", "用户裁定", "用户裁定", last.get("report"))
        st["checks"][-1]["quote"] = a.quote
        st.setdefault("carried_checklist_reports", []).append(last.get("report"))
        L.save_task(root, st)
        print("已记录：用户裁定按现在的清单开工（原话：%s）。检查员报告 %s 里的问题，交付检查时要逐条再核对，交付说明里也要写明。"
              "下一步：qflow state 待确认。" % (a.quote, last.get("report") or ""))
        return
    if a.user_ruling:
        if st["status"] != "待关闭":
            die("用户裁定用于两种情况：清单检查没有通过时（任务在澄清中），或者交付检查之后（任务在待关闭）。当前是 %s。" % st["status"])
        L.verify_quote(root, a.quote, st["last_transition"])
        if not a.issues:
            die("用户裁定要写明问题编号（--issues）。")
        if not [c for c in st["checks"] if c.get("type") == "交付" and c.get("req_version") == st["req_version"]]:
            die("用户裁定前要先有一次交付检查。")
        for iid in a.issues or []:
            issue = next((i for i in st["issues"] if i["id"] == iid), None)
            if not issue:
                die("没有问题 %s。" % iid)
            issue.update({"status": "用户已决定", "disposition": "交用户决定", "user_quote": a.quote})
        if L.open_blockers(st):
            die("还有未处理的阻断问题：%s" % "、".join(i["id"] for i in L.open_blockers(st)))
        require_items_verified(root, st, "裁定")
        record_check(root, st, "交付", "用户裁定通过", "用户裁定", None)
        finish_overall(root, st, "用户裁定通过", {})
        return
    if not a.report:
        pending = [c for c in st.get("captured", []) if not c.get("used")]
        if not pending:
            die("没有待记录的检查报告。请先用 qflow status 查看是否已登记，再按需检查。")
        # 只认最新的一份，更早没记录的那些已经过时
        for c in pending[:-1]:
            c["used"] = True
        a.report = pending[-1]["path"]
    rel, real = L.rel_to(root, a.report)
    if not os.path.isfile(real):
        die("找不到报告：%s" % a.report)
    try:
        with open(real, encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError:
        die("报告必须是 UTF-8 文本。")
    info = parse_report(text)
    verdict = info["verdict"]
    if verdict not in VERDICTS:
        die("报告要有一行“结论：通过|不通过|弃权”。")
    ctype = info["type"]
    if ctype not in ("清单", "交付"):
        die("报告要有一行“类型：清单|交付”。")
    meta = L.sha(real)
    captured = next((c for c in st.get("captured", []) if os.path.realpath(c["path"]) == os.path.realpath(real) and c["hash"] == meta), None)
    if captured:
        if captured.get("used"):
            die("这份报告已经记录过。请用 qflow status 查看结果，不要重复登记。")
        if captured.get("plan_changed") or captured.get("checklist") != L.checklist_key(L.read_sheet(root, st)):
            die("检查时或检查后清单已变化，报告失效，请重新检查当前版本。")
        if ctype == "交付":
            if captured.get("tampered"):
                die("这次检查期间成果被改动，报告作废，请重新检查。")
            if captured.get("req_version") != st["req_version"] or captured.get("outcome") != L.outcome_digest(root, st) or captured.get("items") != L.items_digest(st):
                die("这份报告对应的是旧版本的确认页、成果或关键项，已失效。请重新调用检查员。")
        source = "hook 捕获"
    else:
        L.verify_quote(root, a.quote, st["last_transition"]) if a.quote else die("这份报告不是由 hook 捕获的，作者不能自己判定通过。如果确实无法捕获，要让用户同意后用 --quote 记录。")
        source = "作者保存"
    if ctype == "清单":
        if captured:
            captured["used"] = True
        record_check(root, st, ctype, verdict, source, rel)
        st["checks"][-1]["report_hash"] = meta
        L.save_task(root, st)
        if verdict == "通过":
            print("清单检查已记录：通过。下一步：qflow state 待确认。已答的逐项登记，只问剩余事项。")
        else:
            n = checklist_fail_streak(st)
            print("清单检查已记录：%s。%s" % (verdict, ask_user_about_checklist(n) if n >= 2 else
                  "请按报告改好任务单，再让检查员重新检查。清单检查只看清单本身：由你验证的项在确认前保持待验证即可，不要为了通过检查去提前标成已验证或豁免。"))
        return
    if st["status"] != "待关闭":
        die("交付检查要先进入待关闭（qflow state 待关闭）。")
    require_same_direction(root, st)
    decisive = [i for i in st["items"] if i["level"] == L.DECISIVE]
    missing = [i for i in decisive if i["id"] not in info["items"]]
    if verdict != "弃权" and missing:
        die("报告没有逐项给出这些决定性的项的结论：%s。请让检查员按“K1：成立|不成立|无法判断”的格式补全后重新检查。" % names(missing))
    failed = [i for i in decisive if info["items"].get(i["id"]) == "不成立"]
    unsure = [i for i in decisive if info["items"].get(i["id"]) == "无法判断" or (info["items"].get(i["id"]) == "未验证" and i.get("status") != L.WAIVED)]
    if verdict == "通过" and (failed or unsure):
        die("报告的结论是通过，但这些决定性的项不成立或无法判断：%s。结论和逐项结果矛盾，请重新检查。" % names(failed + unsure))
    if captured:
        captured["used"] = True
    record_check(root, st, ctype, verdict, source, rel)
    st["checks"][-1]["report_hash"] = meta
    st["checks"][-1]["item_results"] = info["items"]
    finish_overall(root, st, verdict, {i["id"] for i in failed})


def record_check(root, st, ctype, verdict, source, rel):
    st["checks"].append({"type": ctype, "verdict": verdict, "source": source, "report": rel, "ts": L.now(), "req_version": st["req_version"], "outcome": L.outcome_digest(root, st), "items": L.items_digest(st)})
    st["checks"][-1]["checklist"] = L.checklist_key(L.read_sheet(root, st))


def needs_result_confirm(st):
    return bool(st.get("review")) or any(i["level"] == L.DECISIVE and i.get("status") == L.WAIVED for i in st["items"])


def finish_overall(root, st, verdict, failed_items):
    if verdict == "不通过":
        transition(st, "执行中", "交付检查不通过")
        reset = L.mark_steps_recheck(st, failed_items, failed=True)
        print("交付检查不通过，需要返工的步骤：%s。" % "、".join(s["id"] for s in st["steps"] if s["status"] == "不合格"))
        if reset:
            print("请重新验证 %s，再做用到它们的步骤。" % "、".join(reset))
    elif verdict == "弃权":
        print("检查员弃权：这部分需要人工判断。请交给用户，由用户裁定或同意标为未核验。")
    else:
        if verdict == "通过":
            for i in st["issues"]:
                if i["status"] == "开放" and i.get("disposition") == "修复":
                    i["status"] = "已解决"
        for s in st["steps"]:
            s["status"] = "通过"
        if needs_result_confirm(st):
            print("交付检查%s。这个任务的成果要由用户确认，得到回复后用 qflow close --quote。" % verdict)
        else:
            print("交付检查%s，可以关闭。" % verdict)
    L.save_task(root, st)


OUTPUT_NEGATIVE = re.compile(r"不要|不许|禁止|别放|别存|不同意|不能|不准|不得|别在|别把|[?？]")


def output_location(path, quote):
    """只认原话中的完整路径或常用个人目录。不从“可以”推断电脑上的任意位置。"""
    dest = Path(path).expanduser()
    if not dest.is_absolute() or ".." in dest.parts or dest == dest.parent:
        die("请使用用户指定目录的绝对路径，不能包含上级跳转。")
    text = unicodedata.normalize("NFC", quote).replace("\\", "/")
    names = [dest.as_posix()]
    if Path.home() in dest.parents:
        rel = dest.relative_to(Path.home())
        names.append("~/" + rel.as_posix())
        alias = {"Desktop": "桌面", "Documents": "文档", "Downloads": "下载"}.get(rel.parts[0])
        if alias:
            names.append("/".join((alias,) + rel.parts[1:]))
            if len(rel.parts) == 2:
                names.append(alias + "的" + rel.name)
    # 保留路径里的标点、空格；仅去掉包在位置名称外的引号。
    marks = re.escape(L.QUOTE_MARKS)
    for name in names:
        target = re.escape(unicodedata.normalize("NFC", name))
        pattern = r"(?<![a-zA-Z0-9./_~-])" + target + r"/?[" + marks + r"]?(?=$|[，。！、,;；\n])"
        for m in re.finditer(pattern, text.strip()):
            clause = re.split(r"[，。！、,;；\n]", text.strip()[:m.start()])[-1]
            if not OUTPUT_NEGATIVE.search(clause):
                return dest
    # “在桌面新建一个叫甲的文件夹”与“桌面/甲”指向同一位置。
    text = text.translate({ord(c): None for c in L.QUOTE_MARKS})
    text = re.sub(r"(桌面|文档|下载)上?(?:新建|创建|建)(?:一个|个)?(?:名为|叫做|叫)?\s*", r"\1/", text)
    suffix = r"/?(?:的?文件夹|的?目录|里面|里|上)?$"
    for part in re.split(r"[，。！、,;；\n]", text):
        if OUTPUT_NEGATIVE.search(part):
            continue
        for name in names:
            if "/" in name and name.startswith(("/", "~")):
                continue
            pattern = r"(?<![a-zA-Z0-9./_~-])" + re.escape(unicodedata.normalize("NFC", name)) + suffix
            if re.search(pattern, part.strip()):
                return dest
    die("目标目录与用户指定的位置不匹配。请引用含完整路径或桌面等位置的原话，不用重复提问。")


def output_sources(root, st, sources):
    """只把选定的成品复制出去。传文件夹时保留内部层级，不跟随链接。"""
    drafts = Path(L.task_dir(root, st["id"]), "drafts") if st else None
    for value in sources:
        src = Path(value).expanduser().absolute()
        if src.resolve() != src or not (Path(root) in src.parents or (drafts and drafts in src.parents)):
            die("请选项目内的成品文件或子目录，不能通过链接或路径跳转选取。")
        for file in ([src] if not src.is_dir() else sorted(src.rglob("*"))):
            if file.resolve() != file:
                die("输出源不能包含链接或路径跳转。")
            if file.is_dir():
                continue
            rel, _ = L.rel_to(root, str(file))
            in_project = rel and L.SKIP_DIRS.isdisjoint(rel.split("/")) and (not st or L.in_scope(st, rel, root))
            if not file.is_file() or not ((drafts and drafts in file.parents) or in_project):
                die("只能输出本次任务 drafts/ 或允许范围内的成品文件。")
            yield file, Path(file.name) if file == src else file.relative_to(src)


def cmd_output(root, a):
    """把工作副本另存到用户指定的位置。普通编辑、删除和移动不因此获得额外权限。"""
    st, err = L.resolve_task(root, getattr(a, "task", None))
    if err:
        die(err)
    if st:
        if st["status"] != "执行中" or st["scope"].get("no_file_output"):
            die("只有已确认且执行中的文件任务才能输出。")
        require_same_direction(root, st)
        if st.get("light_pending"):
            die("指定的单处文字替换不包含另存文件。请先做普通变更。")
        since = st.get("output_since", st["created"] - L.RECENT_MAX_AGE)
    else:
        direct = L.direct_declared(root)
        if not direct or not L.quote_matches(a.quote, direct["quote"]):
            die("请先建档或用 qflow direct 声明这次任务，并引用用户指定位置的原话。")
        since = (L.read_json(L.direct_path(root, "prompt")) or {}).get("ts", 0)
    if not L.find_user_quote(root, a.quote, after=since, literal=True):
        die("没有找到本次任务中用户指定位置的原话，请完整引用并保留路径中的空格。")
    cfg = L.load_config(root)
    protected = (cfg.get("forbidden_paths") or []) + (cfg.get("high_risk_paths") or [])
    if st:
        protected += st["scope"]["forbidden"]

    protected = [os.path.expanduser(p).replace(os.sep, "/").rstrip("/") for p in protected]

    def check(path):
        if (path.resolve() != path or Path(root) in (path, *path.parents) or L.FLOW_DIRNAME in path.parts
                or Path(L.flow_root(root)) in (path, *path.parents)):
            die("不能通过链接输出或写入项目及流程目录。")
        if L.matches_any(path.as_posix(), protected):
            die("输出位置属于受保护范围：%s" % path)

    made = {}
    created = False
    try:
        out = output_location(a.directory, a.quote)
        check(out)
        files = list(output_sources(root, st, a.files))
        if a.files and not files:
            die("没有找到要输出的成品文件。")
        for _, rel in files:
            check(out / rel)
        out.mkdir(parents=True, exist_ok=True)
        created = True
        for src, rel in files:
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            n = 1
            while True:
                check(dest)
                try:
                    with src.open("rb") as f, dest.open("xb") as target:
                        shutil.copyfileobj(f, target)
                    break
                except FileExistsError:
                    n += 1
                    dest = dest.with_name("%s (%d)%s" % (rel.stem, n, rel.suffix))
            digest = L.sha(str(dest))
            if digest != L.sha(str(src)):
                die("输出内容与来源不符，请核对：%s" % dest)
            made[str(dest)] = digest
            print("已另存：%s" % dest)
    except (OSError, RuntimeError) as e:
        die("输出未完成，请核对已写出的文件和目录权限。%s" % e)
    finally:
        if st and created:
            st.setdefault("outputs", {}).update(made)
            st.setdefault("output_history", []).append({"directory": str(out), "quote": a.quote, "count": len(made)})
            L.save_task(root, st)
    print("输出目录：%s。新增 %d 个文件，已有文件保留。" % (out, len(made)))


def cmd_fingerprint(root, a):
    st = get_task(root, a)
    if a.action == "scan":
        diffs = L.diff_fingerprints(root, st)
        if not diffs:
            print("没有未记录的差异。")
        else:
            st["pending_diffs"] = {k: {"kind": v, "ts": L.now()} for k, v in diffs.items()}
            L.save_task(root, st)
            print("未记录的差异：" + "、".join("%s（%s）" % kv for kv in diffs.items()))
    elif a.action == "snapshot":
        if not a.path:
            die("要写明快照文件路径。")
        real = os.path.realpath(a.path)
        evidence = os.path.realpath(os.path.join(L.task_dir(root, st["id"]), "evidence"))
        if not real.startswith(evidence + os.sep) or not os.path.isfile(real):
            die("快照只能是这个任务 evidence/ 目录下已有的文件。")
        st.setdefault("snapshots", {})[os.path.basename(real)] = L.sha(real)
        L.save_task(root, st)
        print("已记录快照：%s" % os.path.basename(real))
    elif a.action == "accept":
        if a.source not in ("own", "user", "unknown"):
            die("--source 只能是 own、user 或 unknown。")
        if not (a.reason or "").strip():
            die("要写明来源和理由（--reason）。")
        diffs = L.diff_fingerprints(root, st)
        if a.all_pending:
            targets = sorted(diffs)
        else:
            if not a.path:
                die("要写明路径，或用 --all-pending。")
            rel, real = L.rel_to(root, a.path)
            if rel is None:
                if real not in st.get("outputs", {}):
                    die("路径不在项目内，也不是本任务另存的文件。")
                rel = real
            targets = [k for k in sorted(diffs) if k == rel or k.startswith(rel.rstrip("/") + "/")]
        if not targets:
            die("这个路径没有未记录的差异。")
        outside = [t for t in targets if os.path.isabs(t) or not L.in_scope(st, t, root)]
        if a.source == "own" and outside:
            die("这些改动超出了已确认的范围：%s。立即停止并告诉用户：能用基线恢复就恢复；用户同意保留时，用 --source user 和用户原话记录。" % "、".join(outside))
        if a.source != "own":
            times = [st.get("pending_diffs", {}).get(t, {}).get("ts", st["last_transition"]) for t in targets]
            L.verify_quote(root, a.quote, min(times))
        current = L.scan_project(root)
        external = L.output_hashes(st)
        for t in targets:
            if t in st.get("outputs", {}):
                if external.get(t):
                    st["outputs"][t] = external[t]
                else:
                    del st["outputs"][t]
            elif t in current:
                st["fingerprints"][t] = current[t]
            else:
                st["fingerprints"].pop(t, None)
            st.get("pending_diffs", {}).pop(t, None)
            st.setdefault("accepted_diffs", []).append({"path": t, "source": a.source, "reason": a.reason, "ts": L.now(), "quote": a.quote})
        L.save_task(root, st)
        print("已接受差异：%s（来源：%s）" % ("、".join(targets), a.source))


def cmd_close(root, a):
    st = get_task(root, a)
    if st["status"] != "待关闭":
        die("要先进入待关闭并通过交付检查，当前是 %s。" % st["status"])
    label = ""
    block_on_diffs(root, st)
    require_same_direction(root, st)
    require_items_verified(root, st, "关闭")
    if not L.steps_ready(st):
        die("仍有受影响的步骤需要复核。请用 qflow change 登记变化再复核。")
    if a.unverified:
        L.verify_quote(root, a.quote, st["last_transition"])
        if L.open_blockers(st):
            die("还有未处理的问题：%s" % "、".join(i["id"] for i in L.open_blockers(st)))
        st["unverified"] = True
        record_check(root, st, "交付", "未核验", "用户同意", None)
        label = "未经独立核验"
        st["result_confirm"] = {"version": st["req_version"], "ts": L.now(), "quote": a.quote}
    else:
        if not L.has_valid_pass(root, st):
            die("没有绑定当前确认页、成果和关键项的交付检查通过记录。它们变化后，要重新检查。")
        if L.open_blockers(st):
            die("还有未处理的阻断问题：%s" % "、".join(i["id"] for i in L.open_blockers(st)))
        if needs_result_confirm(st):
            last = max(c["ts"] for c in L.checks_valid(root, st))
            if not a.quote:
                die("这个任务的成果要由用户确认（有未验证而继续使用的决定性的项，或用户要求过目）。请把成果和验证情况发给用户，得到回复后用 --quote。")
            ts = L.verify_quote(root, a.quote, last)
            st["result_confirm"] = {"version": st["req_version"], "ts": ts, "quote": a.quote}
    transition(st, "已关闭", label or "完成")
    L.save_task(root, st)
    notes = []
    waived = [i for i in st["items"] if i["level"] == L.DECISIVE and i.get("status") == L.WAIVED]
    if waived:
        notes.append("最终交付必须声明：这些决定性的项未验证，用户同意继续使用：%s。" % names(waived))
    if st.get("unverified"):
        notes.append("最终交付必须声明：未经独立核验。")
    if any(c.get("verdict") == "用户裁定通过" for c in st["checks"]):
        notes.append("最终交付必须声明：用户接受已知问题，并列出问题。")
    if st.get("light_changes"):
        notes.append("最终交付必须列出按小改动处理、没有重新检查的改动：%s。" % "；".join(x["note"] for x in st["light_changes"]))
    if st["scope"].get("no_file_output"):
        notes.append("最终交付必须声明：程序无法核查这部分成果。")
    if not st.get("result_confirm"):
        notes.append("最终交付必须声明：成果没有经过人工确认。")
    if any(c.get("source") == "作者保存" for c in st["checks"] if c.get("req_version") == st["req_version"]):
        notes.append("最终交付要说明：检查报告由作者保存，无法防止改动。")
    notes.append("最终交付要逐项写明每个决定性的项是怎么验证的、由谁验证的。")
    print("任务已关闭。" + " ".join(notes))


def build_parser():
    p = argparse.ArgumentParser(prog="qflow")
    p.add_argument("--task")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start"); s.add_argument("--title", required=True); s.add_argument("--request", default=""); s.set_defaults(fn=cmd_start)
    s = sub.add_parser("direct"); s.add_argument("--restate", required=True); s.add_argument("--items", required=True); s.add_argument("--checked", default=""); s.add_argument("--quote", required=True); s.set_defaults(fn=cmd_direct)
    s = sub.add_parser("quote-check"); s.add_argument("--quote", required=True); s.set_defaults(fn=cmd_quote_check)
    s = sub.add_parser("use"); s.add_argument("id"); s.set_defaults(fn=cmd_use)
    s = sub.add_parser("status"); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("understand"); s.add_argument("--text", required=True); s.add_argument("--quote", required=True); s.set_defaults(fn=cmd_understand)
    s = sub.add_parser("state"); s.add_argument("target"); s.add_argument("--reason"); s.add_argument("--quote"); s.set_defaults(fn=cmd_state)
    s = sub.add_parser("item"); s.add_argument("action", choices=["list", "verify", "waive", "recheck"]); s.add_argument("id", nargs="?"); s.add_argument("--evidence"); s.add_argument("--quote"); s.add_argument("--reason"); s.set_defaults(fn=cmd_item)
    s = sub.add_parser("confirm"); s.add_argument("--quote"); s.add_argument("--review", action="store_true"); s.set_defaults(fn=cmd_confirm)
    s = sub.add_parser("change"); s.add_argument("--note", required=True); s.add_argument("--reconfirm", action="store_true"); s.add_argument("--light", action="store_true"); s.add_argument("--replace", nargs=3, metavar=("文件", "原文", "新文")); s.add_argument("--quote"); s.add_argument("--recheck", nargs="*"); s.set_defaults(fn=cmd_change)
    s = sub.add_parser("step"); s.add_argument("id"); s.add_argument("status"); s.set_defaults(fn=cmd_step)
    s = sub.add_parser("issue"); s.add_argument("action", choices=["add", "route", "bounce"]); s.add_argument("--id"); s.add_argument("--level"); s.add_argument("--text"); s.add_argument("--disposition"); s.add_argument("--quote"); s.set_defaults(fn=cmd_issue)
    s = sub.add_parser("check"); s.add_argument("--report"); s.add_argument("--quote"); s.add_argument("--user-ruling", action="store_true"); s.add_argument("--issues", nargs="*"); s.set_defaults(fn=cmd_check)
    s = sub.add_parser("output", help="在用户指定的项目外目录另存成品，不覆盖已有文件")
    s.add_argument("directory")
    s.add_argument("files", nargs="*")
    s.add_argument("--quote", required=True)
    s.set_defaults(fn=cmd_output)
    s = sub.add_parser("fingerprint"); s.add_argument("action", choices=["scan", "accept", "snapshot"]); s.add_argument("path", nargs="?"); s.add_argument("--source"); s.add_argument("--reason"); s.add_argument("--quote"); s.add_argument("--all-pending", action="store_true"); s.set_defaults(fn=cmd_fingerprint)
    s = sub.add_parser("close"); s.add_argument("--quote"); s.add_argument("--unverified", action="store_true"); s.set_defaults(fn=cmd_close)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    root = L.project_root()
    try:
        with L.flow_lock(root):
            a.fn(root, a)
    except L.FlowError as e:
        print("未通过：%s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
