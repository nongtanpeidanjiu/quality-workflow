# -*- coding: utf-8 -*-
"""Codex 版的自动测试：适配层、钩子检查、自检、安装和更新。不需要模型，也不碰真实的 Codex 配置。

运行：python3 -m unittest discover -s tests -p 'test_*.py'
"""
import glob
import hashlib
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CODEX = os.path.join(REPO, "codex")
HOOK = os.path.join(CODEX, "hooks", "codex_hook.py")
QFLOW = os.path.join(CODEX, "bin", "qflow.py")
INSTALL = os.path.join(CODEX, "bin", "qf_install.py")
VERSION = json.load(open(os.path.join(CODEX, ".codex-plugin", "plugin.json"), encoding="utf-8"))["version"]

# 假的 codex 命令：只实现安装用到的四条插件命令，把插件复制到假的 CODEX_HOME 里。
FAKE_CODEX = r'''#!/bin/sh
exec "%(py)s" - "$@" <<'PYEOF'
import json, os, shutil, sys
a = sys.argv[1:]
home = os.environ["CODEX_HOME"]
state = os.path.join(home, "fake-state.json")
try: s = json.load(open(state))
except Exception: s = {"markets": {}, "log": []}
s["log"].append(a)
code = 0
if a[:3] == ["plugin", "marketplace", "add"]:
    m = json.load(open(os.path.join(a[3], ".agents", "plugins", "marketplace.json"), encoding="utf-8"))
    s["markets"][m["name"]] = a[3]
elif a[:3] == ["plugin", "marketplace", "remove"]:
    code = 0 if s["markets"].pop(a[3], None) else 1
elif a[:2] == ["plugin", "add"]:
    name, market = a[2].split("@")
    root = s["markets"].get(market)
    if not root: code = 1
    else:
        src = os.path.join(root, "plugins", name)
        v = json.load(open(os.path.join(src, ".codex-plugin", "plugin.json"), encoding="utf-8"))["version"]
        dst = os.path.join(home, "plugins", "cache", market, name, v)
        shutil.rmtree(os.path.dirname(dst), ignore_errors=True)
        shutil.copytree(src, dst)
elif a[:2] == ["plugin", "remove"]:
    name, market = a[2].split("@")
    shutil.rmtree(os.path.join(home, "plugins", "cache", market, name), ignore_errors=True)
json.dump(s, open(state, "w"))
sys.exit(code)
PYEOF
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="qcx-proj-"))
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="qcx-home-"))
        self.codex_home = os.path.join(self.home, "codex-home")
        os.makedirs(self.codex_home)
        self.env = dict(os.environ, QFLOW_HOME=os.path.join(self.home, "qf"), CODEX_HOME=self.codex_home, HOME=self.home,
                        QFLOW_PROJECT_DIR=self.root, QFLOW_NO_UPDATE_CHECK="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        for k in ("CLAUDE_PROJECT_DIR", "QFLOW_DISABLED", "QFLOW_NO_HEARTBEAT", "QFLOW_NO_GUARD", "QFLOW_DIR", "QFLOW_CMD"):
            self.env.pop(k, None)
        self.state = os.path.join(self.home, "qf", "codex")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def hook(self, event, env=None, **kw):
        d = dict(dict(hook_event_name=event, session_id="s1", cwd=self.root), **kw)
        r = subprocess.run([sys.executable, "-B", HOOK], input=json.dumps(d).encode("utf-8"), env=env or self.env, capture_output=True, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = r.stdout.decode("utf-8").strip()
        return json.loads(out) if out else {}

    def decision(self, out):
        spec = out.get("hookSpecificOutput") or {}
        return spec.get("permissionDecision"), spec.get("permissionDecisionReason") or ""

    def qflow(self, *args, env=None):
        r = subprocess.run([sys.executable, "-B", QFLOW] + list(args), env=env or self.env, capture_output=True, cwd=self.root)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def patch(self, *files, kind="Add"):
        body = "".join("*** %s File: %s\n+x\n" % (kind, f) for f in files)
        return {"command": "*** Begin Patch\n%s*** End Patch" % body}

    def write(self, *files, **kw):
        return self.decision(self.hook("PreToolUse", tool_name="apply_patch", tool_input=self.patch(*files), **kw))


class Adapter(Base):
    def test_write_needs_declaration_and_names_launcher(self):
        verdict, reason = self.write(os.path.join(self.root, "a.md"))
        self.assertEqual(verdict, "deny")
        self.assertIn("写文件前要先表态", reason)
        self.assertIn(os.path.join(self.state, "qflow"), reason)
        self.assertNotIn(".mjs", reason)

    def test_patch_is_checked_file_by_file(self):
        code, out = self.qflow("start", "--title", "guide", env=dict(self.env, QFLOW_NO_GUARD="1"))
        self.assertEqual(code, 0, out)
        sheet = glob.glob(os.path.join(self.root, ".flow", "tasks", "*", "任务单.md"))[0]
        self.assertEqual(self.write(sheet)[0], None)  # 说定前可以写任务单
        verdict, _ = self.write(sheet, os.path.join(self.root, "docs", "a.md"))
        self.assertEqual(verdict, "deny")  # 同一个补丁里有一个不该写的文件，整个拒绝
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="apply_patch", tool_input={
            "command": "*** Begin Patch\n*** Update File: %s\n*** Move to: %s\n@@\n-a\n+b\n*** End Patch" % (sheet, os.path.join(self.root, "moved.md"))}))[0], "deny")

    def test_hard_to_undo_command_needs_user_reply(self):
        cmd = {"command": "git push --force origin main"}
        verdict, reason = self.decision(self.hook("PreToolUse", tool_name="Bash", tool_input=cmd))
        self.assertEqual(verdict, "deny")
        self.assertIn("等用户回复", reason)
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Bash", tool_input=cmd))[0], "deny")  # 没回复，再试还是拒绝
        self.hook("UserPromptSubmit", prompt="可以，推吧")
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Bash", tool_input=cmd))[0], None)  # 回复后放行一次
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Bash", tool_input=cmd))[0], "deny")  # 只放行一次
        other = {"command": "git push --force origin dev"}
        self.hook("PreToolUse", tool_name="Bash", tool_input=other)
        self.hook("UserPromptSubmit", prompt="好", session_id="another")
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Bash", tool_input=other))[0], "deny")  # 别的会话里的回复不算

    def test_plain_command_and_other_tools_pass(self):
        self.assertEqual(self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls -la"}), {})
        self.assertEqual(self.hook("PreToolUse", tool_name="collaborationspawn_agent", tool_input={"task_name": "x"}), {})

    def test_checker_cannot_write(self):
        target = os.path.join(self.root, ".flow", "x.md")
        verdict, reason = self.write(target, agent_id="a1", agent_type="independent-checker")
        self.assertEqual(verdict, "deny")
        self.assertIn("只能看", reason)
        self.assertNotIn("只能看", self.write(target, agent_id="a2", agent_type="default")[1])

    def test_checker_report_is_captured(self):
        self.qflow("start", "--title", "guide", env=dict(self.env, QFLOW_NO_GUARD="1"))
        self.hook("SubagentStart", agent_id="a1", agent_type="independent-checker")
        self.hook("SubagentStop", agent_id="a1", agent_type="independent-checker", last_assistant_message="类型：清单\n结论：通过\n")
        reports = glob.glob(os.path.join(self.root, ".flow", "tasks", "*", "evidence", "check-1.md"))
        self.assertEqual(len(reports), 1)
        self.hook("SubagentStop", agent_id="a2", agent_type="default", last_assistant_message="类型：清单\n结论：通过\n")
        self.assertEqual(len(glob.glob(os.path.join(self.root, ".flow", "tasks", "*", "evidence", "check-*.md"))), 1)

    def test_external_output_through_launcher(self):
        quote = "把结果放到桌面/交付件"
        self.env.update(USERPROFILE=self.home, QFLOW_NO_GUARD="1")
        self.hook("UserPromptSubmit", prompt=quote)
        with open(os.path.join(self.root, "报告.txt"), "wb") as f:
            f.write(b"report")
        code, msg = self.qflow("direct", "--restate", "把结果另存到桌面", "--items", "无", "--quote", quote)
        self.assertEqual(code, 0, msg)
        dest = os.path.join(self.home, "Desktop", "交付件")
        for _ in range(2):
            code, msg = self.qflow("output", dest, "报告.txt", "--quote", quote)
            self.assertEqual(code, 0, msg)
        self.assertCountEqual(os.listdir(dest), ["报告.txt", "报告 (2).txt"])

    def test_user_words_and_choices_are_logged(self):
        self.qflow("start", "--title", "guide", env=dict(self.env, QFLOW_NO_GUARD="1"))
        self.hook("UserPromptSubmit", prompt="分母用上季度的销量")
        self.hook("PostToolUse", tool_name="request_user_input", tool_input={}, tool_response={"answers": {"用哪一份制度": "用 2026 版"}})
        log = open(os.path.join(self.root, ".flow", "user-messages.jsonl"), encoding="utf-8").read()
        self.assertIn("分母用上季度的销量", log)
        self.assertIn("用 2026 版", log)

    def test_session_start_context(self):
        out = self.hook("SessionStart", source="startup")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(os.path.join(self.state, "qflow"), ctx)
        self.assertIn("doctor", ctx)
        self.assertIn("quality-workflow skill", ctx)
        os.makedirs(self.state, exist_ok=True)
        json.dump({"version": VERSION}, open(os.path.join(self.state, "doctor-ok.json"), "w"))
        json.dump({"ts": time.time(), "version": "99.0.0"}, open(os.path.join(self.state, "latest.json"), "w"))
        env = dict(self.env)
        env.pop("QFLOW_NO_UPDATE_CHECK")
        out = self.hook("SessionStart", env=env, source="startup")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("安装自检", ctx)
        self.assertIn("99.0.0", ctx)
        self.assertIn("最终回复的最后", ctx)  # 写在开头会被折叠，用户看不到
        self.assertIn("重新信任", ctx)
        self.assertNotIn("99.0.0", self.hook("SessionStart", env=env, source="startup")["hookSpecificOutput"]["additionalContext"])  # 每天只提醒一次

    def test_stop_passes_without_task(self):
        self.assertEqual(self.hook("Stop", stop_hook_active=False, last_assistant_message="好"), {})


class Guard(Base):
    def test_guard_requires_fresh_heartbeat_of_current_version(self):
        code, out = self.qflow("guard")
        self.assertEqual(code, 1)
        self.assertIn("Settings > Hooks", out)
        code, out = self.qflow("start", "--title", "x")
        self.assertEqual(code, 2)  # 钩子没运行时，不让建档开工
        self.assertFalse(os.path.isdir(os.path.join(self.root, ".flow")))
        self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
        self.assertEqual(self.qflow("guard")[0], 0)
        self.assertEqual(self.qflow("start", "--title", "x")[0], 0)
        # 插件更新后，旧版本的心跳不算
        hb = os.path.join(self.state, "hook-heartbeat.json")
        data = json.load(open(hb))
        for v in data.values():
            v["version"] = "0.0.1"
        json.dump(data, open(hb, "w"))
        code, out = self.qflow("guard")
        self.assertEqual(code, 1)
        self.assertIn("旧版本", out)
        self.assertEqual(self.qflow("status")[0], 0)  # 只读命令不受影响

    def test_stale_heartbeat_fails(self):
        self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
        hb = os.path.join(self.state, "hook-heartbeat.json")
        data = json.load(open(hb))
        for v in data.values():
            v["ts"] -= 3600
        json.dump(data, open(hb, "w"))
        self.assertEqual(self.qflow("guard")[0], 1)

    def test_doctor(self):
        code, out = self.qflow("doctor")
        self.assertEqual(code, 1, out)
        self.assertIn("通过｜关卡逻辑", out)
        self.assertIn("未通过｜钩子在运行", out)
        self.assertIn("未通过｜独立检查员", out)
        self.assertIn("未通过｜开工检查", out)
        with open(os.path.join(self.codex_home, "AGENTS.md"), "w", encoding="utf-8") as f:
            f.write("<!-- quality-workflow:start -->\n<!-- quality-workflow:end -->\n")
        self.hook("UserPromptSubmit", prompt="运行自检")
        os.makedirs(os.path.join(self.codex_home, "agents"))
        shutil.copy(os.path.join(CODEX, "agents", "independent-checker.toml"), os.path.join(self.codex_home, "agents"))
        code, out = self.qflow("doctor")
        self.assertEqual(code, 0, out)
        self.assertIn("全部通过", out)
        self.assertTrue(os.path.isfile(os.path.join(self.state, "doctor-ok.json")))
        self.assertFalse(os.path.isdir(os.path.join(self.root, ".flow")))  # 自检不在用户项目里留东西


KEY = "quality-workflow@quality-workflow-codex"
EVENTS = ["pre_tool_use", "post_tool_use", "session_start", "user_prompt_submit", "subagent_start", "subagent_stop", "stop"]


def config_text(plugin=True, plugin_enabled=True, hooks_off=(), features_hooks=None, trusted=True):
    """拼一份 Codex 的 config.toml：别的设置加上本插件的条目。"""
    out = ['model = "x"', "", "[mcp_servers.other]", 'command = "y"', ""]
    if features_hooks is not None:
        out += ["[features]", "hooks = %s" % ("true" if features_hooks else "false"), ""]
    if plugin:
        out += ["[marketplaces.quality-workflow-codex]", 'source_type = "local"', 'source = "/x"', "",
                '[plugins."%s"]' % KEY, "enabled = %s" % ("true" if plugin_enabled else "false"), ""]
        for e in EVENTS:
            out.append('[hooks.state."%s:hooks/hooks.json:%s:0:0"]' % (KEY, e))
            if trusted:
                out += ['trusted_hash = "sha256:aa"', 'trusted_content_hash = "sha256:bb"']
            if e in hooks_off:
                out.append("enabled = false")
            out.append("")
    out += ['[plugins."someone-else@market"]', "enabled = true", ""]
    return "\n".join(out)


class Intent(Base):
    """钩子没在运行时，要分清是用户有意关的，还是出了故障。起因是 2026-11-19 的事故。"""

    def config(self, **kw):
        with open(os.path.join(self.codex_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write(config_text(**kw))

    def assert_passes_quietly(self, out):
        self.assertIn("通过", out)
        self.assertIn("按普通方式工作", out)
        self.assertNotIn("未通过", out)
        self.assertNotIn("信任", out)  # 不劝用户把它打开

    def test_incident_all_hooks_turned_off_by_user(self):
        # 事故现场：七个钩子全部被用户关掉，插件仍是启用，上一次心跳在 761 分钟前
        self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
        hb = os.path.join(self.state, "hook-heartbeat.json")
        data = json.load(open(hb))
        for v in data.values():
            v["ts"] -= 761 * 60
        json.dump(data, open(hb, "w"))
        self.config(hooks_off=EVENTS)
        code, out = self.qflow("guard")
        self.assertEqual(code, 0, out)
        self.assert_passes_quietly(out)
        self.assertEqual(self.qflow("start", "--title", "x")[0], 0)  # 流程命令也不再被拦

    def test_plugin_disabled_or_hooks_feature_off(self):
        self.config(plugin_enabled=False)
        code, out = self.qflow("guard")
        self.assertEqual(code, 0, out)
        self.assert_passes_quietly(out)
        self.config(features_hooks=False)
        code, out = self.qflow("guard")
        self.assertEqual(code, 0, out)
        self.assert_passes_quietly(out)
        self.config(hooks_off=["pre_tool_use"])  # 只关了一个也算用户的决定
        self.assertEqual(self.qflow("guard")[0], 0)

    def test_enabled_but_not_running_still_stops(self):
        # 插件和钩子都开着却没有运行（刚装好还没信任）：这才是要停下的情况
        self.config()
        code, out = self.qflow("guard")
        self.assertEqual(code, 1, out)
        self.assertIn("未通过", out)
        self.assertIn("暂时不想用", out)  # 给了第二条出路
        self.assertEqual(self.qflow("start", "--title", "x")[0], 2)
        self.config(trusted=False)
        self.assertEqual(self.qflow("guard")[0], 1)

    def test_uninstalled_from_ui_passes_and_cleans_up(self):
        os.makedirs(os.path.join(self.codex_home, "agents"))
        shutil.copy(os.path.join(CODEX, "agents", "independent-checker.toml"), os.path.join(self.codex_home, "agents"))
        guide = os.path.join(self.codex_home, "AGENTS.md")
        with open(guide, "w", encoding="utf-8") as f:
            f.write("用户自己的说明\n\n<!-- quality-workflow:start（由 quality-workflow 插件维护，卸载插件时可以整段删除） -->\n先运行 guard\n<!-- quality-workflow:end -->\n")
        os.makedirs(self.state, exist_ok=True)
        open(os.path.join(self.state, "qflow"), "w").close()
        self.config(plugin=False)  # 配置里已经没有本插件
        code, out = self.qflow("guard")
        self.assertEqual(code, 0, out)
        self.assert_passes_quietly(out)
        self.assertEqual(open(guide, encoding="utf-8").read().strip(), "用户自己的说明")
        self.assertFalse(os.path.exists(os.path.join(self.codex_home, "agents", "independent-checker.toml")))
        self.assertFalse(os.path.exists(self.state))

    def test_off_needs_user_words_then_gates_stop(self):
        target = os.path.join(self.root, "a.md")
        self.assertEqual(self.write(target)[0], "deny")
        code, out = self.qflow("off")
        self.assertEqual(code, 2, out)  # 智能体不能自己停用
        code, out = self.qflow("off", "--quote", "这次先别用质量流程了")
        self.assertEqual(code, 2, out)  # 用户没说过这句话
        self.assertEqual(self.write(target)[0], "deny")
        self.hook("UserPromptSubmit", prompt="这次先别用质量流程了，直接做")
        code, out = self.qflow("off", "--quote", "这次先别用质量流程了")
        self.assertEqual(code, 0, out)
        self.assertIn("已停用", out)
        self.assertEqual(self.write(target)[0], None)  # 不再拦
        self.assertEqual(self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "git push --force origin main"}), {})
        ctx = self.hook("SessionStart", source="startup")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("已经停用", ctx)
        self.assertNotIn("doctor", ctx)
        code, out = self.qflow("guard")
        self.assertEqual(code, 0, out)
        self.assert_passes_quietly(out)
        code, out = self.qflow("doctor")
        self.assertIn("用户的决定", out)
        self.assertEqual(self.qflow("on")[0], 0)
        self.assertEqual(self.write(target)[0], "deny")  # 恢复后又拦

    def test_quote_only_needed_while_gates_work(self):
        # 只有关卡真的在起作用时才要原话。用户关了钩子、或钩子还没被信任时，用户的话本来就记不下来
        self.config()
        self.assertEqual(self.qflow("off")[0], 0)   # 刚装好、钩子没运行：关卡不起作用，放行
        self.assertEqual(self.qflow("on")[0], 0)
        self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})   # 钩子在运行
        self.assertEqual(self.qflow("off")[0], 2)   # 关卡在起作用：智能体不能自己停用
        self.config(hooks_off=EVENTS)
        code, out = self.qflow("off")
        self.assertEqual(code, 0, out)              # 用户关了钩子：放行

    def test_guard_when_off_still_points_to_uninstall(self):
        self.config(hooks_off=EVENTS)
        out = self.qflow("guard")[1]
        self.assertIn("qflow uninstall", out)       # 不能让智能体以为连卸载命令都不能用

    def test_agent_cannot_edit_the_switches(self):
        verdict, reason = self.write(os.path.join(self.codex_home, "config.toml"))
        self.assertEqual(verdict, "deny")
        self.assertIn("要由用户来改", reason)
        self.assertEqual(self.write(os.path.join(self.state, "off.json"))[0], "deny")


@unittest.skipIf(os.name == "nt", "shell 脚本只在 Mac 上测")
class Shell(Base):
    def no_python_env(self):
        env = dict(self.env, QFLOW_ONLY_PRIVATE_PYTHON="1", QFLOW_NO_AUTO_PYTHON="1", PATH="/usr/bin:/bin")
        env.pop("QFLOW_PYTHON", None)
        return env

    def sh_hook(self, env, **d):
        r = subprocess.run(["sh", os.path.join(CODEX, "bin", "hook.sh")], input=json.dumps(dict(cwd=self.root, session_id="s", **d)).encode("utf-8"),
                           env=env, capture_output=True, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = r.stdout.decode("utf-8").strip()
        return json.loads(out) if out else {}

    def test_hook_sh_runs_python(self):
        out = self.sh_hook(self.env, hook_event_name="PreToolUse", tool_name="apply_patch", tool_input=self.patch(os.path.join(self.root, "a.md")))
        self.assertEqual(self.decision(out)[0], "deny")

    def test_no_python_warns_and_fails_closed(self):
        env = self.no_python_env()
        out = self.sh_hook(env, hook_event_name="SessionStart", source="startup")
        self.assertIn("找不到可用的 Python", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("setup-python.sh", out["hookSpecificOutput"]["additionalContext"])
        patch = self.patch(os.path.join(self.root, "a.md"))
        self.assertEqual(self.sh_hook(env, hook_event_name="PreToolUse", tool_name="apply_patch", tool_input=patch), {})
        os.makedirs(os.path.join(self.root, ".flow", "tasks"))
        self.assertEqual(self.decision(self.sh_hook(env, hook_event_name="PreToolUse", tool_name="apply_patch", tool_input=patch))[0], "deny")


@unittest.skipIf(os.name == "nt", "假的 codex 命令是 shell 脚本")
class Install(Base):
    def setUp(self):
        super().setUp()
        self.fake = os.path.join(self.home, "codex")
        with open(self.fake, "w") as f:
            f.write(FAKE_CODEX % {"py": sys.executable})
        os.chmod(self.fake, os.stat(self.fake).st_mode | stat.S_IEXEC)
        self.env["QFLOW_CODEX"] = self.fake
        self.market = os.path.join(self.home, "pkg", "marketplace")
        shutil.copytree(CODEX, os.path.join(self.market, "plugins", "quality-workflow"), ignore=shutil.ignore_patterns("__pycache__"))

    def run_install(self, *args, script=INSTALL, env=None):
        r = subprocess.run([sys.executable, "-B", script] + list(args), env=env or self.env, capture_output=True, cwd=self.home)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")

    def installed(self):
        return os.path.join(self.codex_home, "plugins", "cache", "quality-workflow-codex", "quality-workflow")

    def test_install_from_package(self):
        with open(os.path.join(self.codex_home, "AGENTS.md"), "w", encoding="utf-8") as f:
            f.write("用户自己的说明\n")
        code, out = self.run_install("install", "--from", self.market)
        self.assertEqual(code, 0, out)
        self.assertIn("Settings > Hooks", out)
        root = os.path.join(self.installed(), VERSION)
        self.assertTrue(os.path.isfile(os.path.join(root, "bin", "qflow.py")))
        self.assertEqual(open(os.path.join(self.state, "plugin-root.txt")).read(), root)
        agent = os.path.join(self.codex_home, "agents", "independent-checker.toml")
        self.assertIn('name = "independent-checker"', open(agent, encoding="utf-8").read())
        # 命令入口在插件目录之外，能直接运行
        r = subprocess.run([os.path.join(self.state, "qflow"), "start", "--title", "x"], env=dict(self.env, QFLOW_NO_GUARD="1"), capture_output=True, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".flow", "tasks")))
        self.assertTrue(os.path.isfile(os.path.join(self.state, "qflow.ps1")))
        # 全局说明里加了开工检查，用户原有的内容不动
        guide = os.path.join(self.codex_home, "AGENTS.md")
        text = open(guide, encoding="utf-8").read()
        self.assertTrue(text.startswith("用户自己的说明\n"))
        self.assertEqual(text.count("quality-workflow:start"), 1)
        self.assertIn("guard", text)
        # 再装一次：旧的被卸载，用户自己的同名子智能体会被备份，全局说明里不会重复加
        with open(agent, "w") as f:
            f.write('name = "independent-checker"\n')
        code, out = self.run_install("install", "--from", self.market)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(glob.glob(agent + ".bak-*")), 1)
        text = open(guide, encoding="utf-8").read()
        self.assertTrue(text.startswith("用户自己的说明\n"))
        self.assertEqual(text.count("quality-workflow:start"), 1)
        log = json.load(open(os.path.join(self.codex_home, "fake-state.json")))["log"]
        self.assertIn(["plugin", "remove", "quality-workflow@quality-workflow-codex"], log)

    GUIDE_BEFORE = "用户自己的说明\n"
    GUIDE_AFTER = GUIDE_BEFORE   # 卸载后应当和安装前一字不差

    def prepare_installed(self):
        guide = os.path.join(self.codex_home, "AGENTS.md")
        with open(guide, "w", encoding="utf-8") as f:
            f.write(self.GUIDE_BEFORE)
        self.assertEqual(self.run_install("install", "--from", self.market)[0], 0)
        with open(os.path.join(self.codex_home, "config.toml"), "w", encoding="utf-8") as f:
            f.write(config_text())
        return guide, os.path.join(self.codex_home, "agents", "independent-checker.toml"), os.path.join(self.installed(), VERSION)

    def test_install_writes_manifest_and_conditional_guide(self):
        guide, agent, root = self.prepare_installed()
        manifest = json.load(open(os.path.join(self.state, "install-manifest.json"), encoding="utf-8"))
        paths = [x["path"] for x in manifest["outside"]]
        self.assertIn(guide, paths)
        self.assertIn(agent, paths)
        self.assertIn(self.state, paths)
        text = open(guide, encoding="utf-8").read()
        self.assertIn("命令不存在", text)   # 残留下来也不会拦人
        self.assertIn("已停用或已卸载", text)
        os.makedirs(self.state, exist_ok=True)
        open(os.path.join(self.state, "off.json"), "w").write("{}")
        self.assertEqual(self.run_install("install", "--from", self.market)[0], 0)
        self.assertFalse(os.path.exists(os.path.join(self.state, "off.json")))  # 重新安装就是要用

    def test_uninstall_needs_user_and_leaves_nothing(self):
        guide, agent, root = self.prepare_installed()
        qflow = [sys.executable, "-B", os.path.join(root, "bin", "qflow.py")]
        self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})  # 钩子在运行，关卡起作用
        r = subprocess.run(qflow + ["uninstall"], env=self.env, capture_output=True, cwd=self.root, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)  # 智能体不能自己卸载
        self.assertTrue(os.path.isfile(agent))
        self.hook("UserPromptSubmit", prompt="把这个质量插件卸载掉吧")
        r = subprocess.run(qflow + ["uninstall", "--quote", "把这个质量插件卸载掉吧"], env=self.env, capture_output=True, cwd=self.root, stdin=subprocess.DEVNULL)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("卸载完成", out)
        self.assertEqual(open(guide, encoding="utf-8").read(), self.GUIDE_AFTER)  # 和安装前一字不差
        self.assertFalse(os.path.exists(agent))
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(os.path.exists(os.path.join(self.codex_home, "plugins", "cache", "quality-workflow-codex")))
        config = open(os.path.join(self.codex_home, "config.toml"), encoding="utf-8").read()
        self.assertNotIn("quality-workflow", config)
        for kept in ('model = "x"', "[mcp_servers.other]", '[plugins."someone-else@market"]'):
            self.assertIn(kept, config)  # 别人的配置原样保留

    def test_launcher_cleans_up_after_ui_uninstall(self):
        guide, agent, root = self.prepare_installed()
        shutil.rmtree(os.path.join(self.codex_home, "plugins", "cache", "quality-workflow-codex"))  # 相当于从界面卸载
        r = subprocess.run([os.path.join(self.state, "qflow"), "guard"], env=self.env, capture_output=True, cwd=self.root)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.assertEqual(r.returncode, 0, out)   # 不拦人
        self.assertIn("已经卸载", out)
        self.assertIn("按普通方式工作", out)
        self.assertEqual(open(guide, encoding="utf-8").read(), self.GUIDE_AFTER)  # 和安装前一字不差
        self.assertFalse(os.path.exists(agent))
        self.assertFalse(os.path.exists(self.state))

    def test_install_without_codex_explains(self):
        env = dict(self.env, QFLOW_CODEX="", PATH="/usr/bin:/bin")
        code, out = self.run_install("install", "--from", self.market, env=env)
        if code == 0:
            self.skipTest("这台电脑上装了 ChatGPT 桌面版，测不了“找不到 Codex”的情况")
        self.assertIn("找不到 ChatGPT 桌面版", out)

    def serve(self, version, corrupt=False):
        """起一个本地网站，冒充 GitHub：提供清单和插件文件。"""
        site = os.path.join(self.home, "site")
        shutil.rmtree(site, ignore_errors=True)
        ref = "v%s" % version
        shutil.copytree(CODEX, os.path.join(site, ref, "codex"), ignore=shutil.ignore_patterns("__pycache__"))
        pj = os.path.join(site, ref, "codex", ".codex-plugin", "plugin.json")
        data = json.load(open(pj, encoding="utf-8"))
        data["version"] = version
        json.dump(data, open(pj, "w", encoding="utf-8"), ensure_ascii=False)
        files = {}
        for d, _, names in os.walk(os.path.join(site, ref, "codex")):
            for n in names:
                full = os.path.join(d, n)
                files[os.path.relpath(full, os.path.join(site, ref, "codex")).replace(os.sep, "/")] = hashlib.sha256(open(full, "rb").read()).hexdigest()
        if corrupt:
            with open(os.path.join(site, ref, "codex", "scripts", "flow.py"), "a") as f:
                f.write("# 被改过\n")
        os.makedirs(os.path.join(site, "main"))
        json.dump({"version": version, "ref": ref, "files": files}, open(os.path.join(site, "main", "codex-manifest.json"), "w"))
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=site, **k)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.env["QFLOW_UPDATE_BASES"] = "http://127.0.0.1:1/{ref}/{path} http://127.0.0.1:%d/{ref}/{path}" % srv.server_port

    def test_update_and_check(self):
        self.assertEqual(self.run_install("install", "--from", self.market)[0], 0)
        updater = os.path.join(self.installed(), VERSION, "bin", "qf_install.py")
        self.serve(VERSION)
        code, out = self.run_install("update", script=updater)
        self.assertEqual(code, 0, out)
        self.assertIn("已经是最新版本", out)
        self.serve("99.1.0")
        self.assertEqual(self.run_install("check", script=updater)[0], 0)
        self.assertEqual(json.load(open(os.path.join(self.state, "latest.json")))["version"], "99.1.0")
        code, out = self.run_install("update", script=updater)
        self.assertEqual(code, 0, out)
        self.assertIn("更新成功", out)
        self.assertIn("重新信任", out)
        self.assertTrue(os.path.isfile(os.path.join(self.installed(), "99.1.0", "bin", "qflow.py")))
        self.assertEqual(open(os.path.join(self.state, "plugin-root.txt")).read(), os.path.join(self.installed(), "99.1.0"))

    def test_update_rejects_tampered_file(self):
        self.assertEqual(self.run_install("install", "--from", self.market)[0], 0)
        self.serve("99.2.0", corrupt=True)
        code, out = self.run_install("update", script=os.path.join(self.installed(), VERSION, "bin", "qf_install.py"))
        self.assertEqual(code, 1, out)
        self.assertIn("校验值不一致", out)
        self.assertTrue(os.path.isfile(os.path.join(self.installed(), VERSION, "bin", "qflow.py")))  # 原来的版本没受影响

    def test_falls_back_to_main_when_tag_has_no_files(self):
        """标签打得比文件早时（标签里没有 Codex 版的文件），改从主分支下载，照样核对校验值。"""
        self.serve("99.4.0")
        site = os.path.join(self.home, "site")
        shutil.move(os.path.join(site, "v99.4.0", "codex"), os.path.join(site, "main", "codex"))
        code, out = self.run_install("install")
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isfile(os.path.join(self.installed(), "99.4.0", "bin", "qflow.py")))

    def test_install_from_network(self):
        self.serve("99.3.0")
        code, out = self.run_install("install")
        self.assertEqual(code, 0, out)
        self.assertTrue(os.path.isfile(os.path.join(self.installed(), "99.3.0", "bin", "qflow.py")))


class GuideEndings(Install):
    """用户的全局说明以空行结尾（你电脑上的就是这样）。"""
    GUIDE_BEFORE = "用户自己的说明\n\n"
    GUIDE_AFTER = GUIDE_BEFORE


class GuideNoNewline(Install):
    """用户的全局说明结尾没有换行。卸载后补上一个换行，这是唯一允许的差别。"""
    GUIDE_BEFORE = "用户自己的说明"
    GUIDE_AFTER = "用户自己的说明\n"


class Sync(unittest.TestCase):
    def test_shared_sources_in_sync(self):
        r = subprocess.run([sys.executable, os.path.join(REPO, "tools", "sync_codex.py"), "--check"], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8", "replace"))

    def test_one_version_everywhere(self):
        r = subprocess.run([sys.executable, os.path.join(REPO, "tools", "bump_version.py"), "--check"], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8", "replace"))
        wb = json.load(open(os.path.join(REPO, "plugin", ".codebuddy-plugin", "plugin.json"), encoding="utf-8"))["version"]
        self.assertEqual(wb, VERSION)  # WorkBuddy 版和 Codex 版是同一个版本号
        manifest = json.load(open(os.path.join(REPO, "codex-manifest.json"), encoding="utf-8"))
        self.assertEqual((manifest["version"], manifest["ref"]), (VERSION, "v" + VERSION))

    def test_powershell_files_have_bom_and_crlf(self):
        for f in glob.glob(os.path.join(CODEX, "bin", "*.ps1")) + [os.path.join(REPO, "installer", "codex", "install.ps1")]:
            data = open(f, "rb").read()
            self.assertTrue(data.startswith(b"\xef\xbb\xbf"), f)  # 没有这个标记，旧版 PowerShell 会把中文读成乱码
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""), f)

    def test_hooks_json_covers_events(self):
        hooks = json.load(open(os.path.join(CODEX, "hooks", "hooks.json"), encoding="utf-8"))["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "SubagentStart", "SubagentStop", "Stop"})
        for groups in hooks.values():
            h = groups[0]["hooks"][0]
            self.assertIn("${PLUGIN_ROOT}/bin/hook.sh", h["command"])
            self.assertIn("hook.ps1", h["commandWindows"])


if __name__ == "__main__":
    unittest.main()
