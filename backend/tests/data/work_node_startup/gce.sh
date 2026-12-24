#!/bin/bash
# Log all output for debugging
exec > >(tee -a /var/log/bioaf-startup.log) 2>&1

# 0. Server identity recorded by bioAF at launch
rm -f /etc/ssh/ssh_host_*
(umask 077 && cat > /etc/ssh/bioaf_host_ed25519_key <<'BIOAF_HOST_KEY_EOF'
-----BEGIN OPENSSH PRIVATE KEY-----
fakehost
-----END OPENSSH PRIVATE KEY-----
BIOAF_HOST_KEY_EOF
)
printf '%s\n' 'ssh-ed25519 AAAAhost' > /etc/ssh/bioaf_host_ed25519_key.pub
chown root:root /etc/ssh/bioaf_host_ed25519_key /etc/ssh/bioaf_host_ed25519_key.pub
chmod 600 /etc/ssh/bioaf_host_ed25519_key
chmod 644 /etc/ssh/bioaf_host_ed25519_key.pub
printf 'HostKey /etc/ssh/bioaf_host_ed25519_key\n' > /etc/ssh/sshd_config.d/00-bioaf-host-key.conf
if /usr/sbin/sshd -t; then
  systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || true
else
  echo 'bioAF: sshd configuration failed validation; host identity not applied' >&2
fi

# 1. Create PAM user with session credentials
useradd -m -d /home/scientist -s /bin/bash scientist || true
echo 'scientist:$2b$12$hhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhh' | chpasswd -e

# 1b. Account-scoped SSH login policy (plan 03B); no global password override
rm -f /etc/ssh/sshd_config.d/99-bioaf-password-auth.conf
mkdir -p /etc/bioaf
cat > /etc/ssh/sshd_config.d/00-bioaf-account-policy.conf <<'BIOAF_SSH_POLICY_EOF'
# Managed by bioAF (plan 03B). Account-scoped SSH login policy for this Work Node.
Match User bioaf-sync
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
Match User scientist Address 203.0.113.0/24
    AuthenticationMethods publickey password
    PasswordAuthentication yes
    KbdInteractiveAuthentication no
    PubkeyAuthentication yes
Match User scientist
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PubkeyAuthentication yes
Match all
BIOAF_SSH_POLICY_EOF
chown root:root /etc/ssh/sshd_config.d/00-bioaf-account-policy.conf
chmod 644 /etc/ssh/sshd_config.d/00-bioaf-account-policy.conf
id bioaf-sync >/dev/null 2>&1 || useradd -r -m -s /bin/bash bioaf-sync || true
bioaf_policy=applied
/usr/sbin/sshd -t || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=scientist,addr=192.0.2.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "authenticationmethods publickey" || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=scientist,addr=192.0.2.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "passwordauthentication no" || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=scientist,addr=192.0.2.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "kbdinteractiveauthentication no" || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=scientist,addr=203.0.113.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "passwordauthentication yes" || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=bioaf-sync,addr=198.51.100.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "authenticationmethods publickey" || bioaf_policy=failed
/usr/sbin/sshd -T -C "user=bioaf-sync,addr=198.51.100.1,host=bioaf-check,laddr=127.0.0.1,lport=22" 2>/dev/null | grep -qx "passwordauthentication no" || bioaf_policy=failed
if [ "$bioaf_policy" != applied ]; then
  # The range cannot be enforced as promised: no password login from anywhere for this account.
  cat > /etc/ssh/sshd_config.d/00-bioaf-account-policy.conf <<'BIOAF_SSH_POLICY_EOF'
# Managed by bioAF (plan 03B). Account-scoped SSH login policy for this Work Node.
Match User bioaf-sync
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
Match User scientist Address 127.0.0.1/32
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PubkeyAuthentication yes
Match User scientist
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PubkeyAuthentication yes
Match all
BIOAF_SSH_POLICY_EOF
  bioaf_policy=failed_closed
fi
echo "$bioaf_policy" > /etc/bioaf/ssh-policy-status
systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || true

# 2. SSH keys for GitHub
mkdir -p /home/scientist/.ssh
printf '%s\n' '-----BEGIN RSA PRIVATE KEY-----
MIIfake
-----END RSA PRIVATE KEY-----' > /home/scientist/.ssh/id_rsa
chmod 600 /home/scientist/.ssh/id_rsa
cat > /home/scientist/.ssh/known_hosts <<'BIOAF_KNOWN_HOSTS_EOF'
github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl
github.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=
github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=
BIOAF_KNOWN_HOSTS_EOF
chmod 644 /home/scientist/.ssh/known_hosts
printf '%s\n' 'ssh-rsa AAAAgit scientist@example.org' > /home/scientist/.ssh/id_rsa.pub
chown -R scientist:scientist /home/scientist/.ssh

# 2b. The user's login key
mkdir -p /home/scientist/.ssh
printf '%s\n' 'ssh-rsa AAAAlogin scientist@example.org' > /home/scientist/.ssh/authorized_keys
chmod 700 /home/scientist/.ssh
chmod 600 /home/scientist/.ssh/authorized_keys
chown -R scientist:scientist /home/scientist/.ssh

# 3. Clone GitHub repos
mkdir -p /home/scientist/repos
cd /home/scientist/repos && GIT_SSH_COMMAND='ssh -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/home/scientist/.ssh/known_hosts -o GlobalKnownHostsFile=/dev/null -i /home/scientist/.ssh/id_rsa' git clone 'git@github.com:lab/analysis.git' 'analysis' || echo 'Warning: failed to clone analysis'
cd /home/scientist/repos && GIT_SSH_COMMAND='ssh -o StrictHostKeyChecking=no -i /home/scientist/.ssh/id_rsa' git clone 'ssh://git@git.example.org:2222/lab/tools.git' 'it'\''s tools' || echo 'Warning: failed to clone it'\''s tools'
chown -R scientist:scientist /home/scientist/repos

# 4. Copy input files from GCS
mkdir -p /data
mkdir -p '/data/run 1' && gsutil cp 'gs://bioaf-raw/run 1/a.fastq.gz' '/data/run 1/a.fastq.gz' || echo 'Warning: failed to copy run 1/a.fastq.gz'
mkdir -p /data && sh -c 'u=$1; d=$2; g=${3:-}
case $g in '"'"''"'"'|[0-9]*) ;; *) echo "bioAF: not a generation: $g" >&2; exit 1 ;; esac
case $g in *[!0-9]*) echo "bioAF: not a generation: $g" >&2; exit 1 ;; esac
q=${g:+&generation=$g}
case $u in gs://?*/?*) ;; *) echo "bioAF: not an object URI: $u" >&2; exit 1 ;; esac
r=${u#gs://}; b=${r%%/*}; k=${r#*/}
enc() { printf '"'"'%s'"'"' "$1" | od -An -v -tx1 | tr -d '"'"' \n'"'"' | sed '"'"'s/../%&/g'"'"'; }
ep=$(gcloud config get-value api_endpoint_overrides/storage 2>/dev/null)
url="${ep:-https://storage.googleapis.com/}"; url="${url%/}/storage/v1/b/$(enc "$b")/o/$(enc "$k")"
tok=$(gcloud auth print-access-token) || { echo "bioAF: no storage credentials for $u" >&2; exit 1; }
api() { printf '"'"'header = "Authorization: Bearer %s"\n'"'"' "$tok" | curl -fsS -K - "$@"; }
want=$(api "$url?fields=crc32c$q" | sed -n '"'"'s/.*"crc32c" *: *"\([^"]*\)".*/\1/p'"'"')
[ -n "$want" ] || { echo "bioAF: could not read $u" >&2; exit 1; }
tmp=$(mktemp "${d%/*}/.bioaf-partial.XXXXXX") || exit 1
trap '"'"'rm -f "$tmp"'"'"' EXIT
api -o "$tmp" "$url?alt=media$q" || { echo "bioAF: could not download $u" >&2; exit 1; }
got=$(gcloud storage hash "$(printf '"'"'%s'"'"' "$tmp" | sed '"'"'s/[[*?]/[&]/g'"'"')" --skip-md5 --format='"'"'value(crc32c_hash)'"'"') || exit 1
[ "$got" = "$want" ] || { echo "bioAF: checksum mismatch for $u" >&2; exit 1; }
mv -f "$tmp" "$d" || exit 1
trap - EXIT' sh 'gs://bioaf-raw/b[1].txt' '/data/b[1].txt' || echo 'Warning: failed to copy b[1].txt'
chown -R scientist:scientist /data

# 5. Create output and scratch directories
mkdir -p /outputs /scratch
chown scientist:scientist /outputs /scratch

# 6. Create bioaf-sync user for output sync
useradd -r -m -s /bin/bash bioaf-sync || true
mkdir -p /home/bioaf-sync/.ssh
echo 'ssh-ed25519 AAAAsync bioaf-sync' > /home/bioaf-sync/.ssh/authorized_keys
chmod 700 /home/bioaf-sync/.ssh
chmod 600 /home/bioaf-sync/.ssh/authorized_keys
chown -R bioaf-sync:bioaf-sync /home/bioaf-sync/.ssh
# Allow bioaf-sync to read /outputs/ and run gsutil
usermod -aG root bioaf-sync 2>/dev/null || true

# 6. Install shutdown sync service
cat > /usr/local/bin/bioaf-shutdown-sync.sh << 'SYNCEOF'
#!/bin/bash
if [ -d /outputs ] && [ ! -L /outputs ] && [ "$(ls -A /outputs)" ]; then
  gsutil -h x-goog-meta-bioaf-capture:shutdown -h x-goog-meta-bioaf-capture-session:42 -m rsync -r -e /outputs gs://bioaf-working/sessions/42/outputs/
fi
find -P /home -maxdepth 4 \( -name '*.ipynb' -o -name '*.Rmd' -o -name '*.R' -o -name '*.py' \) -type f -exec sh -c 'for f do gsutil -h x-goog-meta-bioaf-capture:shutdown -h x-goog-meta-bioaf-capture-session:42 cp "$(printf '"'"'%s'"'"' "$f" | sed '"'"'s/[[*?]/[&]/g'"'"')" gs://bioaf-working/sessions/42/scripts/ || exit 1; done' sh {} +
SYNCEOF
chmod +x /usr/local/bin/bioaf-shutdown-sync.sh

cat > /etc/systemd/system/bioaf-shutdown-sync.service << 'SVCEOF'
[Unit]
Description=bioAF output sync on shutdown
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/bioaf-shutdown-sync.sh
TimeoutStartSec=300

[Install]
WantedBy=halt.target reboot.target shutdown.target
SVCEOF
systemctl daemon-reload
systemctl enable bioaf-shutdown-sync.service

# 6. Activate conda environment
echo 'source /opt/conda/etc/profile.d/conda.sh && conda activate bioaf-work' >> /home/scientist/.bashrc

# 7. Generate MOTD
cat > /etc/motd << 'MOTD_EOF'

=== bioAF Work Node ===

  Input data:     /data/                    (copied from GCS at boot)
  Your repos:     /home/scientist/repos/          (cloned from GitHub)
  Output files:   /outputs/                  (synced to GCS on stop)
  Scratch space:  /scratch/                  (LOST on stop)

  Environment:    Bench Env v1.2
  Repos:          analysis, it's tools
  Input files:    2 file(s)

MOTD_EOF

# 8. Heartbeat token (kept for existing clients; the backend reads reports over SSH)
mkdir -p /etc/bioaf
echo 'ttttttttttttttttttttttttttttttttttttttttttt' > /etc/bioaf/token

# 9. Final ownership
chown -R scientist:scientist /home/scientist