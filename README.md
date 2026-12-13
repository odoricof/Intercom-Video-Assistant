# Intercom Video Assistant

SIP video intercom integration for Home Assistant.

A Home Assistant custom integration that registers as a SIP client on your
video intercom (or any SIP server) and lets you see, hear and talk to the
person at the door from the Home Assistant dashboard and the Companion app.

Audio and video travel inside the Home Assistant WebSocket connection (no
WebRTC, no TURN server, no extra ports), so they work at home and remotely
through the same address you already use to reach Home Assistant.

> Based on [hass-sip](https://github.com/eigger/hass-sip) by eigger (MIT
> license). The integration domain is still `sip`.

## Features

- SIP registration, incoming and outgoing calls, DTMF (RTP events and SIP INFO).
- Two-way audio in the browser and in the Companion app (G.722, PCMU, PCMA).
- H.264 video from the SIP call, forwarded as is and decoded by the browser,
  with automatic fallback to JPEG images on browsers that cannot decode H.264.
- **Video preview while ringing** (SIP early media): you see who is at the door
  before answering.
- Push notifications on incoming calls to every phone with the Companion app,
  with Answer / Decline buttons.
- Automatic call recording, turned on and off with the **Record calls**
  switch: every call is recorded from the first ring (the video preview is
  included) until it ends, as `.mp4` with audio and video (the H.264 video is
  copied as is, the audio is stored as AAC) or as `.wav` with the audio only.
  Old recordings are deleted after a set number of days.
- Door opener without calling, for BPT/CAME intercoms: a single SIP MESSAGE
  (`OPEN_DOOR`) sent over the local network, so it works even with no internet.
  Available as an **Open door** button entity, the `sip.open_door` action and
  the card's key button, with an automatic fallback to call + DTMF.
- Lovelace card `custom:sip-webrtc-card` (registered automatically).
- Actions: `sip.dial`, `sip.answer`, `sip.hangup`, `sip.send_dtmf`,
  `sip.open_door`.

## Call recording

Turn recording on and off with the **Record calls** switch of the SIP device
(it can also be switched by an automation, for example only at night). While
it is on, every call is recorded from the first ring until it ends, answered
or not. Turning it off during a call stops that recording.

The integration options (**Settings → Devices & services → SIP → Configure**)
set how:

- **Recording format**: audio and video (`.mp4`, default) or audio only
  (`.wav`).
- **Recordings folder**: `intercom` by default, i.e. `/media/intercom`, so the
  recordings show up in **Media**.
- **Keep recordings for**: 30 days by default; older recordings are deleted
  (checked every 6 hours). `0` keeps them forever. Only files named by the
  integration (`2026-12-12_18-30-05_in_<number>.mp4`) are ever deleted.

The events `sip_recording_started` (with the file name) and
`sip_recording_stopped` can trigger automations, for example a notification
with the recording. Only the audio coming from the intercom is recorded (the
visitor's voice).

## Door opener (BPT/CAME)

BPT/CAME intercoms open the door with a SIP `MESSAGE` carrying an XML
`OPEN_DOOR` command, sent to the outdoor station over the local network — no
call and no internet needed. The integration sends the same message with the
`sip.open_door` action, and the card's **key** button uses it in every state.

Everything is set in the integration options (**Settings → Devices & services →
SIP → Configure**):

- **Door opener: method** — *Message* (BPT `OPEN_DOOR`, no call) or *Call and
  DTMF code*.
- **Door opener: outdoor station SIP user** — who the message is sent to, and
  the number called in DTMF mode (e.g. `00800000000`).
- **Door opener: sender address (hex)** — the `src_addr`, e.g. `00e70100`.
- **Door opener: door address (hex)** — the `dst_addr`, e.g. `00e00000`.
- **Door opener: DTMF fallback code** — the code sent during a call. Used as a
  fallback when the `OPEN_DOOR` message is refused, and as the only method in
  DTMF mode. Leave empty for no fallback.

Find the addresses by watching the traffic of your own intercom or app; the
defaults are the values captured on one system, so change them to match yours.
The **Open door** button, the `sip.open_door` action and the card's key button
all run the same logic and report the real outcome.

## Requirements

- Home Assistant opened over **HTTPS** (browsers allow the microphone only on
  secure pages), both at home and remotely.
- A SIP account on the intercom or SIP server.

## Installation

### HACS (custom repository)

1. HACS → three dots menu → **Custom repositories**.
2. Add `https://github.com/odoricof/Intercom-Video-Assistant`, type **Integration**.
3. Install **Intercom Video Assistant** and restart Home Assistant.

### Manual

Copy `custom_components/sip` into the `custom_components` folder of your Home
Assistant configuration and restart.

## Configuration

**Settings → Devices & services → Add integration → SIP**, then enter the SIP
server, user name and password of the intercom account.

## Card

```yaml
type: custom:sip-webrtc-card
entry_id: <SIP config entry id>      # required
media_player: media_player.xxx        # required, the SIP line
name: Intercom                        # optional
number: "100"                         # optional, number dialled by "Call"
video: true                           # optional, show the call video
fps: 5                                # optional, JPEG fallback images per second (1-25)
video_mode: auto                      # optional: auto, h264 or jpeg
ring: true                            # optional, ringtone in the browser
popup: true                           # optional, open the card page on incoming calls
preview: true                         # optional, video preview while ringing
dtmf:                                 # optional, quick DTMF buttons
  - { label: Open, digits: "#" }
```

## Known limitations

- On Android the call audio always plays on the loudspeaker and the volume keys
  control the ringer volume: a web page cannot choose the earpiece or the call
  volume. This needs support in the Companion app.

## License

MIT, see [LICENSE](LICENSE).
