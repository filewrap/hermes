---
title: Live Voice (Telegram)
description: Hermes joins a Telegram group voice chat and talks live, with Gemini Live as ears and mouth and Hermes as the brain.
---

# Live Voice (Telegram)

Hermes can join a Telegram group voice chat and talk live. Gemini Live
provides the ears and mouth; Hermes stays the body and brain — joining,
leaving, memory, tools and approvals are all Hermes. When the voice
needs anything real (your data, files, history, an action), it calls
back into Hermes and speaks the answer.

Live Voice is global: one assistant session and one `voice_live`
config at the Hermes root, reachable from every group the assistant is
in. One voice chat at a time.

## Commands

- Tell Hermes in the group: "join the VC and talk to us" — it uses its
  `live_voice` tool itself (join, leave, status, call, schedule).
  The same VC control tools the voice uses in-call (`vc_participants`,
  `vc_invite`, `vc_mute`, `vc_unmute`, `vc_volume`, `vc_leave`,
  `vc_end`, `vc_title`, `vc_join_muted`, `vc_messages`, `vc_record`,
  `vc_invite_link`, `vc_message`) are also available to Hermes from
  text, bound to the same live session and assistant account; they act
  only on this chat's active call, and ending the call, muting others
  and recording stay owner-only.
- `/live` joins this group's voice chat directly. One rich status card
  is sent and edited in place through joining, joined, speaking, heard
  and left stages.
- `/live stop` stops only the live voice and leaves the call.
- `/live status` shows the live state as a rich card: a running/idle
  badge, participants total, chat name and id, and plain model, voice,
  transport and persona lines. Fields the manager does not report show
  as unknown.
- `/live test` (owner) runs the readiness self-test and reports it as
  a rich card: assistant session saved/authorized (and as whom),
  credential present/absent, voice bridge, model, voice, and whether
  live voice is ready to join. It never joins a call and never prints
  a secret.
- `/live settings` (owner) opens the Live settings card — in a group
  or in DM. It is also under **Live Voice** in the main `/settings`
  card; that row edits the same message into Live settings, and Back
  to settings returns to the main card.
- `/live call` in DM (owner only) rings you in a private Telegram
  call through the assistant account. Private-call audio runs over
  ntgcalls directly; treat it as beta until tested on your host.
- `/live schedule <when> [chat]` (owner) plans a join. `<when>` is
  `in 30m`, `in 2h`, `18:30`, `tomorrow 18:30`, or an ISO datetime
  like `2026-12-09 18:30`; append `daily` or `weekly` to repeat. The
  optional `[chat]` is a numeric chat id and defaults to this chat.
  `/live schedule list` lists plans with their ids, and
  `/live schedule cancel <id>` removes one. Plans are stored in
  `voice_live.schedules` in the global root config.

`/live` join/stop keep their owner/group rules; settings, test and
schedule are owner-only. Non-owner taps on the settings card are
refused plainly.

## Setup

1. Install the optional extra on the host (native wheels; the host also
   needs `libpulse`):

   ```bash
   pip install "hermes-agent[voice-live]"
   ```

2. Give Hermes an assistant **user** session — a bot account cannot
   join a group call; the user session is only the door key, identity
   and memory stay Hermes. Two ways, string wins when both are set:

   - **String session (portable):** set the
     `TELEGRAM_ASSISTANT_SESSION_STRING` secret (or
     `voice_live.assistant_session_string` in config). Paste and start;
     moving hosts needs no file copy.
   - **Session file:** save it at
     `$HERMES_HOME/voice/assistant.session` (mode `0600`).

   The feature is dormant until one exists and adapts automatically on
   restart. Treat the string like a password: never share or log it.
3. Gemini transport — pick one in settings or config:

   - **Gemini:** live voice reuses the host's existing
     `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) — no second key needed.
     Only set `voice_live.gemini_api_key` to override it.
   - **Luvi:** set `voice_live.token_url` (or the
     `GEMINI_LIVE_TOKEN_URL` secret) to an endpoint that answers a
     POST with `{"token": "..."}`. Hermes then connects
     token-authenticated over the v1beta constrained endpoint and
     caches the token. Warm-up and referer default to the
     endpoint's `/live` page; overrides:
     `GEMINI_LIVE_TOKEN_WARMUP_URL`, `GEMINI_LIVE_TOKEN_REFERER`,
     `GEMINI_LIVE_TOKEN_USER_AGENT`. If Luvi quota is
     exhausted (socket close 1011), Hermes retries once on
     Gemini when a key is present and stays on it for
     that session; `/live status` and `/live test` show the last
     transport used and quota state. Join failures render their
     plain reason on the live card.

   ```yaml
   voice_live:
     gemini_api_key: "..."   # or set GEMINI_API_KEY
     # transport: api_key    # or ephemeral_token
     # token_url: "https://..."
     # model: gemini-3.8-live  # default; name or number from the list below
     # voice: ""               # prebuilt voice name or preset number 1-30
     # persona: default        # see Personas below
     # modality: AUDIO         # or TEXT for transcript-only replies
     # max_minutes: 120
     # assistant_session: /path/to/assistant.session
     # assistant_session_string: "<telethon string session>"
   ```

Transcripts are saved under `$HERMES_HOME/voice/transcripts/`.

No paid plan is required: the default Live model is free-tier eligible
on a Google AI Studio key with no billing attached. Without billing
the key cannot be charged — exhausting the free quota returns an
error instead. Long calls continue automatically: session resumption
plus sliding-window context compression lift the per-session cap, and
the assistant account self-mutes between replies.

## Models

Free-tier Live models, selectable by name or number in settings or
config. Each row in the settings card shows its type and a plain fact
line; where a model's exact free limits are not documented, the card
says so instead of guessing.

| # | Model | Type | Plain fact |
|---|---|---|---|
| 1 | `gemini-3.8-live` (default) | standard | Free Live limit: 65k TPM. |
| 2 | `gemini-4-live` | standard | Free Live limit: 65k TPM. |
| 3 | `gemini-3.8-live-extended-thinking` | thinking | Exact free limits are not documented here. |
| 4 | `gemini-3.1-flash-live-preview` | standard | Preview model; exact free limits are not documented here. |
| 5 | `gemini-4-live-translate` | translate | Free translate limit: 20k TPM. |
| 6 | `gemini-3.5-transcribe-live` | transcribe | Exact free limits are not documented here. |
| 7 | `gemini-3.5-live-translate-preview` | translate | Preview model; free translate limit: 20k TPM. |
| 8 | `gemini-2.5-flash-native-audio-preview-12-2025` | standard | Luvi token model; the Luvi mint endpoint constrains its tokens to this model. |
| 9 | `gemini-2.5-flash-preview-native-audio-dialog` | standard | Luvi fallback model, returned by the Luvi mint endpoint beside its token model. |

Unknown future model names pass through untouched. The selected model
is listed first in settings and marked current.

On ephemeral-token transport, when the mint endpoint returns a
`model` (Luvi does) and the selected model is not a Luvi model, the
session automatically uses the mint-returned model — a constrained
token only works with that model — and `/live status` shows the
actual model used. A mint response without a model keeps the
selected model.

## Live settings page

`/live settings` (owner only, group or DM) opens the dedicated Live
settings card: status summary, assistant session, transport (Gemini
or Luvi), model, voice, persona, behaviour, features, and
a plain A-to-Z guide. Each section is its own submenu; the selected
value is listed first and marked current; search filters only this
card's rows. Tables carry no Actions column — controls are the inline
buttons under each table. Menu buttons carry the saved value
(`Transport · Luvi`, `Model · 3.8-live`, `Persona · Blunt`,
toggles as `Grounding · On`); model buttons are the model name
only, selected first in green. Secrets are shown as present/absent only
and are written to `voice_live.*` in the global root config.yaml,
never displayed. Changes apply on the next `/live`.

Pasting a secret in a group is visible to the group until the message
is deleted; DM is the safer place for session strings and keys.

### Voice and preview

The voice list is the 30 prebuilt Gemini voices, paginated, selected
first. Each row has a **▶ Preview** button beside the voice name: it
sends a new notice in that chat with the voice detail and a sample
voice note, so you hear it before choosing. **Set voice** lives on
the voice detail card. Previews are cached under
`voice/previews/<voice>.ogg` (`.wav` when the host has no ffmpeg) in
the global Hermes home and generated once over the selected transport
(Luvi or Gemini, quota fallback to the other side); if generation is
blocked, the card says the plain reason (quota, timeout, no
transport).

### Personas

`voice_live.persona` picks how the voice talks; the selected persona
is first in settings and marked current. Presets: Default Isha
(`default`), Blunt (`blunt`), Sweet (`sweet`), Professional
(`professional`), Funny/Bakchod (`funny`), Strict Teacher
(`strict_teacher`), Calm/Night (`calm`), and Custom (`custom`).
**Edit** on any persona replaces its text via
`voice_live.persona_texts[<key>]`; the edited text is used whenever
that persona is selected.

### Behaviour

Call behaviour toggles (`voice_live.behaviour`): `greet_on_join`,
`in_call_messages`, `self_mute`, `barge_in`, `transcript_save`,
`transcript_post`, and `announce_participants` (announces joins and
leaves in the call only), plus `voice_live.max_minutes`.

### Features

Feature toggles (`voice_live.*` directly):

- `grounding` — ground replies with search. Free tier: 5k grounded
  requests per month.
- `translate_mode` — translate speech live into
  `voice_live.translate_language` (set in the same submenu). Free
  translate limit: 20k TPM.
- `name_trigger` (beta) — only respond when the persona name is
  spoken.
- `auto_join` (beta) — join when the owner joins or starts a voice
  chat.
- `vision` (beta) — let Live Voice see images shown during the call.

## When something fails

- **Not saved** means that piece was never stored — add it in its
  settings section.
- **Saved but not authorized** means the assistant session died;
  generate a fresh string session and replace it.
- A failed `/live test` names the exact piece that is not ready.
- If the voice bridge is blocked, the host is missing the voice extra
  or its audio library; that is a host install step, not a settings
  change.
- A schedule time in the past or an unreadable time is refused
  plainly and nothing is stored.
<!--
  Docs section text for the local (no-Gemini) Live Voice pipeline.
  Intended home: the Live Voice feature page
  (apps/docs/content/en/user-guide/features/live-voice.md),
  as a section after the existing Gemini route description.
  Written to be pasted in; heading levels assume that placement.
-->

## Local pipeline (no Gemini) — beta

Live Voice has a second route that uses no Gemini at all. Hermes
stays the body and brain; two separate local services provide ears
and mouth: a sherpa-onnx ASR service turns speech into text, and a
Piper TTS service turns Hermes' reply text back into speech.

This route is **beta**. It is not proven until it has been measured
on the box (see Measurement) and heard working in a real voice chat.
Configuring it is not the same as it working.

### Architecture

```
Telegram voice chat
        │  mixed audio stream
        ▼
Assistant user session  ── joins the VC once, stays for the call;
        │                  code injects and captures audio
        ▼
Capture + silence detection
        │  turn ends after voice_live.local.silence_ms of silence
        ▼
ASR service (sherpa-onnx)  ── PCM16 16 kHz mono in, {text} out
        │
        ▼
Hermes auxiliary turn  ── fast model turn + short memory brief;
        │                  big work starts as a task with a spoken
        │                  holding line instead of blocking the call
        ▼
TTS service (Piper)  ── {text} in, PCM16 mono out
        │
        ▼
Playback into the same VC join
```

Call rules:

- The assistant joins **once** per call. There is no rejoin per turn
  and no second account.
- Listening is continuous; **silence decides the turn**. A spoken
  turn ends when speech is followed by `silence_ms` of silence.
- **Mic-mute closes the call.** When the owner mutes or leaves,
  capture stops, the assistant leaves, and no partial turn is
  answered.
- Replies come from a **fast auxiliary turn** informed by a short
  **memory brief** (who is speaking, what was just said, standing
  facts that matter in a call). Spoken replies stay short.
- **Big work** (searching, building, long tool chains) starts as a
  task; the caller hears one short **holding line**, and the result
  is reported when it lands — in speech if the call is still open,
  otherwise in the chat.
- **Translate is lowest priority and optional.** If it is off, slow,
  or failing, the call continues without it.
- Parts are chosen **free / low-rate-limit first, paid at the
  bottom**. A paid part is used only when the free ones cannot do
  the job, with the reason stated.
- **Fallback only where unsure**: empty or garbled transcript → ask
  the speaker to repeat; unsure understanding → one clarifying
  question; service unreachable → end the call and report which
  service failed. No silent switch to the Gemini route mid-call.

### Config

```yaml
voice_live:
  pipeline: gemini        # gemini | local
  local:
    enabled: false        # local route refuses to start while false
    asr_url: ""           # ASR service base URL
    tts_url: ""           # TTS service base URL
    silence_ms: 700       # trailing silence that ends a turn
    owner_only: true      # only the owner's speech is answered
```

`pipeline: local` with `enabled: false` or an empty service URL fails
plainly at join time and names the missing key. It does not fall back
to Gemini silently and does not join mute. Changing `pipeline` takes
effect on the next call.

### Service interface contract

Hermes talks to the two services over plain HTTP. Any implementation
that honours this contract can sit behind the URLs; the reference
pairing is sherpa-onnx for ASR and Piper for TTS.

**ASR — transcribe**

```
POST {asr_url}/transcribe
Content-Type: application/octet-stream
Body: raw PCM16, 16 kHz, mono, little-endian (one spoken turn)

200 OK
Content-Type: application/json
{"text": "transcribed speech"}
```

- Empty or unintelligible audio returns `{"text": ""}` with 200 —
  that is a result, not an error; Hermes asks the speaker to repeat.
- A non-200 response or a body without `text` is a service failure;
  the call ends and the failure is reported.

**TTS — synthesize**

```
POST {tts_url}/synthesize
Content-Type: application/json
{"text": "reply to speak"}

200 OK
Content-Type: application/octet-stream
X-Sample-Rate: 22050
Body: raw PCM16, mono, little-endian, at X-Sample-Rate
```

- `X-Sample-Rate` is required; without it Hermes cannot time or play
  the audio correctly and treats the response as a failure.
- The sample rate is whatever the voice model produces (Piper voices
  vary); Hermes reads it from the header, never assumes it.
- A non-200 response or empty body is a service failure.

Neither endpoint takes authentication in this contract. That is a
deployment constraint, not an oversight: keep the services reachable
only from Hermes (see below), do not expose them publicly as-is.

### Deployment: second Instabox

The ASR and TTS services run **separately from Hermes**, on the
second Instabox. Hermes does not start, stop, or supervise them; if
they are not running, the local route does not work and says so.

Notes for whoever sets the box up:

- Run ASR and TTS as two independent services with their own ports,
  so one can be restarted or replaced without touching the other.
  Point `voice_live.local.asr_url` / `tts_url` at them.
- Keep them reachable only from the Hermes host — same private
  network, tunnel, or localhost forwarding. The contract has no
  auth; a public port would let anyone transcribe and synthesize on
  the box.
- Model files (sherpa-onnx ASR model, Piper voice) live on that box
  with the services, not in the Hermes checkout or config. Config
  holds URLs only.
- CPU and memory needs depend on the models chosen and are
  **unmeasured** until the measurement below runs on that box. Do
  not size promises from other machines' numbers.
- Restart behaviour is the box's job (its own service manager).
  After a restart of either service, re-run the measurement script
  once to confirm it answers before the next call.
- Logs stay on that box. When a call fails on a service, Hermes
  reports which service and what it returned; the detail is in that
  box's logs.

### Measurement

`scripts/measure_voice_pipeline.py` (standard library only) measures
the two services from wherever it is run — run it on the box, or
anywhere that can reach the service URLs, and say which.

```bash
python3 scripts/measure_voice_pipeline.py \
    --asr-url http://127.0.0.1:PORT \
    --tts-url http://127.0.0.1:PORT \
    --wav sample.wav \
    --text "Namaste, aaj ka mausam kaisa hai?"
```

- `--wav` must be PCM16, 16 kHz, mono — the ASR contract format. A
  short real spoken clip (a few seconds, ideally the owner's voice
  and language mix) measures something meaningful; a tone does not.
- `--silence-ms` sets the VAD threshold added into the latency sum;
  use the same value as `voice_live.local.silence_ms`.
- Output is JSON: per service, elapsed time, audio duration, and
  real-time factor (RTF = elapsed ÷ audio duration; under 1.0 is
  faster than real time for that clip), the transcript ASR returned,
  and a latency estimate of silence + ASR + TTS.
- The latency estimate **excludes LLM reply time**, which is
  unmeasured. It is a floor, not a turn-latency promise.
- Run it a few times; first runs include model warm-up. Report the
  runs as they came out, including failures — the script exits
  non-zero and names the failing service when one does not answer.
- The script measures speed and shows the transcript. It does not
  judge accuracy; judging whether the transcript is right is a human
  reading it against what the clip actually says.

### Genuine limits

- **ASR quality is unmeasured.** Hindi/Hinglish accuracy on real VC
  audio is unknown until measured with real clips and heard in a
  live call. No accuracy figure is quoted before that.
- **Echo.** Capture is the VC mix, which can contain the assistant's
  own TTS output returning through other participants' mics. Echo
  handling is not proven; self-triggering is a known risk.
- **Mixed stream.** There are no per-speaker tracks. Overlapping
  speakers cannot be separated reliably; `owner_only` narrows who
  gets answered, it does not identify voices.
- **LLM latency is unknown.** ASR and TTS are benchmarkable; the
  auxiliary model's reply time on the box is not yet measured, so
  end-to-end turn latency cannot be quoted.
- **Telegram rate limits and logout.** The assistant user session
  can be rate-limited or logged out. The call then ends; re-login is
  the owner's step, and joins are not retried in a loop against a
  limit.
- **Services must run separately.** If the second Instabox or either
  service is down, the local route is down. Hermes reports that
  plainly instead of substituting another route.
