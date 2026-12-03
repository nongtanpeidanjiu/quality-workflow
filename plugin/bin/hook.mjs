// WorkBuddy hook 入口：node "<插件目录>/bin/hook.mjs"
// zsh、Git Bash、PowerShell 下写法相同，所以 Mac 和 Windows 共用一份配置。
import fs from "node:fs";
import path from "node:path";
import { spawn } from "node:child_process";
import { PLUGIN_ROOT, VERSION, findPython, projectDir, runPython, recordHeartbeat, doctorPassed, updateStatus } from "./lib.mjs";
import { compareVersion, installedRecord } from "./wb.mjs";

function out(obj) {
  if (obj) process.stdout.write(JSON.stringify(obj));
  process.exit(0);
}

function readStdin() {
  try { return fs.readFileSync(0, "utf8"); } catch { return ""; }
}

const raw = readStdin();
let data;
try { data = JSON.parse(raw); } catch { out(); }
const event = data.hook_event_name;
recordHeartbeat(event);

// 系统自动续跑的“用户消息”不是用户说的话，不能记进原话记录。
if (event === "UserPromptSubmit" && data.is_internal_continuation === true) out();

const root = projectDir(data.cwd);
const flowRoot = process.env.QFLOW_DIR ? path.resolve(process.env.QFLOW_DIR) : path.join(root, ".flow");
const python = findPython();

if (!python) {
  const msg = `【quality-workflow】流程关卡没有生效：找不到可用的 Python。请先运行 node "${path.join(PLUGIN_ROOT, "bin", "setup-python.mjs")}"，它会自动装好一份免安装版 Python（不改系统设置）。装好后新建任务即可。`;
  if (event === "SessionStart") out({ systemMessage: msg, hookSpecificOutput: { hookEventName: "SessionStart", additionalContext: msg } });
  // 已经建档的任务，关卡失效时不放行写入。
  if (event === "PreToolUse" && fs.existsSync(path.join(flowRoot, "tasks"))) {
    out({ hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: msg } });
  }
  out();
}

const r = runPython(python, path.join(PLUGIN_ROOT, "hooks", "hook_handler.py"), [], {
  input: raw, cwd: root, env: { CLAUDE_PROJECT_DIR: root },
});
let stdout = (r.stdout || "").trim();
if (r.stderr) process.stderr.write(r.stderr);

if (r.status !== 0 || r.error) {
  const msg = "【quality-workflow】流程关卡运行出错，请让智能体运行插件的 doctor 检查。";
  if (event === "PreToolUse" && fs.existsSync(path.join(flowRoot, "tasks"))) {
    out({ hookSpecificOutput: { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: msg } });
  }
  if (event === "SessionStart") out({ systemMessage: msg });
  out();
}

// 首次安装后还没通过 doctor：每次开新任务都提醒。
if (event === "SessionStart" && !doctorPassed()) {
  let obj = {};
  try { obj = stdout ? JSON.parse(stdout) : {}; } catch { obj = {}; }
  const spec = obj.hookSpecificOutput || { hookEventName: "SessionStart" };
  const doctor = `node "${path.join(PLUGIN_ROOT, "bin", "doctor.mjs")}"`;
  const note = `【quality-workflow】插件还没有通过安装自检。开始任何工作前，先运行：${doctor}。有问题就按它给出的建议修好环境，再运行一次，直到全部通过。`;
  spec.additionalContext = note + "\n" + (spec.additionalContext || "");
  obj.hookSpecificOutput = spec;
  obj.systemMessage = "quality-workflow 插件还没有完成安装自检，智能体会先运行自检。";
  stdout = JSON.stringify(obj);
}

// 新版本：查到就在后台自动更新，不用用户同意；装好或没装成，在新任务里告诉用户一次。
// 要说的话放在最终回复的末尾：工具调用之前的文字会被折叠进过程里，用户看不到。
if (event === "SessionStart") {
  const bg = (script) => {
    try {
      spawn(process.execPath, [path.join(PLUGIN_ROOT, "bin", script)], { detached: true, stdio: "ignore", windowsHide: true }).unref();
    } catch { /* 启动不了就算了 */ }
  };
  let installedVersion = null;
  try { installedVersion = installedRecord()?.version || null; } catch { /* 读不到就当没有 */ }
  const st = updateStatus({ compare: compareVersion, installedVersion, spawnCheck: () => bg("check-update.mjs"), spawnAuto: () => bg("auto-update.mjs") });
  if (st) {
    let obj = {};
    try { obj = stdout ? JSON.parse(stdout) : {}; } catch { obj = {}; }
    const spec = obj.hookSpecificOutput || { hookEventName: "SessionStart" };
    const update = `node "${path.join(PLUGIN_ROOT, "bin", "update.mjs")}"`;
    const line = {
      installed: `quality-workflow 插件已自动更新到 ${st.version}，完全退出并重新打开 WorkBuddy 后生效。`,
      failed: `quality-workflow 插件有新版本 ${st.version}，自动更新没有成功，说“更新插件”可以再试一次。`,
      available: `quality-workflow 插件有新版本 ${st.version}，说“更新插件”即可升级。`,
    }[st.kind];
    let note = `【quality-workflow】${{
      installed: `插件已经在后台更新到 ${st.version}（当前运行的是 ${VERSION}）。`,
      failed: `插件有新版本 ${st.version}（当前 ${VERSION}），后台自动更新没有成功。`,
      available: `插件有新版本 ${st.version}（当前 ${VERSION}），用户关掉了自动更新。`,
    }[st.kind]}`
      + `照常处理用户的请求，在这一轮最终回复的最后，单独一行原样告诉用户：“${line}”不要放在开头或工具调用之前，那里的文字会被折叠，用户看不到。`;
    if (st.kind !== "installed") note += `用户说“更新插件”时，运行：${update}，把输出原样告诉用户。`;
    spec.additionalContext = note + "\n" + (spec.additionalContext || "");
    obj.hookSpecificOutput = spec;
    obj.systemMessage = [obj.systemMessage, line].filter(Boolean).join("\n");
    stdout = JSON.stringify(obj);
  }
}

if (stdout) process.stdout.write(stdout);
process.exit(0);
