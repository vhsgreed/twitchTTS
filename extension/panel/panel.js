"use strict";

const twitch = window.Twitch.ext;
const $ = (id) => document.getElementById(id);
const NAMES = { tomato: "Tomato", egg: "Egg", rose: "Rose" };
const SAY_SECONDS = 8;

let token = "";
let item = "";
let ready = true;

async function call(path, body) {
  const headers = { Authorization: `Bearer ${token}` };
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(window.STAGE_RELAY + path, {
    method: body ? "POST" : "GET", headers, body: body && JSON.stringify(body),
  });
  return { status: response.status, data: await response.json() };
}

function close(why) {
  $("show").hidden = true;
  $("closed").hidden = false;
  $("why").textContent = why;
  $("again").hidden = false;
}

function pick(name) {
  item = name;
  for (const button of $("items").children) {
    const on = button.dataset.item === name;
    button.setAttribute("aria-checked", String(on));
    button.tabIndex = on ? 0 : -1;
  }
}

/** Everything shown comes from the streamer's app, so it can change live. */
function draw(state) {
  $("title").textContent = state.title;
  document.body.classList.toggle("left", state.side === "left");

  const items = state.items.filter((name) => NAMES[name]);
  $("items").replaceChildren(...items.map((name) => {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.item = name;
    button.setAttribute("role", "radio");
    button.setAttribute("aria-label", NAMES[name]);
    const img = document.createElement("img");
    img.src = `art/${name}.svg`;
    img.alt = "";
    button.append(img);
    button.addEventListener("click", () => pick(name));
    return button;
  }));
  pick(items.includes(item) ? item : items[0]);

  $("lines").hidden = state.lines.length === 0;
  $("line-list").replaceChildren(...state.lines.map((line, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = line;
    button.addEventListener("click", () => say(index));
    return button;
  }));
  $("closed").hidden = true;
  $("show").hidden = false;
}

async function load() {
  $("again").hidden = true;
  $("why").textContent = "Looking for the stage...";
  try {
    const { data } = await call("/v1/state");
    if (data.online) draw(data);
    else close("The stage is closed. It opens when the stream does.");
  } catch {
    close("Could not reach the stage. Check your connection.");
  }
}

/** Send one action. Returns true when it is on its way to the stream. */
async function act(path, body, sent) {
  try {
    const { status, data } = await call(path, body);
    if (status === 200) $("status").textContent = sent;
    else if (status === 429) $("status").textContent = `Wait ${Math.ceil(data.wait)} s and try again.`;
    else if (status === 503) close("The stage just closed.");
    else $("status").textContent = "That did not work. Reload the page and try again.";
    return status === 200;
  } catch {
    $("status").textContent = "Could not reach the stage. Try again.";
    return false;
  }
}

function fly(x, y) {
  const box = $("screen").getBoundingClientRect();
  const img = document.createElement("img");
  img.className = "fly";
  img.src = `art/${item}.svg`;
  img.alt = "";
  img.style.left = `${x * 100}%`;
  img.style.top = `${y * 100}%`;
  $("screen").append(img);
  img.animate([
    { transform: `translate(${(0.5 - x) * box.width}px, ${(1.2 - y) * box.height}px) scale(2.4)` },
    { transform: "rotate(400deg) scale(.8)", offset: 0.7 },
    { transform: "rotate(400deg) scale(1.5, .7)", opacity: 0 },
  ], { duration: 600, easing: "ease-out" }).finished.finally(() => img.remove());
}

$("screen").addEventListener("click", async (event) => {
  if (!ready) return;
  ready = false;
  const box = $("screen").getBoundingClientRect();
  const body = { item };
  // A keyboard press has no position: the app aims at the character.
  const aimed = event.detail > 0;
  const x = aimed ? (event.clientX - box.left) / box.width : 0.5;
  const y = aimed ? (event.clientY - box.top) / box.height : 0.5;
  if (aimed) Object.assign(body, { x: Math.min(1, Math.max(0, x)), y: Math.min(1, Math.max(0, y)) });
  $("screen").classList.add("thrown");
  fly(x, y);
  await act("/v1/throw", body, "Thrown! Watch the stream in a few seconds.");
  ready = true;
});

$("items").addEventListener("keydown", (event) => {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
  if (!step) return;
  event.preventDefault();
  const all = [...$("items").children];
  const next = all[(all.findIndex((b) => b.dataset.item === item) + step + all.length) % all.length];
  pick(next.dataset.item);
  next.focus();
});

async function say(index) {
  const buttons = [...$("line-list").children];
  buttons.forEach((b) => { b.disabled = true; });
  const sent = await act("/v1/say", { line: index }, "Listen to the stream in a few seconds.");
  setTimeout(() => buttons.forEach((b) => { b.disabled = false; }), sent ? SAY_SECONDS * 1000 : 1000);
}

$("again").addEventListener("click", load);
twitch.onContext((context) => {
  if (context.theme) document.documentElement.classList.toggle("dark", context.theme === "dark");
});
twitch.onAuthorized((auth) => {
  const first = !token;
  token = auth.token; // Twitch renews it about every hour
  if (first) load();
});
