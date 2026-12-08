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
- Requires bdh-sdk 0.66.0b2 or later.
