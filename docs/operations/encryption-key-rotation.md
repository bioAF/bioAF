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

## Keys that recovery backups still need

Rotating the live database does not rewrite existing dumps. Each recovery backup's manifest records fingerprints of
the keys in use when it was made. Keep every retired key that a retained backup still needs, stored with that
backup's records; restoring such a dump needs a keyring that includes it.

## What never happens automatically

- `install.sh generate-env --force` replaces every generated secret, the keyring included, by design: it is
  secret regeneration, not rotation, and leaves existing ciphertext unreadable. Never use it to rotate.
- No preparation, start or update generates a key for an installation that has had one. A missing entry stops with
  a message; restore it from your key backup.
