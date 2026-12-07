# GCC Syncro Outlook → Homarr weekly calendar

**New, optional:** See [Two-way calendar sync](TWO-WAY-SYNC.md) to link two or three writable Outlook, Google or CalDAV calendars through the private dashboard. The feed below is still read-only and unchanged.

The legacy feed is a read-only, Monday–Friday Outlook calendar widget. Uses one small Docker container on Unraid and Microsoft's app-only Graph API. The container renews tokens, reads **only** the calendar called `Syncro` from the **calendar owner's** mailbox, and returns five Monday–Friday week groups. The Homarr widget shows those five weeks via its Week selector. No incoming internet ports are needed.

## 1. Register the Microsoft Entra application

1. Visit https://entra.microsoft.com → **Applications → App registrations → New registration**.
2. Register **GCC Homarr Syncro Calendar**, single-tenant.
3. Record **Directory (tenant) ID** and **Application (client) ID**.
4. Under **API permissions**, add **Microsoft Graph → Application permissions → `Calendars.ReadBasic`** (read-only basic event details); grant tenant admin consent. This requires an administrator. If Graph returns insufficient detail, confirm permissions before granting anything broader.
5. Under **Certificates & secrets**, create a client secret and copy **Value** (not Secret ID). Store it privately. Prefer a certificate in a hardened deployment.
6. **Security:** An unscoped Graph application calendar permission can grant read access to multiple tenant mailboxes. Configure **Exchange Online RBAC for Applications** (or appropriate supported application scoping) to restrict the app to `calendar-owner@example.com`. Verify the scope with your Exchange administrator before using production credentials. The bridge only requests the named calendar but application permissions themselves must be scoped separately.

## 2. Deploy to Unraid

1. Copy this entire directory into `/mnt/user/appdata/gcc-syncro-calendar/` on Unraid (you can unzip there).
2. Copy `.env.example` to `.env` and fill in tenant ID, client ID, client secret, and a strong random `BRIDGE_API_KEY` (e.g. `openssl rand -hex 32`). Set `CALENDAR_OWNER` to your calendar owner’s email (replace `calendar-owner@example.com`), `CALENDAR_NAME=Syncro`.
3. In Unraid terminal verify `docker network ls` contains network `proxy`. If not: `docker network create proxy`. **Attach Homarr to the same `proxy` network** while preserving its existing connectivity; `docker network connect proxy <your-homarr-container-name>` is a quick test, but make the network persistent in its Unraid template or Compose configuration.
4. In the directory, run `docker compose -f compose.yaml.unraid up -d --build`.
5. Check `docker logs --tail 60 gcc-calendar-bridge`.

The Unraid Compose variant does **not publish any ports** to the host and exposes nothing through NPM or Cloudflare. It uses the `proxy` Docker network to allow Homarr to reach the service by the container name `gcc-calendar-bridge`.

## 3. Configure Homarr Custom Widgets v2

1. Management → Custom Widgets → Import `homarr-syncro-weekly-calendar.json`.
2. Open the widget's **API Sources** editor and change HTTP source `default` authentication from **none** to **API Key (Header)**, using header name **`X-Bridge-Key`**. Set its credential to the same `BRIDGE_API_KEY` from `.env`. This is a *widget source credential*, never put the key in the JSX or exported JSON. Save the source definition.
3. **Actions → Configure Sources**: ensure Base URL `http://gcc-calendar-bridge:8765`, set the encrypted header credential and save. In older/newer Homarr releases the Source auth settings may appear in a different editor.
4. Workbench → Test the `weekly` GET request. Expected result: `calendar`, `timezone`, `weeks` array (five entries). Then Preview and Save.
5. Add a **Custom API** widget to a private dashboard and select the new definition. Configure a 60-second refresh interval; resize to at least five columns wide.

If import says `sources.default` invalid, first set source type HTTP and Base URL using the editor. The manifest intentionally omits the authentication block because Homarr's source credentials are managed in the editor rather than exported. Do not disable the bridge's authentication just to bypass the error.

## 4. Test using Docker (without publishing ports)

From the Unraid directory with `.env` populated, to test within the shared network:

```bash
docker run --rm --network proxy curlimages/curl:latest -i \
  -H 'X-Bridge-Key: YOUR_BRIDGE_API_KEY' \
  http://gcc-calendar-bridge:8765/api/weeks
```

Do **not** paste secret-bearing terminal output or `.env` into ChatGPT. If you get:
- **401**: Homarr or curl isn't sending the correct `X-Bridge-Key`.
- **502**: Check container logs. Usually app registration, Graph permissions/consent, mailbox scoping, or inability to locate calendar named `Syncro` in owner's mailbox.
- **Connection refused / DNS**: Homarr and bridge aren't on the same Docker network.
- **Empty appointments**: Verify the actual owner mailbox and `Syncro` calendar name. Calendar IDs from shared recipient views are not necessarily the same as owner Graph IDs; don't paste the shared calendar ID into `CALENDAR_ID`.

## Notes

- Five selectable weeks: two previous, current, and two upcoming, Monday–Friday.
- Times are converted to America/New_York, including DST transitions.
- Private/confidential event subjects are hidden in the bridge response.
- Recurring instances come from Graph's `calendarView` API and are paginated.
- All events for the day are displayed, even outside working hours. Time filtering can be added later.
- Calendar updates are cached for 55 seconds; Homarr can refresh every 60 seconds.
- The built-in Week selector is local to the widget, not a server request.
- The returned widget source needs an API-key-header credential to work. No Microsoft client secret is included in the JSON.
- This integration is not yet tested against your tenant or running Homarr instance.


## Reuse a calendar

You can configure one calendar in multiple syncs with different destinations, for example Work ↔ Calendar A and Work ↔ Calendar B. Appointments created on Work can sync to both destinations. Appointments copied onto Work by a sync are not sent on to another sync. Use a single three-calendar group if originals from every member should reach both others. Two separate syncs cannot contain the same two calendar endpoints, even if one is a three-calendar group.


## Outlook meetings and recurring events

Enable **Copy occurrences and meetings without invitations** in a pair or group. Outlook recurring occurrences and exceptions within the sync window are individual copies, not a new recurring series. A copy is a standalone appointment with the configured title/location or Busy-only policy; it has no guest list, invitation, meeting body or conferencing link. Originals can be edited in Outlook, not through a copy. Private, cancelled and declined events are excluded. BCI Ops still requires a supported timed appointment and does not accept all-day events. No existing group opts in automatically.
