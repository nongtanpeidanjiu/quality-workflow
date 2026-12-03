// 自动更新：查到 GitHub 上有新版本，就在后台直接更新，不用用户同意。
// 由 check-update.mjs 查到新版本后调用，或由 hook 在新任务开始时启动。结果写到 ~/.quality-workflow/auto-update.json，
// 下一个新任务开始时 hook 会读它，告诉用户“已经更新，重启后生效”，或者更新没成功时提醒用户说“更新插件”。
// 设置环境变量 QFLOW_NO_AUTO_UPDATE=1（或 QFLOW_NO_UPDATE_CHECK=1）可以关掉。
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { STATE_HOME, VERSION, PLUGIN_ROOT } from "./lib.mjs";
import * as W from "./wb.mjs";

const LOCK = path.join(STATE_HOME, "auto-update.lock");
const RESULT = path.join(STATE_HOME, "auto-update.json");

function quit() { process.exit(0); }

if (process.env.QFLOW_NO_UPDATE_CHECK === "1" || process.env.QFLOW_NO_AUTO_UPDATE === "1") quit();
const target = W.readJson(path.join(STATE_HOME, "latest.json"))?.version;
if (!target || W.compareVersion(target, VERSION) <= 0) quit();
// 只更新由 WorkBuddy 插件市场装上的插件；没装记录（比如开发时直接运行）就不动。
const installed = W.installedRecord();
if (!installed) quit();
if (installed.version && W.compareVersion(installed.version, target) >= 0) quit(); // 已经装上了，等用户重启

// 同时开了几个任务时，只让一个去更新。锁超过 15 分钟算是上次没收尾，可以接手。
function lock() {
  fs.mkdirSync(STATE_HOME, { recursive: true });
  for (let i = 0; i < 2; i += 1) {
    try { fs.closeSync(fs.openSync(LOCK, "wx")); return true; } catch {
      try {
        if (Date.now() - fs.statSync(LOCK).mtimeMs < 15 * 60 * 1000) return false;
        fs.unlinkSync(LOCK);
      } catch { return false; }
    }
  }
  return false;
}
if (!lock()) quit();

try {
  const r = spawnSync(process.execPath, [path.join(PLUGIN_ROOT, "bin", "update.mjs")], {
    encoding: "utf8", windowsHide: true, timeout: 10 * 60 * 1000, input: "",
  });
  const now = W.installedRecord()?.version || null;
  const ok = r.status === 0 && Boolean(now) && W.compareVersion(now, target) >= 0;
  const out = `${r.stdout || ""}${r.stderr || ""}`.trim().slice(-2000);
  fs.writeFileSync(RESULT, JSON.stringify({ ts: Date.now(), from: VERSION, target, ok, installed: now, out }, null, 2));
} catch { /* 记不下就算了，下次再试 */ } finally {
  try { fs.unlinkSync(LOCK); } catch { /* 已经没了 */ }
}
