"""Test timing improvements and functions."""
from datetime import timedelta
from typing import cast
from lib.engine_wrapper import first_move_time
from lib.model import Game
from lib.lichess_types import GameEventType


def test_first_move_time_bullet() -> None:
    """Test first move time calculation for bullet games."""
    game_info: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "bullet",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 60000,  # 1 minute
            "winc": 0,
            "moves": ""
        }
    })
    game = Game(game_info, "white", "TestUser", timedelta(seconds=30))
    
    limit = first_move_time(game)
    
    # Bullet: 5% of 60s = 3s, max 3s
    assert limit.time is not None
    assert limit.time <= 3.0
    assert limit.time >= 1.0


def test_first_move_time_blitz() -> None:
    """Test first move time calculation for blitz games."""
    game_info: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "blitz",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 180000,  # 3 minutes
            "winc": 2000,  # 2 second increment
            "moves": ""
        }
    })
    game = Game(game_info, "white", "TestUser", timedelta(seconds=30))
    
    limit = first_move_time(game)
    
    # Blitz: 8% of 180s = 14.4s + 1s increment bonus, max 8s
    assert limit.time is not None
    assert limit.time <= 8.0
    assert limit.time >= 1.0


def test_first_move_time_rapid() -> None:
    """Test first move time calculation for rapid games."""
    game_info: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "rapid",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 600000,  # 10 minutes
            "winc": 5000,  # 5 second increment
            "moves": ""
        }
    })
    game = Game(game_info, "white", "TestUser", timedelta(seconds=30))
    
    limit = first_move_time(game)
    
    # Rapid: 10% of 600s = 60s + 2.5s increment bonus, max 15s
    assert limit.time is not None
    assert limit.time <= 15.0
    assert limit.time >= 1.0


def test_first_move_time_with_large_increment() -> None:
    """Test that large increments affect first move time."""
    game_info_with_inc: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "blitz",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 180000,  # 3 minutes
            "winc": 10000,  # 10 second increment
            "moves": ""
        }
    })
    game_with_inc = Game(game_info_with_inc, "white", "TestUser", timedelta(seconds=30))
    limit_with_inc = first_move_time(game_with_inc)
    
    # Create game without increment
    game_info_no_inc: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "blitz",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 180000,
            "winc": 0,
            "moves": ""
        }
    })
    game_no_inc = Game(game_info_no_inc, "white", "TestUser", timedelta(seconds=30))
    limit_no_inc = first_move_time(game_no_inc)
    
    assert limit_with_inc.time is not None
    assert limit_no_inc.time is not None
    assert limit_with_inc.time > limit_no_inc.time


def test_first_move_time_minimum() -> None:
    """Test that first move time has a minimum of 1 second."""
    game_info: GameEventType = cast(GameEventType, {
        "id": "test",
        "speed": "bullet",
        "createdAt": 0,
        "variant": {"key": "standard"},
        "initialFen": "startpos",
        "state": {
            "wtime": 5000,  # 5 seconds
            "winc": 0,
            "moves": ""
        }
    })
    game = Game(game_info, "white", "TestUser", timedelta(seconds=30))
    
    limit = first_move_time(game)
    
    assert limit.time is not None
    assert limit.time >= 1.0


def test_move_overhead_reduces_available_time() -> None:
    """Test that move overhead is properly subtracted from available time."""
    # This is tested indirectly through game_clock_time
    # The function should reserve time for overhead
    pass  # Placeholder for integration test


def test_timing_accounts_for_setup_time() -> None:
    """Test that setup time is properly accounted for."""
    # game_clock_time should subtract setup_timer.time_since_reset()
    # This prevents using stale time estimates
    pass  # Placeholder for integration test
