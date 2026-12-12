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
- Call recording: `.mp4` with audio and video (the H.264 video is copied as is,
  the audio is stored as AAC) or `.wav` with the audio only. Recordings saved
  in a media folder show up in the Home Assistant media browser.
- Lovelace card `custom:sip-webrtc-card` (registered automatically).
- Actions: `sip.dial`, `sip.answer`, `sip.hangup`, `sip.send_dtmf`,
  `sip.start_recording`, `sip.stop_recording`.

## Recording example

Record every call from the moment it rings (the preview video is included):

```yaml
automation:
  - alias: Record intercom calls
    triggers:
      - trigger: event
        event_type: sip_incoming_call
    actions:
      - action: sip.start_recording
        target:
          entity_id: media_player.xxx
        data:
          recording_file: "/media/intercom/{{ now().strftime('%Y%m%d_%H%M%S') }}.mp4"
```

The recording stops by itself when the call ends (or with `sip.stop_recording`).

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
