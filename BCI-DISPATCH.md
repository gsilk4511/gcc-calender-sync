# BCI Ops dispatch pilot

The BCI calendar screen and the original Helcim feed stay separate. Use BCI Ops 0.10.41 or later with [its private calendar listener](https://github.com/gsilk4511/bci-ops/blob/main/docs/calendar-sync.md). This first release is a pilot for eligible **one-off, attendee-free, timed events**, using minute-aligned hours on one Eastern calendar day. Recurring events, meetings with attendees, private events, all-day entries, and cross-midnight visits are not imported.

## Portainer and connection

1. Keep both stacks separate. Attach the BCI app and both bridge services (if running the worker) to the same dedicated private Docker network. Keep the existing networks, published web ports, BCI data, and bridge data volume **and** saved encryption key. Stop the worker while upgrading both bridge services.
2. In the bridge web and worker services set:
   ```dotenv
   SYNC_BCI_ORIGIN=http://bci-calendar:3110
   SYNC_BCI_PRIVATE_HTTP=1
   ```
   Replace the alias and port with the actual private BCI listener. HTTP is only intended for a trusted isolated Docker network; do not expose this port to the LAN or your public Cloudflare hostname. For a private HTTPS origin, use its explicit port and leave the HTTP opt-in unset. The GUI cannot send the token to an arbitrary host.
3. Open `/sync/` → **Connections** → **BCI Ops (private)**. Enter the configured BCI connection ID and the **original** token; the server uses its digest. Test read access. Use HTTPS for credential entry as described in [the setup guide](TWO-WAY-SYNC.md).
4. Create a dedicated three-calendar group. Choose the authorized **Outlook dispatch calendar first**, the **visibility calendar second**, and **BCI Ops third**. Use the defaults for event detail policies. The second calendar receives only Busy blocks by default. Keep the default if its audience should not see titles or should not edit BCI. Only authorized dispatchers should have edit access to a calendar that can write to BCI. Do not reuse a calendar already in another group.

## Optional: all three calendars share titles and locations
In **Group settings → How the second calendar participates**, choose **All three calendars send and receive titles and locations**. Leave the three copy policies set to **Title and location**. Enable this only when both calendar audiences should see the details and their editors may create and reschedule bookings. Saving pauses automatic sync; review and apply a new preview. Existing verified Busy placeholders can become detailed without creating new copies. Copies remain linked to their original, and private, recurring, all-day, and meeting events stay excluded. The second calendar does not receive the crew list in the body. Reverting to Busy-only stops sync of second-calendar originals without deleting their existing linked copies, and eligible managed copies on the second calendar can be masked on review.

New events are linked to BCI and the dispatch calendar first. A subsequent preview completes the remaining copy. For a BCI booking, the allowed BCI scope still applies. BCI Ops 0.10.42 or later includes all actor-visible scheduled work-order visits and one-time standalone appointments by default when you enable three-source mode. No ID lists are required. This can include unshared appointments visible to the service account. Existing narrow pilot groups keep their scope; set `BCI_CALENDAR_SYNC_SCOPE=allowlist` in BCI Ops if you want to retain explicit lists even in three-source mode.

## Preview and use

- A standalone Outlook appointment can become a BCI appointment. In a manual preview, open **Review work-order links and Outlook deletions** to select an eligible existing work order instead; preview those selections before applying. The BCI work order's crew, title and site stay authoritative. A subsequent run completes the second-calendar copy after the BCI and dispatch records are linked. Watch **Run history** for held items.
- Use **Move a saved booking** in BCI (or edit the linked event’s time in Outlook). The BCI API changes the original visit after checking existing crew commitments and revisions. Conflicting edits are held.
- An explicit BCI deletion can clear the other managed copies. Outlook deletions need a per-booking confirmation in a fresh preview because an event not found in Outlook can be missing for other reasons. A work-order visit deletion unschedules only that visit, never the work order. Deleting a Busy placeholder does not delete the booking. In three-source mode, deletion of an Outlook appointment that originated on the second calendar also requires per-booking review.
- Dispatch work-order copies include a generated `[BCI Crew] Crew: … [/BCI Crew]` line. Calendar Sync refreshes that line when BCI assignments change. It preserves surrounding notes and does not send invitations; editing the line does not reassign staff. Busy-only copies never get a crew body.
- In **Group settings**, set separate title prefixes and suffixes for each participating source calendar. New Busy blocks use the original calendar’s labels. Outlook originals are imported into BCI without added text so canonical appointment titles stay clean. Existing links are not relabeled.
- Use staging or a narrow allowlist first. Verify a round-trip appointment, cross-day visit move, overlap rejection, crew change, and a confirmed delete. Automatic sync is optional after review and manual apply. If anything is wrong, pause the group and stop the worker. A rollback will not revert calendar writes; keep your pre-upgrade backups.
