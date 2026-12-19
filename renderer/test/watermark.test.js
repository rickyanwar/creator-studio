const test = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const FABRIC_PATH = require.resolve("fabric/dist/fabric.min.js");
const PAGE_HTML = fs.readFileSync(path.join(__dirname, "../render-page.html"), "utf8");
const INJECT_PATH = path.join(__dirname, "../inject.js");

let browser;

function launchBrowser() {
  const opts = {
    headless: true,
    args: ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
  };
  if (!fs.existsSync(chromium.executablePath())) {
    const macChrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
    if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH) {
      opts.executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
    } else if (fs.existsSync(macChrome)) {
      opts.executablePath = macChrome;
    }
  }
  return chromium.launch(opts);
}

test.before(async () => {
  browser = await launchBrowser();
});

test.after(async () => {
  if (browser) await browser.close();
});

async function runInPage(fn, args, contextOpts) {
  const context = contextOpts ? await browser.newContext(contextOpts) : null;
  const page = context ? await context.newPage() : await browser.newPage();
  try {
    await page.setContent(PAGE_HTML);
    await page.addScriptTag({ path: FABRIC_PATH });
    await page.addScriptTag({ path: INJECT_PATH });
    return await page.evaluate(fn, args);
  } finally {
    await page.close();
    if (context) await context.close();
  }
}

function solidTemplate(bgColor, extraObjects = []) {
  return {
    version: "5.3.0",
    backgroundColor: bgColor,
    objects: extraObjects,
  };
}

function relativeLuminanceRgb(r, g, b) {
  const ch = (v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b);
}

function parseCssColor(str) {
  if (!str) return null;
  const s = String(str).trim();
  const hex = s.match(/^#([0-9a-f]{6})$/i);
  if (hex) {
    return [
      parseInt(hex[1].slice(0, 2), 16),
      parseInt(hex[1].slice(2, 4), 16),
      parseInt(hex[1].slice(4, 6), 16),
      1,
    ];
  }
  const rgb = s.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)$/i);
  if (rgb) {
    return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3]), rgb[4] !== undefined ? Number(rgb[4]) : 1];
  }
  return null;
}

test("1. Black/red logo on dark background inverts neutral black to white, keeps red, no plate", async () => {
  const res = await runInPage(async (tpl) => {
    // 200x100 logo with wide transparent margins; black in x:[40..120], red in x:[120..160], y:[25..75]
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#0B0B0B";
    lctx.fillRect(40, 25, 80, 50);
    lctx.fillStyle = "#E81919";
    lctx.fillRect(120, 25, 40, 50);
    const logoUri = lc.toDataURL("image/png");

    let captured = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        captured = {
          rectCount: objs.filter((o) => o.type === "rect").length,
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          wmRoles: objs.filter((o) => o.watermarkRole).map((o) => o.watermarkRole),
          logo: {
            left: logo.left,
            top: logo.top,
            opacity: logo.opacity,
            variant: logo.watermarkVariant,
            scaledW: logo.getScaledWidth(),
            scaledH: logo.getScaledHeight(),
          },
        };
      }
      return origRender.apply(this, arguments);
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "right",
        watermarkWidth: 0.14,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px = (x, y) => Array.from(octx.getImageData(Math.round(x), Math.round(y), 1, 1).data);

    const blackGlyphCenter = px(captured.logo.left + captured.logo.scaledW * 0.40, captured.logo.top + captured.logo.scaledH * 0.50);
    const redGlyphCenter = px(captured.logo.left + captured.logo.scaledW * 0.70, captured.logo.top + captured.logo.scaledH * 0.50);
    const transparentMarginPx = px(captured.logo.left + 6, captured.logo.top + 6);
    const outsideCardPixel = px(100, 700);
    return { captured, outW: outImg.width, outH: outImg.height, blackGlyphCenter, redGlyphCenter, transparentMarginPx, outsideCardPixel };
  }, solidTemplate("#101216"));

  assert.equal(res.outW, 1080);
  assert.equal(res.outH, 1350);
  assert.equal(res.captured.hasPlate, false, "No rectangular backing plate may exist");
  assert.equal(res.captured.rectCount, 0, "No rect object may be added");
  if (res.captured.logo.variant !== undefined) {
    assert.equal(res.captured.logo.variant, "neutral-inverted");
  }

  // Logo stays at 14% width (151px) in top-right corner with opacity 1
  const expectedTargetW = Math.round(1080 * 0.14);
  assert.equal(Math.round(res.captured.logo.scaledW), expectedTargetW);
  assert.equal(res.captured.logo.left, Math.round(1080 * 0.95) - expectedTargetW);
  assert.equal(res.captured.logo.top, Math.round(1080 * 0.045));
  assert.equal(res.captured.logo.opacity, 1);

  // Neutral black glyph inverted to near-white; red glyph preserved; transparent margin shows dark bg
  const [wr, wg, wb] = res.blackGlyphCenter;
  assert.ok(wr > 215 && wg > 215 && wb > 215, `Expected inverted white glyph, got ${res.blackGlyphCenter}`);
  assert.ok(Math.max(wr, wg, wb) - Math.min(wr, wg, wb) <= 20, `Inverted neutral glyph should remain neutral, got ${res.blackGlyphCenter}`);
  assert.ok(res.redGlyphCenter[0] > 200 && res.redGlyphCenter[1] < 50 && res.redGlyphCenter[2] < 50, `Expected preserved red, got ${res.redGlyphCenter}`);
  assert.ok(
    Math.abs(res.transparentMarginPx[0] - 16) <= 3 &&
    Math.abs(res.transparentMarginPx[1] - 18) <= 3 &&
    Math.abs(res.transparentMarginPx[2] - 22) <= 3,
    `Transparent logo padding must remain transparent, got ${res.transparentMarginPx}`
  );
  assert.deepEqual(res.outsideCardPixel.slice(0, 3), [16, 18, 22]);
});

test("2. Same black/red logo on bright background stays original black/red with no plate", async () => {
  const res = await runInPage(async (tpl) => {
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#0B0B0B";
    lctx.fillRect(40, 25, 80, 50);
    lctx.fillStyle = "#E81919";
    lctx.fillRect(120, 25, 40, 50);
    const logoUri = lc.toDataURL("image/png");

    let captured = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        captured = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          opacity: logo.opacity,
          variant: logo.watermarkVariant,
          left: logo.left,
          top: logo.top,
          scaledW: logo.getScaledWidth(),
          scaledH: logo.getScaledHeight(),
        };
      }
      return origRender.apply(this, arguments);
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "right",
        watermarkWidth: 0.14,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px = (x, y) => Array.from(octx.getImageData(Math.round(x), Math.round(y), 1, 1).data);

    return {
      captured,
      blackPx: px(captured.left + captured.scaledW * 0.40, captured.top + captured.scaledH * 0.50),
      redPx: px(captured.left + captured.scaledW * 0.70, captured.top + captured.scaledH * 0.50),
      marginPx: px(captured.left + 6, captured.top + 6),
    };
  }, solidTemplate("#F5F6F8"));

  assert.equal(res.captured.hasPlate, false);
  assert.equal(res.captured.rectCount, 0);
  assert.equal(res.captured.opacity, 1);
  if (res.captured.variant !== undefined) {
    assert.equal(res.captured.variant, "original");
  }
  assert.ok(res.blackPx[0] < 30 && res.blackPx[1] < 30 && res.blackPx[2] < 30, `Expected black glyph, got ${res.blackPx}`);
  assert.ok(res.redPx[0] > 200 && res.redPx[1] < 50 && res.redPx[2] < 50, `Expected red glyph, got ${res.redPx}`);
  assert.ok(res.marginPx[0] > 240 && res.marginPx[1] > 240 && res.marginPx[2] > 240, `Expected bright transparent padding, got ${res.marginPx}`);
});

test("3. White logo inverts to dark on light background and stays white on dark background", async () => {
  const runWhiteLogo = (bgHex) => runInPage(async (tpl) => {
    const lc = document.createElement("canvas");
    lc.width = 180;
    lc.height = 90;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#FFFFFF";
    lctx.fillRect(20, 15, 140, 60);
    const logoUri = lc.toDataURL("image/png");

    let info = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        info = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          variant: logo.watermarkVariant,
          left: logo.left,
          top: logo.top,
          scaledW: logo.getScaledWidth(),
          scaledH: logo.getScaledHeight(),
        };
      }
      return origRender.apply(this, arguments);
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "left",
        watermarkWidth: 0.18,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px = (x, y) => Array.from(octx.getImageData(Math.round(x), Math.round(y), 1, 1).data);
    return {
      info,
      centerPx: px(info.left + info.scaledW * 0.50, info.top + info.scaledH * 0.50),
      marginPx: px(info.left + 4, info.top + 4),
    };
  }, solidTemplate(bgHex));

  const onLight = await runWhiteLogo("#F2F4F7");
  assert.equal(onLight.info.hasPlate, false);
  assert.equal(onLight.info.rectCount, 0);
  if (onLight.info.variant !== undefined) {
    assert.equal(onLight.info.variant, "neutral-inverted");
  }
  assert.ok(onLight.centerPx[0] < 45 && onLight.centerPx[1] < 45 && onLight.centerPx[2] < 45, `White logo should invert dark on light bg, got ${onLight.centerPx}`);
  assert.ok(onLight.marginPx[0] > 235 && onLight.marginPx[1] > 235 && onLight.marginPx[2] > 235);

  const onDark = await runWhiteLogo("#12151B");
  assert.equal(onDark.info.hasPlate, false);
  assert.equal(onDark.info.rectCount, 0);
  if (onDark.info.variant !== undefined) {
    assert.equal(onDark.info.variant, "original");
  }
  assert.ok(onDark.centerPx[0] > 230 && onDark.centerPx[1] > 230 && onDark.centerPx[2] > 230, `White logo should stay white on dark bg, got ${onDark.centerPx}`);
  assert.ok(onDark.marginPx[0] < 30 && onDark.marginPx[1] < 30 && onDark.marginPx[2] < 30);
});

test("4. Transparent padding is ignored during sampling on mixed background (no filled rectangle)", async () => {
  // Logo occupies ONLY the right half (x:[100..180], y:[25..75]); left half is transparent.
  // Case A: dark patch under transparent left half, bright white under opaque right glyphs -> keep black.
  // Case B: bright white under transparent left half, dark patch under opaque right glyphs -> invert white.
  const runMixed = (leftColor, rightColor) => runInPage(async ({ tpl, leftColor, rightColor }) => {
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#0B0B0B";
    lctx.fillRect(100, 25, 80, 50);
    const logoUri = lc.toDataURL("image/png");

    const targetW = Math.round(1080 * 0.20);
    const logoLeft = Math.round(1080 * 0.05);
    const splitX = logoLeft + targetW * 0.5;

    tpl.objects = [
      { type: "rect", left: 0, top: 0, width: splitX, height: 300, fill: leftColor },
      { type: "rect", left: splitX, top: 0, width: 1080 - splitX, height: 300, fill: rightColor },
    ];

    let info = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        info = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          variant: logo.watermarkVariant,
          left: logo.left,
          top: logo.top,
          scaledW: logo.getScaledWidth(),
          scaledH: logo.getScaledHeight(),
        };
      }
      return origRender.apply(this, arguments);
    };
    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "left",
        watermarkWidth: 0.20,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px = (x, y) => Array.from(octx.getImageData(Math.round(x), Math.round(y), 1, 1).data);
    return {
      info,
      transparentLeftPx: px(info.left + info.scaledW * 0.20, info.top + info.scaledH * 0.50),
      glyphCenterPx: px(info.left + info.scaledW * 0.70, info.top + info.scaledH * 0.50),
    };
  }, { tpl: solidTemplate("#FFFFFF"), leftColor, rightColor });

  const caseA = await runMixed("#0B0B0B", "#FFFFFF");
  assert.equal(caseA.info.hasPlate, false);
  assert.equal(caseA.info.rectCount, 2, "Only the 2 template bg rects should exist");
  if (caseA.info.variant !== undefined) assert.equal(caseA.info.variant, "original");
  assert.ok(caseA.glyphCenterPx[0] < 35 && caseA.glyphCenterPx[1] < 35 && caseA.glyphCenterPx[2] < 35, `Glyph over white must stay black, got ${caseA.glyphCenterPx}`);
  assert.ok(caseA.transparentLeftPx[0] < 25 && caseA.transparentLeftPx[1] < 25 && caseA.transparentLeftPx[2] < 25, `Transparent left must stay dark bg, got ${caseA.transparentLeftPx}`);

  const caseB = await runMixed("#FFFFFF", "#0B0B0B");
  assert.equal(caseB.info.hasPlate, false);
  assert.equal(caseB.info.rectCount, 2, "Only the 2 template bg rects should exist");
  if (caseB.info.variant !== undefined) assert.equal(caseB.info.variant, "neutral-inverted");
  assert.ok(caseB.glyphCenterPx[0] > 215 && caseB.glyphCenterPx[1] > 215 && caseB.glyphCenterPx[2] > 215, `Glyph over dark must invert white, got ${caseB.glyphCenterPx}`);
  assert.ok(caseB.transparentLeftPx[0] > 235 && caseB.transparentLeftPx[1] > 235 && caseB.transparentLeftPx[2] > 235, `Transparent left must stay white bg, got ${caseB.transparentLeftPx}`);
});

test("5. Busy high-contrast background adds only fine shape-following shadow/outline, no plate, keeps red", async () => {
  const res = await runInPage(async () => {
    // Busy checkerboard / stripes in top-right corner so neither black nor white has clean contrast everywhere
    const bgc = document.createElement("canvas");
    bgc.width = 1080;
    bgc.height = 1350;
    const bctx = bgc.getContext("2d");
    bctx.fillStyle = "#1E222A";
    bctx.fillRect(0, 0, 1080, 1350);
    for (let y = 0; y < 220; y += 14) {
      for (let x = 800; x < 1080; x += 14) {
        bctx.fillStyle = ((Math.floor(x / 14) + Math.floor(y / 14)) % 2 === 0) ? "#111318" : "#EDEFF2";
        bctx.fillRect(x, y, 14, 14);
      }
    }
    const bgUri = bgc.toDataURL("image/png");

    // 200x100 black + red logo with transparent margins
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#0B0B0B";
    lctx.fillRect(40, 25, 80, 50);
    lctx.fillStyle = "#E81919";
    lctx.fillRect(120, 25, 40, 50);
    const logoUri = lc.toDataURL("image/png");

    const tpl = {
      version: "5.3.0",
      backgroundColor: "#101216",
      objects: [{ type: "rect", placeholderRole: "image", left: 0, top: 0, width: 1080, height: 1350, fill: "#101216" }],
    };

    // Baseline render without watermark to compare transparent margin pixels
    const baseUrl = await window.renderTemplate({
      templateJson: tpl,
      width: 1080,
      height: 1350,
      imageSrc: bgUri,
      scale: 1,
    });

    let captured = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      const outline = objs.find((o) => o.watermarkRole === "outline");
      if (logo) {
        captured = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          wmRoles: objs.filter((o) => o.watermarkRole).map((o) => o.watermarkRole),
          logo: {
            left: logo.left,
            top: logo.top,
            scaledW: logo.getScaledWidth(),
            scaledH: logo.getScaledHeight(),
            shadow: logo.shadow
              ? { blur: logo.shadow.blur, offsetX: logo.shadow.offsetX, offsetY: logo.shadow.offsetY, color: logo.shadow.color }
              : null,
          },
          outline: outline
            ? {
                type: outline.type,
                left: outline.left,
                top: outline.top,
                shadow: outline.shadow ? { blur: outline.shadow.blur } : null,
              }
            : null,
        };
      }
      return origRender.apply(this, arguments);
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        imageSrc: bgUri,
        watermarkImage: logoUri,
        watermarkSide: "right",
        watermarkWidth: 0.14,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const loadCtx = async (uri) => {
      const im = new Image();
      await new Promise((r) => { im.onload = r; im.src = uri; });
      const c = document.createElement("canvas");
      c.width = im.width;
      c.height = im.height;
      const ctx = c.getContext("2d");
      ctx.drawImage(im, 0, 0);
      return ctx;
    };

    const [baseCtx, outCtx] = await Promise.all([loadCtx(baseUrl), loadCtx(dataUrl)]);
    const mx = Math.round(captured.logo.left + 4);
    const my = Math.round(captured.logo.top + 4);
    const baseMarginPx = Array.from(baseCtx.getImageData(mx, my, 1, 1).data);
    const outMarginPx = Array.from(outCtx.getImageData(mx, my, 1, 1).data);
    const redGlyphCenter = Array.from(
      outCtx.getImageData(Math.round(captured.logo.left + captured.logo.scaledW * 0.70), Math.round(captured.logo.top + captured.logo.scaledH * 0.50), 1, 1).data
    );
    return { captured, baseMarginPx, outMarginPx, redGlyphCenter };
  });

  assert.equal(res.captured.hasPlate, false, "No plate may be added on busy background");
  assert.equal(res.captured.rectCount, 0, "No rect may be added");
  for (const role of res.captured.wmRoles) {
    assert.ok(role === "logo" || role === "outline", `Unexpected watermarkRole: ${role}`);
  }
  const shadow = res.captured.logo.shadow || (res.captured.outline && res.captured.outline.shadow);
  assert.ok(shadow || res.captured.outline, "Busy low-contrast logo should receive subtle shape-following shadow or outline");
  if (shadow) {
    assert.ok(shadow.blur <= 8, `Shadow blur must remain fine/shape-following, got ${shadow.blur}`);
  }
  if (res.captured.outline) {
    assert.notEqual(res.captured.outline.type, "rect");
    assert.equal(res.captured.outline.left, res.captured.logo.left);
    assert.equal(res.captured.outline.top, res.captured.logo.top);
  }
  // Red stays red
  assert.ok(res.redGlyphCenter[0] > 195 && res.redGlyphCenter[1] < 60 && res.redGlyphCenter[2] < 60, `Red must be preserved, got ${res.redGlyphCenter}`);
  // Transparent margin stays identical to underlying busy background
  for (let c = 0; c < 3; c++) {
    assert.ok(
      Math.abs(res.outMarginPx[c] - res.baseMarginPx[c]) <= 4,
      `Transparent corner pixel changed (${res.baseMarginPx} -> ${res.outMarginPx}), indicating unwanted backing`
    );
  }
});

test("6. 14% top-right logo respects output scale=2 and retina backing store without plate", async () => {
  const res = await runInPage(async (tpl) => {
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#080808";
    lctx.fillRect(20, 20, 100, 60);
    lctx.fillStyle = "#E81919";
    lctx.fillRect(120, 20, 60, 60);
    const logoUri = lc.toDataURL("image/png");

    let info = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const el = this.getElement();
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        info = {
          backingW: el.width,
          backingH: el.height,
          dpr: window.devicePixelRatio,
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          logoLeft: logo.left,
          logoTop: logo.top,
          scaledW: logo.getScaledWidth(),
          scaledH: logo.getScaledHeight(),
        };
      }
      return origRender.apply(this, arguments);
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "right",
        watermarkWidth: 0.14,
        scale: 2,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px2 = (lx, ly) => Array.from(octx.getImageData(Math.round(lx * 2), Math.round(ly * 2), 1, 1).data);
    return {
      info,
      outW: outImg.width,
      outH: outImg.height,
      blackGlyphPx: px2(info.logoLeft + info.scaledW * 0.35, info.logoTop + info.scaledH * 0.50),
      redGlyphPx: px2(info.logoLeft + info.scaledW * 0.75, info.logoTop + info.scaledH * 0.50),
      marginPx: px2(info.logoLeft + 4, info.logoTop + 4),
    };
  }, solidTemplate("#101014"), { viewport: { width: 1080, height: 1350 }, deviceScaleFactor: 2 });

  assert.equal(res.info.dpr, 2);
  assert.equal(res.info.backingW, 2160);
  assert.equal(res.outW, 2160);
  assert.equal(res.outH, 2700);
  assert.equal(res.info.hasPlate, false);
  assert.equal(res.info.rectCount, 0);
  assert.equal(Math.round(res.info.scaledW), Math.round(1080 * 0.14));
  assert.equal(res.info.logoLeft, Math.round(1080 * 0.95) - Math.round(1080 * 0.14));
  assert.equal(res.info.logoTop, Math.round(1080 * 0.045));
  assert.ok(res.blackGlyphPx[0] > 215 && res.blackGlyphPx[1] > 215 && res.blackGlyphPx[2] > 215, `Expected inverted white at 2x, got ${res.blackGlyphPx}`);
  assert.ok(res.redGlyphPx[0] > 200 && res.redGlyphPx[1] < 50 && res.redGlyphPx[2] < 50, `Expected red at 2x, got ${res.redGlyphPx}`);
  assert.ok(res.marginPx[0] < 30 && res.marginPx[1] < 30 && res.marginPx[2] < 30, `Expected untouched dark margin at 2x, got ${res.marginPx}`);
});

test("7. Text watermark chooses near-white on dark and near-black on light with no plate and <=2 line wrap", async () => {
  const runText = (bgHex, handle) => runInPage(async ({ tpl, handle }) => {
    let wmState = null;
    let hasPlate = false;
    let rectCount = 0;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      hasPlate = objs.some((o) => o.watermarkRole === "plate");
      rectCount = objs.filter((o) => o.type === "rect").length;
      const wm = objs.find((o) => o.watermarkRole === "text");
      if (wm) {
        wmState = {
          left: wm.left,
          top: wm.top,
          boxWidth: wm.width,
          height: wm.height,
          calcWidth: wm.calcTextWidth(),
          fill: wm.fill,
          lines: wm.textLines.length,
          fontFamily: wm.fontFamily,
          shadow: wm.shadow ? { color: wm.shadow.color, blur: wm.shadow.blur } : null,
        };
      }
      return origRender.apply(this, arguments);
    };
    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermark: handle,
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);

    const sx = Math.max(0, Math.floor(wmState.left));
    const sy = Math.max(0, Math.floor(wmState.top));
    const sw = Math.max(1, Math.min(1080 - sx, Math.ceil(wmState.calcWidth)));
    const sh = Math.max(1, Math.min(1350 - sy, Math.ceil(wmState.height)));
    const imgData = octx.getImageData(sx, sy, sw, sh).data;
    let minLum = 1, maxLum = 0;
    for (let i = 0; i < imgData.length; i += 4) {
      const ch = (v) => {
        const c = v / 255;
        return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
      };
      const lum = 0.2126 * ch(imgData[i]) + 0.7152 * ch(imgData[i + 1]) + 0.0722 * ch(imgData[i + 2]);
      if (lum < minLum) minLum = lum;
      if (lum > maxLum) maxLum = lum;
    }
    const rightOfTextPx = Array.from(
      octx.getImageData(Math.min(1079, Math.round(wmState.left + wmState.calcWidth + 40)), Math.round(wmState.top + wmState.height * 0.5), 1, 1).data
    );
    return { wmState, hasPlate, rectCount, minLum, maxLum, rightOfTextPx };
  }, { tpl: solidTemplate(bgHex), handle });

  const shortOnDark = await runText("#121418", "@gpweekend");
  assert.equal(shortOnDark.hasPlate, false);
  assert.equal(shortOnDark.rectCount, 0);
  assert.equal(shortOnDark.wmState.left, Math.round(1080 * 0.052));
  assert.equal(shortOnDark.wmState.top, Math.round(1080 * 0.045));
  assert.equal(shortOnDark.wmState.fontFamily, "Poppins");
  const darkFill = parseCssColor(shortOnDark.wmState.fill);
  assert.ok(darkFill && darkFill[3] >= 0.90);
  assert.ok(relativeLuminanceRgb(darkFill[0], darkFill[1], darkFill[2]) > 0.75, `Expected near-white fill on dark, got ${shortOnDark.wmState.fill}`);
  assert.ok(shortOnDark.maxLum > 0.75, `Expected rendered bright text pixels, got maxLum=${shortOnDark.maxLum}`);
  assert.deepEqual(shortOnDark.rightOfTextPx.slice(0, 3), [18, 20, 24]);

  const shortOnLight = await runText("#F5F6F8", "@gpweekend");
  assert.equal(shortOnLight.hasPlate, false);
  assert.equal(shortOnLight.rectCount, 0);
  const lightFill = parseCssColor(shortOnLight.wmState.fill);
  assert.ok(lightFill && lightFill[3] >= 0.90);
  assert.ok(relativeLuminanceRgb(lightFill[0], lightFill[1], lightFill[2]) < 0.15, `Expected near-black fill on light, got ${shortOnLight.wmState.fill}`);
  assert.ok(shortOnLight.minLum < 0.15, `Expected rendered dark text pixels, got minLum=${shortOnLight.minLum}`);
  assert.deepEqual(shortOnLight.rightOfTextPx.slice(0, 3), [245, 246, 248]);

  const longOnLight = await runText("#FFFFFF", "GP WEEKEND MOTORSPORT NEWS AND RACE DAY UPDATES");
  assert.equal(longOnLight.hasPlate, false);
  assert.equal(longOnLight.rectCount, 0);
  assert.ok(longOnLight.wmState.lines <= 2 && longOnLight.wmState.lines >= 1, "Preserves <=2 line wrapping");
  assert.ok(longOnLight.wmState.left + longOnLight.wmState.boxWidth <= 1080);
  const longFill = parseCssColor(longOnLight.wmState.fill);
  assert.ok(longFill && relativeLuminanceRgb(longFill[0], longFill[1], longFill[2]) < 0.15);
});

test("8. No watermark adds no watermark element and leaves template/face geometry untouched", async () => {
  const tpl = {
    version: "5.3.0",
    backgroundColor: "#111111",
    objects: [
      { type: "rect", placeholderRole: "image", left: 0, top: 0, width: 1080, height: 1000, fill: "#333" },
      { type: "textbox", placeholderRole: "title", left: 70, top: 1040, width: 940, height: 220, text: "HEADLINE", fontSize: 64, fill: "#fff" },
    ],
  };

  const photoUri = await runInPage(() => {
    const c = document.createElement("canvas");
    c.width = 400;
    c.height = 400;
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#222428";
    ctx.fillRect(0, 0, 400, 400);
    return c.toDataURL("image/png");
  });

  const inspect = (wmArgs) => runInPage(async ({ tpl, photoUri, wmArgs }) => {
    let summary = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const t = objs.find((o) => o.placeholderRole === "title");
      const wmObjs = objs.filter((o) => o.watermarkRole);
      summary = {
        totalObjects: objs.length,
        wmCount: wmObjs.length,
        hasPlate: objs.some((o) => o.watermarkRole === "plate"),
        titleGeom: t ? { left: t.left, top: t.top, width: t.width, height: t.height, fontSize: t.fontSize } : null,
      };
      return origRender.apply(this, arguments);
    };
    try {
      await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        title: "HEADLINE TEXT",
        imageSrc: photoUri,
        focusPoints: [[0.5, 0.35]],
        ...wmArgs,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }
    return summary;
  }, { tpl, photoUri, wmArgs });

  const noWm = await inspect({ watermark: "", watermarkImage: null });
  assert.equal(noWm.wmCount, 0);
  assert.equal(noWm.hasPlate, false);

  const withWm = await inspect({ watermark: "@SECTORONE", watermarkImage: null });
  assert.equal(withWm.wmCount, 1);
  assert.equal(withWm.hasPlate, false);
  assert.deepEqual(withWm.titleGeom, noWm.titleGeom, "Title geometry must be unchanged");
});

test("9. Tainted/sampling errors fail gracefully for both image logo and text watermark", async () => {
  const imageFallback = await runInPage(async (tpl) => {
    const lc = document.createElement("canvas");
    lc.width = 200;
    lc.height = 100;
    const lctx = lc.getContext("2d");
    lctx.fillStyle = "#111111";
    lctx.fillRect(20, 20, 100, 60);
    lctx.fillStyle = "#E81919";
    lctx.fillRect(120, 20, 60, 60);
    const logoUri = lc.toDataURL("image/png");

    let info = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const logo = objs.find((o) => o.watermarkRole === "logo");
      if (logo) {
        info = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          hasShadow: Boolean(logo.shadow),
          variant: logo.watermarkVariant,
          left: logo.left,
          top: logo.top,
          scaledW: logo.getScaledWidth(),
          scaledH: logo.getScaledHeight(),
        };
      }
      return origRender.apply(this, arguments);
    };

    const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    let callCount = 0;
    CanvasRenderingContext2D.prototype.getImageData = function () {
      callCount++;
      throw new DOMException("Tainted canvas", "SecurityError");
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermarkImage: logoUri,
        watermarkSide: "right",
        watermarkWidth: 0.14,
        scale: 1,
      });
    } finally {
      CanvasRenderingContext2D.prototype.getImageData = origGetImageData;
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }

    const outImg = new Image();
    await new Promise((r) => { outImg.onload = r; outImg.src = dataUrl; });
    const oc = document.createElement("canvas");
    oc.width = outImg.width;
    oc.height = outImg.height;
    const octx = oc.getContext("2d");
    octx.drawImage(outImg, 0, 0);
    const px = (x, y) => Array.from(octx.getImageData(Math.round(x), Math.round(y), 1, 1).data);
    return {
      ok: typeof dataUrl === "string" && dataUrl.startsWith("data:image/png;base64,"),
      callCount,
      info,
      origDarkPx: px(info.left + info.scaledW * 0.35, info.top + info.scaledH * 0.50),
      origRedPx: px(info.left + info.scaledW * 0.75, info.top + info.scaledH * 0.50),
    };
  }, solidTemplate("#7C828D"));

  assert.equal(imageFallback.ok, true);
  assert.ok(imageFallback.callCount >= 1);
  assert.equal(imageFallback.info.hasPlate, false);
  assert.equal(imageFallback.info.rectCount, 0);
  assert.equal(imageFallback.info.hasShadow, true, "Fallback should keep subtle shadow on original logo");
  if (imageFallback.info.variant !== undefined) assert.equal(imageFallback.info.variant, "original");
  assert.ok(imageFallback.origDarkPx[0] < 35 && imageFallback.origDarkPx[1] < 35 && imageFallback.origDarkPx[2] < 35);
  assert.ok(imageFallback.origRedPx[0] > 200 && imageFallback.origRedPx[1] < 50 && imageFallback.origRedPx[2] < 50);

  const textFallback = await runInPage(async (tpl) => {
    let info = null;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      const wm = objs.find((o) => o.watermarkRole === "text");
      if (wm) {
        info = {
          hasPlate: objs.some((o) => o.watermarkRole === "plate"),
          rectCount: objs.filter((o) => o.type === "rect").length,
          fill: wm.fill,
          hasShadow: Boolean(wm.shadow),
        };
      }
      return origRender.apply(this, arguments);
    };

    const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
    let callCount = 0;
    CanvasRenderingContext2D.prototype.getImageData = function () {
      callCount++;
      throw new DOMException("Tainted canvas", "SecurityError");
    };

    let dataUrl;
    try {
      dataUrl = await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        watermark: "@gpweekend",
        scale: 1,
      });
    } finally {
      CanvasRenderingContext2D.prototype.getImageData = origGetImageData;
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }
    return {
      ok: typeof dataUrl === "string" && dataUrl.startsWith("data:image/png;base64,"),
      callCount,
      info,
    };
  }, solidTemplate("#F5F6F8"));

  assert.equal(textFallback.ok, true);
  assert.ok(textFallback.callCount >= 1);
  assert.equal(textFallback.info.hasPlate, false);
  assert.equal(textFallback.info.rectCount, 0);
  assert.ok(textFallback.info.fill);
  assert.equal(textFallback.info.hasShadow, true, "Text fallback should keep subtle shadow");
});

test("10. Text watermark on busy background gets complementary edge shadow polarity", async () => {
  const runBusyText = (darkPxWidth) => runInPage(async ({ darkPxWidth }) => {
    const bgc = document.createElement("canvas");
    bgc.width = 1080;
    bgc.height = 1350;
    const bctx = bgc.getContext("2d");
    bctx.fillStyle = "#1E222A";
    bctx.fillRect(0, 0, 1080, 1350);
    // 10px repeating stripes in top-left watermark region so neither polarity has >=80% contrast
    for (let x = 0; x < 700; x += 10) {
      bctx.fillStyle = "#111318";
      bctx.fillRect(x, 0, darkPxWidth, 160);
      bctx.fillStyle = "#EDEFF2";
      bctx.fillRect(x + darkPxWidth, 0, 10 - darkPxWidth, 160);
    }
    const bgUri = bgc.toDataURL("image/png");
    const tpl = {
      version: "5.3.0",
      backgroundColor: "#101216",
      objects: [{ type: "rect", placeholderRole: "image", left: 0, top: 0, width: 1080, height: 1350, fill: "#101216" }],
    };

    let wmState = null;
    let hasPlate = false;
    const origRender = fabric.StaticCanvas.prototype.renderAll;
    fabric.StaticCanvas.prototype.renderAll = function () {
      const objs = this.getObjects();
      hasPlate = objs.some((o) => o.watermarkRole === "plate");
      const wm = objs.find((o) => o.watermarkRole === "text");
      if (wm) {
        wmState = {
          fill: wm.fill,
          shadow: wm.shadow ? { color: wm.shadow.color, blur: wm.shadow.blur, offsetX: wm.shadow.offsetX, offsetY: wm.shadow.offsetY } : null,
        };
      }
      return origRender.apply(this, arguments);
    };

    try {
      await window.renderTemplate({
        templateJson: tpl,
        width: 1080,
        height: 1350,
        imageSrc: bgUri,
        watermark: "@gpweekend",
        scale: 1,
      });
    } finally {
      fabric.StaticCanvas.prototype.renderAll = origRender;
    }
    return { wmState, hasPlate };
  }, { darkPxWidth });

  // 60% dark / 40% bright -> near-white text with complementary dark edge shadow
  const busyDark = await runBusyText(6);
  assert.equal(busyDark.hasPlate, false);
  const darkBgFill = parseCssColor(busyDark.wmState.fill);
  const darkBgShadow = parseCssColor(busyDark.wmState.shadow && busyDark.wmState.shadow.color);
  assert.ok(darkBgFill && relativeLuminanceRgb(darkBgFill[0], darkBgFill[1], darkBgFill[2]) > 0.75);
  assert.ok(darkBgShadow && darkBgShadow[3] >= 0.75);
  assert.ok(relativeLuminanceRgb(darkBgShadow[0], darkBgShadow[1], darkBgShadow[2]) < 0.15, `White text on busy bg needs dark edge shadow, got ${busyDark.wmState.shadow && busyDark.wmState.shadow.color}`);
  assert.equal(busyDark.wmState.shadow.offsetX, 0);
  assert.equal(busyDark.wmState.shadow.offsetY, 0);
  assert.ok(busyDark.wmState.shadow.blur <= 4);

  // 40% dark / 60% bright -> near-black text with complementary light edge shadow
  const busyLight = await runBusyText(4);
  assert.equal(busyLight.hasPlate, false);
  const lightBgFill = parseCssColor(busyLight.wmState.fill);
  const lightBgShadow = parseCssColor(busyLight.wmState.shadow && busyLight.wmState.shadow.color);
  assert.ok(lightBgFill && relativeLuminanceRgb(lightBgFill[0], lightBgFill[1], lightBgFill[2]) < 0.15);
  assert.ok(lightBgShadow && lightBgShadow[3] >= 0.75);
  assert.ok(relativeLuminanceRgb(lightBgShadow[0], lightBgShadow[1], lightBgShadow[2]) > 0.75, `Dark text on busy bg needs light edge shadow, got ${busyLight.wmState.shadow && busyLight.wmState.shadow.color}`);
  assert.equal(busyLight.wmState.shadow.offsetX, 0);
  assert.equal(busyLight.wmState.shadow.offsetY, 0);
  assert.ok(busyLight.wmState.shadow.blur <= 4);
});
