"use strict";

const twitch = window.Twitch.ext;
const $ = (id) => document.getElementById(id);
let token = "";

$("pair").addEventListener("click", async () => {
  $("pair").disabled = true;
  try {
    const response = await fetch(`${window.STAGE_RELAY}/v1/pair`, {
      method: "POST", headers: { Authorization: `Bearer ${token}` },
    });
    const data = await response.json();
    if (!data.code) throw new Error(data.error);
    $("code").value = data.code;
    $("code").hidden = false;
    $("code").select();
    $("note").textContent = "Copy the whole code. Keep it to yourself: it lets an app act as your stage.";
  } catch (error) {
    $("note").textContent = `Could not get a code: ${error.message}`;
  }
  $("pair").disabled = false;
});

twitch.onContext((context) => {
  if (context.theme) document.documentElement.classList.toggle("dark", context.theme === "dark");
});
twitch.onAuthorized((auth) => {
  token = auth.token;
  $("pair").disabled = false;
});
