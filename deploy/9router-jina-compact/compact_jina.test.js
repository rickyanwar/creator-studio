"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const compactJina = require("./compact_jina.cjs");

const REPO_ROOT = path.resolve(__dirname, "../..");
const FIXTURE_ROUTE = path.join(REPO_ROOT, ".notes/router-fixture/route.js");
const PATCH_SCRIPT = path.join(__dirname, "patch_router.py");
const COMPACT_READER_SOURCE = fs.readFileSync(path.join(__dirname, "compact_reader.js"), "utf8");

function makeSyntheticPostDom({
  title = "GP Fans Post | Facebook",
  canonical = "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
  ogUrl = "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
  ogImage = "https://scontent.fcrk1-5.fbcdn.net/v/t39.30808-6/og.jpg",
  scripts = [],
  existingPre = false,
}) {
  const appended = [];
  const existingNodes = existingPre ? [{ id: "studio-compact-reader-result", removed: false, remove() { this.removed = true; } }] : [];
  const document = {
    title,
    body: {
      appendChild(el) {
        appended.push(el);
      },
    },
    documentElement: null,
    querySelector(selector) {
      if (selector === 'link[rel~="canonical"]') return canonical ? { href: canonical } : null;
      if (selector === 'meta[property="og:url"]') return ogUrl ? { content: ogUrl } : null;
      if (selector === 'meta[property="og:image"]') return ogImage ? { content: ogImage } : null;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === 'script[type="application/json"][data-sjs]') {
        return scripts.map((s) => ({ textContent: typeof s === "string" ? s : JSON.stringify(s) }));
      }
      if (selector === "#studio-compact-reader-result") {
        return existingNodes;
      }
      return [];
    },
    createElement(tag) {
      return { tagName: tag.toUpperCase(), id: "", textContent: "" };
    },
  };
  return { document, appended, existingNodes };
}

async function runCompactReader({ mode, photoId, dom }) {
  const script = compactJina.buildInjectedScript({ mode, photoId });
  const sandbox = {
    document: dom.document,
    URL,
    Date,
    Set,
    Array,
    Object,
    String,
    JSON,
    Promise,
    setTimeout: (fn) => { fn(); return 0; },
  };
  const promise = vm.runInNewContext(script, sandbox, { timeout: 2000 });
  await promise;
  return {
    appended: dom.appended,
    existingNodes: dom.existingNodes,
  };
}

function makeValidPostPayloadJson(photoId = "1324777519750771", postId = "1324777519750771") {
  return {
    title: "GP Fans | Facebook",
    canonical: `https://www.facebook.com/gpfansglobal/posts/${postId}`,
    og_url: `https://www.facebook.com/gpfansglobal/posts/${postId}`,
    og_image: "https://scontent.fcrk1-5.fbcdn.net/v/t39.30808-6/og.jpg",
    payload: {
      post_id: postId,
      story: [
        {
          post_id: postId,
          __typename: "Story",
          url: `https://www.facebook.com/gpfansglobal/posts/${postId}`,
          actors: [{ id: "1000645901", url: "https://www.facebook.com/gpfansglobal" }],
          attachments: [
            {
              media: {
                id: photoId,
                __typename: "Photo",
                images: [{ uri: "https://scontent.fcrk1-5.fbcdn.net/v/photo.jpg", width: 1080, height: 1350 }],
              },
            },
          ],
          feedback_target_with_context: {
            comet_ufi_summary_and_actions_renderer: {
              feedback: {
                reaction_count: { count: 42 },
                comment_rendering_instance: { comments: { total_count: 5 } },
                top_reactions: {
                  edges: [
                    { reaction_count: 40, node: { id: "1635855486666999", reaction_type: "LIKE", name: "Like" } },
                  ],
                },
              },
            },
          },
        },
      ],
    },
  };
}

function makeValidGridPayloadJson(photoId = "1324777519750771") {
  return {
    payload: [
      {
        __typename: "TimelineAppCollectionPhotosRenderer",
        collection: {
          pageItems: {
            edges: [
              {
                node: {
                  node: {
                    __typename: "Photo",
                    id: photoId,
                    accessibility_caption: "Driver in garage",
                    viewer_image: {
                      uri: "https://scontent.fcrk1-5.fbcdn.net/v/grid1.jpg?stp=dst-jpg",
                      width: 1440,
                      height: 1800,
                    },
                  },
                },
              },
            ],
          },
        },
      },
    ],
  };
}

function loadRouteBundleInVm(routePath, { fetchMock, proxyAwareFetchMock, accountHooks = {} } = {}) {
  const code = fs.readFileSync(routePath, "utf8");
  const routeDir = path.dirname(routePath);
  const loadedModules = new Map();
  let registeredModules = null;

  const customModules = {
    39609: {
      proxyAwareFetch:
        proxyAwareFetchMock ||
        (async (url, options, _proxyConfig) => fetchMock(url, options)),
    },
    41004: { gx: { BAD_REQUEST: 400, UNAUTHORIZED: 401, BAD_GATEWAY: 502, SERVICE_UNAVAILABLE: 503 } },
    85911: { A: { fetchConfig: { formats: ["markdown", "html"], baseUrl: "https://api.firecrawl.dev/v1/scrape" } } },
    80238: {
      Tr: () => "studio-client-key",
      kI: async () => true,
      c1: accountHooks.c1 || (async () => ({ connectionId: "conn-1", connectionName: "jina-1" })),
      Pt: accountHooks.Pt || (async () => {}),
      vk: accountHooks.vk || (async (_id, status) => ({
        shouldFallback: status === 401 || status === 402 || status === 403 || status === 429 || status >= 500,
      })),
    },
    89718: {
      mt: async () => ({ requireApiKey: false }),
      Uv: async () => ({}),
    },
    40615: {
      rs: (p) => p,
      AI_PROVIDERS: {
        "jina-reader": {
          id: "jina-reader",
          noAuth: false,
          fetchConfig: {
            formats: ["markdown", "html", "text"],
            timeoutMs: 30000,
            costPerQuery: 0.001,
          },
        },
        firecrawl: {
          id: "firecrawl",
          noAuth: false,
          fetchConfig: {
            formats: ["markdown", "html"],
            timeoutMs: 30000,
          },
        },
      },
    },
    43659: {
      yj: (status, error) =>
        new Response(JSON.stringify({ error }), { status, headers: { "Content-Type": "application/json" } }),
      wO: (status, error, retryAfter) =>
        new Response(JSON.stringify({ error, retryAfter }), { status, headers: { "Content-Type": "application/json" } }),
    },
    7803: {
      warn: () => {},
      debug: () => {},
      request: () => {},
      info: () => {},
      error: () => {},
      maskKey: (k) => (k ? `${k.slice(0, 3)}***` : ""),
    },
    67828: {
      checkAndRefreshToken:
        accountHooks.checkAndRefreshToken ||
        (async (_p, acct) => ({
          apiKey: acct.apiKey || "jina_test_secret_key",
          providerSpecificData: acct.providerSpecificData,
        })),
      vN: async () => {},
    },
    25308: { Vu: () => null, Pr: async () => new Response("{}") },
    27811: { TM: async () => ({}), dR: async () => null },
    88556: { hX: async () => {} },
  };

  function webpackRequire(id) {
    if (Object.hasOwn(customModules, id)) return customModules[id];
    if (loadedModules.has(id)) return loadedModules.get(id).exports;
    const mod = { exports: {} };
    loadedModules.set(id, mod);
    const fn = registeredModules[id];
    if (!fn) throw new Error(`Missing webpack module ${id}`);
    fn(mod, mod.exports, webpackRequire);
    return mod.exports;
  }
  webpackRequire.d = (exportsObj, def) => {
    for (const [k, getter] of Object.entries(def)) {
      Object.defineProperty(exportsObj, k, { enumerable: true, get: getter });
    }
  };
  webpackRequire.r = (exportsObj) => {
    Object.defineProperty(exportsObj, "__esModule", { value: true });
  };
  webpackRequire.n = (mod) => () => mod;
  webpackRequire.a = (_mod, body) => {
    body(
      (deps) => deps,
      () => {},
    );
  };
  webpackRequire.C = (chunk) => {
    registeredModules = chunk.modules;
  };
  webpackRequire.X = () => webpackRequire(86139);
  webpackRequire.s = 86139;

  const customRequire = (specifier) => {
    if (specifier.endsWith("webpack-runtime.js")) {
      return webpackRequire;
    }
    return require(specifier);
  };

  const moduleObj = { exports: {} };
  const timeoutDelays = [];
  const trackedSetTimeout = (fn, ms, ...rest) => {
    timeoutDelays.push(ms);
    return setTimeout(fn, ms, ...rest);
  };

  const sandbox = {
    require: customRequire,
    module: moduleObj,
    exports: moduleObj.exports,
    __dirname: routeDir,
    __filename: routePath,
    fetch: fetchMock,
    Response,
    Headers,
    Request,
    URL,
    AbortController,
    setTimeout: trackedSetTimeout,
    clearTimeout,
    Date,
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    JSON,
    Promise,
    Error,
    console,
  };

  vm.runInNewContext(code, sandbox, { filename: routePath });
  return {
    handler16514: webpackRequire(16514),
    handler86139: webpackRequire(86139),
    timeoutDelays,
  };
}

test("compact_reader.js is static preloaded-JSON reader without network or storage access", () => {
  assert.doesNotMatch(COMPACT_READER_SOURCE, /\bfetch\s*\(/);
  assert.doesNotMatch(COMPACT_READER_SOURCE, /\bXMLHttpRequest\b/);
  assert.doesNotMatch(COMPACT_READER_SOURCE, /\bdocument\.cookie\b/);
  assert.doesNotMatch(COMPACT_READER_SOURCE, /\blocalStorage\b/);
  assert.doesNotMatch(COMPACT_READER_SOURCE, /\bsessionStorage\b/);
  assert.match(COMPACT_READER_SOURCE, /script\[type="application\/json"\]\[data-sjs\]/);
});

test("compact_reader.js extracts post payload, strips forbidden trees, preserves malformed counts, and removes duplicate markers", async () => {
  const sjs = {
    require: [
      [
        "Story",
        {
          post_id: "999999",
          __typename: "Story",
          attachments: [{ media: { id: "1324777519750771", __typename: "Photo" } }],
          feedback_target_with_context: {
            comet_ufi_summary_and_actions_renderer: { feedback: { reaction_count: { count: 9999 } } },
          },
        },
        {
          post_id: "1324777519750771",
          __typename: "Story",
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          actors: [{ id: "1001", url: "https://www.facebook.com/gpfansglobal", extra_secret: "drop" }],
          attached_story: {
            attachments: [{ media: { id: "1324777519750771", image: { uri: "https://evil.com/x.jpg" } } }],
          },
          comments: { should_be_excluded: true },
          attachments: [
            {
              media: {
                id: "1324777519750771",
                __typename: "Photo",
                image: { uri: "https://scontent.fcrk1-5.fbcdn.net/v/photo.jpg", width: 1080, height: 1350 },
                bad_host: { uri: "https://not-fbcdn.example/img.jpg", width: 100, height: 100 },
              },
            },
          ],
          feedback_target_with_context: {
            comet_ufi_summary_and_actions_renderer: {
              feedback: {
                reaction_count: { count: "malformed-count" },
                comment_rendering_instance: { comments: { total_count: 14 } },
              },
            },
          },
        },
      ],
    ],
  };

  const dom = makeSyntheticPostDom({ scripts: [sjs], existingPre: true });
  const { appended, existingNodes } = await runCompactReader({
    mode: "post",
    photoId: "1324777519750771",
    dom,
  });

  assert.equal(existingNodes[0].removed, true);
  assert.equal(appended.length, 1);
  assert.equal(appended[0].id, "studio-compact-reader-result");
  const parsed = JSON.parse(appended[0].textContent);
  assert.equal(parsed.payload.post_id, "1324777519750771");
  const storyNode = parsed.payload.story.find((item) => item.__typename === "Story");
  assert.ok(storyNode);
  assert.equal(storyNode.attachments[0].media.images.length, 1);
  assert.equal(
    storyNode.attachments[0].media.images[0].uri,
    "https://scontent.fcrk1-5.fbcdn.net/v/photo.jpg",
  );
  // Preserves malformed reaction count instead of coercing/inventing a number.
  assert.equal(
    storyNode.feedback_target_with_context.comet_ufi_summary_and_actions_renderer.feedback.reaction_count.count,
    "malformed-count",
  );
  assert.equal(storyNode.attached_story, undefined);
  assert.equal(storyNode.comments, undefined);
  // Foreign post_id 999999 must not leak into story.
  assert.equal(parsed.payload.story.some((item) => item.post_id === "999999"), false);
});

test("compact_reader.js extracts grid payload with viewer_image and bounds deep attachment traversal", async () => {
  // Deeply nested attachment (> MAX_ATTACHMENT_DEPTH) must remain bounded and terminate cleanly.
  let deepAttachment = { media: { id: "5551234", __typename: "Photo" } };
  for (let i = 0; i < 60; i += 1) {
    deepAttachment = { styles: { attachment: deepAttachment } };
  }
  const deepPost = {
    post_id: "5551234",
    __typename: "Story",
    attachments: [deepAttachment],
    feedback_target_with_context: {
      comet_ufi_summary_and_actions_renderer: { feedback: { reaction_count: { count: 1 } } },
    },
  };

  const gridScript = {
    __typename: "TimelineAppCollectionPhotosRenderer",
    collection: {
      pageItems: {
        edges: [
          {
            node: {
              node: {
                __typename: "Photo",
                id: "5551234",
                accessibility_caption: "Pit stop",
                viewer_image: {
                  uri: "https://scontent.fbog11-1.fbcdn.net/v/pit.jpg",
                  width: "bad-width",
                  height: 1200,
                },
              },
            },
          },
        ],
      },
    },
  };

  const dom = makeSyntheticPostDom({ scripts: [gridScript] });
  const { appended } = await runCompactReader({ mode: "grid", photoId: "", dom });
  assert.equal(appended.length, 1);
  const parsed = JSON.parse(appended[0].textContent);
  assert.equal(parsed.payload.length, 1);
  const photo = parsed.payload[0].collection.pageItems.edges[0].node.node;
  assert.equal(photo.id, "5551234");
  assert.equal(photo.viewer_image.width, "bad-width");

  // Missing/depth-bounded payload fails closed with error JSON.
  const deepDom = makeSyntheticPostDom({
    canonical: "https://www.facebook.com/gpfansglobal/posts/5551234",
    ogUrl: "https://www.facebook.com/gpfansglobal/posts/5551234",
    scripts: [deepPost],
  });
  const emptyRes = await runCompactReader({ mode: "post", photoId: "5551234", dom: deepDom });
  assert.deepEqual(JSON.parse(emptyRes.appended[0].textContent), {
    error: "Expected public Facebook payload not available",
  });
});

test("compact_jina.cjs validates Facebook post and grid URLs strictly", () => {
  const validPostUrls = [
    "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
    "https://facebook.com/MotoGP.Official/posts/99887766",
    "https://m.facebook.com/1000645901/posts/1234567890",
    "https://web.facebook.com/f1/posts/42",
  ];
  for (const url of validPostUrls) {
    const res = compactJina.validateCompactTarget(url, "facebook-compact-post");
    assert.equal(res.ok, true, `Expected valid post URL: ${url}`);
    assert.equal(res.mode, "post");
    assert.match(res.photoId, /^\d+$/);
  }

  const validGridUrls = [
    "https://www.facebook.com/gpfansglobal/photos",
    "https://www.facebook.com/gpfansglobal/photos?_cb=1a2b3c4d5e",
    "https://www.facebook.com/profile.php?id=100094901131361&sk=photos",
    "https://www.facebook.com/profile.php?id=100094901131361&sk=photos&_cb=deadbeef01",
    "https://www.facebook.com/people/GP-Fans/100094901131361/?sk=photos",
    "https://www.facebook.com/people/GP-Fans/100094901131361/?sk=photos&_cb=abcd1234",
  ];
  for (const url of validGridUrls) {
    const res = compactJina.validateCompactTarget(url, "facebook-compact-grid");
    assert.equal(res.ok, true, `Expected valid grid URL: ${url}`);
    assert.equal(res.mode, "grid");
    assert.equal(res.photoId, "");
  }

  const invalidCases = [
    ["https://evil.com/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://facebook.com.evil.com/gpfansglobal/posts/123", "facebook-compact-post"],
    ["http://www.facebook.com/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://user:pass@www.facebook.com/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://@www.facebook.com/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://www.facebook.com:443/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://www.facebook.com:8443/gpfansglobal/posts/123", "facebook-compact-post"],
    ["https://www.facebook.com/groups/123456/posts/123", "facebook-compact-post"],
    ["https://www.facebook.com/login/posts/123", "facebook-compact-post"],
    ["https://www.facebook.com/gpfansglobal/posts/notdigits", "facebook-compact-post"],
    ["https://www.facebook.com/gpfansglobal/posts/123?foo=bar", "facebook-compact-post"],
    ["https://www.facebook.com/gpfansglobal/posts/123#frag", "facebook-compact-post"],
    ["https://www.facebook.com/gpfansglobal/photos?extra=1", "facebook-compact-grid"],
    ["https://www.facebook.com/gpfansglobal/photos?_cb=bad;param", "facebook-compact-grid"],
    ["https://www.facebook.com/profile.php?id=abc&sk=photos", "facebook-compact-grid"],
    ["https://www.facebook.com/profile.php?id=123&sk=about", "facebook-compact-grid"],
    ["https://www.facebook.com/people/Name/notdigits/?sk=photos", "facebook-compact-grid"],
    ["https://www.facebook.com/gpfansglobal/posts/123", "markdown"],
  ];
  for (const [url, fmt] of invalidCases) {
    const res = compactJina.validateCompactTarget(url, fmt);
    assert.equal(res.ok, false, `Expected rejection for ${fmt} ${url}`);
  }
});

test("compact_jina.cjs builds static compact request ignoring any arbitrary caller script/selector fields", () => {
  const req = compactJina.buildCompactJinaRequest({
    url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
    format: "facebook-compact-post",
    apiKey: "jina_fake_key_123",
    injectPageScript: ["alert(1)"],
    targetSelector: "#evil",
  });
  assert.equal(req.ok, true);
  assert.equal(req.upstreamUrl, "https://r.jina.ai/");
  assert.equal(req.timeoutMs, 45000);
  assert.equal(req.fetchOptions.method, "POST");
  assert.deepEqual(req.fetchOptions.headers, {
    "Content-Type": "application/json",
    Accept: "application/json",
    "X-Respond-With": "html",
    "X-Target-Selector": "#studio-compact-reader-result",
    "X-Token-Budget": "30000",
    "X-Timeout": "35",
    Authorization: "Bearer jina_fake_key_123",
  });
  const body = JSON.parse(req.fetchOptions.body);
  assert.equal(body.url, "https://www.facebook.com/gpfansglobal/posts/1324777519750771");
  assert.equal(Array.isArray(body.injectPageScript), true);
  assert.equal(body.injectPageScript.length, 1);
  assert.match(body.injectPageScript[0], /const photoId = "1324777519750771";/);
  assert.match(body.injectPageScript[0], /const mode = "post";/);
  assert.doesNotMatch(body.injectPageScript[0], /alert\(1\)/);
  assert.doesNotMatch(body.injectPageScript[0], /__PHOTO_ID__/);
  assert.doesNotMatch(body.injectPageScript[0], /__MODE__/);
});

test("compact_jina.cjs validates token budget, markers, metrics, error markers, and key redaction", () => {
  const validPost = makeValidPostPayloadJson();
  const postEnvelope = JSON.stringify({
    code: 200,
    data: {
      html: `<html><body><pre id="studio-compact-reader-result">${JSON.stringify(validPost)}</pre></body></html>`,
      usage: { tokens: 4568 },
    },
  });
  const okPost = compactJina.parseCompactJinaResponse({
    rawText: postEnvelope,
    format: "facebook-compact-post",
    apiKey: "jina_secret",
  });
  assert.equal(okPost.ok, true);
  assert.equal(okPost.tokens, 4568);
  assert.equal(okPost.title, "GP Fans | Facebook");
  assert.match(okPost.html, /^<pre id="studio-compact-reader-result">.*<\/pre>$/);

  // Supports data.content and meta.usage.tokens + HTML-encoded entities.
  const validGrid = makeValidGridPayloadJson();
  const escapedGrid = JSON.stringify(validGrid).replace(/"/g, "&quot;");
  const gridEnvelope = JSON.stringify({
    code: 200,
    data: {
      content: `<pre id='studio-compact-reader-result'>${escapedGrid}</pre>`,
    },
    meta: { usage: { tokens: 30000 } },
  });
  const okGrid = compactJina.parseCompactJinaResponse({
    rawText: gridEnvelope,
    format: "facebook-compact-grid",
    apiKey: "jina_secret",
  });
  assert.equal(okGrid.ok, true);
  assert.equal(okGrid.tokens, 30000);

  // Error marker from compact_reader.js with valid 0..30000 usage.tokens is normalized safely.
  for (const validTokens of [0, 210, 30000]) {
    const errMarkerRes = compactJina.parseCompactJinaResponse({
      rawText: JSON.stringify({
        code: 200,
        data: {
          html: '<pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre>',
          usage: { tokens: validTokens },
        },
      }),
      format: "facebook-compact-post",
      apiKey: "jina_secret",
    });
    assert.equal(errMarkerRes.ok, true);
    assert.equal(errMarkerRes.isErrorMarker, true);
    assert.equal(errMarkerRes.tokens, validTokens);
    assert.equal(
      errMarkerRes.html,
      '<pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre>',
    );
  }

  // Reject over-budget, missing/non-integer tokens, raw HTML without marker, duplicate markers, missing metrics -> status 422 with fixed safe message.
  const rejections = [
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">${JSON.stringify(validPost)}</pre>`, usage: { tokens: 30001 } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">${JSON.stringify(validPost)}</pre>`, usage: { tokens: 12.5 } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">${JSON.stringify(validPost)}</pre>`, usage: { tokens: "4568" } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">${JSON.stringify(validPost)}</pre>` } }),
    JSON.stringify({ code: 200, data: { html: "<html><body>full facebook html without marker</body></html>", usage: { tokens: 1200 } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">{}</pre><pre id="studio-compact-reader-result">{}</pre>`, usage: { tokens: 100 } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">{}</pre>`, usage: { tokens: 100 } } }),
    JSON.stringify({ code: 200, data: { html: `<pre id="studio-compact-reader-result">{"error":"   "}</pre>`, usage: { tokens: 100 } } }),
    JSON.stringify({
      code: 200,
      data: {
        html: `<pre id="studio-compact-reader-result">${JSON.stringify({
          payload: { post_id: "123", story: [{ post_id: "123", attachments: [{ media: { id: "123" } }] }] },
        })}</pre>`,
        usage: { tokens: 100 },
      },
    }),
    "not json at all",
  ];
  for (const rawText of rejections) {
    const res = compactJina.parseCompactJinaResponse({
      rawText,
      format: "facebook-compact-post",
      apiKey: "jina_secret",
    });
    assert.equal(res.ok, false, `Expected failure for payload: ${rawText.slice(0, 80)}`);
    assert.equal(res.status, 422);
    assert.equal(res.error, compactJina.SAFE_UNUSABLE_MESSAGE);
    assert.doesNotMatch(
      res.error,
      /rate limit|quota|insufficient|balance|credit|overload|unavailable|exceeded|token|timeout|unauthorized|forbidden|payment|billing|capacity|exhausted|429|402|502|503/i,
    );
  }

  // In-body Jina 402 envelope with BOTH InsufficientBalanceError and Account balance not enough keeps both < 200 chars and redacts secret.
  const longPreamble = "p".repeat(220);
  const inBody402Both = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({
      code: 402,
      status: 40202,
      name: "InsufficientBalanceError",
      message: `${longPreamble} Bearer jina_secret_xyz`,
      readableMessage: "Account balance not enough to run request",
    }),
    format: "facebook-compact-post",
    apiKey: "jina_secret_xyz",
  });
  assert.equal(inBody402Both.ok, false);
  assert.equal(inBody402Both.status, 402);
  assert.doesNotMatch(inBody402Both.error, /jina_secret_xyz/);
  assert.match(inBody402Both.error.slice(0, 200), /InsufficientBalanceError/);
  assert.match(inBody402Both.error.slice(0, 200), /Account balance not enough/);

  // In-body Jina 402 envelope without balance phrases MUST NOT invent them.
  const inBody402Generic = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({ code: 402, message: "Payment required for jina_secret_xyz" }),
    format: "facebook-compact-post",
    apiKey: "jina_secret_xyz",
  });
  assert.equal(inBody402Generic.ok, false);
  assert.equal(inBody402Generic.status, 402);
  assert.doesNotMatch(inBody402Generic.error, /InsufficientBalanceError|Account balance not enough|jina_secret_xyz/);

  // In-body Jina 503 envelope propagates exact numeric status and safe redacted message.
  const inBody503 = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({ code: 503, message: "Upstream busy for key jina_secret_xyz" }),
    format: "facebook-compact-post",
    apiKey: "jina_secret_xyz",
  });
  assert.equal(inBody503.ok, false);
  assert.equal(inBody503.status, 503);
  assert.equal(inBody503.error, "Upstream busy for key <redacted>");

  // HTTP non-2xx formatter preserves both 402 phrases < 200 chars when present in JSON body and never invents them on plain text.
  const http402Formatted = compactJina.formatUpstreamHttpError({
    status: 402,
    rawText: JSON.stringify({
      code: 402,
      name: "InsufficientBalanceError",
      message: `${longPreamble} jina_secret_xyz`,
      readableMessage: "Account balance not enough",
    }),
    apiKey: "jina_secret_xyz",
  });
  assert.match(http402Formatted.slice(0, 200), /InsufficientBalanceError/);
  assert.match(http402Formatted.slice(0, 200), /Account balance not enough/);
  assert.doesNotMatch(http402Formatted, /jina_secret_xyz/);
  const http402Plain = compactJina.formatUpstreamHttpError({
    status: 402,
    rawText: "Payment Required Bearer jina_secret_xyz",
    apiKey: "jina_secret_xyz",
  });
  assert.equal(http402Plain, "Payment Required Bearer <redacted>");

  assert.equal(
    compactJina.sanitizeError("Failed Bearer jina_secret_xyz with jina_secret_xyz", "jina_secret_xyz"),
    "Failed Bearer <redacted> with <redacted>",
  );
  assert.equal(
    compactJina.sanitizeError("Proxy failed at https://user:pass@proxy.example.com:8080/path", "k"),
    "Proxy failed at https://<redacted>@proxy.example.com:8080/path",
  );
});

test("compact_jina.cjs resolves relay/proxy configs and fails closed when configured pool did not resolve", async () => {
  assert.deepEqual(compactJina.resolveCompactProxyConfig(undefined), { ok: true, proxyConfig: null });
  assert.deepEqual(compactJina.resolveCompactProxyConfig(null), { ok: true, proxyConfig: null });

  const resolvedRelay = compactJina.resolveCompactProxyConfig({
    connectionProxyEnabled: false,
    connectionProxyUrl: "",
    connectionNoProxy: "",
    connectionProxyPoolId: "pool-vercel-1",
    vercelRelayUrl: "https://relay-1.example.vercel.app/api/relay",
    strictProxy: false,
  });
  assert.equal(resolvedRelay.ok, true);
  assert.deepEqual(resolvedRelay.proxyConfig, {
    connectionProxyEnabled: false,
    connectionProxyUrl: "",
    connectionNoProxy: "",
    vercelRelayUrl: "https://relay-1.example.vercel.app/api/relay",
    proxyPoolId: "pool-vercel-1",
    connectionProxyPoolId: "pool-vercel-1",
    strictProxy: false,
  });

  // __none__ sentinel with no proxy is allowed as direct/none.
  const nonePool = compactJina.resolveCompactProxyConfig({
    connectionProxyPoolId: "__none__",
    vercelRelayUrl: "",
    connectionProxyEnabled: false,
    strictProxy: false,
  });
  assert.equal(nonePool.ok, true);

  // Configured pool that failed to resolve to vercelRelayUrl or connectionProxyUrl MUST fail closed even when strictProxy is false.
  const unresolvedPool = compactJina.resolveCompactProxyConfig({
    connectionProxyPoolId: "pool-vercel-missing",
    vercelRelayUrl: "",
    connectionProxyEnabled: false,
    connectionProxyUrl: "",
    strictProxy: false,
  });
  assert.equal(unresolvedPool.ok, false);

  const strictUnresolved = compactJina.resolveCompactProxyConfig({
    vercelRelayUrl: "",
    connectionProxyEnabled: false,
    strictProxy: true,
  });
  assert.equal(strictUnresolved.ok, false);

  const badRelayScheme = compactJina.resolveCompactProxyConfig({
    connectionProxyPoolId: "pool-1",
    vercelRelayUrl: "javascript:alert(1)",
  });
  assert.equal(badRelayScheme.ok, false);

  const enabledMissingUrl = compactJina.resolveCompactProxyConfig({
    connectionProxyEnabled: true,
    connectionProxyUrl: "",
  });
  assert.equal(enabledMissingUrl.ok, false);

  // executeCompactFetch forwards proxyConfig, cleans headers, attaches AbortSignal, and handles timeout/errors.
  let captured = null;
  const okExec = await compactJina.executeCompactFetch({
    proxyAwareFetch: async (url, opts, proxyConfig) => {
      captured = { url, opts, proxyConfig };
      return new Response("{}", { status: 200 });
    },
    upstreamUrl: "https://r.jina.ai/",
    fetchOptions: {
      method: "POST",
      headers: { Authorization: "Bearer jina_key\u2603", "X-Test": "ok" },
      body: "{}",
    },
    timeoutMs: 45000,
    proxyConfig: resolvedRelay.proxyConfig,
    apiKey: "jina_key",
  });
  assert.equal(okExec.ok, true);
  assert.equal(captured.url, "https://r.jina.ai/");
  assert.equal(captured.opts.headers.Authorization, "Bearer jina_key");
  assert.ok(captured.opts.signal instanceof AbortSignal);
  assert.deepEqual(captured.proxyConfig, resolvedRelay.proxyConfig);

  const timeoutExec = await compactJina.executeCompactFetch({
    proxyAwareFetch: async () => {
      const err = new Error("aborted");
      err.name = "AbortError";
      throw err;
    },
    upstreamUrl: "https://r.jina.ai/",
    fetchOptions: { method: "POST", headers: {} },
    timeoutMs: 100,
    proxyConfig: resolvedRelay.proxyConfig,
    apiKey: "jina_key",
  });
  assert.equal(timeoutExec.ok, false);
  assert.equal(timeoutExec.timeout, true);

  // Verify real timer aborts AbortSignal when timeoutMs elapses.
  const realAbortExec = await compactJina.executeCompactFetch({
    proxyAwareFetch: (_url, opts) =>
      new Promise((_resolve, reject) => {
        opts.signal.addEventListener("abort", () => {
          const err = new Error("timed out");
          err.name = "AbortError";
          reject(err);
        });
      }),
    upstreamUrl: "https://r.jina.ai/",
    fetchOptions: { method: "POST", headers: {} },
    timeoutMs: 25,
    proxyConfig: resolvedRelay.proxyConfig,
    apiKey: "jina_key",
  });
  assert.equal(realAbortExec.ok, false);
  assert.equal(realAbortExec.timeout, true);
});

test("real route.js fixture vs patched route.js end-to-end (formats, proxyAwareFetch relay, 402 rotation, ordinary Jina, invalid payloads)", async (t) => {
  if (!fs.existsSync(FIXTURE_ROUTE)) {
    t.skip("Requires local fixture .notes/router-fixture/route.js");
    return;
  }
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "router-patch-test-"));
  try {
    const origCopy = path.join(tmpDir, "route.orig.js");
    const patchedCopy = path.join(tmpDir, "route.js");
    fs.copyFileSync(FIXTURE_ROUTE, origCopy);

    execFileSync(
      "python3",
      [PATCH_SCRIPT, "--target", origCopy, "--output", patchedCopy, "--copy-helpers"],
      { encoding: "utf8" },
    );

    // node --check on patched route.js and helpers.
    execFileSync("node", ["--check", patchedCopy]);
    execFileSync("node", ["--check", path.join(tmpDir, "compact_jina.cjs")]);
    execFileSync("node", ["--check", path.join(tmpDir, "compact_reader.js")]);

    // 1. Original unpatched fixture MUST reject special compact formats before making any fetch call.
    let origFetchCalls = 0;
    const origVm = loadRouteBundleInVm(origCopy, {
      fetchMock: async () => {
        origFetchCalls += 1;
        return new Response("unexpected", { status: 200 });
      },
    });
    const origReq = new Request("http://localhost/api/v1/web/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
        provider: "jina-reader",
        format: "facebook-compact-post",
      }),
    });
    const origRes = await origVm.handler86139.P(origReq);
    assert.equal(origRes.status, 400);
    assert.equal(origFetchCalls, 0);

    // 2. Patched route.js: compact calls route via proxyAwareFetch with selected account relay config; ordinary calls use global fetch.
    const globalCalls = [];
    const relayCalls = [];
    const accounts = [
      {
        connectionId: "acct-1",
        connectionName: "Jina 01",
        apiKey: "jina_key_account_1",
        providerSpecificData: {
          connectionProxyEnabled: false,
          connectionProxyUrl: "",
          connectionNoProxy: "",
          connectionProxyPoolId: "pool-vercel-1",
          vercelRelayUrl: "https://relay1.example.vercel.app/api/relay",
          strictProxy: true,
        },
      },
      {
        connectionId: "acct-2",
        connectionName: "Jina 02",
        apiKey: "jina_key_account_2",
        providerSpecificData: {
          connectionProxyEnabled: false,
          connectionProxyUrl: "",
          connectionNoProxy: "",
          connectionProxyPoolId: "pool-cf-2",
          vercelRelayUrl: "https://relay2.example.workers.dev/relay",
          strictProxy: false,
        },
      },
    ];
    let modeBehavior = "normal-compact";

    const handleUpstream = async (url, options, proxyConfig, sink) => {
      sink.push({ url, options, proxyConfig });
      if (modeBehavior === "ordinary") {
        return new Response("Title: Example Page\n\n# Heading\nHello", { status: 200 });
      }
      if (modeBehavior === "402-then-ok") {
        if (options.headers.Authorization === "Bearer jina_key_account_1") {
          return new Response("Insufficient balance for key jina_key_account_1", { status: 402 });
        }
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidPostPayloadJson())}</pre>`,
              usage: { tokens: 4321 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "inbody-402-then-ok") {
        if (options.headers.Authorization === "Bearer jina_key_account_1") {
          return new Response(
            JSON.stringify({
              code: 402,
              status: 40202,
              name: "InsufficientBalanceError",
              message: `${"x".repeat(210)} jina_key_account_1`,
              readableMessage: "Account balance not enough to run request",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidPostPayloadJson())}</pre>`,
              usage: { tokens: 2345 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "inbody-503-then-ok") {
        if (options.headers.Authorization === "Bearer jina_key_account_1") {
          return new Response(
            JSON.stringify({ code: 503, message: "Upstream temporarily overloaded" }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidPostPayloadJson())}</pre>`,
              usage: { tokens: 2222 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "all-402") {
        return new Response("Payment Required Bearer jina_key_account_1", { status: 402 });
      }
      if (modeBehavior === "over-budget") {
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidPostPayloadJson())}</pre>`,
              usage: { tokens: 40000 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "malformed-json") {
        return new Response("<html>not json</html>", { status: 200 });
      }
      if (modeBehavior === "missing-marker") {
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: "<html><body><div>No marker</div></body></html>",
              usage: { tokens: 900 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "missing-usage") {
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidPostPayloadJson())}</pre>`,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "error-marker-200") {
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: '<pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre>',
              usage: { tokens: 321 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (modeBehavior === "grid-ok") {
        return new Response(
          JSON.stringify({
            code: 200,
            data: {
              html: `<pre id="studio-compact-reader-result">${JSON.stringify(makeValidGridPayloadJson())}</pre>`,
              usage: { tokens: 3200 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected test mode: ${modeBehavior}`);
    };

    const vkCalls = [];
    const patchedVm = loadRouteBundleInVm(patchedCopy, {
      accountHooks: {
        c1: async (_provider, triedSet) => {
          const next = accounts.find((a) => !triedSet.has(a.connectionId));
          return next || null;
        },
        checkAndRefreshToken: async (_provider, acct) => ({
          apiKey: acct.apiKey,
          providerSpecificData: acct.providerSpecificData,
        }),
        vk: async (id, status, error) => {
          const shouldFallback =
            status === 401 || status === 402 || status === 403 || status === 429 || status >= 500;
          vkCalls.push({ id, status, error, shouldFallback });
          return { shouldFallback };
        },
      },
      fetchMock: async (url, options) => handleUpstream(url, options, null, globalCalls),
      proxyAwareFetchMock: async (url, options, proxyConfig) => handleUpstream(url, options, proxyConfig, relayCalls),
    });

    // Invalid URL rejected with 400 and 0 upstream fetches.
    const badUrlRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://user@www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(badUrlRes.status, 400);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 0);

    // Unsupported compact variant or compact format on another provider still rejected with 400.
    const badFmtRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-unknown",
        }),
      }),
    );
    assert.equal(badFmtRes.status, 400);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 0);

    const wrongProviderRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "firecrawl",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(wrongProviderRes.status, 400);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 0);

    // Ordinary markdown format MUST remain on global fetch (never proxyAwareFetch) with exact original headers & body.
    modeBehavior = "ordinary";
    const mdRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://example.com/article",
          provider: "jina-reader",
          format: "markdown",
        }),
      }),
    );
    assert.equal(mdRes.status, 200);
    assert.equal(globalCalls.length, 1);
    assert.equal(relayCalls.length, 0);
    assert.equal(globalCalls[0].url, "https://r.jina.ai/");
    assert.deepStrictEqual({ ...globalCalls[0].options.headers }, {
      "content-type": "application/json",
      "x-respond-with": "markdown",
      authorization: "Bearer jina_key_account_1",
    });
    assert.equal(patchedVm.timeoutDelays.at(-1), 30000);
    assert.equal(globalCalls[0].options.body, JSON.stringify({ url: "https://example.com/article" }));
    const mdJson = await mdRes.json();
    assert.equal(mdJson.title, "Example Page");
    assert.equal(mdJson.content.format, "markdown");
    assert.equal(mdJson.usage.tokens, undefined);

    // 402 rotation across accounts via proxyAwareFetch (0 global fetch calls!), verifying exact per-account relay config and ignoring caller-supplied relay fields.
    globalCalls.length = 0;
    relayCalls.length = 0;
    modeBehavior = "402-then-ok";
    const postRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
          vercelRelayUrl: "https://attacker.example/relay",
          providerSpecificData: { vercelRelayUrl: "https://attacker.example/relay" },
        }),
      }),
    );
    assert.equal(postRes.status, 200);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 2);
    assert.equal(relayCalls[0].options.headers.Authorization, "Bearer jina_key_account_1");
    assert.equal(relayCalls[0].proxyConfig.vercelRelayUrl, "https://relay1.example.vercel.app/api/relay");
    assert.equal(relayCalls[0].proxyConfig.proxyPoolId, "pool-vercel-1");
    assert.equal(relayCalls[0].proxyConfig.connectionProxyPoolId, "pool-vercel-1");
    assert.equal(relayCalls[0].proxyConfig.strictProxy, true);
    assert.equal(relayCalls[1].options.headers.Authorization, "Bearer jina_key_account_2");
    assert.equal(relayCalls[1].proxyConfig.vercelRelayUrl, "https://relay2.example.workers.dev/relay");
    assert.equal(relayCalls[1].proxyConfig.proxyPoolId, "pool-cf-2");
    assert.equal(relayCalls[1].proxyConfig.strictProxy, false);
    assert.ok(relayCalls[0].options.signal instanceof AbortSignal);
    assert.ok(relayCalls[1].options.signal instanceof AbortSignal);
    assert.equal(require(path.join(tmpDir, "compact_jina.cjs")).TRANSPORT_TIMEOUT_MS, 45000);
    const postJson = await postRes.json();
    assert.equal(postJson.provider, "jina-reader");
    assert.equal(postJson.content.format, "facebook-compact-post");
    assert.equal(postJson.usage.tokens, 4321);
    assert.equal(postJson.usage.fetch_cost_usd, 0.001);
    assert.match(postJson.content.text, /^<pre id="studio-compact-reader-result">/);

    // In-body Jina 402 envelope triggers fallback rotation and keeps both 402 phrases < 200 chars without key leak.
    globalCalls.length = 0;
    relayCalls.length = 0;
    vkCalls.length = 0;
    modeBehavior = "inbody-402-then-ok";
    const inBody402Res = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(inBody402Res.status, 200);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 2);
    assert.equal(vkCalls.length, 1);
    assert.equal(vkCalls[0].status, 402);
    assert.equal(vkCalls[0].shouldFallback, true);
    assert.match(vkCalls[0].error.slice(0, 200), /InsufficientBalanceError/);
    assert.match(vkCalls[0].error.slice(0, 200), /Account balance not enough/);
    assert.doesNotMatch(vkCalls[0].error, /jina_key_account_/);

    // In-body Jina 503 envelope triggers fallback rotation via realistic vk (>=500).
    globalCalls.length = 0;
    relayCalls.length = 0;
    vkCalls.length = 0;
    modeBehavior = "inbody-503-then-ok";
    const inBody503Res = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(inBody503Res.status, 200);
    assert.equal(relayCalls.length, 2);
    assert.equal(vkCalls.length, 1);
    assert.equal(vkCalls[0].status, 503);
    assert.equal(vkCalls[0].shouldFallback, true);

    // All accounts 402 -> returns 402 without leaking keys or retrying full HTML.
    globalCalls.length = 0;
    relayCalls.length = 0;
    vkCalls.length = 0;
    modeBehavior = "all-402";
    const all402Res = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(all402Res.status, 402);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 2);
    assert.equal(vkCalls.length, 2);
    const all402Text = await all402Res.text();
    assert.doesNotMatch(all402Text, /jina_key_account_/);

    // Over budget, malformed JSON, missing marker, and missing usage -> request-scoped 422 with ZERO account cycling.
    for (const invalidMode of ["over-budget", "malformed-json", "missing-marker", "missing-usage"]) {
      globalCalls.length = 0;
      relayCalls.length = 0;
      vkCalls.length = 0;
      modeBehavior = invalidMode;
      const invalidRes = await patchedVm.handler86139.P(
        new Request("http://localhost/api/v1/web/fetch", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
            provider: "jina-reader",
            format: "facebook-compact-post",
          }),
        }),
      );
      assert.equal(invalidRes.status, 422, `Expected 422 for ${invalidMode}`);
      assert.equal(globalCalls.length, 0);
      assert.equal(relayCalls.length, 1, `Expected no account cycling for ${invalidMode}`);
      assert.equal(vkCalls.length, 1);
      assert.equal(vkCalls[0].status, 422);
      assert.equal(vkCalls[0].shouldFallback, false);
      const invalidBody = await invalidRes.json();
      assert.equal(invalidBody.error, compactJina.SAFE_UNUSABLE_MESSAGE);
    }

    // Valid 0..30000 usage with explicit compact error marker returns 200 (no key cycling) so Studio decoder fails closed.
    globalCalls.length = 0;
    relayCalls.length = 0;
    vkCalls.length = 0;
    modeBehavior = "error-marker-200";
    const errMarkerVmRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(errMarkerVmRes.status, 200);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 1);
    assert.equal(vkCalls.length, 0);
    const errMarkerVmJson = await errMarkerVmRes.json();
    assert.equal(errMarkerVmJson.usage.tokens, 321);
    assert.equal(
      errMarkerVmJson.content.text,
      '<pre id="studio-compact-reader-result">{"error":"Expected public Facebook payload not available"}</pre>',
    );

    // Valid grid mode via proxyAwareFetch.
    globalCalls.length = 0;
    relayCalls.length = 0;
    modeBehavior = "grid-ok";
    const gridRes = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/photos?_cb=abc123",
          provider: "jina-reader",
          format: "facebook-compact-grid",
        }),
      }),
    );
    assert.equal(gridRes.status, 200);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 1);
    assert.equal(relayCalls[0].proxyConfig.vercelRelayUrl, "https://relay1.example.vercel.app/api/relay");
    const gridJson = await gridRes.json();
    assert.equal(gridJson.content.format, "facebook-compact-grid");
    assert.equal(gridJson.usage.tokens, 3200);

    // Configured proxyPool whose resolution failed (vercelRelayUrl empty, strictProxy false) MUST fail closed with zero transport calls!
    const brokenGlobalCalls = [];
    const brokenRelayCalls = [];
    const brokenVm = loadRouteBundleInVm(patchedCopy, {
      accountHooks: {
        c1: async (_provider, triedSet) =>
          triedSet.has("acct-broken")
            ? null
            : {
                connectionId: "acct-broken",
                connectionName: "Jina Broken Relay",
                apiKey: "jina_key_broken",
                providerSpecificData: {
                  connectionProxyEnabled: false,
                  connectionProxyUrl: "",
                  connectionNoProxy: "",
                  connectionProxyPoolId: "pool-broken-1",
                  vercelRelayUrl: "",
                  strictProxy: false,
                },
              },
        checkAndRefreshToken: async (_p, acct) => ({
          apiKey: acct.apiKey,
          providerSpecificData: acct.providerSpecificData,
        }),
        vk: async () => ({ shouldFallback: false }),
      },
      fetchMock: async (url, opts) => {
        brokenGlobalCalls.push({ url, opts });
        return new Response("unexpected direct", { status: 200 });
      },
      proxyAwareFetchMock: async (url, opts, cfg) => {
        brokenRelayCalls.push({ url, opts, cfg });
        return new Response("unexpected relay", { status: 200 });
      },
    });
    const brokenRes = await brokenVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
          provider: "jina-reader",
          format: "facebook-compact-post",
        }),
      }),
    );
    assert.equal(brokenRes.status, 502);
    assert.equal(brokenGlobalCalls.length, 0);
    assert.equal(brokenRelayCalls.length, 0);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("compact_jina.cjs exports pinterest-image-grid and validates board and pin search URLs strictly", () => {
  assert.equal(compactJina.PINTEREST_GRID_FORMAT, "pinterest-image-grid");
  assert.equal(compactJina.COMPACT_FORMATS.has("pinterest-image-grid"), true);
  assert.equal(compactJina.isCompactFormat("pinterest-image-grid"), true);
  assert.equal(compactJina.isCompactFormat("facebook-compact-post"), true);
  assert.equal(compactJina.isCompactFormat("facebook-compact-grid"), true);

  const validPinterestUrls = [
    "https://www.pinterest.com/f1fan/f1-cars/",
    "https://pinterest.com/f1fan/f1-cars",
    "https://id.pinterest.com/motogp_official/bike-photos/",
    "https://br.pinterest.com/adamgawliczek3/ferrari-mistrzowskie-zespo%C5%82y-f1/",
    "https://www.pinterest.com/user/café-board/",
    "https://www.pinterest.com/search/pins/?q=motogp",
    "https://pinterest.com/search/pins?q=f1%202026",
    "https://uk.pinterest.com/search/pins/?q=senna",
  ];
  for (const url of validPinterestUrls) {
    const res = compactJina.validateCompactTarget(url, compactJina.PINTEREST_GRID_FORMAT);
    assert.equal(res.ok, true, `Expected valid Pinterest URL: ${url}`);
    assert.deepEqual(res, {
      ok: true,
      mode: "pinterest-grid",
      photoId: "",
      url,
    });
  }

  const invalidPinterestUrls = [
    "",
    null,
    "http://www.pinterest.com/f1fan/f1-cars/",
    "https://evilpinterest.com/f1fan/f1-cars/",
    "https://pinterest.com.evil.com/f1fan/f1-cars/",
    "https://i.pinimg.com/236x/e7/9c/91/e79c91.jpg",
    "https://user:pass@www.pinterest.com/f1fan/f1-cars/",
    "https://@www.pinterest.com/f1fan/f1-cars/",
    "https://www.pinterest.com:443/f1fan/f1-cars/",
    "https://www.pinterest.com:8443/f1fan/f1-cars/",
    "https://www.pinterest.com/f1fan/f1-cars/#top",
    "https://www.pinterest.com/f1fan/f1-cars/#",
    "https://www.pinterest.com/search/pins/?q=f1#frag",
    "https://www.pinterest.com/f1fan/f1 cars/",
    "https://www.pinterest.com/f1fan/f1-cars/\n",
    "https://www.pinterest.com/f1fan/f1-cars/\x00",
    "https://www.pinterest.com/search/pins/",
    "https://www.pinterest.com/search/pins/?q=",
    "https://www.pinterest.com/search/pins/?q=%20%20",
    "https://www.pinterest.com/search/pins/?q=f1&rs=typed",
    "https://www.pinterest.com/search/pins/?q=f1&q=motogp",
    "https://www.pinterest.com/search/pins/?other=1",
    "https://www.pinterest.com/",
    "https://www.pinterest.com/f1fan/",
    "https://www.pinterest.com/f1fan/f1-cars/extra/",
    "https://www.pinterest.com/f1fan/f1-cars/?foo=bar",
    "https://www.pinterest.com/f1fan/f1-cars/?",
    "https://www.pinterest.com/pin/123456/",
    "https://www.pinterest.com/PIN/123456/",
    "https://www.pinterest.com/%70in/123456/",
    "https://www.pinterest.com/search/boards/",
    "https://www.pinterest.com/ideas/formula-1/",
    "https://www.pinterest.com/today/best/",
    "https://www.pinterest.com/login/auth/",
    "https://www.pinterest.com/settings/profile/",
    "https://www.pinterest.com/./f1-cars/",
    "https://www.pinterest.com/f1fan/../other/",
    "https://www.pinterest.com/f1fan/..",
    "https://www.pinterest.com/f1fan/%2e%2e/",
    "https://www.pinterest.com/f1fan//f1-cars/",
  ];
  for (const url of invalidPinterestUrls) {
    const res = compactJina.validateCompactTarget(url, compactJina.PINTEREST_GRID_FORMAT);
    assert.equal(res.ok, false, `Expected rejection for ${String(url)}`);
    assert.equal(res.error, "Compact Pinterest URL must be a board or a pin search");
    assert.doesNotMatch(res.error, /Facebook/i);
  }
});

test("compact_jina.cjs builds pinterest-image-grid request without injectPageScript and keeps Facebook formats unchanged", () => {
  const boardUrl = "https://www.pinterest.com/f1fan/f1-cars/";
  const reqWithKey = compactJina.buildCompactJinaRequest({
    url: boardUrl,
    format: compactJina.PINTEREST_GRID_FORMAT,
    apiKey: "jina_pinterest_key",
    injectPageScript: ["should-be-ignored"],
  });
  assert.equal(reqWithKey.ok, true);
  assert.equal(reqWithKey.upstreamUrl, "https://r.jina.ai/");
  assert.equal(reqWithKey.timeoutMs, 45000);
  assert.equal(reqWithKey.mode, "pinterest-grid");
  assert.equal(reqWithKey.photoId, "");
  assert.equal(reqWithKey.fetchOptions.method, "POST");
  assert.deepEqual(reqWithKey.fetchOptions.headers, {
    "Content-Type": "application/json",
    Accept: "application/json",
    "X-Respond-With": "markdown",
    "X-Target-Selector": "img[src*='pinimg.com']",
    "X-Token-Budget": "30000",
    "X-Timeout": "35",
    Authorization: "Bearer jina_pinterest_key",
  });
  const bodyWithKey = JSON.parse(reqWithKey.fetchOptions.body);
  assert.deepEqual(bodyWithKey, { url: boardUrl });
  assert.equal(Object.hasOwn(bodyWithKey, "injectPageScript"), false);

  const reqNoKey = compactJina.buildCompactJinaRequest({
    url: "https://www.pinterest.com/search/pins/?q=motogp",
    format: compactJina.PINTEREST_GRID_FORMAT,
  });
  assert.equal(reqNoKey.ok, true);
  assert.equal(Object.hasOwn(reqNoKey.fetchOptions.headers, "Authorization"), false);
  assert.deepEqual(JSON.parse(reqNoKey.fetchOptions.body), {
    url: "https://www.pinterest.com/search/pins/?q=motogp",
  });

  // Both Facebook formats retain exact original request format.
  const fbPostReq = compactJina.buildCompactJinaRequest({
    url: "https://www.facebook.com/gpfansglobal/posts/1324777519750771",
    format: compactJina.COMPACT_POST_FORMAT,
    apiKey: "jina_fb_key",
  });
  assert.equal(fbPostReq.ok, true);
  assert.equal(fbPostReq.mode, "post");
  assert.equal(fbPostReq.fetchOptions.headers["X-Respond-With"], "html");
  assert.equal(fbPostReq.fetchOptions.headers["X-Target-Selector"], "#studio-compact-reader-result");
  assert.equal(Array.isArray(JSON.parse(fbPostReq.fetchOptions.body).injectPageScript), true);

  const fbGridReq = compactJina.buildCompactJinaRequest({
    url: "https://www.facebook.com/gpfansglobal/photos",
    format: compactJina.COMPACT_GRID_FORMAT,
    apiKey: "jina_fb_key",
  });
  assert.equal(fbGridReq.ok, true);
  assert.equal(fbGridReq.mode, "grid");
  assert.equal(fbGridReq.fetchOptions.headers["X-Respond-With"], "html");
  assert.equal(fbGridReq.fetchOptions.headers["X-Target-Selector"], "#studio-compact-reader-result");
  assert.equal(Array.isArray(JSON.parse(fbGridReq.fetchOptions.body).injectPageScript), true);
});

test("compact_jina.cjs parses pinterest-image-grid responses, rejects unusable/over-budget/422/402, redacts keys, and passes relay config", async () => {
  const sampleMarkdown =
    "![Image 1: Manuel Kuski](https://i.pinimg.com/75x75_RS/2a/ce/4d/2ace4d1d0b278ed4c39070892ccde912.jpg)" +
    "![Image 2: Pin](https://i.pinimg.com/236x/e7/9c/91/e79c912ad53b22e9ad1c6bd116cf4dec.jpg)";
  const okRes = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({
      code: 200,
      status: 20000,
      data: {
        title: "  F1 Cars | Pinterest  ",
        content: sampleMarkdown,
        usage: { tokens: 985 },
      },
    }),
    format: compactJina.PINTEREST_GRID_FORMAT,
    apiKey: "jina_pin_secret",
  });
  assert.deepEqual(okRes, {
    ok: true,
    tokens: 985,
    title: "F1 Cars | Pinterest",
    html: sampleMarkdown,
  });

  // Blank title becomes null.
  const blankTitleRes = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({
      code: 200,
      data: {
        title: "   ",
        content: "![Pin](https://i.pinimg.com/236x/e7/9c/91/e79c91.jpg)",
        usage: { tokens: 400 },
      },
    }),
    format: compactJina.PINTEREST_GRID_FORMAT,
  });
  assert.equal(blankTitleRes.ok, true);
  assert.equal(blankTitleRes.title, null);

  // Live 422 no-match envelope preserves 422 status and upstream message without Facebook text.
  const noMatchEnvelope = JSON.stringify({
    data: null,
    code: 422,
    name: "AssertionFailureError",
    status: 42206,
    message: "No content available for URL https://www.pinterest.com/f1fan/f1-cars/ with target selector img[src*='pinimg.com'] bearer jina_pin_secret",
  });
  const noMatchRes = compactJina.parseCompactJinaResponse({
    rawText: noMatchEnvelope,
    format: compactJina.PINTEREST_GRID_FORMAT,
    apiKey: "jina_pin_secret",
  });
  assert.equal(noMatchRes.ok, false);
  assert.equal(noMatchRes.status, 422);
  assert.match(noMatchRes.error, /AssertionFailureError/);
  assert.match(noMatchRes.error, /No content available/);
  assert.doesNotMatch(noMatchRes.error, /jina_pin_secret/);
  assert.doesNotMatch(noMatchRes.error, /Facebook/i);

  // Unusable / no-image / over-budget payloads fail closed with 422 and Pinterest-only message.
  const overChars = `![Pin](https://i.pinimg.com/236x/a.jpg)${"x".repeat(512 * 1024)}`;
  const invalidPayloads = [
    "",
    "not-json",
    JSON.stringify({ code: 200, data: { title: "Empty", content: "", usage: { tokens: 10 } } }),
    JSON.stringify({ code: 200, data: { title: "Text only", content: "Just plain text without images", usage: { tokens: 50 } } }),
    JSON.stringify({ code: 200, data: { title: "Wrong host", content: "![Pin](https://example.com/a.jpg)", usage: { tokens: 50 } } }),
    JSON.stringify({ code: 200, data: { title: "Bare URL", content: "https://i.pinimg.com/236x/a.jpg", usage: { tokens: 50 } } }),
    JSON.stringify({ code: 200, data: { title: "HTML only", html: sampleMarkdown, usage: { tokens: 50 } } }),
    JSON.stringify({ code: 200, data: { title: "Too big", content: overChars, usage: { tokens: 50 } } }),
    JSON.stringify({ code: 200, data: { title: "Over budget", content: sampleMarkdown, usage: { tokens: 30001 } } }),
    JSON.stringify({ code: 200, data: { title: "No tokens", content: sampleMarkdown } }),
    JSON.stringify({ code: 200, data: null, usage: { tokens: 50 } }),
  ];
  for (const rawText of invalidPayloads) {
    const res = compactJina.parseCompactJinaResponse({
      rawText,
      format: compactJina.PINTEREST_GRID_FORMAT,
      apiKey: "jina_pin_secret",
    });
    assert.equal(res.ok, false, `Expected failure for payload: ${rawText.slice(0, 80)}`);
    assert.equal(res.status, 422);
    assert.equal(res.error, "Compact Pinterest response unusable");
    assert.doesNotMatch(res.error, /Facebook/i);
  }

  // 402 envelope keeps balance phrases in first 200 chars, redacts key, and never includes Facebook text.
  const longPreamble = "p".repeat(220);
  const env402 = compactJina.parseCompactJinaResponse({
    rawText: JSON.stringify({
      code: 402,
      status: 40202,
      name: "InsufficientBalanceError",
      message: `${longPreamble} Bearer jina_pin_secret`,
      readableMessage: "Account balance not enough to run request",
    }),
    format: compactJina.PINTEREST_GRID_FORMAT,
    apiKey: "jina_pin_secret",
  });
  assert.equal(env402.ok, false);
  assert.equal(env402.status, 402);
  assert.match(env402.error.slice(0, 200), /InsufficientBalanceError/);
  assert.match(env402.error.slice(0, 200), /Account balance not enough/);
  assert.doesNotMatch(env402.error, /jina_pin_secret/);
  assert.doesNotMatch(env402.error, /Facebook/i);

  // Relay config is still resolved and forwarded via executeCompactFetch.
  const built = compactJina.buildCompactJinaRequest({
    url: "https://www.pinterest.com/f1fan/f1-cars/",
    format: compactJina.PINTEREST_GRID_FORMAT,
    apiKey: "jina_pin_secret",
  });
  const relayResolved = compactJina.resolveCompactProxyConfig({
    connectionProxyPoolId: "pool-cf-1",
    vercelRelayUrl: "https://relay.example.workers.dev/relay",
    strictProxy: true,
  });
  assert.equal(relayResolved.ok, true);
  let captured = null;
  const fetchRes = await compactJina.executeCompactFetch({
    proxyAwareFetch: async (url, opts, proxyConfig) => {
      captured = { url, opts, proxyConfig };
      return new Response("{}", { status: 200 });
    },
    upstreamUrl: built.upstreamUrl,
    fetchOptions: built.fetchOptions,
    timeoutMs: built.timeoutMs,
    proxyConfig: relayResolved.proxyConfig,
    apiKey: "jina_pin_secret",
  });
  assert.equal(fetchRes.ok, true);
  assert.equal(captured.url, "https://r.jina.ai/");
  assert.deepEqual(captured.proxyConfig, relayResolved.proxyConfig);
  assert.equal(captured.opts.headers["X-Target-Selector"], "img[src*='pinimg.com']");
  assert.equal(captured.opts.headers["X-Respond-With"], "markdown");

  // Facebook parse responses remain untouched.
  const fbBad = compactJina.parseCompactJinaResponse({
    rawText: "not json",
    format: compactJina.COMPACT_POST_FORMAT,
    apiKey: "jina_fb_secret",
  });
  assert.equal(fbBad.ok, false);
  assert.equal(fbBad.status, 422);
  assert.equal(fbBad.error, "Compact Facebook response unusable");
});

test("real route.js fixture routes pinterest-image-grid via proxyAwareFetch", async (t) => {
  if (!fs.existsSync(FIXTURE_ROUTE)) {
    t.skip("Requires local fixture .notes/router-fixture/route.js");
    return;
  }
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "router-pinterest-test-"));
  try {
    const origCopy = path.join(tmpDir, "route.orig.js");
    const patchedCopy = path.join(tmpDir, "route.js");
    fs.copyFileSync(FIXTURE_ROUTE, origCopy);

    execFileSync(
      "python3",
      [PATCH_SCRIPT, "--target", origCopy, "--output", patchedCopy, "--copy-helpers"],
      { encoding: "utf8" },
    );

    const relayCalls = [];
    const globalCalls = [];
    const patchedVm = loadRouteBundleInVm(patchedCopy, {
      accountHooks: {
        c1: async (_provider, triedSet) =>
          triedSet.has("acct-1")
            ? null
            : {
                connectionId: "acct-1",
                connectionName: "Jina 01",
                apiKey: "jina_pin_vm_key",
                providerSpecificData: {
                  connectionProxyPoolId: "pool-cf-1",
                  vercelRelayUrl: "https://relay.example.workers.dev/relay",
                  strictProxy: true,
                },
              },
        checkAndRefreshToken: async (_p, acct) => ({
          apiKey: acct.apiKey,
          providerSpecificData: acct.providerSpecificData,
        }),
      },
      fetchMock: async (url, options) => {
        globalCalls.push({ url, options });
        return new Response("unexpected", { status: 500 });
      },
      proxyAwareFetchMock: async (url, options, proxyConfig) => {
        relayCalls.push({ url, options, proxyConfig });
        return new Response(
          JSON.stringify({
            code: 200,
            status: 20000,
            data: {
              title: "F1 Board",
              content: "![Image 1: Pin](https://i.pinimg.com/236x/e7/9c/91/e79c91.jpg)",
              usage: { tokens: 985 },
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      },
    });

    const res = await patchedVm.handler86139.P(
      new Request("http://localhost/api/v1/web/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: "https://www.pinterest.com/f1fan/f1-cars/",
          provider: "jina-reader",
          format: "pinterest-image-grid",
        }),
      }),
    );
    assert.equal(res.status, 200);
    assert.equal(globalCalls.length, 0);
    assert.equal(relayCalls.length, 1);
    assert.equal(relayCalls[0].proxyConfig.vercelRelayUrl, "https://relay.example.workers.dev/relay");
    const json = await res.json();
    assert.equal(json.content.format, "pinterest-image-grid");
    assert.equal(json.usage.tokens, 985);
    assert.match(json.content.text, /https:\/\/i\.pinimg\.com\//);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
