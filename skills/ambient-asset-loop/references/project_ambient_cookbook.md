# Static Image (Nano Banana 2/3) + Google Flow (`Frames · 8s`) Locked-Camera Micro-Motion Prompt Cookbook

**Version:** `1.1.0` · **Date:** `2026-12-11` · **Coverage:** 4 Active Product Lines · **22 Production Paired Templates** (`EndlessInvok` all 6 scenes strictly `9:16` vertical portrait)

## 1. Core Pipeline Methodology & Zero-Tolerance Guardrails

### 1.1 The 5 Golden Image Rules (Static First-Frame Upper Bound — Nano Banana 2/3)
Every video loop's ceiling is determined 90% by Frame 0. Before sending any still into Google Flow (`Frames · 8s`), verify all 5 criteria:
1. **Aspect Ratio & Breathing Negative Space:** Generate natively at `9:16` (all 6 *EndlessInvok* vertical mobile realms/title/codex, character medallion master, Xiaohongshu/App Store Preview, mobile PocketFlutter gallery) or `16:9` (desktop/WebGL2 workbench/Lo-Fi). Reserve 45%–85% low-frequency negative space in designated UI chrome zones (portrait mobile login card/HUD, `<OrnateFrame>`, V6 `>=88pt` Game Center safe zone & bottom 4-tab capsule dock, `@pocket/liquid_glass` card grids) so UI widgets remain legible and particles have drift clearance.
2. **Strong Directional Lighting:** Sculpt depth with explicit light vectors—moonlit bronze rim light, magma fissure under-glow, warm brass lantern reflection on dark water, dappled bamboo sunbeams, subsurface porcelain caustics, or restrained champagne/amber bokeh in OLED darkness.
3. **2–3 Pre-Planted Micro-Motion Anchors:** Every particle or moving detail animated in Flow **must already be visible in Frame 0** (vermilion cinnabar embers, layered sumi-e cloud ribbons, rain rings, subsurface caustics, loose hair strands, or open expressive eyes). Never force Flow to hallucinate new objects mid-clip.
4. **Frozen Poised Core Posture:** Subjects and creatures must be locked in static equilibrium—coiled atop basalt plinths, standing/seated in calm poise, or hovering in stationary water balance. **Zero running, jumping, sword swinging, dramatic head turns, or cross-screen swimming.**
5. **Clean Edge-to-Edge Frame Suffix:** Every static prompt MUST end verbatim with:
   `no text, no watermark, no UI, no frame, clean edge-to-edge <16:9 or 9:16> composition`

### 1.2 The 4-Block Locked-Camera Video Prompt Formula (Google Flow `Frames · 8s`)
Concatenate all four blocks into a single crisp English paragraph without camera verbs outside Block 0:
- **[Block 0 — Tripod Lock]:** `Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing.`
- **[Block 1 — 1–2 Subject Micro-Actions]:** Subtle stationary life—chest breathing, armor/astrolabe rune pulse, hovering koi undulating pectoral fins in place without forward translation, or a single slow natural eye blink mid-clip returning smoothly to initial open gaze.
- **[Block 2 — 1–2 Loopable Environmental Particles]:** Unidirectional particle drift (paired with `xfade 1.2s`) or zero-net-displacement oscillation (paired with `pingpong`).
- **[Block 3 — Art Style & Anatomy/Architecture Lock]:** `Preserve exact <art style>, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.`

### 1.3 Strict Forbidden Blacklist & FFmpeg Seamless Loop Post-Processing
- **Forbidden Directives (Zero Tolerance outside Block 0 negation):** Never write `pan`, `push-in`, `zoom`, `dolly`, `orbit`, `handheld`, `tracking shot`, `turns head suddenly`, `walks away`, or `windstorm`, and never summon fish, characters, lanterns, or props absent from Frame 0.
- **Koi Seam-Jump Prevention (`6.8s` / `6.75s` Seam Rule):** In all 7 *KoiHaven* tiers, fish must remain **poised/hovering in fixed coordinates** gently fanning pectoral/tail fins while water caustics, drizzle rings, mist, and flora carry the seamless loop. A fish translating across screen creates an instant teleport jump at the crossfade seam.
- **FFmpeg Post-Processing Recipes (`make_seamless_loop.py`):**
  - **`9:16` Mobile Game Light MP4 (`720x1280`, `<= 2.0 MB`, `0` audio tracks):**
    ```bash
    make-seamless-loop -i raw_flow_9x16.mp4 -o loop_720x1280.mp4 --mode xfade --xfade 1.2 --profile game-light-mp4 --grid-check --strict
    ```
  - **`16:9` WebGL2 / PWA VP9 WebM (`<= 1.8 MB`, `0` audio tracks):**
    ```bash
    make-seamless-loop -i raw_flow_16x9.mp4 -o loop_pwa.webm --mode xfade --xfade 1.2 --profile pwa-webm --grid-check --strict
    ```

## 2. Flow Credit Budget Summary (22-Scene Batch)

| Product Line | Total Pairs | Native Aspect Ratio | `74c` Hero Flagship | `24c` Standard Prod | `5c` OLED Bokeh / Fast | Recommended 1x Batch |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **1. 《山海异兽传 (EndlessInvok)》** | 6 | **All 6 strictly `9:16`** | 1 (`74c`) | 5 (`120c`) | 0 (`0c`) | **194 credits** |
| **2. 《言灵大陆：异乡旅人 (Logos: Wayfarer)》** | 5 | 4 × `16:9` + 1 × `9:16` | 2 (`148c`) | 3 (`72c`) | 0 (`0c`) | **220 credits** |
| **3. 《锦池物语 (KoiHaven: Living Pond)》** | 7 | 3 × `9:16` + 4 × `16:9` (dual-frame notes) | 3 (`222c`) | 4 (`96c`) | 0 (`0c`) | **318 credits** |
| **4. 《深空典藏馆 (CollectionLife)》** | 4 | 2 × `16:9` + 2 × `9:16` | 0 (`0c`) | 1 (`24c`) | 3 (`15c`) | **39 credits** |
| **Total Across All 4 Product Lines** | **22** | **12 × `9:16` + 10 × `16:9`** | **6 (`444c`)** | **13 (`312c`)** | **3 (`15c`)** | **771 credits** |

- **All-Fast Draft Pre-Flight Benchmark (`22 × 5c`):** `110 credits` (recommended cheap motion-lock gate before upgrading hero/standard takes).
- **Two-Stage Validated Production Budget (`22 × 5c` pre-flight + `19` Standard/Hero upgrades):** `110 + 756 = 866 credits` (~`1,040 credits` with a 20% retake reserve on hero/portrait clips).

## 3. Product Line 1 — 《山海异兽传 (EndlessInvok)》 (6 Pairs — All Strictly `9:16` Portrait)

**Art Identity:** `STYLE B: WOODBLOCK SUMI-E` (金石木刻 × 暗黑焦墨重彩 · Dark region `luminance >= 40` deep slate-blue/charcoal ink layers · Shang-Zhou matte antique bronze armor & taotie reliefs · Vermilion cinnabar eye/rune accents · Carved woodblock ink texture).
**Mandatory Packaging & Aspect Rule:** *EndlessInvok* is a **`9:16` vertical portrait** PocketFlutter mobile game. All 6 templates below generate natively at **`9:16`** (`1080x1920` master -> `game-light-mp4` adaptive `720x1280`, `<= 2.0 MB`, `0` audio streams, progressive streaming/optional backdrop layered over zero-cost static sumi-e key art without bloating core PAK or touching the POT parallax patrol loop).

### 3.1 `ei_01_zhenmo_pagoda_title` — 镇魔塔竖屏登录主视觉
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 6.73s–6.8s silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 app-preview-9x16 master`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Flagship Vertical Title Key Art)
- **UI Negative Space Zone:** Top 28% slate-blue charcoal ink sky for vertical game emblem and lower-middle 30% calm mist zone for mobile login card & server selector.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color dark mythic vertical illustration of the towering Demon-Suppressing Pagoda rising vertically along the left-center axis from jagged carved basalt cliffs, bound by colossal Shang-Zhou matte antique bronze chains etched with taotie reliefs stretching across the mid-frame. Deep slate-blue and charcoal scorched-ink sky layers keep dark region luminance above 40, leaving wide breathing vertical negative space across the upper sky for title typography and the lower-center mist for mobile login interface placement. Strong directional moonlight and warm ember under-glow rim-light the weathered bronze links and carved woodblock pagoda eaves. Pre-planted glowing vermilion cinnabar talisman embers float near the lower cliff base alongside layered wisps of dark sumi-e remnant clouds, architecture locked in monumental stillness, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Engraved vermilion cinnabar talisman runes along the massive antique bronze chains pulse slowly with restrained ember luminescence while a hanging bronze pagoda bell stays nearly still with an imperceptible micro-sway. Glowing vermilion cinnabar embers drift steadily upward from the cliff base as dark slate-blue sumi-e remnant clouds glide slowly horizontally across the vertical sky. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 3.2 `ei_02_kunxu_xuanli` — 昆墟悬黎竖屏秘境过场
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 6.73s–6.8s silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 vertical master`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Vertical Realm Transition)
- **UI Negative Space Zone:** Upper 30% and lower 24% calm slate-blue ink mist reserved for portrait realm title plaque and bottom loading progress bar.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color vertical mythic landscape of the Kunxu Xuanli secret realm, featuring tall ancient weathered Shang-Zhou bronze altar pillars on rugged carved stone ledges framing suspended crystalline Xuanli archaic jade shards floating motionless in the central vertical chasm. Rich charcoal and deep slate-blue sumi-e ink washes maintain dark luminance above 40 with generous misty negative space across the upper third and bottom fourth for portrait HUD overlays. Strong diagonal celestial rim-lighting pierces the high clouds to illuminate translucent mutton-fat and celadon jade facets and vermilion cinnabar seal carvings. Pre-planted luminous jade dust motes and layered horizontal sumi-e cloud ribbons surround the poised floating crystals, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The suspended archaic Xuanli jade crystal shards hover motionless in fixed positions while their internal celadon-gold veins and cinnabar seal inlays breathe with a slow rhythmic glow. Deep slate-blue scorched-ink cloud ribbons flow smoothly horizontally from left to right as fine jade-lit dust motes drift gently upward through the vertical mist column. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 3.3 `ei_03_longbo_abyssgate` — 幽海龙伯深渊巨门（竖屏）
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 6.73s–6.8s silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 vertical master`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Vertical Realm Transition)
- **UI Negative Space Zone:** Tall central abyssal gateway water column and upper 28% slate-teal pelagic void left uncluttered for vertical chapter HUD.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color vertical underwater monument depicting the Longbo Abyssal Giant Gate, twin soaring Shang-Zhou matte antique bronze pylons carved with archaic dragon-bone reliefs flanking the left and right margins from dark volcanic seabed stone. Deep abyssal slate-blue and indigo-charcoal ink layers keep shadow luminance above 40, leaving a tall calm open water negative space column through the central vertical gateway and upper third. Strong cold bioluminescent shafts angle vertically down from above, catching patinated bronze edges, muted gold inscriptions, and twin vermilion cinnabar guardian-eye inlays. Pre-planted luminous deep-sea marine snow particles and faint subsurface caustic lines rest across the motionless megalithic threshold, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Archaic matte-gold bronze inscriptions and vermilion cinnabar guardian-eye inlays on the twin undersea pylons breathe slowly with a solemn low-frequency pulse. Fine bioluminescent abyssal dust particles rise steadily upward along the tall slate-blue water column while soft subsurface caustic light shimmers subtly across the carved bronze reliefs. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 3.4 `ei_04_yanzhou_firegrove` — 炎洲火林（竖屏）
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 6.73s–6.8s silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 vertical master`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Vertical Realm Environment)
- **UI Negative Space Zone:** Upper 35% and central smoky slate-ash vertical sky clearing reserved for portrait realm header and stage drawer overlay.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color vertical wilderness of Yanzhou Firegrove, towering gnarled iron-bone petrified trees rendered with bold carved scorched-ink strokes framing the lower sides from cracked basalt fissures inlaid with antique Shang-Zhou bronze veins. Dark slate-charcoal and warm ash-indigo vertical sky washes preserve shadow luminance above 40, creating wide uncluttered negative space across the upper third and central sky corridor. Intense directional vermilion magma under-lighting from glowing ground fissures casts crisp copper-red rim light along the motionless twisted trunks. Pre-planted rising vermilion cinnabar fire-stream embers and translucent charcoal ink-smoke wisps float steadily upward through the vertical canopy gap, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Molten vermilion cinnabar veins embedded within the basalt ground fissures pulse softly with warm copper rim light across the motionless iron-bone tree trunks. Luminous cinnabar fire-stream embers and fine ash motes drift unidirectionally upward at a calm steady pace alongside wisps of dark scorched-ink smoke through the vertical sky. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 3.5 `ei_05_xuanzhou_jadevoid` — 玄洲碧虚（竖屏）
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 6.73s–6.8s silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 vertical master`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Vertical Realm Environment)
- **UI Negative Space Zone:** Upper-right and lower-center open celadon-lapis mist void (55% vertical area) reserved for portrait world-map nodes and realm lore cards.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color vertical immortal realm of Xuanzhou Jadevoid, a sheer hanging precipice painted in cold malachite-emerald and lapis-lazuli mineral pigments descending along the left edge, crowned mid-cliff by quiet Shang-Zhou matte antique bronze pavilions with subtle vermilion cinnabar eaves seals. Deep slate-jade and charcoal-blue ink shadows hold luminance above 40 while the upper third and right-center open into serene vertical negative space of layered void mist. Crisp silver-celadon directional sidelight sculpts the woodblock cliff strata and patinated bronze roofs. Pre-planted horizontal ribbons of luminous jade spirit-mist and tiny suspended mineral-gold motes float calmly across the motionless precipice, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Faint vermilion cinnabar eaves talismans and matte-gold roof finials on the cliffside bronze pavilions shimmer softly in the crisp celadon sidelight. Translucent jade spirit-mist ribbons glide slowly and continuously across the vertical malachite-lapis cliff face while tiny mineral-gold motes float gently in the void. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 3.6 `ei_06_mythic_beast_codex` — 高阶异兽动态真形图鉴底板（竖屏）
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 (MP4 H.264, 24fps, 15.8s pingpong silent loop, luminance >= 40 dark floor, <= 2.0 MB) + 1080x1920 vertical master`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **24 credits** (Standard Production Codex Master — `pingpong` keeps carved woodblock armor lines ghost-free)
- **UI Negative Space Zone:** Top 32% slate-blue sumi-e void and bottom 16% plinth margin reserved for Codex True-Form stats and skill badges.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Woodblock sumi-e heavy-color vertical codex portrait of an apex Shang-Zhou mythic guardian beast crouched in a locked mountain-anchoring posture atop an engraved dark basalt pedestal in the lower-middle third. Its powerful torso wears matte antique bronze armor plates with organic mortise-and-tenon joints, carved ink fur strokes, and fierce glowing vermilion cinnabar eyes. Deep slate-blue and charcoal ink backdrop keeps dark luminance above 40 with clean uncluttered negative space filling the upper third for codex typography. Strong dramatic top-left rim lighting highlights the bronze ridges and cinnabar horns, surrounded by pre-planted hovering gold-stone aura motes and soft scorched-ink vapor wisps, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The crouched mythic beast remains completely locked on its stone pedestal with only a slow heavy chest breathing motion while its vermilion cinnabar eyes and bronze armor runes pulse gently in brightness. Hovering gold-stone aura motes and soft scorched-ink vapor wisps oscillate weightlessly in place around its shoulders without directional drift. Preserve exact woodblock sumi-e carved ink and antique Shang-Zhou bronze heavy-color art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

## 4. Product Line 2 — 《言灵大陆：异乡旅人 (Logos: Wayfarer)》 (5 Pairs)

**Art Identity:** Rich painterly fantasy RPG illustration tailored for Wave 14 ornate brass & crimson seal UI chrome (`<OrnateFrame>`, `<HeroPortraitMedallion>`, `<CrimsonSealButton>`, `<BrassPlaqueButton>`), warm atmospheric depth.

### 4.1 `lw_01_world_law_title` — 言灵浮空碑标题主界面
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 (pwa-webm VP9 <= 1.8 MB + MP4 H.264 fallback, 24fps, 6.8s loop, WebGL2 PWA title backdrop)`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Flagship Title Screen)
- **UI Negative Space Zone:** Right-half twilight amber-indigo sky reserved for Logos title emblem, `<BrassPlaqueButton>` menu stack, and `<CrimsonSealButton>` start CTA.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Rich painterly fantasy RPG title illustration showing a colossal weathered stone World-Law Monolith suspended quietly in the distant upper-left sky, inlaid with warm burnished brass glyphs glowing softly at golden-hour twilight. In the lower foreground, a tranquil hillside meadow of warm olive-gold grass overlooks a misty valley while the right half opens into spacious velvety indigo-amber sky negative space tailored for ornate brass and crimson seal menu chrome. Warm directional sunset rim light gilds the monolith edges and grass tips, with pre-planted floating golden stardust motes and soft valley mist layers resting calmly across the scene, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The distant floating World-Law Monolith hangs stationary in the twilight sky as its burnished brass rune inlays pulse gently with warm golden radiance. Foreground meadow grass blades sway softly in a light evening breeze while luminous golden stardust motes drift slowly upward through the valley mist. Preserve exact rich painterly fantasy RPG illustration art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 4.2 `lw_02_mistbridge_lantern_fest` — 雾桥夜灯节
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 (pwa-webm VP9 <= 1.8 MB + MP4 H.264, 24fps, 6.8s loop, festival event backdrop)`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Flagship Festival Showcase)
- **UI Negative Space Zone:** Upper-right deep sapphire night sky and calm lower-right river surface reserved for `<OrnateFrame>` festival dialogue and quest plaques.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Rich painterly fantasy RPG nighttime illustration of the Mistbridge Night Lantern Festival, featuring an ancient carved stone arch bridge draped in soft silver river fog on the left-center, lined with wrought-brass lanterns casting warm amber reflections onto the dark glassy canal below. A scattering of glowing warm-gold Kongming paper sky lanterns floats high in the deep sapphire night sky while generous dark indigo negative space remains clear across the upper-right quadrant. Strong contrast between cool blue moonlight mist and warm golden lantern light sculpts the wet masonry, with pre-planted shimmering water ripples and soft floating ember-warm lantern specks, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Warm wrought-brass bridge lanterns glow with a gentle candle flicker while the stone arch bridge and misty riverbanks stay completely stationary. Warm golden lantern reflections ripple softly across the dark river surface as the pre-existing sky lanterns ascend at an ultra-slow dreamlike pace through drifting silver river mist. Preserve exact rich painterly fantasy RPG illustration art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 4.3 `lw_03_edict_weaver_atelier` — 言灵织法工坊
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 (pwa-webm VP9 <= 1.8 MB + MP4 H.264, 24fps, 16.0s pingpong loop, 3-Slot World-Law Weaver backdrop)`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **24 credits** (Standard Production Atelier Workbench)
- **UI Negative Space Zone:** Right 50% softly shadowed walnut study interior reserved for 3-Slot World-Law Weaver `<OrnateFrame>` workbench overlay.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Rich painterly fantasy RPG interior illustration of the Edict Weaver Atelier, angled onto a heavy dark-walnut scholar desk on the left holding an intricate three-slot antique brass astrolabe inlaid with crimson wax seals, flanked by rolled vellum scrolls and a single tall beeswax candle in a brass holder. The right half dissolves into warm, softly defocused mahogany shelving negative space so ornate UI chrome sits cleanly without visual competition. Warm directional candlelight and cool moonlight from a side casement highlight the brushed brass rings, alongside pre-planted hovering golden mana motes and a steady teardrop candle flame, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Inscribed runes within the three-slot antique brass astrolabe breathe slowly with warm golden-crimson luminescence while the beeswax candle flame sways gently in place. Fine golden mana dust motes hover and oscillate weightlessly in the warm candlelight above the vellum scrolls without drifting off-screen. Preserve exact rich painterly fantasy RPG illustration art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 4.4 `lw_04_feihualing_moon_courtyard` — 飞花令月夜庭院
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 (pwa-webm VP9 <= 1.8 MB + MP4 H.264, 24fps, 6.8s loop, 4-language Feihualing duel scene)`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Poetry Courtyard)
- **UI Negative Space Zone:** Center-right moonlit slate courtyard and dark night sky reserved for Feihualing verse prompt cards and timer seal.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Rich painterly fantasy RPG moonlit courtyard illustration for the Feihualing poetry gathering, showing a blossoming crimson-blossom plum tree arching gracefully from the left margin over a quiet rain-washed flagstone terrace and carved stone tea table with brass wine cup. Cool silver moonlight bathes the misty courtyard while leaving expansive, uncluttered deep-indigo night sky and smooth slate negative space across the center-right. Crisp lunar rim light catches the wet stone edges and ruby blossoms, with pre-planted soft-focus crimson petals suspended mid-air in a gentle diagonal descent alongside silver night mist, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Blossom clusters on the arching plum branch stir almost imperceptibly in a quiet night breeze while a faint ripple crosses the moonlit reflection inside the brass cup. Soft-focus crimson flower petals drift slowly and continuously downward on a gentle diagonal path through faint silver courtyard mist. Preserve exact rich painterly fantasy RPG illustration art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 4.5 `lw_05_wayfarer_medallion_portrait` — 异乡旅人对话微动半身像
- **Aspect Ratio & Export Profile:** `9:16` · `1080x1920 master + 512x512 circular medallion crop (pwa-webm VP9 <= 1.8 MB, 24fps, 16.0s pingpong loop)`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **24 credits** (Standard Production Portrait — `pingpong` guarantees zero crossfade double-lash ghosting)
- **UI Negative Space Zone:** Generous dark amber-indigo bokeh margin around head and shoulders for circular `<HeroPortraitMedallion>` mask and dialogue nameplate.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Rich painterly fantasy RPG half-body character portrait of the young Wayfarer traveler wearing a deep forest-wool cloak fastened with an antique engraved brass brooch and crimson silk cord, poised in a calm three-quarter front stance with a quiet, gentle, expressive open-eyed gaze toward the viewer. Soft warm lantern key light from the left and cool twilight rim light from behind sculpt loose dark-chestnut hair strands and subtle fabric texture. Surrounded by clean, deeply defocused warm-umber and twilight-indigo bokeh negative space sized cleanly for an ornate medallion crop, with pre-planted loose hair wisps and faint warm dust motes, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Maintaining a calm poised posture and steady head position, the Wayfarer breathes softly and performs one natural slow eye blink mid-clip before smoothly returning to the exact initial gentle open gaze while loose hair strands sway lightly in a soft breeze. Faint warm lantern dust motes hover subtly in the out-of-focus background without drifting across the face. Preserve exact rich painterly fantasy RPG illustration art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

## 5. Product Line 3 — 《锦池物语 (PondHeist / KoiHaven: Living Pond)》 (7 Pairs — All V6 7-Tier Ponds)

**Art Identity:** Song-dynasty celadon porcelain & photorealistic natural aquatic zen aesthetics.
**Mandatory V6 Safe-Zone & Koi Hover Rule:** The in-app core remains 100% native Metal 3D water + 4-layer food-web simulation; these 7 pairs power external App Store Previews, Xiaohongshu vertical reels, iPhone Lock Screen Live Photos (`.heic + .mov`), and 1-hour 4K YouTube/Bilibili Lo-Fi streams. Every tier honors the V6 `>=88pt` top-left Game Center safe zone, `>=18pt` edge inset, and bottom centered 4-tab capsule dock (`养鱼 | 生态 | 夜钓 | 图鉴`). All fish stay **poised/hovering in fixed coordinates** gently waving pectoral fins in place—zero cross-screen swimming!

### 5.1 `kh_01_celadon_lotus_bowl` — I 青瓷荷钵 · 宋瓷冰裂纹釉沿与细雨荷叶
- **Aspect Ratio & Export Profile:** `9:16` · `1080x1920 App Preview / Xiaohongshu / Live Photo vertical master (MP4 H.264/H.265, 30fps, 6.8s loop) + 16:9 Lo-Fi study variant note`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Hero Tier-I Iconic Xiaohongshu & App Preview Showcase)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Frame the curved Song-dynasty crackle-glaze celadon rim along the left and lower arc, leaving tranquil jade-green water across the right 55% for desktop workbench widgets and Lo-Fi clock overlays.
  - *9:16 Xiaohongshu / App Preview:* Center-offset overhead macro framing keeping `>=18pt` edge inset, top-left `88pt` uncluttered water/rim zone for Game Center pill, and calm lower-fifth water negative space for the V6 4-tab capsule dock.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic overhead zen aquatic study of a Song-dynasty Longquan celadon porcelain lotus bowl featuring fine ice-crackle glaze along its curved rim, filled with crystal-clear jade-tinted water over smooth white river sand. Two small red-and-white Kohaku koi hover poised and stationary near a floating emerald lotus leaf holding a glistening silver dewdrop, leaving generous calm water negative space at the top-left corner and bottom fifth. Soft overcast courtyard daylight casts luminous subsurface caustics onto the porcelain floor, with pre-planted delicate concentric drizzle rings on the water surface, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The two Kohaku koi stay poised in their exact hovering spots beneath the lotus leaf, gently undulating only their translucent pectoral fins in place without swimming across the bowl while the lotus leaf and silver dewdrop quiver slightly. Fine drizzle droplets create delicate expanding concentric water rings and soft shimmering porcelain caustics across the surface. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.2 `kh_02_courtyard_grand_pond` — II 锦庭广池 · 夜雨石灯笼倒影
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 macOS workbench & YouTube Lo-Fi master (MP4 H.264/H.265, 30fps, 6.8s loop) + 9:16 vertical crop guide`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Hero Tier-II Default Pond Flagship)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Position the mossy carved stone lantern and wet bluestone coping in the upper-right third so warm amber reflection shimmers mid-right while dark mirror-like pond water spans left and bottom.
  - *9:16 Xiaohongshu / App Preview:* Crop or compose vertically around the upper-right stone lantern glow and three central poised koi, preserving top-left safe clearance and dark lower water margin for V6 dock chrome.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic high-angle nighttime courtyard koi pond inspired by Song-dynasty garden aesthetics, wet dark bluestone coping and a moss-covered stone lantern glowing softly at the upper-right edge, casting a warm amber reflection onto deep tranquil indigo-emerald water. Three prized Taisho Sanke and golden Ogon koi hover motionless in balanced triangular poise near dark submerged slate, keeping clean calm water negative space across the top-left corner and bottom center. Cool silver rainlight contrasts with the warm lantern reflection, featuring pre-planted fine night-rain ripples and subtle golden subsurface caustics, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The three prized koi remain poised in their exact positions, gently fanning their pectoral fins and slow-breathing gills in place with zero forward swimming while the stone lantern flame glows steadily. Light night raindrops form soft overlapping ripples that gently shimmer the warm amber lantern reflection across the dark water surface. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.3 `kh_03_jiangnan_clear_stream` — III 江南清溪 · 青苔卵石与水面波光
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 Lo-Fi & desktop master (MP4 H.264/H.265, 30fps, 6.8s loop) + 9:16 vertical framing guide`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Tier-III Pond)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Anchor mossy boulders and ribbon-grass along the right bank margin so open sun-dappled pebble stream bed stretches cleanly across top-left and lower-center UI regions.
  - *9:16 Xiaohongshu / App Preview:* Frame mossy stream edge at upper-right with central hovering koi facing upstream into gentle current ripples, leaving clean shallow pebble space at top-left and bottom.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic overhead view of a crystal-clear Jiangnan spring stream bed lined with velvet-moss river cobbles on the right bank, smooth celadon-gray pebbles beneath shallow glass-clear water, and slender submerged vallisneria grass blades leaning gently. Two calico Showa koi and four tiny silver forage minnows hold stationary upstream poise in place without forward travel, leaving calm low-clutter pebble water negative space across the top-left and lower center. Crisp morning sunbeams create bright interlaced golden caustic webs across the mossy stones alongside pre-planted gentle surface wavelets, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The two Showa koi and tiny silver minnows hold their exact upstream hovering spots against the gentle current with subtle stationary tail-tip micro-balance while submerged water-grass ribbons wave softly in place. Delicate surface wavelets and golden sunlight caustic webs ripple continuously downstream across the mossy river pebbles. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.4 `kh_04_emerald_bamboo_rainforest` — IV 翠竹雨林 · 斑驳竹影与薄雾水汽
- **Aspect Ratio & Export Profile:** `9:16` · `1080x1920 Xiaohongshu / App Preview / Live Photo master (MP4 H.264/H.265, 30fps, 6.8s loop) + 16:9 Lo-Fi framing guide`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Tier-IV Pond)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Place wet mossy bamboo culms and fern fronds along the right edge, casting diagonal dappled bamboo shadows across wide jade-green water on the left.
  - *9:16 Xiaohongshu / App Preview:* Overhanging emerald bamboo leaves frame the upper-right margin only, keeping top-left Game Center zone clear and centering golden sunbeam dappled reflections above the calm lower dock zone.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic vertical overhead view of a secluded emerald bamboo rainforest spring pool, deep translucent jade-green water bordered at the upper-right corner by wet mossy rock and overhanging green bamboo leaves. Three metallic Yamabuki gold and platinum koi hover completely poised in tranquil equilibrium inside a diagonal shaft of warm forest sunlight, leaving calm dark-emerald negative space at the top-left and bottom fifth. Crisp dappled bamboo-leaf shadows fall across the water alongside pre-planted translucent white water-vapor mist ribbons and shimmering subsurface caustics, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The three golden and platinum koi remain poised in their exact sun-dappled positions, gently undulating only their delicate pectoral fins in place while overhanging bamboo leaf tips and their dappled water shadows sway softly. Translucent forest water-vapor mist drifts slowly horizontally above the emerald surface as soft light caustics shimmer below. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.5 `kh_05_coral_shallow_sea` — V 珊瑚浅海 · 阳光焦散光斑与海葵轻摇
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 Lo-Fi & desktop master (MP4 H.264/H.265, 30fps, 16.0s pingpong loop) + 9:16 vertical framing guide`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **24 credits** (Standard Production Tier-V Pond)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Cluster pastel staghorn coral and soft sea anemones along the right reef shelf so bright turquoise sand flat remains uncluttered across left and center.
  - *9:16 Xiaohongshu / App Preview:* Place reef shelf along the middle-right margin with turquoise caustic sand flat spanning top-left and bottom-center safe zones for clean vertical App Store preview overlays.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic overhead aquatic vista of a crystal-clear turquoise coral shallow lagoon, sculpted pastel ivory-and-rose coral heads and soft sea anemones nestled along the right reef edge beside ripples of pure white coral sand. Graceful butterflyfish and iridescent reef damselfish hover poised in stationary equilibrium beside the reef without swimming across the open sand, leaving bright uncluttered aquamarine water negative space across the top-left and lower center. Brilliant tropical midday sun casts a crisp geometric honeycomb caustic web over the white sand and pre-planted soft anemone tentacles, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Pastel sea anemone tentacles sway gently back and forth in the calm tidal swell while the hovering reef fish hold their exact stationary spots beside the coral with subtle pectoral fin flutters. Bright turquoise sunlight caustic patterns shimmer and oscillate softly across the white rippled coral sand. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.6 `kh_06_abyssal_giant_screen` — VI 深海巨幕 · 幽蓝生物微光浮游粒子
- **Aspect Ratio & Export Profile:** `16:9` · `1920x1080 OLED & desktop Lo-Fi master (MP4 H.264/H.265, 30fps, 6.8s loop) + 9:16 vertical framing guide`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Tier-VI Pond)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Wide aquarium-cinema framing with dark volcanic basalt silhouettes confined to lower-right corner and open sapphire abyssal water filling 75% of the frame.
  - *9:16 Xiaohongshu / App Preview:* Vertical deep-water column with diagonal pelagic sun-rays entering from top-right, poised luminous guardian fish in middle-right, and clean sapphire negative space top-left and bottom.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic meditative deep-ocean giant-screen aquatic scene, rich midnight-sapphire and deep cobalt water column framed only at the lower-right base by dark volcanic basalt rock encrusted with faint cyan bioluminescent sponges. Two majestic silver-blue pelagic fish and a dark-scaled guardian hover poised and motionless in mid-water equilibrium, leaving vast tranquil dark-blue negative space across the top-left and bottom center. Long diagonal shafts of cold pelagic blue light pierce from above, illuminating pre-planted glowing cyan-sapphire bioluminescent plankton motes suspended in the still abyss, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The hovering silver-blue and dark-scaled deep-water fish stay locked in their poised mid-water positions with slow minimal fin stabilization and faint gill movement. Glowing cyan-sapphire bioluminescent plankton particles drift slowly upward while the diagonal pelagic light shafts shimmer subtly in intensity. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 5.7 `kh_07_polar_secret_realm` — VII 极地秘境 · 极光冰海折射与冰晶微尘
- **Aspect Ratio & Export Profile:** `9:16` · `1080x1920 App Preview / Xiaohongshu / Live Photo prestige master (MP4 H.264/H.265, 30fps, 6.8s loop) + 16:9 Lo-Fi framing guide`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **74 credits** (Hero Tier-VII Prestige Endgame Showcase)
- **Dual-Framing Notes:**
  - *16:9 Lo-Fi Desktop:* Sculpted translucent sapphire glacial ice shelf anchored along the right margin, refracting emerald-violet aurora bands across dark mirror-clear polar water on the left.
  - *9:16 Xiaohongshu / App Preview:* Crystalline ice shelf arcs gently along the middle-right edge with platinum-white koi poised centrally below it, keeping top-left and lower dock zones dark, calm, and high-contrast for UI.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Photorealistic vertical overhead aquatic sanctuary of a serene polar secret realm, crystal-clear dark arctic water bordered along the middle-right edge by a sculpted shelf of translucent glacier-blue sea ice. Two luminous platinum-white Purachina koi hover poised and completely stationary beside the submerged ice facet, leaving calm dark indigo-teal water negative space across the top-left corner and bottom fifth. Overhead emerald-green and soft violet aurora borealis light refracts through the water and ice edges, illuminating pre-planted fine suspended ice-crystal motes and gentle aurora caustic ripples, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The two platinum-white koi remain poised in their exact hovering locations beside the submerged glacier ice, moving only their delicate translucent pectoral fins gently in place. Soft emerald and violet aurora borealis reflections ripple slowly across the dark arctic water while fine crystalline ice motes drift gently upward. Preserve exact Song-dynasty celadon porcelain and photorealistic natural aquatic zen art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

## 6. Product Line 4 — 《深空典藏馆 (CollectionLife)》 (4 Pairs)

**Art Identity:** Concept A (`@pocket/liquid_glass`, `glisse` v0.6.0) deep-space OLED dark ambient backdrops (`mean luminance 12–28`, 80%–85% ultra-clean bokeh negative space engineered to sit underneath refractive Liquid Glass album, game, film, and humanities cards without sharp edge interference).

### 6.1 `cl_01_ost_vinyl_nebula_dust` — OST 试听深空暗金微尘呼吸
- **Aspect Ratio & Export Profile:** `16:9` · `1280x720 game-light-mp4 <= 2.0 MB + 1920x1080 master (24fps, 15.8s pingpong loop)`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **5 credits** (Low-Frequency OLED Bokeh Tier)
- **UI Negative Space Zone:** 85% low-frequency obsidian-indigo negative space across entire central card grid and audio transport bar.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Deep-space OLED dark ambient atmospheric bokeh backdrop for a luxury music archive, ultra-restrained low-luminance obsidian and midnight-indigo void softly grazed along the lower-left arc by an out-of-focus warm brushed-gold rim curve evocative of an abstract vinyl horizon. Broad velvety dark negative space fills over eighty-five percent of the composition so refractive Liquid Glass album cards remain effortlessly legible above soft chromatic gradients. Subtle directional champagne-gold rim glow illuminates pre-planted ultra-fine defocused golden nebula dust motes and two soft amber bokeh orbs suspended motionless in deep darkness, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The soft out-of-focus brushed-gold horizon arc and amber bokeh orbs breathe subtly in warm champagne luminance without shifting position. Ultra-fine defocused golden nebula dust motes oscillate weightlessly in zero-gravity darkness with minimal serene motion. Preserve exact deep-space OLED dark ambient atmospheric bokeh photography art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 6.2 `cl_02_cyber_rain_window_bokeh` — 科幻影音馆霓虹雨痕虚化窗景
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 <= 2.0 MB + 1080x1920 master (24fps, 6.75s loop)`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **24 credits** (Standard Production Tier for Wet-Glass Condensation Physics)
- **UI Negative Space Zone:** Full-frame soft macro bokeh free of sharp architecture so `glisse` Liquid Glass refraction picks up subtle cyan-magenta specular hues.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Deep-space OLED dark ambient atmospheric bokeh macro view through a tinted midnight high-rise window at night, restrained dark slate-obsidian luminance softly accented by deeply out-of-focus muted teal-cyan and dusky magenta city bokeh circles far in the distance. Eighty percent of the dark vertical canvas remains smooth, low-contrast negative space tailored to sit quietly beneath refractive Liquid Glass media cards without sharp edge interference. Cool wet-neon rim reflections catch a sparse scattering of pre-planted tiny silver raindrops and delicate vertical condensation micro-trails resting on the dark glass, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. Distant deeply defocused teal-cyan and dusky magenta bokeh circles shimmer softly in intensity while remaining anchored in the dark night void. A few sparse microscopic rain beads glide very slowly downward along pre-existing wet condensation micro-trails on the dark window glass. Preserve exact deep-space OLED dark ambient atmospheric bokeh photography art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 6.3 `cl_03_cinema_amber_projector_beam` — 电影典藏馆暗房暖珀光束微尘
- **Aspect Ratio & Export Profile:** `16:9` · `1280x720 game-light-mp4 <= 2.0 MB + 1920x1080 master (24fps, 15.8s pingpong loop)`
- **Loop Mode & Flow Credit Tier:** `pingpong` · **5 credits** (Low-Frequency OLED Bokeh Tier)
- **UI Negative Space Zone:** Velvet charcoal-black perimeter and ultra-soft volumetric beam center keeping contrast clean under poster cards.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Deep-space OLED dark ambient atmospheric bokeh study of a quiet private screening room in velvet darkness, featuring a single soft-edged diagonal warm-amber projector light cone angling gently from the upper-left into deep espresso-obsidian shadow. Restrained low overall luminance leaves wide uncluttered dark negative space across the center and right so refractive Liquid Glass film cards gleam subtly without glare. Soft volumetric tungsten-amber sidelight reveals pre-planted out-of-focus silver-gold dust motes suspended calmly inside the quiet beam, no text, no watermark, no UI, no frame, clean edge-to-edge 16:9 composition
  ```
- **Google Flow (`Frames · 16:9 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The soft diagonal warm-amber projector beam holds its exact angle while breathing with a subtle archival film-lamp warmth fluctuation. Out-of-focus silver-gold dust motes suspended inside the light cone float and oscillate gently in place without crossing abruptly out of the beam. Preserve exact deep-space OLED dark ambient atmospheric bokeh photography art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```

### 6.4 `cl_04_oriental_ink_rain_mist` — 东方人文馆极暗烟雨留白
- **Aspect Ratio & Export Profile:** `9:16` · `720x1280 game-light-mp4 <= 2.0 MB + 1080x1920 master (24fps, 6.75s loop)`
- **Loop Mode & Flow Credit Tier:** `xfade 1.2s` · **5 credits** (Low-Frequency OLED Bokeh Tier)
- **UI Negative Space Zone:** 85% deep charcoal-celadon void negative space with subtle lower-third mist glow for Liquid Glass book spines.
- **Nano Banana 2/3 Static Prompt:**
  ```text
  Deep-space OLED dark ambient atmospheric bokeh composition inspired by minimalist Song-dynasty nocturnal ink wash, ultra-dark charcoal-obsidian and muted celadon-slate gradients keeping eighty-five percent of the vertical canvas as serene uncluttered negative space for refractive Liquid Glass book collection cards. A faint cool moonlit mist band glows softly across the lower third without any sharp objects or architectural lines. Subtle silver-jade directional twilight grazes pre-planted gossamer wisps of dark sumi-mist and ultra-fine diagonal silver drizzle threads suspended quietly in the night air, no text, no watermark, no UI, no frame, clean edge-to-edge 9:16 composition
  ```
- **Google Flow (`Frames · 9:16 · 8s`) Locked-Camera Video Prompt:**
  ```text
  Locked static tripod camera, zero camera pan, zero zoom, zero tilt, zero dolly, completely stationary background framing. The faint moonlit celadon-slate glow in the lower third breathes with quiet meditative stillness across the dark charcoal void. Gossamer dark sumi-mist wisps drift slowly horizontally while ultra-fine silver drizzle threads descend softly and continuously through the night air. Preserve exact deep-space OLED dark ambient atmospheric bokeh photography art style, lighting, architecture, proportions, and facial/creature details from the first frame without morphing or new objects.
  ```
