## Context

See `specs/work-tray-app-design.md` for the full design. The app is a supervisor: the container
stack stays up independently of it; only the host-side children (proxy, token refresher) belong
to the app.

## Decisions

- Swift/AppKit menu-bar app, SwiftPM, pure logic in `ZebraWorkCore` (unit-tested), single login
  item via `SMAppService`; no separate launchd jobs.
- Host proxy is stdlib Python run by the system `python3`; token refresher stays `bedrock_token.py`
  (needs `uv`), run every 30 min and right after a login.
- Images come from the registry (`upgrade --image`); no build on the Mac.
- `zebra-work.sh status --json` is the only interface between app and stack.

## Risks

Registry auth and reachability from the work network; signing/notarisation; app crash stops the
proxy (the app restarts children; the stack is unaffected); `uv` first-run download.
