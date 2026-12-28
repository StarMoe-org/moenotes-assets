#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
  printf '%s\n' 'Run this installer as root.' >&2
  exit 1
fi
if [ "$#" -ne 1 ]; then
  printf 'Usage: %s /path/to/deploy-ed25519.pub\n' "$0" >&2
  exit 2
fi

repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
public_key=$1
root=/mnt/storage/moenotes-assets
user=moenotes-assets-deploy
group=moenotes-assets-upload
serve_group=www-data
libexec=/usr/local/libexec/moenotes-assets
rrsync_source=$(command -v rrsync || true)

if [ -z "$rrsync_source" ]; then
  printf '%s\n' 'Install rsync with its rrsync restricted-shell helper first.' >&2
  exit 1
fi
if ! getent group "$serve_group" >/dev/null; then
  printf 'Nginx serving group %s was not found. Update the forced publisher and sudoers serve-group before installing.\n' "$serve_group" >&2
  exit 1
fi
if [ ! -r "$public_key" ] || ! ssh-keygen -l -f "$public_key" >/dev/null 2>&1; then
  printf '%s\n' 'Provide a valid SSH public-key file.' >&2
  exit 1
fi

if ! getent group "$group" >/dev/null; then
  groupadd --system "$group"
fi
if ! id "$user" >/dev/null 2>&1; then
  useradd --system --gid "$group" --home-dir "/var/lib/$user" --create-home --shell /bin/dash "$user"
else
  account_shell=$(getent passwd "$user" | cut -d: -f7)
  account_group=$(id -gn "$user")
  if [ "$account_shell" != /bin/dash ] || [ "$account_group" != "$group" ]; then
    printf 'Refusing to repurpose existing account %s.\n' "$user" >&2
    exit 1
  fi
fi
passwd -l "$user" >/dev/null 2>&1 || true

install -d -o root -g root -m 0755 "$root"
install -d -o root -g "$group" -m 2770 "$root/incoming"
install -d -o root -g "$group" -m 2775 "$root/pool" "$root/pool/story-pool" "$root/pool/story-pool/assets" "$root/pool/story-pool/packs" "$root/pool/story-pool/models" "$root/pool/story-pool/meta" "$root/pool/music"
install -d -o root -g "$group" -m 2770 "$root/pool/internal" "$root/pool/story-pool/internal"
install -d -o "$user" -g "$group" -m 2775 "$root/store-cache"
install -d -o root -g root -m 0755 "$libexec"
install -o root -g root -m 0644 "$repo_root/deploy/protocol.py" "$libexec/protocol.py"
install -o root -g root -m 0644 "$repo_root/deploy/remote.py" "$libexec/remote.py"
install -o root -g root -m 0755 "$repo_root/deploy/ssh_gate.py" "$libexec/ssh_gate.py"
install -o root -g root -m 0755 "$rrsync_source" "$libexec/rrsync"
install -o root -g root -m 0755 "$repo_root/deploy/moenotes-assets-publish" /usr/local/sbin/moenotes-assets-publish

install -o root -g root -m 0440 "$repo_root/deploy/moenotes-assets.sudoers" /etc/sudoers.d/moenotes-assets-deploy
visudo -cf /etc/sudoers.d/moenotes-assets-deploy >/dev/null

home=$(getent passwd "$user" | cut -d: -f6)
install -d -o "$user" -g "$group" -m 0700 "$home/.ssh"
key_count=$(awk 'NF { count++ } END { print count + 0 }' "$public_key")
if [ "$key_count" -ne 1 ]; then
  printf '%s\n' 'Provide exactly one SSH public key.' >&2
  exit 1
fi
key_type=$(awk 'NR == 1 { print $1 }' "$public_key")
key_data=$(awk 'NR == 1 { print $2 }' "$public_key")
case "$key_type" in
  ssh-ed25519) ;;
  *) printf '%s\n' 'Only Ed25519 deployment keys are accepted.' >&2; exit 1 ;;
esac
case "$key_data" in
  *[!A-Za-z0-9+/=]*|'') printf '%s\n' 'Invalid SSH public key encoding.' >&2; exit 1 ;;
esac
authorized="$home/.ssh/authorized_keys"
authorized_entry=$(printf 'restrict,command="%s/ssh_gate.py" %s %s moenotes-assets-runner' "$libexec" "$key_type" "$key_data")
if [ -e "$authorized" ]; then
  line_count=$(awk 'END { print NR + 0 }' "$authorized")
  if [ "$line_count" -ne 1 ] || ! grep -Fxq "$authorized_entry" "$authorized"; then
    printf '%s\n' 'Refusing to replace a non-matching authorized_keys file.' >&2
    exit 1
  fi
else
  printf '%s\n' "$authorized_entry" > "$authorized"
fi
chown "$user:$group" "$authorized"
chmod 0600 "$authorized"

printf 'Installed restricted deployment account %s; add its private key and pinned known_hosts entry to the trusted Runner secret store.\n' "$user"
