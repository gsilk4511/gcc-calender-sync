# Two-way calendar sync

The original `/api/weeks` endpoint, widget exports and `X-Bridge-Key` stay unchanged. The new `/sync/` operator dashboard is separate and opt-in. It can combine any two **configured, writable** calendar connections from Outlook/Microsoft 365, Google Calendar, and HTTPS CalDAV, including two calendars on the same platform. An ICS subscription is read-only and cannot be a two-way endpoint. Helcim’s existing feed is not a sync endpoint.

## Deploy a pilot

1. Extract this folder beside your existing deployment and back up your Compose and private `.env`. Keep your existing base Compose variant, network, ports, and bridge environment values. Copy `calendars.example.json` to `sync-config/calendars.json`. Keep only the two pilot connections you are setting up; add more when needed. Configuration contains calendar identifiers and **names of credential environment variables**, never the credential values.
2. Set `SYNC_UI_PASSWORD` (minimum 16 characters), `SYNC_SESSION_KEY` (minimum 32 characters, e.g. `openssl rand -hex 32`), and the applicable provider secrets in `.env`, with file permissions of 0600. Use a different password and session key from the widget’s API key. Keep the GUI behind HTTPS on your trusted network or VPN. Its cookie requires HTTPS by default. `SYNC_INSECURE_LOCAL_HTTP=1` is only for an isolated local test, never a public or shared deployment.
3. Build and launch the same bridge, with the optional override. Use the same project name and base file as the existing deployment to keep its network and identity:
   ```sh
   docker compose -f compose.yaml -f compose.sync.yaml up -d --build gcc-calendar-bridge
   ```
   If the original deployment uses `compose.yaml.unraid`, substitute it for `compose.yaml`. The override adds a private config mount and a persistent SQLite volume, not a new published port. Portainer users can use a Compose project with a build context and both files; do not paste the example credentials into a public repository. If your existing egress network is required to reach a private CalDAV host, explicitly give the worker the same approved route when enabling it.
4. Open `https://YOUR-PRIVATE-HOST/sync/` and sign in. Choose two calendars, create a pair, click **Preview changes**, and refresh when the background job finishes. Review the list and apply it. Repeat with a test appointment created on each side and then edit a copy from each calendar. Confirm the old dashboard still loads.
5. Optional: start the separate polling worker and enable unattended writes for that pair in the GUI **only after** a manual sync. Default interval: five minutes. Pause the pair in the GUI to stop subsequent automated runs; pausing does not roll back or interrupt a run that already started.
   ```sh
   docker compose -f compose.yaml -f compose.sync.yaml --profile sync-worker up -d
   ```

## Get access to the calendars

| Platform | Operator setup |
| --- | --- |
| Microsoft 365 / Outlook | Configure an Entra app for Graph calendar writes. Prefer a separate app for writes and an Exchange Online **Application Calendars.ReadWrite** RBAC assignment scoped to the intended mailbox(es); avoid an additional tenant-wide Entra grant, since the permissions are additive. Scope is by **mailbox**, not by calendar. Prefer a dedicated calendar mailbox and test both included and excluded mailboxes before production. Find the owner’s exact calendar ID via `GET /users/{owner}/calendars` using authorized credentials, not a recipient’s shared-calendar view. Keep the existing read-only bridge app unchanged. The two zone settings must describe the same zone for consistent all-day dates. |
| Google Calendar | Configure Google OAuth, obtain offline consent from a user with edit access to the chosen calendar using the `https://www.googleapis.com/auth/calendar.events` scope, and store the refresh token in the named environment variable. Use that OAuth client’s ID/secret and the exact calendar ID from Google Calendar’s settings, not the alias `primary`. Token issuance/consent is outside the app; OAuth clients in Google’s Testing mode may issue short-lived refresh tokens. |
| CalDAV | Use the final HTTPS URL for a single writable **calendar collection** (not an ICS link or the generic server homepage), the calendar account name, and an app password where required. The server must support CalDAV calendar-query REPORT and conditional PUT. A provider that needs OAuth-only CalDAV is not supported by the basic-auth adapter. Use the canonical final collection URL; redirects are refused. |

## What will sync, and what won’t

- **Syncs:** New and edited one-off appointments without attendees, including all-day dates, title, start/end and location. Each calendar may be in only one active configured pair, including paused pairs, to prevent loops. Keep the same connection IDs and preserve the SQLite volume across updates.
- **Skips:** Private or confidential appointments as flagged by the provider, cancellations, invites/meetings, video conferences and recurring series. Notes, reminders, attachments and guest lists are not copied. Only connect calendars whose appointment titles and locations are appropriate to share with each other.
- **Doesn't delete:** A missing, moved outside the window, or newly ineligible linked event is held. Nothing is deleted or automatically restored. Handle changes to both calendars deliberately. An exact, unique match on both sides may appear as Record link in the manual preview and requires approval; a similar or ambiguous match is held. To resolve a two-sided edit, make both events match in their calendar apps, then preview again.
- **Checks before writing:** A manual change list expires after ten minutes and is rescanned before apply. If a calendar changed, preview again. The app keeps durable links and pending-create IDs to prevent duplicate copies. If a Microsoft create cannot be verified, it is held instead of automatically retried. Graph checks the current event immediately before a write; do not treat this as a guarantee against all simultaneous Outlook edits.
- **Bounds:** Default window is seven days back and 90 days forward, using UTC day boundaries. Large write batches (over 100 manual or 25 automatic) stop; narrow the window for a staged rollout. Sync spans two independent systems, so a provider outage can leave a partially applied run. Check the status and preview again before relying on the calendars.
- **Data:** The SQLite volume keeps event IDs, hashes, pairing and run state; protect and back it up. The GUI preview can show appointment titles to signed-in operators. Do not share it publicly. No external invitations are intentionally sent. Test with non-production calendars first.

References: [Microsoft Graph create event](https://learn.microsoft.com/en-us/graph/api/calendar-post-events?view=graph-rest-1.0), [Exchange application RBAC](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac), [Google Calendar create events](https://developers.google.com/workspace/calendar/api/guides/create-events), [Google resource versions](https://developers.google.com/workspace/calendar/api/guides/version-resources), and [CalDAV RFC](https://www.rfc-editor.org/rfc/rfc4791.html).

## Registry build

GitHub Actions tests the code and publishes a Linux amd64 Docker image to GitHub Container Registry on pushes to `main`. The image is tagged `main` and `sha-<commit>`. The workflow uses the repository's automatically provided GitHub token; application credentials are not part of the build. If the package is private, Portainer needs registry credentials or the package owner can explicitly make it public in GitHub. The existing Compose examples build locally; to use the registry build instead, configure both the web app and optional worker to use the same published image and remove the web app's local `build:` setting.
