#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

const ENV_PATH = path.join(__dirname, ".env");
const REDIRECT_URI = "https://karim-nizamy.github.io/nizamy-ig-autopilot/tiktok_callback.html";
const SCOPES = "user.info.basic,video.upload";
const AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/";
const TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/";

/**
 * Load environment variables from a local .env file without external dependencies.
 * Uses dotenv automatically if installed, otherwise falls back to a built-in parser.
 */
function loadEnv(filePath) {
  const envMap = {};
  if (!fs.existsSync(filePath)) {
    return envMap;
  }

  try {
    const dotenv = require("dotenv");
    const parsed = dotenv.parse(fs.readFileSync(filePath));
    for (const [k, v] of Object.entries(parsed)) {
      envMap[k] = v;
    }
    return envMap;
  } catch {
    // Fallback parser when dotenv is not installed
  }

  let content = fs.readFileSync(filePath, "utf8");
  if (content.charCodeAt(0) === 0xfeff) {
    content = content.slice(1);
  }

  for (const rawLine of content.split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed || trimmed.startsWith("#")) {
      continue;
    }
    const eqIndex = rawLine.indexOf("=");
    if (eqIndex <= 0) {
      continue;
    }
    const key = rawLine.slice(0, eqIndex).trim();
    let val = rawLine.slice(eqIndex + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1);
    }
    envMap[key] = val;
  }

  return envMap;
}

/**
 * Insert or update keys in .env while preserving all existing comments, blank lines,
 * and unrelated variables untouched (UTF-8 without BOM).
 */
function upsertEnv(filePath, updates) {
  let content = "";
  if (fs.existsSync(filePath)) {
    content = fs.readFileSync(filePath, "utf8");
    if (content.charCodeAt(0) === 0xfeff) {
      content = content.slice(1);
    }
  }

  const lines = content ? content.split(/\r?\n/) : [];
  if (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }

  const remaining = { ...updates };
  const updatedLines = lines.map((line) => {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) {
      return line;
    }
    const eqIndex = line.indexOf("=");
    if (eqIndex <= 0) {
      return line;
    }
    const key = line.slice(0, eqIndex).trim();
    if (Object.prototype.hasOwnProperty.call(remaining, key)) {
      const value = String(remaining[key]);
      delete remaining[key];
      return `${key}=${value}`;
    }
    return line;
  });

  for (const [key, value] of Object.entries(remaining)) {
    updatedLines.push(`${key}=${String(value)}`);
  }

  const finalText = updatedLines.join("\n") + "\n";
  fs.writeFileSync(filePath, finalText, { encoding: "utf8" });
}

function parseArgs(argv) {
  const args = argv.slice(2);
  if (args.length === 0) {
    return { mode: "auth_url", code: null };
  }

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === "--code" && i + 1 < args.length) {
      return { mode: "exchange", code: args[i + 1] };
    }
    if (arg.startsWith("--code=")) {
      return { mode: "exchange", code: arg.slice("--code=".length) };
    }
  }

  if (args.length === 1 && !args[0].startsWith("-")) {
    return { mode: "exchange", code: args[0] };
  }

  console.error("طريقة الاستخدام:");
  console.error("  node tiktok_auth.js");
  console.error('  node tiktok_auth.js --code "<CODE>"');
  console.error('  node tiktok_auth.js "<CODE>"');
  process.exit(1);
}

function safeDecodeCode(raw) {
  const trimmed = String(raw || "").trim();
  try {
    return decodeURIComponent(trimmed);
  } catch {
    return trimmed;
  }
}

function maskOpenId(openId) {
  const str = String(openId || "").trim();
  if (!str) {
    return "غير متاح";
  }
  if (str.length <= 6) {
    return str;
  }
  return `${str.slice(0, 6)}...`;
}

function generateAuthUrl(env) {
  const clientKey = (env.TIKTOK_CLIENT_KEY || "").trim();
  if (!clientKey) {
    console.error("خطأ: المتغير TIKTOK_CLIENT_KEY غير موجود أو فارغ في ملف .env المحلي.");
    console.error("أضف السطر التالي إلى .env ثم أعد المحاولة:");
    console.error("TIKTOK_CLIENT_KEY=your_sandbox_client_key");
    process.exit(1);
  }

  const state = crypto.randomBytes(16).toString("hex");
  const authUrl = new URL(AUTHORIZE_URL);
  authUrl.searchParams.set("client_key", clientKey);
  authUrl.searchParams.set("response_type", "code");
  authUrl.searchParams.set("scope", SCOPES);
  authUrl.searchParams.set("redirect_uri", REDIRECT_URI);
  authUrl.searchParams.set("state", state);

  console.log("افتح الرابط التالي في المتصفح وسجّل الدخول والموافقة بحساب @nizamy.app:\n");
  console.log(authUrl.toString());
  console.log("\nبعد التحويل إلى صفحة tiktok_callback.html، انسخ الكود وشغّل:");
  console.log('node tiktok_auth.js --code "<CODE>"');
}

async function exchangeCode(env, rawCode) {
  const clientKey = (env.TIKTOK_CLIENT_KEY || "").trim();
  const clientSecret = (env.TIKTOK_CLIENT_SECRET || "").trim();

  if (!clientKey || !clientSecret) {
    console.error("خطأ: تأكد من وجود TIKTOK_CLIENT_KEY و TIKTOK_CLIENT_SECRET في ملف .env المحلي.");
    process.exit(1);
  }

  const code = safeDecodeCode(rawCode);
  if (!code) {
    console.error("خطأ: كود الربط الممرر فارغ.");
    process.exit(1);
  }

  if (typeof fetch !== "function") {
    console.error("خطأ: هذا السكربت يتطلب Node.js 18 أو أحدث لدعم fetch المدمج.");
    process.exit(1);
  }

  const body = new URLSearchParams({
    client_key: clientKey,
    client_secret: clientSecret,
    code,
    grant_type: "authorization_code",
    redirect_uri: REDIRECT_URI,
  });

  let res;
  let rawText = "";
  try {
    res = await fetch(TOKEN_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "Cache-Control": "no-cache",
      },
      body: body.toString(),
    });
    rawText = await res.text();
  } catch (err) {
    console.error(`فشل الاتصال بـ TikTok API: ${err.message}`);
    process.exit(1);
  }

  let data = null;
  try {
    data = rawText ? JSON.parse(rawText) : {};
  } catch {
    console.error(`استجابة غير متوقعة من TikTok API (HTTP ${res.status}).`);
    process.exit(1);
  }

  const apiError =
    (typeof data.error === "string" && data.error) ||
    (data.error && typeof data.error === "object" && data.error.code && data.error.code !== "ok"
      ? data.error.code
      : null);

  if (!res.ok || apiError || !data.refresh_token || !data.open_id) {
    const errName =
      apiError ||
      (typeof data.error === "string" ? data.error : data.error && data.error.code) ||
      `http_${res.status}`;
    const errDesc =
      data.error_description ||
      (data.error && data.error.message) ||
      data.message ||
      "تعذّر استبدال الكود بالتوكن.";
    const logId = data.log_id || (data.error && data.error.log_id) || "غير متاح";

    console.error("فشل ربط تيك توك:");
    console.error(`  error: ${errName}`);
    console.error(`  error_description: ${errDesc}`);
    console.error(`  log_id: ${logId}`);
    process.exit(1);
  }

  upsertEnv(ENV_PATH, {
    TIKTOK_REFRESH_TOKEN: data.refresh_token,
    TIKTOK_OPEN_ID: data.open_id,
  });

  const refreshSeconds = Number(data.refresh_expires_in);
  const refreshDays = Number.isFinite(refreshSeconds) && refreshSeconds > 0
    ? Math.round(refreshSeconds / 86400)
    : "غير محدد";
  const grantedScopes = data.scope || SCOPES;
  const maskedId = maskOpenId(data.open_id);

  console.log(
    `✓ تم ربط تيك توك بنجاح | scopes: ${grantedScopes} | refresh_expires_in: ${refreshDays} يوم | open_id: ${maskedId}`
  );
}

async function main() {
  const parsed = parseArgs(process.argv);
  const env = loadEnv(ENV_PATH);

  if (parsed.mode === "auth_url") {
    generateAuthUrl(env);
    return;
  }

  await exchangeCode(env, parsed.code);
}

main().catch((err) => {
  console.error(`خطأ غير متوقع: ${err.message}`);
  process.exit(1);
});
