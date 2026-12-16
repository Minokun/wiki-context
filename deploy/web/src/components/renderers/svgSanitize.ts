/**
 * Zero-dependency pure TypeScript SVG whitelist sanitizer.
 * Safe for execution in both browser and Node.js (`node --test`) environments.
 */

const ALLOWED_SVG_TAGS = new Set([
  "svg",
  "g",
  "defs",
  "symbol",
  "use",
  "title",
  "desc",
  "metadata",
  "style",
  "switch",
  "path",
  "rect",
  "circle",
  "ellipse",
  "line",
  "polyline",
  "polygon",
  "text",
  "tspan",
  "textpath",
  "lineargradient",
  "radialgradient",
  "stop",
  "pattern",
  "marker",
  "clippath",
  "mask",
  "filter",
  "feblend",
  "fecolormatrix",
  "fecomponenttransfer",
  "fecomposite",
  "feconvolvematrix",
  "fediffuselighting",
  "fedisplacementmap",
  "fedistantlight",
  "fedropshadow",
  "feflood",
  "fefunca",
  "fefuncb",
  "fefuncg",
  "fefuncr",
  "fegaussianblur",
  "femerge",
  "femergenode",
  "femorphology",
  "feoffset",
  "fepointlight",
  "fespecularlighting",
  "fespotlight",
  "fetile",
  "feturbulence",
  "a",
  "image",
]);

const STRIP_SUBTREE_TAGS = new Set([
  "script",
  "foreignobject",
  "iframe",
  "object",
  "embed",
  "applet",
  "frame",
  "frameset",
  "meta",
  "link",
  "base",
  "form",
  "input",
  "button",
  "textarea",
  "select",
  "audio",
  "video",
  "source",
  "html",
  "body",
  "head",
]);

const VOID_OR_COMMON_ALLOWED_ATTRS = new Set([
  "id",
  "class",
  "role",
  "aria-label",
  "aria-hidden",
  "aria-labelledby",
  "tabindex",
  "xmlns",
  "xmlns:xlink",
  "viewbox",
  "width",
  "height",
  "x",
  "y",
  "x1",
  "y1",
  "x2",
  "y2",
  "cx",
  "cy",
  "r",
  "rx",
  "ry",
  "dx",
  "dy",
  "d",
  "points",
  "pathlength",
  "transform",
  "transform-origin",
  "preserveaspectratio",
  "fill",
  "fill-opacity",
  "fill-rule",
  "stroke",
  "stroke-width",
  "stroke-opacity",
  "stroke-linecap",
  "stroke-linejoin",
  "stroke-miterlimit",
  "stroke-dasharray",
  "stroke-dashoffset",
  "opacity",
  "color",
  "display",
  "visibility",
  "overflow",
  "clip-path",
  "clip-rule",
  "mask",
  "filter",
  "marker-start",
  "marker-mid",
  "marker-end",
  "markerwidth",
  "markerheight",
  "markerunits",
  "refx",
  "refy",
  "orient",
  "font-family",
  "font-size",
  "font-weight",
  "font-style",
  "text-anchor",
  "dominant-baseline",
  "alignment-baseline",
  "letter-spacing",
  "word-spacing",
  "text-decoration",
  "writing-mode",
  "offset",
  "stop-color",
  "stop-opacity",
  "gradientunits",
  "gradienttransform",
  "spreadmethod",
  "patternunits",
  "patterntransform",
  "patterncontentunits",
  "clippathunits",
  "maskunits",
  "maskcontentunits",
  "filterunits",
  "primitiveunits",
  "in",
  "in2",
  "result",
  "mode",
  "type",
  "values",
  "stddeviation",
  "operator",
  "k1",
  "k2",
  "k3",
  "k4",
  "flood-color",
  "flood-opacity",
  "lighting-color",
  "surfaceScale",
  "surfacescale",
  "fx",
  "fy",
  "fr",
  "startoffset",
  "method",
  "spacing",
  "style",
  "data-id",
  "data-node",
  "data-edge",
]);

const URL_ATTRS = new Set(["href", "xlink:href", "src"]);
const PAINT_OR_REF_ATTRS = new Set([
  "fill",
  "stroke",
  "clip-path",
  "mask",
  "filter",
  "marker-start",
  "marker-mid",
  "marker-end",
]);
const SAFE_DATA_IMAGE_RE = /^data:image\/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=]+$/i;

function decodeHtmlEntities(input: string): string {
  return input
    .replace(/&#(\d+);?/g, (_, dec) => {
      const code = Number(dec);
      return Number.isFinite(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : "";
    })
    .replace(/&#x([0-9a-f]+);?/gi, (_, hex) => {
      const code = Number.parseInt(hex, 16);
      return Number.isFinite(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : "";
    })
    .replace(/&colon;/gi, ":")
    .replace(/&tab;/gi, "\t")
    .replace(/&newline;/gi, "\n")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&apos;/gi, "'");
}

function escapeAttr(val: string): string {
  return val
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function isSafeFragmentRef(val: string): boolean {
  return /^#[A-Za-z_][\w:.-]*$/.test(val.trim());
}

function isSafeSvgUrl(tagLower: string, rawVal: string): boolean {
  const decoded = decodeHtmlEntities(rawVal).replace(/[\u0000-\u0020\u007f]/g, "").trim();
  if (!decoded) return false;
  if (tagLower === "use") {
    return isSafeFragmentRef(decoded);
  }
  if (tagLower === "image") {
    return SAFE_DATA_IMAGE_RE.test(decoded);
  }
  if (tagLower === "a") {
    if (isSafeFragmentRef(decoded)) return true;
    if (/^https:\/\//i.test(decoded)) {
      try {
        return new URL(decoded).protocol === "https:";
      } catch {
        return false;
      }
    }
    return false;
  }
  return false;
}

function sanitizePaintOrRefValue(rawVal: string): string | null {
  const decoded = decodeHtmlEntities(rawVal).trim();
  if (/url\s*\(/i.test(decoded)) {
    const matches = decoded.match(/url\s*\(\s*([^)]+)\s*\)/gi) || [];
    for (const m of matches) {
      const inner = m
        .replace(/^url\s*\(/i, "")
        .replace(/\)$/, "")
        .trim()
        .replace(/^["']|["']$/g, "")
        .trim();
      if (!isSafeFragmentRef(inner)) {
        return null;
      }
    }
  }
  if (/(?:javascript|vbscript|data:text\/html|expression\s*\()/i.test(decoded.replace(/\s+/g, ""))) {
    return null;
  }
  return rawVal;
}

function sanitizeStyleText(css: string): string {
  const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, "");
  // Remove @import / @charset / @namespace rules
  let clean = withoutComments.replace(/@(?:import|charset|namespace)\b[^;]*(?:;|$)/gi, "");
  // Neutralize dangerous CSS functions/protocols
  clean = clean.replace(/expression\s*\([^)]*\)/gi, "none");
  clean = clean.replace(/-moz-binding\s*:[^;]*(;|$)/gi, "");
  clean = clean.replace(/behavior\s*:[^;]*(;|$)/gi, "");
  clean = clean.replace(/url\s*\(\s*(['"]?)([^)'"]*)\1\s*\)/gi, (_full, _q, target: string) => {
    const t = decodeHtmlEntities(target).replace(/[\u0000-\u0020]/g, "").trim();
    return isSafeFragmentRef(t) ? `url(${t})` : "none";
  });
  if (/(?:javascript|vbscript|data:text\/html)/i.test(decodeHtmlEntities(clean).replace(/[\u0000-\u0020]/g, ""))) {
    return "";
  }
  return clean;
}

interface ParsedAttr {
  name: string;
  value: string;
  hasValue: boolean;
}

function parseAttributes(attrSource: string): ParsedAttr[] {
  const attrs: ParsedAttr[] = [];
  let i = 0;
  const len = attrSource.length;

  while (i < len) {
    while (i < len && /[\s/]/.test(attrSource[i])) i += 1;
    if (i >= len) break;

    const nameStart = i;
    while (i < len && !/[\s=/>]/.test(attrSource[i])) i += 1;
    const name = attrSource.slice(nameStart, i);
    if (!name) {
      i += 1;
      continue;
    }

    while (i < len && /\s/.test(attrSource[i])) i += 1;
    if (i >= len || attrSource[i] !== "=") {
      attrs.push({ name, value: "", hasValue: false });
      continue;
    }
    i += 1; // skip '='
    while (i < len && /\s/.test(attrSource[i])) i += 1;

    let value = "";
    if (i < len && (attrSource[i] === '"' || attrSource[i] === "'")) {
      const quote = attrSource[i];
      i += 1;
      const valStart = i;
      while (i < len && attrSource[i] !== quote) i += 1;
      value = attrSource.slice(valStart, i);
      if (i < len && attrSource[i] === quote) i += 1;
    } else {
      const valStart = i;
      while (i < len && !/[\s>]/.test(attrSource[i])) i += 1;
      value = attrSource.slice(valStart, i);
    }
    attrs.push({ name, value, hasValue: true });
  }

  return attrs;
}

function sanitizeTagAttributes(tagLower: string, rawAttrs: string): string {
  const parsed = parseAttributes(rawAttrs);
  const kept: string[] = [];
  let hasXmlns = false;

  for (const attr of parsed) {
    const attrLower = attr.name.toLowerCase();
    // Strip all event handlers (on*)
    if (attrLower.startsWith("on")) continue;

    if (URL_ATTRS.has(attrLower)) {
      if (isSafeSvgUrl(tagLower, attr.value)) {
        kept.push(`${attr.name}="${escapeAttr(attr.value.trim())}"`);
      }
      continue;
    }

    if (!VOID_OR_COMMON_ALLOWED_ATTRS.has(attrLower)) continue;

    if (attrLower === "xmlns") hasXmlns = true;

    if (attrLower === "style") {
      const safeCss = sanitizeStyleText(attr.value);
      if (safeCss.trim()) {
        kept.push(`style="${escapeAttr(safeCss)}"`);
      }
      continue;
    }

    if (PAINT_OR_REF_ATTRS.has(attrLower)) {
      const safePaint = sanitizePaintOrRefValue(attr.value);
      if (safePaint !== null) {
        kept.push(`${attr.name}="${escapeAttr(safePaint)}"`);
      }
      continue;
    }

    if (attr.hasValue) {
      kept.push(`${attr.name}="${escapeAttr(attr.value)}"`);
    } else {
      kept.push(attr.name);
    }
  }

  if (tagLower === "svg" && !hasXmlns) {
    kept.unshift('xmlns="http://www.w3.org/2000/svg"');
  }

  return kept.length > 0 ? ` ${kept.join(" ")}` : "";
}

function findTagEnd(src: string, start: number): number {
  let quote: '"' | "'" | null = null;
  for (let i = start + 1; i < src.length; i += 1) {
    const ch = src[i];
    if (quote) {
      if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === ">") {
      return i;
    }
  }
  return -1;
}

/**
 * Sanitize an SVG string using a strict vector-element and attribute whitelist.
 * Strips <script>, <foreignObject>, <iframe>, event handlers (on*), javascript:/data:text/html URIs,
 * and dangerous CSS expressions.
 */
export function sanitizeSvg(rawSvg: string): string {
  const src = String(rawSvg || "")
    .replace(/<\?[\s\S]*?\?>/g, "")
    .replace(/<!DOCTYPE[\s\S]*?>/gi, "")
    .replace(/<!--[\s\S]*?-->/g, "");

  const svgStart = src.search(/<svg(?:\s|>|\/)/i);
  if (svgStart < 0) return "";

  let out = "";
  let i = svgStart;
  let stripDepth = 0;
  let stripTag = "";
  let inStyle = false;
  let styleBuf = "";
  let svgDepth = 0;
  let seenRootSvg = false;

  while (i < src.length) {
    const lt = src.indexOf("<", i);
    if (lt < 0) {
      if (stripDepth === 0 && seenRootSvg) {
        out += src.slice(i);
      }
      break;
    }

    if (lt > i) {
      const textChunk = src.slice(i, lt);
      if (inStyle && stripDepth === 0) {
        styleBuf += textChunk;
      } else if (stripDepth === 0 && seenRootSvg) {
        out += textChunk;
      }
    }

    // Handle CDATA inside style or svg safely
    if (src.startsWith("<![CDATA[", lt)) {
      const endCdata = src.indexOf("]]>", lt + 9);
      if (endCdata < 0) break;
      const cdataBody = src.slice(lt + 9, endCdata);
      if (inStyle && stripDepth === 0) {
        styleBuf += cdataBody;
      }
      i = endCdata + 3;
      continue;
    }

    const gt = findTagEnd(src, lt);
    if (gt < 0) break;

    const rawTagInner = src.slice(lt + 1, gt).trim();
    i = gt + 1;

    if (!rawTagInner || rawTagInner.startsWith("!")) continue;

    const isClosing = rawTagInner.startsWith("/");
    const isSelfClosing = !isClosing && rawTagInner.endsWith("/");
    const tagBody = (isClosing ? rawTagInner.slice(1) : isSelfClosing ? rawTagInner.slice(0, -1) : rawTagInner).trim();
    const spaceIdx = tagBody.search(/\s/);
    const tagName = spaceIdx < 0 ? tagBody : tagBody.slice(0, spaceIdx);
    const tagLower = tagName.toLowerCase();
    const attrPart = spaceIdx < 0 ? "" : tagBody.slice(spaceIdx + 1);

    if (stripDepth > 0) {
      if (!isClosing && !isSelfClosing && tagLower === stripTag) {
        stripDepth += 1;
      } else if (isClosing && tagLower === stripTag) {
        stripDepth -= 1;
        if (stripDepth === 0) stripTag = "";
      }
      continue;
    }

    if (inStyle) {
      if (isClosing && tagLower === "style") {
        out += `${sanitizeStyleText(styleBuf)}</style>`;
        inStyle = false;
        styleBuf = "";
      }
      continue;
    }

    if (STRIP_SUBTREE_TAGS.has(tagLower) || !ALLOWED_SVG_TAGS.has(tagLower)) {
      if (!isClosing && !isSelfClosing && STRIP_SUBTREE_TAGS.has(tagLower)) {
        stripDepth = 1;
        stripTag = tagLower;
      }
      continue;
    }

    if (isClosing) {
      out += `</${tagName}>`;
      if (tagLower === "svg") {
        svgDepth -= 1;
        if (svgDepth <= 0) break;
      }
      continue;
    }

    if (tagLower === "svg") {
      seenRootSvg = true;
      svgDepth += 1;
    }

    if (!seenRootSvg) continue;

    const safeAttrs = sanitizeTagAttributes(tagLower, attrPart);
    if (tagLower === "style" && !isSelfClosing) {
      inStyle = true;
      styleBuf = "";
      out += `<style${safeAttrs}>`;
    } else {
      out += `<${tagName}${safeAttrs}${isSelfClosing ? " /" : ""}>`;
      if (tagLower === "svg" && isSelfClosing) {
        svgDepth -= 1;
        if (svgDepth <= 0) break;
      }
    }
  }

  return seenRootSvg ? out : "";
}
