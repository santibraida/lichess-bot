# Running lichess-bot

After activating the virtual environment created in the installation steps (the `source` line for Linux and Macs or the `activate` script for Windows), run

```bash
python3 lichess-bot.py
```

The working directory for the engine execution will be the lichess-bot directory. If your engine requires files located elsewhere, make sure they are specified by absolute path or copy the files to an appropriate location inside the lichess-bot directory.

## Command-line options

`-u, --upgrade`
: Upgrade your Lichess account to a bot account.

`-v`
: Make output more verbose. Include all communication with lichess and engine thinking output.

`--config CONFIG`
: Specify a configuration file (defaults to `./config.yml`).

```bash
python3 lichess-bot.py --config config2.yml
```

`-l, --logfile LOGFILE`
: Record all console output to a log file.

```bash
python3 lichess-bot.py --logfile log.txt
```

`--disable_auto_logging`
: Disable automatic logging to files.

```bash
python3 lichess-bot.py --disable_auto_logging
```

Examples:

```bash
# Verbose output with custom config
python3 lichess-bot.py -v --config config_tournament.yml

# Log all output and be verbose
python3 lichess-bot.py -v --logfile game.log
```

## Running as a service

- Here's an example systemd service definition:

```ini
[Unit]
Description=lichess-bot
After=network-online.target
Wants=network-online.target

[Service]
Environment="PYTHONUNBUFFERED=1"
ExecStart=/usr/bin/python3 /home/thibault/lichess-bot/lichess-bot.py
WorkingDirectory=/home/thibault/lichess-bot/
User=thibault
Group=thibault
Restart=always

[Install]
WantedBy=multi-user.target
```

## Quitting

- Press `CTRL+C`.
- If `quit_after_all_games_finish` is set to `true` in your config file, lichess-bot will wait for all games to finish before exiting. Otherwise, all games will exit immediately.
- It may take several seconds for lichess-bot to quit once all games have exited.

**Previous step**: [Upgrade to a BOT account](https://github.com/lichess-bot-devs/lichess-bot/wiki/Upgrade-to-a-BOT-account)
