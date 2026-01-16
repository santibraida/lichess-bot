# Creating a homemade engine

As an alternative to creating an entire chess engine and implementing one of the communication protocols (`UCI` or `XBoard`), a bot can also be created by writing a single class with a single method. The `search()` method in this new class takes the current board, time limit, and game state as arguments and should return a move based on whatever criteria the coder desires.

Steps to create a homemade bot:

1. Do all the steps in the [How to Install](./How-to-Install)
2. In the `config.yml`, change the engine protocol to `homemade`
3. Create a class in `homemade.py` that extends `MinimalEngine`.
4. Create a method called `search()` with the following signature:

   ```python
   def search(self, board: chess.Board, time_limit: Limit, ponder: bool, draw_offered: bool, root_moves: MOVE) -> PlayResult:
   ```

   - `board`: The current board position
   - `time_limit`: Game clock information (total time, increment, etc.)
   - `ponder`: Whether the engine can ponder after playing a move
   - `draw_offered`: Whether a draw was offered by the opponent
   - `root_moves`: List of moves to choose from (if restricted), or empty/None for all legal moves
   - Return a `PlayResult` object with the chosen move and optionally the draw_offered flag

   Examples in `homemade.py` show different ways to implement the `search()` method and the proper way to return the chosen move.

5. In the `config.yml`, change the name from `engine_name` to the name of your class
   - In this case, you could change it to:
     `name: "RandomMove"`

## Example: Simple Random Move Engine

```python
class RandomMove(ExampleEngine):
    """Get a random move."""

    def search(self, board: chess.Board, time_limit: Limit, ponder: bool, draw_offered: bool,
               root_moves: MOVE) -> PlayResult:
        """Choose a random move."""
        return PlayResult(random.choice(list(board.legal_moves)), None)
```

## Example: Advanced Engine Using Time and Restricted Moves

```python
class ComboEngine(ExampleEngine):
    """Get a move using multiple different methods."""

    def search(self,
               board: chess.Board,
               time_limit: Limit,
               ponder: bool,
               draw_offered: bool,
               root_moves: MOVE) -> PlayResult:
        """Choose a move based on available time and restricted moves."""
        # Access time information
        if isinstance(time_limit.time, int):
            my_time = time_limit.time
            my_inc = 0
        elif board.turn == chess.WHITE:
            my_time = time_limit.white_clock if isinstance(time_limit.white_clock, int) else 0
            my_inc = time_limit.white_inc if isinstance(time_limit.white_inc, int) else 0
        else:
            my_time = time_limit.black_clock if isinstance(time_limit.black_clock, int) else 0
            my_inc = time_limit.black_inc if isinstance(time_limit.black_inc, int) else 0

        # Use restricted moves if provided
        possible_moves = root_moves if isinstance(root_moves, list) else list(board.legal_moves)

        # Simple decision based on time
        if my_time / 60 + my_inc > 10:
            move = random.choice(possible_moves)
        else:
            possible_moves.sort(key=str)
            move = possible_moves[0]

        # Optionally handle draw offers
        return PlayResult(move, None, draw_offered=draw_offered)
```
