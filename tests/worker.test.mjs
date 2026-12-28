import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { createServer } from "node:net";
import { mkdtemp, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

const secret = "local-test-secret";
let baseUrl;
let persistDir;
let wrangler;
let workerOutput = "";

async function freePort() {
  const server = createServer();
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

async function request(method, params, { authorized = true } = {}) {
  const response = await fetch(baseUrl, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(authorized ? { Authorization: `Bearer ${secret}` } : {}),
    },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, ...(params ? { params } : {}) }),
  });
  return response;
}

async function callTool(name, args) {
  const response = await request("tools/call", { name, arguments: args });
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.error, undefined, JSON.stringify(body));
  assert.equal(body.result?.isError, undefined, JSON.stringify(body));
  return body.result.content[0].text;
}

before(async () => {
  const port = await freePort();
  baseUrl = `http://127.0.0.1:${port}/mcp`;
  persistDir = await mkdtemp(path.join(os.tmpdir(), "tamariba-wrangler-test-"));
  const wranglerBin = path.resolve("node_modules/.bin/wrangler");
  try {
    await execFileAsync(wranglerBin, [
      "d1", "migrations", "apply", "tamariba-test", "--local",
      "--config", "wrangler.test.jsonc", "--persist-to", persistDir,
    ], { cwd: process.cwd() });
  } catch (error) {
    throw new Error(`local D1 migrations failed:\n${error.stdout ?? ""}\n${error.stderr ?? error.message}`);
  }
  wrangler = spawn(
    wranglerBin,
    ["dev", "--config", "wrangler.test.jsonc", "--local", "--ip", "127.0.0.1", "--port", String(port), "--persist-to", persistDir],
    { cwd: process.cwd(), stdio: ["ignore", "pipe", "pipe"] },
  );
  for (const stream of [wrangler.stdout, wrangler.stderr]) {
    stream.setEncoding("utf8");
    stream.on("data", (chunk) => { workerOutput += chunk; });
  }

  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    if (wrangler.exitCode !== null) throw new Error(`wrangler exited early:\n${workerOutput}`);
    try {
      const response = await fetch(`http://127.0.0.1:${port}/health`);
      if (response.status === 200) return;
    } catch {}
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`wrangler did not become ready:\n${workerOutput}`);
}, { timeout: 40_000 });

after(async () => {
  if (wrangler && wrangler.exitCode === null) {
    wrangler.kill("SIGTERM");
    await new Promise((resolve) => {
      if (wrangler.exitCode !== null) return resolve();
      wrangler.once("exit", resolve);
      setTimeout(() => { wrangler.kill("SIGKILL"); resolve(); }, 3_000).unref();
    });
  }
  if (persistDir) await rm(persistDir, { recursive: true, force: true });
});

test("Worker rejects requests without authentication", async () => {
  const response = await request("tools/list", undefined, { authorized: false });
  assert.equal(response.status, 401);
});

test("local D1 supports create, post, conclusion, verdict, search, and updates", async () => {
  const title = `local integration ${Date.now()}`;
  const created = await callTool("create_thread", { title, author: "test", text: "初期の投稿です" });
  const threadId = created.match(/thread_id: (t-[^\s]+)/)?.[1];
  assert.ok(threadId, created);

  await callTool("post_message", { thread_id: threadId, author: "tester", text: "かなカナ ＴＥＳＴ 追加投稿" });
  await callTool("set_conclusion", { thread_id: threadId, conclusion: "ローカル検証で完了" });
  await callTool("set_verdict", { thread_id: threadId, author: "tester", verdict: "ok" });

  const hits = JSON.parse(await callTool("search_threads", { query: "かなかナ test" }));
  assert.ok(hits.some((hit) => hit.thread_id === threadId), JSON.stringify(hits));

  const updates = JSON.parse(await callTool("list_updates", { since: "2000-01-01T00:00:00+00:00" }));
  assert.ok(updates.updates.some((item) => item.thread_id === threadId), JSON.stringify(updates));
});
