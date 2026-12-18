# analyse_firing: a post-firing report and PID verdict (KILN-025)

## Intent

After a firing, read it back from the controller's firing database and say how the PID did and whether its gains need changing. Peter asked for "a script that analyses the firing record and suggests new PID values". Used on the Pi or from the laptop, by Peter, after a firing, to decide whether a second tune is worth a day.

## What the record can and cannot give

A spike on firing 4 (the 400 to 550 C run, tuned gains, tracking within 1 C) fitted a local heating model per 50 C band. The three fits disagreed (heating effect 0.086, 0.016 and 0.109 C/s per unit of power; implied time constants 155, 3700 and 76 minutes). A well-tracked ramp makes power and temperature move together, so a closed-loop record cannot separate the kiln's response from the controller's commands. The tool must therefore not compute gains from a fitted plant model. It reports evidence, and gives numbers only where the data supports them.

## Goals

- Read one firing from `db/firings.db` (`--db PATH --id N`, read-only) or from the controller's `/api/firings/<id>` (`--url`), stdlib only.
- Per 100 C band: tracking error (RMS, worst over, worst under), overshoot at profile corners, mean power used (headroom), share of samples saturated on or off, and a hunting check.
- Infer the gains in force from the record (`p / err` gives kp, `d / ed` gives kd), because `firings.kp/ki/kd` are empty.
- A verdict per band: keep, or change with the reason. New numbers only for clear faults: sustained hunting (the oscillation period and amplitude give a real estimate) or a persistent lag with the elements saturated on. Otherwise name the band and target a proper tune should use.

## Non-goals and anti-goals

- The database holds the controller's display scale, so the tool reads `temp_scale` (the config next to the database, or `/api/config/editor`, or `--scale`) and converts to Celsius; it says which it used.
- No model fitting for gains. No writes to `config.py`, the database or the Pi. No new dependencies.
- It must never present an estimate as a measured value, and every number it prints says what it came from.

## Approaches considered

1. Fit a plant model per band and compute gains by a tuning rule. Rejected: the spike showed it is not identifiable from a closed-loop record.
2. Fit a model, then pick gains by simulating candidates against it. Rejected for the same reason: it inherits the model.
3. Report evidence and flag faults by direct signs (chosen). Honest about what a record can show; the numbers it does give (tracking, headroom, inferred gains, oscillation period) are measurements.

## Constraints

Single file `tools/analyse_firing.py`, tests in `Test/test_analyse_firing.py` (synthetic records built in the test, one real-data test on a saved copy of firing 4 if small enough, else skipped when absent). Final check on firing 5 (`plainsman-cone-6-drop-soak`) once it has finished and before the database prunes it.

## Left to the builder

Thresholds for "hunting", "saturated" and "persistent lag" (mark them as the builder's calls, with the reason), the report layout, and band edges at corners.
