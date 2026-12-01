"""有理数域上的精确线性求解。

把每张候选图看作曝光空间中的一个整数列向量,求解 V·c = t,
系数 c 为精确分数(Fraction),允许负值(即"减图")。
"""
from __future__ import annotations

from fractions import Fraction
from typing import Sequence


def solve_combination(
    columns: Sequence[Sequence[int]], target: Sequence[int]
) -> list[Fraction] | None:
    """求解列向量组合,使加权和等于 target。

    columns[j] 为第 j 张候选图在各曝光上的整数权重(长度 = len(target))。
    返回每张候选图的精确分数系数(不定方程的自由变量取 0);无解返回 None。
    """
    n = len(target)
    m = len(columns)
    if m == 0:
        return [] if all(Fraction(t) == 0 for t in target) else None

    # 增广矩阵 [V | t]:n 行、m+1 列
    aug = [
        [Fraction(columns[j][i]) for j in range(m)] + [Fraction(target[i])]
        for i in range(n)
    ]

    # Gauss-Jordan 消元至行最简形
    pivot_cols: list[int] = []
    row = 0
    for col in range(m):
        if row >= n:
            break
        pivot = next((r for r in range(row, n) if aug[r][col] != 0), None)
        if pivot is None:
            continue
        aug[row], aug[pivot] = aug[pivot], aug[row]
        head = aug[row][col]
        aug[row] = [x / head for x in aug[row]]
        for r in range(n):
            if r != row and aug[r][col] != 0:
                factor = aug[r][col]
                aug[r] = [a - factor * b for a, b in zip(aug[r], aug[row])]
        pivot_cols.append(col)
        row += 1

    # 矛盾行(系数全零而目标非零)→ 无解
    for r in range(n):
        if all(aug[r][c] == 0 for c in range(m)) and aug[r][m] != 0:
            return None

    solution = [Fraction(0)] * m
    for r, c in enumerate(pivot_cols):
        solution[c] = aug[r][m]
    return solution
