#!/bin/bash
clear && printf '\e[3J'

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"

if [ ! -x "$PYTHON_BIN" ]; then
    echo "ERROR: Virtual environment not found at:"
    echo "  $SCRIPT_DIR/.venv"
    echo ""
    echo "Please run setup.command first."
    echo ""
    read -p "Press any key to continue..." -n 1
    exit 1
fi

"$PYTHON_BIN" "$SCRIPT_DIR/import.py" "$@"
read -p "Press any key to continue..." -n 1
