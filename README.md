# SurroundSplit

Turns Bluetooth speakers (1 to 8 of them) into a surround setup on Windows. Place them on
a room map and each one plays the part of the sound that comes from its direction.
Every speaker has its own delay and volume.

## Download

Grab `SurroundSplit.exe` from the [Releases](../../releases) page (or the latest
[Actions](../../actions) build). No Python needed; just do the VB-CABLE part of the setup
below. Settings and the log are saved next to the .exe.

To run from source instead, install Python 3.10+ and double-click `start.bat`. It installs
the requirements and starts the app.

## How it works

```
game / movie ──► CABLE Input (Windows default, set to 7.1) ──► SurroundSplit captures it
                                                                  ├─► speaker 1
                                                                  ├─► speaker 2   (each with its own
                                                                  ├─► ...          delay and volume)
                                                                  └─► speaker N
```

Every channel of the 7.1 mix has a direction (front-left at -30°, side-right at 90°, and so
on). Each channel is panned between the two speakers nearest that direction on your room map,
so it sounds like it comes from the right place whatever your layout is. Each output keeps
its own adaptive resampler, so speakers with different clocks don't drift apart.

If the source is only stereo, the speakers beside and behind you get "ambience" derived
from it, the way a receiver's stereo-to-surround mode works: side speakers lean towards their
own side (left speaker ≈ L − 0.7R, right ≈ R − 0.7L), and a speaker straight behind you gets
L − R. Voices and anything panned centre mostly drop out, so you hear reverb and wide effects
around you. Front speakers aren't affected. Switch to `mono` or `off` in the "Rear from stereo"
dropdown.

If you have a speaker straight in front of you (within 15° of the screen), stereo content
also plays on it: what left and right have in common, such as voices, is sent to the centre
speaker, the way a receiver's stereo-to-centre mode works. Without this, a centre speaker
would be silent for anything stereo. Untick "Centre speaker plays stereo too" to turn it off.

## Setup (one time)

1. Using the source instead of the .exe? Install **Python 3.10+** from python.org (tick "Add to PATH").
2. Install **VB-CABLE** (free, vb-audio.com/Cable). Reboot.
3. Windows Sound settings → **Playback** tab → **CABLE Input**:
   - *Set Default*
   - *Configure* → choose **7.1 Surround** (or 5.1) → finish the wizard.
   Games and players now output real surround into the cable.
4. Pair your Bluetooth speakers. **None of them should be the default device.**
5. Run `SurroundSplit.exe` (or double-click `start.bat` when running from source).

## Using it

1. **Source:** pick `CABLE Input [Loopback] [7.1]`. The tag shows how many channels you're
   actually getting; if it says `stereo`, redo step 3.
2. Pick a device for each speaker. Use **+ Add speaker** or **Remove** to change how many you
   have, and drag the numbered dots on the circle to where the speakers really are (screen at
   the top, you in the middle). **Auto-arrange** sets a standard layout for your speaker count.
   You can also type an angle: 0 = front, 90 = your right, -90 = your left, 180 = behind.
   Then press **Start**. Moving speakers takes effect immediately.
   - **Stereo pair:** tick this for a device that drives two speakers of its own (e.g. a
     Bluetooth receiver plugged into a hifi). It gets two dots, **L** and **R**; drag each
     to where that speaker is, and each plays what belongs at its spot.
   - **Has subwoofer:** tick this for the device the subwoofer is connected to. The movie's
     LFE (bass) channel goes only there, plus the bass below 80 Hz from every other channel,
     which small Bluetooth speakers can't play anyway. Set how loud the sub is with the
     sub's own level knob.
3. Press **Test** on each row to check which speaker is which (each row plays a different pitch).
4. **Auto-sync (recommended):** pick a **Microphone**, put it where you sit, press
   **Auto-sync with mic** and stay quiet for ~20 s. Each speaker plays a few sweep tones; the
   app measures when each one reaches the mic and sets the delays so they all line up *at your
   seat* (this also corrects for speakers being at different distances). Tick
   **Also match volumes** to even out loudness too.
   - Use a wired, USB or webcam mic, or a laptop's built-in one. A Bluetooth headset mic
     switches Bluetooth into call mode and wrecks the audio.
   - If it says it couldn't hear a speaker, turn that speaker up or bring the mic closer.
     "Wobbled" means that speaker's timing varied between sweeps, which is normal for some
     Bluetooth gear; the app uses the middle value.
5. **Manual syncing:** press **Sync clicks**. Every speaker plays 4 clicks. Raise the delay on whichever
   speaker clicks *first* until the clicks merge into one. Bluetooth speakers often differ by
   50–150 ms. Settings save automatically.
6. If speech sounds like it's coming from behind, lower the rear speakers' volume a little.
   Rear speakers usually sound best around 70–90 %.

The grey line under each speaker shows its buffer. `speed` is the tiny correction that keeps
speakers from drifting apart; it should settle near ±0.01 %. `dropouts` should stay at 0.

## Phone remote

Tune the sound from where you sit: click **Phone remote** in the app and scan the QR code
with your phone's camera (the phone must be on the same Wi-Fi). The page has, for every
speaker, volume, delay with ±1/±5 ms fine-tune buttons, **Test**, **Mute** and **Solo**, plus
the stereo-pair and subwoofer toggles. There's also a room map you can drag with your finger,
Start/Stop, sync clicks, auto-sync (using the PC's mic), the Windows volume and mute, and the
stereo/upmix settings.

- **Live visualiser** (on the phone and on the PC's map, while playing): each speaker
  glows with what it's playing right now, a dot inside the circle moves to where the sound
  is coming from, and grey glows on the FL/C/SL... labels show which channels are coming in.
  You can tell real 5.1/7.1 from stereo at a glance. The speaker glows are measured after
  each speaker's delay and volume, so they follow your sync settings. They still run
  slightly ahead of what you hear, by the Bluetooth latency.
- The first time, Windows asks whether to allow SurroundSplit on the network: allow it on
  **Private** networks, or the phone can't connect.
- The link contains a random key, so other devices on your Wi-Fi can't control it without
  the QR code. The key and port (8642) are kept in `surroundsplit.json`; set
  `"remote_enabled": false` there to turn the remote off.
- Mute and solo are for tuning, so they reset when the app restarts.

## Tips / known limits

- **Stereo content on a 7.1 setup** (YouTube, Spotify, most videos) has nothing in the surround
  channels, so the rear would be silent. With **Auto** ticked (next to "Rear from stereo"),
  the app notices this after a few seconds and fills the rear using the "Rear from stereo"
  mode. It switches back the moment real surround audio plays. The status line says
  "stereo content, rear upmixed" while this is on.

- **Video lip sync:** Bluetooth adds ~200 ms on top of this app's 60 ms buffer. In VLC/MPV, set an
  audio delay of about −250 ms (or whatever matches your Sync settings), or turn on
  "audio sync" in the game.
- **Several speakers on one Bluetooth adapter** can stutter, especially the cheap built-in ones.
  If `dropouts` climbs or audio crackles, add a second USB Bluetooth adapter, or move the
  PC closer to the speakers.
- **Netflix app / Edge DRM** output silence to virtual devices; use Chrome or Firefox.
- **Volume keys / mute** work as a master volume for every speaker: the app follows the
  Windows volume of the source device (CABLE Input). Untick "Windows volume of the source
  controls all speakers" if you'd rather it ignored the volume keys.
- To go back to normal: set your speaker or headphones as the default again in Sound settings.

## Troubleshooting

- Every run writes `surroundsplit.log` next to the app: which devices were found, how each
  one was opened (WASAPI, or DirectSound/MME fallback), and any errors. Send it along when
  something breaks.
- **"speaker isn't taking audio - restarting it":** Windows stopped asking that speaker for
  sound. The app restarts the speaker automatically. If this keeps happening, the Bluetooth
  adapter is probably overloaded; try a second USB adapter for one of the speakers.
- **"(via MME)" / "(via DirectSound)"** under a speaker means WASAPI refused it and a fallback
  was used. That works fine; it just adds a little latency, which syncing corrects.

## Development

```
pip install -r requirements.txt pytest
python -m pytest tests
```

The tests cover the resampler/drift control, panning, stereo pairs and subwoofer routing,
auto-upmix, and mic auto-sync against a simulated room. GitHub Actions runs them and builds
the .exe on every push. Pushing a tag like `v1.0.0` publishes the .exe as a release.
