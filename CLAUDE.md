# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

**SRT (Social Robotic Telescope)** — an autonomous observatory controller for "Iris". Users request deep-sky object (DSO) images via a self-hosted web chat interface (accessible over Tailscale); the system optimizes nightly imaging, controls hardware, monitors safety, and posts results. Mastodon mirroring is available as an optional feature. The goal is fully unattended operation.

## Setup

```bash
# Install uv (once)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create and activate virtualenv (Python 3.13+ required, per pyproject.toml).
# Use uv's default .venv path — `uv pip` auto-discovers it; a differently
# named venv will be silently ignored by uv and cause import errors.
uv venv --python 3.13
source .venv/bin/activate

# Install dependencies. requirements.txt is the whole list; uv.lock is not
# (66 packages against ~230). Never `uv run` in a deployed checkout: it syncs
# .venv to uv.lock and can recreate it (2026-12-10, below).
uv pip install -r requirements.txt

# Create private config (required before running anything)
cp configs/config_blank_private.py configs/config_private.py
# Then fill in API keys/tokens in config_private.py
```

## Running

```bash
# Start both Social Server and Scheduler together
python end_points/start_srt.py

# Or run individually:
python end_points/scheduler_server.py   # Nightly state machine
python cmd_processing/social_server.py  # Web chat server

# Observatory startup/shutdown sequences
python end_points/start.py   # Power on mount, lights off
python end_points/end.py     # Park scope, close roof, dehumidifier on

# Safety check before imaging
python end_points/goforimagecheck.py

# Audio anomaly detection (run in observatory)
python sentry/audio_classify.py
```

## Architecture

The system has two long-running processes launched by `end_points/start_srt.py`:

1. **Social Server** (`cmd_processing/social_server.py`) — Runs a FastAPI/WebSocket web chat server on port 8095. Parses commands (`image`, `best`, `tonight`, `status`, `calendar`, `latest`, etc.) and dispatches them. Only responds to users listed in `Super Users` config. Posts status/images back to the web chat (and optionally mirrors to Mastodon via `mastodon_mirror` config flag).

2. **Scheduler Server** (`end_points/scheduler_server.py`) — State machine that runs daily: waits for noon → checks best DSO for tonight → waits for pre-sunset → generates NINA sequence → triggers imaging. States: `WAITING_FOR_NOON → NOON_CHECK → WAITING_FOR_PRE_SUNSET → PRE_SUNSET_CHECK → IMAGING`. With `conductor.drives_checks` on (ADR 0015, built 2026-10-16, **on since 2026-10-16**; first conductor-planned night 10-17) the conductor's clock makes the noon and sunset decisions (`iris/conductor/clock.py`, journaled as `NIGHT_PLAN`, served by `GET /v1/plan`) and the scheduler only carries them out (`driven_cycle`): it never ranks to decide, and no plan from the conductor means no night.

Admin push notifications go via **Pushover** (`utils/pushover.py`, rate-limited to 6/min; priority 2 bypasses the limit and repeats until acknowledged). MQTT was deleted 2026-10-18.

**Autonomy gaps (docs/AUTOMATION_PLAN.md, ADR 0016, 2026-10-29).** The plan to run unattended, in the owner's order: A auto-stop, B alerting, C filter selection, D one-tap publishing, E queue suggestions, F the rest. Built so far:

- **Auto-stop** (`control/auto_stop`): a waiting target is done when `convergence.is_dso_done` says so AND the filter advisor's frame goals are all met (both, since 2026-10-31, the owner's call: the levelled curve passed IC 410 on 19 O-III frames, noise-limited but thin; it was either before), or when it has SHOT `planner.auto_stop_cap` (2.0) times its type's goal total (240 narrowband / 264 broadband frames): retired `converged` with a reason starting "cap:" and one priority-0 push, since with both verdicts required a target the advisor cannot type would otherwise take a slot forever; the registry's CONVERGED state (`iris/conductor/targets`) and the audit read the same whole verdict (`auto_stop.is_finished`), not the curve alone, so the site cannot call a target converged while the queue keeps imaging it; a light-curve monitor is judged by neither: it is done when it can draw its curve (2026-10-31, `photometry.lightcurve.coverage`: every star with a period on the entry has a nightly point in 8 of 10 phase bins; no period, never), and the registry never marks a monitor CONVERGED from its stack's SNR. **A monitor's measurements are AAVSO-grade since the afternoon of 2026-10-31** (`photometry/lightcurve`, `photometry/aavso`, chat `aavso <dso> [filter]`, `scripts/aavso_export.py`): every frame is bias/dark/flat calibrated with the stacker's masters, the target's raw peak at `SATURATION_ADU` (60000) drops the frame and a saturated sequence star leaves the zero point (the 60 s NGC 7790 frames put CF Cas at maximum right at the limit), the airmass at mid-exposure rides each record and the AMASS column, a frame whose calibrated sky falls more than 30 % from one third of the frame to another is dropped as obstructed (V1 on M31's disk reads 11 %) (`lightcurve.obstructed`, evening of 2026-10-31: the first half hour of every 60 s NGC 7790 slot, altitude 58 azimuth 38, had the sky halving left to right and every star on the right side a magnitude faint, the north-east tree line in the beam: N.I.N.A releases a target the moment it clears the `configs/my.hrz` line, 57 deg at azimuth 37, and the survey of 850 frames shows the sky gradient gone only from 61 deg, so the file now reads 61.5 at azimuth 34 and 61.0 at 37 (planner and N.I.N.A read the same file; a north-east target starts ~35 min later); CG Cas on that side came out 0.9 mag faint against the chart stars on the left), a nightly point with an error past `MAX_POINT_ERR` (0.5) is a failed night and left out of the file and the distance mean, and the Extended Format file (CV/TG/TB/TR untransformed, ensemble with a held-back check star, the VSP chart named) is written under `cfg["aavso"]["obscode"]` (THCA) for a hand upload to WebObs; nothing is ever sent. A monitor whose entry carries a `distance` block ({a_v, g_to_v}) beside its period gets the Leavitt-law distance in its report (`lightcurve.distance_text`, Benedict 2007, intensity mean of the L nights, the fold's completeness stated); Hubble's V1 is the first. The noon plan (`control/night_plan.plan_tonight`) carries the list as `auto_stop` in the `NIGHT_PLAN` record and the scheduler posts it. `planner.auto_stop`: **`live` since 2026-11-02** (owner; Hubble V1 on a `reopen` hold through 11-22 for its second maximum); values `shadow` (list only) / `live` (writes queue status **`converged`**, the machine's word; `completed` stays the owner's `dbc`; `reopen <dso> [for N]` undoes it and holds auto-stop off the row for N nights, default 7, via `auto_stop_hold_until`, since its convergence record still says done) / `off`. The ranking takes only `waiting`, so `converged` leaves the night without touching the ranking. A `converged` or `waiting` target already in the site's gallery (the entry's id, title or picture names it; read from irisscience.org, the local checkout if that fails; never a monitor) is set `completed` at the noon refresh (`auto_stop.published`, 2026-11-04: IC 410 and Melotte 15 sat converged after a hand publish; `waiting` too since 2026-12-02, the owner's rule, after NGC 1055 went up on 12-01 while the advisor still wanted sharper L and the next noon gave it two more hours). `dbc <id>` journals a `QUEUE_FIELD` note and replans tonight when its target is in the noon plan (2026-12-02). The object type for the advisor is read offline (queue `obj_type`, then `local/dso_types.json`): unknown reads as broadband, whose goals a narrowband target never meets, so the error is always "not yet done". Since 2026-10-30 (C4) `image` stores `obj_type` on the new row from the grid's classifier (`auto_stop.type_word`: G galaxy, N nebula, else none) and the reply names it; older rows still fall back to the cache. `scripts/convergence_refresh.py` (PC task 09:15) recomputes any imaged target whose `convergence.json` entry is older than its newest frame.
- **The bell** (`iris/conductor/alerts.Alerter`, hooked after every journaled transition in `ShadowConductor.offer`): into a hold from outside one, or `CHECKS_FAILED` / `PLAN_FAILED` / `CAPTURE_LOST` / a `PLAN_BAD` whose `why` starts with `disk` → one priority-2 push with the day's newest north frame; `NightDriver._tick_noon`'s SKIPPED branch → one priority-1 reminder a day while held. Dedupe key (kind, state, day) in `local/alerts_state.json`. `cfg["alerts"]["enabled"]`. `noon_watch` flags "conductor's noon plan: skipped" as a problem. `end.py`'s "ROOF NOT CONFIRMED CLOSED" and a dawn retry that gives up are priority 2.
- **Disk is a stopping item on both machines.** `night_plan.apply_disk` calls the night off in the refuse band (`why` = "disk: …", `_skip_noon` says so, calendar stat `disk`); the morning check and `image!!` push a full disk at priority 2. On the Spark the floors come from the machine block (`disk_warn_free_gb` 400 / `disk_refuse_free_gb` 200, overlaid into `cfg["disk"]` by `configs/config._MACHINE_OVERRIDES`): `morning_trigger` refuses to sync or render below the floor and rings once a day (`local/spark_render/disk_alert.json`), warns once a day in the warn band and runs `scripts/spark_prune.py` as a report; `spark_morning_render` refuses too. The prune deletes only cached stacks (`local/n2n_lrgb_render/*_raw.npy` with a sidecar `built` older than `stack_keep_days`), never anything under `Targets`, `LIGHT`, `cdk17` or `models`.
- **Filters in the plan** (C1, 2026-10-30; `nina.filter_advisor`, **`default` since 2026-11-02**, the owner's flip after two weeks of shadow): **Hα on a galaxy needs the narrowband gain (2026-11-11, `filter_advisor.GALAXY_HA_NEEDS_GAIN`):** at gain 0 a galaxy's HII regions record below one count a frame (NGC 2276's 21 Hα frames of 11-10/11: 0.45 ADU each, the HALRGB and LRGB composites a third of a grey level apart, and the advisor had given Hα half the slot), so Hα sits out of a galaxy's set, whatever the entry or the frames on disk ask, until `cfg["nina"]["gain"]` carries an Hα entry (it does since 2026-11-20, so Hα is back in a galaxy's set); a nebula at gain 0 is fine (IC 410 Hα 3.6 ADU a frame) and is untouched. **The detail channel's sharpness bar scales with the target's best airmass (2026-11-19, `filter_advisor.sharp_limit`):** 2.4" x airmass-at-transit^0.6 (NGC 1055, transit 48.6 deg: 2.85"; overhead targets unchanged), because NGC 1055's every filter sat at 3.0-3.3" while IC 405 overhead gave 2.1-2.5" the same night and none of its L ever counted. The target board's progress meter counts by the advisor's own rule (`targets_board.progress`: its filter set, sharp frames for the detail channel only, usable for the rest, a weak line excused counts full). A filter the advisor sits out is named in its result (`sat_out`) and left out of the curve verdict too (`is_dso_done(ignore=)`, read by auto-stop and the target board, 2026-11-16): NGC 2276's 21 gain-0 Hα frames, a curve that can never flatten, held its converged LRGB in the queue. The measured level could not be the test: IC 410's S-II, worth having, sits at 0.68 ADU a frame beside that 0.45. the noon plan decides each slot's filter ratio (`control/night_plan.apply_filters`: the queue's explicit `filters` plan > a monitor's own plan > `fits_processing.filter_advisor` from the frames on disk, tonight's seeing and the moon > the generator's object-type split) and records it per slot in the `NIGHT_PLAN` record as `filters` / `filter_source` / `filter_reasons`, with `filter_mode` beside them. In `default` the scheduler hands the ratio to the generator as a preset (`_plan_for(preset=)`, the explicit-ratio path, read back the same way) and the chat line is "Filters tonight:"; in `shadow` the line is "Filter advisor (shadow, nothing changed):" with the ratio beside what the sequence holds. A ratio that changes between noon and sunset regenerates the sequence like a slot change (`_filter_plans_for`). **An explicit plan can expire (C2, same day):** `filters <dso> … for N` stores the last night as `filter_plan_until`; **since 2026-11-11 N counts IMAGED nights** (owner: "cloudy nights with no imaging should not count"): the row also carries `filter_plan_count` {nights, from, imaged}, the noon refresh recounts from the target's `<camera>/<night>/LIGHT/*.fits` folders before expiring (`filter_plan.count_imaged`, `nights_with_frames`), and `filter_plan_until` becomes the cap, max(30, 2 N) calendar nights; every reader goes through `control/filter_plan.active_plan` (the generator via `get_filter_plan`, the noon decision, the moon judge), the noon refresh drops expired plans (`expire_filter_plans`, recorded as `expired_filter_plans`, one chat line). A night is named after its evening; a sequence written before 06:00 is for the night in progress.
- **Measured emission** (C3, 2026-10-30): both writers of `local/convergence.json` (the `snr` run's end-of-night loop and `scripts/convergence_refresh`) record, through `convergence.filter_entry`, each filter's bright-nebula level per second measured on the golden stack the curve was built on (`stacker.golden_measure`, `color_process.nebula_level`, block scaled to the ~512 px downscale) as the entry's `emission` with the exposure and gain. `convergence.emission_ratios` compares filters at one gain only (narrowband 26 vs broadband 0 are not comparable). The advisor's weak-line rule (`nina.advisor`: below 0.1 of Ha with 20 usable frames needs nothing more) and the Spark's `pick_recipes` (drops SHO) both read it; the Spark reads the 11:40 mirror and never writes a fact back. Facts are measured on the PC where the frames are; the Spark makes pictures. Since 2026-11-01 the advisor also reads the curve (`convergence.curve_status`: per filter the tail slope, flat or not, and the golden stack's own SNR = nebula level / sky noise): a shortfall is weighted by stack SNR (the noisiest channel up to x4, `SNR_WEIGHT_CAP`; IC 410 Ha 3:S-II 4 -> Ha 1:S-II 4), and with every goal met but the curve not flat the night goes to the unflat filters by tail slope instead of the even deepening split (Melotte 15 -> O-III 4:S-II 1, Ha flat). `need` and `action` are unchanged, so auto-stop and the board read what they did. A tail slope jumps ~30 % when the frame count crosses a Fibonacci number (`stacker._fib_counts` moves the fitted points); smooth otherwise.
- **Final renders** (D1, 2026-10-30; `publish.final_mode`, `shadow`): on the Spark, `spark_morning_render.run_finals` renders each `converged` target of the mirrored queue once (its preferred recipe, `n2n_lrgb_render routine --final`), first and outside `--max-targets`, again only when its frame counts changed. `--final` stretches with `color_process.auto_stretch_v2`, judges the best composite with `color_process.render_qc` (stretch confidence, sky grey 1-20 %, black/white clip, a lit channel, the common footprint, neutral palette stars) and writes `<image_dir>/Iris/<dso>/final/<dso>_<recipe>_final.jpg` + `final.json` (product, sha256, stretch, qc, channels); the picture is pushed with the verdict and `RENDER_DONE` is journaled through the PC (`scripts/post_event.py` over ssh, `spark_morning_render.post_pc_event`). Nothing is published: that is D2-D4. The Spark reports outcomes and never writes a fact into the PC's records. **The final's stretch is bounded by the routine's (2026-11-04, the first two finals):** `auto_stretch_v2(white_floor=, black_floor=)`: the white never sits below the routine's shared white (the stars, before any palette gain: the ext_clip rule put Melotte 15's at 12 ADU against the stars' 100 and the x4 gained channels blew past it), a black never sits above the routine's sky-anchored black (the class margins put black above sky, which on the learned composite's quiet sky blacks out the whole sky), and the softening is raised until the field's median pixel sits at or below `sky_max` (0.08 of white; the published pictures are at 5-6 %; the sky's own level would not do, it maps to 0 by construction while the noise above black is stretched grey). A field with no clean sky is a note, not a fault, once the blacks are bounded. **And the softening never goes below the routine's 0.025 (`soft_floor`): shown the final at the 8 % median ceiling beside the routine at 5 %, the owner preferred the routine (2026-11-04), so the final is never a harder stretch than the routine render; on an ordinary field it IS the routine's stretch, and the solver can only make it softer.** `QC_BLACK_CLIP_MAX` is 0.15 (was 0.01): the owner's published IC 410 has 12 % of the field at pure black, the dark dust north-east of the Tadpoles; a crushed sky is caught by the sky band's floor. `final.json` records `white_rule`, `black_rule` and `sky_out`.
- **Publish inputs** (D2, same day): a final that passed QC goes through `scripts/publish_prepare.py` on the Spark: the picture is copied into `~/Desktop/astro_output` as `<dso>_<recipe>_<product>_final.jpg`, `astro_output.handle_image(draft_only=True)` makes the folder, subs, stats, site check and `article.json` (**the prose is written on the Spark since 2026-11-05, docs/ARTICLE_PROSE_PLAN.md:** `scripts/article_prose.compose`, in `cfg["prose"]["writer"]` order the local Ollama vision model (`local_model`, the user-level install under `~/.local/ollama`, started by the writer when silent), the API with `cfg["anthropic"]["api_key"]`, or `claude -p` with the owner's login; the same prompt for all three: the measured facts, a reference block (the Wikipedia introduction by name then alias, the type, the distance on record in `local/dso_distances.json`, the related notes) and the newest gallery entries as the voice; the 'On Earth' box is not the model's: `scripts/on_earth.py` picks the era from the year the light left out of `configs/on_earth.json` (43 eras to 14 billion years, written once) and the box is one sentence linking the era's section of the site's timeline (`on_earth.py site` writes the section; 2026-11-06, the owner's call after the bench's history boxes); the rest is written, reviewed by a second call from the OTHER model (`review_backend` / `review_model`, qwen3-vl against gemma4 since 2026-11-06, the owner's "adversarial" pair; the writer checks itself when the reviewer cannot answer), rewritten once; the article carries `source`, `model`, `reviewer`, `claims` (what it said that the reference does not hold) and `review_notes`, and the card prints them; `scripts/article_prose.py write <dso>` redoes a draft, `bench --models a,b` puts each model's entry under the hand-written one; else `astro_output.fallback_writeup`, facts only), and the draft is hashed (`draft_hash`: article + picture) into `draft.json` in the folder and `local/publish_queue/<dso>.json` with `auto_publish_on` (`publish.auto_approve_days`). `astro_output.pending_articles` skips a folder whose `draft.json` is not `approved`, so the `/publish` skill cannot publish a pipeline draft by accident. Nothing is published until D3/D4.
- **The gate** (D3, same day; `publish.gate`, `shadow`): `control/publish_gate` is the one place that decides. A prepared draft is one card in the chat (`publish_prepare.announce_draft` via `utils/webchat_client`: title, meta line, paragraphs, who wrote it, "reply `approve <dso>` or `reject <dso> [why]`") and one `DRAFT_READY` note journaled through the PC carrying the draft hash. On the PC `approve` / `reject` / `drafts` read the journal's drafts (`read_journal_drafts`) and write `local/publish_decisions.json` {dso: {decision, draft_hash, by, at, why}} plus a `PUBLISH_APPROVED`/`PUBLISH_REJECTED` note. `decide(record, decision, today, gate_live)` → publish / wait / rejected / stale / none: an approve names the hash it saw, a re-rendered draft is a new hash and the old decision is stale; the auto-publish timer is armed only with the gate live. A QC-failed final posts a "needs a hand" card with no timer. D4 (the Spark's poll) is what acts on `publish`.
- **The publish** (D4, same day; the Spark's `scripts/publish_poll.py`, cron `*/15 8-22`, the owner adds it): reads the PC's decisions over ssh and asks `publish_gate.decide`. With the gate live an approved draft goes to the site through `astro_output.publish_article(replace=True)`: the entry sits between `<!-- dso:<id>:start/end -->` anchors so a re-render replaces its own entry and never duplicates, while a hand-written entry (no anchors) is never touched; then the PC runs `git pull --ff-only` on its site checkout and `scripts/site_push.py --yes` (the host pulls now, subscribers are told; the web-host key is on the PC), and `PUBLISH_DONE` is journaled through `scripts/post_event.py --retire`, which sets the queue row to `completed`. In shadow it posts "would publish now" once per draft. A reject marks the record and the folder's `draft.json`.
- **Queue suggestions** (E1, same day; "suggest, owner approves"): `configs/candidates.json` is a hand-curated list of 92 showpieces (queue key, kind, J2000 position, size, palette) so it works in a SIMBAD outage; `control/suggest.rank` scores each as visibility (share of the next 30 nights with 3 h above the tree line in the dark, at least 10) x size fit (long axis 0.15-0.9 of the field's short side) x moon worth (`moon_cost.plan_worth` for the palette over a fortnight) x season, and excludes anything in the queue, with frames on disk, or on the site. `scripts/suggest_targets.py` gathers the live inputs on the Spark (`--all` shows every score; `--post` is the Monday 12:30 card, a Spark cron the owner adds). Chat `suggest [N]` answers on demand from the PC (E2), and `image <name>` falls back to the catalogue's kind (`suggest.catalogue_kind`) when SIMBAD cannot classify a name. Nothing is ever queued by it. **With SIMBAD down (2026-11-06, both Sesame servers unreachable for days, every `image` refused) `is_a_dso_object` resolves through `iris_astronomy/name_fallback`:** the J2000 position from the RA/DEC templates on the object's own Wikipedia page (catalogue title, redirects followed, never a text search, since another object's page would point the scope at the wrong thing) and the type from the first sentence's family word, then the candidates catalogue's rounded position as the last resort; `resolved_by` tells the chat reply which answered, a Sesame outage trips the same 600 s cooldown as the otype lookup, and `get_dso_type` reads the same hit when SIMBAD cannot type a name (never written to the type cache).
- **Overhead** (2026-11-18, not an autonomy item): `control/overhead` reads the public ADS-B aggregate (adsb.fi since 2026-12-28, no key; adsb.lol before, which allows 500 requests a day against the display's 2,880 and answered 429 from before dawn, read by the tally as "0 flights": a feed that does not answer is now silence, never an empty sky, and is left alone 5 minutes, `dash.AIR_FAIL_BACKOFF_S`: every aircraft within a radius with position, altitude, speed, track, callsign, registration, type) and picks the passes over the roof by projected closest approach (inside `overhead.radius_km` 5 now, or within `horizon_s` 90 of it; airborne only); `scripts/overhead_watch.py` (Spark cron every minute, the owner adds it; around the clock by the owner's choice) posts one line per aircraft per `cooldown_min` to the Observatory feed through `utils/webchat_client`, state in `local/overhead_state.json`; chat `overhead` lists what the feed hears now out to `query_nm` 15, nearest first. An airline callsign's SCHEDULED route and airline come from the adsbdb table (`route_for`, `overhead.routes`; cached a day per callsign in `local/overhead_routes.json`, a miss an hour): scheduled, not flown, so a diversion reads wrong, and a registration has no route. A feed outage is silence. **The Core2 shows the pass too, only while nothing is imaging (2026-12-27, `dash.read_air`, payload key `air`, sketch page `PG_BIG_AIR`):** the nearest pass by closest approach, asked of the feed from the PC inside the display's own request at most every `overhead.display_poll_s` (30) with 4 s timeouts, no page while frames are coming in (the feed is not asked), a new aircraft takes the screen at once, and the last one stays on its page marked `past` with the time it passed until the next (kept in the server's memory only); since 2026-12-29 the two flight pages are their own view on the display, reached by a tap of button B (observing data, the info page, flights, round again; observing data is the default and a red level returns to it), no longer in the observing rotation, and only there does a new aircraft take the screen; a tally page before it (2026-12-28, `dash.air_tally`, payload key `airs`, page `PG_BIG_AIRS`) counts the distinct aircraft that passed in the last hour with the time of the last, and says "in N min" while the server has watched less than an hour (the feed is only asked while the display polls and nothing is imaging); a route is shown only when the roof is near its great-circle leg (`overhead.believable`: the adsbdb table holds one leg of a reused flight number, and gave "Atlanta to New Orleans" over this roof); `overhead.display` False switches it off; it reaches the display with the next `core2 publish`. Matching a pass to a streak in a frame is the same geometry against DATE-OBS and is not built.
- **A Seestar's pictures** (2026-11-19, not an autonomy item): the owner's ZWO Seestar joins the house
  wifi as `seestar.local` and serves its MyWorks folder on the SMB share "EMMC Images" to a guest with no
  password; `scripts/seestar_pull.py` mirrors it into `<image_dir>/seestar` on the Spark (copy when missing
  or the size differs, never delete, `.part` then rename; thumbnails only with `--thumbs`; `--list`,
  `--since DAYS`, `--dry-run`); `cfg["seestar"]` names host, share, root and dest. Nothing is written
  to the device, and the share is independent of the one control client the Seestar allows on port 4700.
  **Its presence on the wifi is watched (2026-11-27, `scripts/seestar_watch.py`, Spark cron every
  minute, the owner adds it):** a TCP probe of the SMB port, DOWN after `down_after` (2) consecutive
  misses dated from the first miss, UP on the first answer, one line in the Observatory feed per
  change with the length of the session or the gap, the log in `local/seestar_watch.jsonl`,
  `--report [DAYS]` for the sessions and gaps.
- **The reflection ghost** (2026-11-20, not an autonomy item; docs/GHOST_REFLECTION.md): the coloured
  lines in NGC 1055's four-night LRGB are not Megaira: upper left a diffraction spike of the bright star
  (its length grows with wavelength), lower right two reflection ghosts of a star OFF the chip (delta
  Ceti, V 4.1, 35' west), each night's dash moving 1.8-2.1 x the pointing change, which the clip cannot
  remove (two sigma a pixel, in every frame of a night). `scripts/ghost_test_sequence.py` writes the
  five-position test on alpha Tri (copied to the PC's Sequences folder for 2026-11-20; the owner
  loads it, the conductor's rules apply) and `scripts/ghost_test_measure.py` reads the frames into
  the centre and magnification. The per-night mask pass in the stacker is proposed, not built.
- **Asteroids in the night's own frames** (2026-12-18, not an autonomy item): `photometry/shift_stack.py`
  stacks a night's broadband frames along every plausible motion on the Spark's GPU (the fixed sky
  subtracted per filter, each frame's noise calibrated so a score of 1 is one sigma on any night;
  vets: frames seen, two-frame share, point-like against a ring, light that stays behind, 8 px from
  the frame's edge, and for a candidate under S/N 30 a track more than half inside the glare zone
  of a saturated star, `glare_zone`), `scripts/asteroid_search.py` runs one night and names what it finds from JPL's
  `sb_ident` (field and time only are sent, geocentric; a crowded field the triangle solve refuses
  is solved from the camera's known scale and angle), and `scripts/asteroid_nightly.py`, called at
  the end of `morning_trigger`, searches every new night with 10 frames over an hour and files it
  in `local/asteroids/ledger.json`: known, unknown, or unchecked when JPL did not answer (asked again
  next run, never filed as unknown). One chat line a night; an unknown rings once at priority 0
  only at S/N 10 or when it links to a second night (`cfg["asteroids"]`). The archive run of
  2026-12-18 (65 nights, 17 targets): 18 known asteroids to V 20.6, 13 single-night unknowns at
  S/N 8.0-9.3 (noise reaches 9.3, real ones start at 8.4: one night cannot tell them apart) and
  one slow S/N 12.8 detection on NGC 2276 11-15 that the frames showed to be a saturated star's
  halo residual, which is what the glare vet is for.
- **A stellar parallax** (2026-11-20, not an autonomy item; docs/PARALLAX_PLAN.md): a queue row with
  `"parallax": true` is a monitor like a light curve (advisor, auto-stop, registry, audit, board and the
  convergence refresh all read `auto_stop.is_monitor`): `parallax add <star>` queues one from
  `configs/parallax_stars.json` (Ross 248 and Wolf 359 chosen, R 10-15 s, 15 min a night at priority 50,
  pointed at the star's position today), `photometry/parallax.py` measures each night's position against
  the Gaia DR3 references of `configs/parallax_refs/` (their own motions applied to the night; the tangent
  point is the target's 2016.0 place with no motion, so the record is the displacement Gaia would see)
  and fits offset, proper motion and parallax over the year; done, and retired by auto-stop, when the
  nights span a year, 30 of them, and the parallax is known to 5 % (`parallax.coverage`). The ESA Gaia
  archive is closed 25 Nov to 2 Dec 2026 for DR4; the committed reference files need no network.
- **Queue fields as commands** (E3, same day): `hold <dso> [off]` (status `held` / back to `waiting`, through `set_status_db`), `moon <dso> any|avoid|dark|clear`, `maxhours <dso> N|clear` (0.25-12 h), `type <dso> galaxy|nebula|clear`, parsed by `control/queue_fields.parse` (a two-word name works; the last token is the value only when it is one the command knows) and written by `instructions.set_field_db`; each is journaled as a `QUEUE_FIELD` note. With `filters`, `reopen` and these, `my_instructions.json` needs no hand edit. **A change to a target in tonight's plan replans (2026-11-21, `queue_fields.replan_verdict`, `_replan_after_change`):** `filters`, `type`, `moon`, `maxhours` and `hold` on a target in the noon record's slots, between noon and the sunset check, request a `replan`, so the plan record, the sequence, the "Filters tonight" line and the site's board move together (on 2026-11-20 the owner's `filters ic405 Ha=1 S-II=1` after noon rewrote the sequence quietly while the push and the board kept the advisor's O-III until the sunset record, and the sunset check, finding the file already right, said nothing); after the sunset check the reply says the change is tomorrow's; a target not in tonight's plan changes silently.
- **Supervision** (`end_points/supervise.decide`, applied by `start_srt`): **the launcher's own death is heard since 2026-12-10** (`scripts/start_srt.bat`, `scripts/boot_alert.py`): that morning the PC restarted for a Windows feature update, the batch file's `uv run` rebuilt `.venv` from `uv.lock`, `start_srt.py` died on `import librosa`, the batch file returned 0 and no noon plan ran; every batch file now runs `.venv\Scripts\python.exe` (N.I.N.A's `end.bat`, `start.bat` and `smessage.bat` had the same trap on the roof close), `start_srt.bat` ends with the launcher's exit code and on a non-zero one runs the stdlib-only `boot_alert.py`, which imports what the launcher imports in a child process and pushes once at priority 1 with the traceback's last line (the text in `local/start_srt_boot.log`; Ctrl+C is the owner's stop and sends nothing). `requirements.txt` had not been installable since 2026-11-05 (`anthropic` against the `typing_extensions` pin, PyAstronomy 0.22 capping numpy below 2, numba 0.61 refusing numpy 2.4) and lacked photutils, soco and gTTS, which only `pyproject.toml` named; it now holds the PC's working set with numpy, numba and llvmlite pinned together, CI resolves it for Windows wheels-only on every push, and `tests/test_boot_alert.py` keeps `uv run` out of the batch files. a dead scheduler or conductor relaunches alone with a priority-1 push; the social server's exit codes keep their meanings; each child has its own 5-in-10-min crash-loop guard. `morning_trigger` writes `local/spark_render/last_run.json` and pushes a failed render (since 2026-11-20 its cron fires at 20:00 and it sleeps to the plan's last slot end + 85 min, reading the journal every 15 min for an early end, `morning_trigger.wait_verdict`; the fixed 06:30 start idled up to 4 h a morning; a run is dated by the morning it serves; **since 2026-11-21 the PC starts it:** `iris/conductor/spark_signal`, on `NINA_FLATS_DONE` the conductor runs `morning_trigger.py --signal` on the Spark over ssh with the PC's own key, journaled as `SPARK_SIGNALLED` / `SPARK_SIGNAL_FAILED`, `cfg["spark_signal"]`; the 20:00 entry is the fallback, and `run_decision` plus a lock keep it to one run a morning; the fallback's journal read counts only events since the evening's noon, each day's file read on its own, because on 11-21 one read over both files was blind until the morning's file existed and then took the previous morning's flats-done record for tonight's, and the run fired four minutes before the first flat); `scripts/morning_watch.py` (Spark cron 10:00, the owner adds the entry) pushes when the record is missing, skipped or non-zero.

**The target board (2026-10-30, ARCHITECTURE_PLAN phase 4):** `control/targets_board.gather` joins the registry (`/v1/targets`), the queue, `convergence.json`, tonight's `NIGHT_PLAN` record (slots, filters, the auto-stop list), the journal's `DRAFT_READY` notes with the decisions, and the gallery into `local/.../live_targets.json`, which `scripts/live_skymap.py` pushes as `/live/targets.json` beside `status.json` every few minutes; the site's Live tab renders it as "The queue" (its own fetch and 90-minute stale rule). Pure `build()`; every failed source is empty, never fatal.

**Heir docs (F4, 2026-10-30):** docs/HANDBOOK.md (every alert with its priority and the response, the three holds and their release commands, the command vocabulary, the flags, where things are on each machine) and docs/SUCCESSION.md (accounts and what dies when each lapses, physical acts, degraded behaviour per hardware, restore from backup). docs/tasks/ holds the PC's task table and export command and the Spark's crontab; tests/test_docs_tasks.py checks every job names an existing script and the handbook covers every hold. Keep them current when an alert, a command or a job changes.

## Hardware Safety Rules

These rules are absolute and must be enforced in any code that moves observatory hardware:

- **Never move the scope (mount) unless the roof is confirmed open.** Moving the mount while the roof is closed risks a collision that could destroy the telescope.
- **Never move the roof unless the scope is confirmed parked.** Toggling the roof motor while the mount is tracking or slewing risks the scope intersecting the roof travel path.

**The one exception (operator decision 2026-09-17): stop! may park a scope whose roof it cannot see.** At 00:33 that night the unparked scope hid the scope tag, the roof tag and the gold star; stop! refused to park and left the mount *tracking* under an unconfirmed roof. `super_user_commands.blind_park_refusal` replaces "confirmed open now" with "confirmed open earlier and provably not moved since": mount powered, PWI4 says unparked, and it was connected and TRACKING at a plausible altitude (tracking implies the main sequence's FindHome ran; slewing alone does not, since FindHome slews; the park never connects or homes); frames returned and none read the roof tag at shut; a gating read confirmed OPEN within 16 h and nothing powered or fired the roof after it (`sentry/roof_evidence.py`); roof motor plug reads off; no roof move in progress. Tracking is stopped first either way. Only stop! uses this, and the roof still closes only on a fresh vision read after the park. Limit switches were dropped by the operator on 2026-09-25 ("I feel confident that the cameras are working"): the north camera, which sees the roof tag at both positions regardless of where the scope is, is the second roof sense, and the evidence file remains the blind-park witness for the rare read where neither camera answers.

**stop! believes the camera over an unhomed mount (2026-12-17, `super_user_commands.stop_park_decision`, `_keep_camera_park`).** That night N.I.N.A aborted at its connect step ("Failed to connect to Filter Wheel as it was not found"), before FindHome; the mount, powered and never homed, read altitude -48.7 with the scope sitting at park; stop! took PWI4's "not parked" over the tag, sent a park, and the unhomed mount drove the parked scope 844 px off its pose under an open roof (the roof then stayed open, correctly, and the owner closed up by hand). Now, with the roof read OPEN and PWI4 saying off park: the camera seeing the scope AT its park pose means no park at all (motion ended, a second look, mount power cut and confirmed off, and the roof closes on vision as at every roof open; power-off unconfirmed leaves the roof open); the camera not seeing park and an altitude outside `MOUNT_ALT_PLAUSIBLE` (-5..90.5) refuses the park and rings at priority 2 (home and park in PWI4, then `roof!! close`). The same night showed nothing closes the roof when N.I.N.A dies before its end sequence: the run's main wait now counts N.I.N.A absent on two 60 s checks with the state still IN_MAIN as a lost capture (`capture_lost_verdict`) and, with `cfg["nina"]["on_capture_lost"]` `stop` (default; `alert` only says so), runs the emergency stop. And the generator gives every ConnectEquipment item three attempts (`nina_sequence_gen.retry_connect`).

Before writing any code that calls `toggle_roof()`, `pwi4.mount_park()`, `pwi4.mount_goto()`, or any other hardware-moving function, verify the precondition is met — either via `vision_safety.visual_status()` or `pwi4_utils.get_is_parked()` — and abort with a logged warning if it is not.

Since 2026-09-25 the conductor decides both invariants (ADR 0014): every roof fire asks through `_ask_conductor` / `iris.client.request_roof_move` (binding, `conductor.roof_authority`), and every mount move or mount power-on asks through `_ask_mount` / `iris.client.request_mount` (`MOUNT_MOVE_REQUESTED` / `MOUNT_POWER_REQUESTED`; binding since 2026-10-09, `conductor.mount_authority`). An unreachable conductor refuses, with two designed exceptions that must happen even if the brain died: end.py's roof close and stop!'s park (`_ask_mount(..., emergency=True)`); a conductor that answers no is obeyed even there. `stop!` posts `ESTOP_REQUESTED` first, and only `resolve!` releases the hold. New code that moves or powers the mount must ask; the table in `iris/core/machine.py` is where the rule lives.

**The unpark after a gap park asks too (2026-12-12, `end_points/handover_roof_check.py`, `scripts/handover_roof_check.bat`, `cfg["nina"]["handover_roof_check"]`).** The park and unpark `park_across_gap` writes are N.I.N.A's own instructions, and the unpark asked nobody: the roof was last confirmed open before the sequence launched. The generator now puts an ExternalScript immediately before the unpark, ErrorBehavior 2 (AbortOnError; N.I.N.A's enum is Continue 0, SkipInstructionSet 1, Abort 2, SkipToEnd 3, and ExternalScript throws on a non-zero exit code): a fresh `visual_status()` read must say open AND the conductor must allow `MOUNT_MOVE_REQUESTED`, tried `tries` (3) times `retry_s` (180) apart, a roof read SHUT refused at once. On a refusal, or a crash of the check, it rings at priority 2 and with `on_fail` `stop` (default) runs the emergency stop, because the template's end sequence sits in the Targets area and an aborted sequence never reaches `end.bat`; `abort` only aborts and rings. N.I.N.A does not kill a script it stops waiting for. A hand-over with no gap park (the scope slews straight to the next target) still has no check.

### Key Subsystems

- **`cmd_processing/jobs.py`** — Job registry behind the web chat's cards. Long commands run in their own OS process via `jobs.spawn_process`; the child binds the job id so its `/api/post` messages route to that card. Those children hold one end of a parent-death pipe and exit the moment the server does — `update` restarts via `os._exit`, so without it a stack outlives the restart, keeps saturating the disk, and posts to a card that no longer exists. Posts carrying an unknown job id are labelled `[orphan <id>]` in the Observatory feed rather than blending in.

- **`configs/config.py`** — Merges `PublicConfig` + `PrivateConfig`. Every module calls `config.data()` to get a flat dict. Private credentials live in `configs/config_private.py` (gitignored).

- **`iris_astronomy/`** — Astronomy logic: DSO visibility windows, air mass, best imaging night, weather (Open-Meteo API, no key needed; since 2026-09-30 cloud cover comes from the NWS grid, Open-Meteo per-hour fallback, `cfg["weather"]["cloud_source"]`; an hour is too cloudy above `cfg["weather"]["max_cloud_pct"]` (40), chosen by `scripts/forecast_score.py` against the sky camera), sunrise/sunset via `astral`.

- **The night ends at astronomical dawn (2026-11-11, `control/slot_plan.dark_hour_grid`, `plan_slots(dark_end=)`).** The planning grid admits a clock hour when at least `MIN_DARK_MINUTES` (30) of it is dark, and the slot whose hour straddles dawn ends at the dawn minute (`_set_hard_end` writes minutes). Before, any hour that merely started before dawn was in: dawn at 05:00:30 put the 05:00 hour in and the last slot ended 06:00, so NGC 2276's final hour on 11-10/11 was shot with the sky rising from 460 to 4600 ADU a frame. `rank_targets_tonight` keeps the night's (dusk, dawn) in `last_dark_window` beside its return; `night_plan.plan_tonight` passes the dawn down. The first grid hour is the first whole hour after astronomical dusk. **Since 2026-11-16 the first exposure waits for astronomical dusk** (`nina_sequence_gen.wait_for_astro_dusk`, N.I.N.A's DuskProvider): the template's nautical-dusk wait still starts the setup (tracking, centre, autofocus in the last twilight), and a second WaitForTime at astronomical dusk follows the autofocus; on 11-15 the first frame came at 17:56, sun -16, against a plan that said 19:00. **A slot whose start the forecast decided is held to it (2026-12-31, `slot_plan.cloud_holds`, `nina_sequence_gen.hold_until`, `cfg["nina"]["cloud_hold"]`):** when the dark hour before a slot's planned start is one the forecast refuses, the slot carries `hold_until` (in the `NIGHT_PLAN` record and the plan signature) and its setup gets a fixed-clock WaitForTime before the wait for the target, the slew and the autofocus; the 12-31 plan put two one-hour targets at 23:00 and 00:00 behind 45-52 % cloud and the sequence, which waited only for dusk and the trees, would have begun the first at 20:20. A later slot's hold counts as its gap and is parked across; the first slot's scope waits unparked at its park pose, as it does for a late riser, and the roof still opens at the sunset check. **The gap park is judged on the simulated timeline** (`simulate_timeline`: first slot at dusk or its rise, a capped slot ends at its real start + cap, else its clock end, and any slot ends where its target drops behind the `my.hrz` trees (`horizon_set`, N.I.N.A's AboveHorizonCondition: NGC 1055 transits at 48.6 deg and handed over at 23:15 on 11-16 against a 00:00 end)), not the planned ends: 11-15's hubblev1 ended on its cap at 19:25 instead of 22:00 and the scope tracked M31 roof-open for 80 minutes waiting for ngc1055. The same timeline (`LAST_TIMELINE`, saved by the scheduler as `local/sequence_timeline.json`) gives the announced timeline's, the Core2's and the "Filters tonight" post's slot times (`dash.real_slot_times`, `scheduler_server._plan_with_real_times`).

- **`control/instructions.py`** — JSON-backed queue of DSO image requests (`my_instructions.json`). Sorted by status → priority → hours above horizon. Each instruction has: `dso`, `requestor`, `status` (waiting/in process/completed), `above_horizon`, `air_mass`, `best` (best date).

- **`hardware_control/`** — TP-Link Kasa smart plug control (`kasa_utils.py` wraps `kasa_local/`), Shelly HTTP relay control, PWI4 mount control (`pwi4_client.py` + `pwi4_utils.py`). Device discovery via Kasa UDP.

- **`sentry/`** — Safety systems. `vision_safety.visual_status()` is the single vision entry point for every mount/roof decision; since 2026-09-07 it answers from the inside Kasa camera via `kasa_state.py`: AprilTag id 0 on the scope against the recorded park pose (`local/scope_marker_parked.json`) and id 1 on the roof panel against the shut reference (`local/roof_marker_shut.json`), with the scope tag as witness that the camera can see. Each gating read drives the camera to the reference pan/tilt pose (cloud round trip; unreachable = unknown = refuse), switches the inside light on, waits for the camera to leave greyscale IR, and takes 3 frames: UNSAFE in any frame is not parked; SHUT needs one decoded roof tag at its position; OPEN (since 2026-09-11) needs every frame open-like (roof tag gone, scope tag seen, aperture not objecting) AND the gold star on the wall seen in at least one frame at its recorded position (`local/roof_star_open.json` + template, recorded by `scripts/roof_star_check.py --set-open`; the star is hidden by the roof structure when shut). A tag that fails to decode looks like a roof that is not there, and a false open is the collision case, so absence alone never means open. The scope-top webcam and its USB mic were retired that day; the template ladder in `vision_safety.py` is kept only to replay archived exposure sets. The camera has ONE stream: roof-move audio (`kasa_audio.py`, library `sentry/roof_audio_kasa/good/{open,close}/`, 8 kHz, never mixed with the old 44.1 kHz `roof_audio/`) holds it for ~50 s per move and the vision grab waits for it. Label leftovers with the webchat `audio <open|close> <good|bad>` command.

- **Roof state is decided by the north camera (since 2026-09-24).** `sentry/north_roof.py` reads AprilTag id 2 on the moving south truss from "Iris North" (192.168.87.78, DHCP-reserved; home pose (102, −9), driven there before every read) and compares its corners with two recorded positions in `local/north_roof_marker.json`: SHUT (72 px, low in frame) and OPEN (351 px, high), 650 px apart. Both states are positive decodes; absence is only ever *unknown*; a part-way roof lands between the references and is *unknown*. It needs no inside light (decodes in pure IR) and is read FIRST in `visual_status()`, before the light is touched, because Iris North takes ~9 s to swap IR/colour and a frame inside the swap decodes nothing. `north_roof.decide()` combines it with Iris cam: north decides, Iris cam (tag 1 at shut; the gold star for open) may veto — disagreement is unknown — and is the fallback when the north camera cannot answer. `cfg["camera safety"]["north_decides"]` False reverts to Iris cam deciding. The picture the operator sees (`status`, every Pushover push of `scope_view`) is the north frame that decided, tag and verdict drawn on; Iris cam's own picture is `cam_view`. Every north frame is archived under `local/north_archive/<date>/`. The gold-star description in the `sentry/` bullet above is now the fallback path, not the decider.

- **`nina_gen/nina_sequence_gen.py`** — Generates N.I.N.A imaging sequences by recursively patching a JSON template with target name and RA/Dec coordinates. Since 2026-09-12 it also writes a `MoveFocuserByTemperature` (absolute: slope × T + intercept) before every SmartExposure block, per filter, from `fits_processing/focus_model.py` — a fit of N.I.N.A's own autofocus reports refit at every generation (`local/focus_model.json`). The seed centres the autofocus sweep and is what N.I.N.A restores when a run fails; `cfg["nina"]["focus_seed"] = False` turns it off. **After every generation the file is compared with the ANNOUNCED plan** (`nina_sequence_gen.announced_vs_written`, called by the scheduler's `_refuse_unless_announced`, 2026-11-04): the conductor's slots against the file's targets, order, exposures and hard ends. `_write_verified` compares the file with the plan the generator was GIVEN, and on 2026-11-03 the generator was given the ranking's best (hubblev1) for a plan whose one slot was ngc2276, wrote a self-consistent file, and every check passed. A mismatch moves the file aside (`.refused.json`), says so in the chat, pushes once per distinct problem per day and raises like a lint refusal. **A refusal at noon is not retried every minute (2026-11-05):** `driven_cycle` catches it, carries the day on with no file on disk, generates again at the sunset check from whatever plan it has then, and a second refusal is a night off (one push, the site told). Before, the raise fell into `_driven_main`'s catch-all, which re-entered the day a minute later, announcement and all (86 posts on 2026-11-04).

- **`stacking/`** — `stacker.py` stacks LIGHT frames: bias/dark/flat calibration
  (masters cached as `.npy` in scratch, keyed on the calibration frames' mtimes),
  a shared quality gate, astroalign registration, and a tiled sigma-clip combine
  that streams frames to disk so full resolution does not need the whole cube in
  RAM. `color_process.py` backs the `process <dso> <recipe>` command (LRGB / HALRGB /
  HOO / SHO; HALRGB adds the Hα *excess* — Hα minus its measured continuum
  share of R — into R and L, never the raw Hα): it stacks each filter against **one shared reference** so the channels
  land on the same pixels, then stretches them on a **shared** brightness scale so
  the ratio between channels survives into the image. Both of those are easy to
  get wrong in ways that still produce a plausible-looking picture.
  `deblur=N` deconvolves before the stretch and is ON by default (`deblur=40`;
  `deblur=0` turns it off). Since the afternoon of 2026-10-21 the default
  method is `learned` (`stacking/deblur.deblur_channels` -> `nn/deblur_model`):
  the luminance goes through the flux-moving network trained on re-blurred
  stacks of this telescope, by the field's own kernel, and the colour planes
  stay as stacked (per-plane deconvolution made coloured noise specks and a
  cyan star core); measured on the holdouts it gives stars 7.5 -> ~4 px with
  no rings and the galaxy improved at every scale
  (`docs/LEARNED_DEBLUR_PLAN.md`); chosen by the owner by eye on ngc6946 and
  ngc1961. Since 2026-10-23 the checkpoint is the kernel-core model
  `scatter_both_taper24_s0`: the first model removed the measured kernel's
  whole far wing from every bright star and left the halo beyond its 145 px
  stamp, so each bright star sat in a dark ring inside its own halo (worst
  on narrowband); the model is now trained to remove only the kernel inside
  2-4 FWHM (`nn/deblur_data.taper_kernel`, `KERNEL_TAPER`, stamped on the
  checkpoint, applied at inference), which took the 32-60 px wing removal
  from 63 % to 7 % and the moat with it, star flux within 12 px from 1.15x to
  1.09x, and keeps 85 % of the galaxy's 6-12 px sharpening (a 1.5-3 taper,
  the default for one night, kept 65 %); promoted by the owner by eye on
  ngc1961, trunk and ic1396. A set with no
  luminance (HOO/SHO) gets a synthetic one (`stacking/deblur.synthetic_luminance`:
  the palette's luminance weights on the mapped planes), sharpens that, and
  the composite is lit by the ratio of the sharpened L to its unsharpened
  self (`NO_L_RULE="synthetic"`, `--no-l starless` is the old rule, written
  as `deblurred`); the planes themselves are never put through the network:
  the nebula sweep of 2026-10-21 (ic1396, squid, ngc7380, trunk) did that and
  it sharpened each plane's own noise into specks, broke bright rims into
  beads and gave saturated stars mottled halos. Without torch or the
  checkpoint it falls back to starless with a warning. `method=starless` (the default 2026-10-19 to 10-21) is
  `stacking/starless.py`: every channel's stars are taken off
  (`deblur.star_layer`), the luminance is Richardson-Lucy'd with the field's
  own kernel on what is left, and the lifted-off star layer is put back as
  imaged (`stars=imaged`, default since the evening of 2026-10-19; `stars=points`
  renders them back as 5 px points at each channel's own flux, colour from
  matched apertures against L). Nothing RL sees is a point source, so the
  stars cannot ring, halo or moat; peaks broader than the kernel at 4-6 px
  (nuclei, HII knots) are left to RL, except that a BRIGHT one (2000 ADU
  above the floor) goes back as imaged after RL, because a close double
  reads as a knot and RL rings it (NGC 1961's 4 px pair). `method=rl` is the earlier
  whole-luminance RL in `stacking/deblur.py`: RL rings around every star
  unless the sky is out, the floor follows the galaxy without clipping, and a
  dark clamp holds — the module doc has the measurements — and on a denoised
  stack every bright star still paid with some artefact, which is why the
  stars are no longer deconvolved at all. 40 iterations is the working count
  (stars converge by 15, galaxies need 40; split-half test says the added
  detail is real). On a denoised stack the order is stack → denoise → deblur:
  the denoiser erodes faint stars' wings and spikes, so the denoised stack has
  no single PSF; the spikes are fitted off star by star and RL runs with the
  azimuthal kernel. Deblurring the raw stack and denoising after was measured
  worse (2026-10-17). The morning render (`scripts/n2n_lrgb_render.py routine`)
  writes three composites per recipe — raw, denoised, and since the afternoon
  of 2026-10-21 `learned` (the denoised set with its luminance through the
  learned deconvolver, `--learned-planes L`; checkpoint
  `local/deconv/models/learned_default.pt`); the starless `deblurred` one is
  an optional extra (`--deblur N`) — on one stretch pinned
  to the raw set; a field a deconvolution refuses still gets the others.
  The morning run renders targets longest-waiting first (F5, 2026-10-30:
  never rendered, then the oldest last render by the meta file's mtime,
  depth breaking ties) and starts no new target after `--budget-minutes`
  (150) of wall time, with `--max-targets` (3) the hard cap behind it;
  the `.bsh` no longer passes `--max-targets 2`. Deepest-first starved a
  target imaged in a shallow week behind the same deep two.
  Only ONE of them is pushed (since 2026-10-28, owner's choice): the learned
  composite, or the next class down when a field refused the deconvolution
  (`PUSH_TAGS`); `--push-all` sends the triple again. A narrowband target
  gets SHO with `--gain hubble` when S-II has 12 frames and HOO beside it
  (both since 2026-10-29, owner's choice; the day before it was one
  palette), HOO alone otherwise; HSO is gone
  (`spark_morning_render.RECIPE_RULES`, `PALETTE_GAIN`). Known weak case: a bright star on a smooth galaxy's envelope
  (coloured rings where the per-channel masks meet the fill, NGC 7317).

  **An auto crop rides every composite, in SHADOW (since 2026-11-02,
  `stacking/auto_crop`, `publish.auto_crop`).** Beside each full composite the
  render writes `<dso>_<recipe>_<tag>_crop.jpg`, records the box in the meta
  as `auto_crop[tag]` (array coordinates, the picture's own) and pushes the
  crop after the full view; nothing downstream reads it. The subject is
  found by type on the composite's luminance at ~800 px with the stars
  median-filtered out: a nebula or galaxy is the diffuse light above an
  isophote relative to its own bright level (the core at the brightest
  ladder level, then fainter levels while the region grows like a halo,
  under 2x the core: faint-first flooded M76's 2 % core to 16 % of
  background), a star cluster is star DENSITY per block unioned with any
  nebula (Melotte 15 is both), a galaxy cluster is its members' robust
  centre and spread, else the full frame (Abell 2218 at this depth: the
  diffuse map is star halos). The box is the subject grown by a
  type-specific margin (galaxies the most, 0.5 a side), floored at 35-50 %
  of the field for a small object's context, widened to the nearest of
  3:2, 16:10, 4:3 and 1:1 (1:1 pays a penalty: the gallery is landscape),
  clamped inside the footprint keeping the aspect, nudged off bright stars
  at an edge, scored by coverage minus empty share minus shape gap. A
  subject over 70 % of the field, or a box over 85 % of it, is no crop.
  The type comes offline: the queue mirror's `obj_type` (a monitor's
  "star" crops as a cluster), configs/candidates.json's kind, the type
  cache. On the 2026-11-02 hand crops it scores 0.7 overlap on IC 410 and
  0.65 on Melotte 15; weak cases are two equal subjects far apart, a
  bright star's glow on a galaxy field (NGC 2276), and taste.
  **The crop is always cut on the routine stretch** (owner, 2026-11-04):
  a `--final` render draws its full picture on `auto_stretch_v2` for QC,
  but its crop on the routine's shared white and sky-anchored blacks
  (`n2n_lrgb_render.compose_rgb` draws one set on whatever stretch it is
  given; the meta's `auto_crop[tag].stretch` says `routine`), because the
  first final of Melotte 15 set its white at 12 ADU from the extended
  signal before the x4.3 palette gain, against the routine's 114, and the
  crop pushed beside it was a saturated, grey-skied picture. A final that fails QC pushes no crop (`push_final_crop`): the "QC FAIL" push is the only picture it sends.

  **A learned star/nebula split is being built (2026-11-05, docs/STARSPLIT_PLAN.md;
  `nn/starsplit`, `nn/starsplit_data`, `scripts/starsplit_train.py`): a UNet
  trained on real backgrounds with the field's own PSF injected as known
  stars; it returns the starless plane, the star layer being the difference.
  v1 is the model (`local/starsplit/models/starsplit_default.pt`); four
  recipes were judged on the held-out Trunk and the plan's log has each one's
  numbers; the network's one defect, a compact nub and the far arms at the
  two or three brightest stars per field, is filled from the surroundings
  (`starsplit.fill_bright_residuals`). **The morning render writes
  `<dso>_<recipe>_starless.jpg` beside every palette composite, in SHADOW
  (`publish.starless`, since 2026-11-05):** each narrowband plane split, the
  bright stars and arms filled, the starless planes denoised, composed on the
  routine's own white, blacks and palette gain measured on the planes with
  stars, no star discs pinned; pushed after the crop; recorded in the meta as
  `starless`; palette recipes only, never in final mode. A chat `stars=none`
  cannot run on the PC (no GPU, no model), so the Spark's morning file is the
  product. **Built 2026-11-21 and the DEFAULT the same evening (`--palette-stars`,
  config `publish.palette_stars` = `learned`; `discs` is the old rule):**
  `color_process.palette_gain_split` sends the palette gain to the learned
  split's STARLESS planes and puts the star layer (subbed minus starless,
  averaged over the distinct planes) back neutral, no disc sized and no
  fill painted; `synthetic_gain(star_weight=)` weights the learned
  lighting ratio off the stars (`star_weight`, the layer on the
  composite's own stretch, `STAR_WEIGHT_FULL` 0.15), because the
  deconvolved synthetic L pulled every medium star's wing into its core
  and the ratio dipped below 1 in a ring round each (IC 405's first
  gain-26 SHO: dark halos); and `starsplit.fill_bright_residuals` grew a
  HALO stage for saturated stars (`FILL_HALO_PEAK_ADU` 20000: the ring
  median followed out to `FILL_HALO_R_MAX` 500 px until within 0.1 rms of
  the level beyond), because AE Aur's halo, 1-3 rms a pixel to 300 px,
  stayed in the starless plane under the 30 px compact fill and took the
  x6 gain as a magenta cloud. On that SHO the disc rule had left AE Aur
  and its neighbour magenta with magenta spikes (discs 60 px, halos 300)
  and a stepped magenta block where a disc's fill met a saturated
  neighbour; the split render shows them white with neutral halos and the
  medium stars without rings. The render's `split_planes` reuses the
  starless product's split and denoise.**

  **The morning render cuts every channel to the common footprint (since
  2026-10-28).** The stacker crops a lone stack to where 80 % of its frames
  landed, but not one built onto a shared reference (the box differs per
  filter); outside the footprint the stack is a flat fill at the GLOBAL sky
  level, which at a vignetted edge sits above the real sky beside it, and a
  palette gain made that strip a red bar along the top of every IC 410
  render. `stacker.stack` now reports `coverage_box` either way, the render
  records it per filter in the meta, and `crop_common` cuts every channel to
  the intersection before anything is composed. A stack cached before this
  has no box and is not cut on its account; `--force` rebuilds it. The
  stack's record (box, accepted count, frame lists) is written beside the
  npy as `<dso>_<filter>_raw.json` and read from there on a cache hit
  (`stack_record`, since 2026-10-29), falling back to the newest entry
  naming the file in any recipe's meta: it belongs to the stack, not the
  recipe, and the HOO after the morning's SHO rebuild, reading only its own
  day-old meta, rendered uncropped.

  **The quality pass runs in a process pool and the despike is OpenCV's
  (2026-11-05).** Profiled on the Spark (IC 410 O-III, 53 frames, 827 s):
  the per-frame FWHM + star count was 62 % of the stack at 9.6 s a frame
  on one core, registration 23 %, the sigma-clip combine 10 %. The torch
  3x3 median (`gpu_accel.median3`) that `_despike` tried first took 2.3 s a
  frame on the GB10 against cv2's 0.02 s for the same answer, so the Spark
  was slower than the PC there; `_despike` now goes straight to cv2 (a
  float64 frame through an exact float32 copy). The FWHM pass is per-frame
  independent and pure-Python under the GIL (threads: 7.9 -> 6.9 s), so
  `stacker._measure_many` runs it in `_FWHM_POOL_WORKERS` processes (cores
  // 3, at most 6: 1.5 s a frame at 6) with the serial answers. The
  convergence path's own 4-thread pass is unchanged. **Phase 2, the same
  day:** the streaming registration runs in a spawn-context pool of the
  same size (`_register_many` / `_register_spill_worker`; spawn, because
  the workers warp on the GPU and CUDA cannot start in a forked child of a
  process that has used it; a pool is never started from inside a worker,
  so a caller script without a `__main__` guard degrades to serial instead
  of breeding processes), and the tiled sigma-clip combine runs on 6
  threads (`_combine_tiles`: astropy's C clip releases the GIL; 0.32 ->
  0.064 s a tile, bit-identical). A GPU combine was built and dropped:
  astropy's clip along an axis works in double, a float32 clip breaks an
  exact tie at the bound the other way at ~1 pixel in 4 M (by up to 0.9
  ADU: the bounds iterate on the shrinking set but the mask is the ORIGINAL
  data against the converged bounds, and a tie there is common), and in
  float64 the GB10 was slower than the threads. Both process pools are
  sized by `_machine_pool_workers` (cores // 3, max 6, and 1 under 48 GB
  RAM: the PC stays serial, exactly the code it ran before). Measured on
  the 53-frame filter: 827 s -> 255 s (phase 1) -> 155 s (phase 2),
  bit-identical to the cached stack throughout.

  Frames are **levelled to a common sky before combining** and the level is
  restored afterwards. This is not cosmetic: sky varies 3x across nights (moon,
  transparency), and combining at native levels turns that spread into per-pixel
  noise, because sigma-clip rejects a different subset at every pixel and those
  frames sit at different levels. Measured on ngc5907 G: 8x the photon limit at
  39 frames, worse than a single frame, and it got worse with more frames — so
  it hides in any small test. **The convergence curve levels too (since
  2026-10-31, `level_to_common_sky`, `_prepare_for_convergence(level_sky=)`):**
  it did not, so a multi-night target's subsets sat at whichever nights' skies
  they drew and IC 410 Ha (calibrated skies 6 / 30 / 16 ADU, the moon) measured
  a flat 100 % residual, "never converging", which steered the need-weighted
  filter fallback to 25 Ha frames and no S-II; levelled, the same frames give
  0.8 %. Every entry in `local/convergence.json` written before that date is
  on the old measurement; `scripts/convergence_refresh.py --all` (hours) or
  `--dsos a,b` re-measures.

  **A palette can be toned on purpose: `gain=` (since 2026-10-28).** The
  shared scale makes a true-ratio SHO of an HII region green, because Ha is
  3-5x S-II and O-III (IC 410: S-II 0.2-0.3 of Ha, O-III 0.3-0.5). `gain=hubble`
  on `process` (`--gain hubble` on the morning render) scales every palette
  filter so its nebula level matches the strongest's, which is the classic
  each-channel-on-its-own-range Hubble palette; `gain=Ha:0.4/O-III:1.5` is
  explicit. The level is the 90th percentile of 32 px block medians
  (`nebula_level`): a pixel percentile is the stars, which are the same in
  every narrowband filter (first try on IC 410 measured 1.00/1.02/1.04 and
  changed nothing), and the top half percent of blocks is the brightest
  knot, not the nebula (IC 410: S-II x2.4 and green tadpoles at p99.5,
  x3.6 and gold at p90). Factors are capped at 6. Applied in `_prepare` on
  the subtracted planes; the shared white is taken BEFORE the gain, because
  the white is the stars and a scaled-up filter would carry it up and darken
  the picture (white 124 -> 266 ADU on IC 410), and the sky-anchored black
  offset is sized by the PRE-gain sigmas (`sky_anchored_blacks(gains=)`),
  because a filter scaled up carries its noise up and the offset sized to
  that put the sky at 30 % grey (offset 1.3 -> 4.8 ADU). Measured on the raw set and
  pinned on the denoised and learned composites (`info["palette_gain"]`,
  `shared_from_raw`), printed in the options line. HOO/SHO/HSO only: on
  LRGB/HALRGB it refuses. The stars do not take the gain and come out
  NEUTRAL (`PALETTE_STAR_MODE`): scaling R and B made every star magenta,
  and putting each plane's own star light back kept them magenta, because
  a star is fainter through the Ha filter (its own absorption line) than
  through S-II and O-III and Ha is SHO's green. So the stars are found once
  on the raw set (`star_mask` on the planes' sum, 3 sigma, a peak/flux
  compactness cut so a knot is never a star, discs sized by the star's peak
  so a star on nebula does not inherit the knot's isophote) and the discs
  pinned on the denoised and learned sets (a bright star found again on the
  quiet denoised plane outgrew the size limit, fell out of the mask, and
  the gain painted its halo magenta); inside a disc the fill under the
  star (`smooth_fill`, block medians with the mask excluded, interpolated
  from the neighbours) takes the gain and the star's light above it,
  averaged over the planes, goes back the same in every channel. The
  FAINT stars are found on the denoised planes (`join_quiet_stars`,
  `_prepare(palette_quiet=)`, the morning render passes its denoised set):
  at 3 sigma of the raw sum Melotte 15 gave 2614 stars and every fainter
  one took the x4 S-II gain and came out as a red speck over the whole
  field ("many red stars", 2026-10-28); the denoised sum, a tenth of the
  noise, gives 7360. Joined to the raw list, not swapped for it (8-14 of
  the raw's 60 brightest fall out of the quiet pass), and the quiet discs
  are sized from the RAW floor (`star_mask(peak_floor=)`), or every star
  reads a decade brighter and the discs cover 40 % of the field (10 %
  joined). A BRIGHT star's disc grows a halo term past 2.5 dex
  (`radius_from_dex`, 146 px at 4.2 dex, cap 160, skirt capped at 24 px):
  the brightest star's halo reached 108 px at 1 ADU and its 56 px disc
  left a magenta ring. Its diffraction spikes get four arms
  (`spike_axis`, `spike_arms`, `paint_arms`): the axis is measured on the
  field, an azimuthal profile 0.5-1.5 r around the biggest stars folded
  modulo 90 (67 deg on Melotte 15; the spider's angle on the sensor, so
  never a constant), the length grows with the star (40 + 100 (d-2.5)^2
  px, cap 400), and a field whose folded profile has no peak gets none.
  Outside the mask a spike took the gain and was red ("difraction spike
  are red", 2026-10-28). The arms are pinned on the series with the discs
  (`info["palette_arms"]`). **The gain scales the smooth part of the plane
  only (since 2026-11-01, `PALETTE_GAIN_SMOOTH_PX` 3 px, `fine_residual`):**
  scaling the whole S-II plane x3.9 scaled its noise to 4.5 ADU against
  Ha's 1.0 on a white of 112, and at full resolution every 2-3 sigma
  excursion was a red dot, 8900 of them on IC 410 with no star under
  6890 ("why are some stars red"); the residual below 3 px (noise, and the
  stars the mask missed) keeps its native amplitude, a resolved knot keeps
  its gain. The quiet star pass runs twice, on the denoised sum and on it
  flattened by a 32 px local background (`flatten_local`,
  `PALETTE_QUIET_BKG_PX`), and joins both: at 3 sigma of the denoised noise
  the nebula is one object that swallows the faint stars on it (a 6 sigma
  star 20 px from a disc had none), while the flattened pass merges close
  pairs the plain one kept apart. And the learned composite's luminance
  boost (`synthetic_gain`) is 1 below `LEARNED_BOOST_FLOOR` (0.1 of the
  stretched reference, ramping in by 0.2): near black the ratio is noise
  over noise and it lifted the specks the denoiser kept by up to x3,
  while above 0.4 (the stars) it is unchanged.

  **A palette can be finished: `tone=hubble` (2026-11-18, `--tone` on the
  morning render, `color_process.TONE`; off by default, nothing adopted
  yet).** The owner put another imager's IC 405 beside the morning SHO:
  ours green on a purple sky at full saturation, theirs gold on a quiet
  grey. The data were not that different, the finish was. The tone is
  that finish on the composed, stretched image (`apply_tone`, after the
  luminance step, before any star recolouring): SCNR 1.0 (an Ha-only
  region goes brown-gold, Ha+O-III teal), the yellow-greens pulled toward
  gold (`hue_pull`, hues 40-160 deg moved 0.7 of the way to 40), a
  pedestal PER CHANNEL that puts each channel's p20 at 0.12 (the channels'
  local skies sit 0.05-0.1 ADU apart after the subtraction, 10-15 % of the
  black offset, and the routine's one shared offset left IC 405's sky
  magenta even with no gain), a gamma that brings the median luminance to
  0.2 (the published pictures' nebula-to-sky ratio is the routine's, they
  sit higher on the scale), and the chroma boost at 1.3 instead of 2.5
  (`--saturation` given wins). With it the palette gain gets a NOISE KNEE
  (`apply_palette_gain(knee=)`, `PALETTE_GAIN_KNEE_SIGMA` 0 = today's
  gain; the tone asks 4): the smooth part's gain is weighted by
  m^2/(m^2+t^2) on the local level m at 16 px (`knee_level`, the star
  discs left out), t = 4 x the sky-side scatter of m, measured on the raw
  set and pinned on the series in ADU (`info["palette_knee"]`), because a
  gained sky's mottling is residual sky structure at 16-64 px (0.05-0.07
  ADU rms in every IC 405 channel, invisible at x1, half the black offset
  at x6: blue and red blotches over the whole field) and a knee at 3 px
  cleared it only at a strength that also took the S-II body from x2.8 to
  x1.4. On IC 405 the knee leaves the S-II body nearly ungained too: its
  level is 2.3 sigma above its own sky structure at 16 px, which is what
  it is. What the tone does not fix: the magenta medium-bright stars
  (halo past the disc, the existing disc-size weakness). Palettes only;
  `tone=` on LRGB/HALRGB refuses like `gain=`.

  **HSS (2026-11-18, owner: "hss forget o" on IC 405)** is HOO with S-II in
  O-III's place (Ha -> R, S-II -> G and B): a two-filter palette for a field
  whose O-III is thin. It is in `RECIPES` and every palette rule reads it
  like HOO; the morning render does not pick it (`RECIPE_RULES` unchanged).

  **A colour recipe's R, G and B are brought to one star width before the
  balance and the stretch (2026-11-19, `color_process.match_colour_widths`,
  `_prepare(chroma_match=)`, measured on the raw set and pinned on the series
  as `chroma_sigmas`).** Each filter is focused and shot in its own hour and
  seeing: IC 405's B frames ran 5.0 px half-width against 4.0 in R and G, so
  relative to green the blue light in a star's core was half what it was in
  the wings, and every star had a yellow core in a cyan halo, which read as a
  registration error (the registration was within 0.1 px). The sharper planes
  are Gaussian-blurred to the broadest (`star_half_widths` on the field's own
  stars, the same stars at the same pixels in every plane); L is never touched
  and carries the detail. LRGB/HALRGB only; `--no-chroma-match` for an A/B.
  **And every broadband recipe is white-balanced on its stars (same day):** the
  rule was a galaxy's only, IC 405 carried no object type, and its LRGB went
  out with the sensor's raw ratios on every star, green-cyan at the 2.5
  saturation. `spark_morning_render.WB_STARS_RECIPES` decides; `is_galaxy` is gone.

  **The sky-anchored black is one offset for every channel (since 2026-10-25).**
  The morning render and the movie put black at each channel's sky median
  minus `--black-sigma` (0.5) times the LARGEST channel's noise sigma
  (`color_process.sky_anchored_blacks`), so the sky lands at one grey level in
  every channel. With each channel offset by its own sigma the shallowest
  channel's sky sat highest: m1 SHO on 5 S-II subs against 10 Ha and 10 O-III
  put the S-II sky 1.33 ADU above black against 1.03 and 0.95, and the 2.5x
  saturation turned that into a brown sky (RGB 54/32/25). A balanced set is
  unchanged.

  **The background removal has a fourth stage, the residual mesh (since
  2026-11-16, `color_process.fine_residual_background`, `FINE_MESH_PX` 256).**
  The sky surface, the coarse mesh and the edge roll-off leave the sky's
  100-500 px structure in place (flat-field residuals, sky glow): on NGC 2276
  +/-1.2 ADU against a black 1.5 ADU under the sky, so patches of the field
  clipped black and the rest sat on the foot of the stretch as blotches
  (owner, the full-resolution crop). The stage fits a Background2D on 256 px
  boxes, no box-to-box filter, with the cored things masked: cores are found
  on the plane with the stars median-filtered out (`FINE_MESH_STAR_PX` 72)
  and smoothed to 32 px, and each grows a skirt by its tier
  (`FINE_MESH_TIERS`: 2 sigma -> 64 px, 5 -> 300, 20 -> 600), because a
  galaxy's halo has a core and a sky patch does not; masked boxes are
  interpolated from their neighbours. It stands aside, and the log says so,
  when the mask covers more than half the field or the field's median sits
  1.5 pixel sigmas above its own floor (a nebula filling the frame is the
  signal). Measured on NGC 2276 L: the 340 px residual -1.24..+2.18 ->
  -0.32..+0.72 ADU, NGC 2300's annuli within 5 %, NGC 2276's disc unchanged.
  `_prepare` records it per channel in `info["fine_mesh"]`; the morning log
  prints it and the meta carries it.

  **A field the object fills gets a floor plane, not the sky surface
  (2026-12-20, `color_process.SKY_SURFACE_MAX_DIVE`, `sky_floor_plane`).** On
  IC 405 the clipped quadratic of `sky_plane` fitted the NEBULA: 12.5 ADU above
  the sky floor at the centre and 4.4 ADU below it in the one corner of real
  sky, so the subtraction took two thirds of the Ha and left that corner 4.7
  ADU bright, a yellow glow in every SHO and a red one in HOO (not in the
  stack, and not the missing gain-26 darks, which arrived the same night and
  changed nothing visible). When the fitted surface dips more than 1.0 pixel
  sigma under the darkest cell median, `_remove_gradient` removes only a
  tilted plane through the darkest cells and skips the mesh, the edge
  roll-off and the residual mesh (`info["sky_surface"]`, logged as a skipped
  residual mesh). On the 81 cached stacks it triggers for IC 405 Ha, S-II and
  R, M33's four broadband channels and Melotte 15 Ha; nothing else. Such a
  channel's sky is 0 by construction, so `sky_anchored_blacks(sky_surface=)`
  anchors its black there and not at its median, which is the nebula (the
  first try put Ha's black 5 ADU into the object and the sky came out blue).
  The star split keeps the old rule (`object_floor=False`): its network was
  trained on planes prepared that way and puts the background back. **The
  truer picture is flatter, and `--texture K` (off by default,
  `color_process.local_contrast`) is the finish for it:** the luminance's
  smooth part (a Gaussian 5 % of the short side, stars medianed out) dimmed
  by K with R, G and B scaled together, so the hue stays; the owner's choice
  on IC 405 SHO is `--texture 0.8 --soft 0.012`, tried on no other target yet.

  **The coverage box is inside the well-covered area (2026-12-20,
  `stacker.coverage_box`).** It was the bounding box of the pixels 80 % of
  the frames reached; IC 405's December frames sit 3 degrees round from its
  November ones (the camera was reseated in between), so above their slanted
  edge the O-III stack was 30 frames of 73 at another sky level, a wedge 2.2
  ADU bright and 200 rows deep, blue under the x6 palette gain. The box now
  loses its least-covered edge line until every edge is 98 % covered. A stack
  cached before this keeps its old box until `--force`.

  **Calibration matches the lights' camera gain (since 2026-10-24).** The
  QHY600M writes GAIN and OFFSET into every frame; the lights' majority
  (GAIN, OFFSET) is the stack's gain (`stacker.select_gain`), lights at any
  other gain are rejected with the quality-gate rejects, and bias, darks and
  flats at another gain are dropped (`stacker.match_calibration`), loudly,
  with the stack running without a term it cannot match rather than with
  the wrong one. A frame with no GAIN header (the 2024 archive) matches
  anything. **The house rule beats the majority (2026-11-21, the owner's
  call; `stacker.house_gain`, `select_gain(house=)`):** a filter the gain
  table names is stacked from the frames at that gain alone once any light
  is at it, however many were shot at the old one, and the convergence curve
  and the advisor's tally (`filter_advisor.tally(house_gain=)`, the rows'
  `gain` read from the header) count the same frames, so the goals, the
  curve and the stack agree; on IC 405's first gain-26 night the majority
  rule had stacked the 47 gain-0 Ha frames and set every new one aside, and
  the owner's answer was that a target with nights ahead of it takes care of
  itself. This exists because narrowband is at gain 26 (the sensor's
  high-conversion-gain mode; **since 2026-11-20**, `{"Ha"/"O-III"/"S-II":
  [26, 30]}`) while broadband stays at 0:
  `cfg["nina"]["gain"]` is `{filter: [gain, offset]}` and the sequence
  generator writes it into every exposure block it names for that filter
  (`nina_sequence_gen.apply_filter_gain`, -1/-1 for every other block,
  verified on write). The flats run from their own sequence on the
  observatory PC (`scripts/nina_flats.bat` -> `flat_sequence.json`): the
  broadband filters as Trained Flat Exposures (exposure from the profile's
  trained table, keyed by filter, binning, gain and offset), the narrowband
  filters since 2026-11-20 as Auto Exposure Flats at 26/30 (histogram 50 %,
  2-120 s; a trained flat has no table entry at a new gain and fails
  validation), written by `scripts/sequence_gain.py flats` from the gain
  table; `sequence_gain.py darks` makes `darks_and_bias_gain26.json` (50
  bias + 20 x 300 s) for the one hand run that gives gain 26 its bias and
  dark. **After every flats run, however it ended, the routine switches the
  panel's light off through its ASCOM driver
  (`hardware_control.flat_panel.ensure_off`, 2026-11-26):** N.I.N.A's light-off
  lives inside each filter's block and is skipped when the block fails, and on
  2026-11-25 a run with no filter wheel (every narrowband Auto Exposure Flat
  saturated) left the panel at full brightness for a day and a half; the
  morning check reads the panel by its driver AND on Iris cam's frame
  (`flat_panel.seen_lit`, `kasa_state.last_frame`; the camera's word wins,
  since the driver said off while the panel was lit; lit is a failure line)
  and `panel [off]` is
  the hand switch. The driver caches its state, so the off step is on-at-1
  then off, never a bare off. The purge keeps its newest sets per (filter, gain), so a filter's
  gain-0 flats survive its move to 26 for the gain-0 lights already on disk.

  **Each night's lights are divided by the flat session nearest in date
  (2026-12-18, `stacker.nearest_flat_sets`, `calibration.flat_match` =
  `nearest`; `newest` is the one master from the newest `flat_sets`).** A dust
  donut on the G filter sits in a different place in every flat session (12-17
  over 12-11: +-1.7 %), and NGC 2403's first G stack, divided by one master of
  the newest three sets, carried a ring 1100 px across; with the night's own
  20 flats it is gone. `stack()` builds one master per session it needs (the
  pool is every session of the filter under `flat_root` at the stack's gain,
  not only the newest sets it was handed), a tie goes to the later session, a
  session under 5 frames is no candidate, and `info["flat_sets"]` records
  night -> session. **Nothing averages sessions any more (same day, the
  owner's call):** `calibration_from_config(filter, like=lights)` attaches the
  pool to the `CalibrationSet` (`flat_pool`) and `_load_calibrated` /
  `_apply_calibration(path=)` divide each frame by its own night's master
  (`flat_npy_for_light`; the convergence curve, the light curve, the movie),
  `flat_npy` staying as the fallback for a frame outside a dated folder or a
  call that names no light. **A session is checked before it is trusted
  (`choose_flat_sets`, `flat_set_verdict`):** read on three of its frames,
  it is passed over, and the night goes to the next nearest, when its median
  is outside 3000-58000 ADU, more than 1 % of it is at full scale, or its
  illumination on an 8 x 12 grid differs from BOTH neighbouring sessions by
  more than 2 % while they agree (real sessions agree to 0.1 %; a moved dust
  mote does not show on that grid); `info["flat_sets_rejected"]` says why.
  The quality gate's vignette map still reads the one master (a coarse grid).

  Flats live per session as `<flat_root>/<date>/FLAT` with every filter mixed
  together, so they are grouped by FITS `FILTER` header rather than by directory
  (`flats_by_filter`). They accumulate at ~1.2 GB per filter per night and are
  highly redundant — masters from 2026-07-14 and 2026-07-31 agreed to 0.2–0.3%
  RMS — so the `purge` command deletes all but the newest
  `cfg["disk"]["flat_keep_sets"]` (3) sets per filter (`purge keep N` overrides;
  the stacker combines every flat on disk with no date matching, so a single
  kept set would have no fallback if that night's flats were bad). It is
  dry-run unless given `go`, and is the only command that deletes data outright
  (`bad` renames). Irreversible: older lights lose the option of epoch-matched
  flats, which matters only if the optics were disturbed between runs.
  `purge bad [go]` does the same for frames `bad` rejected, once marked more
  than `cfg["disk"]["bad_keep_days"]` (30) ago; `bad` stamps the mark time on
  the renamed file. Cached masters unused for 30 days are deleted whenever a
  new one is built (`stacker.prune_master_cache`; a cache hit refreshes the
  mtime). Raw lights are never pruned: `utils/disk_space` makes the morning
  check warn below 100 GB free and `image!!` refuse below 25 GB.

  Every picture product (stack/process/channel/sweep JPEGs) is written with
  **sky parity** through `stacker.sky_parity()`: the array as stored, row 0 at
  the top. On this rig the FITS-convention view is a mirror of the sky
  (positive CD determinant on a solved light), and until 2026-09-12 every
  JPEG was flipped into it. The rule is fixed by the optical train, not read
  from a WCS; the FITS products keep the stored orientation.

  Finished products from `stack` and `process` go to
  `<image_dir>/Iris/<dso>/`, beside that target's lights and calibration frames
  rather than into scratch. Safe because every path that collects light frames
  requires the parent directory to be named `LIGHT`, so FITS written under
  `Iris/` cannot be picked up as data.

- **`fits_processing/`** — FITS to JPEG conversion, FWHM analysis, header editing.

- **`kasa_local/`** — Local copy of python-kasa library (used instead of the pip package for local modifications).

### Config Structure

Config keys commonly used across modules:
- `cfg["location"]` — lat/lon, timezone, city, file paths for instructions/image grid
- `cfg["camera safety"]` — camera image paths, template paths, parked/open/closed positions and tolerances
- `cfg["nina"]` — NINA image directory, sequence template/output paths
- `cfg["globals"]` — runtime objects (mastodon instance, mqtt client, logger)
- `cfg["pushover"]` — token/user for push notifications
- `cfg["web_chat"]` — web chat server settings (port, host, mastodon_mirror, max_history)
- `cfg["mastodon"]` — access token, API base URL (only used when mastodon_mirror is True)

### Path Convention

Every module that can be run directly adds the project root to `sys.path` with this pattern:
```python
if __package__ is None or __package__ == "":
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)
```

### Data Files (gitignored)

- `local/my_instructions.json` — DSO imaging queue (path from `cfg["location"]["instructions"]`; the copy at the repo root is stale). Statuses: `in process`, `waiting` (the only one the ranking sees), `held`, `converged` (auto-stop's verdict, `reopen` undoes), `completed` (the owner's `dbc`). `instructions.set_status_db` is the one writer for machine-made changes and appends `status_history`.
- `my_calendar.json` — per-day imaging history (state + DSO)
- `iris.log` — application log
- `safety.txt` — written by end sequence to record observatory state
- `sentry/roof_audio/{unlabeled,good,bad}/{open,close}/` — roof-move audio spectrograms/WAVs; `good/` is the anomaly-detection reference library
