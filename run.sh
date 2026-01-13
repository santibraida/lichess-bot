#!/bin/bash

# Persistent launcher for lichess-bot with auto-restart on crash

echo "=========================================="
echo "  Lichess Bot - Persistent Mode"
echo "=========================================="
echo ""
echo "Select which bot to run:"
echo ""
echo "  1) Stockfish    - Strongest for standard chess (~2600+ Elo) [DEFAULT]"
echo "  2) Maia-1100    - Human-like play (~1100 Elo)"
echo "  3) Variants     - Fairy-Stockfish for all variants"
echo ""
echo "  q) Quit"
echo ""
read -p "Enter your choice [1-3] (default: 1): " choice
choice=${choice:-1}

# Determine config file
case $choice in
    1)
        CONFIG="config-stockfish.yml"
        NAME="Stockfish"
        ;;
    2)
        CONFIG="config-maia.yml"
        NAME="Maia-1100"
        ;;
    3)
        CONFIG="config-variants.yml"
        NAME="Fairy-Stockfish (Variants)"
        ;;
    q|Q)
        echo "Exiting..."
        exit 0
        ;;
    *)
        echo "Invalid choice. Exiting..."
        exit 1
        ;;
esac

echo ""
echo "Starting $NAME bot in persistent mode..."
echo "Bot will automatically restart on crashes/network errors."
echo "Press Ctrl+C to stop permanently."
echo ""

# Run in loop with auto-restart
while true; do
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting bot..."
    ./venv/bin/python lichess-bot.py --config "$CONFIG"
    EXIT_CODE=$?
    
    if [ $EXIT_CODE -eq 0 ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Bot exited cleanly."
        break
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] Bot crashed with exit code $EXIT_CODE. Restarting in 5 seconds..."
        sleep 5
    fi
done

echo "Bot stopped."
