"""Structured help for every chat command.

Single source of truth for what each command does, the arguments it accepts,
and how to invoke it. Read by the `help` and `help <command>` handlers.

Each entry:
    category : "general" | "super"
    summary  : one-line description
    usage    : list of "<cmd> <args>" forms
    examples : (optional) list of concrete invocations
"""

from typing import Optional


_ALIASES: dict[str, str] = {
    "?": "help",
    "diff": "transient",
}


HELP: dict[str, dict] = {
    # ------------------------------------------------------------------ general
    "help": {
        "category": "general",
        "summary": "Show command list, or detailed help for one command.",
        "usage": ["help", "help <command>", "?", "? <command>"],
        "examples": ["help", "help snr", "? transit"],
    },
    "tonight": {
        "category": "general",
        "summary": "Show tonight's best DSO with weather and sky chart.",
        "usage": ["tonight"],
    },
    "best": {
        "category": "general",
        "summary": "Report when the named DSO is best imaged (rises, air mass, hours).",
        "usage": ["best <dso>"],
        "examples": ["best m 13", "best ngc 891"],
    },
    "bestradec": {
        "category": "general",
        "summary": "Best night for an explicit RA/Dec; with a name, queues it for imaging.",
        "usage": ["bestradec <ra> <dec>", "bestradec <name> <ra> <dec>"],
        "examples": ["bestradec 12:30:49 +12:23:28", "bestradec wr134 20:10:14 +36:10:35"],
    },
    "image": {
        "category": "general",
        "summary": "Add a DSO to the imaging queue.",
        "usage": ["image <dso>"],
        "examples": ["image m 31", "image ngc 7331"],
        "notes": ["The row stores the resolved RA/Dec and the object type (galaxy / "
                  "nebula) from the catalogue, so planning never looks the name up again "
                  "and a nebula is planned narrowband from its first night."],
    },
    "db": {
        "category": "general",
        "summary": "Display the current imaging queue.",
        "usage": ["db"],
    },
    "version": {
        "category": "general",
        "summary": "Post the running SRT version string.",
        "usage": ["version"],
    },
    "status": {
        "category": "general",
        "summary": ("Post observatory status (roof, mount, scheduler, PWI4 reachable, "
                    "the 3 Pegasus ports, audio clip)."),
        "usage": ["status"],
    },
    "latest": {
        "category": "general",
        "summary": "Post the most recently captured FITS as an annotated JPEG.",
        "usage": ["latest"],
    },
    "schedule": {
        "category": "general",
        "summary": "Generate a NINA sequence for tonight's best object.",
        "usage": ["schedule"],
    },
    "calendar": {
        "category": "general",
        "summary": "Post the per-day imaging history calendar image.",
        "usage": ["calendar"],
    },
    "show": {
        "category": "general",
        "summary": "Fetch and post a sky-survey preview of a DSO.",
        "usage": ["show <dso>"],
        "examples": ["show ngc 891"],
    },
    "speedtest": {
        "category": "general",
        "summary": "Run an internet speed test and post results.",
        "usage": ["speedtest"],
    },
    "ci": {
        "category": "general",
        "summary": ("Is CI green? Compares the main and release branch tips on origin. "
                    "release = main means the last push passed and `update` is safe; "
                    "the IrisCIWatch task announces the transitions on its own."),
        "usage": ["ci"],
    },
    "history": {
        "category": "general",
        "summary": "Show recent command history (defaults to last few entries).",
        "usage": ["history", "history <n>"],
        "examples": ["history", "history 10"],
    },

    # --------------------------------------------------------------- super-user
    "image!!": {
        "category": "super",
        "summary": "Start a full imaging run for a DSO right now (super-user image).",
        "usage": ["image!! <dso>"],
        "examples": ["image!! m 31"],
    },
    "roof!!": {
        "category": "super",
        "summary": "Move or report the roof (!! = hardware moves). Movement now "
                   "requires safe! first, plus no imaging run and mount power off; "
                   "open/close are also vision-safety-checked (scope must be parked). "
                   "The relay only toggles, so direction follows current position. "
                   "Append 'force' to skip only the vision check (DANGEROUS). "
                   "status is read-only and needs no safe!. Every move also asks the "
                   "conductor (journaled with the guards' verdict; binding when "
                   "conductor.roof_authority is on, advisory otherwise). A forced "
                   "move is journaled as an operator assertion and is checked once "
                   "afterwards: unconfirmed means FAULT_ROOF_UNKNOWN until resolve!.",
        "usage": [
            "roof!! status",
            "roof!! open",
            "roof!! close",
            "roof!! toggle",
            "roof!! open|close|toggle force",
        ],
        "examples": ["roof!! status", "roof!! open", "roof!! close", "roof!! toggle", "roof!! close force"],
    },
    "stop!": {
        "category": "super",
        "summary": ("Emergency stop: kill NINA, park the scope, close the roof, then "
                    "dehumidifier on and the 3 Pegasus ports (camera/gemini/fan) off. "
                    "Also what cancelling an image!! card runs."),
        "usage": ["stop!"],
    },
    "safe!": {
        "category": "super",
        "summary": "Mark conditions as safe for imaging (writes USER SAFE to safety.txt).",
        "usage": ["safe!"],
    },
    "resolve!": {
        "category": "super",
        "summary": ("Release the conductor from FAULT_ROOF_UNKNOWN or ESTOP after you "
                    "have LOOKED at the roof. Those holds are entered by a roof stall, "
                    "a move that never confirmed, a restart mid-move or a contradiction "
                    "between roof sensors, and nothing automatic can leave them; while "
                    "held, every roof request is refused (when the conductor has roof "
                    "authority). Echoes the state change."),
        "usage": ["resolve!"],
    },
    "announce": {
        "category": "super",
        "summary": "Say text on a Sonos speaker in the observatory.",
        "usage": ["announce <speaker_name> <text...>"],
        "examples": ["announce Observatory roof closing in one minute"],
    },
    "sequence": {
        "category": "super",
        "summary": "Generate a NINA sequence file for the named DSO.",
        "usage": ["sequence <dso>"],
        "examples": ["sequence m 31"],
    },
    "core2": {
        "category": "super",
        "summary": "Build the Core2 desk display's firmware and update it over the air.",
        "usage": ["core2 publish", "core2 status"],
        "notes": ["Compiles devices/core2_dash on this PC and publishes a signed image; the Core2 "
                  "updates itself within a few minutes and keeps its current firmware if the "
                  "signature does not match (scripts/core2_publish.py)."],
    },
    "replan": {
        "category": "super",
        "summary": "Make tonight's noon decision again, after a priority, filter or queue change.",
        "usage": ["replan"],
        "notes": ["Between noon and the sunset check, with conductor.drives_checks on (ADR 0015).",
                  "The conductor re-ranks the queue in its own process; the scheduler then rewrites "
                  "the sequence from the new plan and posts it. Refused after the sunset check."],
    },
    "mode": {
        "category": "super",
        "summary": "Set the scheduler to auto or manual mode.",
        "usage": ["mode auto", "mode manual"],
    },
    "prioritize": {
        "category": "super",
        "summary": "Give a DSO top scheduling priority, or reset all to equal priority.",
        "usage": ["prioritize", "prioritize <dso>"],
        "examples": ["prioritize", "prioritize ngc 7331"],
    },
    "filters": {
        "category": "super",
        "summary": "Set which filters a DSO is shot in, as a ratio, for every night or for N nights.",
        "usage": ["filters <dso>", "filters <dso> <FILTER>=<count> ... [for N]",
                  "filters <dso> for N", "filters <dso> clear"],
        "examples": ["filters bubble O-III=40 Ha=10", "filters ngc1961 L=2 R=1 G=1 B=1 for 2",
                     "filters bubble", "filters bubble clear"],
        "notes": ["Counts are a RATIO over each night's good hours (one pass fits the "
                  "window); only a hand-made sequence with no hours takes them literally.",
                  "`for N`: the plan covers N nights the target is IMAGED (a cloudy night or "
                  "a night it gets no slot does not count; at most max(30, 2N) calendar "
                  "nights), then expires at the noon refresh and the filter advisor decides "
                  "again. Without it the plan stands until cleared. `filters <dso> for N` "
                  "limits an existing plan.",
                  "Filters: L, R, G, B, S-II, O-III, Ha. Up to 3 per night.",
                  "Without a plan the filter advisor decides from the frames on disk, the "
                  "seeing and the moon (nina.filter_advisor), else the split by object type."],
    },
    "doflats": {
        "category": "super",
        "summary": "Run a flat-frame capture sequence in the background.",
        "usage": ["doflats"],
    },
    "todo": {
        "category": "super",
        "summary": "Show or append items to the project todo list.",
        "usage": ["todo", "todo <text...>"],
        "examples": ["todo", "todo investigate Ha gradient on M31"],
    },
    "active": {
        "category": "super",
        "summary": "Per-DSO tiles: a date×filter grid of how many subs were taken.",
        "usage": ["active"],
    },
    "stats": {
        "category": "super",
        "summary": "Post per-frame FWHM, eccentricity, sky-brightness, and star-count "
                   "graph for the latest session (add 'all' for full history, "
                   "'resky' to refresh cached sky values, 'rebuild' to re-analyse "
                   "every frame).",
        "usage": ["stats", "stats <dso>", "stats <dso> all",
                  "stats <dso> resky", "stats <dso> rebuild"],
        "examples": ["stats", "stats m31", "stats m31 all",
                     "stats m31 all resky", "stats m31 rebuild"],
    },
    "snr": {
        "category": "super",
        "summary": "Post stack-convergence (RMSE vs frame count) curves per filter.",
        "usage": ["snr", "snr <dso>"],
        "examples": ["snr", "snr m31"],
    },
    "rehome": {
        "category": "super",
        "summary": "Power-cycle Iris North to re-home its pan/tilt, then re-read the roof tag.",
        "usage": ["rehome north"],
        "examples": ["rehome north"],
        "notes": ["Only when the observatory is at rest (daytime, NINA closed, nothing imaging).",
                  "The 09:00 morning check does this by itself when the north tag is >60 px off."],
    },
    "night": {
        "category": "super",
        "summary": "How much one night helped or hurt each filter's stack (SNR with vs without it).",
        "usage": ["night <dso> [<dso> ...]", "night <dso> YYYY-MM-DD"],
        "examples": ["night ngc7380 m33", "night ngc7380 2026-10-01"],
        "notes": ["Runs automatically at the end of a night, after the SNR analysis.",
                  "Default night: each target's newest session folder."],
    },
    "aavso": {
        "category": "super",
        "summary": "Write the AAVSO WebObs file for a monitored star: one calibrated observation per night against the AAVSO sequence.",
        "usage": ["aavso <dso>", "aavso <dso> <filter>"],
        "examples": ["aavso ngc7790", "aavso ngc7790 G", "aavso hubblev1"],
        "notes": ["Frames are bias/dark/flat calibrated; a frame with the star's raw peak at 60000 ADU is dropped and "
                  "counted in NOTES; airmass is the night's mean.",
                  "L is reported as CV, G as TG, B as TB, R as TR (untransformed, TRANS=NO); one sequence star is "
                  "held back as the check star.",
                  "Files land in local/lightcurves/aavso/<key>_<FILT>.txt on the PC under cfg['aavso']['obscode']; "
                  "upload them at https://app.aavso.org/webobs/ by hand. Nothing is sent from here."],
    },
    "parallax": {
        "category": "super",
        "summary": "A nearby star's parallax from this telescope: its nightly position against Gaia's reference stars, fitted for proper motion and the yearly ellipse.",
        "usage": ["parallax <dso>", "parallax <dso> redo", "parallax add <star>", "parallax list"],
        "examples": ["parallax ross248", "parallax add wolf359", "parallax list"],
        "notes": ["`parallax add <star>` queues a star from configs/parallax_stars.json as a monitor: \"parallax\": true, its own "
                  "filter and exposure (R, 10-15 s for the chosen two), a 15-minute block every clear night at priority 50, "
                  "pointed at the star's position today.",
                  "Each frame is plate-solved; the Gaia DR3 references within 10' (their own motions and parallaxes applied to "
                  "the night) fix the plate, and the star's position comes off that fit, in arcsec from its Gaia 2016.0 place.",
                  "The year is fitted for offset, proper motion and parallax (and, from 15 nights, a refraction term as a check); "
                  "the report compares with Gaia. Done when the nights span a year, 30 of them, and the parallax is known to 5 %; "
                  "auto-stop reads that and nothing else.",
                  "Runs by itself at the end of a night for every imaged target whose queue entry has \"parallax\": true.",
                  "Files: local/parallax/<key>.json (points and fit) and <key>.png (positions by night and the ellipse); "
                  "references in configs/parallax_refs/<key>.json. Plan and star choice: docs/PARALLAX_PLAN.md."],
    },
    "lightcurve": {
        "category": "super",
        "summary": "One calibrated brightness per night for a monitored star, plotted; folded on its period if known.",
        "usage": ["lightcurve <dso>", "lightcurve <dso> <filter>", "lightcurve <dso> redo"],
        "examples": ["lightcurve hubblev1", "lightcurve hubblev1 L", "lightcurve hubblev1 redo"],
        "notes": ["Measures every night of LIGHT frames not yet on file; redo re-measures them all.",
                  "Each frame is plate-solved; a 3\" aperture on the target and on up to 25 Gaia DR3 comparison "
                  "stars (chosen once, cached in local/lightcurves/<dso>_comps.json) gives a per-frame zero point; "
                  "the night's point is the mean of its frames with an error bar.",
                  "Scale: Gaia G zero point, consistent night to night; NOT Johnson V.",
                  "Runs by itself at the end of a night for every imaged target whose queue entry has "
                  "\"lightcurve\": true; \"period_days\" and \"epoch_jd\" on the entry add the phased panel.",
                  "Files: local/lightcurves/<dso>.json (points) and <dso>.png (plot).",
                  "Several stars in one field: a \"stars\" list on the entry ({name, ra_deg, dec_deg[, period_days, "
                  "epoch_jd]}); each gets its own post, plot and files, <dso>_<name> (e.g. ngc7790_cf_cas).",
                  "Short frames (the entry's exposure_s) move the comparison range brighter by "
                  "2.5 log10(300 s / exposure), so the comparisons stay unsaturated too."],
    },
    "transit": {
        "category": "super",
        "summary": "Search saved subs for transit-like dips on every star in the field.",
        "usage": ["transit <dso> <filter>"],
        "examples": ["transit m31 L", "transit ngc7331 Ha"],
    },
    "transient": {
        "category": "super",
        "summary": "Difference the newest night against prior nights to find new "
                   "sources (supernova candidates). Best on a galaxy. Alias: diff.",
        "usage": ["transient <dso> <filter>", "diff <dso> <filter>"],
        "examples": ["transient m101 r", "diff ngc5907 L"],
    },
    "hr": {
        "category": "super",
        "summary": "Build a Gaia-calibrated colour–magnitude (H–R) diagram from two "
                   "filters. Best on a star cluster.",
        "usage": ["hr <dso>", "hr <dso> <bluefilter> <redfilter>"],
        "examples": ["hr m13", "hr m13 B R"],
    },
    "log": {
        "category": "super",
        "summary": "Post the last N lines of iris.log.",
        "usage": ["log", "log <n>"],
        "examples": ["log 50"],
    },
    "ninalog": {
        "category": "super",
        "summary": ("Post the last N lines of N.I.N.A's own log (default 5), or "
                    "just the sequence instructions with `seq`."),
        "usage": ["ninalog", "ninalog <n>", "ninalog seq", "ninalog seq <n>"],
        "examples": ["ninalog", "ninalog 20", "ninalog seq", "ninalog seq 15"],
        "notes": ["Separate from `log`, which is iris.log.",
                  "`seq` filters to the sequencer's own instructions and pairs "
                  "each with its finish to show how long it took. The one still "
                  "open is marked RUNNING — that is what the sequencer is doing "
                  "right now, with no script calls added to the sequence.",
                  "Triggers are shown as [trigger]: N.I.N.A logs them starting "
                  "but never finishing, so they have no duration.",
                  "Newest log file by modification time, since N.I.N.A opens a "
                  "new one per process. Capped at 200 lines; `seq` scans back "
                  "at most 8 MB and says so if it hits that limit."],
    },
    "update": {
        "category": "super",
        "summary": "Pull latest code from git and restart the server.",
        "usage": ["update"],
    },
    "optics": {
        "category": "super",
        "summary": "Post optical-quality diagnostic plots for a FITS frame.",
        "usage": [
            "optics",
            "optics <dso>",
            "optics * <n>",
            "optics <dso> <n>",
        ],
        "examples": ["optics", "optics m31", "optics m31 3", "optics * 12"],
    },
    "drift": {
        "category": "super",
        "summary": "Post ZScale difference images: first-k-frames stack vs golden (L filter).",
        "usage": ["drift", "drift <dso>", "drift *"],
        "examples": ["drift", "drift m31"],
    },
    "skysolve": {
        "category": "super",
        "summary": "Re-solve the all-sky camera after it has been moved.",
        "usage": ["skysolve", "skysolve check"],
        "examples": ["skysolve", "skysolve check"],
        "notes": ["Needs a clear night with real stars -- a blind solve has "
                  "nothing to match against otherwise, and the frame is "
                  "rejected if the negative-image control says it is cloud or "
                  "rain.",
                  "The camera is normally solved once and left alone. Run this "
                  "when it has been physically disturbed: taken down, knocked, "
                  "or refocused.",
                  "Only saves if the new solve matches at least as many stars "
                  "as the stored one, and keeps the old file alongside. "
                  "`skysolve check` verifies and changes nothing.",
                  "Fixes the compass headings on the published frame, the "
                  "measured-region outline, and limiting magnitude."],
    },
    "purge": {
        "category": "super",
        "summary": ("Delete superseded flat frames, keeping the newest set per "
                    "filter. Dry run unless you add 'go'. Frees ~4 GB per "
                    "redundant night; irreversible, so older lights lose the "
                    "option of epoch-matched flats. 'purge bad' does the same for "
                    "frames `bad` rejected, once they were marked more than 30 days "
                    "ago (dab restores one until then). 'purge lights' lists raw "
                    "light frames of targets idle 90+ days (14+ once completed) "
                    "and deletes, with 'go', "
                    "only those whose SHA-256 matches the Spark's copy (its daily "
                    "manifest); anything unverified stays, and the Spark keeps "
                    "its copy. Name a target to limit it."),
        "usage": ["purge", "purge go", "purge bad", "purge bad go",
                  "purge lights", "purge lights <dso>", "purge lights <dso> go"],
        "examples": ["purge", "purge go", "purge bad", "purge bad go",
                     "purge lights", "purge lights ngc5907 go"],
    },
    "process": {
        "category": "super",
        "summary": ("Stack a DSO's filters and combine into a colour image at full "
                    "resolution. LRGB (L as luminance), HALRGB (LRGB plus the Ha "
                    "excess — Ha minus its continuum share of R — added into R and "
                    "L, so HII regions get redder and brighter; ha= sets the gain, "
                    "default 1, 0 = plain LRGB; the Ha stack and the excess map are "
                    "exported as channels), HOO (Ha->R, O-III->G/B) or "
                    "SHO (S-II->R, Ha->G, O-III->B). All filters register to one "
                    "shared reference so the channels align. Add 'noflat' to skip "
                    "flat correction, which is worth trying when the only flats "
                    "available were shot in a different epoch. Display options: "
                    "black= white= soft= mesh= scnr= ha= wb= deblur= method= dering= nobg scale=. wb=stars makes "
                    "the median field star neutral (LRGB/HALRGB only). deblur=40 is "
                    "on by default with method=learned: the luminance goes through the "
                    "learned deconvolver (nn/deblur_model, trained on re-blurred stacks "
                    "of this telescope, kernel from the field's own stars, flux "
                    "conserved) and the colour planes stay as stacked, so galaxies "
                    "sharpen, stars tighten from 7.5 to 4 px and nothing rings. "
                    "deblur=0 turns it off; method=starless is the earlier stars-off "
                    "Richardson-Lucy (the number is its iterations), method=rl the "
                    "older whole-luminance RL. dering=sky (default) lets halos "
                    "drain to the sky, dering=input holds every pixel at its input. scnr=0..1 is "
                    "average-neutral green removal, min(g,(r+b)/2) — good on "
                    "LRGB, leave off for HOO. Add 'reuse' to "
                    "re-render the cached channels in seconds instead of "
                    "re-stacking; give an option a comma list (black=45,55,65) "
                    "to sweep it and get a labelled contact sheet to pick from. "
                    "'auto' sweeps the standard black/white/soft grid (27 "
                    "variants, ~1 min) without enumerating it, leaving any axis "
                    "you set explicitly alone. "
                    "stars=rgb stacks R, G and B onto the same reference and "
                    "recolours the stars from them inside a star mask, palette "
                    "brightness kept and the nebula untouched — for HOO/SHO/HSO, "
                    "whose stars have no natural colour; 10-15 x 60 s per filter. "
                    "Saves the colour image, plus each stacked channel as linear "
                    "FITS (with WCS) and as a mono JPEG, to <image_dir>/Iris/<dso>/."),
        "usage": ["process <dso> <recipe>", "process <dso> <recipe> noflat",
                  "process <dso> <recipe> reuse black=50 mesh=6"],
        "examples": ["process sh2-92 hoo", "process m33 halrgb ha=1.5",
                     "process abell2151 lrgb noflat",
                     "process abell2151 lrgb reuse black=50",
                     "process m33 halrgb reuse wb=stars deblur=40",
                     "process ngc2146 lrgb reuse wb=stars deblur=40",
                     "process sh2-92 hoo reuse soft=0.01 nobg",
                     "process abell2151 lrgb reuse black=45,55,65,75",
                     "process ngc5907 lrgb reuse scnr=0,0.5,1",
                     "process sh2-92 hoo auto",
                     "process sh2-92 hoo auto black=55"],
    },
    "movie": {
        "category": "super",
        "summary": ("A looping MP4 that shows a target being stacked deeper: n "
                    "frames, each holding ~5 s, the first from a fraction of the "
                    "subs and the last from all of them, with a footer counting "
                    "the subs in each. Every filter of the recipe (LRGB, HALRGB, "
                    "HOO, SHO, HSO) is registered once to one shared reference and "
                    "combined at each depth; one stretch, taken from the full "
                    "stack, is applied to every frame so what changes between "
                    "frames is the noise and nothing else. Options as for "
                    "process: noflat, black= white= soft= mesh= scnr= ha=, plus "
                    "width= (px, default 1920), hold= (seconds per frame) and "
                    "inset= (off, a size, or x,y,size): a patch carried at native "
                    "resolution and shown 2x in the corner, because the reduced "
                    "field averages the noise away before stacking does. "
                    "H.264 MP4, so it drops into a web page as a <video>. "
                    "Saved to <image_dir>/Iris/<dso>/ with a poster JPEG."),
        "usage": ["movie <dso> <recipe> <n>", "movie <dso> <recipe> <n> noflat width=1280"],
        "examples": ["movie ngc7380 hso 8", "movie m33 lrgb 4 hold=3"],
    },
    "seen": {
        "category": "super",
        "summary": ("Chart of catalogue stars actually seen per night, one row "
                    "per night, newest at the top. The y-axis is the percent of "
                    "stars brighter than mag 5 in the sky camera's field that "
                    "were detected. Yellow shading marks periods the rain detector's "
                    "signal sat above its onset threshold; red where an alert "
                    "was actually sent. Grey dots are samples whose star "
                    "counts the pipeline itself distrusts (rain/cloud frames) — "
                    "so a starless night reads as weather (yellow/red) rather "
                    "than a camera fault. "
                    "History reaches back to 2026-08-08 via sky_log.jsonl."),
        "usage": ["seen", "seen <days>"],
        "examples": ["seen", "seen 7", "seen 14"],
    },
    "publish": {
        "category": "super",
        "summary": ("Re-render one variant from a `process <dso> <recipe> auto` "
                    "sweep at full resolution. The number is the one printed on "
                    "the panel of the contact sheet — that number exists to be "
                    "typed back here. The sweep itself renders binned 4x for "
                    "speed, so this is a genuine re-render from the cached "
                    "channels at native resolution, not an upscale of a panel. "
                    "The optional crop keeps the centre of the frame: 0.75 and "
                    "75 both mean the central 75% of width and height; omit it "
                    "for the full frame. Settings come from that sweep's own "
                    "record, so a sweep that pinned an axis (auto black=55) "
                    "republishes correctly. Writes a lossless PNG and a "
                    "downscaled JPG to <image_dir>/Iris/<dso>/. Needs a sweep on "
                    "record first — run `process <dso> <recipe> auto`."),
        "usage": ["publish <dso> <id>", "publish <dso> <id> <crop>"],
        "examples": ["publish ic1396 19", "publish ic1396 19 .75",
                     "publish sh2-92 7 75", "publish bubble 19 .75"],
    },
    "keep": {
        "category": "super",
        "summary": ("Mark the latest `process` render or `publish` of a target as "
                    "the stretch you kept. It stamps that entry in the target's "
                    "process_log.json; kept renders are the labels the automatic "
                    "stretch is scored against (docs/AUTO_STRETCH_PLAN.md). Give "
                    "a recipe to pick the latest of that recipe."),
        "usage": ["keep <dso>", "keep <dso> <recipe>"],
        "examples": ["keep ngc6946", "keep ngc6946 halrgb"],
    },
    "stack": {
        "category": "super",
        "summary": "Stack all LIGHT frames of a DSO (per filter) and post each as JPEG.",
        "usage": ["stack", "stack <dso>", "stack <dso> <filter>"],
        "examples": ["stack", "stack m31", "stack m31 ha"],
    },
    "bad": {
        "category": "super",
        "summary": "Flag (and optionally rename) LIGHT frames that fail per-filter median quality thresholds.",
        "usage": [
            "bad",
            "bad <dso>",
            "bad <dso> go",
            "bad go",
        ],
        "examples": ["bad m31", "bad m31 go"],
    },
    "dab": {
        "category": "super",
        "summary": "Restore frames previously flagged by `bad` back to active (reverse of `bad`).",
        "usage": [
            "dab",
            "dab <dso>",
            "dab <dso> go",
            "dab go",
        ],
        "examples": ["dab m31", "dab m31 go"],
    },
    "dbb": {
        "category": "super",
        "summary": "Rebuild the imaging queue from scratch (rehash + recreate table).",
        "usage": ["dbb"],
    },
    "dbr": {
        "category": "super",
        "summary": "Rehash the imaging queue and regenerate the instructions table.",
        "usage": ["dbr"],
    },
    "dbd": {
        "category": "super",
        "summary": "Delete an entry from the imaging queue by ID.",
        "usage": ["dbd <id>"],
        "examples": ["dbd 17"],
    },
    "dbc": {
        "category": "super",
        "summary": "Mark an imaging queue entry as completed by ID; replans tonight if it is in the plan.",
        "usage": ["dbc <id>"],
        "examples": ["dbc 17"],
    },
    "reopen": {
        "category": "super",
        "summary": "Undo auto-stop: put a converged target back to waiting and keep auto-stop off it for N nights.",
        "usage": ["reopen <dso>", "reopen <dso> for N"],
        "examples": ["reopen ngc1961", "reopen ngc1961 for 3"],
        "notes": ["Default 7 nights counting tonight. The target's convergence record still "
                  "says done, so without the hold the next live noon would retire it again.",
                  "On a waiting target the command only sets the hold. `completed` (dbc) is "
                  "not undone here; `image <dso>` queues it again."],
    },
    "hold": {
        "category": "super",
        "summary": "Hold a queued target out of the planning (status held), or release it.",
        "usage": ["hold <dso>", "hold <dso> off"],
        "examples": ["hold ngc7790", "hold ngc7790 off"],
    },
    "moon": {
        "category": "super",
        "summary": "The target's moon rule: any (never held), avoid (the worth rule, default), dark (held whenever the moon is up).",
        "usage": ["moon <dso> any|avoid|dark|clear"],
        "examples": ["moon ic410 any", "moon ngc1961 dark"],
    },
    "maxhours": {
        "category": "super",
        "summary": "Cap a target to a short block a night (a gap-fill, never a main slot), or lift the cap.",
        "usage": ["maxhours <dso> N", "maxhours <dso> clear"],
        "examples": ["maxhours hubblev1 1", "maxhours hubblev1 clear"],
    },
    "type": {
        "category": "super",
        "summary": "Set the object type the filter plan and auto-stop read (galaxy: L+RGB; nebula: narrowband), or clear it.",
        "usage": ["type <dso> galaxy|nebula|clear"],
        "examples": ["type sh2-92 nebula"],
    },
    "overhead": {
        "category": "super",
        "summary": "What is flying over the observatory right now, from the public ADS-B feed (nearest first; the passes over the roof marked; airline flights with their scheduled route).",
        "usage": ["overhead"],
        "examples": ["overhead"],
        "notes": ["The Spark logs every pass inside 5 km of the roof in the Observatory feed by itself "
                  "(scripts/overhead_watch.py, every minute); this is the on-demand look out to 15 nm."],
    },
    "panel": {
        "category": "super",
        "summary": "The flat panel's light: read it through its ASCOM driver, or switch it off.",
        "usage": ["panel", "panel off"],
        "examples": ["panel", "panel off"],
        "notes": ["The flats routine switches the panel off itself after every run, and the morning "
                  "check reads it; this is the hand switch. While N.I.N.A is open it holds the "
                  "panel's port and the answer is the driver's refusal."],
    },
    "suggest": {
        "category": "super",
        "summary": "What is worth adding to the queue this month, with reasons; nothing is queued.",
        "usage": ["suggest", "suggest <N>"],
        "examples": ["suggest", "suggest 5"],
        "notes": ["Scores configs/candidates.json over the next 30 nights: visibility from this "
                  "site, fit to the field, the moon for the palette, the season; anything queued, "
                  "imaged or on the site is left out. `image <name>` queues one.",
                  "The Spark posts the same card every Monday at 12:30."],
    },
    "approve": {
        "category": "super",
        "summary": "Approve a publish draft (the card the Spark posted) for the site.",
        "usage": ["approve <dso>"],
        "examples": ["approve ic410"],
        "notes": ["The approve names the draft's hash; a draft re-rendered since needs a fresh approve.",
                  "With publish.gate = shadow the decision is recorded and nothing publishes."],
    },
    "reject": {
        "category": "super",
        "summary": "Reject a publish draft; a re-render with new frames makes a fresh one.",
        "usage": ["reject <dso> [why]"],
        "examples": ["reject ic410 stars too red"],
    },
    "drafts": {
        "category": "super",
        "summary": "List the publish drafts awaiting a decision and what would happen to each.",
        "usage": ["drafts"],
    },
    "live": {
        "category": "super",
        "summary": "Post TWO no-light sky views from the scope-top webcam (same "
                   "camera as vision safety): a low-gain long-exposure pass for "
                   "STARS and a high-gain pass for SKYGLOW / clouds. Lights stay "
                   "off; safe to run while imaging. An optional frame count "
                   "averages that many frames per pass to cut noise (default 1).",
        "usage": ["live [frames]"],
        "examples": ["live", "live 8"],
    },
    "audio": {
        "category": "super",
        "summary": "List unlabeled roof-move audio captures, or label the latest "
                   "(or named) one good/bad — also files the matching motor-current "
                   "signature from the same move under the same verdict.",
        "usage": ["audio", "audio <open|close> <good|bad>", "audio <open|close> <good|bad> <name>"],
        "examples": ["audio", "audio open good", "audio close bad 2026-07-03T18-21-04_close"],
    },
}


def _resolve(name: str) -> Optional[str]:
    key = name.strip().lower()
    key = _ALIASES.get(key, key)
    return key if key in HELP else None


def get(name: str) -> Optional[dict]:
    """Return the help entry for a command name (resolving aliases). None if unknown."""
    key = _resolve(name)
    return HELP[key] if key else None


# Same GitHub-dark palette the queue table uses, so help does not look like it
# came from a different application.
_H_BG, _H_BORDER, _H_ROW = "#0d1117", "#30363d", "#21262d"
_H_DIM, _H_TEXT, _H_CMD = "#8b949e", "#c9d1d9", "#3fb950"
_H_MONO = ("ui-monospace,SFMono-Regular,Menlo,Consolas,"
           "'Liberation Mono',monospace")


def _h_detail_blocks(entry, escape):
    """Usage / Examples / Notes, shared by the expander and the single view."""
    def block(title, items, mono=True):
        if not items:
            return ""
        head = (f'<div style="color:{_H_DIM};font-size:10.5px;font-weight:600;'
                f'letter-spacing:.08em;text-transform:uppercase;'
                f'margin:8px 0 3px;">{escape(title)}</div>')
        style = (f'font-family:{_H_MONO};color:{_H_CMD};' if mono
                 else f'color:{_H_TEXT};')
        return head + "".join(
            f'<div style="{style}font-size:12.5px;line-height:1.5;'
            f'padding:1px 0 1px 8px;">{escape(str(i))}</div>' for i in items)

    return (block("Usage", entry.get("usage"))
            + block("Examples", entry.get("examples"))
            + block("Notes", entry.get("notes"), mono=False))


def _h_entry(name, entry, escape, is_super=False):
    """One command, collapsed to name + summary, expanding to full help.

    A <details> element rather than anything scripted: the chat inserts this
    with innerHTML and cannot carry a stylesheet or handlers, and native
    disclosure already behaves correctly on a phone -- tappable, keyboard
    reachable, and it keeps the browser's own open/closed marker so the
    affordance needs no explaining.

    Collapsed still shows the summary. Names alone would be a shorter list and
    a worse one: the point of the list is to find the command you half
    remember, which needs the description visible without opening anything.
    """
    detail = _h_detail_blocks(entry, escape)
    badge = ("" if not is_super else
             f'<span style="color:{_H_DIM};font-size:9.5px;font-weight:600;'
             f'letter-spacing:.06em;border:1px solid {_H_BORDER};'
             f'border-radius:4px;padding:1px 4px;margin-left:6px;'
             f'vertical-align:2px;">SUPER</span>')
    body = (f'<div style="padding:2px 0 9px 2px;">{detail}</div>'
            if detail else
            f'<div style="color:{_H_DIM};font-size:12px;padding:2px 0 9px 2px;">'
            f'No further detail.</div>')
    return (
        f'<details style="border-bottom:1px solid {_H_ROW};">'
        f'<summary style="cursor:pointer;padding:7px 0;">'
        f'<span style="font-family:{_H_MONO};font-size:13px;font-weight:600;'
        f'color:{_H_CMD};">{escape(name)}</span>{badge}'
        f'<div style="color:{_H_TEXT};font-size:12.5px;line-height:1.45;'
        f'margin-top:2px;">{escape(entry["summary"])}</div>'
        f'</summary>{body}</details>'
    )


def format_list_html(include_super: bool) -> str:
    """The command list as HTML, for the web chat.

    One alphabetical list rather than a General block above a Super-user
    block. Split by category you have to know which half a command lives in
    before you can find it, and on a phone that means scrolling the whole of
    one section to reach the other. Super-user entries carry a badge instead,
    which keeps the distinction without imposing an ordering.
    """
    from html import escape
    items = sorted((n, e) for n, e in HELP.items()
                   if e["category"] == "general"
                   or (include_super and e["category"] == "super"))
    body = "".join(_h_entry(n, e, escape, is_super=e["category"] == "super")
                   for n, e in items)
    return (
        f'<div style="background:{_H_BG};border:1px solid {_H_BORDER};'
        f'border-radius:8px;padding:10px 12px;max-width:100%;">'
        f'<div style="color:{_H_DIM};font-size:11.5px;margin-bottom:4px;">'
        f'{len(items)} commands &mdash; tap one for usage and examples.</div>'
        f'{body}'
        f'<div style="color:{_H_DIM};font-size:11px;margin-top:10px;">'
        f'<a href="https://github.com/taylorhogan/srt/blob/main/docs/commands.md" '
        f'style="color:#58a6ff;">Full docs</a></div>'
        f'</div>'
    )


def format_command_html(name: str):
    """Detailed help for one command as HTML, or None if unknown."""
    from html import escape
    entry = get(name)
    if entry is None:
        return None
    key = _resolve(name) or name
    return (
        f'<div style="background:{_H_BG};border:1px solid {_H_BORDER};'
        f'border-radius:8px;padding:10px 12px;max-width:100%;">'
        f'<div style="font-family:{_H_MONO};font-size:14px;font-weight:600;'
        f'color:{_H_CMD};">{escape(key)}</div>'
        f'<div style="color:{_H_TEXT};font-size:12.5px;line-height:1.45;'
        f'margin-top:3px;">{escape(entry["summary"])}</div>'
        f'{_h_detail_blocks(entry, escape)}'
        f'</div>'
    )


def format_command(name: str) -> str:
    """Format detailed help for one command."""
    entry = get(name)
    if entry is None:
        return (
            f"No help for '{name}'. Type 'help' for the list of commands."
        )
    key = _resolve(name) or name
    lines = [f"{key} — {entry['summary']}"]
    if entry.get("usage"):
        lines.append("Usage:")
        for u in entry["usage"]:
            lines.append(f"  {u}")
    if entry.get("examples"):
        lines.append("Examples:")
        for e in entry["examples"]:
            lines.append(f"  {e}")
    return "\n".join(lines)


def format_list(include_super: bool) -> str:
    """Format the full command list (general always; super-user if include_super)."""
    width = max(len(n) for n in HELP)
    gen = sorted((n, e) for n, e in HELP.items() if e["category"] == "general")
    sup = sorted((n, e) for n, e in HELP.items() if e["category"] == "super")
    lines = ["Commands (type 'help <name>' for details):", "", "General:"]
    for n, e in gen:
        lines.append(f"  {n.ljust(width)}  {e['summary']}")
    if include_super:
        lines.append("")
        lines.append("Super-user:")
        for n, e in sup:
            lines.append(f"  {n.ljust(width)}  {e['summary']}")
    return "\n".join(lines)
