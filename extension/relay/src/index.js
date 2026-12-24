// Stage relay: passes viewers' clicks in the Twitch Extension panel to the
// streamer's twitchTTS app.
//
//   panel --HTTPS--> Worker --> Channel (one per channel) --WebSocket--> app
//
// The app dials out, so nothing on the streamer's PC is reachable from the
// internet. While nobody clicks, the Channel hibernates: Cloudflare keeps the
// app's socket open and no compute time is used.

import { DurableObject } from "cloudflare:workers";
import {
  Cooldowns, cleanHello, pairingCode, sha256, toAppMessage, toBase64Url, verifyToken,
} from "./rules.js";

const CLOSE_REPLACED = 4000; // the app stops retrying on this code
const SAY_SECONDS = 8;       // same as SAY_COOLDOWN_SECONDS in stage.py
const MAX_BODY = 1024;

// Any page may call this: what counts is the signed token, not the origin.
const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "Authorization, Content-Type",
  "Access-Control-Allow-Methods": "GET, POST",
  "Access-Control-Max-Age": "86400",
};
const json = (data, status = 200) => Response.json(data, { status, headers: CORS });

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: CORS });
    const url = new URL(request.url);
    const route = `${request.method} ${url.pathname}`;
    const bearer = (request.headers.get("Authorization") || "").replace(/^Bearer /, "");

    if (route === "GET /v1/app") {
      const channel = url.searchParams.get("c") || "";
      if (!/^\d{1,20}$/.test(channel) || !bearer) return json({ error: "bad request" }, 400);
      return env.CHANNELS.get(env.CHANNELS.idFromName(channel)).fetch(request);
    }

    const action = { "GET /v1/state": "state", "POST /v1/throw": "throw",
                     "POST /v1/say": "say", "POST /v1/pair": "pair" }[route];
    if (!action) return json({ error: "not found" }, 404);
    if (!env.EXTENSION_SECRET) return json({ error: "EXTENSION_SECRET is not set" }, 500);
    const claims = await verifyToken(bearer, env.EXTENSION_SECRET);
    if (!claims) return json({ error: "bad token" }, 401);
    const channel = env.CHANNELS.get(env.CHANNELS.idFromName(claims.channel_id));

    if (action === "state") return json(await channel.state());
    if (action === "pair") {
      if (claims.role !== "broadcaster") return json({ error: "broadcaster only" }, 403);
      return json({ code: pairingCode(url.origin, claims.channel_id, await channel.pair()) });
    }
    let body = null;
    try {
      const text = await request.text();
      if (text.length <= MAX_BODY) body = JSON.parse(text);
    } catch { /* answered below */ }
    if (!body || typeof body !== "object") return json({ error: "bad request" }, 400);
    const result = await channel.act(action, body, claims.opaque_user_id);
    return json(result.body, result.status);
  },
};

export class Channel extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.cooldowns = new Cooldowns();
  }

  app() {
    return this.ctx.getWebSockets().find((ws) => ws.readyState === WebSocket.OPEN);
  }

  async state() {
    const hello = this.app() ? await this.ctx.storage.get("hello") : null;
    return hello ? { online: true, ...hello } : { online: false };
  }

  /** A new key for the app. The previous one stops working. */
  async pair() {
    const key = toBase64Url(crypto.getRandomValues(new Uint8Array(32)));
    await this.ctx.storage.put("key", await sha256(key));
    for (const ws of this.ctx.getWebSockets()) ws.close(1008, "paired again");
    return key;
  }

  async act(action, body, viewer) {
    const app = this.app();
    const hello = app && await this.ctx.storage.get("hello");
    if (!hello) return { status: 503, body: { error: "offline" } };
    const msg = toAppMessage(action, body, hello, viewer);
    if (!msg) return { status: 400, body: { error: "bad request" } };
    // Lines share one cooldown, because the voice can only say one at a time.
    const wait = action === "say"
      ? this.cooldowns.take("say", SAY_SECONDS)
      : this.cooldowns.take(viewer, hello.cooldown);
    if (wait) return { status: 429, body: { error: "slow down", wait } };
    app.send(JSON.stringify(msg));
    return { status: 200, body: { ok: true } };
  }

  /** The app connecting, with the key from its pairing code. */
  async fetch(request) {
    if (request.headers.get("Upgrade") !== "websocket") return json({ error: "websocket only" }, 426);
    const key = (request.headers.get("Authorization") || "").replace(/^Bearer /, "");
    const known = await this.ctx.storage.get("key");
    if (!known || known !== await sha256(key)) return json({ error: "bad key" }, 401);
    for (const ws of this.ctx.getWebSockets()) ws.close(CLOSE_REPLACED, "replaced");
    const [client, server] = Object.values(new WebSocketPair());
    this.ctx.acceptWebSocket(server);
    return new Response(null, { status: 101, webSocket: client });
  }

  async webSocketMessage(ws, message) {
    if (typeof message !== "string" || message.length > 4096) return;
    try {
      const msg = JSON.parse(message);
      if (msg?.t === "hello") await this.ctx.storage.put("hello", cleanHello(msg));
    } catch { /* not ours */ }
  }

  async webSocketClose(ws, code) {
    try { ws.close(code === 1006 || code === 1005 ? 1000 : code); } catch { /* already closed */ }
  }
}
