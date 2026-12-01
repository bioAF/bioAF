### Security

- Refuse published credentials outside development. The API, notebook gateway, backend-init, the settings check,
  schema upgrades and key rotation now stop with a configuration error (exit 78) when the signing key or any
  encryption keyring entry is a value published with bioAF's development, test or integration files. They also
  refuse a short or placeholder signing key and a missing or malformed keyring. Only `BIOAF_ENVIRONMENT=development`
  (exactly) accepts the published development values. Error messages name the setting and keyring position, never
  a value.
- Refuse `BIOAF_USE_SECRET_MANAGER=true` outside development. The supported installation reads its signing key from
  `docker/.env`.
- Add `./bioaf recover-encryption-keys` to replace a published encryption key without losing data. It runs offline
  in the checked-out release's images, so it also works after an update was refused for a published key: it then
  completes that update instead of restarting the older release. It backs
  up the database and the keyring, re-encrypts every encrypted value under a new key, and checks that each one opens
  without a published key before retiring any. It starts services only after the strict check passes. If it fails
  or is interrupted, it stops the backend again, and rerunning the command resumes where it left off.
- Re-encryption now covers every encrypted column, including LLM provider keys, literature source keys and webhook
  secrets.

### Operations

- `./bioaf start`, `stop` and `restart` now refuse to run during an update, build, setup or key recovery instead of
  running alongside it. `stop` still works on a host without a usable python3. `start` and `restart` refuse while a
  key recovery is unfinished.
- Retire `python -m app.cli.create_admin`; create the first administrator with `./bioaf setup`.
- A refusal of a bad signing key or keyring no longer suggests `install.sh generate-env --force`, which would make
  stored secrets unreadable.
