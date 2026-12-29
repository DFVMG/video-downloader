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
  # the certificate's fingerprint, so a copy in the login keychain can't make it ambiguous
  security find-identity -v -p codesigning "$KC" | awk '/Developer ID Application:/ {print $2; exit}'
}

setup_keychain() {
  [ -f "$KC" ] && return 0
  local pw; pw="$(uuidgen)"
  # The pasted secrets may carry extra text. Try the likely clean values and keep
  # the first certificate/password pair that actually opens.
  local all; all="$(printf '%s' "$MACOS_CERT_P12" | tr -d '[:space:]')"
  local certs=() pws=() c p ok=""
  certs+=("$(printf '%s' "$MACOS_CERT_P12" | tr -s '[:space:]' '\n' | awk '{ if (length($0) > length(m)) m = $0 } END { print m }')")
  certs+=("$all")
  # our certificate is 4436 base64 characters starting "MII"
  local tail="${all#*MII}"; [ "$tail" != "$all" ] && certs+=("MII${tail:0:4433}")
  pws+=("$(printf '%s' "$MACOS_CERT_PASSWORD" | tr -d '[:space:]')")
  for h in $(printf '%s %s' "$MACOS_CERT_PASSWORD" "$MACOS_CERT_P12" | grep -oE '[0-9a-f]{32}' | sort -u); do pws+=("$h"); done
  security create-keychain -p "$pw" "$KC"
  security set-keychain-settings -lut 21600 "$KC"
  security unlock-keychain -p "$pw" "$KC"
  for c in "${certs[@]}"; do
    printf '%s' "$c" | base64 --decode > "$RUNNER_TEMP/cert.p12" 2>/dev/null || continue
    for p in "${pws[@]}"; do
      if security import "$RUNNER_TEMP/cert.p12" -k "$KC" -P "$p" -T /usr/bin/codesign >/dev/null 2>&1; then ok=1; break 2; fi
    done
  done
  rm -f "$RUNNER_TEMP/cert.p12"
  [ -n "$ok" ] || { echo "Couldn't open the certificate with the saved password. Re-paste MACOS_CERT_P12 and MACOS_CERT_PASSWORD exactly as in the text file. (cert pieces tried: ${#certs[@]}, passwords tried: ${#pws[@]}, cleaned cert length: ${#all})"; exit 1; }
  security set-key-partition-list -S apple-tool:,apple: -s -k "$pw" "$KC" >/dev/null
  security list-keychains -d user -s "$KC" $(security list-keychains -d user | tr -d '"')
}

sign_one() {
  codesign --force --timestamp --options runtime --entitlements "$ENT" --keychain "$KC" --sign "$ID" "$1"
}

cmd_sign() {
  local APP="$1"
  setup_keychain
  ID="$(identity)"
  [ -n "$ID" ] || { echo "No 'Developer ID Application' certificate found in the .p12"; exit 1; }
  echo "Signing with: $(security find-identity -v -p codesigning "$KC" | grep -o '"Developer ID Application:[^"]*"' | head -1) [$ID]"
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
  codesign --force --timestamp --keychain "$KC" --sign "$ID" "$DMG"
  # Apple checks it (usually 2-10 minutes)
  echo "$NOTARY_KEY_P8" > "$RUNNER_TEMP/notary.p8"
  # Team keys need the Issuer ID; individual keys don't have one
  ISS=(); [ -n "$(printf '%s' "${NOTARY_ISSUER_ID:-}" | tr -d '[:space:]')" ] && ISS=(--issuer "$(printf '%s' "$NOTARY_ISSUER_ID" | tr -d '[:space:]')")
  xcrun notarytool submit "$DMG" --key "$RUNNER_TEMP/notary.p8" \
    --key-id "$(printf '%s' "$NOTARY_KEY_ID" | tr -d '[:space:]')" ${ISS[@]+"${ISS[@]}"} --wait --timeout 40m \
    --output-format json | tee "$RUNNER_TEMP/notary.json"
  rm -f "$RUNNER_TEMP/notary.p8"
  grep -q '"status" *: *"Accepted"' "$RUNNER_TEMP/notary.json" || {
    sub="$(sed -n 's/.*"id" *: *"\([^"]*\)".*/\1/p' "$RUNNER_TEMP/notary.json" | head -1)"
    echo "$NOTARY_KEY_P8" > "$RUNNER_TEMP/notary.p8"
    xcrun notarytool log "$sub" --key "$RUNNER_TEMP/notary.p8" --key-id "$(printf '%s' "$NOTARY_KEY_ID" | tr -d '[:space:]')" ${ISS[@]+"${ISS[@]}"} || true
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
