"use strict";

const fs = require("node:fs");
const path = require("node:path");

const COMPACT_POST_FORMAT = "facebook-compact-post";
const COMPACT_GRID_FORMAT = "facebook-compact-grid";
const COMPACT_FORMATS = new Set([COMPACT_POST_FORMAT, COMPACT_GRID_FORMAT]);

const JINA_UPSTREAM_URL = "https://r.jina.ai/";
const TOKEN_BUDGET = 30000;
const JINA_TIMEOUT_SECONDS = 35;
const TRANSPORT_TIMEOUT_MS = 45000;
const MAX_COMPACT_HTML_CHARS = 512 * 1024;
const OUTPUT_ELEMENT_ID = "studio-compact-reader-result";
const TARGET_SELECTOR = `#${OUTPUT_ELEMENT_ID}`;
const SAFE_UNUSABLE_MESSAGE = "Compact Facebook response unusable";
const BALANCE_ERROR_NAME = "InsufficientBalanceError";
const BALANCE_ERROR_PHRASE = "Account balance not enough";

const FACEBOOK_HOSTS = new Set([
  "facebook.com",
  "www.facebook.com",
  "m.facebook.com",
  "web.facebook.com",
]);

const RESERVED_FB_SEGMENTS = new Set([
  "profile.php",
  "people",
  "photo",
  "photo.php",
  "permalink.php",
  "story.php",
  "posts",
  "login",
  "login.php",
  "checkpoint",
  "recover",
  "share",
  "sharer.php",
  "dialog",
  "groups",
  "events",
  "watch",
  "reel",
  "reels",
  "marketplace",
  "gaming",
]);

const OWNER_RE = /^[A-Za-z0-9.]+$/;
const DIGITS_RE = /^[0-9]+$/;
const CB_RE = /^[A-Za-z0-9_-]{1,64}$/;
const READER_SCRIPT_PATH = path.join(__dirname, "compact_reader.js");

let cachedReaderTemplate = null;

function loadReaderTemplate() {
  if (cachedReaderTemplate !== null) return cachedReaderTemplate;
  const source = fs.readFileSync(READER_SCRIPT_PATH, "utf8");
  if (!source.includes('"__PHOTO_ID__"') || !source.includes('"__MODE__"')) {
    throw new Error("compact_reader.js is missing required template placeholders");
  }
  cachedReaderTemplate = source;
  return cachedReaderTemplate;
}

function isCompactFormat(format) {
  return typeof format === "string" && COMPACT_FORMATS.has(format);
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isValidOwnerSegment(owner) {
  if (typeof owner !== "string" || !owner || owner.includes("..")) return false;
  if (!owner.replace(/\./g, "") || !OWNER_RE.test(owner)) return false;
  const lowered = owner.toLowerCase();
  return !RESERVED_FB_SEGMENTS.has(lowered) && !FACEBOOK_HOSTS.has(lowered);
}

function validateAllowedQuery(searchParams, requiredEntries, optionalKeys) {
  const seenKeys = new Set();
  for (const key of searchParams.keys()) {
    if (seenKeys.has(key)) continue;
    seenKeys.add(key);
    const values = searchParams.getAll(key);
    if (values.length !== 1) return false;
    if (Object.hasOwn(requiredEntries, key)) {
      const rule = requiredEntries[key];
      const val = values[0];
      if (typeof rule === "string" ? val !== rule : !rule.test(val)) return false;
    } else if (optionalKeys.has(key)) {
      if (key === "_cb" && !CB_RE.test(values[0])) return false;
    } else {
      return false;
    }
  }
  for (const reqKey of Object.keys(requiredEntries)) {
    if (!seenKeys.has(reqKey)) return false;
  }
  return true;
}

function validateCompactTarget(rawUrl, format) {
  if (!isCompactFormat(format)) {
    return { ok: false, error: `Unsupported compact format: ${String(format || "")}` };
  }
  if (typeof rawUrl !== "string" || !rawUrl || /[\s\x00-\x1f\x7f]/.test(rawUrl)) {
    return { ok: false, error: "Invalid Facebook URL for compact reader" };
  }

  // Check scheme and authority from the raw string so explicit default ports (:443) or userinfo (@) are rejected.
  const authMatch = rawUrl.match(/^https:\/\/([^/?#]+)(?:[/?#]|$)/i);
  if (!authMatch || !FACEBOOK_HOSTS.has(authMatch[1].toLowerCase())) {
    return { ok: false, error: "Compact reader requires an HTTPS public facebook.com URL without userinfo or port" };
  }

  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return { ok: false, error: "Invalid URL format" };
  }

  if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.port || parsed.hash) {
    return { ok: false, error: "Compact reader requires an HTTPS public facebook.com URL without userinfo, port, or fragment" };
  }
  if (!FACEBOOK_HOSTS.has(parsed.hostname.toLowerCase())) {
    return { ok: false, error: "Compact reader host is not an allowed public Facebook host" };
  }

  const rawPath = rawUrl.slice(8 + authMatch[1].length).split(/[?#]/, 1)[0];
  if (rawPath.includes("//") || rawPath.split("/").some((seg) => seg === "." || seg === "..")) {
    return { ok: false, error: "Invalid path in Facebook URL" };
  }

  const parts = parsed.pathname.split("/").filter(Boolean);

  if (format === COMPACT_POST_FORMAT) {
    if (rawUrl.includes("?") || parsed.search) {
      return { ok: false, error: "Compact post URL must not include query parameters" };
    }
    if (parts.length !== 3 || parts[1] !== "posts" || !isValidOwnerSegment(parts[0]) || !DIGITS_RE.test(parts[2])) {
      return { ok: false, error: "Compact post URL must match /<owner>/posts/<numeric-photo-ID>" };
    }
    return { ok: true, mode: "post", photoId: parts[2], url: rawUrl };
  }

  // COMPACT_GRID_FORMAT
  const optionalGridParams = new Set(["_cb"]);
  if (parts.length === 2 && parts[1] === "photos" && isValidOwnerSegment(parts[0])) {
    if (!validateAllowedQuery(parsed.searchParams, {}, optionalGridParams)) {
      return { ok: false, error: "Compact grid URL contains disallowed query parameters" };
    }
    return { ok: true, mode: "grid", photoId: "", url: rawUrl };
  }

  if (parts.length === 1 && parts[0] === "profile.php") {
    if (!validateAllowedQuery(parsed.searchParams, { id: DIGITS_RE, sk: "photos" }, optionalGridParams)) {
      return { ok: false, error: "Compact profile grid URL must match /profile.php?id=<digits>&sk=photos" };
    }
    return { ok: true, mode: "grid", photoId: "", url: rawUrl };
  }

  if (parts.length === 3 && parts[0] === "people" && DIGITS_RE.test(parts[2])) {
    let decodedName = "";
    try {
      decodedName = decodeURIComponent(parts[1]);
    } catch {
      return { ok: false, error: "Invalid people slug in Facebook URL" };
    }
    if (!parts[1] || !decodedName || decodedName === "." || decodedName === ".." || decodedName.includes("/") || decodedName.includes("\\") || /[\x00-\x1f\x7f]/.test(decodedName)) {
      return { ok: false, error: "Invalid people slug in Facebook URL" };
    }
    if (!validateAllowedQuery(parsed.searchParams, { sk: "photos" }, optionalGridParams)) {
      return { ok: false, error: "Compact people grid URL must match /people/<name>/<digits>/?sk=photos" };
    }
    return { ok: true, mode: "grid", photoId: "", url: rawUrl };
  }

  return { ok: false, error: "Compact grid URL must match /<owner>/photos, /profile.php?id=<digits>&sk=photos, or /people/<name>/<digits>/?sk=photos" };
}

function buildInjectedScript({ mode, photoId }) {
  if (mode !== "post" && mode !== "grid") {
    throw new Error(`Invalid compact mode: ${mode}`);
  }
  if (mode === "post" && !DIGITS_RE.test(photoId)) {
    throw new Error("Post mode requires numeric photoId");
  }
  if (mode === "grid" && photoId !== "") {
    throw new Error("Grid mode requires empty photoId");
  }
  const template = loadReaderTemplate();
  return template
    .replace('"__PHOTO_ID__"', JSON.stringify(photoId))
    .replace('"__MODE__"', JSON.stringify(mode));
}

function buildCompactJinaRequest({ url, format, apiKey }) {
  const target = validateCompactTarget(url, format);
  if (!target.ok) {
    return { ok: false, error: target.error };
  }
  const script = buildInjectedScript({ mode: target.mode, photoId: target.photoId });
  const key = typeof apiKey === "string" ? apiKey.trim() : "";
  const headers = {
    "Content-Type": "application/json",
    Accept: "application/json",
    "X-Respond-With": "html",
    "X-Target-Selector": TARGET_SELECTOR,
    "X-Token-Budget": String(TOKEN_BUDGET),
    "X-Timeout": String(JINA_TIMEOUT_SECONDS),
  };
  if (key) {
    headers.Authorization = `Bearer ${key}`;
  }
  return {
    ok: true,
    upstreamUrl: JINA_UPSTREAM_URL,
    timeoutMs: TRANSPORT_TIMEOUT_MS,
    mode: target.mode,
    photoId: target.photoId,
    fetchOptions: {
      method: "POST",
      headers,
      body: JSON.stringify({
        url: target.url,
        injectPageScript: [script],
      }),
    },
  };
}

function sanitizeError(message, apiKey) {
  let text = typeof message === "string" ? message : String(message || "");
  if (typeof apiKey === "string" && apiKey.trim()) {
    text = text.split(apiKey.trim()).join("<redacted>");
  }
  return text
    .replace(/Bearer\s+[A-Za-z0-9._~+/-]+=*/gi, "Bearer <redacted>")
    .replace(/(https?:\/\/)([^:@/\s?#]+):([^@/\s?#]+)@/gi, "$1<redacted>@");
}

function trimStr(value) {
  return typeof value === "string" ? value.trim() : "";
}

function isValidHttpUrl(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

function resolveCompactProxyConfig(providerSpecificData) {
  if (providerSpecificData === undefined || providerSpecificData === null) {
    return { ok: true, proxyConfig: null };
  }
  if (!isPlainObject(providerSpecificData)) {
    return { ok: false, error: "Invalid account proxy configuration" };
  }

  const rawPoolId = trimStr(providerSpecificData.connectionProxyPoolId) || trimStr(providerSpecificData.proxyPoolId);
  const proxyPoolId = rawPoolId && rawPoolId !== "__none__" ? rawPoolId : null;
  const vercelRelayUrl = trimStr(providerSpecificData.vercelRelayUrl);
  const connectionProxyEnabled =
    providerSpecificData.connectionProxyEnabled === true || providerSpecificData.enabled === true;
  const connectionProxyUrl = trimStr(providerSpecificData.connectionProxyUrl ?? providerSpecificData.url);
  const connectionNoProxy = trimStr(providerSpecificData.connectionNoProxy ?? providerSpecificData.noProxy);
  const strictProxy = providerSpecificData.strictProxy === true;

  if (vercelRelayUrl && !isValidHttpUrl(vercelRelayUrl)) {
    return { ok: false, error: "Invalid relay URL in account proxy configuration" };
  }

  if (connectionProxyEnabled && !connectionProxyUrl) {
    return { ok: false, error: "Proxy enabled in account configuration without proxy URL" };
  }

  const hasResolvedTransport = Boolean(vercelRelayUrl) || (connectionProxyEnabled && Boolean(connectionProxyUrl));
  if (proxyPoolId && !hasResolvedTransport) {
    return { ok: false, error: "Configured proxy pool failed to resolve; refusing direct compact Jina request" };
  }
  if (strictProxy && !hasResolvedTransport) {
    return { ok: false, error: "Strict proxy required but no relay or proxy resolved" };
  }

  return {
    ok: true,
    proxyConfig: {
      connectionProxyEnabled,
      connectionProxyUrl,
      connectionNoProxy,
      vercelRelayUrl,
      proxyPoolId,
      connectionProxyPoolId: proxyPoolId,
      strictProxy,
    },
  };
}

function sanitizeHeaders(headers) {
  if (!headers) return headers;
  const out = {};
  for (const [k, v] of Object.entries(headers)) {
    out[k] = typeof v === "string" ? v.replace(/[^\x00-\xFF]/g, "").trim() : v;
  }
  return out;
}

async function executeCompactFetch({
  proxyAwareFetch,
  upstreamUrl,
  fetchOptions,
  timeoutMs,
  proxyConfig,
  apiKey,
}) {
  if (typeof proxyAwareFetch !== "function") {
    return { ok: false, timeout: false, error: "proxyAwareFetch helper unavailable for compact Jina" };
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await proxyAwareFetch(
      upstreamUrl,
      {
        ...fetchOptions,
        headers: sanitizeHeaders(fetchOptions?.headers),
        signal: ctrl.signal,
      },
      proxyConfig ?? null,
    );
    return { ok: true, res };
  } catch (err) {
    const timeout = err?.name === "AbortError";
    return {
      ok: false,
      timeout,
      error: sanitizeError(err?.message || String(err), apiKey),
    };
  } finally {
    clearTimeout(timer);
  }
}

function extractUsageTokens(payload) {
  const usageObjects = [
    payload?.data?.usage,
    payload?.usage,
    payload?.meta?.usage,
  ];
  for (const usage of usageObjects) {
    if (isPlainObject(usage) && Object.hasOwn(usage, "tokens")) {
      return usage.tokens;
    }
  }
  return undefined;
}

function decodeHtmlEntities(text) {
  return text.replace(/&(#x[0-9a-f]+|#\d+|quot|apos|lt|gt|amp);/gi, (match, entity) => {
    const lower = entity.toLowerCase();
    if (lower === "quot") return '"';
    if (lower === "apos") return "'";
    if (lower === "lt") return "<";
    if (lower === "gt") return ">";
    if (lower === "amp") return "&";
    if (lower.startsWith("#x")) {
      const cp = Number.parseInt(lower.slice(2), 16);
      return Number.isInteger(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : match;
    }
    if (lower.startsWith("#")) {
      const cp = Number.parseInt(lower.slice(1), 10);
      return Number.isInteger(cp) && cp >= 0 && cp <= 0x10ffff ? String.fromCodePoint(cp) : match;
    }
    return match;
  });
}

function extractSinglePreJson(rawHtml) {
  if (typeof rawHtml !== "string" || !rawHtml) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  if (rawHtml.length > MAX_COMPACT_HTML_CHARS) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  const preRe = /<pre\b([^>]*)>([\s\S]*?)<\/pre>/gi;
  const idAttrRe = /(?:^|\s)id\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/i;
  const matches = [];
  let m;
  while ((m = preRe.exec(rawHtml)) !== null) {
    const attrs = m[1] || "";
    const idMatch = attrs.match(idAttrRe);
    const idVal = idMatch ? (idMatch[1] ?? idMatch[2] ?? idMatch[3] ?? "") : "";
    if (idVal === OUTPUT_ELEMENT_ID) {
      matches.push(m[2]);
    }
  }
  if (matches.length !== 1) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  const decoded = decodeHtmlEntities(matches[0]).trim();
  if (!decoded) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  let parsed;
  try {
    parsed = JSON.parse(decoded);
  } catch {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  if (!isPlainObject(parsed)) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  return { ok: true, value: parsed };
}

function serializeCompactPre(obj) {
  const json = JSON.stringify(obj)
    .replace(/</g, "\\u003c")
    .replace(/>/g, "\\u003e")
    .replace(/&/g, "\\u0026")
    .replace(/\u2028/g, "\\u2028")
    .replace(/\u2029/g, "\\u2029");
  return `<pre id="${OUTPUT_ELEMENT_ID}">${json}</pre>`;
}

function hasCommentCount(node) {
  return (
    isPlainObject(node?.comment_rendering_instance?.comments) &&
    Object.hasOwn(node.comment_rendering_instance.comments, "total_count")
  ) || (
    isPlainObject(node?.comment_rendering_instance_for_feed_location?.comments) &&
    Object.hasOwn(node.comment_rendering_instance_for_feed_location.comments, "total_count")
  );
}

function hasStoryMetricsAndAttachments(story) {
  if (!Array.isArray(story) || story.length === 0) return false;
  let hasAttachments = false;
  let hasMetrics = false;
  for (const item of story) {
    if (!isPlainObject(item)) continue;
    if (Array.isArray(item.attachments) && item.attachments.length > 0) {
      hasAttachments = true;
    }
    const ftwc = item.feedback_target_with_context;
    const summary = ftwc?.comet_ufi_summary_and_actions_renderer;
    const feedback = summary?.feedback;
    if (isPlainObject(feedback)) {
      const hasReaction = isPlainObject(feedback.reaction_count) && Object.hasOwn(feedback.reaction_count, "count");
      const hasTop = Array.isArray(feedback.top_reactions?.edges) && feedback.top_reactions.edges.length > 0;
      if (hasReaction || hasTop || hasCommentCount(feedback) || hasCommentCount(summary) || hasCommentCount(ftwc)) {
        hasMetrics = true;
      }
    }
  }
  return hasAttachments && hasMetrics;
}

function hasValidGridItems(payload) {
  if (!Array.isArray(payload) || payload.length === 0) return false;
  let photoCount = 0;
  for (const block of payload) {
    if (!isPlainObject(block) || block.__typename !== "TimelineAppCollectionPhotosRenderer") {
      return false;
    }
    const edges = block.collection?.pageItems?.edges;
    if (!Array.isArray(edges)) return false;
    for (const edge of edges) {
      const photo = edge?.node?.node;
      if (isPlainObject(photo) && photo.__typename === "Photo" && isPlainObject(photo.viewer_image)) {
        photoCount += 1;
      }
    }
  }
  return photoCount > 0;
}

function buildUpstreamErrorMessage({ status, envelope, rawText, apiKey }) {
  const sanitizedRaw = sanitizeError(typeof rawText === "string" ? rawText : "", apiKey).trim();
  let candidate = "";
  if (isPlainObject(envelope)) {
    const name = trimStr(envelope.name);
    const body =
      trimStr(envelope.message) ||
      trimStr(envelope.readableMessage) ||
      (typeof envelope.error === "string"
        ? trimStr(envelope.error)
        : isPlainObject(envelope.error)
          ? trimStr(envelope.error.message)
          : "");
    if (name && body) {
      candidate = body.includes(name) ? body : `${name}: ${body}`;
    } else {
      candidate = body || name;
    }
  }
  if (!candidate) {
    candidate = sanitizedRaw || `Jina error: ${status}`;
  }
  let msg = sanitizeError(candidate, apiKey).replace(/\s+/g, " ").trim();
  if (status === 402) {
    const hasInsufficient = sanitizedRaw.includes(BALANCE_ERROR_NAME);
    const hasNotEnough = sanitizedRaw.includes(BALANCE_ERROR_PHRASE);
    if (hasInsufficient && hasNotEnough) {
      const head = msg.slice(0, 200);
      const prefix = [];
      if (!head.includes(BALANCE_ERROR_NAME)) prefix.push(BALANCE_ERROR_NAME);
      if (!head.includes(BALANCE_ERROR_PHRASE)) prefix.push(BALANCE_ERROR_PHRASE);
      if (prefix.length > 0) {
        msg = `${prefix.join(": ")}: ${msg}`;
      }
    }
  }
  return msg.slice(0, 500) || `Jina error: ${status}`;
}

function formatUpstreamHttpError({ status, rawText, apiKey }) {
  let envelope = null;
  if (typeof rawText === "string" && rawText.trim().startsWith("{")) {
    try {
      const parsed = JSON.parse(rawText);
      if (isPlainObject(parsed)) envelope = parsed;
    } catch {
      envelope = null;
    }
  }
  return buildUpstreamErrorMessage({ status, envelope, rawText, apiKey });
}

function parseCompactJinaResponse({ rawText, format, apiKey }) {
  if (!isCompactFormat(format)) {
    return { ok: false, status: 400, error: "Unsupported compact format" };
  }
  if (typeof rawText !== "string" || !rawText.trim()) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  let envelope;
  try {
    envelope = JSON.parse(rawText);
  } catch {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  if (!isPlainObject(envelope)) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  if (typeof envelope.code === "number") {
    if (envelope.code >= 400) {
      const errStatus =
        Number.isInteger(envelope.code) && envelope.code >= 400 && envelope.code <= 599
          ? envelope.code
          : Number.isInteger(envelope.status) && envelope.status >= 400 && envelope.status <= 599
            ? envelope.status
            : null;
      if (errStatus === null) {
        return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
      }
      return {
        ok: false,
        status: errStatus,
        error: buildUpstreamErrorMessage({ status: errStatus, envelope, rawText, apiKey }),
      };
    }
    if (envelope.code < 200 || envelope.code >= 300) {
      return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
    }
  }

  const tokens = extractUsageTokens(envelope);
  if (typeof tokens !== "number" || !Number.isInteger(tokens) || tokens < 0) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  if (tokens > TOKEN_BUDGET) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  const dataObj = isPlainObject(envelope.data) ? envelope.data : null;
  if (!dataObj) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }

  const rawHtml =
    typeof dataObj.html === "string" && dataObj.html.length > 0
      ? dataObj.html
      : typeof dataObj.content === "string"
        ? dataObj.content
        : "";

  const extracted = extractSinglePreJson(rawHtml);
  if (!extracted.ok) {
    return extracted;
  }
  const inner = extracted.value;

  if (typeof inner.error === "string" && inner.error.trim() && !Object.hasOwn(inner, "payload")) {
    const safeMsg = sanitizeError(inner.error.trim(), apiKey).slice(0, 200);
    return {
      ok: true,
      isErrorMarker: true,
      tokens,
      title: null,
      html: serializeCompactPre({ error: safeMsg }),
    };
  }

  if (format === COMPACT_POST_FORMAT) {
    if (
      !isPlainObject(inner.payload) ||
      typeof inner.payload.post_id !== "string" ||
      !DIGITS_RE.test(inner.payload.post_id) ||
      !hasStoryMetricsAndAttachments(inner.payload.story)
    ) {
      return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
    }
    const title = typeof inner.title === "string" && inner.title.trim() ? inner.title.trim() : null;
    return {
      ok: true,
      isErrorMarker: false,
      tokens,
      title,
      html: serializeCompactPre(inner),
    };
  }

  if (!hasValidGridItems(inner.payload)) {
    return { ok: false, status: 422, error: SAFE_UNUSABLE_MESSAGE };
  }
  return {
    ok: true,
    isErrorMarker: false,
    tokens,
    title: null,
    html: serializeCompactPre(inner),
  };
}

module.exports = {
  COMPACT_POST_FORMAT,
  COMPACT_GRID_FORMAT,
  COMPACT_FORMATS,
  JINA_UPSTREAM_URL,
  TOKEN_BUDGET,
  JINA_TIMEOUT_SECONDS,
  TRANSPORT_TIMEOUT_MS,
  OUTPUT_ELEMENT_ID,
  TARGET_SELECTOR,
  SAFE_UNUSABLE_MESSAGE,
  isCompactFormat,
  validateCompactTarget,
  buildInjectedScript,
  buildCompactJinaRequest,
  parseCompactJinaResponse,
  formatUpstreamHttpError,
  resolveCompactProxyConfig,
  executeCompactFetch,
  sanitizeError,
};
