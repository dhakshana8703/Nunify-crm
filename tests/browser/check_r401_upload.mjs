import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { setTimeout as delay } from "node:timers/promises";
import { createServer } from "node:net";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const pythonExe = "C:\\Users\\hp\\AppData\\Local\\Python\\pythoncore-3.14-64\\python.exe";
const edgePath = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const fixture = path.join(root, "docs", "fixtures", "r4-01-workbook.xlsx");
const db = path.join(root, "instance", `r401-browser-${Date.now()}.sqlite3`);
const evidenceDir = path.join(root, "instance", "r401-browser-evidence");
const edgeProfile = fs.mkdtempSync(path.join(os.tmpdir(), "nunify-r401-edge-"));

function freePort() {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      server.close((error) => error ? reject(error) : resolve(port));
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

function python(code, args = []) {
  const result = spawnSync(pythonExe, ["-c", code, ...args], {
    cwd: root, env: safeEnv(), encoding: "utf8", maxBuffer: 2 * 1024 * 1024,
  });
  if (result.status !== 0) {
    const reason = result.error?.code || result.status || "unknown process error";
    throw new Error(`Local SQLite fixture command failed (${reason}). ${result.stderr?.slice(0, 1000) || ""}`);
  }
  return result.stdout.trim();
}

function dbSnapshot(runId = null) {
  const code = String.raw`import json,sqlite3,sys
p=sys.argv[1]; c=sqlite3.connect(p); c.row_factory=sqlite3.Row
tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
out={"accounts":c.execute("SELECT count(*) FROM accounts").fetchone()[0],
     "people":c.execute("SELECT count(*) FROM people").fetchone()[0],
     "handoffs":c.execute("SELECT count(*) FROM handoffs").fetchone()[0],
     "queued_other_runs":c.execute("SELECT count(*) FROM source_runs WHERE state IN ('queued','running') AND id<>coalesce(?, -1)",(sys.argv[2] if len(sys.argv)>2 and sys.argv[2] else None,)).fetchone()[0]}
if "file_upload_runs" in tables and len(sys.argv)>2 and sys.argv[2]:
 r=c.execute("SELECT staged_count,selected_count,imported_count,skipped_count,preview_counts_json,filters_json FROM file_upload_runs WHERE run_id=?",(sys.argv[2],)).fetchone()
 out["upload"]={k:r[k] for k in r.keys()} if r else None
 if r: out["upload"]["preview_counts_json"]=json.loads(r["preview_counts_json"]); out["upload"]["filters_json"]=json.loads(r["filters_json"])
 out["raw_statuses"]={r[0]:r[1] for r in c.execute("SELECT status,count(*) FROM raw_records WHERE run_id=? GROUP BY status",(sys.argv[2],))}
out["target_accounts"]=[dict(r) for r in c.execute("SELECT id,name,domain,organization_type FROM accounts WHERE domain IN ('r401-harbor.example','r401-bayview.example','r401-juniper.example') ORDER BY domain")]
out["target_people"]=c.execute("SELECT count(*) FROM people WHERE email LIKE '%@r401-%' ").fetchone()[0]
out["templates"]=c.execute("SELECT count(*) FROM source_upload_templates WHERE source_slug='r4-01-demo-import'").fetchone()[0]
out["attributes"]=c.execute("SELECT count(*) FROM account_attributes WHERE source_slug='r4-01-demo-import'").fetchone()[0]
out["provenance"]=c.execute("SELECT count(*) FROM account_sources WHERE source_slug='r4-01-demo-import'").fetchone()[0]
print(json.dumps(out)); c.close()`;
  return JSON.parse(python(code, [db, runId == null ? "" : String(runId)]));
}

function seedLocalOnly() {
  const code = String.raw`import sqlite3,sys
c=sqlite3.connect(sys.argv[1]); c.execute("PRAGMA foreign_keys=ON")
c.execute("INSERT INTO accounts(identity_key,name,domain,organization_type) VALUES(?,?,?,?)",
          ("r401-harbor.example","Harbor Library Network","r401-harbor.example","Association"))
account_id=c.execute("SELECT id FROM accounts WHERE domain='r401-harbor.example'").fetchone()[0]
c.execute("INSERT INTO account_work(account_id,stage,revision) VALUES(?, 'discovered', 0)",(account_id,))
c.execute("INSERT INTO suppression(kind,value,reason,reason_note,created_at) VALUES('domain','r401-blocked.example','manual','Synthetic R4-01 browser fixture','2026-12-16T00:00:00+00:00')")
c.commit(); c.close()`;
  python(code, [db]);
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
      expression, awaitPromise: true, returnByValue: true, userGesture: true,
    });
    if (result.exceptionDetails) {
      throw new Error(`Browser script failed: ${result.exceptionDetails.text || "runtime exception"}`);
    }
    return result.result?.value;
  }

  async setFile(selector, filename) {
    const { root: document } = await this.send("DOM.getDocument", { depth: -1, pierce: true });
    const { nodeId } = await this.send("DOM.querySelector", { nodeId: document.nodeId, selector });
    assert.ok(nodeId, `Could not find browser file input ${selector}.`);
    await this.send("DOM.setFileInputFiles", { files: [filename], nodeId });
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
      } catch { /* page may be navigating */ }
      await delay(150);
    }
    throw new Error(`Timed out waiting for ${description}; last value: ${String(last).slice(0, 200)}`);
  }

  async navigate(url) {
    await this.send("Page.navigate", { url });
    await this.waitFor(async () => (await this.evaluate("document.readyState")) === "complete", "page load");
  }

  async screenshot(filename) {
    const result = await this.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
    fs.writeFileSync(path.join(evidenceDir, filename), Buffer.from(result.data, "base64"));
  }

  close() {
    try { this.socket.close(); } catch { /* already closed */ }
  }
}

async function newPage(debugPort, url) {
  const response = await fetch(`http://127.0.0.1:${debugPort}/json/new?${encodeURIComponent(url)}`, { method: "PUT" });
  if (!response.ok) throw new Error("Edge did not create a local demo browser tab.");
  const target = await response.json();
  const page = new DevTools(target.webSocketDebuggerUrl);
  await page.send("Page.enable");
  await page.send("Runtime.enable");
  return page;
}

async function fillAndSubmit(page, selectors, values, file) {
  if (file) await page.setFile(selectors.file, file);
  const updates = Object.entries(values).map(([selector, value]) =>
    `(()=>{const e=document.querySelector(${JSON.stringify(selector)});if(!e)throw new Error('Missing '+${JSON.stringify(selector)});e.value=${JSON.stringify(value)};if(e.value!==${JSON.stringify(value)})throw new Error('Invalid option '+${JSON.stringify(value)});})()`
  ).join(";");
  const submit = `(()=>{const f=document.querySelector(${JSON.stringify(selectors.form)});if(!f)throw new Error('Missing form');f.requestSubmit();return true})()`;
  await page.evaluate(`(()=>{${updates};return true})()`);
  await page.evaluate(submit);
}

async function waitForServer(url) {
  const deadline = Date.now() + 20000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url);
      if (response.ok) return;
    } catch { /* local server is starting */ }
    await delay(200);
  }
  throw new Error("Local CRM did not start within 20 seconds.");
}

async function main() {
  assert.ok(fs.existsSync(edgePath), "Microsoft Edge is required for the real-browser walkthrough.");
  assert.ok(fs.existsSync(fixture), "Synthetic R4-01 workbook fixture is missing.");
  fs.mkdirSync(evidenceDir, { recursive: true });
  const appPort = await freePort();
  let debugPort = await freePort();
  while (debugPort === appPort) debugPort = await freePort();
  const baseUrl = `http://127.0.0.1:${appPort}`;
  const env = safeEnv();
  const app = spawn(pythonExe, ["-B", "app.py", "--demo", "--db", db, "--port", String(appPort)], {
    cwd: root, env, stdio: "ignore", windowsHide: true,
  });
  let edge;
  let admin;
  let manager;
  try {
    await waitForServer(`${baseUrl}/login`);
    seedLocalOnly();
    const before = dbSnapshot();
    edge = spawn(edgePath, [
      "--headless=new", "--disable-gpu", "--disable-extensions", "--no-first-run", "--no-default-browser-check",
      "--remote-debugging-address=127.0.0.1", `--remote-debugging-port=${debugPort}`, "--remote-allow-origins=*",
      `--user-data-dir=${edgeProfile}`, "about:blank",
    ], { stdio: "ignore", windowsHide: true });
    await waitForServer(`http://127.0.0.1:${debugPort}/json/version`);
    admin = await newPage(debugPort, `${baseUrl}/login`);
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('input[name=email]') !== null")), "sign-in screen");
    await admin.evaluate(`(()=>{document.querySelector('input[name=email]').value='admin@example.test';document.querySelector('input[name=password]').value='nunify-demo';document.querySelector('form').requestSubmit();return true})()`);
    await admin.waitFor(async () => (await admin.path()) === "/sources", "Admin Sources page");
    assert.match(await admin.text(), /Upload organizations and contacts/);
    await admin.screenshot("r401-admin-sources.png");

    await fillAndSubmit(admin, { form: 'form[action="/sources/upload"]', file: 'input[name="source_file"]' }, {
      'select[name="source_slug"]': "__new__", 'input[name="source_name"]': "R4-01 Demo Import",
    }, fixture);
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('select[name=sheet_name]') !== null")), "worksheet selection screen");
    assert.match(await admin.text(), /Choose a worksheet/);
    await admin.screenshot("r401-select-worksheet.png");
    await fillAndSubmit(admin, { form: 'form[action="/sources/upload"]', file: 'input[name="source_file"]' }, {
      'input[name="source_slug"]': "__new__", 'input[name="source_name"]': "R4-01 Demo Import",
      'select[name="sheet_name"]': "Association roster",
    }, fixture);
    await admin.waitFor(async () => /^\/sources\/runs\/\d+$/.test(await admin.path()), "staged upload page");
    const runPath = await admin.path();
    const runId = Number(runPath.split("/").at(-1));
    const staged = dbSnapshot(runId);
    assert.equal(staged.accounts, before.accounts);
    assert.equal(staged.people, before.people);
    assert.equal(staged.upload.staged_count, 7);
    assert.equal(staged.raw_statuses.staged, 7);
    await admin.screenshot("r401-column-mapping.png");

    const mappings = {
      name: "Organization Name", domain: "Website", organization_type: "Type", country: "Country",
      region: "State / Region", city: "City", members: "Members", account_phone: "Organization Phone",
      linkedin_company_url: "Company LinkedIn URL", source_id: "Organization ID",
      person_first_name: "First Name", person_last_name: "Last Name", person_title: "Title",
      person_email: "Email", person_phone: "Phone", person_linkedin_url: "LinkedIn URL",
    };
    const mapValues = Object.fromEntries(Object.entries(mappings).map(([field, header]) => [`select[name="mapping_${field}"]`, header]));
    mapValues['select[name="default_organization_type"]'] = "Association";
    mapValues['select[name="default_platform"]'] = "unknown";
    mapValues['select[name="default_region"]'] = "US";
    await admin.evaluate(`(()=>{for(const [s,v] of Object.entries(${JSON.stringify(mapValues)})){const e=document.querySelector(s);if(!e)throw new Error('Missing '+s);e.value=v;if(e.value!==v)throw new Error('Invalid option '+v)}const extra=document.querySelector('input[name="keep_columns"][value="Intake Reference"]');if(!extra)throw new Error('Missing extra-column control');extra.checked=true;document.querySelector('input[name="default_tags"]').value='r4-01-demo';document.querySelector('input[name="save_template"]').checked=true;document.querySelector('input[name="template_name"]').value='Roster layout';document.querySelector('form[action$="/mapping"]').requestSubmit();return true})()`);
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('#upload-filters-heading') !== null")), "mapping result and preview controls");
    let snapshot = dbSnapshot(runId);
    assert.deepEqual(snapshot.upload.preview_counts_json,
      { merge: 1, new: 2, duplicate: 1, suppressed: 1, invalid: 2, filtered: 0 });
    const initialPreview = structuredClone(snapshot.upload.preview_counts_json);
    assert.equal(snapshot.accounts, before.accounts);
    assert.equal(snapshot.people, before.people);

    await admin.evaluate(`(()=>{const set=(s,v)=>{const e=document.querySelector(s);if(!e)throw new Error('Missing '+s);e.value=v};set('select[name="filter_1_column"]','Members');set('select[name="filter_1_operator"]','gte');set('input[name="filter_1_value"]','1000');document.querySelector('form[action$="/preview"]').requestSubmit();return true})()`);
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('#upload-confirm-heading') !== null")), "filtered preview");
    snapshot = dbSnapshot(runId);
    assert.equal(snapshot.upload.selected_count, 4);
    assert.equal(snapshot.upload.filters_json[0].column, "Members");
    const filteredPreview = {
      counts: structuredClone(snapshot.upload.preview_counts_json),
      selected: snapshot.upload.selected_count,
      filter: structuredClone(snapshot.upload.filters_json),
    };
    assert.equal(snapshot.accounts, before.accounts);
    assert.equal(snapshot.people, before.people);
    const previewText = await admin.text();
    for (const phrase of ["Preview counts", "Merge: 1", "New: 2", "Suppressed: 1", "Invalid: 2", "Duplicate: 1", "Selected for this promotion: 4"]) {
      assert.ok(previewText.toLowerCase().includes(phrase.toLowerCase()), `Missing preview text: ${phrase}`);
    }
    await admin.screenshot("r401-filtered-preview.png");

    await admin.evaluate("(()=>{document.querySelector('form[action$=\"/queue\"] button').click();return true})()");
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Waiting for the worker')")), "queued promotion");
    const ready = dbSnapshot(runId);
    assert.equal(ready.queued_other_runs, 0);
    assert.equal(ready.handoffs, 0, "The isolated demo must not contain historical handoffs before the source worker runs.");
    const worker = spawnSync(pythonExe, ["-B", "worker.py", "--offline", "--once", "--db", db], {
      cwd: root, env, encoding: "utf8", maxBuffer: 2 * 1024 * 1024,
    });
    if (worker.status !== 0) throw new Error(`Offline source worker failed (${worker.status}). ${worker.stderr || worker.stdout}`);
    await admin.navigate(`${baseUrl}${runPath}`);
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Run #')")), "worker result page");
    snapshot = dbSnapshot(runId);
    assert.equal(snapshot.upload.imported_count, 2);
    assert.equal(snapshot.raw_statuses.imported, 2);
    assert.equal(snapshot.raw_statuses.filtered, 1);
    assert.equal(snapshot.raw_statuses.invalid, 2);
    assert.equal(snapshot.raw_statuses.suppressed, 1);
    assert.equal(snapshot.target_accounts.length, 2);
    assert.equal(snapshot.target_people, 2);
    assert.equal(snapshot.templates, 1);
    assert.ok(snapshot.attributes >= 4);
    assert.equal(snapshot.provenance, 2);
    const firstPromotion = {
      imported: snapshot.upload.imported_count,
      statuses: structuredClone(snapshot.raw_statuses),
      target_accounts: snapshot.target_accounts.map((x) => x.name),
      target_people: snapshot.target_people,
    };
    await admin.screenshot("r401-first-promotion-results.png");

    const reportText = await admin.evaluate(`fetch(${JSON.stringify(`${runPath}/errors.csv`)}).then(r=>r.text())`);
    assert.match(reportText, /row_number,status,reason/);
    assert.match(reportText, /suppressed/);
    assert.match(reportText, /invalid/);
    assert.match(reportText, /malformed/);

    await admin.evaluate(`(()=>{const f=document.querySelector('form[action$="/preview"]');for(const e of f.elements){if(e.name.startsWith('filter_'))e.value=''}f.requestSubmit();return true})()`);
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Selected for this promotion: 7')")), "unfiltered remaining-row preview");
    snapshot = dbSnapshot(runId);
    assert.equal(snapshot.upload.selected_count, 7);
    await admin.evaluate("(()=>{document.querySelector('form[action$=\"/queue\"] button').click();return true})()");
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Waiting for the worker')")), "second promotion queue");
    const secondWorker = spawnSync(pythonExe, ["-B", "worker.py", "--offline", "--once", "--db", db], {
      cwd: root, env, encoding: "utf8", maxBuffer: 2 * 1024 * 1024,
    });
    if (secondWorker.status !== 0) throw new Error(`Offline source worker retry failed (${secondWorker.status}). ${secondWorker.stderr || secondWorker.stdout}`);
    await admin.navigate(`${baseUrl}${runPath}`);
    snapshot = dbSnapshot(runId);
    assert.equal(snapshot.raw_statuses.imported, 3);
    assert.equal(snapshot.target_accounts.length, 3);
    assert.equal(snapshot.provenance, 3);
    await admin.screenshot("r401-later-filtered-row-results.png");

    await admin.navigate(`${baseUrl}/sources`);
    await fillAndSubmit(admin, { form: 'form[action="/sources/upload"]', file: 'input[name="source_file"]' }, {
      'select[name="source_slug"]': "r4-01-demo-import",
    }, fixture);
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('select[name=sheet_name]') !== null")), "replay worksheet selection");
    await fillAndSubmit(admin, { form: 'form[action="/sources/upload"]', file: 'input[name="source_file"]' }, {
      'input[name="source_slug"]': "r4-01-demo-import", 'input[name="source_name"]': "",
      'select[name="sheet_name"]': "Association roster",
    }, fixture);
    await admin.waitFor(async () => /^\/sources\/runs\/\d+$/.test(await admin.path()), "re-uploaded staged file");
    const replayPath = await admin.path();
    const replayText = await admin.text();
    assert.match(replayText, /same contents as run #/i);
    assert.match(replayText, /Roster layout/);
    const replayMapping = await admin.evaluate(`(()=>({
      name:document.querySelector('select[name="mapping_name"]')?.value,
      type:document.querySelector('select[name="default_organization_type"]')?.value,
      platform:document.querySelector('select[name="default_platform"]')?.value,
      region:document.querySelector('select[name="default_region"]')?.value,
      kept:document.querySelector('input[name="keep_columns"][value="Intake Reference"]')?.checked
    }))()`);
    assert.equal(replayMapping.name, "Organization Name");
    assert.equal(replayMapping.type, "Association");
    assert.equal(replayMapping.platform, "unknown");
    assert.equal(replayMapping.region, "US");
    assert.equal(replayMapping.kept, true);
    assert.equal(dbSnapshot().accounts, before.accounts + 2);
    assert.equal(dbSnapshot().target_people, 2);
    await admin.screenshot("r401-repeat-upload-warning.png");

    await admin.evaluate("(()=>{document.querySelector('form[action$=\"/mapping\"]').requestSubmit();return true})()");
    await admin.waitFor(async () => (await admin.evaluate("document.querySelector('input[name=\"allow_duplicate_file\"]') !== null")), "duplicate confirmation checkbox");
    await admin.evaluate("(()=>{document.querySelector('input[name=\"allow_duplicate_file\"]').checked=true;document.querySelector('form[action$=\"/queue\"] button').click();return true})()");
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Waiting for the worker')")), "queued duplicate replay");
    const replayWorker = spawnSync(pythonExe, ["-B", "worker.py", "--offline", "--once", "--db", db], {
      cwd: root, env, encoding: "utf8", maxBuffer: 2 * 1024 * 1024,
    });
    if (replayWorker.status !== 0) throw new Error(`Offline replay worker failed (${replayWorker.status}). ${replayWorker.stderr || replayWorker.stdout}`);
    const afterReplay = dbSnapshot();
    assert.equal(afterReplay.accounts, before.accounts + 2);
    assert.equal(afterReplay.target_people, 2);

    const bayview = afterReplay.target_accounts.find((item) => item.domain === "r401-bayview.example");
    assert.ok(bayview, "Bayview account missing after replay.");
    await admin.navigate(`${baseUrl}/accounts/${bayview.id}`);
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Bayview Makers Guild')")), "Bayview account page");
    const bayviewText = await admin.text();
    assert.match(bayviewText, /R4-01 Demo Import/);
    assert.match(bayviewText, /Uploaded source attributes/);
    await admin.screenshot("r401-account-provenance.png");

    await admin.navigate(`${baseUrl}/audit-log?action=source_upload_staged`);
    await admin.waitFor(async () => (await admin.evaluate("document.body.innerText.includes('Staged a file upload for review')")), "Audit log upload entry");
    const auditText = await admin.text();
    assert.match(auditText, /Avery Admin/);
    assert.match(auditText, /r4-01-demo-import/);
    await admin.screenshot("r401-audit-log.png");

    await admin.evaluate(`(()=>{const f=document.querySelector('form[action$="/logout"]');if(!f)throw new Error('Missing sign-out form');f.requestSubmit();return true})()`);
    await admin.waitFor(async () => (await admin.path()) === "/login", "Admin sign-out");
    manager = admin;
    await manager.navigate(`${baseUrl}/login`);
    await manager.waitFor(async () => (await manager.evaluate("document.querySelector('input[name=email]') !== null")), "Manager sign-in screen");
    await manager.evaluate(`(()=>{document.querySelector('input[name=email]').value='manager@example.test';document.querySelector('input[name=password]').value='nunify-demo';document.querySelector('form').requestSubmit();return true})()`);
    await manager.waitFor(async () => (await manager.path()) !== "/login", "Manager sign-in completion");
    await manager.navigate(`${baseUrl}/sources`);
    const managerStatus = await manager.evaluate("document.body.innerText");
    assert.match(managerStatus, /Forbidden|Access denied/i);
    await manager.screenshot("r401-manager-denied.png");

    const result = {
      environment: "local disposable SQLite + headless Microsoft Edge",
      deployed_or_hosted: false,
      source: "R4-01 Demo Import",
      run_id: runId,
      selected_sheet: "Association roster",
      staged_rows: 7,
      initial_preview: initialPreview,
      filtered_preview: filteredPreview,
      first_promotion: firstPromotion,
      preview: snapshot.upload.preview_counts_json,
      operational_accounts_before_confirmation: before.accounts,
      operational_people_before_confirmation: before.people,
      final_upload_counts: snapshot.upload,
      final_raw_statuses: snapshot.raw_statuses,
      synthetic_accounts_created: snapshot.target_accounts.map((x) => x.name),
      synthetic_people_created: snapshot.target_people,
      source_templates: snapshot.templates,
      account_provenance_rows: snapshot.provenance,
      manager_forbidden: true,
      replay_warning_and_template_reuse: true,
      replay_mapping_values: replayMapping,
      replay_confirmed_without_duplicates: true,
      account_provenance_and_attributes_checked: true,
      audit_log_checked: true,
      error_report_checked: true,
      screenshots: fs.readdirSync(evidenceDir).filter((name) => name.startsWith("r401-")),
    };
    const receipt = path.join(evidenceDir, "r401-browser-results.json");
    fs.writeFileSync(receipt, `${JSON.stringify(result, null, 2)}\n`, "utf8");
    console.log(JSON.stringify(result, null, 2));
    console.log(`SQLite demo database: ${db}`);
    console.log(`Evidence: ${receipt}`);
  } finally {
    admin?.close();
    manager?.close();
    if (edge && !edge.killed) edge.kill();
    if (app && !app.killed) app.kill();
  }
}

main().catch((error) => {
  console.error(error.stack || error.message || error);
  process.exitCode = 1;
});
