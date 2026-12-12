# Changelog

## 0.3.0

- Stable, on bdh-sdk 0.67.1 (needs 0.67.1 or later; 0.67.0 was published early, before review). Everything from 0.3.0b1 to 0.3.0b7.
- Schedules on a saved design are no longer refused. A design saved without a reference pattern
  was written into Gemstone's timers with `referencePatternId: null`, which the cloud answers with
  400 (as it did for Show on house in 0.3.0b4). Such a design now references itself, as a new
  design does. The test cloud builds every timer body exactly as pygemstone sends it and refuses
  what the real cloud refuses.

## 0.3.0b7

- After Back, "On house" and Now playing show the pattern the lights went back to straight away.
  Gemstone's cloud still reports a change for some seconds after it lands, so the page's next
  reading showed the try (named "Untitled (1)" when the design had auto-saved) for up to ~40 s.
  A confirmed Back is now held like a confirmed play until a reading agrees (or 30 s pass).
  The page reads the lights just before it sends the try (the same cached reading the connector
  saves for Back) and holds only lights read then, so a change made outside since the page's last
  reading is what shows. A light not read then (the reading failed, or a hold kept it out) stays as
  it is after Back until the next reading. Back also updates the page's current light list, not a
  copy replaced by a newer reading.

## 0.3.0b6

- Back after "Show on house" works again. The page asked to undo its try by its own id, but the
  hub gives each command its own id and never passes the page's on, so the lights refused the undo
  ("Not changed") and the design stayed on. The page now undoes each light by the id the hub
  answered for its try. A test now runs Show on house and Back through the real hub.
- When Back is refused or not sent, "On house" and Now playing stay on the design that is still
  on the lights, instead of jumping back to the earlier pattern. Only the lights whose undo
  definitely didn't go keep the design; a light whose undo went keeps its undo result.
- A refused Back now says "Lights not put back · Your design is still on the lights." in grey,
  with no Try again, since trying again can't help. The hub's reason goes to the log. When some
  lights went back and the rest were refused, it names them: "Hot Tub not put back · Your design
  is still on Hot Tub." Red "Not sent · Try again." is only for a light that really wasn't sent.
- The schedule card no longer says "Off for the night" (or "Comes on at …") while a light is on:
  "On now · Schedule is done for tonight" / "On now · Schedule starts at 4:15 PM".
- The real-hub undo test now fails, rather than skips, in the hub job when the hub's test helper
  is missing.

## 0.3.0b5

- "Show on house" works again. A new design went to Gemstone with an empty pattern reference,
  which Gemstone refuses (HTTP 400), so every preview ended "Not confirmed" without changing the
  lights. New designs and solid colours now name themselves as their reference, the body Gemstone
  accepted on the real light. The test cloud now refuses an empty reference the same way.

## 0.3.0b4

Fixes from the live test at Mercer Island (Dec 11).

- Power and brightness now end "observed". Gemstone's cloud reports a change several seconds after
  it takes it. The poll a write triggered read the old state, and the next poll came after the hub
  had stopped looking, so both power changes timed out although the light changed. After a power or
  brightness change is sent, the connector now reads that light every 2 s, without the cache, and
  reports it until a reading shows the change or the hub's observe window ends. The page also stops
  waiting as soon as the change is seen.
- "Show on house": a try whose outcome is unknown is amber "Not confirmed" / "The lights may not have
  changed. Check them, then try again." with no "Try again" button. "Couldn't reach the lights" is now
  only for one that was never sent. On Create the toast sits above "Show on house" instead of over it.
  A write that fails after it may have gone out now logs the vendor's HTTP status, never its text.
- "Now playing" keeps a pattern Gemstone confirmed until a reading agrees with it, or until a reading
  30 s after the confirmation still disagrees (someone changed it since). A late reading of the old
  pattern no longer puts it back.
- One play counts once in Recently played. For 60 s after the hub plays on a light, its readings
  aren't counted as plays from elsewhere, so the old pattern and the new one aren't counted again
  while the cloud catches up.
- A light's photo that won't load (for example, one saved on another hub) shows the built-in drawing
  instead of a broken image.
## 0.3.0b3

- Built for SDK 0.67.0b1 and still runs on 0.66 (same floor, `bdh-sdk>=0.66.0b3`). On 0.67:
  - every report carries `sampled_at`, the time Gemstone was asked for that state (it stays with
    the cached copy), so a power or brightness change settles as observed from a fresh reading;
  - Confirmed needs Gemstone's own acknowledgment of every write the command made: a transaction id
    for a play, preview, undo or Lights off tonight's turn-off, read from Gemstone's raw reply before
    pygemstone turns it into text (its 0.3.0 makes a JSON null id the text "None"; our own client
    subclass answers the checked id, so null, missing, blank or "None" is never an acknowledgment), and a read-back for a schedule edit. Anything less is Accepted, which the hub ends as a final "Sent": a reply without a
    transaction id, a schedule edit that stopped partway, Tonight and Autopilot settings (Gemstone's
    answer to those carries nothing to check), and Keep On and ending Lights off tonight (they change
    only the app's own rules; Gemstone is never asked). Power and brightness still wait for the lights;
  - the Tonight pill: a reading of the lights is the solid green pill; Gemstone's confirmation is an
    outlined green pill with an outlined tick and a second line, "Confirmed by Gemstone Lights" (plus
    the time on the wall), and the hero shows the confirmed pattern at once until a later reading;
    a final "Sent" is a neutral grey pill with an info mark, "Check the lights to be sure.", and moves
    nothing. Autopilot's "Autopilot on" and Create's "The house is back to …" are shown only when
    Gemstone confirmed it for every light; an undo where a light wasn't sent reads red "Not sent" /
    "Try again.", and one a light didn't confirm reads amber "Not confirmed" / "The lights may not
    have changed. Check them, then try again." (never silent); when the design was saved, the second line starts
    "Your design is saved." (after the failure word); after a final "Sent" the toast keeps saying "Sent";
  - leaving Create (or idling out) before "Show on house" has answered waits for that answer, and
    for any live preview still on its way, before putting the house back, so the restore is never
    overtaken and never skipped. Nothing about the house is claimed until a restore's reply says so;
    a preview Gemstone refused changed nothing, so nothing is sent and nothing is said;
  - Tonight's schedule (on and off times) and "Lights stay off tonight" claim nothing until the hub
    answers: the chip and the popover keep the old setting, with a spinner that never resizes the chip
    and the controls disabled. Once the hub says Gemstone took it (dispatched), the spinner stops, the
    chip shows the new setting framed by a neutral "Sent · Lights go off at 9 PM" / "Gemstone doesn't
    confirm schedules. Check the lights at 9 PM." (phones: "Sent" / "Check the lights at 9 PM."; stay
    off and back on name tonight's on time; "tomorrow at" once that time has passed; "at sunset" when
    no on time is known, and back on then reads "Lights come on at sunset"). The spinner takes the
    caret's place right after the chip's label (at least 24 px on the wall); while busy every popover
    control is dimmed alike, the − and + included, and on a phone the popover's "Schedule" heading
    spins too. "Lights stay off tonight" is tonight only, so the chip reads "Off tonight" / "Comes on
    again tomorrow". A later refusal or failure replaces it and puts the chip back
    (red "Not sent" / "Try again.", the paused words, or amber "Not confirmed" / "The schedule may not
    have changed. Check it, then try again." (phones: "Check the schedule, then try again.")); the next schedule
    reading replaces it too. Done is one line ("Lights go off at 9 PM"), no "Confirmed by". The hero
    shows the lights off only for a light Gemstone confirmed or was seen off, as for a play;
  - only the newest change's answer counts: a schedule edit made after an earlier one reached "Sent"
    is never overwritten by the earlier one's later answer (done, refused or superseded), and the same
    holds for a second play, power or brightness tap while the first is out. A change the hub
    superseded (a newer one replaced it, here or elsewhere) is never a success: no toast, no pill, no
    state written; the next reading shows what won;
  - a change that reached only some of the lights is never a success for all of them: a light a newer
    change replaced, next to one that answered, counts as not changed, so Lights off tonight, a play,
    power, brightness or an undo with one light confirmed and the other replaced reads red "Not sent"
    with the partial line ("Changed on House. Couldn’t send to Hot Tub. Try again."; an undo: "Try
    again.") and never "Lights stay off tonight" or "The house is back". Only when every light was
    replaced is the result silent;
  - staying off once tonight's on time has passed says "Check that the lights are off now." (wall and
    phone); before it, the on time as above;
  - result toasts stay from the moment they show: a one-line done 4 s, "Sent" with what to check 8 s,
    "Not confirmed" and "Not sent" 10 s. A tap closes one; while a finger or pointer is on it, it
    stays. Tonight, Create, Autopilot and the Plan tab share one toast timer, so one never cuts
    another's toast short;
  - an Autopilot plan that didn't save says red "Not saved" / "Try again." (or the paused words for
    the role), or amber "Not confirmed" / "The plan may not have saved. Check it, then try again.",
    never the hub's own text;
  - while appliance control is paused, admins read "Control is paused for maintenance."; guests read
    the SDK's "Control is paused for now. Try again later.", on the Tonight pill too.
- The command ticket carries the page's signed visitor id (SDK 0.67 `ap.ticket(request)`); nothing
  changes in the app.
- On SDK 0.66 (the fallback): its CommandResult has no `final`, so a dispatched result the hub has
  already ended is polled until the page's time is up and then reads "Not confirmed. Check the lights"
  instead of "Sent". Nothing is sent twice. 0.66 hubs never return Confirmed.
- Rollout: the hub's visitor-id gate merges only after SDK 0.67.0 final and stable Gemstone and
  PetKit images built on it are installed at both sites.
- CI runs against SDK v0.67.0b2 (`sdk_ref`), so the observed-power tests run there.

## 0.3.0b2

- The background worker survives any error in a poll (for example the hub restarting while the
  app reads its saved account). Before, one such error stopped Gemstone from finding and reporting
  its lights until the app was restarted.

## 0.3.0b1

- Gemstone is now a hub connector (`lights/1` + the `gemstone` extension). Controllers are
  found by the app and connected by an admin in Settings → Connectors.
- Every light change goes through the hub (`register`/`execute`): role, caps and connection
  are checked by the hub. Unconnected lights show dimmed controls and an amber note.
- Credentials are re-read when a command runs; a changed or unreadable account is refused.
- The voice `set_lights` tool answers "use the Gemstone tile" until voice gets hub tickets.
- Legacy until/dark automation rules from 0.2 are dropped once on first read (rules v3).
- The speed control is gone (not in the contract).
- A reconnected controller's state is reported to the hub at once.
- Every reading pass reports each connected controller, so a same-key reconnect is never stale.
- A command is pinned to the account (email) it was checked against; if the account changes
  before the write it fails with "connector changed" and nothing goes through the new account.
- One hub permit buys one vendor write: login and reads happen first, the send-by time is
  checked at the write, and a write whose reply is lost is never retried ("not confirmed").
- The guest off-time cap is kept per controller and applies on every path that turns lights
  on: power, play, preview and undo back to on.
- Undo makes one write per controller (undo to off sends only off).
- A schedule edit checks every light it touches (old and new) before writing; any unconnected
  one refuses the whole edit.
- The page keeps a change pending until the hub answers finally; "Not confirmed" is its own
  outcome. Unconnected lights are dimmed everywhere (chips, cards, Plan and Autopilot picks)
  and never show On or Off. Settings lists each unconnected controller.
- Each command, poll and automation pass runs in one fixed operation: the account it was
  checked against, its own logged-in client and the controllers it checked. Nothing re-reads
  the saved account, a shared client or timer membership mid-way; a poll whose account
  changed drops its results and reports nothing.
- Guest off-time rules are changed under a lock, and the worker clears only the exact rule it
  enforced, so two guests on different lights both keep their deadline.
- A schedule edit that fails part-way says which part ("Changed on House. Hot Tub may not
  have changed."). Only a timer edit may write more than once.
- Command results on Tonight: "Sending…", "Sent · Waiting for the lights…", then the new
  state once seen, or "Not confirmed" (amber) / "Not sent" (red). The switch and pattern stay
  where you put them with a spinner; the hero changes only when the lights are seen to change.
- A change to several lights is sent to all of them first, then confirmed in parallel.
- A guest turning lights on always arms a fresh off-time rule, saved before the lights go on;
  an off that is already due keeps its own rule until it has run, so it can't clear the new one.
- Each light has one lock: every change to it (power, play, preview, undo, brightness, "keep on
  until", schedule timers and the off-time worker) sends its write and arms or clears its rule
  under it. An off clears only the rules it saw, so it can't erase a newer guest off-time.
- Brightness reads whether the light is on, fresh, under that lock: it never turns an off light
  on. A guest's brightness change keeps the light under the guest off-time.
- The saved account is checked once more after the hub's permit and before the write; if it
  changed, nothing is written and the hub settles the command from readings ("Not confirmed").
- Partial results show the worst outcome (red over amber) and say which light did what:
  "Changed on House. Couldn't send to Hot Tub. Try again." Only the lights seen to change take
  the new state.
- The hero names one pattern only when every lit light plays it; otherwise it says "Lights on"
  and lists each light's pattern ("Warm white on House · Blue on Hot Tub").
- Requires bdh-sdk 0.66.0b3 or later.
