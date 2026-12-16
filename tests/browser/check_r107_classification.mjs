import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:net";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const pythonExe = "C:\\Users\\hp\\AppData\\Local\\Python\\pythoncore-3.14-64\\python.exe";
const edgePath = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const runDir = fs.mkdtempSync(path.join(root, "instance", "r107-browser-"));
const db = path.join(runDir, "r107_browser.sqlite3");
const edgeProfile = fs.mkdtempSync(path.join(os.tmpdir(), "nunify-r107-edge-"));

function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      server.close((error) => (error ? reject(error) : resolve(port)));
    });
  });
}

function safeEnv() {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (/^(DATABASE_URL|CRM_TEST_POSTGRES_URL|CRM_HUBSPOT|HUBSPOT_|APOLLO_|SMTP_|RENDER_|NEON_)/i.test(key)) {
      delete env[key];
    }
  }
  env.CRM_APOLLO_ALLOW_PAID = "0";
  env.CRM_HANDOFF_EMAIL_ENABLED = "0";
  return env;
}

function runPython(code, args = []) {
  const result = spawnSync(pythonExe, ["-B", "-c", code, ...args], {
    cwd: root,
    env: safeEnv(),
    encoding: "utf8",
    maxBuffer: 2 * 1024 * 1024,
  });
  if (result.status !== 0) {
    throw new Error(`Python helper failed (${result.status}): ${result.stderr}`);
  }
  return result.stdout.trim();
}

function seedClassificationFixtures() {
  const code = String.raw`
import json, sys
from contextlib import closing
from datetime import datetime, timezone
from account_store import SqlAccountProfile
from crm_core.ingest import evaluate_intake
from crm_store import connect
from ingest_store import SourceStore
from workflow_store import transaction

obs = datetime(2026, 4, 20, 15, 0, tzinfo=timezone.utc)
with closing(connect(sys.argv[1])) as conn, transaction(conn):
    admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
    conn.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('upload_feed', 'Upload Feed', 'upload')")
    ingest = SourceStore(conn)
    evaluate_intake(ingest, "upload_feed", {"name": "State Polytechnic", "domain": "statepoly.edu", "source_id": "b1"})
    evaluate_intake(ingest, "upload_feed", {"name": "NorthHelpers", "domain": "northhelpers.org", "source_id": "b2"})
    evaluate_intake(ingest, "upload_feed", {"name": "Custom Agency Firm", "domain": "customfirm.io", "source_id": "b3"})
    evaluate_intake(ingest, "upload_feed", {"name": "Plain Biz", "domain": "plainbiz.com", "source_id": "b4"})
    evaluate_intake(ingest, "upload_feed", {"name": "Manual Locked Co", "domain": "manuallocked.com", "source_id": "b5"})
    plain_id = conn.execute("SELECT id FROM accounts WHERE domain = 'plainbiz.com'").fetchone()["id"]
    manual_id = conn.execute("SELECT id FROM accounts WHERE domain = 'manuallocked.com'").fetchone()["id"]
    SqlAccountProfile(conn).save_type(manual_id, admin_id, "Corporate", "University", obs)
    print(json.dumps({"plain_id": plain_id, "manual_id": manual_id}))
`;
  return JSON.parse(runPython(code, [db]));
}

function dbState() {
  const code = String.raw`
import json, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.row_factory = sqlite3.Row
rows = c.execute("SELECT name, domain, organization_type, type_rule, type_confidence, type_review_status FROM accounts ORDER BY id").fetchall()
print(json.dumps({r["domain"]: dict(r) for r in rows}))
c.close()
`;
  return JSON.parse(runPython(code, [db]));
}

class DevTools {
  constructor(url) {
    this.socket = new WebSocket(url);
    this.sequence = 0;
    this.pending = new Map();
    this.opened = new Promise((resolve, reject) => {
      this.socket.addEventListener("open", resolve, { once: true });
      this.socket.addEventListener("error", reject, { once: true });
    });
    this.socket.addEventListener("message", (event) => {
      const message = JSON.parse(String(event.data));
      if (!message.id) return;
      const item = this.pending.get(message.id);
      if (!item) return;
      this.pending.delete(message.id);
      clearTimeout(item.timer);
      if (message.error) item.reject(new Error(`DevTools ${item.method} failed: ${message.error.message}`));
      else item.resolve(message.result ?? {});
    });
  }

  async send(method, params = {}) {
    await this.opened;
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`DevTools timed out on ${method}.`));
      }, 15000);
      this.pending.set(id, { resolve, reject, timer, method });
      this.socket.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
      userGesture: true,
    });
    if (result.exceptionDetails) {
      throw new Error(`Browser script failed: ${result.exceptionDetails.text || "runtime exception"}`);
    }
    return result.result?.value;
  }

  async path() {
    return this.evaluate("location.pathname");
  }

  async text() {
    return this.evaluate("document.body.innerText");
  }

  async waitFor(check, description, timeoutMs = 15000) {
    const end = Date.now() + timeoutMs;
    let last;
    while (Date.now() < end) {
      try {
        last = await check();
        if (last) return last;
      } catch { /* navigating */ }
      await delay(120);
    }
    throw new Error(`Timed out waiting for ${description}; last value: ${String(last).slice(0, 200)}`);
  }

  async navigate(url) {
    await this.send("Page.navigate", { url });
    await this.waitFor(async () => (await this.evaluate("document.readyState")) === "complete", `load ${url}`);
  }

  close() {
    try { this.socket.close(); } catch { /* already closed */ }
  }
}

async function newPage(debugPort, url) {
  const response = await fetch(`http://127.0.0.1:${debugPort}/json/new?${encodeURIComponent(url)}`, { method: "PUT" });
  if (!response.ok) throw new Error("Edge did not create browser tab.");
  const target = await response.json();
  const page = new DevTools(target.webSocketDebuggerUrl);
  await page.send("Page.enable");
  await page.send("Runtime.enable");
  return page;
}

async function waitForServer(url) {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch { /* starting */ }
    await delay(150);
  }
  throw new Error("Local CRM server did not start within 20 seconds.");
}

async function signIn(page, baseUrl, email) {
  await page.navigate(`${baseUrl}/login`);
  await page.waitFor(async () => (await page.evaluate("document.querySelector('input[name=email]') !== null")), "login form");
  await page.evaluate(`(()=>{document.querySelector('input[name=email]').value=${JSON.stringify(email)};document.querySelector('input[name=password]').value='nunify-demo';document.querySelector('form[action="/login"]').requestSubmit();return true})()`);
  await page.waitFor(async () => (await page.path()) !== "/login", `sign-in completion for ${email}`);
}

async function signOut(page, baseUrl) {
  await page.evaluate("(()=>{const f=document.querySelector('form[action$=\"/logout\"]');if(!f)throw new Error('Missing logout form');f.requestSubmit();return true})()");
  await page.waitFor(async () => (await page.path()) === "/login", "sign-out");
  assert.ok(baseUrl);
}

async function main() {
  assert.ok(fs.existsSync(edgePath), "Microsoft Edge binary is required.");
  const appPort = await freePort();
  let debugPort = await freePort();
  while (debugPort === appPort) debugPort = await freePort();
  const baseUrl = `http://127.0.0.1:${appPort}`;
  const app = spawn(pythonExe, ["-B", "app.py", "--demo", "--db", db, "--port", String(appPort)], {
    cwd: root,
    env: safeEnv(),
    stdio: "ignore",
    windowsHide: true,
  });

  let edge;
  let tab;
  try {
    await waitForServer(`${baseUrl}/login`);
    const ids = seedClassificationFixtures();
    edge = spawn(edgePath, [
      "--headless=new", "--disable-gpu", "--disable-extensions", "--no-first-run", "--no-default-browser-check",
      "--remote-debugging-address=127.0.0.1", `--remote-debugging-port=${debugPort}`, "--remote-allow-origins=*",
      `--user-data-dir=${edgeProfile}`, "about:blank",
    ], { stdio: "ignore", windowsHide: true });
    await waitForServer(`http://127.0.0.1:${debugPort}/json/version`);
    tab = await newPage(debugPort, `${baseUrl}/login`);

    // 1. Admin walkthrough
    await signIn(tab, baseUrl, "admin@example.test");
    await tab.evaluate(`(()=>{const l=[...document.querySelectorAll('a')].find(a=>a.textContent.trim()==='Account classification');if(!l)throw new Error('Missing nav link');l.click();return true})()`);
    await tab.waitFor(async () => (await tab.path()) === "/account-classification", "classification page");
    let text = await tab.text();
    assert.match(text, /NorthHelpers/);
    assert.match(text, /Plain Biz/);

    // Save known agency domains and verify persistence across reload
    await tab.evaluate(`(()=>{const ta=document.querySelector('textarea[name="agency_domains"]');ta.value='customfirm.io\\nmanuallocked.com';document.querySelector('form[action$="/settings"]').requestSubmit();return true})()`);
    await tab.waitFor(async () => (await tab.text()).includes("Classification rules saved."), "settings flash");
    await tab.navigate(`${baseUrl}/account-classification`);
    const savedDomains = await tab.evaluate("document.querySelector('textarea[name=\"agency_domains\"]').value");
    assert.equal(savedDomains, "customfirm.io\nmanuallocked.com");

    // Re-run classification: updates customfirm.io -> Agency while preserving manual override on manuallocked.com
    await tab.evaluate("(()=>{document.querySelector('form[action$=\"/rerun\"] button').click();return true})()");
    await tab.waitFor(async () => (await tab.text()).includes("Updated 1 accounts"), "rerun summary flash");
    const afterRerun = dbState();
    assert.equal(afterRerun["manuallocked.com"].organization_type, "University");
    assert.equal(afterRerun["manuallocked.com"].type_rule, "manual");
    assert.equal(afterRerun["customfirm.io"].organization_type, "Agency");
    assert.equal(afterRerun["customfirm.io"].type_rule, "domain_list:agency");

    // Confirm NorthHelpers in pending queue
    await tab.evaluate(`(()=>{const row=[...document.querySelectorAll('.workflow-row')].find(r=>r.innerText.includes('NorthHelpers'));if(!row)throw new Error('Missing NorthHelpers row');row.querySelector('form[action$="/confirm"] button').click();return true})()`);
    await tab.waitFor(async () => (await tab.text()).includes("Confirmed NorthHelpers as Association."), "confirm NorthHelpers flash");
    assert.equal(await tab.evaluate("[...document.querySelectorAll('.workflow-row')].some(r=>r.innerText.includes('NorthHelpers'))"), false);

    // Open Plain Biz detail page and confirm there
    await tab.evaluate(`(()=>{const link=[...document.querySelectorAll('a')].find(a=>a.textContent.trim()==='Plain Biz');if(!link)throw new Error('Missing Plain Biz link');link.click();return true})()`);
    await tab.waitFor(async () => (await tab.path()) === `/accounts/${ids.plain_id}`, "Plain Biz detail page");
    assert.match(await tab.text(), /Default corporate fallback \(low - needs review\)/);
    await tab.evaluate(`(()=>{const b=[...document.querySelectorAll('button')].find(btn=>btn.textContent.includes('Confirm Corporate'));if(!b)throw new Error('Missing Confirm Corporate button');b.click();return true})()`);
    await tab.waitFor(async () => !(await tab.text()).includes("needs review"), "Plain Biz confirmed");

    // Verify Admin /audit-log records
    await tab.navigate(`${baseUrl}/audit-log`);
    const auditText = await tab.text();
    assert.match(auditText, /Saved the account classification rules\./);
    assert.match(auditText, /Confirmed organization type as Association\./);

    // 2. Manager walkthrough: can view /account-classification read-only with disabled inputs and no mutation buttons
    await signOut(tab, baseUrl);
    await signIn(tab, baseUrl, "manager@example.test");
    await tab.evaluate(`(()=>{const l=[...document.querySelectorAll('a')].find(a=>a.textContent.trim()==='Account classification');if(!l)throw new Error('Manager missing nav link');l.click();return true})()`);
    await tab.waitFor(async () => (await tab.path()) === "/account-classification", "manager classification page");
    assert.equal(await tab.evaluate("document.querySelector('form[action$=\"/rerun\"]') === null"), true);
    assert.equal(await tab.evaluate("document.querySelector('textarea[name=\"agency_domains\"]').disabled"), true);

    // 3. SDR walkthrough: no nav link and 403 on /account-classification
    await signOut(tab, baseUrl);
    await signIn(tab, baseUrl, "riya@example.test");
    assert.equal(await tab.evaluate("[...document.querySelectorAll('a')].some(a=>a.textContent.trim()==='Account classification')"), false);
    await tab.navigate(`${baseUrl}/account-classification`);
    assert.match(await tab.text(), /Forbidden|Access denied/i);

    console.log(JSON.stringify({
      environment: "local disposable SQLite + headless Microsoft Edge CDP",
      admin_verified: true,
      manager_read_only_verified: true,
      sdr_forbidden_verified: true,
      audit_log_verified: true,
    }, null, 2));
  } finally {
    tab?.close();
    if (edge && !edge.killed) edge.kill();
    if (app && !app.killed) app.kill();
    await delay(300);
    fs.rmSync(runDir, { recursive: true, force: true });
    fs.rmSync(edgeProfile, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(error.stack || error.message || error);
  process.exitCode = 1;
});
