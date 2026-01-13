"""Functions for the user to implement when the config file is not adequate to express bot requirements."""
from lib import model
import os
import logging
from datetime import datetime
from typing import Any

# Setup logger for performance monitoring
logger = logging.getLogger(__name__)

# Cache for game count to avoid reading filesystem on every challenge
_games_count_cache: dict[str, int | float] = {"count": 0, "timestamp": 0.0}


def game_specific_options(game: model.Game) -> dict[str, Any]:
    """
    Return a dictionary of engine options based on game aspects.

    By default, an empty dict is returned so that the options in the configuration file are used.
    """
    # Don't return any options to avoid engine reload mid-game
    # All optimizations are already in config.yml
    options: dict[str, Any] = {}
    
    # PERFORMANCE LOGGING ONLY
    base_time_seconds = game.clock_initial.total_seconds()
    my_rating = game.me.rating or 1500
    opponent_rating = game.opponent.rating or 1500
    rating_diff = opponent_rating - my_rating
    
    # Log game type
    if base_time_seconds <= 120:
        game_type = "Bullet"
    elif base_time_seconds <= 300:
        game_type = "Blitz"
    else:
        game_type = "Rapid"
    
    # Log strategy
    if rating_diff < -200:
        strategy = f"vs weaker (-{abs(rating_diff)})"
    elif rating_diff > 200:
        strategy = f"vs stronger (+{rating_diff})"
    else:
        strategy = f"balanced ({rating_diff:+d})"
    
    logger.info(f"Game {game.id}: {game_type} {game.time_control()} {game.variant_name} - "
                f"{game.opponent.name} ({opponent_rating}) - {strategy}")
    
    return options


def is_supported_extra(challenge: model.Challenge) -> bool:
    """
    Determine whether to accept a challenge.

    By default, True is always returned so that there are no extra restrictions beyond those in the config file.
    """
    # 3. SMART CHALLENGE FILTERING
    # Avoid wasting games on problematic matches
    
    # Count games played today (simple file-based tracking)
    games_today = _count_games_today()
    
    # Reject if approaching daily limit (conserve remaining games)
    if games_today >= 80:
        logger.warning(f"Challenge {challenge.id} rejected: {games_today} games today (limit: 100)")
        return False
    
    # Reject ultra-short games from anonymous/unrated opponents
    # (likely to be low-quality or abandoned games)
    base_time = challenge.base or 0
    challenger_rating = challenge.challenger.rating or 0
    if base_time < 60 and challenger_rating == 0:
        logger.info(f"Challenge {challenge.id} rejected: {base_time}s game from unrated {challenge.challenger.name}")
        return False
    
    # Log acceptance with game count
    logger.info(f"Challenge {challenge.id} accepted from {challenge.challenger.name} ({challenger_rating}): "
                f"{challenge.speed} {challenge.variant} - Games today: {games_today}/100")
    
    return True


def _count_games_today() -> int:
    """
    Count games played today by checking PGN directory.
    
    Uses a 5-minute cache to avoid reading filesystem on every challenge.
    Returns the number of game files created today.
    """
    # Check cache first (refresh every 5 minutes)
    now = datetime.now().timestamp()
    if now - _games_count_cache["timestamp"] < 300:  # 5 minutes in seconds
        logger.debug(f"Using cached game count: {_games_count_cache['count']}")
        return int(_games_count_cache["count"])
    
    # Cache expired, recount
    try:
        pgn_directory = "game_records"
        if not os.path.exists(pgn_directory):
            count = 0
        else:
            today = datetime.now().date()
            count = 0
            
            for filename in os.listdir(pgn_directory):
                if filename.endswith('.pgn'):
                    filepath = os.path.join(pgn_directory, filename)
                    file_modified = datetime.fromtimestamp(os.path.getmtime(filepath)).date()
                    if file_modified == today:
                        count += 1
        
        # Update cache
        _games_count_cache["count"] = count
        _games_count_cache["timestamp"] = now
        logger.debug(f"Refreshed game count cache: {count} games today")
        return count
        
    except Exception as e:
        # If any error occurs, don't block challenges
        logger.warning(f"Error counting games: {e}")
        return 0
