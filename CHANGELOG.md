# Changelog

## 0.3.0b3

- Built for SDK 0.67.0b1 and still runs on 0.66 (same floor, bdh-sdk>=0.66.0b3). On 0.67:
  - every report carries sampled_at, the time Gemstone was asked for that state (it stays with
    the cached copy), so a power or brightness change settles as observed from a fresh reading;
  - a play, preview, undo, keep-on, lights-off-tonight, Tonight, Autopilot or schedule change that
    Gemstone took without an error is Confirmed ("Confirmed by Gemstone"); power and brightness
    still wait for the lights;
  - the page stops waiting on confirmed, and a final dispatched reads "Sent" (an outlined pill
    with a tick), never the pending "Sent · Waiting for the lights…" spinner;
  - while appliance control is paused, admins read "Control is paused for maintenance."; guests read
    the SDK's "Control is paused for now. Try again later.".
- The command ticket carries the page's signed visitor id (SDK 0.67 p.ticket(request)); nothing
  changes in the app.
- CI runs against SDK v0.67.0b1 (sdk_ref).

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
