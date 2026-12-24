// Pure helpers for the relay: token checks and message checks. No Cloudflare
// APIs here, so `node --test` covers them.

const decoder = new TextDecoder();

function fromBase64(text) {
  const plain = text.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(plain), (c) => c.charCodeAt(0));
}

export function toBase64Url(bytes) {
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/**
 * The claims of a Twitch Extension token, or null when it is not genuine.
 * Twitch signs them with the extension's secret (base64, HS256).
 */
export async function verifyToken(token, secret, now = Date.now()) {
  try {
    const [head, body, signature, extra] = token.split(".");
    if (!signature || extra !== undefined) return null;
    if (JSON.parse(decoder.decode(fromBase64(head))).alg !== "HS256") return null;
    const key = await crypto.subtle.importKey(
      "raw", fromBase64(secret), { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
    const genuine = await crypto.subtle.verify(
      "HMAC", key, fromBase64(signature), new TextEncoder().encode(`${head}.${body}`));
    if (!genuine) return null;
    const claims = JSON.parse(decoder.decode(fromBase64(body)));
    if (!(claims.exp * 1000 > now)) return null;
    if (!/^\d{1,20}$/.test(claims.channel_id) || typeof claims.opaque_user_id !== "string") return null;
    return claims;
  } catch {
    return null;
  }
}

export async function sha256(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return toBase64Url(new Uint8Array(digest));
}

export function pairingCode(origin, channel, key) {
  const json = JSON.stringify({ u: origin, c: channel, k: key });
  return `tts1.${toBase64Url(new TextEncoder().encode(json))}`;
}

const strings = (list, count, length) =>
  (Array.isArray(list) ? list : []).filter((s) => typeof s === "string")
    .slice(0, count).map((s) => s.slice(0, length));

/** What the app told us to show in the panel, trimmed to safe sizes. */
export function cleanHello(msg) {
  return {
    title: typeof msg.title === "string" ? msg.title.slice(0, 60) : "",
    lines: strings(msg.lines, 6, 80),
    items: strings(msg.items, 12, 20),
    side: msg.side === "left" ? "left" : "right",
    cooldown: Math.min(600, Math.max(0, Number(msg.cooldown) || 0)),
  };
}

const unit = (n) => typeof n === "number" && n >= 0 && n <= 1;

/** A viewer's request as the message for the app, or null when malformed. */
export function toAppMessage(action, body, hello, viewer) {
  if (action === "throw") {
    if (!hello.items.includes(body.item)) return null;
    const msg = { t: "throw", item: body.item, k: viewer };
    if (unit(body.x) && unit(body.y)) Object.assign(msg, { x: body.x, y: body.y });
    return msg;
  }
  if (action === "say") {
    const known = Number.isInteger(body.line) && body.line >= 0 && body.line < hello.lines.length;
    return known ? { t: "say", line: body.line } : null;
  }
  return null;
}

/** Per-viewer cooldowns, in memory. */
export class Cooldowns {
  constructor() { this.last = new Map(); }

  /** Seconds left to wait; 0 means go, and starts the next cooldown. */
  take(key, seconds, now = Date.now()) {
    const left = (this.last.get(key) ?? -Infinity) + seconds * 1000 - now;
    if (left > 0) return left / 1000;
    if (this.last.size > 5000) this.last.clear();
    this.last.set(key, now);
    return 0;
  }
}
