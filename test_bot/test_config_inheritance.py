"""Test config inheritance functionality."""
from pathlib import Path
from typing import Any

import pytest
from lib.config import load_config_with_inheritance, deep_merge


def test_deep_merge_simple() -> None:
    """Test simple dictionary merge."""
    base: dict[str, int] = {"a": 1, "b": 2}
    override: dict[str, int] = {"b": 3, "c": 4}
    result = deep_merge(base, override)
    assert result == {"a": 1, "b": 3, "c": 4}


def test_deep_merge_nested() -> None:
    """Test nested dictionary merge."""
    base: dict[str, Any] = {"engine": {"name": "base", "threads": 4}}
    override: dict[str, Any] = {"engine": {"name": "override"}}
    result = deep_merge(base, override)
    assert result == {"engine": {"name": "override", "threads": 4}}


def test_deep_merge_deep_nested() -> None:
    """Test deeply nested dictionary merge."""
    base: dict[str, Any] = {
        "engine": {
            "uci_options": {
                "Hash": 512,
                "Threads": 2
            }
        }
    }
    override = {
        "engine": {
            "uci_options": {
                "Hash": 1024
            }
        }
    }
    result = deep_merge(base, override)
    assert result["engine"]["uci_options"]["Hash"] == 1024
    assert result["engine"]["uci_options"]["Threads"] == 2


def test_load_config_with_inheritance(tmp_path: Path) -> None:
    """Test loading config with extends field."""
    # Create base config
    base_config = tmp_path / "base.yml"
    base_config.write_text("""
url: "https://lichess.org/"
token: "test_token"
engine:
  name: "base_engine"
  threads: 4
  hash: 512
move_overhead: 250
""")
    
    # Create derived config
    derived_config = tmp_path / "derived.yml"
    derived_config.write_text("""
extends: "base.yml"
engine:
  name: "stockfish"
  hash: 2048
move_overhead: 150
""")
    
    # Load derived config
    result = load_config_with_inheritance(str(derived_config))
    
    # Check that base values are inherited
    assert result["url"] == "https://lichess.org/"
    assert result["token"] == "test_token"
    
    # Check that overridden values work
    assert result["engine"]["name"] == "stockfish"
    assert result["engine"]["hash"] == 2048
    assert result["move_overhead"] == 150
    
    # Check that non-overridden nested values are preserved
    assert result["engine"]["threads"] == 4


def test_load_config_circular_dependency(tmp_path: Path) -> None:
    """Test that circular dependencies are detected."""
    # Create config A that extends B
    config_a = tmp_path / "a.yml"
    config_a.write_text("""
extends: "b.yml"
value: "a"
""")
    
    # Create config B that extends A (circular)
    config_b = tmp_path / "b.yml"
    config_b.write_text("""
extends: "a.yml"
value: "b"
""")
    
    # Should raise ValueError for circular dependency
    with pytest.raises(ValueError, match="Circular config inheritance"):
        load_config_with_inheritance(str(config_a))


def test_load_config_missing_base_file(tmp_path: Path) -> None:
    """Test error when base config file doesn't exist."""
    derived_config = tmp_path / "derived.yml"
    derived_config.write_text("""
extends: "nonexistent.yml"
value: "test"
""")
    
    with pytest.raises(ValueError, match="Base config file not found"):
        load_config_with_inheritance(str(derived_config))


def test_load_config_no_extends_field(tmp_path: Path) -> None:
    """Test loading config without extends field works normally."""
    config_file = tmp_path / "config.yml"
    config_file.write_text("""
url: "https://lichess.org/"
token: "test_token"
engine:
  name: "stockfish"
""")
    
    result = load_config_with_inheritance(str(config_file))
    assert result["url"] == "https://lichess.org/"
    assert result["engine"]["name"] == "stockfish"
    assert "extends" not in result  # Should be removed


def test_load_config_multi_level_inheritance(tmp_path: Path) -> None:
    """Test multi-level inheritance (A extends B extends C)."""
    # Create base config C
    config_c = tmp_path / "c.yml"
    config_c.write_text("""
level: "c"
value_c: 100
value_b: 200
value_a: 300
""")
    
    # Create intermediate config B
    config_b = tmp_path / "b.yml"
    config_b.write_text("""
extends: "c.yml"
level: "b"
value_b: 250
""")
    
    # Create derived config A
    config_a = tmp_path / "a.yml"
    config_a.write_text("""
extends: "b.yml"
level: "a"
value_a: 350
""")
    
    result = load_config_with_inheritance(str(config_a))
    
    # A's values override
    assert result["level"] == "a"
    assert result["value_a"] == 350
    
    # B's values come through
    assert result["value_b"] == 250
    
    # C's values at the base
    assert result["value_c"] == 100


def test_extends_field_removed_from_final_config(tmp_path: Path) -> None:
    """Test that extends field is removed from final config."""
    base_config = tmp_path / "base.yml"
    base_config.write_text("token: test")
    
    derived_config = tmp_path / "derived.yml"
    derived_config.write_text('extends: "base.yml"\nvalue: 1')
    
    result = load_config_with_inheritance(str(derived_config))
    assert "extends" not in result


def test_list_override_replaces_not_merges(tmp_path: Path) -> None:
    """Test that lists are replaced, not merged."""
    base_config = tmp_path / "base.yml"
    base_config.write_text("""
variants:
  - standard
  - chess960
""")
    
    derived_config = tmp_path / "derived.yml"
    derived_config.write_text("""
extends: "base.yml"
variants:
  - antichess
  - atomic
""")
    
    result = load_config_with_inheritance(str(derived_config))
    # Lists should be replaced, not merged
    assert result["variants"] == ["antichess", "atomic"]
    assert "standard" not in result["variants"]
