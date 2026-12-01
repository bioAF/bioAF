# Encryption key rotation

bioAF encrypts sensitive database columns with the Fernet keyring in `BIOAF_ENCRYPTION_KEYS`
([ADR-047](../../decisions/ADR-047-data-at-rest-encryption.md)). The first key writes; every key in the list can
read. This runbook replaces the primary key without losing access to existing data.

## Where the keyring lives

- **Authority:** the `BIOAF_ENCRYPTION_KEYS` line in the host's `docker/.env` (the last such line wins, as in
  Compose). Back it up separately from the database dumps: losing it makes the encrypted columns unrecoverable.
- **What the services read:** `backend-init` re-reads `docker/.env` on every preparation and publishes a read-only
  copy (the `bioaf-keys` volume, `encryption-keys`, root-owned, group 65532, mode 0440). The API, the notebook
  gateway and one-off backend commands read it through `BIOAF_ENCRYPTION_KEYS_FILE`; they never see `docker/.env`.
- **Precedence:** when `BIOAF_ENCRYPTION_KEYS_FILE` is set, that file is the only key source. A different
  `BIOAF_ENCRYPTION_KEYS` in the environment is ignored with a warning that names no key; an unreadable, empty or
  malformed file stops the process before it serves. Without the file setting (a container run by hand),
  `BIOAF_ENCRYPTION_KEYS` in the environment is used.
- **Caching:** each process loads the keyring once, at startup. Editing `docker/.env` changes nothing until the
  keyring is prepared again and the API and gateway are recreated. `./bioaf rotate-encryption-keys` and
  `./bioaf activate-encryption-keys` do both.

## Rotate

1. Generate a key (no third-party package needed):
   `python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())"`
2. In `docker/.env`, put the new key first and keep every existing key after it:
   `BIOAF_ENCRYPTION_KEYS=<new>,<current>,<older readers...>`. Back up the new value.
3. Run `./bioaf rotate-encryption-keys --dry-run` to see what would be re-encrypted. It projects the keyring and
   rewrites no rows; the running services adopt the projection the next time they are recreated.
4. Run `./bioaf rotate-encryption-keys`. Under the deployment lock it:
   - prepares the keyring (a missing or invalid entry stops here and keeps the previous projection);
   - refuses while Work Nodes launched before durable credentials may still need the running backend;
   - recreates the API and the notebook gateway, so no process with the old writer keeps running;
   - re-encrypts every sensitive column under the new primary in a fresh non-root one-off container, in one
     transaction. A failure commits nothing and is safe to retry; no key is retired.
5. Verify the application works (sign in, open a page that uses a stored secret such as SMTP or Slack settings).
6. Retire old readers only when nothing needs them: remove them from `docker/.env`, then run
   `./bioaf activate-encryption-keys` (prepare and recreate again).

## Recover from a published key

A key published with bioAF's development or test files (for example the key in `docker/docker-compose.dev.yml`)
protects nothing. Outside `BIOAF_ENVIRONMENT=development` the settings check refuses a keyring holding one in any
position, so the API, gateway, backend-init and `./bioaf rotate-encryption-keys` stop with a message naming the
keyring entry. Ordinary rotation cannot repair it: its activation step is refused before it re-encrypts. Do not
delete the published key, regenerate secrets or set `BIOAF_ENVIRONMENT=development`: data encrypted under the key
would become unreadable or stay exposed.

Run `./bioaf recover-encryption-keys` from the checkout of a release that includes it. If an update refused the
keyring, run it as the update left things: the checkout is at the new release while `docker/.env` still pins the
installed one. Recovery runs in the checked-out release's backend images (pulled if missing) and first checks that
they support recovery; older images stop it before anything changes. It works offline, under the deployment lock:

1. Refuses while Work Nodes launched before durable credentials may still need the running backend (as rotation does).
2. Records the recovery in `host-state/key-recovery-in-progress` and stops the API and the notebook gateway. They
   stay stopped until the last step succeeds, and `./bioaf start` and `./bioaf restart` refuse while the record exists.
3. Writes a database backup (`backups/bioaf_<time>_before_key_recovery.sql.gz`).
4. Saves the keyring as it was to `backups/bioaf_encryption_keyring_<time>.env` (mode 0600) and, if the primary is
   published, appends a new `BIOAF_ENCRYPTION_KEYS` line to `docker/.env` with a fresh primary first and every
   existing key kept as a reader. The earlier line stays in the file for history; the last line is the keyring.
5. Projects that keyring through backend-init's `recovery-prepare`, whose check allows published readers only under
   an unpublished primary.
6. Re-encrypts every encrypted column the models declare, and the sensitive platform settings, under the new
   primary: a dry run, then the single-transaction rewrite. A column the installed schema does not have yet holds
   no data and is skipped.
7. Verifies that every encrypted value opens with the unpublished keys alone. Nothing is retired otherwise.
8. Appends a line without the published readers and prepares the keyring with the ordinary strict check in the
   recovery release, then with the installed release's own backend-init when it differs.
9. Recreates the API and gateway on the installed release, waits for the API to report ready, and removes the record.

Any failure stops the API and gateway again and keeps the record and every key still needed in `docker/.env`. Fix
the cause and run the command again: it repeats the safe steps, or, once the published readers were retired, resumes
at step 8. If the strict check refuses after retirement, the usual cause is a published signing key: set a new
`SECRET_KEY` in `docker/.env` (`openssl rand -hex 32`; every user is signed out), then run the command again. After
recovering an installation whose update was refused, run `./bioaf update <version>` again. Keep the saved keyring
file with the database backups taken before recovery: they can only be restored with those keys.

`./bioaf start`, `stop` and `restart` take the same deployment lock, so none of them runs during an update, build,
setup or recovery. `stop` still works on a host without a usable python3.

## Keys that recovery backups still need

Rotating the live database does not rewrite existing dumps. Each recovery backup's manifest records fingerprints of
the keys in use when it was made. Keep every retired key that a retained backup still needs, stored with that
backup's records; restoring such a dump needs a keyring that includes it.

## What never happens automatically

- `install.sh generate-env --force` replaces every generated secret, the keyring included, by design: it is
  secret regeneration, not rotation, and leaves existing ciphertext unreadable. Never use it to rotate.
- No preparation, start or update generates a key for an installation that has had one. A missing entry stops with
  a message; restore it from your key backup.
