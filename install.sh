#!/bin/sh
set -eu

usage() {
    echo "usage: sudo ./install.sh --admin-user USER" >&2
    exit 2
}

ADMIN_USER=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --admin-user)
            [ "$#" -ge 2 ] || usage
            ADMIN_USER=$2
            shift 2
            ;;
        *)
            usage
            ;;
    esac
done

[ -n "$ADMIN_USER" ] || usage
[ "$(id -u)" -eq 0 ] || {
    echo "install.sh must be run with sudo" >&2
    exit 1
}
id "$ADMIN_USER" >/dev/null 2>&1 || {
    echo "admin OS user does not exist: $ADMIN_USER" >&2
    exit 1
}

SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

getent group neonbbs >/dev/null 2>&1 || groupadd --system neonbbs
getent group neonbbs-data >/dev/null 2>&1 || groupadd --system neonbbs-data
if ! id neonbbs-svc >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/neonbbs --no-create-home \
        --shell /usr/sbin/nologin --gid neonbbs-data neonbbs-svc
fi
usermod --append --groups neonbbs neonbbs-svc
usermod --append --groups neonbbs "$ADMIN_USER"

install -d -o root -g root -m 0755 /opt/cataclysmbbs
install -d -o root -g root -m 0755 /opt/cataclysmbbs/src
rm -rf /opt/cataclysmbbs/src/neonbbs
cp -R "$SOURCE_DIR/src/neonbbs" /opt/cataclysmbbs/src/
chown -R root:root /opt/cataclysmbbs
find /opt/cataclysmbbs -type d -exec chmod 0755 {} \;
find /opt/cataclysmbbs -type f -exec chmod 0644 {} \;

install -d -o neonbbs-svc -g neonbbs-data -m 0700 /var/lib/neonbbs
install -d -o neonbbs-svc -g neonbbs-data -m 0700 /var/lib/neonbbs/attachments
install -d -o neonbbs-svc -g neonbbs-data -m 0700 /var/lib/neonbbs/incoming

install -o root -g root -m 0755 "$SOURCE_DIR/scripts/bb" /usr/local/bin/bb
install -o root -g root -m 0755 "$SOURCE_DIR/scripts/bb-admin" /usr/local/sbin/bb-admin
install -d -o root -g root -m 0755 /usr/local/lib/cataclysmbbs
install -o root -g root -m 0755 "$SOURCE_DIR/scripts/bb-shell" /usr/local/lib/cataclysmbbs/bb-shell

SUDOERS_TMP=$(mktemp)
trap 'rm -f "$SUDOERS_TMP"' EXIT HUP INT TERM
sed "s/@ADMIN_USER@/$ADMIN_USER/g" \
    "$SOURCE_DIR/systemd/cataclysmbbs-sudoers.in" > "$SUDOERS_TMP"
visudo -cf "$SUDOERS_TMP" >/dev/null
install -o root -g root -m 0440 "$SUDOERS_TMP" /etc/sudoers.d/cataclysmbbs
rm -f "$SUDOERS_TMP"
trap - EXIT HUP INT TERM

if ! grep -qxF /usr/local/lib/cataclysmbbs/bb-shell /etc/shells; then
    echo /usr/local/lib/cataclysmbbs/bb-shell >> /etc/shells
fi

install -o root -g root -m 0644 \
    "$SOURCE_DIR/systemd/cataclysmbbs.service" \
    /etc/systemd/system/cataclysmbbs.service

sudo -u neonbbs-svc env PYTHONPATH=/opt/cataclysmbbs/src \
    /usr/bin/python3 -m neonbbs.admin init \
    --admin-user "$ADMIN_USER"
chown -R neonbbs-svc:neonbbs-data /var/lib/neonbbs
chmod 0700 /var/lib/neonbbs /var/lib/neonbbs/attachments /var/lib/neonbbs/incoming
chmod 0600 /var/lib/neonbbs/neonbbs.db

ADMIN_HOME=$(getent passwd "$ADMIN_USER" | cut -d: -f6)
ADMIN_GROUP=$(id -gn "$ADMIN_USER")
install -d -o "$ADMIN_USER" -g "$ADMIN_GROUP" -m 0700 "$ADMIN_HOME/bbs-files"
install -d -o "$ADMIN_USER" -g "$ADMIN_GROUP" -m 0700 "$ADMIN_HOME/bbs-files/uploads"
install -d -o "$ADMIN_USER" -g "$ADMIN_GROUP" -m 0700 "$ADMIN_HOME/bbs-files/downloads"

systemctl daemon-reload
systemctl enable cataclysmbbs.service
systemctl restart cataclysmbbs.service

attempts=0
while [ ! -S /run/neonbbs/neonbbs.sock ]; do
    attempts=$((attempts + 1))
    if [ "$attempts" -ge 15 ]; then
        echo "CataclysmBBS service did not create its socket in time." >&2
        systemctl --no-pager --full status cataclysmbbs.service >&2 || true
        exit 1
    fi
    sleep 1
done

echo
echo "CataclysmBBS installed."
echo "Admin: @$ADMIN_USER"
echo "Launch: bb"
echo "The admin should log out and back in once to activate neonbbs group access."
