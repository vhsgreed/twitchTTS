import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import test from "node:test";
import { Cooldowns, cleanHello, pairingCode, toAppMessage, verifyToken } from "../src/rules.js";

const SECRET = Buffer.from("a test secret, not a real one").toString("base64");
const NOW = 1_800_000_000_000;
const CLAIMS = { channel_id: "123", opaque_user_id: "Uabc", role: "viewer", exp: NOW / 1000 + 60 };

function sign(claims, { secret = SECRET, alg = "HS256" } = {}) {
  const part = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
  const text = `${part({ alg, typ: "JWT" })}.${part(claims)}`;
  return `${text}.${createHmac("sha256", Buffer.from(secret, "base64")).update(text).digest("base64url")}`;
}

test("a token signed by Twitch is accepted", async () => {
  assert.deepEqual(await verifyToken(sign(CLAIMS), SECRET, NOW), CLAIMS);
});

test("forged, expired and malformed tokens are refused", async () => {
  const other = Buffer.from("someone else").toString("base64");
  const [head, , signature] = sign(CLAIMS).split(".");
  const swapped = Buffer.from(JSON.stringify({ ...CLAIMS, role: "broadcaster" })).toString("base64url");
  for (const token of [
    "", "a.b.c", "a.b", `${sign(CLAIMS)}.x`,
    `${head}.${swapped}.${signature}`,
    sign(CLAIMS, { secret: other }),
    sign(CLAIMS, { alg: "none" }),
    sign({ ...CLAIMS, exp: NOW / 1000 - 1 }),
    sign({ ...CLAIMS, exp: undefined }),
    sign({ ...CLAIMS, channel_id: "../x" }),
  ]) assert.equal(await verifyToken(token, SECRET, NOW), null, token);
});

test("only known items, lines and on-screen positions reach the app", () => {
  const hello = cleanHello({ items: ["tomato"], lines: ["hi"], title: 5, side: "up", cooldown: "x" });
  assert.deepEqual(hello, { title: "", lines: ["hi"], items: ["tomato"], side: "right", cooldown: 0 });
  const go = (action, body) => toAppMessage(action, body, hello, "U1");
  assert.deepEqual(go("throw", { item: "tomato", x: .5, y: 1, evil: 1 }),
    { t: "throw", item: "tomato", k: "U1", x: .5, y: 1 });
  assert.deepEqual(go("throw", { item: "tomato", x: 7, y: 0 }), { t: "throw", item: "tomato", k: "U1" });
  assert.deepEqual(go("say", { line: 0 }), { t: "say", line: 0 });
  assert.equal(go("throw", { item: "piano" }), null);
  for (const line of [1, -1, .5, "0", null]) assert.equal(go("say", { line }), null);
});

test("cooldowns are per key", () => {
  const c = new Cooldowns();
  assert.equal(c.take("a", 2, 1000), 0);
  assert.equal(c.take("a", 2, 2000), 1);
  assert.equal(c.take("b", 2, 2000), 0);
  assert.equal(c.take("a", 2, 3000), 0);
});

test("the pairing code matches what stage.py reads", () => {
  // The same string is in tests/test_stage.py.
  assert.equal(pairingCode("https://relay.example", "123", "k".repeat(43)),
    "tts1.eyJ1IjoiaHR0cHM6Ly9yZWxheS5leGFtcGxlIiwiYyI6IjEyMyIsImsiOiJra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2trIn0");
});
