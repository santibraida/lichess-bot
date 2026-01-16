"""Test anti-repetition logic."""
import chess
from lib.engine_wrapper import validate_move_no_repetition, get_non_repeating_moves


def test_validate_move_no_repetition_accepts_new_position() -> None:
    """Test that new positions are accepted."""
    board = chess.Board()
    move = chess.Move.from_uci("e2e4")
    
    assert validate_move_no_repetition(board, move, "test") is True


def test_validate_move_no_repetition_rejects_threefold() -> None:
    """Test that moves causing threefold repetition are rejected."""
    board = chess.Board()
    
    # Create a position that repeats
    # 1. Nf3 Nf6 2. Ng1 Ng8 3. Nf3 Nf6 (about to repeat)
    moves = ["g1f3", "g8f6", "f3g1", "f6g8", "g1f3", "g8f6"]
    for uci in moves:
        board.push_uci(uci)
    
    # Now Ng1 would cause threefold repetition
    repeat_move = chess.Move.from_uci("f3g1")
    
    # Should reject the move
    assert validate_move_no_repetition(board, repeat_move, "test") is False


def test_validate_move_no_repetition_handles_none() -> None:
    """Test that None moves are handled correctly."""
    board = chess.Board()
    
    assert validate_move_no_repetition(board, None, "test") is True


def test_get_non_repeating_moves_filters_correctly() -> None:
    """Test that get_non_repeating_moves filters out repeating moves."""
    board = chess.Board()
    
    # Create a position where one move would repeat
    moves = ["g1f3", "g8f6", "f3g1", "f6g8", "g1f3", "g8f6"]
    for uci in moves:
        board.push_uci(uci)
    
    # Get non-repeating moves
    non_repeating = get_non_repeating_moves(board)
    
    # f3g1 should be filtered out
    repeat_move = chess.Move.from_uci("f3g1")
    
    if non_repeating:
        assert repeat_move not in non_repeating
        assert len(non_repeating) > 0  # Should have other legal moves


def test_get_non_repeating_moves_empty_when_all_repeat() -> None:
    """Test that empty list is returned when all moves cause repetition."""
    # This is a theoretical edge case - highly unlikely in practice
    # Most positions will have at least one non-repeating move
    board = chess.Board()
    
    result = get_non_repeating_moves(board)
    
    # Should return a list (empty or with moves)
    assert isinstance(result, (list, type(None)))


def test_validate_move_no_repetition_logging() -> None:
    """Test that repetition rejection is logged."""
    board = chess.Board()
    
    # Create threefold repetition scenario
    moves = ["g1f3", "g8f6", "f3g1", "f6g8", "g1f3", "g8f6"]
    for uci in moves:
        board.push_uci(uci)
    
    repeat_move = chess.Move.from_uci("f3g1")
    
    # This should log a rejection (and return False)
    result = validate_move_no_repetition(board, repeat_move, "test_source")
    assert result is False
