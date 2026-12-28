"""Тесты ``TailSpec`` (T2.5, ADR-006 §9)."""

from __future__ import annotations

import dataclasses

import pytest

from app.services.tail_spec import All, Lines, TailSpec, parse_tail_spec


class TestTailSpecConstruction:
    def test_all_singleton(self):
        assert isinstance(TailSpec.All, TailSpec)
        assert TailSpec.All.is_all is True
        assert TailSpec.All.lines is None
        assert TailSpec.All.docker_tail() == "all"
        assert All is TailSpec.All

    @pytest.mark.parametrize("n", [1, 2, 100, 1000, 5000])
    def test_lines_valid(self, n: int):
        spec = TailSpec.Lines(n)
        assert isinstance(spec, TailSpec)
        assert spec.is_all is False
        assert spec.lines == n
        assert spec.docker_tail() == n
        assert Lines(n) == spec

    @pytest.mark.parametrize("n", [0, -1, -100])
    def test_lines_zero_or_negative_rejected(self, n: int):
        with pytest.raises(ValueError):
            TailSpec.Lines(n)

    @pytest.mark.parametrize("n", [True, False, 1.5, "10", None])
    def test_lines_non_positive_int_rejected(self, n):
        with pytest.raises(ValueError):
            TailSpec.Lines(n)

    def test_frozen(self):
        spec = TailSpec.Lines(10)
        with pytest.raises(dataclasses.FrozenInstanceError):
            spec.lines = 20  # type: ignore[misc]
        with pytest.raises(dataclasses.FrozenInstanceError):
            TailSpec.All.lines = 1  # type: ignore[misc]

    def test_docker_tail_never_zero(self):
        specs = [TailSpec.All, TailSpec.Lines(1), TailSpec.Lines(1000)]
        for spec in specs:
            assert spec.docker_tail() != 0


class TestTailSpecApply:
    def test_all_returns_copy_of_all_lines(self):
        lines = ["a", "b", "c"]
        result = TailSpec.All.apply(lines)
        assert result == lines
        assert result is not lines

    def test_lines_returns_last_n(self):
        lines = ["a", "b", "c", "d"]
        assert TailSpec.Lines(2).apply(lines) == ["c", "d"]
        assert TailSpec.Lines(10).apply(lines) == lines


class TestParseTailSpec:
    def test_missing_and_all(self):
        assert parse_tail_spec(None) == TailSpec.All
        assert parse_tail_spec("all") == TailSpec.All
        assert parse_tail_spec("ALL") == TailSpec.All
        assert parse_tail_spec(" all ") == TailSpec.All

    @pytest.mark.parametrize("raw,n", [("1", 1), ("100", 100), (" 25 ", 25)])
    def test_integer_lines(self, raw: str, n: int):
        assert parse_tail_spec(raw) == TailSpec.Lines(n)

    @pytest.mark.parametrize("raw", ["0", "-1", "-100", "abc", "", "1.5", "none"])
    def test_invalid_rejected(self, raw: str):
        with pytest.raises(ValueError):
            parse_tail_spec(raw)
