# The Stage as a Twitch Extension

A panel under the stream where viewers aim tomatoes at the voice and make it
say lines you wrote. It is optional: `!tomato` in chat works without any of
this (see [the Stage](../README.md#the-stage-let-viewers-throw-tomatoes-at-the-voice)).

## How a click reaches your PC

```
panel on Twitch --HTTPS--> relay on Cloudflare <--WebSocket-- twitchTTS on your PC --> OBS
```

The app connects *out* to the relay, so your PC has no open port. The relay
checks Twitch's signature on every click, applies the cooldowns and passes on
the click. It stores two things per channel: a hash of the pairing key, and
what the panel should show.

**Cost.** The relay fits Cloudflare's free plan: 100,000 requests a day for
[Workers](https://developers.cloudflare.com/workers/platform/pricing/) and
100,000 for
[Durable Objects](https://developers.cloudflare.com/durable-objects/platform/pricing/).
A throw is one of each, plus an occasional browser permission check. Opening
the panel costs the same as a throw. The app's connection sleeps on
Cloudflare's side while nobody clicks. Past the limit, clicks fail until
00:00 UTC; chat commands keep working.

## Set it up

You need a Twitch account with two-factor sign-in, a Cloudflare account, and
[Node.js](https://nodejs.org).

1. **Create the extension.** In the
   [Twitch console](https://dev.twitch.tv/console/extensions), create an
   extension of type **Panel**. Copy its **extension secret** from the
   extension's settings: the base64 one, not the API client secret.
2. **Start the relay.** `wrangler` asks you to sign in to Cloudflare, then
   prints the relay's address.

   ```bash
   cd extension/relay
   npm install
   npx wrangler deploy
   npx wrangler secret put EXTENSION_SECRET   # paste the extension secret
   ```

3. **Pack the panel** with that address:

   ```bash
   python extension/pack.py https://twitchtts-stage.YOU.workers.dev
   ```

4. **Fill in the version** in the Twitch console:
   - Asset Hosting: panel viewer path `panel.html`, panel height `496`,
     config path `config.html`. Upload `extension/twitchtts-stage.zip`.
   - Capabilities: add the relay's address to **Allowlist for URL Fetching
     Domains**.
   - Access: add the test accounts that may see it.
5. **Move it to Hosted Test**, install it on your channel, and open its
   configuration page. Get a pairing code and paste it in Twitch TTS under
   **Options... > Stage > Extension code**.
6. **Activate** the extension as a panel.

In Hosted Test only the accounts you listed see the panel. Showing it to
everyone needs Twitch's
[review](https://dev.twitch.tv/docs/extensions/life-cycle/).

## What the panel shows

The app sends the panel's heading, lines and items when it connects, and
again when they change (`stage.panel_title` and `stage.lines` in
`config.json`). No new version or review is needed to change them.

There is no free text box on purpose. Twitch
[allows viewer text](https://dev.twitch.tv/docs/extensions/guidelines-and-policies/)
in an extension only from viewers who shared their Twitch identity, with
their name shown and a way for you to reject it. `!tts` in chat already
covers that.

## Work on it

`npx wrangler dev --var EXTENSION_SECRET:$(printf test | base64)` runs the
relay on your PC, and `node --test` in `extension/relay` runs its tests.

## Where it could go

1. **Regulars.** With shared identity, throws carry names and the character
   remembers who fed it and who pelted it.
2. **A pet.** The character gets hungry, grows and sulks between streams,
   and learns phrases from chat.
3. **More to throw**, and things that change the voice for a while: helium,
   a slap, a whisper potion.
4. **Bits** for the big stuff, such as a piano.
5. **A panel that tunes itself.** The app already decides the heading and
   lines, so a stream tuner can test them against each other.
