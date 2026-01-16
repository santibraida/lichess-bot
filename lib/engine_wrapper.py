"""Provides communication with the engine."""
from __future__ import annotations
import os
import chess.engine
import chess.polyglot
import chess.syzygy
import chess.gaviota
import chess
import subprocess
import logging
import datetime
import time
import random
import math
import contextlib
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any
from lib import model, lichess
from lib.config import Configuration, change_value_to_list
from lib.timer import Timer, msec, seconds, msec_str, sec_str, to_seconds
from lib.lichess_types import (ReadableType, LichessEGTBMoveType, OPTIONS_GO_EGTB_TYPE, OPTIONS_TYPE,
                       COMMANDS_TYPE, MOVE, InfoStrDict, InfoDictKeys, InfoDictValue, GO_COMMANDS_TYPE, EGTPATH_TYPE,
                       ENGINE_INPUT_ARGS_TYPE, ENGINE_INPUT_KWARGS_TYPE, LichessPvType, OnlineType, OnlineMoveType)
from extra_game_handlers import game_specific_options
from operator import itemgetter
from typing import Any, Literal, cast
from types import TracebackType


logger = logging.getLogger(__name__)

out_of_online_opening_book_moves: Counter[str] = Counter()


class GameEndingError(Exception):
    """Raised when the game must end due to an error."""


def create_engine(engine_config: Configuration, game: model.Game | None = None) -> EngineWrapper:
    """
    Create the engine.

    Use in a with-block to automatically close the engine when exiting the game.

    :param engine_config: The options for the engine.
    :param game: The game to create the engine from.
    :return: An engine. Either UCI, XBoard, or Homemade.
    """
    cfg = engine_config.engine
    engine_path: str = os.path.abspath(os.path.join(cfg.dir, cfg.name))  # type: ignore[arg-type]
    engine_type = cfg.protocol
    commands: list[str] = []
    if cfg.interpreter:
        commands.append(cfg.interpreter)
        commands.extend(cfg.interpreter_options)
    commands.append(engine_path)
    if cfg.engine_options:
        for k, v in cfg.engine_options.items():
            commands.append(f"--{k}={v}" if v is not None else f"--{k}")

    stderr = None if cfg.silence_stderr else subprocess.DEVNULL

    engine: type[UCIEngine | XBoardEngine | MinimalEngine]
    if engine_type == "xboard":
        engine = XBoardEngine
    elif engine_type == "uci":
        engine = UCIEngine
    elif engine_type == "homemade":
        engine = get_homemade_engine(cfg.name)
    else:
        raise ValueError(
            f"    Invalid engine type: {engine_type}. Expected xboard, uci, or homemade.")
    options = remove_managed_options(cfg.lookup(f"{engine_type}_options") or Configuration({}))
    logger.debug(f"Starting engine: {commands}")
    return engine(commands, options, stderr, cfg.draw_or_resign, game, cfg.debug,
                  cwd=cfg.working_dir)


def remove_managed_options(config: Configuration) -> OPTIONS_GO_EGTB_TYPE:
    """Remove the options managed by python-chess."""
    def is_managed(key: str) -> bool:
        return chess.engine.Option(key, "", None, None, None, None).is_managed()

    return {name: value for (name, value) in config.items() if not is_managed(name)}


PONDERPV_CHARACTERS = 6  # The length of ", Pv: ".


class EngineWrapper:
    """A wrapper used by all engines (UCI, XBoard, Homemade)."""

    def __init__(self, options: OPTIONS_GO_EGTB_TYPE, draw_or_resign: Configuration) -> None:
        """
        Initialize the values of the wrapper used by all engines (UCI, XBoard, Homemade).

        :param options: The options to send to the engine.
        :param draw_or_resign: Options on whether the bot should resign or offer draws.
        """
        self.engine: chess.engine.SimpleEngine | FillerEngine
        self.scores: list[chess.engine.PovScore] = []
        self.draw_or_resign = draw_or_resign
        self.go_commands = Configuration(cast(GO_COMMANDS_TYPE, options.pop("go_commands", {})) or {})
        self.move_commentary: list[InfoStrDict] = []
        self.comment_start_index = -1

    def configure(self, options: OPTIONS_GO_EGTB_TYPE, game: model.Game | None) -> None:
        """
        Send configurations to the engine.

        :param options: A dictionary of strings to option values.

        Raises chess.engine.EngineError if an option is sent that the engine does not support.
        """
        try:
            extra_options = {} if game is None else game_specific_options(game)
            self.engine.configure(cast(OPTIONS_TYPE, options | extra_options))
        except Exception:
            self.engine.close()
            raise

    def __enter__(self) -> EngineWrapper:  # noqa: PYI034 (return Self not available until 3.11)
        """Enter context so engine communication will be properly shutdown."""
        self.engine.__enter__()
        return self

    def __exit__(self, exc_type: type[BaseException] | None,
                 exc_value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        """Exit context and allow engine to shutdown nicely if there was no exception."""
        if exc_type is None:
            self.ping()
            self.quit()
        self.engine.__exit__(exc_type, exc_value, traceback)

    def _get_external_move(self,
                           board: chess.Board,
                           game: model.Game,
                           li: lichess.Lichess,
                           engine_cfg: Configuration) -> MOVE:
        """Try to get a move from book, EGTB, or online sources."""
        polyglot_cfg = engine_cfg.polyglot
        online_moves_cfg = engine_cfg.online_moves
        draw_or_resign_cfg = engine_cfg.draw_or_resign
        lichess_bot_tbs = engine_cfg.lichess_bot_tbs

        best_move: MOVE = get_book_move(board, game, polyglot_cfg)
        
        # ANTI-REPETITION: Reject book move if it causes repetition
        if not validate_move_no_repetition(board, best_move.move, "book"):
            best_move = chess.engine.PlayResult(None, None)

        if best_move.move is None:
            best_move = get_egtb_move(board, game, lichess_bot_tbs, draw_or_resign_cfg)

        if not isinstance(best_move, list) and best_move.move is None:
            best_move = get_online_move(li, board, game, online_moves_cfg, draw_or_resign_cfg)
            
            # ANTI-REPETITION: Reject online move if it causes repetition
            if not isinstance(best_move, list) and best_move.move:
                if not validate_move_no_repetition(board, best_move.move, "online"):
                    best_move = chess.engine.PlayResult(None, None)

        return best_move

    def _handle_engine_error(self,
                             error: chess.engine.EngineError,
                             board: chess.Board,
                             game: model.Game,
                             li: lichess.Lichess) -> None:
        """Handle engine errors by logging and ending the game, then re-raising."""
        bad_move_types = (chess.IllegalMoveError, chess.InvalidMoveError)
        if not any(isinstance(e, bad_move_types) for e in error.args):
            error_msg = str(error)
            if "does not support UCI_Variant" in error_msg or "UCI_Variant" in error_msg:
                logger.error(f"Engine does not support this variant ({board.uci_variant}). Ending game.")
                logger.error(error)
                game_ender = li.abort if game.is_abortable() else li.resign
                game_ender(game.id)
                raise GameEndingError("Engine does not support variant") from error
            raise error
        logger.error("Ending game due to bot attempting an illegal move.")
        logger.error(error)
        game_ender = li.abort if game.is_abortable() else li.resign
        game_ender(game.id)
        raise GameEndingError("Illegal move attempted") from error

    def _search_for_move(self,
                         board: chess.Board,
                         game: model.Game,
                         li: lichess.Lichess,
                         setup_timer: Timer,
                         move_overhead: datetime.timedelta,
                         can_ponder: bool,
                         is_correspondence: bool,
                         correspondence_move_time: datetime.timedelta,
                         best_move: MOVE) -> MOVE | None:
        """Search for a move using the engine."""
        draw_offered = check_for_draw_offer(game)
        time_limit, can_ponder = move_time(board, game, can_ponder, setup_timer, move_overhead,
                                           is_correspondence, correspondence_move_time)

        # ANTI-REPETITION: Filter out moves that cause repetition
        non_repeating_moves = get_non_repeating_moves(board)
        if non_repeating_moves:
            best_move = non_repeating_moves if isinstance(best_move, list) else best_move
            logger.info("Restricting engine to non-repeating moves to avoid threefold repetition")

        try:
            return self.search(board, time_limit, can_ponder, draw_offered, best_move)
        except chess.engine.EngineError as error:
            self._handle_engine_error(error, board, game, li)
            # If _handle_engine_error returns (doesn't raise), re-raise the original error
            raise
        except GameEndingError:
            return None

    def _finalize_move(self,
                       best_move: chess.engine.PlayResult,
                       board: chess.Board,
                       game: model.Game,
                       li: lichess.Lichess,
                       setup_timer: Timer,
                       min_time: datetime.timedelta) -> None:
        """Finalize and send the move."""
        elapsed = setup_timer.time_since_reset()
        if elapsed < min_time:
            time.sleep(to_seconds(min_time - elapsed))

        self.add_comment(best_move, board)
        self.print_stats()
        if best_move.resigned and len(board.move_stack) >= 2:
            li.resign(game.id)
        else:
            li.make_move(game.id, best_move)

    def play_move(self,
                  board: chess.Board,
                  game: model.Game,
                  li: lichess.Lichess,
                  setup_timer: Timer,
                  move_overhead: datetime.timedelta,
                  can_ponder: bool,
                  is_correspondence: bool,
                  correspondence_move_time: datetime.timedelta,
                  engine_cfg: Configuration,
                  min_time: datetime.timedelta) -> None:
        """
        Play a move.

        :param board: The current position.
        :param game: The game that the bot is playing.
        :param li: Provides communication with lichess.org.
        :param setup_timer: Timer for tracking move setup time.
        :param move_overhead: The time it takes to communicate between the engine and lichess.org.
        :param can_ponder: Whether the engine is allowed to ponder.
        :param is_correspondence: Whether this is a correspondence or unlimited game.
        :param correspondence_move_time: The time the engine will think if `is_correspondence` is true.
        :param engine_cfg: Options for external moves (e.g. from an opening book), and for engine resignation and draw offers.
        :param min_time: Minimum time to spend, in seconds.
        """
        best_move = self._get_external_move(board, game, li, engine_cfg)

        if isinstance(best_move, list) or best_move.move is None:
            search_result = self._search_for_move(board, game, li, setup_timer, move_overhead,
                                                   can_ponder, is_correspondence,
                                                   correspondence_move_time, best_move)
            if search_result is None:
                return
            best_move = search_result

        # At this point best_move is guaranteed to be a PlayResult with a valid move
        self._finalize_move(cast(chess.engine.PlayResult, best_move), board, game, li, setup_timer, min_time)

    def add_go_commands(self, time_limit: chess.engine.Limit) -> chess.engine.Limit:
        """Add extra commands to send to the engine. For example, to search for 1000 nodes or up to depth 10."""
        movetime_cfg = self.go_commands.movetime
        if movetime_cfg is not None:
            movetime = msec(movetime_cfg)
            if time_limit.time is None or seconds(time_limit.time) > movetime:
                time_limit.time = to_seconds(movetime)
        time_limit.depth = self.go_commands.depth
        time_limit.nodes = self.go_commands.nodes
        return time_limit

    def offer_draw_or_resign(self, result: chess.engine.PlayResult, board: chess.Board) -> chess.engine.PlayResult:
        """Offer draw or resign depending on the score of the engine."""
        def actual(score: chess.engine.PovScore) -> int:
            return score.relative.score(mate_score=40000)

        can_offer_draw = self.draw_or_resign.offer_draw_enabled
        draw_offer_moves = self.draw_or_resign.offer_draw_moves
        draw_score_range: int = self.draw_or_resign.offer_draw_score
        draw_max_piece_count = self.draw_or_resign.offer_draw_pieces
        pieces_on_board = chess.popcount(board.occupied)
        enough_pieces_captured = pieces_on_board <= draw_max_piece_count
        if can_offer_draw and len(self.scores) >= draw_offer_moves and enough_pieces_captured:
            scores = self.scores[-draw_offer_moves:]

            def score_near_draw(score: chess.engine.PovScore) -> bool:
                return abs(actual(score)) <= draw_score_range
            if len(scores) == len(list(filter(score_near_draw, scores))):
                result.draw_offered = True

        resign_enabled = self.draw_or_resign.resign_enabled
        min_moves_for_resign = self.draw_or_resign.resign_moves
        resign_score: int = self.draw_or_resign.resign_score
        if resign_enabled and len(self.scores) >= min_moves_for_resign:
            scores = self.scores[-min_moves_for_resign:]

            def score_near_loss(score: chess.engine.PovScore) -> bool:
                return actual(score) <= resign_score
            if len(scores) == len(list(filter(score_near_loss, scores))):
                result.resigned = True
        return result

    def search(self, board: chess.Board, time_limit: chess.engine.Limit, ponder: bool, draw_offered: bool,
               root_moves: MOVE) -> chess.engine.PlayResult:
        """
        Tell the engine to search.

        :param board: The current position.
        :param time_limit: Conditions for how long the engine can search (e.g. we have 10 seconds and search up to depth 10).
        :param ponder: Whether the engine can ponder.
        :param draw_offered: Whether the bot was offered a draw.
        :param root_moves: If it is a list, the engine will only play a move that is in `root_moves`.
        :return: The move to play.
        """
        time_limit = self.add_go_commands(time_limit)
        result = self.engine.play(board,
                                  time_limit,
                                  info=chess.engine.INFO_ALL,
                                  ponder=ponder,
                                  draw_offered=draw_offered,
                                  root_moves=root_moves if isinstance(root_moves, list) else None)
        
        # Use null_score to have no effect on draw/resign decisions
        null_score = chess.engine.PovScore(chess.engine.Mate(1), board.turn)
        self.scores.append(result.info.get("score", null_score))
        return self.offer_draw_or_resign(result, board)

    def comment_index(self, move_stack_index: int) -> int:
        """
        Get the index of a move for use in `comment_for_board_index`.

        :param move_stack_index: The move number.
        :return: The index of the move in `self.move_commentary`.
        """
        if self.comment_start_index < 0:
            return -1
        return move_stack_index - self.comment_start_index

    def comment_for_board_index(self, index: int) -> InfoStrDict:
        """
        Get the engine comments for a specific move.

        :param index: The move number.
        :return: The move comments.
        """
        no_info: InfoStrDict = {}
        comment_index = self.comment_index(index)
        if comment_index < 0 or comment_index % 2 != 0:
            return no_info

        try:
            return self.move_commentary[comment_index // 2]
        except IndexError:
            return no_info

    def add_comment(self, move: chess.engine.PlayResult, board: chess.Board) -> None:
        """
        Store the move's comments.

        :param move: The move. Contains the comments in `move.info`.
        :param board: The current position.
        """
        if self.comment_start_index < 0:
            self.comment_start_index = len(board.move_stack)
        move_info = cast(InfoStrDict, dict(move.info.copy() if move.info else {}))
        if "pv" in move_info and move.info and "pv" in move.info:
            move_info["ponderpv"] = board.variation_san(move.info["pv"])
        if "refutation" in move_info and move.info and "refutation" in move.info:
            move_info["refutation"] = board.variation_san(move.info["refutation"])
        if "currmove" in move_info and move.info and "currmove" in move.info:
            move_info["currmove"] = board.san(move.info["currmove"])
        self.move_commentary.append(move_info)

    def discard_last_move_commentary(self) -> None:
        """
        Remove the commentary for the last move, if any.

        Used after allowing an opponent to take back a move.
        """
        with contextlib.suppress(IndexError):
            self.move_commentary.pop()

    def print_stats(self) -> None:
        """Print the engine stats."""
        for line in self.get_stats():
            logger.info(line)

    def readable_score(self, relative_score: chess.engine.PovScore) -> str:
        """Convert the score to a more human-readable format."""
        score = relative_score.relative
        cp_score = score.score()
        if cp_score is None:
            str_score = f"#{score.mate()}"
        else:
            str_score = str(round(cp_score / 100, 2))
        return str_score

    def readable_wdl(self, wdl: chess.engine.PovWdl) -> str:
        """Convert the WDL score to a percentage, so it is more human-readable."""
        wdl_percentage = round(wdl.relative.expectation() * 100, 1)
        return f"{wdl_percentage}%"

    def readable_time(self, number: int) -> str:
        """Convert time given as a number into minutes and seconds, so it is more human-readable. e.g. 123 -> 2m 3s."""
        minutes, seconds = divmod(number, 60)
        if minutes >= 1:
            return f"{minutes:0.0f}m {seconds:0.1f}s"
        else:
            return f"{seconds:0.1f}s"

    def readable_number(self, number: int) -> str:
        """Convert number to a more human-readable format. e.g. 123456789 -> 123M."""
        if number >= 1e9:
            return f"{round(number / 1e9, 1)}B"
        if number >= 1e6:
            return f"{round(number / 1e6, 1)}M"
        if number >= 1e3:
            return f"{round(number / 1e3, 1)}K"
        return str(number)

    def to_readable_value(self, stat: InfoDictKeys, info: InfoStrDict) -> str:
        """Change a value to a more human-readable format."""
        readable: ReadableType = {"Evaluation": self.readable_score, "Winrate": self.readable_wdl,
                                  "Hashfull": lambda x: f"{round(x / 10, 1)}%", "Nodes": self.readable_number,
                                  "Speed": lambda x: f"{self.readable_number(x)}nps", "Tbhits": self.readable_number,
                                  "Cpuload": lambda x: f"{round(x / 10, 1)}%", "Movetime": self.readable_time}

        def identity(x: InfoDictValue) -> str:
            return str(x)

        func = cast(Callable[[InfoDictValue], str], readable.get(stat, identity))
        return str(func(info.get(stat, "")))

    def _truncate_pv_for_chat(self, info: InfoStrDict, stats: list[str]) -> None:
        """Truncate PV to fit within chat message length limit."""
        bot_stats = [f"{stat}: {self.to_readable_value(cast(InfoDictKeys, stat), info)}"
                     for stat in stats if stat in info and stat != "FormattedPv"]
        len_bot_stats = len(", ".join(bot_stats)) + PONDERPV_CHARACTERS
        ponder_pv = info.get("FormattedPv", "").split()
        try:
            while len(" ".join(ponder_pv)) + len_bot_stats > lichess.MAX_CHAT_MESSAGE_LEN:
                ponder_pv.pop()
            if ponder_pv[-1].endswith("."):
                ponder_pv.pop()
            info["FormattedPv"] = " ".join(ponder_pv)
        except IndexError:
            pass
        if not info.get("FormattedPv"):
            info.pop("FormattedPv")

    def _prepare_readable_info(self, info: InfoStrDict) -> InfoStrDict:
        """Convert info keys and values to readable format."""
        def to_readable_item(stat: InfoDictKeys, value: InfoDictValue) -> tuple[InfoDictKeys, InfoDictValue]:
            readable = {"wdl": "winrate", "ponderpv": "PV", "nps": "speed", "score": "evaluation", "time": "movetime"}
            stat = cast(InfoDictKeys, readable.get(stat, stat))
            if stat == "string" and isinstance(value, str) and value.startswith("lichess-bot-source:"):
                stat = "Source"
                value = value.split(":", 1)[1]
            return cast(InfoDictKeys, stat.title()), value

        readable_info = cast(InfoStrDict, dict(to_readable_item(cast(InfoDictKeys, key), cast(InfoDictValue, value))
                                               for (key, value) in info.items()))
        if "Source" not in readable_info:
            readable_info["Source"] = "Engine"
        return readable_info

    def get_stats(self, for_chat: bool = False) -> list[str]:
        """
        Get the stats returned by the engine.

        :param for_chat: Whether the stats will be sent to the game chat, which has a 140 character limit.
        """
        can_index = self.move_commentary and self.move_commentary[-1]
        info: InfoStrDict = self.move_commentary[-1].copy() if can_index else {}
        
        info = self._prepare_readable_info(info)
        stats = ["Source", "Evaluation", "Winrate", "Depth", "Nodes", "Speed", "FormattedPv"]
        
        if for_chat and "FormattedPv" in info:
            self._truncate_pv_for_chat(info, stats)
        
        return [f"{stat}: {self.to_readable_value(cast(InfoDictKeys, stat), info)}" for stat in stats if stat in info]

    def get_opponent_info(self, game: model.Game) -> None:
        """Get the opponent's information and sends it to the engine."""
        opponent = chess.engine.Opponent(name=game.opponent.name,
                                         title=game.opponent.title,
                                         rating=game.opponent.rating,
                                         is_engine=game.opponent.is_bot)
        self.engine.send_opponent_information(opponent=opponent, engine_rating=game.me.rating)

    def name(self) -> str:
        """Get the name of the engine."""
        return self.engine.id["name"]

    def get_pid(self) -> str:
        """Get the pid of the engine."""
        pid = "?"
        if self.engine.transport is not None:
            pid = str(self.engine.transport.get_pid())
        return pid

    def ping(self) -> None:
        """Ping the engine."""
        self.engine.ping()

    def send_game_result(self, game: model.Game, board: chess.Board) -> None:
        """
        Inform engine of the game ending.

        :param game: The final game state from lichess.
        :param board: The final board state.
        """
        termination = game.state.get("status")
        winner = game.state.get("winner")
        winning_color = chess.WHITE if winner == "white" else chess.BLACK

        if termination == model.Termination.MATE:
            self.engine.send_game_result(board)
        elif termination == model.Termination.RESIGN:
            resigner = "White" if winner == "black" else "Black"
            self.engine.send_game_result(board, winning_color, f"{resigner} resigned")
        elif termination == model.Termination.ABORT:
            self.engine.send_game_result(board, None, "Game aborted", False)
        elif termination == model.Termination.DRAW:
            draw_reason = None if board.is_game_over(claim_draw=True) else "Draw by agreement"
            self.engine.send_game_result(board, None, draw_reason)
        elif termination == model.Termination.TIMEOUT:
            if winner:
                self.engine.send_game_result(board, winning_color, "Time forfeiture")
            else:
                self.engine.send_game_result(board, None, "Time out with insufficient material")
        else:
            self.engine.send_game_result(board, None, termination)

    def quit(self) -> None:
        """Tell the engine to shut down."""
        self.engine.quit()


class UCIEngine(EngineWrapper):
    """The class used to communicate with UCI engines."""

    def __init__(self, commands: COMMANDS_TYPE, options: OPTIONS_GO_EGTB_TYPE, stderr: int | None,
                 draw_or_resign: Configuration, game: model.Game | None, debug: bool,
                 **popen_args: str) -> None:
        """
        Communicate with UCI engines.

        :param commands: The engine path and commands to send to the engine. e.g. ["engines/engine.exe", "--option1=value1"]
        :param options: The options to send to the engine.
        :param stderr: Whether we should silence the stderr.
        :param draw_or_resign: Options on whether the bot should resign or offer draws.
        :param game: The first Game message from the game stream.
        :param debug: Whether to debug or not.
        :param popen_args: The cwd of the engine.
        """
        super().__init__(options, draw_or_resign)
        self.engine = chess.engine.SimpleEngine.popen_uci(commands, timeout=60., debug=debug, setpgrp=True, stderr=stderr,
                                                          **popen_args)
        self.configure(options, game)


class XBoardEngine(EngineWrapper):
    """The class used to communicate with XBoard engines."""

    def __init__(self, commands: COMMANDS_TYPE, options: OPTIONS_GO_EGTB_TYPE, stderr: int | None,
                 draw_or_resign: Configuration, game: model.Game | None, debug: bool,
                 **popen_args: str) -> None:
        """
        Communicate with XBoard engines.

        :param commands: The engine path and commands to send to the engine. e.g. ["engines/engine.exe", "--option1=value1"]
        :param options: The options to send to the engine.
        :param stderr: Whether we should silence the stderr.
        :param draw_or_resign: Options on whether the bot should resign or offer draws.
        :param game: The first Game message from the game stream.
        :param debug: Whether to debug or not.
        :param popen_args: The cwd of the engine.
        """
        super().__init__(options, draw_or_resign)
        self.engine = chess.engine.SimpleEngine.popen_xboard(commands, timeout=60., debug=debug, setpgrp=True,
                                                             stderr=stderr, **popen_args)
        egt_paths = cast(EGTPATH_TYPE, options.pop("egtpath", {}) or {})
        protocol = cast(chess.engine.XBoardProtocol, self.engine.protocol)
        egt_features = protocol.features.get("egt", "")
        if isinstance(egt_features, str):
            egt_types_from_engine = egt_features.split(",")
            for egt_type in filter(None, egt_types_from_engine):
                if egt_type in egt_paths:
                    options[f"egtpath {egt_type}"] = egt_paths[egt_type]
                else:
                    logger.debug(f"No paths found for egt type: {egt_type}.")
        self.configure(options, game)


class MinimalEngine(EngineWrapper):
    """
    Subclass this to prevent a few random errors.

    Even though MinimalEngine extends EngineWrapper,
    you don't have to actually wrap an engine.

    At minimum, just implement `search`,
    however you can also change other methods like
    `notify`, etc.
    """

    def __init__(self, commands: COMMANDS_TYPE, options: OPTIONS_GO_EGTB_TYPE, stderr: int | None,  # noqa: ARG002
                 draw_or_resign: Configuration, game: model.Game | None, debug: bool,  # noqa: ARG002
                 **popen_args: str) -> None:  # noqa: ARG002 Unused argument popen_args
        """
        Initialize the values of the engine that all homemade engines inherit.

        :param options: The options to send to the engine.
        :param draw_or_resign: Options on whether the bot should resign or offer draws.
        """
        super().__init__(options, draw_or_resign)
        self.engine_name = self.__class__.__name__
        self.engine = FillerEngine(self, name=self.engine_name)

    def get_pid(self) -> str:
        """Homemade engines don't have a pid, so we return a question mark."""
        return "?"

    def search(self, board: chess.Board, time_limit: chess.engine.Limit, ponder: bool, draw_offered: bool,
               root_moves: MOVE) -> chess.engine.PlayResult:
        """
        Choose a move.

        The method to be implemented in your homemade engine.
        NOTE: This method must return an instance of "chess.engine.PlayResult"
        """
        raise NotImplementedError("The search method is not implemented")

    def notify(self, method_name: str, *args: ENGINE_INPUT_ARGS_TYPE, **kwargs: ENGINE_INPUT_KWARGS_TYPE
               ) -> Any:
        """
        Enable the use of `self.engine.option1`.

        The EngineWrapper class sometimes calls methods on "self.engine".

        "self.engine" is a filler property that notifies <self>
        whenever an attribute is called.

        Nothing happens unless the main engine does something.

        Simply put, the following code is equivalent
        self.engine.<method_name>(<*args>, <**kwargs>)
        self.notify(<method_name>, <*args>, <**kwargs>)
        """


class FillerEngine:
    """
    Not meant to be an actual engine.

    This is only used to provide the property "self.engine"
    in "MinimalEngine" which extends "EngineWrapper"
    """

    def __init__(self, main_engine: MinimalEngine, name: str = "") -> None:
        """:param name: The name to send to the chat."""
        self.id = {"name": name}
        self.name = name
        self.main_engine = main_engine

    def __getattr__(self, method_name: str) -> Any:
        """Provide the property `self.engine`."""
        main_engine = self.main_engine

        # These types aren't tested by mypy.
        def method(*args: ENGINE_INPUT_ARGS_TYPE, **kwargs: ENGINE_INPUT_KWARGS_TYPE) -> Any:
            nonlocal main_engine
            nonlocal method_name
            return main_engine.notify(method_name, *args, **kwargs)

        return method


test_suffix = "-for-lichess-bot-testing-only"


def get_homemade_engine(name: str) -> type[MinimalEngine]:
    """
    Get the homemade engine with name `name`. e.g. If `name` is `RandomMove` then we will return `homemade.RandomMove`.

    :param name: The name of the homemade engine.
    :return: The engine with this name.
    """
    import homemade
    from test_bot import homemade as test_homemade
    engine: type[MinimalEngine]
    if name.endswith(test_suffix):  # Test only.
        engine = getattr(test_homemade, name.removesuffix(test_suffix))
    else:
        engine = getattr(homemade, name)
    return engine


def move_time(board: chess.Board,
              game: model.Game,
              can_ponder: bool,
              setup_timer: Timer,
              move_overhead: datetime.timedelta,
              is_correspondence: bool,
              correspondence_move_time: datetime.timedelta) -> tuple[chess.engine.Limit, bool]:
    """
    Determine the game clock settings for the current move.

    :param Board: The current position.
    :param game: Information about the current game.
    :param setup_timer: How much time has passed since receiving the opponent's move.
    :param move_overhead: How much time it takes to communicate with lichess.
    :param can_ponder: Whether the bot is allowed to ponder after choosing a move.
    :param is_correspondence: Whether the current game is a correspondence game.
    :param correspondence_move_time: How much time to use for this move it it is a correspondence game.
    :return: The time to choose a move and whether the bot can ponder after the move.
    """
    if len(board.move_stack) < 2:
        return first_move_time(game), False  # No pondering after the first move since a new clock starts afterwards.
    if is_correspondence:
        return single_move_time(board, game, correspondence_move_time, setup_timer, move_overhead), can_ponder
    return game_clock_time(board, game, setup_timer, move_overhead), can_ponder


def wbtime(board: chess.Board) -> Literal["wtime", "btime"]:
    """Return `wtime` if it is white's turn to move else `btime`."""
    return "wtime" if board.turn == chess.WHITE else "btime"


def wbinc(board: chess.Board) -> Literal["winc", "binc"]:
    """Return `winc` if it is white's turn to move else `binc`."""
    return "winc" if board.turn == chess.WHITE else "binc"


def single_move_time(board: chess.Board, game: model.Game, search_time: datetime.timedelta,
                     setup_timer: Timer, move_overhead: datetime.timedelta) -> chess.engine.Limit:
    """
    Calculate time to search in correspondence games.

    :param board: The current positions.
    :param game: The game that the bot is playing.
    :param search_time: How long the engine should search.
    :param setup_timer: How much time has passed since receiving the opponent's move.
    :param move_overhead: The time it takes to communicate between the engine and lichess-bot.
    :return: The time to choose a move.
    """
    pre_move_time = setup_timer.time_since_reset()
    overhead = pre_move_time + move_overhead
    clock_time = max(msec(1), msec(game.state.get(wbtime(board), 0)) - overhead)
    search_time = min(search_time, clock_time)
    logger.info(f"Searching for time {sec_str(search_time)} seconds for game {game.id}")
    return chess.engine.Limit(time=to_seconds(search_time), clock_id="correspondence")


def first_move_time(game: model.Game) -> chess.engine.Limit:
    """
    Determine time limit for the first move in the game.

    :param game: The game that the bot is playing.
    :return: The time to choose the first move.
    """
    # Scale first move time based on time control
    # Lichess has 30 sec limit for first move, but we want to be conservative
    initial_time_ms = game.state.get("wtime", 60000)  # Default to 1 minute if unknown
    increment_ms = game.state.get("winc", 0)  # Get increment
    
    # For bullet/blitz: use less time (5-8% of initial)
    # For rapid/classical: can use more (up to 10%)
    # Also factor in increment - if we have good increment, we can think longer
    if initial_time_ms <= 60000:  # Bullet (1 min or less)
        time_fraction = 0.05
        max_time = 3.0
    elif initial_time_ms <= 300000:  # Blitz (up to 5 min)
        time_fraction = 0.08
        max_time = 8.0
    else:  # Rapid/Classical
        time_fraction = 0.10
        max_time = 15.0
    
    # Add increment bonus (use up to 50% of first increment for first move)
    increment_bonus = increment_ms / 2000  # Convert to seconds and halve it
    base_time = initial_time_ms * time_fraction / 1000
    first_move_seconds = max(1.0, min(max_time, base_time + increment_bonus))
    
    search_time = seconds(first_move_seconds)
    logger.info(f"Searching for time {sec_str(search_time)} seconds for game {game.id}")
    return chess.engine.Limit(time=to_seconds(search_time), clock_id="first move")


def game_clock_time(board: chess.Board,
                    game: model.Game,
                    setup_timer: Timer,
                    move_overhead: datetime.timedelta) -> chess.engine.Limit:
    """
    Get the time to play by the engine in realtime games.

    :param board: The current positions.
    :param game: The game that the bot is playing.
    :param setup_timer: How much time has passed since receiving the opponent's move.
    :param move_overhead: The time it takes to communicate between the engine and lichess-bot.
    :return: The time to play a move.
    """
    pre_move_time = setup_timer.time_since_reset()
    overhead = pre_move_time + move_overhead
    times = {"wtime": msec(game.state.get("wtime", 0)), "btime": msec(game.state.get("btime", 0))}
    side = wbtime(board)
    times[side] = max(msec(1), times[side] - overhead)
    logger.info(f"Searching for wtime {msec_str(times['wtime'])} btime {msec_str(times['btime'])} for game {game.id}")
    return chess.engine.Limit(white_clock=to_seconds(times["wtime"]),
                              black_clock=to_seconds(times["btime"]),
                              white_inc=to_seconds(msec(game.state.get("winc", 0))),
                              black_inc=to_seconds(msec(game.state.get("binc", 0))),
                              clock_id="real time")


def check_for_draw_offer(game: model.Game) -> bool:
    """Check if the bot was offered a draw."""
    return bool(game.state.get(f"{game.opponent_color[0]}draw"))


def validate_move_no_repetition(board: chess.Board, move: chess.Move | None, move_source: str) -> bool:
    """
    Check if a move causes repetition. Returns True if move is valid (no repetition).
    
    :param board: Current board position
    :param move: Move to validate
    :param move_source: Name of source (for logging) like "book" or "online"
    :return: True if move is valid, False if it causes repetition
    """
    if not move or not board.is_repetition(2):
        return True  # No move to check or position not yet repeated twice
    
    board.push(move)
    causes_repetition = board.is_repetition(2)
    board.pop()
    
    if causes_repetition:
        logger.info(f"Rejecting {move_source} move {move} - causes repetition")
        return False
    return True


def get_non_repeating_moves(board: chess.Board) -> list[chess.Move] | None:
    """
    Get list of legal moves that don't cause a repetition.
    
    Returns None if all moves cause repetition (forced draw).
    Returns list of non-repeating moves otherwise.
    
    Checks for positions that have occurred twice - preventing threefold repetition.
    """
    # Check if we're in danger of repetition (position seen twice already)
    # Use is_repetition(2) which returns True if position occurred 2+ times
    check_repetition = board.is_repetition(2)
    
    if not check_repetition:
        # Position has not repeated twice yet - no filtering needed
        return None
    
    logger.info("Position has occurred twice - filtering moves to avoid threefold repetition...")
    non_repeating_moves: list[chess.Move] = []
    all_moves = list(board.legal_moves)
    
    for move in all_moves:
        board.push(move)
        # Block any move that would cause threefold repetition
        causes_repetition = board.is_repetition(2)
        board.pop()
        
        if not causes_repetition:
            non_repeating_moves.append(move)
    
    if non_repeating_moves:
        logger.info(f"Filtered repetitions: {len(non_repeating_moves)}/{len(all_moves)} moves avoid repetition")
        return non_repeating_moves
    else:
        logger.warning("All legal moves lead to repetition - accepting forced draw")
        return None


def _calculate_weight_scalar(normalization: str, weights: list[int]) -> float:
    """Calculate the normalization scalar for polyglot book weights."""
    if normalization == "sum" and weights:
        return sum(weights)
    elif normalization == "max" and weights:
        return max(weights)
    else:
        return 100.0


def _select_book_move(reader: chess.polyglot.MemoryMappedReader,
                      board: chess.Board,
                      selection: str,
                      min_weight: float) -> chess.Move | None:
    """Select a move from the opening book based on selection strategy."""
    try:
        if selection == "weighted_random":
            return reader.weighted_choice(board).move
        elif selection == "uniform_random":
            return reader.choice(board, minimum_weight=int(min_weight)).move
        elif selection == "best_move":
            return reader.find(board, minimum_weight=int(min_weight)).move
    except IndexError:
        # python-chess raises "IndexError" if no entries found.
        return None
    return None


def get_book_move(board: chess.Board, game: model.Game,
                  polyglot_cfg: Configuration) -> chess.engine.PlayResult:
    """Get a move from an opening book."""
    no_book_move = chess.engine.PlayResult(None, None)
    use_book = polyglot_cfg.enabled
    max_game_length = polyglot_cfg.max_depth * 2 - 1
    if not use_book or len(board.move_stack) > max_game_length:
        return no_book_move

    if board.chess960:
        variant = "chess960"
    else:
        variant = "standard" if board.uci_variant == "chess" else str(board.uci_variant)

    change_value_to_list(polyglot_cfg.config, "book", key=variant)
    books = polyglot_cfg.book.lookup(variant)

    for book in books:
        with chess.polyglot.open_reader(book) as reader:
            weights = [entry.weight for entry in reader.find_all(board)]
            scalar = _calculate_weight_scalar(polyglot_cfg.normalization, weights)
            min_weight = polyglot_cfg.min_weight * scalar / 100
            move = _select_book_move(reader, board, polyglot_cfg.selection, min_weight)

            if move is not None:
                logger.info(f"Got move {move} from book {book} for game {game.id}")
                return chess.engine.PlayResult(move, None, {"string": "lichess-bot-source:Opening Book"})

    return no_book_move


def get_online_move(li: lichess.Lichess, board: chess.Board, game: model.Game, online_moves_cfg: Configuration,
                    draw_or_resign_cfg: Configuration) -> chess.engine.PlayResult | list[chess.Move]:
    """
    Get a move from an online source.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    online_egtb_cfg = online_moves_cfg.online_egtb
    best_move, wdl, comment = get_online_egtb_move(li, board, game, online_egtb_cfg)
    if best_move is not None:
        can_offer_draw = draw_or_resign_cfg.offer_draw_enabled
        offer_draw_for_zero = draw_or_resign_cfg.offer_draw_for_egtb_zero
        offer_draw = can_offer_draw and offer_draw_for_zero and wdl == 0

        can_resign = draw_or_resign_cfg.resign_enabled
        resign_on_egtb_loss = draw_or_resign_cfg.resign_for_egtb_minus_two
        resign = can_resign and resign_on_egtb_loss and wdl == -2

        wdl_to_score = {2: 9900, 1: 500, 0: 0, -1: -500, -2: -9900}
        comment["score"] = chess.engine.PovScore(chess.engine.Cp(wdl_to_score[wdl]), board.turn)
        if isinstance(best_move, str):
            return chess.engine.PlayResult(chess.Move.from_uci(best_move),
                                           None,
                                           comment,
                                           draw_offered=offer_draw,
                                           resigned=resign)
        return [chess.Move.from_uci(move) for move in best_move]

    max_out_of_book_moves = online_moves_cfg.max_out_of_book_moves
    max_opening_moves = online_moves_cfg.max_depth * 2 - 1
    game_moves = len(board.move_stack)
    if game_moves > max_opening_moves or out_of_online_opening_book_moves[game.id] >= max_out_of_book_moves:
        return chess.engine.PlayResult(None, None)

    chessdb_cfg = online_moves_cfg.chessdb_book
    lichess_cloud_cfg = online_moves_cfg.lichess_cloud_analysis
    opening_explorer_cfg = online_moves_cfg.lichess_opening_explorer

    for online_source, cfg in ((get_chessdb_move, chessdb_cfg),
                               (get_lichess_cloud_move, lichess_cloud_cfg),
                               (get_opening_explorer_move, opening_explorer_cfg)):
        best_move, comment = online_source(li, board, game, cfg)
        if best_move:
            return chess.engine.PlayResult(chess.Move.from_uci(best_move), None, comment)

    out_of_online_opening_book_moves[game.id] += 1
    used_opening_books = chessdb_cfg.enabled or lichess_cloud_cfg.enabled or opening_explorer_cfg.enabled
    if out_of_online_opening_book_moves[game.id] == max_out_of_book_moves and used_opening_books:
        logger.info(f"Will stop using online opening books for game {game.id}.")
    return chess.engine.PlayResult(None, None)


def _parse_chessdb_best_move(data: OnlineType, board: chess.Board, game: model.Game,
                             min_depth: int) -> tuple[str | None, chess.engine.InfoDict]:
    """Parse ChessDB response for 'best' quality move."""
    depth = data.get("depth", 0)
    if depth < min_depth:
        return None, {}
    
    score = data.get("score", 0)
    pv = data.get("pv", [])
    if not pv:
        return None, {}
    
    move = pv[0]
    comment: chess.engine.InfoDict = {
        "score": chess.engine.PovScore(chess.engine.Cp(score), board.turn),
        "depth": depth,
        "pv": list(map(chess.Move.from_uci, pv)),
        "string": "lichess-bot-source:ChessDB"
    }
    logger.info(f"Got move {move} from chessdb.cn (depth: {depth}, score: {score}) for game {game.id}")
    return move, comment


def _parse_chessdb_move(data: OnlineType, game: model.Game) -> tuple[str | None, chess.engine.InfoDict]:
    """Parse ChessDB response for 'good' or 'all' quality move."""
    move = data.get("move")
    if move:
        logger.info(f"Got move {move} from chessdb.cn for game {game.id}")
        return move, {}
    return None, {}


def get_chessdb_move(li: lichess.Lichess, board: chess.Board, game: model.Game,
                     chessdb_cfg: Configuration) -> tuple[str | None, chess.engine.InfoDict]:
    """Get a move from chessdb.cn's opening book."""
    use_chessdb = chessdb_cfg.enabled
    time_left = msec(game.state.get(wbtime(board), 0))
    min_time = seconds(chessdb_cfg.min_time)
    max_time = seconds(chessdb_cfg.max_time)
    if not use_chessdb or time_left < min_time or game.clock_initial > max_time or board.uci_variant != "chess":
        return None, {}

    site = "https://www.chessdb.cn/cdb.php"
    quality = chessdb_cfg.move_quality
    action = {"best": "querypv", "good": "querybest", "all": "query"}
    
    with contextlib.suppress(Exception):
        params: dict[str, str | int] = {"action": action[quality], "board": board.fen(), "json": 1}
        data = li.online_book_get(site, params=params)
        if data.get("status") == "ok":
            if quality == "best":
                return _parse_chessdb_best_move(data, board, game, chessdb_cfg.min_depth)
            else:
                return _parse_chessdb_move(data, game)
    
    return None, {}


def _filter_cloud_pvs_by_score(pvs_list: list[LichessPvType], best_eval: int, max_difference: int, side: str) -> list[LichessPvType]:
    """Filter PVs list based on score difference from best evaluation."""
    if side == "wtime":
        return list(filter(lambda pv: pv.get("cp", 0) >= best_eval - max_difference, pvs_list))
    else:
        return list(filter(lambda pv: pv.get("cp", 0) <= best_eval + max_difference, pvs_list))


def _parse_lichess_cloud_pv(pv: LichessPvType,
                            side: str,
                            board: chess.Board,
                            depth: int,
                            knodes: int,
                            game: model.Game) -> tuple[str | None, chess.engine.InfoDict]:
    """Parse a PV from Lichess cloud analysis response."""
    moves = pv.get("moves", "")
    if not moves:
        return None, {}
    
    move = moves.split()[0]
    score = pv.get("cp", 0) if side == "wtime" else -pv.get("cp", 0)
    comment: chess.engine.InfoDict = {
        "score": chess.engine.PovScore(chess.engine.Cp(score), board.turn),
        "depth": depth,
        "nodes": knodes * 1000,
        "pv": list(map(chess.Move.from_uci, moves.split())),
        "string": "lichess-bot-source:Lichess Cloud Analysis"
    }
    logger.info(f"Got move {move} from lichess cloud analysis (depth: {depth}, score: {score}, knodes: {knodes})"
                f" for game {game.id}")
    return move, comment


def _select_cloud_pv(pvs_list: list[LichessPvType],
                     quality: str,
                     side: str,
                     max_difference: int) -> LichessPvType:
    """Select a PV from the list based on quality setting."""
    if quality == "best":
        return pvs_list[0]
    else:
        best_eval = pvs_list[0].get("cp", 0)
        filtered_pvs = _filter_cloud_pvs_by_score(pvs_list, best_eval, max_difference, side)
        return random.choice(filtered_pvs)


def get_lichess_cloud_move(li: lichess.Lichess, board: chess.Board, game: model.Game,
                           lichess_cloud_cfg: Configuration) -> tuple[str | None, chess.engine.InfoDict]:
    """Get a move from the lichess's cloud analysis."""
    side = wbtime(board)
    time_left = msec(game.state.get(side, 0))
    min_time = seconds(lichess_cloud_cfg.min_time)
    max_time = seconds(lichess_cloud_cfg.max_time)
    use_lichess_cloud = lichess_cloud_cfg.enabled
    if not use_lichess_cloud or time_left < min_time or game.clock_initial > max_time:
        return None, {}

    quality = lichess_cloud_cfg.move_quality
    multipv = 1 if quality == "best" else 5
    variant = "standard" if board.uci_variant == "chess" else str(board.uci_variant)

    with contextlib.suppress(Exception):
        data = li.online_book_get("https://lichess.org/api/cloud-eval",
                                  params={"fen": board.fen(),
                                          "multiPv": multipv,
                                          "variant": variant})
        if "error" not in data:
            depth = data.get("depth", 0)
            knodes = data.get("knodes", 0)
            min_depth = lichess_cloud_cfg.min_depth
            min_knodes = lichess_cloud_cfg.min_knodes
            if depth >= min_depth and knodes >= min_knodes:
                pvs_list = data.get("pvs", [])
                if pvs_list:
                    pv = _select_cloud_pv(pvs_list, quality, side, lichess_cloud_cfg.max_score_difference)
                    return _parse_lichess_cloud_pv(pv, side, board, depth, knodes, game)

    return None, {}


def _get_opening_explorer_params(source: str,
                                 board: chess.Board,
                                 opening_explorer_cfg: Configuration,
                                 game: model.Game,
                                 side: str,
                                 variant: str) -> tuple[dict[str, str | int], str, str]:
    """Get parameters and URL for opening explorer API based on source."""
    params: dict[str, str | int]
    comment_source: str
    
    if source == "masters":
        params = {"fen": board.fen(), "moves": 100}
        url = "https://explorer.lichess.ovh/masters"
        comment_source = "lichess-bot-source:Lichess Opening Explorer (Masters)"
    elif source == "player":
        player = opening_explorer_cfg.player_name
        if not player:
            player = game.username
        params = {"player": player, "fen": board.fen(), "moves": 100, "variant": variant,
                  "recentGames": 0, "color": "white" if side == "wtime" else "black"}
        url = "https://explorer.lichess.ovh/player"
        comment_source = "lichess-bot-source:Lichess Opening Explorer (Player)"
    else:
        params = {"fen": board.fen(), "moves": 100, "variant": variant, "topGames": 0, "recentGames": 0}
        url = "https://explorer.lichess.ovh/lichess"
        comment_source = "lichess-bot-source:Lichess Opening Explorer (Lichess)"
    
    return params, url, comment_source


def _calculate_move_winrate(possible_move: OnlineMoveType, side: str) -> tuple[float, int, str | None]:
    """Calculate winrate and games played for a possible move."""
    white_wins = possible_move.get("white", 0)
    black_wins = possible_move.get("black", 0)
    draws = possible_move.get("draws", 0)
    games_played = white_wins + black_wins + draws
    
    if games_played == 0:
        return 0.0, 0, None
    
    winrate = (white_wins + draws * .5) / games_played
    if side == "btime":
        winrate = 1 - winrate
    
    uci_move = possible_move.get("uci")
    return winrate, games_played, uci_move


def _filter_and_sort_explorer_moves(response: OnlineType,
                                    side: str,
                                    opening_explorer_cfg: Configuration) -> list[tuple[float, float, str]]:
    """Filter and sort moves from opening explorer response."""
    moves: list[tuple[float, float, str]] = []
    for possible_move in response.get("moves", []):
        winrate, games_played, uci_move = _calculate_move_winrate(possible_move, side)
        
        if games_played >= opening_explorer_cfg.min_games and uci_move:
            # Add both winrate and games_played so if moves are tied on first metric, second is used
            moves.append((winrate if opening_explorer_cfg.sort == "winrate" else games_played,
                          games_played if opening_explorer_cfg.sort == "winrate" else winrate,
                          uci_move))
    
    moves.sort(reverse=True)
    return moves


def get_opening_explorer_move(li: lichess.Lichess, board: chess.Board, game: model.Game,
                              opening_explorer_cfg: Configuration
                              ) -> tuple[str | None, chess.engine.InfoDict]:
    """Get a move from lichess's opening explorer."""
    side = wbtime(board)
    time_left = msec(game.state.get(side, 0))
    min_time = seconds(opening_explorer_cfg.min_time)
    max_time = seconds(opening_explorer_cfg.max_time)
    source = opening_explorer_cfg.source
    if (not opening_explorer_cfg.enabled or time_left < min_time or game.clock_initial > max_time or source == "master"
            and board.uci_variant != "chess"):
        return None, {}

    variant = "standard" if board.uci_variant == "chess" else str(board.uci_variant)
    with contextlib.suppress(Exception):
        params, url, comment_source = _get_opening_explorer_params(source, board, opening_explorer_cfg,
                                                                    game, side, variant)
        response = li.online_book_get(url, params, source == "player")
        comment: chess.engine.InfoDict = {"string": comment_source}
        
        moves = _filter_and_sort_explorer_moves(response, side, opening_explorer_cfg)
        
        if moves:
            move = moves[0][2]
            logger.info(f"Got move {move} from lichess opening explorer ({opening_explorer_cfg.sort}: {moves[0][0]})"
                        f" for game {game.id}")
            return move, comment

    return None, {}


def get_online_egtb_move(li: lichess.Lichess, board: chess.Board, game: model.Game, online_egtb_cfg: Configuration
                         ) -> tuple[str | list[str] | None, int, chess.engine.InfoDict]:
    """
    Get a move from an online egtb (either by lichess or chessdb).

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    use_online_egtb = online_egtb_cfg.enabled
    pieces = chess.popcount(board.occupied)
    source = online_egtb_cfg.source
    minimum_time = seconds(online_egtb_cfg.min_time)
    maximum_time = seconds(online_egtb_cfg.max_time)
    time_left = game.state.get(wbtime(board), 0)
    if (not use_online_egtb
            or msec(time_left) < minimum_time
            or game.clock_initial > maximum_time
            or board.uci_variant not in ["chess", "antichess", "atomic"]
            and source == "lichess"
            or board.uci_variant != "chess"
            and source == "chessdb"
            or pieces > online_egtb_cfg.max_pieces
            or board.castling_rights):

        return None, -3, {}

    quality = online_egtb_cfg.move_quality
    variant = "standard" if board.uci_variant == "chess" else str(board.uci_variant)

    with contextlib.suppress(Exception):
        if source == "lichess":
            return get_lichess_egtb_move(li, game, board, quality, variant)
        if source == "chessdb":
            return get_chessdb_egtb_move(li, game, board, quality)

    return None, -3, {}


def get_egtb_move(board: chess.Board, game: model.Game, lichess_bot_tbs: Configuration,
                  draw_or_resign_cfg: Configuration) -> chess.engine.PlayResult | list[chess.Move]:
    """
    Get a move from a local egtb.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    best_move, wdl = get_syzygy(board, game, lichess_bot_tbs.syzygy)
    source = "lichess-bot-source:Syzygy EGTB"
    if best_move is None:
        best_move, wdl = get_gaviota(board, game, lichess_bot_tbs.gaviota)
        source = "lichess-bot-source:Gaviota EGTB"
    if best_move:
        can_offer_draw = draw_or_resign_cfg.offer_draw_enabled
        offer_draw_for_zero = draw_or_resign_cfg.offer_draw_for_egtb_zero
        offer_draw = bool(can_offer_draw and offer_draw_for_zero and wdl == 0)

        can_resign = draw_or_resign_cfg.resign_enabled
        resign_on_egtb_loss = draw_or_resign_cfg.resign_for_egtb_minus_two
        resign = bool(can_resign and resign_on_egtb_loss and wdl == -2)
        wdl_to_score = {2: 9900, 1: 500, 0: 0, -1: -500, -2: -9900}
        comment: chess.engine.InfoDict = {"score": chess.engine.PovScore(chess.engine.Cp(wdl_to_score[wdl]), board.turn),
                                          "string": source}
        if isinstance(best_move, chess.Move):
            return chess.engine.PlayResult(best_move, None, comment, draw_offered=offer_draw, resigned=resign)
        return best_move
    return chess.engine.PlayResult(None, None)


def _create_wdl_mapping() -> dict[str, int]:
    """Create the WDL (Win/Draw/Loss) name to value mapping."""
    return {
        "loss": -2,
        "maybe-loss": -1,
        "blessed-loss": -1,
        "draw": 0,
        "cursed-win": 1,
        "maybe-win": 1,
        "win": 2
    }


def _parse_best_egtb_move(first_move: LichessEGTBMoveType,
                          name_to_wld: dict[str, int],
                          game: model.Game) -> tuple[str | None, int]:
    """Parse the best move from Lichess EGTB response."""
    move = first_move.get("uci")
    wdl = name_to_wld.get(first_move.get("category", "draw"), 0) * -1
    dtz = first_move.get("dtz", 0) * -1
    dtm = first_move.get("dtm")
    if dtm:
        dtm *= -1
    logger.info(f"Got move {move} from tablebase.lichess.ovh (wdl: {wdl}, dtz: {dtz}, dtm: {dtm}) for game {game.id}")
    return move, wdl


def _filter_good_egtb_moves(moves_list: Sequence[LichessEGTBMoveType | OnlineMoveType],
                            name_to_wld: dict[str, int]) -> tuple[list[LichessEGTBMoveType | OnlineMoveType], int]:
    """Filter moves list to only include moves as good as the best move."""
    best_wdl = name_to_wld.get(moves_list[0].get("category", "draw"), 0) * -1

    def good_enough(possible_move: LichessEGTBMoveType) -> bool:
        return name_to_wld.get(possible_move.get("category", "draw"), 0) * -1 == best_wdl

    return list(filter(good_enough, moves_list)), best_wdl


def _parse_lichess_single_egtb_move(best_move: LichessEGTBMoveType,
                                    name_to_wld: dict[str, int],
                                    game: model.Game) -> tuple[str, int]:
    """Parse a single EGTB move and return the move with its WDL."""
    move = best_move["uci"]
    wdl = name_to_wld[best_move["category"]] * -1
    dtz = best_move["dtz"] * -1
    dtm = best_move["dtm"]
    if dtm:
        dtm *= -1
    logger.info(f"Got move {move} from tablebase.lichess.ovh (wdl: {wdl}, dtz: {dtz}, dtm: {dtm})"
                f" for game {game.id}")
    return move, wdl


def _handle_suggest_egtb_moves(possible_moves: list[LichessEGTBMoveType],
                                best_wdl: int,
                                name_to_wld: dict[str, int],
                                game: model.Game) -> tuple[str | list[str], int]:
    """Handle EGTB suggest mode - return list of moves or single move."""
    if len(possible_moves) > 1:
        move_list = [move["uci"] for move in possible_moves]
        logger.info(f"Suggesting moves from tablebase.lichess.ovh (wdl: {best_wdl}) for game {game.id}")
        return move_list, best_wdl
    else:
        move, wdl = _parse_lichess_single_egtb_move(possible_moves[0], name_to_wld, game)
        return move, wdl


def get_lichess_egtb_move(li: lichess.Lichess, game: model.Game, board: chess.Board, quality: str,
                          variant: str) -> tuple[str | list[str] | None, int, chess.engine.InfoDict]:
    """
    Get a move from lichess's egtb.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    name_to_wld = _create_wdl_mapping()
    pieces = chess.popcount(board.occupied)
    max_pieces = 7 if board.uci_variant == "chess" else 6
    
    if pieces <= max_pieces:
        data = li.online_book_get(f"https://tablebase.lichess.ovh/{variant}",
                                  params={"fen": board.fen()})
        moves_list = data.get("moves", [])
        if moves_list:
            if quality == "best":
                move, wdl = _parse_best_egtb_move(moves_list[0], name_to_wld, game)
            else:  # quality == "suggest":
                possible_moves, best_wdl = _filter_good_egtb_moves(moves_list, name_to_wld)
                move, wdl = _handle_suggest_egtb_moves(possible_moves, best_wdl, name_to_wld, game)

            return move, wdl, {"string": "lichess-bot-source:Lichess EGTB"}
    return None, -3, {}


def _score_to_wdl(score: int) -> int:
    """Convert ChessDB score to WDL (Win/Draw/Loss) value."""
    return piecewise_function([(-20000, "e", -2),
                               (0, "e", -1),
                               (0, "i", 0),
                               (20000, "i", 1)], 2, score)


def _score_to_dtz(score: int) -> int:
    """Convert ChessDB score to DTZ (Distance To Zero) value."""
    return piecewise_function([(-20000, "e", -30000 - score),
                               (0, "e", -20000 - score),
                               (0, "i", 0),
                               (20000, "i", 20000 - score)], 30000 - score, score)


def _parse_chessdb_best_egtb_move(data: OnlineType, game: model.Game) -> tuple[str | None, int]:
    """Parse best move from ChessDB EGTB response."""
    score = data.get("score", 0)
    pv = data.get("pv", [])
    if pv:
        move = pv[0]
        wdl = _score_to_wdl(score)
        dtz = _score_to_dtz(score)
        logger.info(f"Got move {move} from chessdb.cn (wdl: {wdl}, dtz: {dtz}) for game {game.id}")
        return move, wdl
    return None, 0


def _filter_good_chessdb_moves(moves_list: list[Any]) -> list[Any]:
    """Filter ChessDB moves to only include moves as good as the best."""
    best_wdl = _score_to_wdl(moves_list[0].get("score", 0))

    def good_enough(move: Any) -> bool:
        return _score_to_wdl(move.get("score", 0)) == best_wdl

    return list(filter(good_enough, moves_list))


def _parse_chessdb_suggest_moves(possible_moves: list[Any],
                                 game: model.Game) -> tuple[str | list[str] | None, int]:
    """Parse suggested moves from ChessDB EGTB response."""
    if len(possible_moves) > 1:
        wdl = _score_to_wdl(possible_moves[0].get("score", 0))
        move_list = [move.get("uci", "") for move in possible_moves if move.get("uci")]
        logger.info(f"Suggesting moves from from chessdb.cn (wdl: {wdl}) for game {game.id}")
        return move_list, wdl
    else:
        best_move = possible_moves[0]
        score = best_move.get("score", 0)
        move = best_move.get("uci")
        if move:
            wdl = _score_to_wdl(score)
            dtz = _score_to_dtz(score)
            logger.info(f"Got move {move} from chessdb.cn (wdl: {wdl}, dtz: {dtz}) for game {game.id}")
            return move, wdl
    return None, 0


def get_chessdb_egtb_move(li: lichess.Lichess, game: model.Game, board: chess.Board,
                          quality: str) -> tuple[str | list[str] | None, int, chess.engine.InfoDict]:
    """
    Get a move from chessdb's egtb.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    action = "querypv" if quality == "best" else "queryall"
    data = li.online_book_get("https://www.chessdb.cn/cdb.php",
                              params={"action": action, "board": board.fen(), "json": 1})
    if data.get("status") == "ok":
        if quality == "best":
            move, wdl = _parse_chessdb_best_egtb_move(data, game)
        else:  # quality == "suggest"
            moves_list = data.get("moves", [])
            if moves_list:
                possible_moves = _filter_good_chessdb_moves(moves_list)
                if possible_moves:
                    move, wdl = _parse_chessdb_suggest_moves(possible_moves, game)
                else:
                    return None, -3, {}
            else:
                return None, -3, {}

        return move, wdl, {"string": "lichess-bot-source:ChessDB EGTB"}
    return None, -3, {}


def get_syzygy(board: chess.Board, game: model.Game,
               syzygy_cfg: Configuration) -> tuple[chess.Move | list[chess.Move] | None, int]:
    """
    Get a move from local syzygy egtbs.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    if (not syzygy_cfg.enabled
            or chess.popcount(board.occupied) > syzygy_cfg.max_pieces
            or board.uci_variant not in ["chess", "antichess", "atomic"]):
        return None, -3

    move: chess.Move | list[chess.Move]
    move_quality = syzygy_cfg.move_quality

    with chess.syzygy.open_tablebase(syzygy_cfg.paths[0]) as tablebase:
        for path in syzygy_cfg.paths[1:]:
            tablebase.add_directory(path)

        try:
            moves = score_syzygy_moves(board, dtz_scorer, tablebase)

            best_wdl = max(map(dtz_to_wdl, moves.values()))
            good_moves = [(move, dtz) for move, dtz in moves.items() if dtz_to_wdl(dtz) == best_wdl]
            if move_quality == "suggest" and len(good_moves) > 1:
                move = [chess_move for chess_move, _ in good_moves]
                logger.info(f"Suggesting moves from syzygy (wdl: {best_wdl}) for game {game.id}")
                return move, best_wdl
            # There can be multiple moves with the same dtz.
            best_dtz = min(good_moves, key=itemgetter(1))[1]
            best_moves = [chess_move for chess_move, dtz in good_moves if dtz == best_dtz]
            move = random.choice(best_moves)
            logger.info(f"Got move {move.uci()} from syzygy (wdl: {best_wdl}, dtz: {best_dtz}) for game {game.id}")
            return move, best_wdl
        except KeyError:
            # Attempt to only get the WDL score. It returns moves of quality="suggest", even if quality is set to "best".
            try:
                moves = score_syzygy_moves(board, lambda tablebase, b: -tablebase.probe_wdl(b), tablebase)
                best_wdl = int(max(moves.values()))  # int is there only for mypy.
                good_chess_moves = [chess_move for chess_move, wdl in moves.items() if wdl == best_wdl]
                logger.debug("Found moves using 'move_quality'='suggest'. We didn't find an '.rtbz' file for this endgame."
                             if move_quality == "best" else "")
                if len(good_chess_moves) > 1:
                    move = good_chess_moves
                    logger.info(f"Suggesting moves from syzygy (wdl: {best_wdl}) for game {game.id}")
                else:
                    move = good_chess_moves[0]
                    logger.info(f"Got move {move.uci()} from syzygy (wdl: {best_wdl}) for game {game.id}")
                return move, best_wdl
            except KeyError:
                return None, -3


def dtz_scorer(tablebase: chess.syzygy.Tablebase, board: chess.Board) -> int | float:
    """
    Score a position based on a syzygy DTZ egtb.

    For a zeroing move (capture or pawn move), a DTZ of +/-0.5 is returned.
    """
    dtz: int | float = -tablebase.probe_dtz(board)
    dtz = dtz if board.halfmove_clock or not dtz else math.copysign(.5, dtz)
    return dtz + (math.copysign(board.halfmove_clock, dtz) if dtz else 0)


def dtz_to_wdl(dtz: float) -> int:
    """
    Convert DTZ scores to syzygy WDL scores.

    A DTZ of +/-100 returns a draw score of +/-1 instead of a win/loss score of +/-2 because
    a 50-move draw can be forced before checkmate can be forced.
    """
    return piecewise_function([(-100, "i", -1), (0, "e", -2), (0, "i", 0), (100, "e", 2)], 1, dtz)


def get_gaviota(board: chess.Board, game: model.Game,
                gaviota_cfg: Configuration) -> tuple[chess.Move | list[chess.Move] | None, int]:
    """
    Get a move from local gaviota egtbs.

    If `move_quality` is `suggest`, then it will return a list of moves for the engine to choose from.
    """
    if (not gaviota_cfg.enabled
            or chess.popcount(board.occupied) > gaviota_cfg.max_pieces
            or board.uci_variant != "chess"):
        return None, -3

    move: chess.Move | list[chess.Move]
    move_quality = gaviota_cfg.move_quality

    # Since gaviota TBs use dtm and not dtz, we have to put a limit where after it the position are considered to have
    # a syzygy wdl=1/-1, so the positions are draws under the 50 move rule. We use min_dtm_to_consider_as_wdl_1 as a
    # second limit, because if a position has 5 pieces and dtm=110 it may take 98 half-moves, to go down to 4 pieces and
    # another 12 to mate, so this position has a syzygy wdl=2/-2. To be safe, the first limit is 100 moves, which
    # guarantees that all moves have a syzygy wdl=2/-2. Setting min_dtm_to_consider_as_wdl_1 to 100 will disable it
    # because dtm >= dtz, so if abs(dtm) < 100 => abs(dtz) < 100, so wdl=2/-2.
    min_dtm_to_consider_as_wdl_1 = gaviota_cfg.min_dtm_to_consider_as_wdl_1

    with chess.gaviota.open_tablebase(gaviota_cfg.paths[0]) as tablebase:
        for path in gaviota_cfg.paths[1:]:
            tablebase.add_directory(path)

        try:
            moves = score_gaviota_moves(board, dtm_scorer, tablebase)

            best_wdl = max(map(dtm_to_gaviota_wdl, moves.values()))
            good_moves = [(move, dtm) for move, dtm in moves.items() if dtm_to_gaviota_wdl(dtm) == best_wdl]
            best_dtm = min(good_moves, key=itemgetter(1))[1]

            pseudo_wdl = dtm_to_wdl(best_dtm, min_dtm_to_consider_as_wdl_1)
            if move_quality == "suggest":
                best_moves = good_enough_gaviota_moves(good_moves, best_dtm, min_dtm_to_consider_as_wdl_1)
                if len(best_moves) > 1:
                    move = [chess_move for chess_move, _ in best_moves]
                    logger.info(f"Suggesting moves from gaviota (pseudo wdl: {pseudo_wdl}) for game {game.id}")
                else:
                    move, dtm = best_moves[0]
                    logger.info(f"Got move {move.uci()} from gaviota (pseudo wdl: {pseudo_wdl}, dtm: {dtm})"
                                f" for game {game.id}")
            else:
                # There can be multiple moves with the same dtm.
                best_moves = [(move, dtm) for move, dtm in good_moves if dtm == best_dtm]
                move, dtm = random.choice(best_moves)
                logger.info(f"Got move {move.uci()} from gaviota (pseudo wdl: {pseudo_wdl}, dtm: {dtm}) for game {game.id}")
            return move, pseudo_wdl
        except KeyError:
            return None, -3


def dtm_scorer(tablebase: chess.gaviota.NativeTablebase | chess.gaviota.PythonTablebase, board: chess.Board) -> int:
    """Score a position based on a gaviota DTM egtb."""
    dtm = -tablebase.probe_dtm(board)
    return dtm + int(math.copysign(board.halfmove_clock, dtm) if dtm else 0)


def dtm_to_gaviota_wdl(dtm: int) -> int:
    """Convert DTM scores to gaviota WDL scores."""
    return piecewise_function([(-1, "i", -1), (0, "i", 0)], 1, dtm)


def dtm_to_wdl(dtm: int, min_dtm_to_consider_as_wdl_1: int) -> int:
    """Convert DTM scores to syzygy WDL scores."""
    # We use 100 and not min_dtm_to_consider_as_wdl_1, because we want to play it safe and not resign in a
    # position where dtz=-102 (only if resign_for_egtb_minus_two is enabled).
    return piecewise_function([(-100, "i", -1), (-1, "i", -2), (0, "i", 0), (min_dtm_to_consider_as_wdl_1, "e", 2)], 1, dtm)


def good_enough_gaviota_moves(good_moves: list[tuple[chess.Move, int]], best_dtm: int,
                              min_dtm_to_consider_as_wdl_1: int) -> list[tuple[chess.Move, int]]:
    """
    Get the moves that are good enough to consider.

    :param good_moves: All the moves to choose from.
    :param best_dtm: The best DTM score of a move.
    :param min_dtm_to_consider_as_wdl_1: The minimum DTM score to consider as WDL=1.
    :return: A list of the moves that are good enough to consider.
    """
    if best_dtm < 100:
        # If a move had wdl=2 and dtz=98, but halfmove_clock is 4 then the real wdl=1 and dtz=102, so we
        # want to avoid these positions, if there is a move where even when we add the halfmove_clock the
        # dtz is still <100.
        return [(move, dtm) for move, dtm in good_moves if dtm < 100]
    if best_dtm < min_dtm_to_consider_as_wdl_1:
        # If a move had wdl=2 and dtz=98, but halfmove_clock is 4 then the real wdl=1 and dtz=102, so we
        # want to avoid these positions, if there is a move where even when we add the halfmove_clock the
        # dtz is still <100.
        return [(move, dtm) for move, dtm in good_moves if dtm < min_dtm_to_consider_as_wdl_1]
    if best_dtm <= -min_dtm_to_consider_as_wdl_1:
        # If a move had wdl=-2 and dtz=-98, but halfmove_clock is 4 then the real wdl=-1 and dtz=-102, so we
        # want to only choose between the moves where the real wdl=-1.
        return [(move, dtm) for move, dtm in good_moves if dtm <= -min_dtm_to_consider_as_wdl_1]
    if best_dtm <= -100:
        # If a move had wdl=-2 and dtz=-98, but halfmove_clock is 4 then the real wdl=-1 and dtz=-102, so we
        # want to only choose between the moves where the real wdl=-1.
        return [(move, dtm) for move, dtm in good_moves if dtm <= -100]
    return good_moves


def piecewise_function(range_definitions: list[tuple[float, Literal["e", "i"], int]], last_value: int,
                       position: float) -> int:
    """
    Return a value according to a position argument.

    This function is meant to replace if-elif-else blocks that turn ranges into discrete values.
    Each tuple in the list has three parts: an upper limit, and inclusive/exclusive indicator, and
    a value. For example,
    `piecewise_function([(-20000, "e", 2), (0, "e" -1), (0, "i", 0), (20000, "i", 1)], 2, score)` is equivalent to:

    if score < -20000:
        return -2
    elif score < 0:
        return -1
    elif score <= 0:
        return 0
    elif score <= 20000:
        return 1
    else:
        return 2

    Arguments:
    range_definitions:
        A list of tuples with the first element being the inclusive right border of region and the second
        element being the associated value. An element of this list (a, "i", b) corresponds to an
        inclusive limit and is equivalent to
            if x <= a:
                return b
        where x is the value of the position argument. An element of the form (a, "e", b) corresponds to
        an exclusive limit and is equivalent to
            if x < a:
                return b
        For correct operation, this argument should be sorted by the first element. If two ranges have the
        same border, one with "e" and the other with "i", the "e" element should be first.
    last_value:
        If the position argument does not fall in any of the ranges in the range_definition argument,
        return this value.
    position:
        The value that will be compared to the first element of the range_definitions tuples.

    """
    for border, inc_exc, value in range_definitions:
        if position < border or (inc_exc == "i" and position == border):
            return value
    return last_value


def score_syzygy_moves(board: chess.Board,
                       scorer: Callable[[chess.syzygy.Tablebase, chess.Board], int] |
                               Callable[[chess.syzygy.Tablebase, chess.Board], int | float],
                       tablebase: chess.syzygy.Tablebase) -> dict[chess.Move, int | float]:
    """Score all the moves using syzygy egtbs."""
    moves: dict[chess.Move, int | float] = {}
    for move in board.legal_moves:
        board.push(move)
        moves[move] = scorer(tablebase, board)
        board.pop()
    return moves


def score_gaviota_moves(board: chess.Board,
                        scorer: Callable[[chess.gaviota.NativeTablebase | chess.gaviota.PythonTablebase, chess.Board], int],
                        tablebase: chess.gaviota.NativeTablebase | chess.gaviota.PythonTablebase
                        ) -> dict[chess.Move, int]:
    """Score all the moves using gaviota egtbs."""
    moves: dict[chess.Move, int] = {}
    for move in board.legal_moves:
        board.push(move)
        moves[move] = scorer(tablebase, board)
        board.pop()
    return moves
