#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-0.1.0}"
OUT_DIR="${ROOT_DIR}/dist"
OUT_DEB="${OUT_DIR}/pillqube_${VERSION}_all.deb"

if [[ ! -d "${ROOT_DIR}/pillqube" ]]; then
  echo "error: pillqube/ package directory not found under ${ROOT_DIR}" >&2
  exit 1
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "${STAGE}"' EXIT
chmod 0755 "${STAGE}"

install -d -m 0755 \
  "${STAGE}/DEBIAN" \
  "${STAGE}/usr/lib/pillqube" \
  "${STAGE}/usr/bin" \
  "${STAGE}/usr/share/applications" \
  "${STAGE}/usr/share/icons/hicolor/scalable/apps" \
  "${STAGE}/usr/share/doc/pillqube"

cp -r "${ROOT_DIR}/pillqube" "${STAGE}/usr/lib/pillqube/pillqube"
find "${STAGE}/usr/lib/pillqube/pillqube" -type d -name "__pycache__" -exec rm -rf {} +
find "${STAGE}/usr/lib/pillqube/pillqube" -type f \( -name "*.pyc" -o -name "*.pyo" -o -name "*.bad" \) -delete
chmod -R u=rwX,go=rX "${STAGE}/usr/lib/pillqube/pillqube"

cat > "${STAGE}/usr/bin/pillqube" <<'EOF'
#!/bin/sh
export PYTHONPATH="/usr/lib/pillqube${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m pillqube.main "$@"
EOF
chmod 0755 "${STAGE}/usr/bin/pillqube"

install -m 0644 "${ROOT_DIR}/packaging/pillqube.desktop" \
  "${STAGE}/usr/share/applications/pillqube.desktop"
install -m 0644 "${ROOT_DIR}/packaging/pillqube.svg" \
  "${STAGE}/usr/share/icons/hicolor/scalable/apps/pillqube.svg"

if [[ -f "${ROOT_DIR}/README.md" ]]; then
  install -m 0644 "${ROOT_DIR}/README.md" "${STAGE}/usr/share/doc/pillqube/README.md"
fi
if [[ -f "${ROOT_DIR}/LICENSE" ]]; then
  install -m 0644 "${ROOT_DIR}/LICENSE" "${STAGE}/usr/share/doc/pillqube/copyright"
fi

cat > "${STAGE}/DEBIAN/control" <<EOF
Package: pillqube
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.11) | python3-tomli, python3-gi, python3-gi-cairo, python3-cairo, gir1.2-gtk-3.0, gir1.2-pango-1.0, gir1.2-gdkpixbuf-2.0, python3-psutil, python3-pil
Recommends: python3-cryptography, gir1.2-keybinder-3.0, gir1.2-poppler-0.18, gir1.2-secret-1, gir1.2-xapp-1.0, poppler-utils, playerctl, pulseaudio-utils, xdotool, wmctrl, x11-utils, x11-xserver-utils
Maintainer: Quarkin <noreply@users.noreply.github.com>
Description: Floating GTK 3 desktop island for Linux Mint / X11
 Pillqube provides a floating or hanging top-edge island with quick controls,
 MPRIS media playback and synced lyrics, calendar reminders and .ics feeds,
 clipboard history, notes, tasks, quick file preview, and an optional Alt+Tab
 window carousel.
EOF
chmod 0644 "${STAGE}/DEBIAN/control"

cat > "${STAGE}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v py3compile >/dev/null 2>&1; then
  py3compile -p pillqube /usr/lib/pillqube/pillqube || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
EOF
chmod 0755 "${STAGE}/DEBIAN/postinst"

cat > "${STAGE}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e
if command -v py3clean >/dev/null 2>&1; then
  py3clean -p pillqube || true
else
  find /usr/lib/pillqube -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
fi
EOF
chmod 0755 "${STAGE}/DEBIAN/prerm"

mkdir -p "${OUT_DIR}"
dpkg-deb --build --root-owner-group "${STAGE}" "${OUT_DEB}"
echo "Built: ${OUT_DEB}"
dpkg-deb --contents "${OUT_DEB}" | head -n 5
