"""WorkBuddy 启动层的测试：通过 Node 启动器调用，不需要模型。"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
HOOK = os.path.join(PLUGIN, "bin", "hook.mjs")
QFLOW = os.path.join(PLUGIN, "bin", "qflow.mjs")
DOCTOR = os.path.join(PLUGIN, "bin", "doctor.mjs")


def find_node():
    if os.environ.get("QFLOW_NODE"):
        return os.environ["QFLOW_NODE"]
    found = shutil.which("node")
    if found:
        return found
    for p in sorted(glob.glob(os.path.expanduser("~/.workbuddy/binaries/node/versions/*/bin/node")), reverse=True):
        return p
    raise unittest.SkipTest("找不到 Node")


NODE = find_node()
GOOD = open(os.path.join(HERE, "test_flow.py"), encoding="utf-8").read().split('GOOD = """', 1)[1].split('"""', 1)[0]


class WB(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="qwb-proj-"))
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="qwb-home-"))
        os.makedirs(os.path.join(self.root, "docs"))
        self.env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, CODEBUDDY_PROJECT_DIR=self.root, QFLOW_PYTHON=sys.executable, QFLOW_NO_UPDATE_CHECK="1", QFLOW_NO_AUTO_UPDATE="1")
        for k in ("CLAUDE_PROJECT_DIR", "QFLOW_DISABLED", "QFLOW_NO_HEARTBEAT", "WORKBUDDY_CONFIG_DIR"):
            self.env.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def hook(self, event, env=None, **kw):
        d = dict(hook_event_name=event, session_id="s", cwd=self.root, **kw)
        r = subprocess.run([NODE, HOOK], input=json.dumps(d), env=env or self.env, capture_output=True, text=True, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def qflow(self, *args, ok=True):
        r = subprocess.run([NODE, QFLOW] + list(args), env=self.env, capture_output=True, text=True, cwd=self.root)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        else:
            self.assertNotEqual(r.returncode, 0)
        return r.stdout + r.stderr

    def decision(self, out):
        return (out.get("hookSpecificOutput") or {}).get("permissionDecision")

    def tdir(self):
        return glob.glob(os.path.join(self.root, ".flow", "tasks", "*"))[0]

    def say(self, text):
        time.sleep(0.02)
        self.hook("UserPromptSubmit", prompt=text)
        time.sleep(0.02)

    def understand(self):
        self.say("对，就按你说的理解来做")
        self.qflow("understand", "--text", "我理解你要一份给新用户看的安装指南，只写 docs。分两步：核对命令，写指南。", "--quote", "对，就按你说的理解来做")

    def list_check(self):
        self.hook("SubagentStop", agent_type="quality-workflow:independent-checker", last_assistant_message="类型：清单\n结论：通过\n")
        self.qflow("check", "--report", os.path.join(self.tdir(), "evidence", "check-1.md"))

    def test_full_path_through_node(self):
        self.qflow("start", "--title", "guide")
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Write", tool_input={"file_path": os.path.join(self.root, "docs/a.md")})), "deny")
        with open(os.path.join(self.tdir(), "任务单.md"), "w", encoding="utf-8") as f:
            f.write(GOOD)
        self.understand()
        self.list_check()
        self.qflow("state", "待确认")
        self.say("可以，就这样做")
        self.qflow("confirm", "--quote", "可以，就这样做")
        self.assertIn("K2", self.qflow("step", "S1", "进行中", ok=False))
        self.assertIsNone(self.decision(self.hook("PreToolUse", tool_name="Write", tool_input={"file_path": os.path.join(self.root, "docs/a.md")})))
        self.assertEqual(self.decision(self.hook("PreToolUse", tool_name="Write", tool_input={"file_path": os.path.join(self.root, "src.py")})), "deny")

    def test_desktop_output_through_node(self):
        quote = "请把排版结果放到桌面"
        self.say(quote)
        self.qflow("start", "--title", "排版", "--request", quote)
        with open(os.path.join(self.tdir(), "任务单.md"), "w", encoding="utf-8") as f:
            f.write(GOOD)
        self.understand()
        self.list_check()
        self.qflow("state", "待确认")
        self.qflow("confirm")
        src = os.path.join(self.tdir(), "drafts", "封皮.docx")
        with open(src, "wb") as f:
            f.write(b"sample")
        self.qflow("output", "~/Desktop", src, "--quote", quote)
        with open(os.path.join(self.home, "Desktop", "封皮.docx"), "rb") as f:
            self.assertEqual(f.read(), b"sample")

    def test_internal_continuation_not_recorded_as_user(self):
        self.qflow("start", "--title", "guide")
        with open(os.path.join(self.tdir(), "任务单.md"), "w", encoding="utf-8") as f:
            f.write(GOOD)
        self.understand()
        self.list_check()
        self.qflow("state", "待确认")
        self.qflow("change", "--note", "x", ok=False)
        time.sleep(0.02)
        self.hook("UserPromptSubmit", prompt="确认", is_internal_continuation=True)
        self.qflow("confirm", "--quote", "确认", ok=False)

    def no_python_env(self):
        env = dict(self.env, PATH="/nonexistent")
        env.pop("QFLOW_PYTHON")
        return env

    def test_missing_python_warns_and_fails_closed(self):
        env = self.no_python_env()
        out = self.hook("SessionStart", env=env, source="startup")
        self.assertIn("流程关卡没有生效", out.get("systemMessage", ""))
        self.assertEqual(self.hook("PreToolUse", env=env, tool_name="Write", tool_input={"file_path": os.path.join(self.root, "a.md")}), {})
        os.makedirs(os.path.join(self.root, ".flow", "tasks"))
        out = self.hook("PreToolUse", env=env, tool_name="Write", tool_input={"file_path": os.path.join(self.root, "a.md")})
        self.assertEqual(self.decision(out), "deny")

    def test_doctor_reminder_until_passed(self):
        out = self.hook("SessionStart", source="startup")
        self.assertIn("doctor.mjs", out["hookSpecificOutput"]["additionalContext"])
        os.makedirs(os.path.join(self.home, ".quality-workflow"), exist_ok=True)
        version = json.load(open(os.path.join(PLUGIN, ".codebuddy-plugin", "plugin.json")))["version"]
        with open(os.path.join(self.home, ".quality-workflow", "doctor-ok.json"), "w") as f:
            json.dump({"version": version}, f)
        out = self.hook("SessionStart", source="startup")
        self.assertNotIn("doctor.mjs", out["hookSpecificOutput"]["additionalContext"])

    def write_latest(self, version, **extra):
        os.makedirs(os.path.join(self.home, ".quality-workflow"), exist_ok=True)
        with open(os.path.join(self.home, ".quality-workflow", "latest.json"), "w") as f:
            json.dump(dict(ts=int(time.time() * 1000), version=version, **extra), f)

    def write_installed(self, version):
        d = os.path.join(self.home, ".workbuddy", "plugins")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "installed_plugins.json"), "w") as f:
            json.dump({"plugins": {"quality-workflow@quality-workflow-market": [{"version": version}]}}, f)
        with open(os.path.join(d, "known_marketplaces.json"), "w") as f:
            json.dump({"quality-workflow-market": {"type": "github", "autoUpdate": True}}, f)

    def update_env(self):
        # 后台会真的启动自动更新：用一个什么都不做的假 WorkBuddy 程序，保证测试绝不会碰到真实的 WorkBuddy。
        noop = os.path.join(self.home, "noop-engine.mjs")
        with open(noop, "w") as f:
            f.write("process.exit(0);\n")
        env = dict(self.env, QFLOW_WB_ENGINE=noop, WORKBUDDY_CONFIG_DIR=os.path.join(self.home, ".workbuddy"))
        env.pop("QFLOW_NO_UPDATE_CHECK")
        env.pop("QFLOW_NO_AUTO_UPDATE")
        return env

    def test_reminder_when_user_turned_off_auto_update(self):
        env = dict(self.update_env(), QFLOW_NO_AUTO_UPDATE="1")
        self.write_latest("99.0.0")
        out = self.hook("SessionStart", env=env, source="startup")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("用户关掉了自动更新", ctx)
        self.assertIn("update.mjs", ctx)

    def test_failed_auto_update_falls_back_to_reminder_once_per_day(self):
        env = self.update_env()
        self.write_latest("99.0.0")
        out = self.hook("SessionStart", env=env, source="startup")
        self.assertNotIn("99.0.0", out["hookSpecificOutput"]["additionalContext"])  # 先在后台自动更新，不打扰用户
        with open(os.path.join(self.home, ".quality-workflow", "auto-update.json"), "w") as f:
            json.dump({"ts": int(time.time() * 1000), "target": "99.0.0", "ok": False}, f)
        out = self.hook("SessionStart", env=env, source="startup")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("自动更新没有成功", ctx)
        self.assertIn("update.mjs", ctx)
        self.assertIn("最终回复的最后", ctx)
        self.assertIn("更新插件", out.get("systemMessage", ""))
        out = self.hook("SessionStart", env=env, source="startup")
        self.assertNotIn("99.0.0", out["hookSpecificOutput"]["additionalContext"])

    def test_installed_update_told_once_at_end_of_reply(self):
        env = self.update_env()
        self.write_installed("99.0.0")
        out = self.hook("SessionStart", env=env, source="startup")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("已自动更新到 99.0.0", ctx)
        self.assertIn("最终回复的最后", ctx)
        self.assertNotIn("update.mjs", ctx)  # 不用用户再说“更新插件”
        out = self.hook("SessionStart", env=env, source="startup")
        self.assertNotIn("99.0.0", out["hookSpecificOutput"]["additionalContext"])

    def fake_updating_engine(self, version):
        # 假的 WorkBuddy 程序：收到“更新插件”就把安装记录改成新版本。保证测试绝不会碰到真实的 WorkBuddy。
        fake = os.path.join(self.home, "fake-engine.mjs")
        installed = os.path.join(self.home, ".workbuddy", "plugins", "installed_plugins.json")
        with open(fake, "w") as f:
            f.write("import fs from 'node:fs';\nconst a = process.argv.slice(2);\n"
                    "if (a[1] === 'update') fs.writeFileSync(%s, JSON.stringify({plugins: {'quality-workflow@quality-workflow-market': [{version: %s}]}}));\n"
                    "process.exit(0);\n" % (json.dumps(installed), json.dumps(version)))
        return dict(self.update_env(), QFLOW_WB_ENGINE=fake)

    def test_auto_update_without_asking(self):
        self.write_installed("0.0.1")
        self.write_latest("99.0.0")
        env = self.fake_updating_engine("99.0.0")
        r = subprocess.run([NODE, os.path.join(PLUGIN, "bin", "auto-update.mjs")], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        qw = os.path.join(self.home, ".quality-workflow")
        res = json.load(open(os.path.join(qw, "auto-update.json")))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["installed"], "99.0.0")
        self.assertFalse(os.path.exists(os.path.join(qw, "auto-update.lock")))
        out = self.hook("SessionStart", env=self.update_env(), source="startup")
        self.assertIn("已自动更新到 99.0.0", out["hookSpecificOutput"]["additionalContext"])

    def test_auto_update_skips_when_locked_or_not_installed_by_market(self):
        self.write_latest("99.0.0")
        env = self.fake_updating_engine("99.0.0")
        qw = os.path.join(self.home, ".quality-workflow")
        script = os.path.join(PLUGIN, "bin", "auto-update.mjs")
        subprocess.run([NODE, script], env=env, capture_output=True, text=True)
        self.assertFalse(os.path.exists(os.path.join(qw, "auto-update.json")))  # 没有安装记录：不动
        self.write_installed("0.0.1")
        open(os.path.join(qw, "auto-update.lock"), "w").close()
        subprocess.run([NODE, script], env=env, capture_output=True, text=True)
        self.assertFalse(os.path.exists(os.path.join(qw, "auto-update.json")))  # 别的任务正在更新：不动
        env["QFLOW_NO_AUTO_UPDATE"] = "1"
        os.remove(os.path.join(qw, "auto-update.lock"))
        subprocess.run([NODE, script], env=env, capture_output=True, text=True)
        self.assertFalse(os.path.exists(os.path.join(qw, "auto-update.json")))  # 用户关掉了：不动

    def test_no_notice_when_current_or_disabled(self):
        env = dict(self.env)
        env.pop("QFLOW_NO_UPDATE_CHECK")
        version = json.load(open(os.path.join(PLUGIN, ".codebuddy-plugin", "plugin.json")))["version"]
        self.write_latest(version)
        out = self.hook("SessionStart", env=env, source="startup")
        self.assertNotIn("新版本", out["hookSpecificOutput"]["additionalContext"])
        self.write_latest("99.0.0")
        self.write_installed("99.0.0")
        out = self.hook("SessionStart", source="startup")
        self.assertNotIn("99.0.0", out["hookSpecificOutput"]["additionalContext"])

    def test_doctor_pass_survives_version_change(self):
        os.makedirs(os.path.join(self.home, ".quality-workflow"), exist_ok=True)
        with open(os.path.join(self.home, ".quality-workflow", "doctor-ok.json"), "w") as f:
            json.dump({"version": "0.0.1", "platform": sys.platform if sys.platform != "darwin" else "darwin"}, f)
        out = self.hook("SessionStart", source="startup")
        self.assertNotIn("doctor.mjs", out["hookSpecificOutput"]["additionalContext"])

    def test_check_update_reads_manifest(self):
        import http.server
        import threading
        body = json.dumps({"plugins": [{"name": "quality-workflow", "version": "9.8.7"}]}).encode()

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                code = 200 if self.path.startswith("/ok") else 404
                self.send_response(code)
                self.end_headers()
                if code == 200:
                    self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = "http://127.0.0.1:%d" % srv.server_port
            env = dict(self.env, QFLOW_UPDATE_URLS="%s/missing %s/ok" % (base, base))
            r = subprocess.run([NODE, os.path.join(PLUGIN, "bin", "check-update.mjs"), "--print"], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.load(open(os.path.join(self.home, ".quality-workflow", "latest.json")))
            self.assertEqual(data["version"], "9.8.7")
            self.assertTrue(data["source"].endswith("/ok"))
        finally:
            srv.shutdown()

    def test_compare_version(self):
        code = ('import("%s").then(m => console.log([m.compareVersion("0.10.0","0.9.9")>0, m.compareVersion("0.4.0","0.4.0")===0,'
                ' m.compareVersion("0.3.3","0.4.0")<0, m.compareVersion("1.0","0.9.9")>0].join(",")))') % os.path.join(PLUGIN, "bin", "wb.mjs").replace("\\", "/")
        r = subprocess.run([NODE, "--input-type=module", "-e", code], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "true,true,true,true", r.stderr)

    def test_uninstall_needs_user_and_cleans_home(self):
        # 用一个假的 WorkBuddy 程序，保证测试绝不会碰到真实的 WorkBuddy。
        fake = os.path.join(self.home, "fake-engine.mjs")
        with open(fake, "w") as f:
            f.write("process.exit(0);\n")
        env = dict(self.env, QFLOW_WB_ENGINE=fake, WORKBUDDY_CONFIG_DIR=os.path.join(self.home, ".workbuddy"))
        qw = os.path.join(self.home, ".quality-workflow")
        os.makedirs(os.path.join(qw, "marketplace-0.3.2"))
        os.makedirs(os.path.join(qw, "python", "bin"))
        with open(os.path.join(qw, "improvements.md"), "w") as f:
            f.write("我的改进记录\n")
        self.hook("UserPromptSubmit", env=env, prompt="你好")  # 留下心跳等运行记录
        script = os.path.join(PLUGIN, "bin", "uninstall.mjs")
        run = lambda *a: subprocess.run([NODE, script] + list(a), env=env, capture_output=True, text=True, cwd=self.root, stdin=subprocess.DEVNULL)
        r = run()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)  # 智能体不能自己卸载
        r = run("--quote", "把这个插件卸载掉")
        self.assertEqual(r.returncode, 2)  # 用户没说过这句话
        self.assertTrue(os.path.isdir(os.path.join(qw, "marketplace-0.3.2")))
        self.hook("UserPromptSubmit", env=env, prompt="把这个插件卸载掉吧，不用了")
        r = run("--quote", "把这个插件卸载掉吧")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("卸载完成", r.stdout)
        left = os.listdir(qw)
        self.assertEqual(left, ["improvements.md"], left)  # 只留下用户自己的改进记录

    def test_uninstall_keeps_python_for_codex(self):
        fake = os.path.join(self.home, "fake-engine.mjs")
        with open(fake, "w") as f:
            f.write("process.exit(0);\n")
        env = dict(self.env, QFLOW_WB_ENGINE=fake, WORKBUDDY_CONFIG_DIR=os.path.join(self.home, ".workbuddy"))
        qw = os.path.join(self.home, ".quality-workflow")
        os.makedirs(os.path.join(qw, "python", "bin"))
        os.makedirs(os.path.join(qw, "codex"))
        self.hook("UserPromptSubmit", env=env, prompt="卸载 WorkBuddy 上的质量插件")
        r = subprocess.run([NODE, os.path.join(PLUGIN, "bin", "uninstall.mjs"), "--quote", "卸载 WorkBuddy 上的质量插件"], env=env, capture_output=True, text=True, cwd=self.root, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(os.listdir(qw)), ["codex", "python"])  # Codex 版还在用的不动

    def test_stale_copies_removed(self):
        qw = os.path.join(self.home, ".quality-workflow")
        for v in ("0.2.0", "0.3.2", "0.4.2"):
            os.makedirs(os.path.join(qw, "marketplace-" + v))
        os.makedirs(os.path.join(qw, "python"))
        code = 'import("%s").then(m => console.log(m.removeStaleCopies("marketplace-0.4.2").sort().join(",")))' % os.path.join(PLUGIN, "bin", "wb.mjs")
        r = subprocess.run([NODE, "--input-type=module", "-e", code], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "marketplace-0.2.0,marketplace-0.3.2", r.stderr)
        self.assertEqual(sorted(os.listdir(qw)), ["marketplace-0.4.2", "python"])

    def test_heartbeat_and_doctor(self):
        r = subprocess.run([NODE, DOCTOR], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("未通过｜WorkBuddy 调用插件", r.stdout)
        self.hook("UserPromptSubmit", prompt="运行自检")
        r = subprocess.run([NODE, DOCTOR], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("全部通过", r.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.home, ".quality-workflow", "doctor-ok.json")))

    def test_doctor_reports_old_plugin(self):
        os.makedirs(os.path.join(self.home, ".workbuddy"))
        with open(os.path.join(self.home, ".workbuddy", "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"quality-workflow-workbuddy@x": True, "quality-workflow@y": True}}, f)
        self.hook("UserPromptSubmit", prompt="运行自检")
        r = subprocess.run([NODE, DOCTOR], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("quality-workflow-workbuddy@x", r.stdout)
        self.assertNotIn("quality-workflow@y", r.stdout.split("旧版插件")[1].split("\n")[0])

    def test_doctor_does_not_fake_heartbeat(self):
        subprocess.run([NODE, DOCTOR], env=self.env, capture_output=True, text=True)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".quality-workflow", "hook-heartbeat.json")))

    def test_project_dir_with_spaces_and_chinese(self):
        root = os.path.join(self.root, "我的 项目")
        os.makedirs(root)
        env = dict(self.env, CODEBUDDY_PROJECT_DIR=root)
        r = subprocess.run([NODE, QFLOW, "start", "--title", "t"], env=env, capture_output=True, text=True, cwd=root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(root, ".flow", "tasks")))


if __name__ == "__main__":
    unittest.main()
