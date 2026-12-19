# HANDBOOK -- running Iris when the owner is not there

Written 2026-10-30 (docs/AUTOMATION_PLAN.md F4, ADR 0011: months unattended,
heir-operable). This is the page to read when the phone rings or the chat
goes quiet. It says what each alert means, what to type, and what the
machine will do next. Facts about money, accounts and hardware live in
SUCCESSION.md; inspections in MAINTENANCE.md; the design in ARCHITECTURE.md.

Everything you type goes in the web chat (http://100.95.7.19:8095 over
Tailscale). `help` lists every command; `help <command>` explains one.

## 1. The normal day, so you know what silence means

| When | Who | What you see |
|---|---|---|
| the flats done (NINA_FLATS_DONE) | PC → Spark | the conductor runs one ssh command on the Spark (iris/conductor/spark_signal, the PC's own key) that starts morning_trigger `--signal`: it polls until the flats are quiet, syncs the night's frames, renders; the outcome is journaled as SPARK_SIGNALLED / SPARK_SIGNAL_FAILED |
| ~80 min after the last light | Spark | the fallback: morning_trigger (cron 20:00) sleeps to the plan's end + 85 min reading the journal every 15 min, and runs only when no signalled run is on record for the morning (`local/spark_render/last_run.json`, a lock while one runs); 06:30 on a night with no plan |
| 07-09 | Spark | one Pushover picture per rendered target (the learned composite) |
| 09:00 | PC | IrisMorningCheck: a push only if something is wrong (roof, plugs, disk) |
| 09:15 | PC | IrisConvergenceRefresh: recomputes any target whose frames outran its record |
| 10:00 | Spark | morning_watch: a push only if the morning run did not happen or failed |
| 11:40 | Spark | the PC's state is mirrored to the Spark |
| 12:00 | PC | the conductor's noon plan; the chat shows the night's slots, the filter table, the auto-stop list |
| 12:30 | PC | IrisNoonWatch: a push only if the noon plan did not finish or the chat is down |
| Mon 12:30 | Spark | the week's queue suggestions |
| sunset | PC | the sunset check confirms or regenerates; the roof opens; N.I.N.A runs |
| dawn | PC | park, close, flats; end.py's push says the roof is confirmed closed |

**A quiet day is a good day.** The watchdogs push only on failure, except the 09:00
morning check, which pushes every morning (since 2026-11-22): its verdict, the internet
speed, free disk on the image drive, the site's subscriber count and the flat panel's
light, by its driver and by Iris cam's frame (lit on camera is a failure line:
`panel off`; since 2026-11-26). If you want
proof of life, type `status`. It answers with the north camera's picture and its roof-tag offset, then Iris cam's picture with the scope tag's offset from the park pose and the limit (187 px): the roof is the north camera's word, the scope is Iris cam's.

## 2. The alerts, and what to do

Pushover priority 2 repeats on the phone until you acknowledge it. Priority 1
is one push. Priority 0 is a notice.

| Push (priority) | Meaning | What to do |
|---|---|---|
| `Iris HOLD: ESTOP after ...` (2) | `stop!` ran, or something fired the emergency stop. The scope is parked, the roof closed. | Look (`status`, the picture in the push). When satisfied, `resolve!`. |
| `Iris HOLD: FAULT_ROOF_UNKNOWN after ...` (2) | The roof's position is not trusted: a stall, a timeout, a restart mid-move, or the two cameras disagree. | Look at the roof, with your eyes or `status` / `roof!!` only if you are sure. If it is open, close it by hand (section 5). Then `resolve!`. |
| `Iris HOLD: SAFE_HOLD after ...` (2) | The observatory was marked UNSAFE. | Fix whatever was unsafe, then `safe!`. |
| `Iris: the pre-flight checks failed; no roof open tonight` (2) | goforimagecheck refused: a plug, the mount, the cameras. | `status`, fix the item named, nothing to type; tomorrow's noon plans again. |
| `Sequence REFUSED for <dso>: the file does not say what was announced ...` (1) | The generated N.I.N.A file named other targets, another order, or other ends than the plan's slots (2026-11-03: V1 written for an ngc2276 slot). The file was moved aside as `.refused.json`; N.I.N.A has nothing to load. | Read the problem in the push; `replan` after a fix, or `sequence <dso>` by hand. A noon refusal is said once; the sunset check generates again from the plan it has then, and a second refusal is a night off (one priority-1 push, the site told). |
| `Iris asteroid search, <dso>/<night>: N moving object(s) JPL does not list ...` (0) | The morning asteroid search found a mover at S/N 10 or more, or one that links to another night, with no known object at its place. Most are artifacts. | Nothing has to be done. Look at `local/asteroids/<dso>_<night>/result.json` on the Spark and at the frames before believing it; `python scripts/asteroid_nightly.py --report` lists the ledger. |
| `Iris: the night plan failed twice` (2) | The planner crashed or hung at noon and at the retry. | Read iris.log around 12:00; `replan` once the cause is fixed. |
| `Iris: N.I.N.A disappeared mid-run` (2) | The capture process died or N.I.N.A aborted its sequence, so its own end step will never close the roof. Two minutes later the run says `N.I.N.A ended without finishing its sequence` and, with `nina.on_capture_lost` = `stop` (the default), runs the emergency stop, so the `ESTOP` push follows (2026-12-17). | Look (`status`, the picture). The `ESTOP` row above: `resolve!` when satisfied. With `on_capture_lost` = `alert` nothing closes the roof: `stop!` does. N.I.N.A's log (`%LOCALAPPDATA%\NINA\Logs`, the newest file) says why it ended. |
| `EMERGENCY: scope NOT at park by the camera, and the mount reports altitude ...` (2) | `stop!` found the roof open, the scope off its park pose on the camera, and a mount position it cannot be at: the mount was powered and never homed, so a park would drive it somewhere unknown. Nothing was moved; tracking was stopped; the roof is OPEN. | Home the mount in PWI4 (find home), park it there, confirm with `status` that the camera sees park, then `roof!! close`. `resolve!` when done. |
| chat: `Camera sees the scope AT park; the mount says it is not ... Not parking` | `stop!` with the roof open: the camera saw the scope at its park pose while PWI4 said off park (an unhomed mount). No park was sent; the mount was powered down and the roof closed on the camera's word. If the power-off could not be confirmed the roof stays open and the `scope NOT confirmed parked` push follows. | Nothing if the roof closed. Home the mount before its next use (the main sequence does this itself). |
| `No imaging tonight: disk: N GB free` (2) | The image drive is below the refuse floor (25 GB on the PC, 200 GB on the Spark). | Free space: `purge` (flats) and `purge bad go` on the PC; `scripts/spark_prune.py --go` on the Spark. Raw lights are never pruned. |
| `Iris: roof NOT confirmed open before the slot N unpark (...)` (2) | After a park across a gap between two targets, the check before N.I.N.A's unpark (`end_points/handover_roof_check.py`, three tries three minutes apart) did not get a fresh read of an open roof and the conductor's yes. The scope stayed parked and the sequence was aborted; with `nina.handover_roof_check.on_fail` = `stop` (the default) the emergency stop ran, so the `ESTOP` push follows. | Look (`status`, the picture). The `ESTOP` row above: `resolve!` when satisfied. With `on_fail` = `abort` nothing closed the roof: close it by hand if open (section 5). |
| `ROOF NOT CONFIRMED CLOSED` (2) | end.py could not confirm the roof shut at dawn. | Look. Close by hand if open (section 5). |
| `Iris is still in <hold> since ...` (1, daily at noon) | The hold is still there; no plan was made. | The hold's row above. |
| `Iris noon watch FAILED` (1) | The noon check never finished, or the chat is not answering. | On the PC, restart start_srt (section 6). |
| `Iris morning watch` (1) | The Spark's morning run is missing, skipped or failed. | On the Spark, `tail /tmp/morning_trigger.log`; run `scripts/morning_trigger.py` by hand. |
| `Iris: start_srt exited with code N on <host> ...` (1) | The launcher itself died (2026-12-10: at boot, on an import, after the environment lost its packages). No chat, no scheduler, no conductor: nothing runs and nothing else will tell you. The push names the failed import when that is the cause. | Section 6. |
| `<child> exited (code); relaunching` (1) | start_srt restarted a dead scheduler or conductor. | Nothing. Twice a day: read iris.log. |
| `... give up` (2) | A process crashed five times in ten minutes. | Restart start_srt (section 6) after reading the log. |
| `Iris: the sunset plan dropped <dso> (noon had ...; now ...)` (0) | The fresher forecast at the sunset check took a target the noon plan had. The night runs the new plan. | Nothing, unless you want the dropped one anyway: then `hold` the others before sunset next time, or image by hand. |
| `FINAL <dso> <recipe> -- QC PASS/FAIL` (0) | A converged target's final render and its verdict. | A card follows in the chat (section 4). |

## 3. The holds, and the commands that release them

The conductor (the process that owns the roof and the mount) has three hold
states. Nothing automatic leaves them; that is the point.

| State | How it got there | Release |
|---|---|---|
| `ESTOP` | `stop!` (yours or a watchdog's) | `resolve!` after looking |
| `FAULT_ROOF_UNKNOWN` | a roof move that stalled, timed out, or was interrupted; the two roof cameras disagree | `resolve!` after you have SEEN the roof where the sensors say it is |
| `SAFE_HOLD` | `unsafe` was declared | `safe!` |

`resolve!` is a statement that you looked. If you are not sure the roof is
where `status` says, do not type it. A night will not run in a hold, and the
reminder repeats daily; that is cheaper than a roof driven into a scope.

**Emergency stop:** `stop!` from anywhere. It kills N.I.N.A, parks the scope and
closes the roof, asking the conductor at each step. Like a normal night, the
Pegasus imaging-train ports (camera, Gemini, fan) go off before the roof moves.
It may park a scope whose roof it cannot see, under the evidence rule in
CLAUDE.md. Its priority-2 push repeats every minute for an hour until
acknowledged in the Pushover app; `resolve!` releases the hold but does not
silence the push.

## 4. The queue and the pictures

| Command | Use |
|---|---|
| `image <dso>` | queue a target (type stored from the catalogue). With SIMBAD down the position comes from the object's Wikipedia page, then the candidates catalogue (approximate), and the reply says which; "Not a known object" means all three failed |
| `db` | the queue; `dbc <id>` marks one completed by hand and replans tonight if it was in the plan |
| `tonight` | tonight's grid |
| `filters <dso> Ha=1 O-III=2 for 2` | a filter ratio for N imaged nights (cloudy nights do not count; capped at max(30, 2N) calendar nights); `filters <dso>` shows; `clear` removes |
| `hold <dso>` / `hold <dso> off` | keep the planner off a target |
| `moon <dso> any|avoid|dark` | the moon rule |
| `maxhours <dso> N` | a short block a night (monitors) |
| `type <dso> galaxy|nebula` | the type the filter plan reads; this and `filters`, `moon`, `maxhours`, `hold` on a target in tonight's plan re-run the noon decision between noon and the sunset check (the sequence, the filter line and the site's board follow); after the sunset check the change is tomorrow's |
| `reopen <dso> [for N]` | undo auto-stop: back to waiting, auto-stop held off N nights |
| `suggest [N]` | what is worth adding this month |
| `overhead` | what is flying over the roof now (the Spark logs every pass by itself) |
| `panel [off]` | the flat panel's light: read it, or switch it off |
| `drafts`, `approve <dso>`, `reject <dso> [why]` | the publish cards (below) |
| `lightcurve <dso>` | a monitored star's nightly points (runs itself after each night) |
| `parallax <dso>` / `parallax add <star>` / `parallax list` | a parallax star's nightly position against Gaia and the year's fit (runs itself after each night); `add` queues one from `configs/parallax_stars.json` |
| `aavso <dso> [filter]` | the AAVSO WebObs file for a monitor, on the PC under `local/lightcurves/aavso/`; upload it by hand at app.aavso.org/webobs (observer code `aavso.obscode`) |
| `replan` | re-run the noon decision now |
| `update` | pull the release and restart the children (not start_srt itself) |

**Auto-stop** retires a target (`converged`) when both its convergence
curve is flat and the advisor's frame goals are met, or when it has shot
twice its goals' worth of frames (the cap: the reason starts "cap:" and
you get one low-priority push); a light-curve monitor when it can draw
its curve. The noon chat lists them. `reopen` is the undo.

**Publishing.** When a converged target's final render passes its quality
check, a card appears in the chat: the picture, the entry's text, who wrote
it, and the auto-publish date. `approve <dso>` publishes it on the Spark's
next 15-minute poll and announces to subscribers; `reject <dso> why` drops
it. Silence publishes after `publish.auto_approve_days` once
`publish.gate` is `live`. The entry's text is written by the model on the
Spark (docs/ARTICLE_PROSE_PLAN.md); the card lists the claims it made from
general knowledge and what its reviewer (a second, different model; the
card names it) still objected to: read those before `approve`. A card marked "facts only" was written with no model answering
(Ollama down or the model not pulled): `scripts/article_prose.py write <dso>
--announce` on the Spark tries again and re-cards it.

## 5. Hands on the hardware

- **Closing the roof by hand:** power the roof motor plug (`status` names it)
  only when the scope is parked; the gate opener has a manual release.
  Never move the roof with the scope unparked, never move the scope with
  the roof closed. The conductor enforces both for software; you are the
  only guard for your own hands.
- **Cold start of the PC:** scripts/start_srt.bat (the logon task) fetches
  the release branch, waits for Pegasus Unity, and starts start_srt with the
  checkout's own `.venv\Scripts\python.exe`; start_srt runs the chat, the
  scheduler and the conductor and relaunches any that die. The batch file
  ends with start_srt's exit code and pushes when it is not a clean stop.
- **Rolling back:** `git push origin <good sha>:release` from any clone, then
  `update` in the chat. CI fast-forwards release only when the tests pass,
  so release is always a commit that was green.
- **N.I.N.A sequences** are generated from the template named in
  `cfg["nina"]["sequence_input"]`; edit the template, never the generated
  file. `sequence <dso>` writes one by hand.

## 6. When the chat does not answer

Every report goes out through the chat, so a dead chat is silent. The 12:30
and 10:00 watchdogs push directly. On the PC: Task Manager, end `python`
processes of start_srt, run scripts/start_srt.bat. Then `status` in the chat.
Ending start_srt in Task Manager counts as a death, so expect the push below
once; Ctrl+C in its window does not.

**When start_srt itself dies** (`Iris: start_srt exited with code N`), the
push carries the cause when it is an import, and local/start_srt_boot.log on
the PC has the whole traceback. A missing or refused package is the
environment, not the code. In the checkout on the PC:

```
uv pip install -r requirements.txt
.venv\Scripts\python.exe -c "from scripts import boot_alert; print(boot_alert.probe())"
scripts\start_srt.bat
```

The second line prints `(True, '')` when the launcher's imports load. If
`.venv` is gone altogether, `uv venv --python 3.13` first. Never use
`uv run` in this checkout: it syncs `.venv` to uv.lock, which holds a quarter
of what requirements.txt installs, and on 2026-12-10 it rebuilt the
environment at boot and the day's noon plan never ran. requirements.txt is
the list; CI resolves it for the PC on every push, so a pin that cannot be
installed turns the build red.

## 7. The flags that change behaviour (configs/config_public.py)

| Key | Values | What it does |
|---|---|---|
| `planner.auto_stop` | `off` / `shadow` / `live` | list finished targets at noon / retire them |
| `planner.auto_stop_cap` | multiple, 2.0 | retire a target that has shot this many times its frame goals; 0 = never |
| `nina.filter_advisor` | `off` / `shadow` / `default` | show the advised filter ratio / use it |
| `publish.final_mode` | `off` / `shadow` | render a converged target's final |
| `publish.gate` | `off` / `shadow` / `live` | cards and decisions / publish on approve or timer |
| `publish.auto_approve_days` | days | silence publishes after this (gate live) |
| `publish.auto_crop` | `off` / `shadow` | a cropped view written and pushed beside every morning composite (stacking/auto_crop) |
| `alerts.enabled` | bool | the bell |
| `conductor.drives_checks` | bool | the conductor makes the noon and sunset decisions (on) |

A flag change needs `update` (the children re-read the config at start).

## 8. Where things are

| | PC (Windows, `iriso`) | Spark (Linux, `taylor`) |
|---|---|---|
| repo | C:\Users\iriso\Documents\development\srt | /home/taylor/Documents/srt |
| frames | C:\Users\iriso\Documents\N.I.N.A\Targets | /home/taylor/Desktop/Targets (synced at 06:30) |
| queue | local/my_instructions.json | the 11:40 mirror under ~/Desktop/iris_state/live/local/ |
| journal | local/journal/<date>.jsonl | (mirrored) |
| logs | iris.log | /tmp/morning_trigger.log, local/spark_render/morning.log, /tmp/publish_poll.log |
| site checkout | Documents\development\taylorhogan.github.io | ~/Documents/development/taylorhogan.github.io |
| scheduled jobs | docs/tasks/README.md (schtasks) | docs/tasks/spark_crontab.txt (cron) |
| calibration sequences | Documents\N.I.N.A\Sequences\flat_sequence.json (nightly flats: broadband trained, narrowband auto-exposure at gain 26/30), darks_and_bias.json (gain 0) and darks_and_bias_gain26.json (hand runs, camera covered); regenerate with scripts/sequence_gain.py after a gain change | (the frames sync over) |
