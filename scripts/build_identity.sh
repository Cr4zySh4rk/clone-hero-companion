# Names of the app being built. Source it from the repo root (build.yml does); IS_BETA=true selects the beta,
# a separate app that installs and runs next to the stable one (see chcompanion/__init__.py).
# Also creates or removes build/beta, the marker the build ships as chcompanion/beta, and in GitHub Actions
# hands the names to the later steps of the job.
if [ "${IS_BETA:-}" = "true" ]; then
  APP_NAME="Clone Hero Companion Beta"
  APP_ID="CloneHeroCompanionBeta"               # exe, install folders, AppImage internals, window class
  BUNDLE_ID="com.cr4zysh4rk.clonehero-companion.beta"
else
  APP_NAME="Clone Hero Companion"
  APP_ID="CloneHeroCompanion"
  BUNDLE_ID="com.cr4zysh4rk.clonehero-companion"
fi
ASSET_MACOS="$APP_ID-macOS-universal.dmg"
ASSET_WINDOWS="$APP_ID-windows-x64.msi"
ASSET_LINUX="$APP_ID-linux-x86_64.AppImage"
LEGACY_ASSET="$APP_ID-linux-x64.tar.gz"
case "$(uname -s)" in
  Darwin) ASSET="$ASSET_MACOS" ;;
  MINGW*|MSYS*|CYGWIN*) ASSET="$ASSET_WINDOWS" ;;
  *) ASSET="$ASSET_LINUX" ;;
esac
export APP_NAME APP_ID BUNDLE_ID ASSET ASSET_MACOS ASSET_WINDOWS ASSET_LINUX LEGACY_ASSET

mkdir -p build
if [ "${IS_BETA:-}" = "true" ]; then : > build/beta; else rm -f build/beta; fi

if [ -n "${GITHUB_ENV:-}" ]; then
  for v in APP_NAME APP_ID BUNDLE_ID ASSET LEGACY_ASSET; do
    printf '%s=%s\n' "$v" "${!v}" >> "$GITHUB_ENV"
  done
fi
