# Changelog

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
- Requires bdh-sdk 0.66.0b2 or later.
