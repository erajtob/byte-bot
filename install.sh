#!/bin/sh
set -eu

PROJECT="byte-bot"
DEFAULT_VERSION="0.1.3"
PYPI_INDEX="https://pypi.org/simple"
UV_INSTALLER_VERSION="0.12.17"
UV_INSTALLER="https://astral.sh/uv/$UV_INSTALLER_VERSION/install.sh"
UV_INSTALLER_SHA256="37b82230b28617c6c24fa52364fa28aa37f2aa40c114809a623f6b064a9730e5"
ACTION="${1:-install}"
VERSION="${2:-${BYTE_BOT_VERSION:-$DEFAULT_VERSION}}"
BIN_DIR="${BYTE_BOT_BIN_DIR:-$HOME/.local/bin}"

say() {
    printf '%s\n' "$*"
}

die() {
    printf 'byte-bot installer: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: install.sh [install|update|uninstall] [version]

Installs byte-bot for the current user only. No sudo and no shell-profile edits.
The default release version is pinned by this installer. Local artifact overrides require
both BYTE_BOT_PACKAGE and BYTE_BOT_ALLOW_PACKAGE_OVERRIDE=1 and are only for reviewed
manual or acceptance installs.
EOF
}

require_user() {
    if [ "$(id -u)" = "0" ]; then
        die "run as your normal user, not with sudo or as root"
    fi
}

validate_package_override() {
    if [ -n "${BYTE_BOT_PACKAGE:-}" ] && [ "${BYTE_BOT_ALLOW_PACKAGE_OVERRIDE:-}" != "1" ]; then
        die "BYTE_BOT_PACKAGE requires BYTE_BOT_ALLOW_PACKAGE_OVERRIDE=1"
    fi
}

validate_version() {
    case "$VERSION" in
        ""|*[!0-9A-Za-z.+-]*)
            die "invalid version: $VERSION"
            ;;
    esac
    case "$VERSION" in
        *.*.*) ;;
        *) die "version must be explicit (for example 0.1.0)" ;;
    esac
}

find_uv() {
    if [ -n "${BYTE_BOT_UV:-}" ]; then
        [ -x "$BYTE_BOT_UV" ] || die "BYTE_BOT_UV is not executable"
        UV="$BYTE_BOT_UV"
        return
    fi
    if [ -x "$BIN_DIR/uv" ]; then
        UV="$BIN_DIR/uv"
        return
    fi
    if command -v uv >/dev/null 2>&1; then
        UV="$(command -v uv)"
        return
    fi
    if [ -x "$HOME/.local/bin/uv" ]; then
        UV="$HOME/.local/bin/uv"
        return
    fi
    UV=""
}

bootstrap_uv() {
    [ -n "$UV" ] && return
    command -v curl >/dev/null 2>&1 || die "curl is required to install uv"
    command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required to verify uv"
    mkdir -p "$BIN_DIR"
    say "Installing uv into $BIN_DIR (no shell-profile changes)..."
    installer="$(mktemp "${TMPDIR:-/tmp}/byte-bot-uv-installer.XXXXXX")" \
        || die "could not create a temporary uv installer file"
    if ! curl -LsSf "$UV_INSTALLER" -o "$installer"; then
        rm -f "$installer"
        die "failed to download the pinned uv installer"
    fi
    actual_sha256="$(sha256sum "$installer" | awk '{print $1}')"
    if [ "$actual_sha256" != "$UV_INSTALLER_SHA256" ]; then
        rm -f "$installer"
        die "uv installer checksum mismatch"
    fi
    if ! env UV_UNMANAGED_INSTALL="$BIN_DIR" sh "$installer"; then
        rm -f "$installer"
        die "uv installer failed"
    fi
    rm -f "$installer"
    UV="$BIN_DIR/uv"
    [ -x "$UV" ] || die "uv installation did not produce $UV"
}

show_next_step() {
    say ""
    say "byte-bot $VERSION installed."
    say ""
    case ":${PATH:-}:" in
        *":$BIN_DIR:"*)
            say "Run Byte:"
            say "  byte-bot"
            ;;
        *)
            say "Run Byte:"
            say "  $BIN_DIR/byte-bot"
            say ""
            say "Your shell does not find byte-bot by name yet."
            say "This installer leaves your shell settings unchanged."
            ;;
    esac
    say ""
    say "Byte will open with Demo and Guided setup options."
}

install_byte() {
    require_user
    validate_version
    validate_package_override
    find_uv
    bootstrap_uv
    mkdir -p "$BIN_DIR"

    if [ -n "${BYTE_BOT_PACKAGE:-}" ]; then
        say "Installing reviewed package override for byte-bot $VERSION..."
        UV_TOOL_BIN_DIR="$BIN_DIR" "$UV" tool install --force --no-config "$BYTE_BOT_PACKAGE"
    else
        # Do not inherit alternate uv indexes from the caller for the public install path.
        unset UV_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL UV_DEFAULT_INDEX \
            UV_FIND_LINKS UV_NO_INDEX UV_INSECURE_HOST UV_CONFIG_FILE || true
        say "Installing byte-bot $VERSION from the official Python package index..."
        UV_TOOL_BIN_DIR="$BIN_DIR" "$UV" tool install \
            --force \
            --no-config \
            --default-index "$PYPI_INDEX" \
            "$PROJECT==$VERSION"
    fi

    BYTE="$BIN_DIR/byte-bot"
    [ -x "$BYTE" ] || die "install completed without $BYTE"
    ACTUAL="$("$BYTE" --version 2>/dev/null || true)"
    EXPECTED="byte-bot $VERSION"
    [ "$ACTUAL" = "$EXPECTED" ] || die "version verification failed (expected $EXPECTED)"

    show_next_step
}

uninstall_byte() {
    require_user
    find_uv
    [ -n "$UV" ] || die "uv is not installed; byte-bot tool state cannot be verified"
    if UV_TOOL_BIN_DIR="$BIN_DIR" "$UV" tool uninstall "$PROJECT"; then
        say "byte-bot executable removed."
    else
        say "byte-bot was not installed as a uv tool."
    fi
    say "Configuration and cached state were kept."
    say "Config: ${XDG_CONFIG_HOME:-$HOME/.config}/byte-bot"
    say "State:  ${XDG_STATE_HOME:-$HOME/.local/state}/byte-bot"
}

case "$ACTION" in
    install|update)
        install_byte
        ;;
    uninstall)
        uninstall_byte
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        usage >&2
        die "unknown action: $ACTION"
        ;;
esac
