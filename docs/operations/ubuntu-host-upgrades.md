# Ubuntu host maintenance and upgrades

bioAF runs on one Ubuntu VM. New installations use Ubuntu 26.04 LTS (amd64). Existing 22.04 and 24.04 servers
keep working and are upgraded in place, from the browser, one LTS at a time (22.04 to 24.04 to 26.04). This
runbook covers what bioAF does on the server, how an administrator sets up and runs maintenance, and how to
recover. No step needs a terminal.

## What runs where

- **On the server:** two host agents. The update agent (`bioaf-update-agent`) applies bioAF releases and
  publishes the server's status. The maintenance agent (`bioaf-host-maintenance`) runs maintenance steps; it
  does not depend on Docker, so it keeps working if Docker fails after an upgrade. It only makes outbound HTTPS
  requests, signs each one with its own key (kept in `host-state/`, never readable by bioAF's containers), and
  runs only commands signed by your maintenance portal.
- **Outside the server:** the maintenance portal and coordinator, created once in your cloud account (GCP:
  a separate recovery project; AWS: a CloudFormation stack). They hold the recovery points and keep working
  when the server, its database or bioAF's sign-in are down. Bookmark the portal address.

## Status and automatic security updates

**Settings > Host Maintenance** shows the server's Ubuntu release, how long Canonical supports it, whether an
upgrade is available, security updates waiting, whether a restart is needed, and the Docker version and image
store. A status older than 12 hours is shown as stale; anything bioAF could not check is shown as unknown, never
as healthy.

bioAF manages automatic security updates unless your organization does:

- Ubuntu installs security updates daily. bioAF turns off automatic reboots and holds back Docker and containerd
  updates (installing them restarts every bioAF container). Pending runtime updates and needed restarts appear on
  the status page with an **Install pending maintenance** action.
- If the server already has its own update settings, bioAF leaves them alone and asks you to choose who manages
  updates. Choosing **Organization** means bioAF writes no update settings and only reports; its own settings files are
  removed if nobody has changed them (a changed file is left as it is). Choosing **bioAF** again writes them back.

bioAF's settings are three files: `/etc/apt/apt.conf.d/52bioaf-auto-upgrades`,
`/etc/apt/apt.conf.d/52bioaf-unattended-upgrades` and `/etc/needrestart/conf.d/50-bioaf.conf`. A file bioAF does
not recognize is never replaced.

## Set up maintenance (once)

1. In **Settings > Host Maintenance**, choose **Set up maintenance**. bioAF shows what will be created and the
   recurring cost categories (snapshot storage, the portal and coordinator services, a key).
2. A cloud administrator approves the setup in the provider's own pages:
   - **AWS:** a prefilled CloudFormation page opens. Check the account and region, acknowledge the IAM
     resources, and create the stack. When it finishes, open the stack's **Outputs** and follow the portal link
     back to bioAF.
   - **GCP:** bioAF's enrollment page asks you to sign in with Google, shows the exact resources and roles, and
     lets you create or choose the recovery project and its billing account. If your project has no Google
     organization, or recovery administrators are outside it, Google requires one guided step to create a sign-in
     client for the portal; the page links to it and checks it for you.
   On GCP, setup ends by checking, permission by permission, that bioAF's own server identities cannot reach the
   recovery project's snapshots, storage, key, secret or coordinator, or act as the maintenance identities. If any
   check fails, setup stops and names it.
3. bioAF gives the server the portal address. The maintenance agent registers with the portal and pins its keys.
4. Sign in to the portal as a recovery administrator. On AWS this is a separate login (email, password and an
   authenticator code); on GCP it is your Google account. At least one recovery administrator is required before
   upgrades are offered.

## Upgrade or install pending maintenance

Start from the portal (or from **Settings > Host Maintenance**, which links to it). Before anything changes:

1. **Checks.** The server's release, architecture, packages, disk space, and any unfinished update or key
   recovery. Anything missing is listed and nothing changes. A release upgrade is not offered when Docker is
   installed from your organization's own package source (a mirror or proxy): bioAF never rewrites that source,
   and an upgrade needs it moved to the new release. Move it yourself, or switch to Docker's public source, first.
2. **Notice and drain.** Signed-in users see that maintenance is about to start. New work cannot start; saving
   and stopping work still works. bioAF waits up to 10 minutes for running work to settle. Running Work Nodes,
   notebooks and pipeline runs are listed with the person who owns them; ask them to save and stop, or stop them
   from the list (each stop saves first; a failed save keeps blocking). If work is still running when time is up,
   maintenance does not start and bioAF returns to normal.
3. **Recovery point.** bioAF backs up the database, records evidence of what it serves (row counts and checksums
   of the lab's core records, that stored secrets decrypt, a storage probe, Work Node reachability, the server's
   SSH host keys and certificate), stops its services, uploads an encrypted bundle of the
   server's keys and settings, makes sure the server's public address survives the stop (GCP: an ephemeral
   address is reserved in place; AWS: without an Elastic IP the operation stops here and bioAF starts again
   unchanged), stops the VM, snapshots every disk, and protects the snapshots (GCP: they live in
   the recovery project; AWS: a 30-day governance lock). Only when every snapshot is complete and protected does
   the VM start again and the upgrade continue. Otherwise bioAF starts again unchanged.
4. **Upgrade.** The current release is brought up to date, then Ubuntu's release upgrader runs without
   prompts, keeping changed configuration files. The server reboots.
5. **Validation.** Before bioAF serves again: the expected Ubuntu release, healthy packages, Docker running with
   the same image store and data directory, bioAF's images present, then bioAF starts, its health checks pass, and
   the evidence recorded before maintenance matches (and nginx serves the same certificate). If anything differs,
   bioAF is stopped again and new work stays closed.
6. From 22.04 the same operation then takes a fresh recovery point and upgrades to 26.04.
7. **Finish.** Paused timers and the update agent restart, new work is allowed again, and the status refreshes.

Expect the server to be unavailable for the recovery point and each upgrade stage. Browser closure does not stop
or restart anything.

## If something goes wrong

The portal shows the step that failed and only the actions that are safe:

- **Before anything changed** (checks, drain, recovery point): bioAF returns to normal on its own.
- **After the operating system may have changed:** bioAF stays stopped (it never serves from a half-upgraded
  server) and new work stays closed. **Resume** retries validation where that is safe. **Restore** puts a recovery
  point back.
- **The upgrade paused with a question or made no progress for 45 minutes:** it was left running, never killed.
  Restore, or contact support.
- **The server did not come back within 20 minutes:** Restore.

### Restore

Restore needs a separate confirmation: bioAF's database and server settings go back to the chosen recovery point
(object-store research data is not rolled back). The coordinator stops the VM, creates disks from the recovery
point and attaches them to the same VM with the same names, so the address, identity and permissions stay the
same. The replaced disks are kept for investigation; delete them yourself when you no longer need them. Before new
work is allowed again, the restored server passes the same validation as an upgrade, including the evidence
comparison. If the coordinator stops before an operation finishes, the portal says so and offers **Resume** (it
continues where it stopped) or **Restore**.

## Retention and cost

The newest recovery point is always kept. Older ones are kept for at least 30 days after a newer one exists, and
while any failed or restoring operation uses them; the coordinator then deletes them. Cleanup never runs while any
maintenance operation is open, and a point it has started deleting is no longer offered for Restore. Snapshots, the portal, the
coordinator and the key appear as cost categories; where billing data is not available the amount is shown as
unavailable.

## For engineers

These run on the server only through the agents; no user types them.

| Command | What it does |
| --- | --- |
| `./bioaf host-os status [--json]` | Read-only status (no APT lock, no prompts, bounded) |
| `./bioaf host-os policy-reconcile [--best-effort]` | bioAF's update settings, when bioAF owns them |
| `./bioaf host-os step <name> <operation> ...` | One fixed maintenance step (preflight, begin, close-admission, readiness, refuse, quiesce, bundle, prereq, upgrade, apply-pending, validate, advance, finish, restored) |

- The journal `host-state/os-upgrade.json` survives reboots. While it is open, `start`, `restart`, `setup`,
  `update` and `build` refuse (an update refuses as busy, so the update agent keeps the request); `stop` and
  `status` still work. Only the maintenance operation's own ID may start services.
- Upgrade logs: `host-only/maintenance/upgrade-<operation>-<stage>.log` and `/var/log/dist-upgrade/`.
- The backend closes admission with `python -m app.cli.host_maintenance admission-close <operation>` and
  publishes readiness to `update-status/host-maintenance-readiness.json` while it is closed.
- Recovery bundles: `host-state/maintenance/bundles/`, encrypt-then-MAC (AES-256-CTR, HMAC-SHA256) with both keys
  wrapped by RSA-OAEP-SHA256 to the portal's KMS key; the server never holds the decryption key.
