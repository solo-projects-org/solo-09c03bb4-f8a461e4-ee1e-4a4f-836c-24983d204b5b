"""求解器单元测试:精确分数、减图、无解、不定方程。"""
from fractions import Fraction

from app.solver import solve_combination


def test_unique_solution_with_subtraction():
    # 2a = 4, a + b = 1 → a = 2, b = -1
    columns = [[2, 1], [0, 1]]
    assert solve_combination(columns, [4, 1]) == [Fraction(2), Fraction(-1)]


def test_fractional_coefficient():
    # 2a = 3 → a = 3/2
    assert solve_combination([[2]], [3]) == [Fraction(3, 2)]


def test_no_solution():
    # 2a = 3 且 0·a = 1,矛盾
    assert solve_combination([[2, 0]], [3, 1]) is None


def test_underdetermined_free_variables_take_zero():
    # a + b = 2 → 主元 a = 2,自由变量 b = 0
    assert solve_combination([[1], [1]], [2]) == [Fraction(2), Fraction(0)]


def test_zero_target_gives_all_zero():
    assert solve_combination([[1, 2], [3, 4]], [0, 0]) == [Fraction(0), Fraction(0)]


def test_no_candidate_images():
    assert solve_combination([], [0, 0]) == []
    assert solve_combination([], [1]) is None


def test_negative_weights_in_columns():
    # 图权重本身可以是负整数:a - b = 1, a + b = 3 → a = 2, b = 1
    columns = [[1, 1], [-1, 1]]
    assert solve_combination(columns, [1, 3]) == [Fraction(2), Fraction(1)]
