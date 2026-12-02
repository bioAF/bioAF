#!/usr/bin/env bash
# Package policy of the platform service images, checked in real containers.
#
# Service images carry only what their own processes run:
#   - backend serving and maintenance: no global pip (site-packages or ensurepip's bundled wheel); the application
#     environment is the uv venv, which has none either. No cairo or gdk-pixbuf: WeasyPrint renders through pango.
#     Debian security updates published after the base image are applied at build time.
#   - frontend runner: no npm, npx, corepack or yarn (the server is `node server.js`); Alpine updates applied.
# PDF rendering (text, a PNG and an SVG) still runs as 65532 with no network.
#
# Work nodes and notebook/analysis images are user machines and keep their tools; they are not checked here.
#
#   tests/integration/service_image_packages.sh backend <serving-or-maintenance-image>
#   tests/integration/service_image_packages.sh frontend <runner-image>

# Version-floor checks, as POSIX sh run inside the image. Each fails closed: the package must be installed, report a
# nonempty version, and compare equal to or above the floor; a failed lookup or comparison is a failure.
# tests/shell/test_service_image_packages.bats runs them against stub tools.
debian_floor_script() {
  printf '%s' "dpkg-query -W -f '\${Status}' $1 | grep -qx 'install ok installed' || exit 1; \
v=\$(dpkg-query -W -f '\${Version}' $1) || exit 1; [ -n \"\$v\" ] || exit 1; \
[ -n '$2' ] || exit 1; dpkg --compare-versions \"\$v\" ge '$2'"
}
alpine_floor_script() {
  printf '%s' "v=\$(apk info -e -v $1) || exit 1; v=\${v#$1-}; [ -n \"\$v\" ] || exit 1; \
[ -n '$2' ] || exit 1; r=\$(apk version -t \"\$v\" '$2') || exit 1; [ \"\$r\" = '=' ] || [ \"\$r\" = '>' ]"
}

# Sourced (by the bats test): define the checks only.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

set -euo pipefail

KIND="${1:?usage: service_image_packages.sh backend|frontend <image>}"
IMAGE="${2:?usage: service_image_packages.sh backend|frontend <image>}"
failed=0

ok() { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; failed=1; }
in_image() { docker run --rm --network none --entrypoint sh "$IMAGE" -c "$1"; }
check() { local label=$1 script=$2; if in_image "$script" >/dev/null 2>&1; then ok "$label"; else bad "$label"; fi; }

# Debian/Alpine fixes published after the pinned base digest (vendor records, 2026-12-01). Floors, not pins.
DEBIAN_FLOORS="libzstd1=1.5.7+dfsg-1+deb13u1 login.defs=1:4.17.4-2+deb13u1 passwd=1:4.17.4-2+deb13u1"
ALPINE_FLOORS="libssl3=3.5.10-r0 libcrypto3=3.5.10-r0 busybox=1.37.0-r32"

case "$KIND" in
  backend)
    check "no global pip package" '! ls -d /usr/local/lib/python3*/site-packages/pip /usr/local/lib/python3*/site-packages/pip-* 2>/dev/null | grep -q .'
    check "no ensurepip bundled pip wheel" '! ls /usr/local/lib/python3*/ensurepip/_bundled/pip-*.whl 2>/dev/null | grep -q .'
    check "no pip launcher on PATH" '! command -v pip && ! command -v pip3'
    check "python -m pip is unavailable" '! python -m pip --version'
    check "uv venv has no pip" '! /app/.venv/bin/python -m pip --version'
    for pkg in libcairo2 libgdk-pixbuf-2.0-0 libtiff6 libjbig0 libx11-6 libxrender1; do
      check "$pkg not installed" "! dpkg-query -W -f '\${Status}' $pkg 2>/dev/null | grep -q 'install ok installed'"
    done
    for floor in $DEBIAN_FLOORS; do
      pkg="${floor%%=*}" min="${floor#*=}"
      check "$pkg >= $min" "$(debian_floor_script "$pkg" "$min")"
    done
    pdf='import base64, io, weasyprint
from PIL import Image
buf = io.BytesIO(); Image.new("RGB", (4, 4), (200, 30, 30)).save(buf, "PNG")
png = base64.b64encode(buf.getvalue()).decode()
svg = "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"10\" height=\"10\"><rect width=\"10\" height=\"10\"/></svg>"
html = f"<h1>bioAF</h1><p>provenance</p><img src=\"data:image/png;base64,{png}\"><img src=\"data:image/svg+xml;base64,{base64.b64encode(svg.encode()).decode()}\">"
out = weasyprint.HTML(string=html).write_pdf()
assert out.startswith(b"%PDF") and b"/Image" in out, len(out)'
    if docker run --rm --network none --user 65532:65532 --entrypoint python "$IMAGE" -c "$pdf" >/dev/null 2>&1; then
      ok "PDF with text, PNG and SVG renders as 65532"
    else
      bad "PDF with text, PNG and SVG renders as 65532"
    fi
    ;;
  frontend)
    check "no npm module tree" '! ls -d /usr/local/lib/node_modules/npm 2>/dev/null'
    check "no corepack module tree" '! ls -d /usr/local/lib/node_modules/corepack 2>/dev/null'
    check "no yarn install" '! ls -d /opt/yarn-* 2>/dev/null | grep -q .'
    for tool in npm npx corepack yarn yarnpkg; do
      check "no $tool on PATH" "! command -v $tool"
    done
    check "node runtime present" 'node --version'
    for floor in $ALPINE_FLOORS; do
      pkg="${floor%%=*}" min="${floor#*=}"
      check "$pkg >= $min" "$(alpine_floor_script "$pkg" "$min")"
    done
    ;;
  *)
    echo "unknown kind: $KIND" >&2
    exit 64
    ;;
esac

exit $failed
