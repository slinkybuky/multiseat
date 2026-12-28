#!/bin/sh
# Usage: sudo ./install-daemon.sh USER...
set -e
cd "$(dirname "$0")"
getent group multiseat >/dev/null || groupadd -r multiseat
for u in "$@"; do usermod -aG multiseat "$u"; done
mkdir -p /opt/multiseat
if [ -f app.tar.gz ]; then  # compiled build
  stage=$(mktemp -d /opt/multiseat/app.XXXXXXXX)
  trap 'rm -rf "$stage"' EXIT
  tar -C "$stage" -xzf app.tar.gz --no-same-owner
  test -x "$stage/multiseat/multiseat"
  PYINSTALLER_RESET_ENVIRONMENT=1 "$stage/multiseat/multiseat" --version >/dev/null
  chmod 755 "$stage"
  rm -rf /opt/multiseat/app.old
  if [ -d /opt/multiseat/app ]; then mv /opt/multiseat/app /opt/multiseat/app.old; fi
  mv "$stage" /opt/multiseat/app
  BIN=/opt/multiseat/app/multiseat/multiseat
  ln -sf $BIN /usr/local/bin/multiseat
  ln -sf $BIN /usr/local/bin/multiseat-gui
  RUN="$BIN daemon"; GUI="$BIN gui"
else
  cp -r multiseat multiseat_gui.py /opt/multiseat/
  RUN="/usr/bin/python3 -m multiseat.daemon"; GUI="python3 /opt/multiseat/multiseat_gui.py"
fi
cat > /usr/share/applications/multiseat.desktop <<UNIT
[Desktop Entry]
Type=Application
Name=Multiseat
Comment=Manage seats
Exec=$GUI
Icon=computer
Categories=System;Settings;
UNIT
chmod -R a+rX /opt/multiseat
cat > /etc/systemd/system/multiseatd.service <<UNIT
[Unit]
Description=Multiseat control daemon
[Service]
Environment=PYTHONPATH=/opt/multiseat
ExecStart=$RUN
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable multiseatd
if ! systemctl restart multiseatd; then
  if [ -d /opt/multiseat/app.old ]; then
    rm -rf /opt/multiseat/app
    mv /opt/multiseat/app.old /opt/multiseat/app
    systemctl restart multiseatd
  fi
  exit 1
fi
rm -rf /opt/multiseat/app.old
echo "Log out and in again, then open Multiseat from the app menu (or run: $GUI)"
