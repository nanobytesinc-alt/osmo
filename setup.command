#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "Setting up DJI Osmo Wireless Importer in:"
echo "  $SCRIPT_DIR"
echo ""

if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 was not found on this Mac."
    echo "Install Python 3 from https://www.python.org/downloads/macos/ (or run 'xcode-select --install') and re-run setup.command."
    echo ""
    read -p "Press any key to close..." -n 1
    exit 1
fi

echo "Found $(python3 --version)"

if [ ! -d "$SCRIPT_DIR/.venv" ]; then
    echo "Creating virtual environment (.venv)..."
    python3 -m venv "$SCRIPT_DIR/.venv"
else
    echo "Virtual environment (.venv) already exists; updating packages..."
fi

"$SCRIPT_DIR/.venv/bin/python" -m pip install --upgrade pip
"$SCRIPT_DIR/.venv/bin/python" -m pip install -r "$SCRIPT_DIR/requirements.txt"

if [ -f "$SCRIPT_DIR/.osmo_device_id" ]; then
    echo "Removing existing pairing ID (.osmo_device_id) so the next run pairs with your camera..."
    rm -f "$SCRIPT_DIR/.osmo_device_id"
fi

chmod +x "$SCRIPT_DIR/import_videos.command" "$SCRIPT_DIR/setup.command"

echo ""
echo "Setup complete!"
echo "You can now run import_videos.command (double-click it in Finder)."
echo "Note: On first run, macOS will ask for Bluetooth permission for Terminal."
echo ""
read -p "Press any key to close..." -n 1
