// Installs this checkout from git on a fresh OpenClaw, as a person would, and checks what the
// plugin depends on still holds: the SDK's exports, signing in with a password, and each signal
// reaching a forwarder sealed. It needs no model, so a run's reply is checked from the SDK's types.
//
//   node test/contract/openclaw.mjs [version]        (default: latest)
//
// It installs this checkout's committed state, or MOONSTONE_INSTALL_SOURCE, such as the published
// `git:linuz90/moonstone-plugin#v0.2.0`.
import assert from "node:assert/strict";
import { execFile, execFileSync, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { promisify } from "node:util";
import { startForwarder } from "./forwarder.mjs";

const version = process.argv[2] ?? "latest";
const repo = resolve(import.meta.dirname, "../..");
const root = mkdtempSync(join(tmpdir(), "moonstone-contract-"));
const port = 20000 + Math.floor(Math.random() * 20000);
const password = randomBytes(18).toString("base64url");
const forwarder = await startForwarder();
const env = {
  PATH: process.env.PATH,
  HOME: root,
  OPENCLAW_HOME: join(root, "home"),
  OPENCLAW_STATE_DIR: join(root, "state"),
  OPENCLAW_CONFIG_PATH: join(root, "state/openclaw.json"),
  OPENCLAW_PROFILE: "contract",
  OPENCLAW_GATEWAY_PASSWORD: password,
  MOONSTONE_FORWARDER_ORIGIN: forwarder.origin,
};
const binary = join(root, "runtime/node_modules/.bin/openclaw");
const openclaw = (...args) => execFileSync(binary, args, { env, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
// Not the sync form: the forwarder answers on this process's event loop.
const call = async (method, params = {}) => {
  const { stdout } = await promisify(execFile)(binary, ["gateway", "call", method, "--port", String(port), "--params", JSON.stringify(params), "--json", "--timeout", "60000"], { env });
  return JSON.parse(stdout);
};

let gateway;
try {
  execFileSync("npm", ["install", "--prefix", join(root, "runtime"), "--no-audit", "--no-fund", `openclaw@${version}`], { stdio: "ignore" });
  const installed = JSON.parse(readFileSync(join(root, "runtime/node_modules/openclaw/package.json"), "utf8")).version;
  console.log(`OpenClaw ${installed}`);

  // Not a promise of OpenClaw's: where the reply text comes from. Fails loudly if it's renamed.
  const types = join(root, "runtime/node_modules/openclaw/dist");
  const declared = readdirSync(types, { recursive: true }).filter((file) => String(file).endsWith(".d.ts"));
  const declares = (word) => declared.some((file) => readFileSync(join(types, String(file)), "utf8").includes(word));
  assert.ok(declares("terminalReply"), "terminalReply left the SDK's types");
  // An automation's post: the transcript listener the plugin hears it on, and the field that marks it.
  assert.ok(declares("onSessionTranscriptUpdate"), "onSessionTranscriptUpdate left the SDK's types");
  assert.ok(readdirSync(types).some((file) => file.endsWith(".mjs") && readFileSync(join(types, file), "utf8").includes("openclawAutomation")), "automation posts no longer carry openclawAutomation");
  // A job run inside a chat (route.ts, `scheduledRunInChat`): its prompt row's source, beside the run id the copy of its result names.
  assert.ok(readdirSync(types).some((file) => file.endsWith(".mjs") && readFileSync(join(types, file), "utf8").includes("`cron_execution`")), "a job run inside a chat lost its prompt row's cron_execution source");
  // A failure handed to an agent (failures.ts): the version it reads and the repair turn's prompt row.
  assert.ok(declares("PluginRuntimeCore") && declares("version: string"), "the plugin runtime no longer says its version");
  const repair = readdirSync(types).find((file) => file.endsWith(".mjs") && readFileSync(join(types, file), "utf8").includes("Automation repair request from the scheduler"));
  if (repair) assert.ok(readFileSync(join(types, repair), "utf8").includes("(id ${"), "the repair turn's prompt no longer names its job as (id …)");
  assert.ok(!repair || readdirSync(types).some((file) => file.endsWith(".mjs") && readFileSync(join(types, file), "utf8").includes("source:`cron_failure_repair`")), "the repair turn's prompt row lost its cron_failure_repair source");

  openclaw("onboard", "--non-interactive", "--accept-risk", "--mode", "local", "--auth-choice", "skip", "--gateway-bind", "loopback", "--gateway-port", String(port),
    "--gateway-auth", "password", "--gateway-password", password, "--secret-input-mode", "ref", "--tailscale", "off", "--skip-channels", "--skip-daemon",
    "--skip-skills", "--skip-search", "--skip-hooks", "--skip-ui", "--skip-health", "--workspace", join(root, "workspace"), "--suppress-gateway-token-output", "--json");

  const startGateway = async () => {
    gateway = spawn(binary, ["gateway", "run", "--port", String(port), "--bind", "loopback"], { env, stdio: "ignore" });
    for (let i = 0; ; i++) {
      if (await fetch(`http://127.0.0.1:${port}/healthz`).then((r) => r.ok, () => false)) return;
      assert.ok(i < 120, "the gateway never answered");
      await new Promise((done) => setTimeout(done, 1000));
    }
  };
  const stopGateway = async () => {
    const child = gateway;
    gateway = undefined;
    if (!child || child.exitCode !== null) return;
    await new Promise((done) => {
      const timer = setTimeout(() => { child.kill("SIGKILL"); }, 10000);
      child.once("exit", () => { clearTimeout(timer); done(); });
      child.kill();
    });
  };
  const waitForPlugin = async () => {
    let status;
    for (let i = 0; ; i++) {
      status = await call("moonstone.notifications.status").catch(() => null);
      if (status?.listening?.approvals && status.listening.questions) return status;
      assert.ok(i < 60, `the plugin never signed in: ${JSON.stringify(status)}`);
      await new Promise((done) => setTimeout(done, 1000));
    }
  };

  await startGateway();

  const hasBootMaintenanceRace = (v) => {
    const m = /^(\d+)\.(\d+)\.(\d+)/.exec(String(v ?? "").trim());
    if (!m) return false;
    const [y, mo, d] = m.slice(1, 4).map(Number);
    return y > 2026 || (y === 2026 && (mo > 12 || (mo === 12 && d >= 1)));
  };

  const source = process.env.MOONSTONE_INSTALL_SOURCE ?? `git:file://${repo}`;
  const installPlugin = () => openclaw("plugins", "install", source, "--force", "--accept-capabilities");
  installPlugin();
  try {
    openclaw("plugins", "enable", "moonstone");
  } catch (error) {
    // OpenClaw 2026.12.1 runs background plugin maintenance right after boot and reads the
    // installed-plugin index before taking the lifecycle lease, so an install that lands mid-boot
    // can be wiped from that index right before `enable` runs (openclaw/README.md, "What could
    // break between OpenClaw releases"). When `enable` fails with this diagnostic on an affected
    // release, maintenance has released the lease, so one install + enable retry restores the
    // index without masking real install failures; the restart check below verifies durability.
    const plain = `${error?.stdout ?? ""}\n${error?.stderr ?? ""}`.replace(/\u001b\[[0-9;]*m/g, "");
    const missing = plain
      .split(/\r?\n/)
      .some((line) => /^(?:\[openclaw\]\s+Reason:\s*|Error:\s*)?plugin not installed: moonstone$/i.test(line.trim()));
    if (!hasBootMaintenanceRace(installed) || !missing) throw error;
    console.log("retrying install after OpenClaw boot plugin maintenance wiped the installed index");
    installPlugin();
    openclaw("plugins", "enable", "moonstone");
  }

  const status = await waitForPlugin();
  assert.equal(status.protocol, 2);
  assert.equal(status.liveActivities, 2);
  console.log(`plugin ${status.version} installed from ${process.env.MOONSTONE_INSTALL_SOURCE ?? "this checkout"}, approvals and questions signed in with a password`);

  await call("moonstone.notifications.register", forwarder.device);
  assert.equal((await call("moonstone.notifications.test", { id: forwarder.device.id, test: "nonce-1" })).status, 200);
  const test = await forwarder.waitFor((m) => m.title === "Moonstone notifications", "test alert");
  assert.equal(test.kind, "reply");
  assert.equal(test.test, "nonce-1");
  assert.ok(Number.isSafeInteger(test.seq));
  console.log("test alert sealed, posted and opened");

  const questionId = `ask_${randomBytes(16).toString("hex")}`;
  await call("question.request", { id: questionId, questions: [{ questionId: "q1", header: "Contract", question: "Red or blue?", options: [{ label: "Red", value: "red" }, { label: "Blue", value: "blue" }] }], agentId: "main", sessionKey: "agent:main:ios-native-contract", timeoutMs: 60000 });
  const question = await forwarder.waitFor((m) => m.questionId === questionId, "question");
  assert.equal(question.body, "Red or blue?");
  assert.ok(question.seq > test.seq);
  console.log("question sealed from a live event");

  // A message posted with chat.inject starts no run: only the transcript listener hears it.
  const chat = "agent:main:ios-native-inject";
  await call("sessions.create", { key: chat, agentId: "main", label: "Contract inject" });
  await call("chat.inject", { sessionKey: chat, message: "Your build finished." });
  const injected = await forwarder.waitFor((m) => m.sessionKey === chat, "chat.inject reply");
  assert.equal(injected.kind, "reply");
  assert.equal(injected.body, "Your build finished.");
  console.log("chat.inject message sealed from the transcript listener");

  const delivery = (await call("moonstone.notifications.status")).devices.find((d) => d.id === forwarder.device.id)?.delivery;
  assert.equal(delivery?.status, 200);
  assert.equal(delivery?.seq, injected.seq);
  console.log("status reports the last delivery");

  await stopGateway();
  await startGateway();
  const restarted = await waitForPlugin();
  assert.equal(restarted.protocol, 2);
  assert.equal(restarted.liveActivities, 2);
  console.log("plugin survived a gateway restart");
  console.log("OK");
} finally {
  gateway?.kill();
  forwarder.close();
  await new Promise((done) => setTimeout(done, 1500));
  rmSync(root, { recursive: true, force: true, maxRetries: 5, retryDelay: 500 });
}
