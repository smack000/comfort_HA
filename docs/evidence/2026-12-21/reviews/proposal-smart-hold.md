# Proposal: hold a second command until the first one's second application is seen

Based on fable-night2.md section 3.3 and copilot-night2.txt. Jack asks: do you concur?

## The proposal

When Home Assistant has a new setpoint command Y for a unit, and a different setpoint command X
went to the same unit less than about 160 s ago:

1. Hold Y (keep only the newest pending values, as the send queue already does).
2. Read the unit every ~5 s (GET; push missed stale reports in every break-test loss).
3. Send Y as soon as X's delayed second application is seen (Fable's shape: X's heat with the
   pre-X cool, then X's cool ~5 s later), or when a cap of ~100 s after X's send is reached,
   whichever comes first.
4. Keep the existing 180 s settle check and resend (settle.py) as the backstop; it alone covers
   single-command losses such as the Primary Bedroom cool -> heat_cool return.

Basis: with X's second application seen before Y, 0 of 8 lost; without, 11 of 28 (fable-night2.md
3.3). Isolated sends: 0 of 167 lost. Second applications came 20-97 s after a send.

Known weaknesses (please add to these):
- The "seen" group is 8 trials (4 at gap 65, 4 at ~243 s); no 5 s or 20 s trial reached it.
- In 68 of 167 single sends no stale report was visible, so the second application may be
  invisible and only the cap applies.
- The two-step shape comes from commands that change both setpoints; a one-key command may show
  nothing.
- Extra GETs: ~20 per held command.

## Proposed live test (tonight, Austin, SF and L&K, same safety rules as night2)

Baseline 18/24 settled, X = 17/25, Y = 15.5/26.5, three arms randomised, ~10 per arm per unit:
1. Y at a fixed +20 s (known: 5 of 12 lost).
2. Y held until X's second application is seen, cap 100 s.
3. Y at a flat +100 s.
Plus the earlier requests that still apply (gaps 80/100/120/150; swapped baseline/first; X only,
no Y; resend after a real loss; Primary Bedroom mode-return repeats).

## Questions

1. Do you concur with the proposal? If not, what instead?
2. Is the detector in step 3 well defined from the data? Give the exact rule you would use
   (which values, which timing), and how often it would have fired in night2 (k of n, by gap).
3. Is the cap right? What does the data say about 100 s versus 120 or 160?
4. Is the test design enough to decide it, and what would you change? Fit it into one night
   (about 7.5 h of trials) with the other requests, and say what to drop if it does not fit.
5. Also: in the existing data, does any successful pair show X's full values in the 10-31 s
   window after Y and then fix itself? (Decides whether an early resend on that signal is safe.)
