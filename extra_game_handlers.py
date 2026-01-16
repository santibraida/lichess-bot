"""Functions for the user to implement when the config file is not adequate to express bot requirements."""
from lib import model
import os
import logging
import json
from datetime import datetime
from typing import Any

# Setup logger for performance monitoring
logger = logging.getLogger(__name__)

# Stats file for persistent tracking
STATS_FILE = "game_records/.bot_stats.json"

# Type alias for stats dictionary
StatsDict = dict[str, str | int]

# Export functions that may be used externally
__all__ = ["game_specific_options", "_count_games_today", "_increment_game_count", "_record_game_result"]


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
    
    # CRITICAL: Variant check is handled by config.yml variants list
    # This function only adds extra filtering beyond config
    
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
    Count games played today using a persistent counter file.
    
    Much faster than scanning filesystem. Counter is reset daily.
    Returns the number of games played today.
    """
    try:
        today = datetime.now().date().isoformat()
        
        # Create directory if it doesn't exist
        os.makedirs("game_records", exist_ok=True)
        
        # Load existing stats
        stats: StatsDict
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r') as f:
                stats = json.load(f)
        else:
            stats = {"date": today, "games": 0, "wins": 0, "losses": 0, "draws": 0}
        
        # Reset counter if it's a new day
        if stats.get("date") != today:
            stats = {"date": today, "games": 0, "wins": 0, "losses": 0, "draws": 0}
            with open(STATS_FILE, 'w') as f:
                json.dump(stats, f)
        
        return int(stats.get("games", 0))
        
    except Exception as e:
        # If any error occurs, don't block challenges
        logger.warning(f"Error reading game counter: {e}")
        return 0


def _increment_game_count() -> None:
    """Increment the daily game counter. Call this when a game starts."""
    try:
        today = datetime.now().date().isoformat()
        
        os.makedirs("game_records", exist_ok=True)
        
        stats: StatsDict
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r') as f:
                stats = json.load(f)
        else:
            stats = {"date": today, "games": 0, "wins": 0, "losses": 0, "draws": 0}
        
        if stats.get("date") != today:
            stats = {"date": today, "games": 0, "wins": 0, "losses": 0, "draws": 0}
        
        stats["games"] = int(stats.get("games", 0)) + 1
        
        with open(STATS_FILE, 'w') as f:
            json.dump(stats, f)
            
    except Exception as e:
        logger.warning(f"Error incrementing game counter: {e}")


def _record_game_result(result: str) -> None:
    """
    Record game result (win/loss/draw) in stats.
    
    :param result: One of 'win', 'loss', or 'draw'
    """
    try:
        today = datetime.now().date().isoformat()
        
        stats: StatsDict
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r') as f:
                stats = json.load(f)
        else:
            return
        
        if stats.get("date") == today:
            stats[result + "s"] = int(stats.get(result + "s", 0)) + 1
            with open(STATS_FILE, 'w') as f:
                json.dump(stats, f)
            logger.info(f"Today's record: {stats['wins']}W-{stats['losses']}L-{stats['draws']}D ({stats['games']} games)")
            
    except Exception as e:
        logger.warning(f"Error recording game result: {e}")
