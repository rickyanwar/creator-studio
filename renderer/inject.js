/**
 * Runs inside the Puppeteer page (browser context, global `fabric`).
 *
 * Loads a Fabric.js template JSON, injects the article headline into the
 * layer marked placeholderRole="title" and the photo into the slot marked
 * placeholderRole="image" (cover-fit + clipped to the slot bounds), then
 * returns the canvas PNG as a data URL.
 *
 * NOTE: the frontend designer (frontend/src/components/designer/) implements
 * the same placeholder contract for its live preload — keep the two in sync.
 */

function hexToRgb(h) {
  h = String(h).replace(/^#/, "");
  if (h.length === 3) h = h.split("").map((c) => c + c).join("");
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}

function rgbToHex(r, g, b) {
  const c = (v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0").toUpperCase();
  return `#${c(r)}${c(g)}${c(b)}`;
}

function relativeLuminance(rgb) {
  const chan = (c) => {
    c = c / 255.0;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * chan(rgb[0]) + 0.7152 * chan(rgb[1]) + 0.0722 * chan(rgb[2]);
}

function contrastRatio(lumA, lumB) {
  const lighter = Math.max(lumA, lumB);
  const darker = Math.min(lumA, lumB);
  return (lighter + 0.05) / (darker + 0.05);
}

const WATERMARK_NEUTRAL_SPREAD = 20;
const WATERMARK_CONTRAST_THRESHOLD = 3.0;
const WATERMARK_LOW_CONTRAST_FRACTION = 0.20;
const WATERMARK_VARIANT_IMPROVEMENT_MIN = 0.15;
const WATERMARK_MAX_SAMPLE_DIM = 220;
const WATERMARK_MAX_VARIANT_DIM = 2048;
const WATERMARK_TEXT_LIGHT = "rgba(255,255,255,0.95)";
const WATERMARK_TEXT_DARK = "rgba(15,18,22,0.95)";

function blendRgb(fgRgb, alpha, bgRgb) {
  const inv = 1 - alpha;
  return [
    fgRgb[0] * alpha + bgRgb[0] * inv,
    fgRgb[1] * alpha + bgRgb[1] * inv,
    fgRgb[2] * alpha + bgRgb[2] * inv,
  ];
}

function isNeutralRgb(r, g, b) {
  return Math.max(r, g, b) - Math.min(r, g, b) <= WATERMARK_NEUTRAL_SPREAD;
}

function invertNeutralRgb(r, g, b) {
  return [255 - r, 255 - g, 255 - b];
}

function makeLogoEdgeShadow(edgeIsLight, uiScale) {
  return new fabric.Shadow({
    color: edgeIsLight ? "rgba(255,255,255,0.88)" : "rgba(0,0,0,0.82)",
    blur: Math.max(2, Math.min(4, Math.round(3 * uiScale))),
    offsetX: 0,
    offsetY: 0,
  });
}

function makeSubtleWatermarkShadow(isLightShadow, uiScale) {
  return new fabric.Shadow({
    color: isLightShadow ? "rgba(255,255,255,0.65)" : "rgba(0,0,0,0.35)",
    blur: Math.max(2, Math.min(4, Math.round(3 * uiScale))),
    offsetX: 0,
    offsetY: Math.max(1, Math.round(1 * uiScale)),
  });
}

/**
 * Sample pixels from the already-rendered Fabric backing canvas over a logical
 * rectangle [rx, ry, rw, rh] into an offscreen grid of size sampleW x sampleH.
 * Respects backing-store retina scaling; returns null if unavailable or tainted.
 */
function sampleCanvasRect(canvas, width, height, rx, ry, rw, rh, sampleW, sampleH) {
  if (typeof document === "undefined" || !canvas || rw <= 0 || rh <= 0 || sampleW <= 0 || sampleH <= 0) {
    return null;
  }
  try {
    const el = typeof canvas.getElement === "function" ? canvas.getElement() : canvas.lowerCanvasEl;
    if (!el || !el.width || !el.height) return null;
    const ix0 = Math.max(0, rx);
    const iy0 = Math.max(0, ry);
    const ix1 = Math.min(width, rx + rw);
    const iy1 = Math.min(height, ry + rh);
    if (ix1 <= ix0 || iy1 <= iy0) return null;

    const scaleX = el.width / width;
    const scaleY = el.height / height;
    const off = document.createElement("canvas");
    off.width = sampleW;
    off.height = sampleH;
    const ctx = off.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;

    const dx = ((ix0 - rx) / rw) * sampleW;
    const dy = ((iy0 - ry) / rh) * sampleH;
    const dw = ((ix1 - ix0) / rw) * sampleW;
    const dh = ((iy1 - iy0) / rh) * sampleH;
    ctx.clearRect(0, 0, sampleW, sampleH);
    ctx.drawImage(
      el,
      ix0 * scaleX,
      iy0 * scaleY,
      (ix1 - ix0) * scaleX,
      (iy1 - iy0) * scaleY,
      dx,
      dy,
      dw,
      dh
    );
    return ctx.getImageData(0, 0, sampleW, sampleH).data;
  } catch (e) {
    return null;
  }
}

/**
 * Draw an image logo onto a bounded transparent offscreen canvas for contrast sampling.
 */
function sampleLogoRgba(imgEl, targetW, targetH) {
  if (typeof document === "undefined" || !imgEl || targetW <= 0 || targetH <= 0) return null;
  try {
    const maxDim = Math.max(targetW, targetH);
    const scale = maxDim > WATERMARK_MAX_SAMPLE_DIM ? WATERMARK_MAX_SAMPLE_DIM / maxDim : 1;
    const sampleW = Math.max(1, Math.round(targetW * scale));
    const sampleH = Math.max(1, Math.round(targetH * scale));
    const off = document.createElement("canvas");
    off.width = sampleW;
    off.height = sampleH;
    const ctx = off.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    ctx.clearRect(0, 0, sampleW, sampleH);
    ctx.drawImage(imgEl, 0, 0, sampleW, sampleH);
    const data = ctx.getImageData(0, 0, sampleW, sampleH).data;

    let hasAlpha = false;
    for (let i = 3; i < data.length; i += 4) {
      if (data[i] > 0) {
        hasAlpha = true;
        break;
      }
    }
    return { empty: !hasAlpha, sampleW, sampleH, data };
  } catch (e) {
    return null;
  }
}

/**
 * Compare original vs neutral-inverted logo variants against underlying pixels,
 * accounting for alpha compositing and skipping faint anti-aliased fringes.
 */
function evaluateLogoVariants(logoData, bgData) {
  if (!logoData || !bgData || logoData.length !== bgData.length) return null;
  const collectPixels = (minAlpha) => {
    const out = [];
    for (let i = 0; i < logoData.length; i += 4) {
      const a = logoData[i + 3];
      if (a >= minAlpha && bgData[i + 3] >= 128) {
        out.push([
          [logoData[i], logoData[i + 1], logoData[i + 2]],
          a / 255,
          [bgData[i], bgData[i + 1], bgData[i + 2]],
        ]);
      }
    }
    return out;
  };

  let samples = collectPixels(96);
  if (!samples.length) samples = collectPixels(24);
  if (!samples.length) return null;

  let totalWeight = 0;
  let origReadableW = 0;
  let invReadableW = 0;
  const origEntries = [];
  const invEntries = [];

  for (let k = 0; k < samples.length; k++) {
    const [rgb, w, bgRgb] = samples[k];
    const invRgb = isNeutralRgb(rgb[0], rgb[1], rgb[2])
      ? invertNeutralRgb(rgb[0], rgb[1], rgb[2])
      : rgb;
    const bgLum = relativeLuminance(bgRgb);
    const origComp = blendRgb(rgb, w, bgRgb);
    const invComp = blendRgb(invRgb, w, bgRgb);
    const origCr = contrastRatio(relativeLuminance(origComp), bgLum);
    const invCr = contrastRatio(relativeLuminance(invComp), bgLum);
    totalWeight += w;
    if (origCr >= WATERMARK_CONTRAST_THRESHOLD) origReadableW += w;
    if (invCr >= WATERMARK_CONTRAST_THRESHOLD) invReadableW += w;
    origEntries.push([origComp, bgRgb, bgLum, origCr, w]);
    invEntries.push([invComp, bgRgb, bgLum, invCr, w]);
  }

  if (totalWeight <= 0) return null;
  const origReadable = origReadableW / totalWeight;
  const invReadable = invReadableW / totalWeight;
  const origLowFrac = 1 - origReadable;

  const useInverted = origLowFrac >= WATERMARK_LOW_CONTRAST_FRACTION && (
    invReadable >= origReadable + WATERMARK_VARIANT_IMPROVEMENT_MIN ||
    (invReadable >= origReadable + 0.08 && (1 - invReadable) < WATERMARK_LOW_CONTRAST_FRACTION)
  );

  const selectedEntries = useInverted ? invEntries : origEntries;
  const selectedLowFrac = useInverted ? (1 - invReadable) : origLowFrac;
  const needsEdge = selectedLowFrac >= WATERMARK_LOW_CONTRAST_FRACTION;

  let edgeIsLight = true;
  if (needsEdge) {
    const whiteLum = 1.0;
    const blackLum = 0.0;
    let lightScore = 0;
    let darkScore = 0;
    for (let k = 0; k < selectedEntries.length; k++) {
      const [fgComp, _bgRgb, bgLum, cr, w] = selectedEntries[k];
      if (cr >= WATERMARK_CONTRAST_THRESHOLD) continue;
      const fgLum = relativeLuminance(fgComp);
      lightScore += w * Math.min(contrastRatio(whiteLum, fgLum), contrastRatio(whiteLum, bgLum));
      darkScore += w * Math.min(contrastRatio(blackLum, fgLum), contrastRatio(blackLum, bgLum));
    }
    edgeIsLight = lightScore >= darkScore;
  }

  return {
    variant: useInverted ? "neutral-inverted" : "original",
    needsEdge,
    edgeIsLight,
  };
}

/**
 * Generate a neutral-inverted PNG data URI at source resolution (or reasonable cap
 * >= output target), preserving saturated colors, alpha channel, and geometry.
 */
function buildNeutralInvertedLogo(imgEl, targetW, targetH, outScale) {
  if (typeof document === "undefined" || !imgEl) return null;
  try {
    const srcW = imgEl.naturalWidth || imgEl.videoWidth || imgEl.width;
    const srcH = imgEl.naturalHeight || imgEl.videoHeight || imgEl.height;
    if (!srcW || !srcH) return null;

    const maxSrc = Math.max(srcW, srcH);
    const neededTarget = Math.round(Math.max(targetW, targetH) * (outScale > 0 ? outScale : 1));
    const maxDim = Math.max(WATERMARK_MAX_VARIANT_DIM, neededTarget);
    const scale = maxSrc > maxDim ? maxDim / maxSrc : 1;
    const varW = Math.max(1, Math.round(srcW * scale));
    const varH = Math.max(1, Math.round(srcH * scale));

    const off = document.createElement("canvas");
    off.width = varW;
    off.height = varH;
    const ctx = off.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    ctx.clearRect(0, 0, varW, varH);
    ctx.drawImage(imgEl, 0, 0, varW, varH);

    const imgData = ctx.getImageData(0, 0, varW, varH);
    const d = imgData.data;
    for (let i = 0; i < d.length; i += 4) {
      if (d[i + 3] === 0) continue;
      const r = d[i], g = d[i + 1], b = d[i + 2];
      if (isNeutralRgb(r, g, b)) {
        const inv = invertNeutralRgb(r, g, b);
        d[i] = inv[0];
        d[i + 1] = inv[1];
        d[i + 2] = inv[2];
      }
    }
    ctx.putImageData(imgData, 0, 0);
    return off.toDataURL("image/png");
  } catch (e) {
    return null;
  }
}

function evaluateTextWatermark(wm, bgData, sampleW, sampleH, actualW) {
  if (!wm || !bgData || sampleW <= 0 || sampleH <= 0 || actualW <= 0) return null;
  const lineCount = Math.max(1, wm.textLines.length);
  const lineFracs = wm.textLines.map((_, idx) =>
    Math.min(1, Math.max(0.05, wm.getLineWidth(idx) / actualW))
  );
  const lightRgb = [255, 255, 255];
  const darkRgb = [15, 18, 22];
  let lightReadable = 0;
  let darkReadable = 0;
  let lightSum = 0;
  let darkSum = 0;
  let totalCount = 0;

  for (let sy = 0; sy < sampleH; sy++) {
    const lineIdx = Math.min(lineCount - 1, Math.floor((sy / sampleH) * lineCount));
    const maxX = Math.ceil(lineFracs[lineIdx] * sampleW);
    for (let sx = 0; sx < maxX; sx++) {
      const p = (sy * sampleW + sx) * 4;
      if (bgData[p + 3] < 128) continue;
      totalCount++;
      const bgRgb = [bgData[p], bgData[p + 1], bgData[p + 2]];
      const bgLum = relativeLuminance(bgRgb);
      const lightCr = contrastRatio(relativeLuminance(blendRgb(lightRgb, 0.95, bgRgb)), bgLum);
      const darkCr = contrastRatio(relativeLuminance(blendRgb(darkRgb, 0.95, bgRgb)), bgLum);
      if (lightCr >= WATERMARK_CONTRAST_THRESHOLD) lightReadable++;
      if (darkCr >= WATERMARK_CONTRAST_THRESHOLD) darkReadable++;
      lightSum += lightCr;
      darkSum += darkCr;
    }
  }
  if (!totalCount) return null;

  const lightFrac = lightReadable / totalCount;
  const darkFrac = darkReadable / totalCount;
  const lightMean = lightSum / totalCount;
  const darkMean = darkSum / totalCount;

  const useDark =
    lightFrac < 1 - WATERMARK_LOW_CONTRAST_FRACTION &&
    (darkFrac > lightFrac + 0.05 || (darkFrac === lightFrac && lightFrac < 0.50 && darkMean > lightMean));
  const selectedLowFrac = 1 - (useDark ? darkFrac : lightFrac);

  return {
    fill: useDark ? WATERMARK_TEXT_DARK : WATERMARK_TEXT_LIGHT,
    isDark: useDark,
    needsEdge: selectedLowFrac >= WATERMARK_LOW_CONTRAST_FRACTION,
  };
}

function rgbToHls(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b);
  let h, l = (max + min) / 2, s;
  if (max === min) {
    h = s = 0;
  } else {
    const d = max - min;
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    switch (max) {
      case r: h = (g - b) / d + (g < b ? 6 : 0); break;
      case g: h = (b - r) / d + 2; break;
      case b: h = (r - g) / d + 4; break;
    }
    h /= 6;
  }
  return [h, l, s];
}

function hlsToRgb(h, l, s) {
  let r, g, b;
  if (s === 0) {
    r = g = b = l;
  } else {
    const hue2rgb = (p, q, t) => {
      if (t < 0) t += 1;
      if (t > 1) t -= 1;
      if (t < 1 / 6) return p + (q - p) * 6 * t;
      if (t < 1 / 2) return q;
      if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6;
      return p;
    };
    const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
    const p = 2 * l - q;
    r = hue2rgb(p, q, h + 1 / 3);
    g = hue2rgb(p, q, h);
    b = hue2rgb(p, q, h - 1 / 3);
  }
  return [r * 255, g * 255, b * 255];
}

function adjustLightness(rgb, deltaL) {
  const [h, l, s] = rgbToHls(rgb[0], rgb[1], rgb[2]);
  const newL = Math.max(0, Math.min(1, l + deltaL));
  return hlsToRgb(h, newL, s);
}

function recolorStreakDataUri(srcDataUri, accentHex) {
  return new Promise((resolve) => {
    if (!srcDataUri || typeof document === "undefined") {
      resolve(srcDataUri);
      return;
    }
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      try {
        const c = document.createElement("canvas");
        c.width = img.width;
        c.height = img.height;
        const ctx = c.getContext("2d");
        ctx.drawImage(img, 0, 0);
        const imgData = ctx.getImageData(0, 0, c.width, c.height);
        const data = imgData.data;
        const [tr, tg, tb] = hexToRgb(accentHex);
        for (let i = 0; i < data.length; i += 4) {
          const r = data[i], g = data[i + 1], b = data[i + 2], a = data[i + 3];
          if (a === 0) continue;
          // Colour intensity (brightest channel), so a bright red streak stays bright in the accent colour.
          // Luma made red streaks ~70% darker and they vanished on dark or red photos (owner 2026-10-24).
          const v = Math.max(r, g, b) / 255.0;
          data[i] = Math.max(0, Math.min(255, Math.round(v * tr)));
          data[i + 1] = Math.max(0, Math.min(255, Math.round(v * tg)));
          data[i + 2] = Math.max(0, Math.min(255, Math.round(v * tb)));
        }
        ctx.putImageData(imgData, 0, 0);
        resolve(c.toDataURL("image/png"));
      } catch (e) {
        resolve(srcDataUri);
      }
    };
    img.onerror = () => resolve(srcDataUri);
    img.src = srcDataUri;
  });
}

const LOOK_HEX = /^#[0-9A-Fa-f]{6}$/;
// Accepts a plain hex string (old callers, one more release) or a look object.
// Returns {primary, secondary, badge, badgeText, quoteMarks, streak} with upper-case hex, or null.
function normalizeLook(input) {
  let src = null;
  if (typeof input === "string") src = { primary: input };
  else if (input && typeof input === "object") src = input;
  if (!src || typeof src.primary !== "string" || !LOOK_HEX.test(src.primary)) return null;
  const pick = (v, fb) => (typeof v === "string" && LOOK_HEX.test(v) ? v.toUpperCase() : fb);
  const autoInk = (hex) => (relativeLuminance(hexToRgb(hex)) > 0.5 ? "#0B0B0B" : "#FFFFFF");
  const primary = src.primary.toUpperCase();
  const secondary = pick(src.secondary, primary);
  const badge = pick(src.badge, primary);
  const badgeText = pick(src.badgeText, autoInk(badge));
  const quoteMarks = pick(src.quoteMarks, badge);
  const streak = src.streak !== false;
  return { primary, secondary, badge, badgeText, quoteMarks, streak };
}

function adaptTemplateForAccent(templateJson, lookOrHex) {
  if (!templateJson) return templateJson;
  const look = normalizeLook(lookOrHex);
  const tpl = JSON.parse(JSON.stringify(templateJson));
  if (!look) return tpl;

  const isDarkInk = (hex) => relativeLuminance(hexToRgb(hex)) <= 0.5;
  const gradStops = (hex) => [
    { offset: 0, color: rgbToHex(...adjustLightness(hexToRgb(hex), 0.06)) },
    { offset: 1, color: rgbToHex(...adjustLightness(hexToRgb(hex), -0.06)) },
  ];
  const strokeOf = (hex) => {
    const s = adjustLightness(hexToRgb(hex), 0.25);
    return `rgba(${Math.round(s[0])},${Math.round(s[1])},${Math.round(s[2])},0.55)`;
  };
  const secRgb = hexToRgb(look.secondary);
  const glow = `rgba(${secRgb[0]},${secRgb[1]},${secRgb[2]},0.40)`;
  const noShadow = { color: "rgba(0,0,0,0)", blur: 0, offsetX: 0, offsetY: 0 };
  const tabInk = look.quoteMarks === look.badge
    ? look.badgeText
    : (relativeLuminance(hexToRgb(look.quoteMarks)) > 0.5 ? "#0B0B0B" : "#FFFFFF");
  const hasSubtitleBadge = (tpl.objects || []).some((o) => o && o.placeholderRole === "subtitleBadge");

  for (const obj of (tpl.objects || [])) {
    if (!obj) continue;
    const role = obj.placeholderRole;
    if (role === "title") {
      obj.titleAccentColor = look.secondary;
      // Recolour a glow only when the template has one; never add it (owner 2026-10-23: no glow on text).
      if (obj.titleHighlightGlow) {
        const blur = typeof obj.titleHighlightGlow.blur === "number" ? obj.titleHighlightGlow.blur : 10;
        obj.titleHighlightGlow = { color: glow, blur };
      }
    } else if (role === "caption") {
      if (obj.titleAccentColor) {
        obj.titleAccentColor = look.secondary;
      }
      if (obj.captionHighlightGlow) {
        const blur = typeof obj.captionHighlightGlow.blur === "number"
          ? obj.captionHighlightGlow.blur
          : 8;
        obj.captionHighlightGlow = { color: glow, blur };
      }
    } else if (role === "subtitle") {
      if (obj.titleAccentColor) {
        obj.titleAccentColor = look.secondary;
      }
      if (hasSubtitleBadge) {
        obj.fill = look.badgeText;
        if (isDarkInk(look.badgeText)) {
          obj.shadow = { color: "rgba(0,0,0,0)", blur: 0, offsetX: 0, offsetY: 0 };
        }
      }
    } else if (role === "labelBadge") {
      if (obj.fill && typeof obj.fill === "object" && obj.fill.colorStops) {
        obj.fill.colorStops = gradStops(look.badge);
        obj.stroke = strokeOf(look.badge);
      } else {
        obj.fill = look.badge;
      }
      obj.discussionFill = look.badge;
      obj.hotFill = look.badge;
    } else if (role === "label") {
      obj.fill = look.badgeText;
      obj.discussionColor = look.badgeText;
      obj.hotColor = look.badgeText;
      if (isDarkInk(look.badgeText)) {
        obj.shadow = { color: "rgba(0,0,0,0)", blur: 0, offsetX: 0, offsetY: 0 };
      }
    } else if (role === "subtitleBadge") {
      obj.fill = look.badge;
    } else if (role === "quoteIcon") {
      if (Array.isArray(obj.objects)) {
        for (const child of obj.objects) {
          if (!child) continue;
          const ctype = child.type;
          if (ctype === "rect") {
            if (child.fill && typeof child.fill === "object" && child.fill.colorStops) {
              child.fill.colorStops = gradStops(look.quoteMarks);
              child.stroke = strokeOf(look.quoteMarks);
            } else {
              child.fill = look.quoteMarks;
            }
          } else if (ctype === "path") {
            child.fill = tabInk;
            if (isDarkInk(tabInk)) {
              child.shadow = { color: "rgba(0,0,0,0)", blur: 0, offsetX: 0, offsetY: 0 };
            }
          } else if (ctype === "image") {
            if (look.streak === false) {
              child.visible = false;
            }
          }
        }
      } else {
        obj.fill = look.quoteMarks;
      }
    }
  }
  return tpl;
}

window.normalizeLook = normalizeLook;
window.adaptTemplateForAccent = adaptTemplateForAccent;
window.recolorStreakDataUri = recolorStreakDataUri;

window.renderTemplate = function renderTemplate(args) {
  const { templateJson, width, height, title, subtitle, caption, label, watermark, watermarkImage, watermarkSide, watermarkWidth, imageSrc, imageSrcs, focusPoints, imageZooms, accent } = args;

  // Watermark drawn on EVERY design (branding), top corner, on top of everything.
  // An IMAGE (logo) takes priority when provided; otherwise a text handle.
  // Samples underlying pixels to adapt neutral glyph polarity or apply a fine
  // shape-following edge shadow without any rectangular backing plate.
  async function addWatermark(canvas) {
    const loadFabricImage = (uri) =>
      new Promise((res) =>
        fabric.Image.fromURL(uri, (im) => res(im && im.width ? im : null), { crossOrigin: "anonymous" })
      );

    if (watermarkImage) {
      const img = await loadFabricImage(watermarkImage);
      if (img) {
        const targetW = Math.round(width * (watermarkWidth || 0.20)); // the brand's size, ~20% of the canvas width by default
        const targetH = img.height * (targetW / img.width);
        // The brand's corner, or the other one when a head stands there (backend card_layout).
        const logoLeft = watermarkSide === "right" ? Math.round(width * 0.95) - targetW : Math.round(width * 0.05);
        const logoTop = Math.round(width * 0.045);
        const uiScale = width / 1080;

        let finalImg = img;
        let variant = "original";
        let shadow = makeSubtleWatermarkShadow(false, uiScale);
        try {
          const imgEl = typeof img.getElement === "function" ? img.getElement() : img._element;
          const logoInfo = sampleLogoRgba(imgEl, targetW, targetH);
          if (logoInfo && !logoInfo.empty) {
            const bgData = sampleCanvasRect(
              canvas, width, height,
              logoLeft, logoTop, targetW, targetH,
              logoInfo.sampleW, logoInfo.sampleH
            );
            if (bgData) {
              const res = evaluateLogoVariants(logoInfo.data, bgData);
              if (res) {
                if (res.variant === "neutral-inverted") {
                  const invUri = buildNeutralInvertedLogo(imgEl, targetW, targetH, outScale);
                  if (invUri) {
                    const invImg = await loadFabricImage(invUri);
                    if (invImg) {
                      finalImg = invImg;
                      variant = "neutral-inverted";
                    }
                  }
                }
                shadow = res.needsEdge ? makeLogoEdgeShadow(res.edgeIsLight, uiScale) : null;
              }
            }
          }
        } catch (e) {
          finalImg = img;
          variant = "original";
          shadow = makeSubtleWatermarkShadow(false, uiScale);
        }

        const scX = targetW / finalImg.width;
        const scY = targetH / finalImg.height;
        finalImg.set({
          left: logoLeft,
          top: logoTop,
          scaleX: scX,
          scaleY: scY,
          opacity: 1,
          selectable: false,
          watermarkRole: "logo",
          watermarkVariant: variant,
          shadow,
        });
        canvas.add(finalImg);
        canvas.renderAll();
        return;
      }
    }
    const wmText = watermark ? String(watermark).trim() : "";
    if (wmText) {
      // Textbox (not Text) so long watermark strings wrap instead of running
      // off the canvas edge. Auto-fit: shrink the font until the text wraps
      // to at most 2 lines within the box, so a short handle stays big and a
      // longer tagline (e.g. a full sentence) shrinks and wraps to 2 lines.
      const uiScale = width / 1080;
      const wm = new fabric.Textbox(wmText.toUpperCase(), {
        left: Math.round(width * 0.052),
        top: Math.round(width * 0.045),
        width: Math.round(width * 0.6),
        fontFamily: "Poppins",
        fontWeight: "bold",
        fontSize: Math.round(width * 0.032),
        lineHeight: 1.15,
        fill: WATERMARK_TEXT_LIGHT,
        charSpacing: 60,
        selectable: false,
        watermarkRole: "text",
        shadow: makeSubtleWatermarkShadow(false, uiScale),
      });
      wm.initDimensions();
      while (wm.textLines.length > 2 && wm.fontSize > 10) {
        wm.set("fontSize", wm.fontSize - 1);
        wm.initDimensions();
      }

      try {
        const actualW = Math.min(wm.width, Math.max(1, Math.ceil(wm.calcTextWidth())));
        const actualH = Math.max(1, Math.ceil(wm.height));
        const sampleW = Math.max(1, Math.min(WATERMARK_MAX_SAMPLE_DIM, actualW));
        const sampleH = Math.max(1, Math.min(WATERMARK_MAX_SAMPLE_DIM, actualH));
        const bgData = sampleCanvasRect(
          canvas, width, height,
          wm.left, wm.top, actualW, actualH,
          sampleW, sampleH
        );
        if (bgData) {
          const res = evaluateTextWatermark(wm, bgData, sampleW, sampleH, actualW);
          if (res) {
            wm.set("fill", res.fill);
            wm.set(
              "shadow",
              res.needsEdge
                ? makeLogoEdgeShadow(res.isDark, uiScale)
                : makeSubtleWatermarkShadow(res.isDark, uiScale)
            );
          }
        }
      } catch (e) {
        // Keep default light fill + subtle shadow on sampling errors.
      }

      canvas.add(wm);
      canvas.renderAll();
    }
  }
  const finalize = async (canvas) => {
    await addWatermark(canvas);
    return canvas.toDataURL({ format: "png", multiplier: outScale });
  };
  // Output multiplier — renders the canvas at `scale`× its design size for a
  // sharper, higher-resolution PNG (e.g. 2 → 2160×2700 for a 1080×1350 design).
  const outScale = Number(args.scale) > 0 ? Number(args.scale) : 1;

  // Parse **highlight** markers → clean text + the char ranges to accent-colour.
  // The copywriter wraps the words to emphasise in ** ** (chosen from the news).
  function parseMarks(raw) {
    const ranges = [];
    let out = "";
    let i = 0;
    while (i < raw.length) {
      if (raw[i] === "*" && raw[i + 1] === "*") {
        const end = raw.indexOf("**", i + 2);
        if (end < 0) { out += raw.slice(i); break; }
        const seg = raw.slice(i + 2, end);
        const start = out.length;
        out += seg;
        ranges.push([start, out.length]);
        i = end + 2;
      } else {
        out += raw[i];
        i++;
      }
    }
    return { text: out, ranges };
  }
  const applyCase = (t, mode) =>
    mode === "uppercase" ? t.toUpperCase()
    : mode === "lowercase" ? t.toLowerCase()
    : mode === "capitalize" ? t.replace(/(^|\s)(\S)/g, (m, sep, ch) => sep + ch.toUpperCase())
    : t;

  return new Promise((resolve, reject) => {
    // If accent is set and template opts in, adapt template and streak
    const prepTemplate = async () => {
      let tpl = templateJson;
      const look = normalizeLook(accent);
      if (look && templateJson && templateJson.accentFollowsFanpage) {
        tpl = adaptTemplateForAccent(templateJson, look);
        // Recolor streak image in quoteIcon if present (skip hidden ones)
        for (const obj of (tpl.objects || [])) {
          if (obj.placeholderRole === "quoteIcon") {
            for (const child of (obj.objects || [])) {
              if (child.type === "image" && child.src && child.visible !== false) {
                child.src = await recolorStreakDataUri(child.src, look.quoteMarks);
              }
            }
          }
        }
      }
      return tpl;
    };

    // Ensure Montserrat weights 700, 800, and 900 are fully loaded before layout calculations
    const ensureFonts = (typeof document !== "undefined" && document.fonts)
      ? Promise.all([
          document.fonts.load("700 44px Montserrat"),
          document.fonts.load("800 64px Montserrat"),
          document.fonts.load("800 76px Montserrat"),
          document.fonts.load("800 78px Montserrat"),
          document.fonts.load("900 64px Montserrat"),
          document.fonts.load("900 76px Montserrat"),
        ])
      : Promise.resolve();

    Promise.all([ensureFonts, prepTemplate()]).then(([_, finalTemplateJson]) => {
      const canvas = new fabric.StaticCanvas("c", { width, height });

      canvas.loadFromJSON(finalTemplateJson, () => {
        try {
          const objects = canvas.getObjects();

        // ── Title placeholder ──
        // Auto-fit: the placeholder's designed height is the budget; if the
        // injected headline wraps taller than that, step the font size down.
        const titleObj = objects.find((o) => o.placeholderRole === "title");
        if (titleObj && title) {
          // titleTextTransform: "uppercase" | "lowercase" | "capitalize";
          // legacy templates may carry titleUppercase=true instead
          const mode = titleObj.titleTextTransform || (titleObj.titleUppercase ? "uppercase" : null);
          // Parse **...** markers → clean text + per-word red ranges (case
          // transform preserves indices since it doesn't change length).
          const parsed = parseMarks(String(title));
          const text = applyCase(parsed.text, mode);
          // Auto-fit: the template fontSize is the MAX; shrink until the block
          // fits the area (maxHeight) AND no line is wider than the box (a long
          // word must never spill past the frame). So short headlines stay big
          // and long ones scale down — always filling the width, never overflowing.
          // Auto-fit: the template fontSize is the MAX. Shrink until the block
          // fits the area (maxHeight) AND fabric no longer has to auto-expand the
          // box width — which it does when a single word is wider than the box
          // (that expansion is what caused text to spill past the frame). So
          // short headlines stay big, long ones scale down, none overflow.
          const maxHeight = typeof titleObj.titleGrowMaxHeight === "number" ? titleObj.titleGrowMaxHeight : titleObj.height;
          const minReadableFontSize = typeof titleObj.titleMinReadableFontSize === "number" ? titleObj.titleMinReadableFontSize : null;
          const fixedW = titleObj.width;
          titleObj.set({ text, styles: {} });
          titleObj.set("width", fixedW);
          titleObj.initDimensions();
          // First pass: prefer stopping at titleMinReadableFontSize if configured
          if (minReadableFontSize && titleObj.fontSize > minReadableFontSize) {
            while ((titleObj.height > maxHeight || titleObj.width > fixedW + 1) && titleObj.fontSize > minReadableFontSize) {
              const step = titleObj.titleFontSizeStep || 2;
              titleObj.set("fontSize", Math.max(minReadableFontSize, titleObj.fontSize - step));
              titleObj.set("width", fixedW);
              titleObj.initDimensions();
            }
          }
          // Second pass / standard pass: if still overflowing, keep shrinking down to 12 (never truncate)
          while ((titleObj.height > maxHeight || titleObj.width > fixedW + 1) && titleObj.fontSize > 12) {
            const step = titleObj.titleFontSizeStep || 2;
            titleObj.set("fontSize", titleObj.fontSize - step);
            titleObj.set("width", fixedW);   // undo fabric's word-overflow auto-expand
            titleObj.initDimensions();
          }
          // Opt-in line-count preference (e.g. Mode 4 discussion cards, user
          // request 2026-08-16): the height-fit loop above only shrinks until
          // the block fits its box, which for a tall box can happily settle
          // on 4+ comfortably-sized lines. When titlePreferMaxLines is set:
          //   1) try to reach `target` (2) lines, but not below
          //      titlePreferredMinFontSize — a readability floor, so a
          //      2-line result isn't forced smaller than necessary just to
          //      hit the number.
          //   2) if `target` isn't reachable within that floor, fall back to
          //      the largest font that gave <= titleFallbackMaxLines (3)
          //      lines during the descent above.
          //   3) if the text STILL doesn't fit `fallback` lines (or overflows
          //      the box) even at the readable floor, keep shrinking past
          //      it — all the way to the absolute floor (12) if truly
          //      needed. The text is NEVER truncated (explicit, repeated
          //      user requirement, 2026-08-16 round 3: full text always,
          //      shrink the font instead, never let it touch the badge above
          //      or spill outside the canvas) — a smaller-than-ideal font on
          //      an unrealistically long headline is preferable to losing
          //      words. This mirrors the ORIGINAL height/width-fit loop
          //      above (same floor, same maxHeight/fixedW bounds), so the
          //      result is guaranteed to stay inside the box — which is what
          //      keeps it off the badge (positioned relative to this box's
          //      final top, computed further down) and off the canvas edge.
          //      A real AI question (capped at ~90 chars by the copywriter)
          //      fits within `fallback` lines well above the readable floor
          //      and never reaches this last tier.
          if (titleObj.titlePreferMaxLines) {
            const target = titleObj.titlePreferMaxLines;
            const fallback = titleObj.titleFallbackMaxLines || target + 1;
            const preferredMinFontSize = titleObj.titlePreferredMinFontSize || 55;
            let fallbackFontSize = null;
            while (titleObj.textLines.length > target && titleObj.fontSize > preferredMinFontSize) {
              if (titleObj.textLines.length <= fallback && fallbackFontSize === null) {
                fallbackFontSize = titleObj.fontSize;
              }
              const step = titleObj.titleFontSizeStep || 2;
              titleObj.set("fontSize", titleObj.fontSize - step);
              titleObj.set("width", fixedW);
              titleObj.initDimensions();
            }
            if (titleObj.textLines.length > target) {
              titleObj.set("fontSize", fallbackFontSize !== null ? fallbackFontSize : preferredMinFontSize);
              titleObj.set("width", fixedW);
              titleObj.initDimensions();
            }
            // Last-resort tier: never truncate. Keep the FULL text and keep
            // shrinking past the readable floor until it both (a) fits
            // <= fallback lines and (b) stays within the box's designed
            // area — same guarantee the original fit loop above provides.
            while (
              (titleObj.textLines.length > fallback || titleObj.height > maxHeight || titleObj.width > fixedW + 1) &&
              titleObj.fontSize > 12
            ) {
              titleObj.set("fontSize", titleObj.fontSize - 2);
              titleObj.set("width", fixedW);
              titleObj.initDimensions();
            }
          }
          titleObj.set("width", fixedW);
          const accent = titleObj.titleAccentColor;
          if (accent && parsed.ranges.length) {
            // Word-highlight: colour exactly the **marked** words (news-driven).
            for (const [s, e] of parsed.ranges) titleObj.setSelectionStyles({ fill: accent }, s, e);
          } else if (accent) {
            // Legacy two-tone fallback: split by wrapped lines — top half base
            // fill, bottom half accent (single line splits at the midpoint word).
            let start = -1;
            const lineCount = titleObj.textLines.length;
            if (lineCount > 1) {
              const splitLine = Math.ceil(lineCount / 2);
              for (let i = 0; i < text.length; i++) {
                if (titleObj.get2DCursorLocation(i, false).lineIndex >= splitLine) { start = i; break; }
              }
            } else {
              const sp = text.indexOf(" ", Math.floor(text.length / 2));
              if (sp >= 0) start = sp + 1;
            }
            if (start > 0 && start < text.length) {
              titleObj.setSelectionStyles({ fill: accent }, start, text.length);
            }
          }
          // Bottom-anchor: keep the headline's BOTTOM edge fixed (just above the
          // subtitle) and let it grow UPWARD. Short headlines sit low near the
          // subtitle instead of floating with a gap; the font stays big (only the
          // fit loop above shrinks it if it would overflow the overlay area).
          if (typeof titleObj.titleAnchorBottom === "number") {
            titleObj.set("top", titleObj.titleAnchorBottom - titleObj.height);
          }

          // Section 17: two-layer render when titleHighlightGlow is set and there are highlight ranges
          if (titleObj.titleHighlightGlow && accent && parsed.ranges.length) {
            // 1) Base layer: highlighted ranges get transparent fill
            for (const [s, e] of parsed.ranges) {
              titleObj.setSelectionStyles({ fill: "rgba(0,0,0,0)" }, s, e);
            }
            // 2) Highlight layer: clone properties, default transparent fill, accent fill for highlight ranges
            const glow = titleObj.titleHighlightGlow;
            const hlShadow = new fabric.Shadow({
              color: glow.color || "rgba(232,54,43,0.75)",
              blur: typeof glow.blur === "number" ? glow.blur : 14,
              offsetX: 0,
              offsetY: 0,
            });
            const hlLayer = new fabric.Textbox(text, {
              fontFamily: titleObj.fontFamily,
              fontSize: titleObj.fontSize,
              fontWeight: titleObj.fontWeight,
              lineHeight: titleObj.lineHeight,
              charSpacing: titleObj.charSpacing,
              textAlign: titleObj.textAlign,
              width: titleObj.width,
              left: titleObj.left,
              top: titleObj.top,
              originX: titleObj.originX,
              originY: titleObj.originY,
              fill: "rgba(0,0,0,0)",
              shadow: hlShadow,
              selectable: false,
            });
            for (const [s, e] of parsed.ranges) {
              hlLayer.setSelectionStyles({ fill: accent }, s, e);
            }
            titleObj.initDimensions();
            hlLayer.initDimensions();
            hlLayer.followsTitle = true;
            // Insert directly above titleObj in canvas stacking order
            const titleIdx = canvas.getObjects().indexOf(titleObj);
            canvas.insertAt(hlLayer, titleIdx + 1, false);
          }

          // Section 19 & 20: RGB-split chroma fringe on WHITE text (titleChromaShift)
          if (titleObj.titleChromaShift && typeof titleObj.titleChromaShift.px === "number") {
            const shift = titleObj.titleChromaShift;
            const px = shift.px;
            const leftColor = shift.left || "rgba(255,40,40,0.55)";
            const rightColor = shift.right || "rgba(60,255,255,0.55)";
            const blur = typeof shift.blur === "number" ? shift.blur : 3;

            const makeChromaCopy = (offsetPx, fringeColor) => {
              const copyShadow = blur > 0
                ? new fabric.Shadow({
                    color: fringeColor,
                    blur,
                    offsetX: 0,
                    offsetY: 0,
                  })
                : null;
              const copy = new fabric.Textbox(text, {
                fontFamily: titleObj.fontFamily,
                fontSize: titleObj.fontSize,
                fontWeight: titleObj.fontWeight,
                lineHeight: titleObj.lineHeight,
                charSpacing: titleObj.charSpacing,
                textAlign: titleObj.textAlign,
                width: titleObj.width,
                left: titleObj.left + offsetPx,
                top: titleObj.top,
                originX: titleObj.originX,
                originY: titleObj.originY,
                fill: fringeColor,
                shadow: copyShadow,
                selectable: false,
              });
              if (accent && parsed.ranges.length) {
                for (const [s, e] of parsed.ranges) {
                  copy.setSelectionStyles({ fill: "rgba(0,0,0,0)" }, s, e);
                }
              }
              copy.initDimensions();
              return copy;
            };

            const leftCopy = makeChromaCopy(-px, leftColor);
            const rightCopy = makeChromaCopy(px, rightColor);
            leftCopy.followsTitle = true;
            rightCopy.followsTitle = true;

            // Insert both copies directly BELOW the base white layer
            const curIdx = canvas.getObjects().indexOf(titleObj);
            canvas.insertAt(leftCopy, curIdx, false);
            canvas.insertAt(rightCopy, curIdx + 1, false);
          }
        }

        // ── Label badge (Mode 4 discussion cards): "DISCUSSION" / "HOT TAKE" ──
        // A coloured pill above the big question, no trailing colon. Default
        // colours (overridable per template via labelBadge.discussionFill/
        // hotFill and label.discussionColor/hotColor) match both labels to
        // the SAME highlight colour as the rest of the template — Mode 4's
        // badge is meant to read as "this template's accent", not a
        // DISCUSSION-vs-HOT-TAKE colour code. The pill hugs the text width
        // and is anchored a fixed gap above the (already positioned) headline.
        const labelObj = objects.find((o) => o.placeholderRole === "label");
        const labelBadge = objects.find((o) => o.placeholderRole === "labelBadge");
        if (labelObj && label) {
          const isHot = /HOT/i.test(String(label));
          const mode = labelObj.titleTextTransform || "uppercase";
          // No trailing colon (user preference, 2026-08-16) — just "DISCUSSION" / "HOT TAKE".
          const raw = String(label).trim().replace(/:$/, "");
          labelObj.set({ text: applyCase(raw, mode), styles: {} });
          labelObj.initDimensions();
          if (!labelBadge || !labelBadge.labelKeepFill) {
            labelObj.set("fill", isHot
              ? (labelObj.hotColor || "#ffffff")
              : (labelObj.discussionColor || "#111111"));
          }

          const padX = typeof labelObj.labelPadX === "number" ? labelObj.labelPadX : 24;
          const padY = typeof labelObj.labelPadY === "number" ? labelObj.labelPadY : 12;
          const gap = typeof labelObj.labelGap === "number" ? labelObj.labelGap : 26;

          // Anchor above the headline when there is one; otherwise leave the
          // label where the template placed it.
          if (titleObj && title) {
            const bottom = titleObj.top - gap;
            labelObj.set("top", bottom - labelObj.height);
          }
          // Measure with Fabric after fonts are loaded: set wide box so it does not wrap
          labelObj.set({ width: 2000 });
          labelObj.initDimensions();
          const textW = Math.ceil(labelObj.calcTextWidth());
          const centered = labelObj.textAlign === "center";
          if (centered) {
            labelObj.set({ width: textW + 2, left: Math.round(width / 2 - (textW + 2) / 2) });
          } else {
            labelObj.set({ width: textW + 2 });
          }
          labelObj.initDimensions();
          if (labelObj.textLines.length > 1) {
            // Safety: widen and re-center if word wrap occurred
            const w2 = Math.ceil(labelObj.calcTextWidth()) + 20;
            labelObj.set({ width: w2, left: centered ? Math.round(width / 2 - w2 / 2) : labelObj.left });
            labelObj.initDimensions();
          }
          if (labelBadge) {
            const naturalW = (textW + 2) + padX * 2;
            const badgeW = typeof labelBadge.labelFixedWidth === "number"
              ? Math.max(labelBadge.labelFixedWidth, naturalW)
              : naturalW;
            const badgeH = typeof labelBadge.labelFixedHeight === "number"
              ? labelBadge.labelFixedHeight
              : labelObj.height + padY * 2;
            // Rounded corners. labelRadius on the badge (px) overrides; -1 or
            // "pill" → fully rounded (radius = half the height); default is a
            // tasteful rounded corner scaled to the badge height.
            let radius;
            if (labelBadge.labelRadius === "pill" || labelBadge.labelRadius === -1) {
              radius = badgeH / 2;
            } else if (typeof labelBadge.labelRadius === "number") {
              radius = labelBadge.labelRadius;
            } else {
              radius = Math.round(badgeH * 0.28);
            }
            const badgeProps = {
              width: badgeW,
              height: badgeH,
              rx: radius,
              ry: radius,
              left: centered ? Math.round(width / 2 - badgeW / 2) : labelObj.left - padX,
              top: labelObj.top - padY,
            };
            if (!labelBadge.labelKeepFill) {
              badgeProps.fill = isHot
                ? (labelBadge.hotFill || "#8e1b1b")
                : (labelBadge.discussionFill || "#f2c300");
            }
            labelBadge.set(badgeProps);
            if (centered) {
              // Vertically centre labelObj inside labelBadge
              labelObj.set("top", labelBadge.top + Math.round((badgeH - labelObj.height) / 2));
            }
          }
        } else if (labelObj) {
          labelObj.set({ visible: false });
          if (labelBadge) labelBadge.set({ visible: false });
        }

        // ── Subtitle placeholder (smaller caption; same **red** word markers) ──
        const subObj = objects.find((o) => o.placeholderRole === "subtitle");
        let subDeltaY = 0;
        if (subObj && subtitle) {
          const mode = subObj.titleTextTransform || null;
          const parsed = parseMarks(String(subtitle));
          const text = applyCase(parsed.text, mode);
          const origH = subObj.height;
          const origBottom = subObj.top + origH;
          const designedFontSize = subObj.fontSize;
          const minFloor = typeof subObj.subtitleMinFontSize === "number"
            ? subObj.subtitleMinFontSize
            : Math.max(22, Math.round(0.75 * designedFontSize));
          const maxLines = typeof subObj.subtitleMaxLines === "number"
            ? subObj.subtitleMaxLines
            : 2;

          subObj.set({ text, styles: {} });
          subObj.initDimensions();

          // If text doesn't fit on <= maxLines at designed size, step down to minFloor
          while (subObj.textLines.length > maxLines && subObj.fontSize > minFloor) {
            subObj.set("fontSize", subObj.fontSize - 1);
            subObj.initDimensions();
          }

          // If still overflowing maxLines at minFloor, keep shrinking down to 14
          while (subObj.textLines.length > maxLines && subObj.fontSize > 14) {
            subObj.set("fontSize", subObj.fontSize - 1);
            subObj.initDimensions();
          }

          // Box grows upward: keep bottom edge fixed
          subObj.set("top", origBottom - subObj.height);
          subDeltaY = Math.max(0, subObj.height - origH);

          const accent = subObj.titleAccentColor;
          if (accent) {
            for (const [s, e] of parsed.ranges) subObj.setSelectionStyles({ fill: accent }, s, e);
          }

          // ── Name badge: hug the subtitle text's actual width (e.g. a
          // pill behind "TOTO WOLFF") instead of a fixed box that's either
          // too tight for a long name or leaves an odd gap for a short one.
          // Re-compute height and top from the (possibly 2-line) subtitle and keep centred.
          const badge = objects.find((o) => o.placeholderRole === "subtitleBadge");
          if (badge) {
            const textW = subObj.calcTextWidth();
            const pad = typeof badge.badgePadX === "number" ? badge.badgePadX : 80;
            const newW = Math.max(badge.height, textW + pad);
            const cx = badge.left + badge.width / 2;
            const padY = typeof badge.badgePadY === "number" ? badge.badgePadY : 20;
            const newH = Math.max(badge.height, subObj.height + padY);
            badge.set({
              width: newW,
              height: newH,
              left: cx - newW / 2,
              top: subObj.top + (subObj.height - newH) / 2,
            });
          }
        } else if (subObj) {
          subObj.set({ visible: false });
          const badge = objects.find((o) => o.placeholderRole === "subtitleBadge");
          if (badge) badge.set({ visible: false });
        }

        // Move title and dependent objects up by subDeltaY if subtitle grew upward
        if (subDeltaY > 0 && titleObj) {
          if (typeof titleObj.titleAnchorBottom === "number") {
            titleObj.titleAnchorBottom -= subDeltaY;
          }
          titleObj.set("top", titleObj.top - subDeltaY);

          // Move highlight layer and chroma copies that follow the title
          for (const obj of canvas.getObjects()) {
            if (obj.followsTitle) obj.set("top", obj.top - subDeltaY);
          }

          // Re-anchor label and labelBadge if they sit above title
          if (labelObj && labelObj.visible !== false) {
            const gap = typeof labelObj.labelGap === "number" ? labelObj.labelGap : 26;
            const bottom = titleObj.top - gap;
            labelObj.set("top", bottom - labelObj.height);
            if (labelBadge && labelBadge.visible !== false) {
              const padY = typeof labelObj.labelPadY === "number" ? labelObj.labelPadY : 12;
              const badgeH = labelBadge.height;
              labelBadge.set("top", labelObj.top - padY);
              labelObj.set("top", labelBadge.top + Math.round((badgeH - labelObj.height) / 2));
            }
          }
        }

        // ── Caption placeholder (small descriptive line under the name/badge;
        // same **red** word markers) — e.g. "on Lewis Hamilton's success, and
        // Kim Kardashian" under a "TOTO WOLFF" name badge ──
        const captionObj = objects.find((o) => o.placeholderRole === "caption");
        if (captionObj && caption) {
          const mode = captionObj.titleTextTransform || null;
          const parsed = parseMarks(String(caption));
          const text = applyCase(parsed.text, mode);
          const origH = captionObj.height;
          const origBottom = captionObj.top + origH;
          const designedFontSize = captionObj.fontSize;
          const minFloor = typeof captionObj.captionMinFontSize === "number"
            ? captionObj.captionMinFontSize
            : Math.max(22, Math.round(0.75 * designedFontSize));
          const maxLines = typeof captionObj.captionMaxLines === "number"
            ? captionObj.captionMaxLines
            : 2;

          captionObj.set({ text, styles: {} });
          captionObj.initDimensions();

          while (captionObj.textLines.length > maxLines && captionObj.fontSize > minFloor) {
            captionObj.set("fontSize", captionObj.fontSize - 1);
            captionObj.initDimensions();
          }

          while (captionObj.textLines.length > maxLines && captionObj.fontSize > 14) {
            captionObj.set("fontSize", captionObj.fontSize - 1);
            captionObj.initDimensions();
          }

          // Grow upward: keep bottom edge fixed
          captionObj.set("top", origBottom - captionObj.height);

          const accent = captionObj.titleAccentColor;
          if (accent) {
            for (const [s, e] of parsed.ranges) captionObj.setSelectionStyles({ fill: accent }, s, e);
          }
          // Section 17: two-layer render for caption when captionHighlightGlow is set and there are highlights
          if (captionObj.captionHighlightGlow && accent && parsed.ranges.length) {
            for (const [s, e] of parsed.ranges) {
              captionObj.setSelectionStyles({ fill: "rgba(0,0,0,0)" }, s, e);
            }
            const glow = captionObj.captionHighlightGlow;
            const hlShadow = new fabric.Shadow({
              color: glow.color || "rgba(232,54,43,0.6)",
              blur: typeof glow.blur === "number" ? glow.blur : 8,
              offsetX: 0,
              offsetY: 0,
            });
            const hlLayer = new fabric.Textbox(text, {
              fontFamily: captionObj.fontFamily,
              fontSize: captionObj.fontSize,
              fontWeight: captionObj.fontWeight,
              lineHeight: captionObj.lineHeight,
              charSpacing: captionObj.charSpacing,
              textAlign: captionObj.textAlign,
              width: captionObj.width,
              left: captionObj.left,
              top: captionObj.top,
              originX: captionObj.originX,
              originY: captionObj.originY,
              fill: "rgba(0,0,0,0)",
              shadow: hlShadow,
              selectable: false,
            });
            for (const [s, e] of parsed.ranges) {
              hlLayer.setSelectionStyles({ fill: accent }, s, e);
            }
            captionObj.initDimensions();
            hlLayer.initDimensions();
            const capIdx = canvas.getObjects().indexOf(captionObj);
            canvas.insertAt(hlLayer, capIdx + 1, false);
          }

          // Section 19 & 20: RGB-split chroma fringe on caption (captionChromaShift)
          if (captionObj.captionChromaShift && typeof captionObj.captionChromaShift.px === "number") {
            const shift = captionObj.captionChromaShift;
            const px = shift.px;
            const leftColor = shift.left || "rgba(255,40,40,0.5)";
            const rightColor = shift.right || "rgba(60,255,255,0.5)";
            const blur = typeof shift.blur === "number" ? shift.blur : 3;

            const makeCaptionChromaCopy = (offsetPx, fringeColor) => {
              const copyShadow = blur > 0
                ? new fabric.Shadow({
                    color: fringeColor,
                    blur,
                    offsetX: 0,
                    offsetY: 0,
                  })
                : null;
              const copy = new fabric.Textbox(text, {
                fontFamily: captionObj.fontFamily,
                fontSize: captionObj.fontSize,
                fontWeight: captionObj.fontWeight,
                lineHeight: captionObj.lineHeight,
                charSpacing: captionObj.charSpacing,
                textAlign: captionObj.textAlign,
                width: captionObj.width,
                left: captionObj.left + offsetPx,
                top: captionObj.top,
                originX: captionObj.originX,
                originY: captionObj.originY,
                fill: fringeColor,
                shadow: copyShadow,
                selectable: false,
              });
              if (accent && parsed.ranges.length) {
                for (const [s, e] of parsed.ranges) {
                  copy.setSelectionStyles({ fill: "rgba(0,0,0,0)" }, s, e);
                }
              }
              copy.initDimensions();
              return copy;
            };

            const leftCopy = makeCaptionChromaCopy(-px, leftColor);
            const rightCopy = makeCaptionChromaCopy(px, rightColor);

            // Insert both copies directly BELOW the base caption layer
            const curCapIdx = canvas.getObjects().indexOf(captionObj);
            canvas.insertAt(leftCopy, curCapIdx, false);
            canvas.insertAt(rightCopy, curCapIdx + 1, false);
          }
        } else if (captionObj) {
          // No caption data for this job (the common case for quote cards —
          // design_caption is rarely populated) — hide the placeholder
          // instead of leaving the template's own seed/sample text (e.g.
          // "Caption goes here, a short line of context under the name")
          // baked into the final PNG. Same "no value = no element" rule
          // already applied to the watermark above.
          captionObj.set({ visible: false });
        }

        // ── Quote icon: hug the text like the scrim does ──
        // A short quote sits lower (less height needed above the bottom
        // anchor), so a static icon position would leave a growing gap;
        // anchor it a fixed distance above titleObj's actual post-fit top.
        const quoteIcon = objects.find((o) => o.placeholderRole === "quoteIcon");
        if (quoteIcon && titleObj) {
          const gap = typeof quoteIcon.iconGap === "number" ? quoteIcon.iconGap : 20;
          quoteIcon.set("top", titleObj.top - gap - quoteIcon.height);
          // tab and streak are tinted in prepTemplate from look.quoteMarks
        }

        // ── Text scrim: keep the dark overlay hugging the TEXT only ──
        // A rect with placeholderRole "scrim" is resized so its top sits just
        // above the topmost text element (pill/badge, quoteIcon, or headline) and it
        // runs to the canvas bottom, so the gradient never darkens far above the text
        // regardless of how many lines the headline wraps to. The linear-gradient
        // stretches with it.
        const scrim = objects.find((o) => o.placeholderRole === "scrim");
        if (scrim && titleObj) {
          const pad = typeof scrim.scrimPad === "number" ? scrim.scrimPad : 70;
          let highestY = titleObj.top;
          if (labelObj && labelObj.visible !== false) highestY = Math.min(highestY, labelObj.top);
          if (labelBadge && labelBadge.visible !== false) highestY = Math.min(highestY, labelBadge.top);
          if (quoteIcon && quoteIcon.visible !== false) highestY = Math.min(highestY, quoteIcon.top);
          const topY = Math.max(0, highestY - pad);
          const h = height - topY;
          scrim.set({ top: topY, height: h });
          if (scrim.fill && scrim.fill.coords) {
            scrim.fill.coords.y1 = 0;
            scrim.fill.coords.y2 = h;
            scrim.set("dirty", true);
          }
        }

        // ── Image slot placeholders (image, image_2, image_3, …) ──
        // Back-compat: single imageSrc → the "image" slot. imageSrcs (array)
        // maps by index: image→0, image_2→1, image_N→N-1.
        const srcs = Array.isArray(imageSrcs) && imageSrcs.length
          ? imageSrcs
          : (imageSrc ? [imageSrc] : []);
        const imageSlots = objects.filter(
          (o) => typeof o.placeholderRole === "string" && /^image(_\d+)?$/.test(o.placeholderRole)
        );
        if (!imageSlots.length || !srcs.length) {
          canvas.renderAll();
          resolve(finalize(canvas));
          return;
        }

        const pairs = [];
        for (const slot of imageSlots) {
          const role = slot.placeholderRole;
          const idx = role === "image" ? 0 : parseInt(role.split("_")[1], 10) - 1;
          if (srcs[idx]) pairs.push([slot, srcs[idx], idx]);
        }

        Promise.all(
          pairs.map(
            ([slot, src, si]) =>
              new Promise((res, rej) => {
                fabric.Image.fromURL(
                  src,
                  (img) => (img && img.width ? res([slot, img, si]) : rej(new Error("image failed to load"))),
                  { crossOrigin: "anonymous" }
                );
              })
          )
        )
          .then((loaded) => {
            for (const [slot, img, si] of loaded) {
              const slotW = slot.getScaledWidth();
              const slotH = slot.getScaledHeight();
              const cx = slot.left + slotW / 2;
              const cy = slot.top + slotH / 2;
              const idx = canvas.getObjects().indexOf(slot);
              // Extra corrective zoom on top of the base cover-fit scale (e.g.
              // a split-pair half whose subject's face renders smaller than
              // its partner's — see design_images.py's face-size matching).
              // Still clamped below like the base case, so it can only zoom
              // IN further (crop tighter), never reveal space outside the
              // slot's cover-fit bounds.
              const paramZoom = (Array.isArray(imageZooms) && imageZooms[si] > 0) ? imageZooms[si] : 1;
              const slotZoom = typeof slot.imageZoom === "number" && slot.imageZoom > 0 ? slot.imageZoom : 1;
              const zoom = paramZoom * slotZoom;
              const scale = Math.max(slotW / img.width, slotH / img.height) * zoom;
              const iw = img.width * scale;
              const ih = img.height * scale;
              // Focus point (fraction of image, e.g. the detected face). Position
              // the image so the focus lands at the slot centre, then clamp so the
              // slot stays fully covered — keeps the face in frame instead of a
              // blind geometric-centre crop. Default: slightly above centre.
              const fp = (Array.isArray(focusPoints) && focusPoints[si]) || [0.5, 0.42];
              let left = cx - fp[0] * iw;
              let top = cy - fp[1] * ih;
              left = Math.min(slot.left, Math.max(slot.left + slotW - iw, left));
              top = Math.min(slot.top, Math.max(slot.top + slotH - ih, top));
              img.set({
                left,
                top,
                originX: "left",
                originY: "top",
                scaleX: scale,
                scaleY: scale,
                selectable: false,
              });
              // Circle/ellipse slots clip to a circle (e.g. the round inset in
              // "GP Today" cards); everything else clips to the slot rect.
              const isCircle = slot.type === "circle" || slot.type === "ellipse";
              img.clipPath = isCircle
                ? new fabric.Circle({
                    left: cx,
                    top: cy,
                    radius: Math.min(slotW, slotH) / 2,
                    originX: "center",
                    originY: "center",
                    absolutePositioned: true,
                  })
                : new fabric.Rect({
                    left: slot.left,
                    top: slot.top,
                    width: slotW,
                    height: slotH,
                    absolutePositioned: true,
                  });
              canvas.remove(slot);
              canvas.insertAt(img, idx < 0 ? canvas.getObjects().length : idx, false);
            }
            canvas.renderAll();
            resolve(finalize(canvas));
          })
          .catch(reject);
        } catch (err) {
          reject(err);
        }
      });
    }).catch(reject);
  });
};
