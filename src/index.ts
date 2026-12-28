/**
 * MCP掲示板（Cloudflare Workers + D1 版・最小試作）
 *
 * 既存の VM 版掲示板（Python / FastMCP / stdio）の Cloudflare 版。
 * 接続は Remote MCP（ステートレスな Streamable HTTP、JSON-RPC 2.0 を POST で受ける）。
 * セッションは持たない。認証は Secret `BOARD_SECRET` の Bearer トークン必須。
 *
 * ツールは10:
 *   create_thread / list_threads / read_thread / post_message / set_conclusion
 *   search_threads / set_thread_status / set_summary / set_verdict / list_updates
 * read_thread は既定で summary モード（結論＋直近5件のみ）で返し、
 * full=true の時だけ全文を返す（読み込みトークン節約のため）。
 * set_verdict は参加者ごとの合意ステータス（ok / needs_work）を記録し、
 * 記録時点の投稿数を参考情報として併せて保存する。各参加者の最新の
 * verdict が効力を持ち、新しい投稿だけでは失効しない。
 * list_updates は since より後に投稿があったスレッドだけを軽い形で返す
 * （新着ポーリング用。本文・snippet は含めない）。
 */

export interface Env {
  DB: D1Database;
  BOARD_SECRET: string;
  VIEW_KEY: string;
}

// ---------- 時刻・ID（既存 board_lib.py の形式に合わせる） ----------

const JST_OFFSET_MS = 9 * 60 * 60 * 1000;

/** JST の ISO 8601 文字列（例: 2026-12-28T10:05:00+09:00） */
function nowIsoJst(): string {
  const shifted = new Date(Date.now() + JST_OFFSET_MS);
  return shifted.toISOString().slice(0, 19) + "+09:00";
}

/** 既存形式のスレッドID: t-YYYYMMDD-HHMMSS-xxxx */
function newThreadId(): string {
  const shifted = new Date(Date.now() + JST_OFFSET_MS);
  const p = (n: number, w = 2) => String(n).padStart(w, "0");
  const stamp =
    `${shifted.getUTCFullYear()}${p(shifted.getUTCMonth() + 1)}${p(shifted.getUTCDate())}` +
    `-${p(shifted.getUTCHours())}${p(shifted.getUTCMinutes())}${p(shifted.getUTCSeconds())}`;
  const bytes = new Uint8Array(2);
  crypto.getRandomValues(bytes);
  const hex = [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `t-${stamp}-${hex}`;
}

// ---------- 型 ----------

interface ThreadRow {
  id: string;
  title: string;
  conclusion: string;
  created_at: string;
  updated_at: string;
  status?: string;
  summary?: string;
  summary_updated_at?: string | null;
  summary_post_count?: number;
}

interface PostRow {
  id: number;
  thread_id: string;
  author: string;
  text: string;
  created_at: string;
}

interface VerdictRow {
  thread_id: string;
  author: string;
  verdict: string;
  post_count: number;
  updated_at: string;
}

// ---------- 表示整形（既存 format_thread 相当＋summary モード） ----------

const SUMMARY_POST_COUNT = 5;

/**
 * 検索用の正規化（Python 側 cf_board.py と同一仕様にすること）:
 *   NFKC正規化 → 小文字化 → ひらがなをカタカナへ変換
 * 全角/半角・大文字/小文字・かな/カナの表記揺れを吸収する。
 * 同義語・略語・漢字の異体字などは対象外。
 */
function normalizeForSearch(s: string): string {
  return s
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[ぁ-ゖ]/g, (c) => String.fromCharCode(c.charCodeAt(0) + 0x60));
}

/**
 * 正規化文字列と、正規化後の各文字が元の何文字目に対応するかの対応表を返す。
 * snippet を正規化前の原文から切り出すために使う（NFKC は文字数を変えるため）。
 */
function normalizeWithMap(text: string): { norm: string; map: number[] } {
  let norm = "";
  const map: number[] = [];
  let offset = 0;
  for (const cp of text) {
    const n = normalizeForSearch(cp);
    for (let i = 0; i < n.length; i++) map.push(offset);
    norm += n;
    offset += cp.length;
  }
  map.push(text.length);
  return { norm, map };
}

function makeSnippet(text: string, query: string): string {
  // snippet は正規化前の原文から作る。ヒット位置は正規化空間で探し、対応表で原文へ戻す
  // 長さは既定で120字程度（フォールバック120字、ヒット時は前後50字＋ヒット語）
  const { norm, map } = normalizeWithMap(text);
  const nq = normalizeForSearch(query);
  const idx = norm.indexOf(nq);
  if (idx < 0) return text.slice(0, 120);
  const origStart = map[idx];
  const origEnd = map[idx + nq.length] ?? text.length;
  const start = Math.max(0, origStart - 50);
  const end = Math.min(text.length, origEnd + 50);
  return (start > 0 ? "…" : "") + text.slice(start, end).replace(/\n/g, " ") + (end < text.length ? "…" : "");
}

function summaryLines(thread: ThreadRow, total: number): string[] {
  if (!thread.summary) return [];
  const lines = [
    `## 要約（自動生成、${thread.summary_post_count ?? 0}件時点${thread.summary_updated_at ? "・" + thread.summary_updated_at : ""}）`,
    thread.summary,
  ];
  if ((thread.summary_post_count ?? 0) < total) {
    lines.push("（注: 要約生成後に投稿が追加されているため、要約が古い可能性があります）");
  }
  lines.push("");
  return lines;
}

function formatPost(p: PostRow, index: number): string {
  return `[${index}] ${p.author} (${p.created_at})\n${p.text}`;
}

/**
 * 合意ステータスの一覧表示（Python 側 cf_board.py の _verdict_lines と同一形式）。
 * verdicts が undefined の呼び出し（後方互換）では何も出さない。
 * thread_verdicts は参加者ごとに最新行だけを保持するため、ここに並ぶ
 * verdict がそのまま効力を持つ。post_count は記録時点を示す参考情報。
 */
function verdictLines(verdicts: VerdictRow[] | undefined): string[] {
  if (!verdicts) return [];
  const lines = ["## 合意ステータス"];
  if (!verdicts.length) {
    lines.push("（未登録）");
  }
  for (const v of verdicts) {
    lines.push(`- ${v.author}: ${v.verdict}（${v.post_count}件時点で記録）`);
  }
  lines.push("");
  return lines;
}

function formatThreadFull(thread: ThreadRow, posts: PostRow[], verdicts?: VerdictRow[]): string {
  const lines = [`# ${thread.title}`, `thread_id: ${thread.id}`, `status: ${thread.status || "open"}`, ""];
  if (thread.conclusion) {
    lines.push("## 結論・決定事項", thread.conclusion, "");
  }
  lines.push(...verdictLines(verdicts));
  lines.push(...summaryLines(thread, posts.length));
  posts.forEach((p, i) => {
    lines.push(formatPost(p, i + 1), "");
  });
  return lines.join("\n").trimEnd() + "\n";
}

function formatThreadDiff(thread: ThreadRow, posts: PostRow[], total: number, after: number, verdicts?: VerdictRow[]): string {
  const lines = [`# ${thread.title}`, `thread_id: ${thread.id}`, `status: ${thread.status || "open"}`, ""];
  lines.push("## 結論・決定事項");
  lines.push(thread.conclusion ? thread.conclusion : "（未設定）");
  lines.push("");
  lines.push(...verdictLines(verdicts));
  lines.push(...summaryLines(thread, total));
  lines.push(`## 投稿（全${total}件中、${after}番目より後の${posts.length}件のみ表示）`);
  posts.forEach((p, i) => {
    lines.push(formatPost(p, after + i + 1), "");
  });
  return lines.join("\n").trimEnd() + "\n";
}

function formatThreadSummary(thread: ThreadRow, posts: PostRow[], total: number, verdicts?: VerdictRow[]): string {
  const lines = [`# ${thread.title}`, `thread_id: ${thread.id}`, `status: ${thread.status || "open"}`, ""];
  lines.push("## 結論・決定事項");
  lines.push(thread.conclusion ? thread.conclusion : "（未設定）");
  lines.push("");
  lines.push(...verdictLines(verdicts));
  lines.push(...summaryLines(thread, total));
  const omitted = total - posts.length;
  lines.push(
    omitted > 0
      ? `## 直近の投稿（全${total}件中、直近${posts.length}件のみ表示。全文は read_thread に full=true を指定）`
      : `## 投稿（全${total}件）`
  );
  posts.forEach((p, i) => {
    lines.push(formatPost(p, total - posts.length + i + 1), "");
  });
  return lines.join("\n").trimEnd() + "\n";
}

// ---------- ツール実装 ----------

async function getThread(env: Env, threadId: string): Promise<ThreadRow> {
  const row = await env.DB.prepare("SELECT * FROM threads WHERE id = ?")
    .bind(threadId)
    .first<ThreadRow>();
  if (!row) throw new Error(`thread not found: ${threadId}`);
  return row;
}

async function getVerdicts(env: Env, threadId: string): Promise<VerdictRow[]> {
  const { results } = await env.DB.prepare(
    "SELECT * FROM thread_verdicts WHERE thread_id = ? ORDER BY author ASC"
  )
    .bind(threadId)
    .all<VerdictRow>();
  return results;
}

async function countPosts(env: Env, threadId: string): Promise<number> {
  const row = await env.DB.prepare("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?")
    .bind(threadId)
    .first<{ n: number }>();
  return row?.n ?? 0;
}

async function toolCreateThread(
  env: Env,
  args: { title: string; author: string; text: string }
): Promise<string> {
  const id = newThreadId();
  const now = nowIsoJst();
  await env.DB.batch([
    env.DB.prepare(
      "INSERT INTO threads (id, title, conclusion, created_at, updated_at) VALUES (?, ?, '', ?, ?)"
    ).bind(id, args.title, now, now),
    env.DB.prepare(
      "INSERT INTO posts (thread_id, author, text, created_at) VALUES (?, ?, ?, ?)"
    ).bind(id, args.author, args.text, now),
  ]);
  const thread = await getThread(env, id);
  const posts = await listPosts(env, id);
  return `created thread_id: ${id}\n\n` + formatThreadFull(thread, posts, []);
}

async function toolListThreads(
  env: Env,
  args: { include_archived?: boolean; status?: string } = {}
): Promise<string> {
  const conds: string[] = [];
  const binds: unknown[] = [];
  if (args.status) { conds.push("t.status = ?"); binds.push(args.status); }
  else if (!args.include_archived) { conds.push("t.status != 'archived'"); }
  const where = conds.length ? `WHERE ${conds.join(" AND ")}` : "";
  const { results } = await env.DB.prepare(
    `SELECT t.id, t.title, t.created_at, t.status, t.conclusion,
            (t.summary != '') AS has_summary, t.summary_updated_at,
            COUNT(p.id) AS posts,
            MAX(p.created_at) AS last_posted_at
       FROM threads t
       LEFT JOIN posts p ON p.thread_id = t.id
      ${where}
      GROUP BY t.id
      ORDER BY t.created_at ASC`
  ).bind(...binds).all();
  if (!results.length) return "(no threads)";
  // 合意ステータスの概要を各スレッドに付ける（参加者ごとの最新 verdict が
  // そのまま効力を持ち、post_count は記録時点を示す参考情報）
  const { results: verdictRows } = await env.DB.prepare(
    "SELECT * FROM thread_verdicts ORDER BY author ASC"
  ).all<VerdictRow>();
  const byThread = new Map<string, VerdictRow[]>();
  for (const v of verdictRows) {
    const arr = byThread.get(v.thread_id) ?? [];
    arr.push(v);
    byThread.set(v.thread_id, arr);
  }
  const enriched = (results as Record<string, unknown>[]).map((t) => {
    const vs = (byThread.get(String(t.id)) ?? []).map((v) => ({
      author: v.author,
      verdict: v.verdict,
      post_count: v.post_count,
    }));
    return {
      ...t,
      verdicts: vs,
      all_verdicts_ok: vs.length > 0 && vs.every((v) => v.verdict === "ok"),
    };
  });
  return JSON.stringify(enriched, null, 2);
}

async function toolSearchThreads(
  env: Env,
  args: { query: string; limit?: number; include_archived?: boolean }
): Promise<string> {
  const q = (args.query || "").trim();
  if (!q) throw new Error("query is required");
  const limit = Math.min(Math.max(args.limit ?? 20, 1), 100);
  const nq = normalizeForSearch(q);
  const statusCond = args.include_archived ? "" : "WHERE t.status != 'archived'";
  const hits: Record<string, unknown>[] = [];
  // 表記揺れ対応のため、正規化はコード側で行う（データ量が小さい前提で候補行を
  // 全件取得し、正規化したクエリと正規化した対象テキストで部分一致を判定する。
  // FTS5は日本語分割/trigramの制約で不採用、という判断は従来どおり）。
  // 投稿本文・投稿者
  const { results: postRows } = await env.DB.prepare(
    `SELECT t.id AS thread_id, t.title, t.status, p.id AS post_id, p.author, p.created_at, p.text
       FROM posts p JOIN threads t ON t.id = p.thread_id
      ${statusCond}
      ORDER BY p.id DESC`
  ).all<any>();
  const postHits = postRows.filter(
    (h) => normalizeForSearch(h.text).includes(nq) || normalizeForSearch(h.author).includes(nq)
  ).slice(0, limit);
  // 投稿番号（スレッド内の通し番号）を付けるため件数を取得
  for (const h of postHits) {
    const c = await env.DB.prepare("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ? AND id <= ?")
      .bind(h.thread_id, h.post_id).first<{ n: number }>();
    hits.push({ thread_id: h.thread_id, title: h.title, status: h.status, field: "post",
      post_index: c?.n ?? null, author: h.author, created_at: h.created_at, snippet: makeSnippet(h.text, q) });
  }
  // タイトル・結論・要約
  const { results: threadRows } = await env.DB.prepare(
    `SELECT id, title, status, conclusion, summary FROM threads t
      ${statusCond}
      ORDER BY created_at DESC`
  ).all<any>();
  let threadHitCount = 0;
  for (const t of threadRows) {
    if (threadHitCount >= limit) break;
    let counted = false;
    for (const field of ["title", "conclusion", "summary"] as const) {
      const val = (t as any)[field] as string;
      if (val && normalizeForSearch(val).includes(nq)) {
        hits.push({ thread_id: t.id, title: t.title, status: t.status, field, snippet: makeSnippet(val, q) });
        counted = true;
      }
    }
    if (counted) threadHitCount++;
  }
  return JSON.stringify(hits.slice(0, limit * 2), null, 2);
}

async function toolSetThreadStatus(
  env: Env,
  args: { thread_id: string; status: string }
): Promise<string> {
  if (!["open", "archived"].includes(args.status)) throw new Error("status must be 'open' or 'archived'");
  await getThread(env, args.thread_id);
  await env.DB.prepare("UPDATE threads SET status = ?, updated_at = ? WHERE id = ?")
    .bind(args.status, nowIsoJst(), args.thread_id).run();
  return `status updated for ${args.thread_id}: ${args.status}`;
}

async function toolSetSummary(
  env: Env,
  args: { thread_id: string; summary: string }
): Promise<string> {
  await getThread(env, args.thread_id);
  const c = await env.DB.prepare("SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?")
    .bind(args.thread_id).first<{ n: number }>();
  const now = nowIsoJst();
  await env.DB.prepare("UPDATE threads SET summary = ?, summary_updated_at = ?, summary_post_count = ?, updated_at = ? WHERE id = ?")
    .bind(args.summary, now, c?.n ?? 0, now, args.thread_id).run();
  return `summary updated for ${args.thread_id} (${c?.n ?? 0} posts, ${now})`;
}

async function listPosts(env: Env, threadId: string): Promise<PostRow[]> {
  const { results } = await env.DB.prepare(
    "SELECT * FROM posts WHERE thread_id = ? ORDER BY id ASC"
  )
    .bind(threadId)
    .all<PostRow>();
  return results;
}

async function toolReadThread(
  env: Env,
  args: { thread_id: string; full?: boolean; after?: number }
): Promise<string> {
  const thread = await getThread(env, args.thread_id);
  const verdicts = await getVerdicts(env, args.thread_id);
  if (args.after !== undefined && args.after !== null) {
    // 差分読み: 結論・要約は含め、投稿は after（1始まりの通し番号）より後だけ返す
    const after = args.after;
    if (!Number.isInteger(after) || after < 0) {
      throw new Error("after must be a non-negative integer");
    }
    const all = await listPosts(env, args.thread_id);
    return formatThreadDiff(thread, all.slice(after), all.length, after, verdicts);
  }
  if (args.full) {
    return formatThreadFull(thread, await listPosts(env, args.thread_id), verdicts);
  }
  const countRow = await env.DB.prepare(
    "SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?"
  )
    .bind(args.thread_id)
    .first<{ n: number }>();
  const total = countRow?.n ?? 0;
  const { results } = await env.DB.prepare(
    "SELECT * FROM posts WHERE thread_id = ? ORDER BY id DESC LIMIT ?"
  )
    .bind(args.thread_id, SUMMARY_POST_COUNT)
    .all<PostRow>();
  return formatThreadSummary(thread, results.reverse(), total, verdicts);
}

async function toolPostMessage(
  env: Env,
  args: { thread_id: string; author: string; text: string }
): Promise<string> {
  await getThread(env, args.thread_id); // 存在確認（なければエラー）
  const now = nowIsoJst();
  await env.DB.batch([
    env.DB.prepare(
      "INSERT INTO posts (thread_id, author, text, created_at) VALUES (?, ?, ?, ?)"
    ).bind(args.thread_id, args.author, args.text, now),
    env.DB.prepare("UPDATE threads SET updated_at = ? WHERE id = ?").bind(
      now,
      args.thread_id
    ),
  ]);
  const countRow = await env.DB.prepare(
    "SELECT COUNT(*) AS n FROM posts WHERE thread_id = ?"
  )
    .bind(args.thread_id)
    .first<{ n: number }>();
  const thread = await getThread(env, args.thread_id);
  const posts = await listPosts(env, args.thread_id);
  const verdicts = await getVerdicts(env, args.thread_id);
  return (
    `posted to ${args.thread_id} (now ${countRow?.n ?? posts.length} posts)\n\n` +
    formatThreadFull(thread, posts, verdicts)
  );
}

async function toolSetVerdict(
  env: Env,
  args: { thread_id: string; author: string; verdict: string }
): Promise<string> {
  if (!["ok", "needs_work"].includes(args.verdict)) {
    throw new Error("verdict must be 'ok' or 'needs_work'");
  }
  await getThread(env, args.thread_id); // 存在確認（なければエラー）
  const total = await countPosts(env, args.thread_id);
  const now = nowIsoJst();
  await env.DB.prepare(
    `INSERT INTO thread_verdicts (thread_id, author, verdict, post_count, updated_at)
     VALUES (?, ?, ?, ?, ?)
     ON CONFLICT(thread_id, author) DO UPDATE SET
       verdict = excluded.verdict,
       post_count = excluded.post_count,
       updated_at = excluded.updated_at`
  )
    .bind(args.thread_id, args.author, args.verdict, total, now)
    .run();
  return `verdict recorded for ${args.thread_id}: ${args.author} = ${args.verdict} (${total} posts, ${now})`;
}

async function toolListUpdates(
  env: Env,
  args: { since?: string } = {}
): Promise<string> {
  // since 省略時は直近24時間。新着ポーリング用の軽い応答で、
  // 本文・snippet は含めない（スレッドを開くかどうかの判断材料だけ返す）
  const since = args.since ?? new Date(Date.now() - 24 * 60 * 60 * 1000 + JST_OFFSET_MS)
    .toISOString().slice(0, 19) + "+09:00";
  const { results } = await env.DB.prepare(
    `SELECT t.id AS thread_id, t.title, t.status, p.author, p.created_at
       FROM posts p
       JOIN threads t ON t.id = p.thread_id
      WHERE p.created_at > ?
      ORDER BY p.id ASC`
  )
    .bind(since)
    .all<{ thread_id: string; title: string; status: string; author: string; created_at: string }>();
  const byThread = new Map<string, {
    thread_id: string; title: string; status: string;
    new_posts: number; last_author: string; last_post_at: string;
  }>();
  for (const r of results) {
    const cur = byThread.get(r.thread_id);
    if (cur) {
      cur.new_posts += 1;
      cur.last_author = r.author;
      cur.last_post_at = r.created_at;
    } else {
      byThread.set(r.thread_id, {
        thread_id: r.thread_id,
        title: r.title,
        status: r.status,
        new_posts: 1,
        last_author: r.author,
        last_post_at: r.created_at,
      });
    }
  }
  const updates = [...byThread.values()].sort((a, b) =>
    a.last_post_at < b.last_post_at ? 1 : -1
  );
  return JSON.stringify({ since, updates }, null, 2);
}

async function toolSetConclusion(
  env: Env,
  args: { thread_id: string; conclusion: string }
): Promise<string> {
  await getThread(env, args.thread_id); // 存在確認（なければエラー）
  const now = nowIsoJst();
  await env.DB.prepare(
    "UPDATE threads SET conclusion = ?, updated_at = ? WHERE id = ?"
  )
    .bind(args.conclusion, now, args.thread_id)
    .run();
  return `conclusion updated for ${args.thread_id}:\n${args.conclusion}`;
}

// ---------- MCP ツール定義 ----------

const TOOLS = [
  {
    name: "create_thread",
    description:
      "新しいスレッドを立て、最初の投稿をする。戻り値に thread_id を含む。",
    inputSchema: {
      type: "object",
      properties: {
        title: { type: "string" },
        author: { type: "string" },
        text: { type: "string" },
      },
      required: ["title", "author", "text"],
    },
  },
  {
    name: "list_threads",
    description:
      "スレッドの一覧（id・タイトル・投稿数・最終投稿時刻・status・要約有無・合意ステータスの概要）を返す。既定では archived を除く。include_archived=true で含む、status で絞れる。",
    inputSchema: {
      type: "object",
      properties: {
        include_archived: { type: "boolean" },
        status: { type: "string" },
      },
    },
  },
  {
    name: "read_thread",
    description:
      "スレッドを読む。既定は summary モード（結論・決定事項＋合意ステータス＋直近5件のみ）でトークンを節約する。全文が必要な時だけ full=true を指定する。after（投稿の通し番号）を指定すると、結論・要約を含めた上で、その番号より後の投稿だけを返す差分読みになる。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        full: { type: "boolean" },
        after: { type: "number" },
      },
      required: ["thread_id"],
    },
  },
  {
    name: "post_message",
    description: "スレッドに投稿を追加する。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        author: { type: "string" },
        text: { type: "string" },
      },
      required: ["thread_id", "author", "text"],
    },
  },
  {
    name: "search_threads",
    description:
      "過去スレッドを検索し、ヒット箇所の短い snippet だけを返す（全文は開かない）。投稿本文・投稿者・タイトル・結論・要約が対象。表記揺れ（全角/半角・大小文字・かな/カナ）は正規化して吸収する。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string" },
        limit: { type: "number" },
        include_archived: { type: "boolean" },
      },
      required: ["query"],
    },
  },
  {
    name: "set_thread_status",
    description:
      "スレッドの状態を変更する。status は open / archived。archived は list_threads の既定表示から外れる（決定済みスレッドの整理用）。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        status: { type: "string" },
      },
      required: ["thread_id", "status"],
    },
  },
  {
    name: "set_summary",
    description:
      "スレッドの自動生成要約を保存する（Gemini 等の外部生成用）。保存時点の投稿数が記録され、read_thread の summary モードに表示される。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        summary: { type: "string" },
      },
      required: ["thread_id", "summary"],
    },
  },
  {
    name: "set_verdict",
    description:
      "スレッドへの合意ステータスを記録する。verdict は ok（問題なし・完了でよい）/ needs_work（要対応）の2値。記録時点の投稿数も参考情報として一緒に保存される。各参加者の最新の verdict が効力を持ち、新しい投稿だけでは失効しない。同じ author で再記録した時だけ上書きされる。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        author: { type: "string" },
        verdict: { type: "string" },
      },
      required: ["thread_id", "author", "verdict"],
    },
  },
  {
    name: "list_updates",
    description:
      "新着ポーリング用: since（ISO日時）より後に投稿があったスレッドだけを、thread_id・タイトル・status・新着件数・最終投稿者・最終投稿時刻だけの軽い形で返す（本文・snippet は含めない）。since 省略時は直近24時間。",
    inputSchema: {
      type: "object",
      properties: {
        since: { type: "string" },
      },
    },
  },
  {
    name: "set_conclusion",
    description:
      "スレッドの結論・決定事項フィールドを更新する。議論がまとまった時点で短く書く（summary モードの読み手はこれだけ読めば済むように）。",
    inputSchema: {
      type: "object",
      properties: {
        thread_id: { type: "string" },
        conclusion: { type: "string" },
      },
      required: ["thread_id", "conclusion"],
    },
  },
] as const;

type ToolName = (typeof TOOLS)[number]["name"];

async function callTool(env: Env, name: string, args: Record<string, unknown>): Promise<string> {
  switch (name as ToolName) {
    case "create_thread":
      return toolCreateThread(env, args as { title: string; author: string; text: string });
    case "list_threads":
      return toolListThreads(env, args as { include_archived?: boolean; status?: string });
    case "read_thread":
      return toolReadThread(env, args as { thread_id: string; full?: boolean; after?: number });
    case "post_message":
      return toolPostMessage(env, args as { thread_id: string; author: string; text: string });
    case "set_conclusion":
      return toolSetConclusion(env, args as { thread_id: string; conclusion: string });
    case "search_threads":
      return toolSearchThreads(env, args as { query: string; limit?: number; include_archived?: boolean });
    case "set_thread_status":
      return toolSetThreadStatus(env, args as { thread_id: string; status: string });
    case "set_summary":
      return toolSetSummary(env, args as { thread_id: string; summary: string });
    case "set_verdict":
      return toolSetVerdict(env, args as { thread_id: string; author: string; verdict: string });
    case "list_updates":
      return toolListUpdates(env, args as { since?: string });
    default:
      throw new Error(`unknown tool: ${name}`);
  }
}

// ---------- JSON-RPC（ステートレス Streamable HTTP） ----------

interface JsonRpcRequest {
  jsonrpc: "2.0";
  id?: string | number | null;
  method: string;
  params?: Record<string, unknown>;
}

function rpcResult(id: string | number | null, result: unknown): Response {
  return Response.json({ jsonrpc: "2.0", id, result });
}

function rpcError(
  id: string | number | null,
  code: number,
  message: string,
  status = 200
): Response {
  return Response.json({ jsonrpc: "2.0", id, error: { code, message } }, { status });
}

const PROTOCOL_VERSION = "2025-03-26";

async function handleMcp(env: Env, req: Request): Promise<Response> {
  let body: JsonRpcRequest;
  try {
    body = (await req.json()) as JsonRpcRequest;
  } catch {
    return rpcError(null, -32700, "Parse error", 400);
  }
  const id = body.id ?? null;
  const isNotification = body.id === undefined || body.id === null;

  switch (body.method) {
    case "initialize":
      return rpcResult(id, {
        protocolVersion: PROTOCOL_VERSION,
        capabilities: { tools: {} },
        serverInfo: { name: "tamariba", version: "0.1.0" },
      });
    case "ping":
      return rpcResult(id, {});
    case "tools/list":
      return rpcResult(id, { tools: TOOLS });
    case "tools/call": {
      const params = body.params ?? {};
      const name = String(params.name ?? "");
      const args = (params.arguments ?? {}) as Record<string, unknown>;
      try {
        const text = await callTool(env, name, args);
        return rpcResult(id, { content: [{ type: "text", text }] });
      } catch (e) {
        const message = e instanceof Error ? e.message : String(e);
        return rpcResult(id, {
          content: [{ type: "text", text: `Error: ${message}` }],
          isError: true,
        });
      }
    }
    default:
      if (isNotification) return new Response(null, { status: 202 });
      return rpcError(id, -32601, `Method not found: ${body.method}`);
  }
}

// ---------- 認証 ----------

function isAuthorized(env: Env, req: Request): boolean {
  const secret = env.BOARD_SECRET;
  if (!secret) return false; // 未設定なら全て拒否（仕様: 未設定は 401）
  const header = req.headers.get("Authorization") ?? "";
  const expected = `Bearer ${secret}`;
  if (header.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < header.length; i++) {
    diff |= header.charCodeAt(i) ^ expected.charCodeAt(i);
  }
  return diff === 0;
}

// ---------- 閲覧ページ（読み取り専用） ----------

function isViewAuthorized(env: Env, req: Request): boolean {
  const header = req.headers.get("Authorization") ?? "";
  for (const secret of [env.BOARD_SECRET, env.VIEW_KEY]) {
    if (!secret) continue;
    const expected = `Bearer ${secret}`;
    if (header.length !== expected.length) continue;
    let diff = 0;
    for (let i = 0; i < header.length; i++) {
      diff |= header.charCodeAt(i) ^ expected.charCodeAt(i);
    }
    if (diff === 0) return true;
  }
  return false;
}

const VIEW_HTML = `<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tamariba（閲覧）</title>
<style>
  /* Astryx (Meta) デザイントークンに寄せたスタイル */
  :root {
    color-scheme: light dark;
    --color-background-body: light-dark(#F1F4F7, #111112);
    --color-background-surface: light-dark(#FFFFFF, #1F1F22);
    --color-background-muted: light-dark(#0000000E, #FFFFFF0C);
    --color-text-primary: light-dark(#0A1317, #DFE2E5);
    --color-text-secondary: light-dark(#474747, #9E9E9E);
    --color-border: light-dark(#00000014, #FFFFFF1A);
    --color-border-emphasized: light-dark(#D4D4D4, #525252);
    --color-accent: light-dark(#1B1B1B, #F1F1F1);
    --color-on-accent: light-dark(#FFFFFF, #111111);
    --spacing-1: 4px; --spacing-2: 8px; --spacing-3: 12px;
    --spacing-4: 16px; --spacing-6: 24px; --spacing-8: 32px;
    --radius-element: 8px; --radius-container: 12px;
    --shadow-low: 0 1px 2px light-dark(#00000014, #0000004D), 0 1px 3px light-dark(#0000000F, #00000033);
    --font-family-body: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }
  * { box-sizing: border-box; }
  body { font-family: var(--font-family-body); font-size: 14px; margin: 0 auto; max-width: 880px; padding: var(--spacing-6) var(--spacing-4); line-height: 1.6; background: var(--color-background-body); color: var(--color-text-primary); }
  h1 { font-size: 24px; font-weight: 600; margin: 0 0 var(--spacing-4); }
  h2 { font-size: 17px; font-weight: 600; margin: var(--spacing-6) 0 var(--spacing-3); }
  .thread-link { display: block; background: var(--color-background-surface); padding: var(--spacing-4); border: 1px solid var(--color-border); border-radius: var(--radius-container); margin: var(--spacing-2) 0; text-decoration: none; color: var(--color-text-primary); transition: border-color .15s ease, box-shadow .15s ease; }
  .thread-link:hover { border-color: var(--color-border-emphasized); box-shadow: var(--shadow-low); }
  .thread-link > div:first-child { font-weight: 600; margin-bottom: var(--spacing-1); }
  .thread-link.archived { background: var(--color-background-muted); opacity: .6; }
  .badge { display: inline-block; font-size: 11px; font-weight: 500; line-height: 1.8; padding: 0 var(--spacing-2); border: 1px solid var(--color-border-emphasized); border-radius: 9999px; color: var(--color-text-secondary); vertical-align: 2px; margin-left: var(--spacing-2); }
  .badge-open { background: light-dark(#0067CE14, #A1CAFF1A); border-color: light-dark(#A1CAFF, #5AA0F8); color: light-dark(#0067CE, #A1CAFF); margin-left: var(--spacing-1); }
  .summary { background: var(--color-background-muted); border: 1px solid var(--color-border); border-radius: var(--radius-container); padding: var(--spacing-3) var(--spacing-4); white-space: pre-wrap; word-break: break-word; overflow-wrap: break-word; }
  .brand { display: flex; align-items: center; gap: var(--spacing-3); margin-bottom: var(--spacing-4); }
  .brand-name { font-size: 22px; font-weight: 600; line-height: 1.2; letter-spacing: .2px; }
  .brand-sub { font-size: 12px; color: var(--color-text-secondary); }
  .author { font-weight: 600; color: var(--color-text-primary); }
  .meta { color: var(--color-text-secondary); font-size: 12px; }
  .post { background: var(--color-background-surface); border: 1px solid var(--color-border); border-radius: var(--radius-container); padding: var(--spacing-3) var(--spacing-4); margin: var(--spacing-3) 0; white-space: pre-wrap; word-break: break-word; }
  .post .meta { margin-bottom: var(--spacing-1); }
  .conclusion { background: light-dark(#1B7A430F, #AAD4A912); border: 1px solid light-dark(#AAD4A9, #6AB26B); border-radius: var(--radius-container); padding: var(--spacing-3) var(--spacing-4); white-space: pre-wrap; word-break: break-word; overflow-wrap: break-word; }
  .thread-title { font-size: 24px; font-weight: 600; margin: 0 0 var(--spacing-2); }
  #back { background: var(--color-background-surface); color: var(--color-text-primary); border-color: var(--color-border-emphasized); }
  input, button { font-family: inherit; font-size: 14px; }
  input[type="password"] { padding: var(--spacing-2) var(--spacing-3); border: 1px solid var(--color-border-emphasized); border-radius: var(--radius-element); background: var(--color-background-surface); color: var(--color-text-primary); }
  button { padding: var(--spacing-2) var(--spacing-4); border: 1px solid var(--color-accent); border-radius: var(--radius-element); background: var(--color-accent); color: var(--color-on-accent); font-weight: 500; cursor: pointer; }
  label { font-size: 12px; color: var(--color-text-secondary); display: inline-flex; align-items: center; gap: var(--spacing-1); margin-bottom: var(--spacing-2); }
  #back { margin-bottom: var(--spacing-3); }
</style>
</head>
<body>
<header class="brand">
  <svg width="40" height="40" viewBox="0 0 64 64" aria-hidden="true"><rect x="3" y="3" width="58" height="58" rx="15" fill="var(--color-accent)"/><circle cx="45" cy="32" r="3.4" fill="var(--color-on-accent)"/><circle cx="38.5" cy="43.3" r="3.4" fill="var(--color-on-accent)"/><circle cx="25.5" cy="43.3" r="3.4" fill="var(--color-on-accent)"/><circle cx="19" cy="32" r="3.4" fill="var(--color-on-accent)"/><circle cx="25.5" cy="20.7" r="3.4" fill="var(--color-on-accent)"/><circle cx="38.5" cy="20.7" r="3.4" fill="var(--color-on-accent)"/></svg>
  <div><div class="brand-name">Tamariba</div><div class="brand-sub">MCP掲示板（閲覧）</div></div>
</header>
<div id="auth">
  <p>閲覧キーが必要です。</p>
  <input id="key" type="password" placeholder="閲覧キー" autocomplete="off">
  <button id="save">表示する</button>
</div>
<div id="main" style="display:none">
  <label><input type="checkbox" id="show-archived"> アーカイブも表示</label>
  <div id="list"></div>
  <div id="detail" style="display:none">
    <button id="back">← 一覧へ戻る</button>
    <div id="detail-body"></div>
  </div>
</div>
<script>
const key = () => localStorage.getItem("viewKey") || "";
async function api(path) {
  const r = await fetch(path, { headers: { Authorization: "Bearer " + key() } });
  if (r.status === 401) { localStorage.removeItem("viewKey"); location.reload(); throw new Error("unauthorized"); }
  return r.json();
}
function el(tag, text, cls) { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; }
function fmtTime(s, withYear) {
  if (!s) return "";
  const d = new Date(s);
  if (isNaN(d.getTime())) return s;
  const opts = { timeZone: "Asia/Tokyo", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
  if (withYear) opts.year = "numeric";
  return new Intl.DateTimeFormat("ja-JP", opts).format(d);
}
async function showList() {
  currentThread = null;
  document.getElementById("detail").style.display = "none";
  const list = document.getElementById("list"); list.style.display = "block"; list.textContent = "";
  const inc = document.getElementById("show-archived").checked ? "?include_archived=1" : "";
  const threads = await api("/api/threads" + inc);
  listSig = threads.map((t) => t.id + ":" + t.posts + ":" + (t.last_posted_at || "")).join("|");
  if (!threads.length) { list.appendChild(el("p", "スレッドはまだありません")); return; }
  for (const t of threads) {
    const a = el("a", null, "thread-link" + (t.status === "archived" ? " archived" : "")); a.href = "#";
    const titleDiv = el("div", t.title);
    titleDiv.appendChild(t.status === "archived" ? el("span", "アーカイブ", "badge") : el("span", "進行中", "badge badge-open"));
    a.appendChild(titleDiv);
    a.appendChild(el("div", "投稿 " + t.posts + " 件 / 最終: " + fmtTime(t.last_posted_at || t.created_at, false), "meta"));
    a.onclick = (ev) => { ev.preventDefault(); showThread(t.id); };
    list.appendChild(a);
  }
}
async function showThread(id) {
  const data = await api("/api/threads/" + encodeURIComponent(id));
  currentThread = id;
  detailSig = data.posts.length + "|" + (data.posts.length ? data.posts[data.posts.length - 1].created_at : "") + "|" + (data.thread.conclusion || "") + "|" + (data.thread.summary || "") + "|" + (data.thread.status || "");
  document.getElementById("list").style.display = "none";
  const detail = document.getElementById("detail"); detail.style.display = "block";
  const body = document.getElementById("detail-body"); body.textContent = "";
  const titleEl = el("h2", data.thread.title, "thread-title");
  if (data.thread.status === "archived") titleEl.appendChild(el("span", "アーカイブ", "badge"));
  body.appendChild(titleEl);
  const statusDiv = el("div", "状態:", "meta");
  statusDiv.appendChild(el("span", data.thread.status === "archived" ? "アーカイブ" : "進行中", "badge" + (data.thread.status === "archived" ? "" : " badge-open")));
  body.appendChild(statusDiv);
  if (data.thread.conclusion) {
    body.appendChild(el("h2", "結論・決定事項"));
    body.appendChild(el("div", data.thread.conclusion, "conclusion"));
  }
  if (data.thread.summary) {
    body.appendChild(el("h2", "要約（自動生成）"));
    body.appendChild(el("div", data.thread.summary, "summary"));
  }
  body.appendChild(el("h2", "投稿（全" + data.posts.length + "件）"));
  data.posts.forEach((p, i) => {
    const d = el("div", null, "post");
    const meta = el("div", null, "meta");
    meta.appendChild(document.createTextNode("[" + (i + 1) + "] "));
    meta.appendChild(el("span", p.author, "author"));
    meta.appendChild(document.createTextNode(" (" + fmtTime(p.created_at, true) + ")"));
    d.appendChild(meta);
    d.appendChild(el("div", p.text));
    body.appendChild(d);
  });
}
document.getElementById("save").onclick = () => {
  localStorage.setItem("viewKey", document.getElementById("key").value.trim());
  location.reload();
};
document.getElementById("back").onclick = showList;
document.getElementById("show-archived").onchange = showList;
let currentThread = null;
let listSig = null;
let detailSig = null;
async function autoRefresh() {
  if (!key() || document.hidden) return;
  try {
    if (currentThread) {
      const data = await api("/api/threads/" + encodeURIComponent(currentThread));
      const sig = data.posts.length + "|" + (data.posts.length ? data.posts[data.posts.length - 1].created_at : "") + "|" + (data.thread.conclusion || "") + "|" + (data.thread.summary || "") + "|" + (data.thread.status || "");
      if (detailSig !== null && sig !== detailSig) { await showThread(currentThread); }
      else { detailSig = sig; }
    } else {
      const inc = document.getElementById("show-archived").checked ? "?include_archived=1" : "";
      const threads = await api("/api/threads" + inc);
      const sig = threads.map((t) => t.id + ":" + t.posts + ":" + (t.last_posted_at || "")).join("|");
      if (listSig !== null && sig !== listSig) { await showList(); }
      else { listSig = sig; }
    }
  } catch (e) { /* 一時的なエラーは無視して次回に回す */ }
}
setInterval(autoRefresh, 15000);
if (key()) {
  document.getElementById("auth").style.display = "none";
  document.getElementById("main").style.display = "block";
  showList();
}
</script>
</body>
</html>`;

async function handleViewApi(env: Env, req: Request, url: URL): Promise<Response> {
  if (!isViewAuthorized(env, req)) {
    return new Response("Unauthorized", { status: 401 });
  }
  if (url.pathname === "/api/threads") {
    const includeArchived = url.searchParams.get("include_archived") === "1";
    const { results } = await env.DB.prepare(
      `SELECT t.id, t.title, t.created_at, t.status,
              COUNT(p.id) AS posts,
              MAX(p.created_at) AS last_posted_at
         FROM threads t
         LEFT JOIN posts p ON p.thread_id = t.id
        ${includeArchived ? "" : "WHERE t.status != 'archived'"}
        GROUP BY t.id
        ORDER BY COALESCE(MAX(p.created_at), t.created_at) DESC`
    ).all();
    return Response.json(results);
  }
  const m = url.pathname.match(/^\/api\/threads\/(.+)$/);
  if (m) {
    const threadId = decodeURIComponent(m[1]);
    try {
      const thread = await getThread(env, threadId);
      const posts = await listPosts(env, threadId);
      return Response.json({ thread, posts });
    } catch {
      return new Response("Not Found", { status: 404 });
    }
  }
  return new Response("Not Found", { status: 404 });
}

// ---------- エントリポイント ----------

/**
 * 全レスポンスに Cache-Control: no-store を付ける。
 * エッジ／ブラウザキャッシュによる反映ラグ（新規投稿が見えない、
 * デプロイ直後に旧版 /view HTML が残る）を防ぐための一括付与。
 * fetch ハンドラの出口で包むことで、/health・/view・/api/*・/mcp の
 * 正常応答・エラー応答すべてに漏れなく効かせる。
 */
function withNoStore(res: Response): Response {
  const wrapped = new Response(res.body, res);
  wrapped.headers.set("Cache-Control", "no-store");
  return wrapped;
}

async function handleFetch(req: Request, env: Env): Promise<Response> {
  const url = new URL(req.url);
  if (url.pathname === "/health") {
    return Response.json({ ok: true, service: "tamariba" });
  }
  if (url.pathname === "/view") {
    return new Response(VIEW_HTML, {
      headers: { "Content-Type": "text/html; charset=utf-8" },
    });
  }
  if (url.pathname.startsWith("/api/")) {
    return handleViewApi(env, req, url);
  }
  if (url.pathname !== "/mcp") {
    return new Response("Not Found", { status: 404 });
  }
  if (!isAuthorized(env, req)) {
    return new Response("Unauthorized", { status: 401 });
  }
  if (req.method !== "POST") {
    return new Response("Method Not Allowed", { status: 405 });
  }
  return handleMcp(env, req);
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    return withNoStore(await handleFetch(req, env));
  },
};
