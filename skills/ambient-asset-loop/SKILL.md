---
name: ambient-asset-loop
description: Build verified, zero-stutter seamless ambient video loops from still images or raw AI clips using Google Flow single-first-frame generation, local FFmpeg frame-exact post-processing, and macOS native Swift Live Photo packaging. Use whenever creating desktop 4K live wallpapers, lightweight mobile game animated backgrounds (PocketFlutter MP4 1280x720 or 9:16 720x1280 under 2.0 MB), WebGL2 or PWA ambient loops (VP9 WebM under 1.8 MB), App Store Preview 16:9 or 9:16 videos, 30 to 60 minute 4K Lo-Fi streams, or paired iPhone Lock Screen Live Photos (.heic + .mov).
---

# Ambient Asset Loop (`ambient-asset-loop`)

Generate, gate, and package zero-stutter seamless ambient video loops across desktop, PocketFlutter mobile (`9:16` `720x1280` & `16:9` `1280x720`), WebGL2/PWA (`VP9 WebM`), App Store Preview (`1920x1080` & `1080x1920` @ 30fps), 4K Lo-Fi streams, and Apple Lock Screen Live Photos (`.heic + .mov`) by combining Google Flow single-first-frame locked-camera animation with deterministic local FFmpeg and Swift post-processing.

## Installed Paths & CLI Shortcuts

Synced via `bash /Users/lincoln/gemini-allow/scripts/install-ambient-loop.sh`:

- **Shared Resource Directory**: `~/.local/share/ambient-asset-loop/`
  - `scripts/make_seamless_loop.py` (CLI shortcut: `~/.local/bin/make-seamless-loop`)
  - `scripts/make_live_photo.swift` (CLI shortcut: `~/.local/bin/make-live-photo`)
  - `scripts/flow_upload_bridge.py`
  - `scripts/flow_dom_injector.js`
  - `references/project_ambient_cookbook.md` (22 paired templates across 4 product lines; *EndlessInvok* / 《山海异兽传》 all 6 scenes unified to `9:16` portrait)
  - `assets/batch_manifest.json` (machine-readable 22-scene batch manifest)

## Dual-Entry Workflow (Mode A vs. Mode B)

- **Mode A (Concept or Still Image -> Multi-Target Loop)**:
  1. Author or validate Frame 0 key art against the **5 Image Golden Rules**.
  2. Upload the **single first frame** into Google Flow (`Frames · 9:16 · 8s` or `Frames · 16:9 · 8s`; never use dual start+end frames, which force unnatural morphing) via `flow_upload_bridge.py` + `flow_dom_injector.js`.
  3. Animate using the **4-Block Locked-Camera Prompt Formula**.
  4. Run the **Stage 3 First-Item `3x2` Grid Visual Gate** (`make-seamless-loop --grid-check --strict`) before batching or paying for 4K upsampling.
  5. Upsample approved hero clips serially (one 4K job at a time), then export target profiles.

- **Mode B (Existing Raw Clip -> Verified Multi-Target Loop)**:
  1. Start directly from `raw/*.mp4` or `raw/*.mov` clips.
  2. Select `--mode xfade --xfade 1.2` for unidirectional particle/drift physics or `--mode pingpong` for zero-net-displacement oscillation/blinks.
  3. Run `make-seamless-loop --grid-check --strict` and inspect `<stem>_verify.json` + `<stem>_grid_3x2.png` before packaging or running `make-live-photo`.

## Stage 1: The 5 Image Golden Rules (First-Frame Design)

1. **Edge-to-Edge Frame Integrity**: Zero letterbox bars, borders, UI chrome, watermarks, or heavy corner vignettes. End static prompts verbatim with `no text, no watermark, no UI, no frame, clean edge-to-edge <16:9 or 9:16> composition`.
2. **Stationary Structural Mass (70%–85% Static)**: Solid architectural, terrain, interior, or poised-subject anchors so `1.2s xfade` overlaps pixel-for-pixel without ghosting.
3. **Pre-Planted Micro-Motion Zones (15%–30% Dynamic)**: Every animated particle (embers, drizzle rings, sumi-e mist, caustics, hair wisps, open eyes) must already exist in Frame 0. Avoid cross-screen vehicles, walking pedestrians, or cross-pond swimming fish.
4. **Clean Depth & Value Separation**: Separate luminance planes cleanly (e.g., *EndlessInvok* dark floor `luminance >= 40`; *CollectionLife* OLED bokeh mean `12–28`).
5. **Native Aspect Ratio & UI Safe-Zone Negative Space**:
   - **《山海异兽传 (EndlessInvok)》**: Strictly **`9:16` vertical portrait** across all 6 scenes (`720x1280` `game-light-mp4` `<= 2.0 MB` + `1080x1920` master).
   - **《言灵大陆 (Logos: Wayfarer)》**: `16:9` (`pwa-webm` `<= 1.8 MB`) for `<OrnateFrame>` title/festival/atelier/courtyard + `9:16` (`pingpong`) for `<HeroPortraitMedallion>` portrait.
   - **《锦池物语 (KoiHaven)》**: Hovering stationary koi (zero cross-screen swimming) across V6 7-tier ponds (`9:16` App Preview/Live Photo & `16:9` 4K Lo-Fi).
   - **《深空典藏馆 (CollectionLife)》**: Low-frequency OLED bokeh (`16:9` & `9:16`, `<= 2.0 MB`) beneath `@pocket/liquid_glass` cards.

## Stage 2: Google Flow Animation & Local Upload Bridge

### Cost Tiers
- **Iteration & Mobile / OLED Bokeh Tier (`Veo 3.1-Lite`)**: `5 credits` / 8s clip + free 1080p upsample.
- **Standard Production Tier (`Omni 1.2 Flash`)**: `24 credits` / 8s clip.
- **Hero Flagship Master Tier (`Omni 1.2 Flash` + Serial 4K)**: `24 + 50 = 74 credits` (queue strictly **one** 4K upsample at a time and verify `width >= 3840` via `ffprobe` before starting the next).

### Fresh-Per-Upload Local Bridge (`flow_upload_bridge.py` + `flow_dom_injector.js`)

Google Flow creates a new ephemeral `<input type="file">` on every upload click and discards prior nodes. Never cache `<input type="file">` selectors across uploads:

```bash
python3 ~/.local/share/ambient-asset-loop/scripts/flow_upload_bridge.py --dir ./inputs --host 127.0.0.1 --port 18765
```

Load `flow_dom_injector.js` in browser DevTools / Chrome MCP `evaluate_script` and inject freshly per file:

```javascript
await window.injectFlowFirstFrame("ei_01_zhenmo_pagoda_title.png", {
  bridgeOrigin: "http://127.0.0.1:18765",
});
```

Stop `flow_upload_bridge.py` (`Ctrl+C`) immediately after uploading.

### The 4-Block Locked-Camera Prompt Formula

Concatenate into one English paragraph with **zero** camera-motion verbs (`pan`, `tilt`, `zoom`, `push-in`, `dolly`, `orbit`, `handheld`, `tracking shot` are strictly forbidden):

1. **Block 0 (Tripod Lock)**: `"Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing."`
2. **Block 1 (Subject Micro-Actions)**: 1–2 stationary micro-actions (rune pulse, slow chest breathing, poised koi fanning pectoral fins in place, single natural mid-clip eye blink).
3. **Block 2 (Loopable Environmental Particles)**: 1–2 continuous drift particles (`xfade 1.2s`) or zero-net-displacement oscillations (`pingpong`).
4. **Block 3 (Style & Geometry Lock)**: `"Preserve exact <art style>, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects."`

## Stage 3 & 4: Multi-Target Export & `3x2` Grid Visual Gate CLI

`make-seamless-loop` (`make_seamless_loop.py`) strips noisy AI audio tracks by default (`audio_streams == 0`), auto-discovers `/opt/homebrew/bin/ffmpeg` inside sandboxed shells, and adapts `game-light-mp4` long-edge scaling automatically (`9:16` -> `720x1280`, `16:9` -> `1280x720`, `<= 2.0 MB`):

```bash
# 1. PocketFlutter Mobile Game Light MP4 (9:16 -> 720x1280 <= 2.0 MB, or 16:9 -> 1280x720 <= 2.0 MB, 0 audio)
make-seamless-loop \
  -i raw/ei_01_zhenmo_pagoda_9x16.mp4 \
  -o dist/ei_01_zhenmo_pagoda_720x1280.mp4 \
  --mode xfade --xfade 1.2 \
  --profile game-light-mp4 \
  --grid-check --strict

# 2. WebGL2 / PWA RPG Ambient Backdrop (VP9 WebM <= 1.8 MB, 0 audio)
make-seamless-loop \
  -i raw/lw_01_world_law_title.mp4 \
  -o dist/lw_01_world_law_title.webm \
  --mode xfade --xfade 1.2 \
  --profile pwa-webm \
  --grid-check --strict

# 3. App Store Preview 9:16 (1080x1920 @ 30fps; add --silent-aac when App Store Connect requires an audio track)
make-seamless-loop \
  -i raw/kh_01_celadon_lotus_bowl_9x16.mp4 \
  -o dist/kh_01_preview_9x16.mp4 \
  --mode xfade --xfade 1.2 \
  --profile app-preview-9x16 --fit crop \
  --grid-check --strict

# 4. 30-Min / 60-Min 4K Lo-Fi Stream (zero video re-encode via -stream_loop stream-copy)
make-seamless-loop \
  -i raw/kh_02_courtyard_4k.mp4 \
  -o dist/kh_02_lofi_30min_4k.mp4 \
  --keep-master dist/kh_02_master_4k.mp4 \
  --mode xfade --xfade 1.2 \
  --profile wallpaper-4k \
  --repeat-duration 1800 \
  --bgm audio/night_rain_lofi.m4a \
  --grid-check

# 5. iPhone Lock Screen Live Photo Pair (<name>.heic MakerApple[17] + <name>.mov still-image-time)
make-live-photo \
  --input dist/kh_01_preview_9x16.mp4 \
  --output-dir dist/live_photo \
  --name CeladonLotusBowl \
  --still-midpoint \
  --mute
```

Select **both** `<name>.heic` and `<name>.mov` together when AirDropping to iPhone or importing into macOS `Photos.app` so iOS pairs their shared `ContentIdentifier` UUID into a Lock Screen Live Photo.
