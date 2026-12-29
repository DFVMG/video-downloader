#!/bin/bash
# Signs "#1 Video App" with the Developer ID certificate, has Apple notarize it,
# and wraps it in a drag-to-Applications installer (.dmg).
#
#   packaging/sign_and_notarize.sh sign     <app>          sign the app (before the tests)
#   packaging/sign_and_notarize.sh notarize <app> <dmg>    make the .dmg, notarize, staple
#
# Needs these GitHub secrets (nothing happens without them):
#   MACOS_CERT_P12       the Developer ID Application certificate (.p12), base64
#   MACOS_CERT_PASSWORD  its password
#   NOTARY_KEY_P8        App Store Connect API key (.p8 file contents)
#   NOTARY_KEY_ID        that key's ID
#   NOTARY_ISSUER_ID     the Issuer ID shown on the API keys page
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ENT="$HERE/entitlements.plist"
KC="$RUNNER_TEMP/signing.keychain-db"

identity() {
  security find-identity -v -p codesigning "$KC" | sed -n 's/.*"\(Developer ID Application:[^"]*\)".*/\1/p' | head -1
}

setup_keychain() {
  [ -f "$KC" ] && return 0
  local pw; pw="$(uuidgen)"
  MACOS_CERT_PASSWORD="$(printf '%s' "$MACOS_CERT_PASSWORD" | tr -d '[:space:]')"
  # The secret should be one long base64 line. If extra words got pasted around it,
  # use the longest unbroken chunk; otherwise just drop stray spaces/line breaks.
  local b64
  b64="$(printf '%s' "$MACOS_CERT_P12" | tr -s '[:space:]' '\n' | awk '{ if (length($0) > length(m)) m = $0 } END { print m }')"
  if ! printf '%s' "$b64" | base64 --decode > "$RUNNER_TEMP/cert.p12" 2>/dev/null || [ ! -s "$RUNNER_TEMP/cert.p12" ]; then
    b64="$(printf '%s' "$MACOS_CERT_P12" | tr -d '[:space:]')"
    printf '%s' "$b64" | base64 --decode > "$RUNNER_TEMP/cert.p12" || {
      echo "MACOS_CERT_P12 isn't valid. Length after cleanup: $(printf '%s' "$b64" | wc -c) (should be 4436). Longest piece: $(printf '%s' "$MACOS_CERT_P12" | tr -s '[:space:]' '\n' | awk '{print length($0)}' | sort -n | tail -3 | tr '\n' ' ')"; exit 1; }
  fi
  security create-keychain -p "$pw" "$KC"
  security set-keychain-settings -lut 21600 "$KC"
  security unlock-keychain -p "$pw" "$KC"
  security import "$RUNNER_TEMP/cert.p12" -k "$KC" -P "$MACOS_CERT_PASSWORD" -T /usr/bin/codesign
  security set-key-partition-list -S apple-tool:,apple: -s -k "$pw" "$KC" >/dev/null
  security list-keychains -d user -s "$KC" $(security list-keychains -d user | tr -d '"')
  rm -f "$RUNNER_TEMP/cert.p12"
}

sign_one() {
  codesign --force --timestamp --options runtime --entitlements "$ENT" --sign "$ID" "$1"
}

cmd_sign() {
  local APP="$1"
  setup_keychain
  ID="$(identity)"
  [ -n "$ID" ] || { echo "No 'Developer ID Application' certificate found in the .p12"; exit 1; }
  echo "Signing with: $ID"
  # Inside out: every program/library first, then frameworks, then the app itself
  while IFS= read -r -d '' f; do
    if file -b "$f" | grep -q "Mach-O"; then sign_one "$f"; fi
  done < <(find "$APP/Contents" -type f -print0)
  while IFS= read -r -d '' fw; do sign_one "$fw"; done \
    < <(find "$APP/Contents" -depth -type d -name "*.framework" -print0)
  sign_one "$APP"
  codesign --verify --deep --strict --verbose=2 "$APP"
}

cmd_notarize() {
  local APP="$1" DMG="$2"
  setup_keychain
  ID="$(identity)"
  # Drag-to-Applications installer
  local STAGE="$RUNNER_TEMP/dmg"; rm -rf "$STAGE"; mkdir -p "$STAGE"
  ditto "$APP" "$STAGE/$(basename "$APP")"
  ln -s /Applications "$STAGE/Applications"
  hdiutil create -volname "#1 Video App" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
  codesign --force --timestamp --sign "$ID" "$DMG"
  # Apple checks it (usually 2-10 minutes)
  echo "$NOTARY_KEY_P8" > "$RUNNER_TEMP/notary.p8"
  xcrun notarytool submit "$DMG" --key "$RUNNER_TEMP/notary.p8" \
    --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER_ID" --wait --timeout 40m \
    --output-format json | tee "$RUNNER_TEMP/notary.json"
  rm -f "$RUNNER_TEMP/notary.p8"
  grep -q '"status" *: *"Accepted"' "$RUNNER_TEMP/notary.json" || {
    sub="$(sed -n 's/.*"id" *: *"\([^"]*\)".*/\1/p' "$RUNNER_TEMP/notary.json" | head -1)"
    echo "$NOTARY_KEY_P8" > "$RUNNER_TEMP/notary.p8"
    xcrun notarytool log "$sub" --key "$RUNNER_TEMP/notary.p8" --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER_ID" || true
    rm -f "$RUNNER_TEMP/notary.p8"
    echo "Apple did not accept the app"; exit 1; }
  # Attach Apple's approval to both, so they open without warnings even offline
  xcrun stapler staple "$DMG"
  xcrun stapler staple "$APP"
  spctl -a -vv -t exec "$APP"
}

case "${1:-}" in
  sign) cmd_sign "$2" ;;
  notarize) cmd_notarize "$2" "$3" ;;
  *) echo "usage: $0 sign <app> | notarize <app> <dmg>"; exit 2 ;;
esac
