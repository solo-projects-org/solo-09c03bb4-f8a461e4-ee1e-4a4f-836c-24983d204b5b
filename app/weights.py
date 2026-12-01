"""按需解析图像的完整权重,并在一次请求内缓存。

派生图只在 `image_weight_diffs` 中保存相对基准叠加图的差异:
非零值表示该曝光的新权重,0 表示该曝光被删除。完整权重 = 基准权重叠加差异。
同一个基准会被多张派生图共享,本模块按图号缓存完整权重,
保证一次试算中同一基准的权重只从 SQLite 读取一遍。
"""
from __future__ import annotations

import sqlite3
from typing import Mapping

DELETED = 0


class WeightResolver:
    """读取并解析图像权重;同一连接 / 请求内按图号缓存。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._rows: dict[int, sqlite3.Row] = {}
        self._full: dict[int, dict[int, int]] = {}
        self._exposure_ids: dict[int, dict[str, int]] = {}
        self._exposure_labels: dict[int, dict[int, str]] = {}

    # ------------------------------------------------------------- 图像行

    def image_row(self, image_id: int) -> sqlite3.Row:
        row = self._rows.get(image_id)
        if row is None:
            row = self._conn.execute(
                "SELECT * FROM images WHERE id = ?", (image_id,)
            ).fetchone()
            if row is None:
                raise KeyError(image_id)
            self._rows[image_id] = row
        return row

    # ------------------------------------------------------------- 完整权重

    def full_weights(
        self, image: sqlite3.Row | int
    ) -> dict[int, int]:
        """返回 {exposure_id: weight},仅含完整权重中非零的曝光。"""
        row = self.image_row(image) if isinstance(image, int) else image
        image_id = row["id"]
        self._rows.setdefault(image_id, row)

        cached = self._full.get(image_id)
        if cached is not None:
            return dict(cached)
        weights = self._resolve(row, set())
        return dict(weights)

    def _resolve(self, row: sqlite3.Row, stack: set[int]) -> dict[int, int]:
        """递归解析基准权重;`stack` 用于检测基准引用成环。"""
        image_id = row["id"]
        cached = self._full.get(image_id)
        if cached is not None:
            return dict(cached)
        if image_id in stack:
            raise ValueError(f"基准引用成环: image_id={image_id}")

        base_id = row["base_image_id"]
        if base_id is None:
            weights = self._load_table("image_weights", image_id)
        else:
            stack.add(image_id)
            try:
                base_weights = self._resolve(self.image_row(base_id), stack)
                diff = self._load_table("image_weight_diffs", image_id)
                for exposure_id, weight in diff.items():
                    if weight == DELETED:
                        base_weights.pop(exposure_id, None)
                    else:
                        base_weights[exposure_id] = weight
                weights = base_weights
            finally:
                stack.discard(image_id)

        # 缓存每张已解析图的完整权重:同一基准被多张派生图共享时只读一遍。
        self._full[image_id] = dict(weights)
        return weights

    def label_weights(
        self, image: sqlite3.Row | int
    ) -> dict[str, int]:
        """返回 {曝光标签: weight}。"""
        row = self.image_row(image) if isinstance(image, int) else image
        labels = self.exposure_labels(row["grid_id"])
        return {
            labels[exposure_id]: weight
            for exposure_id, weight in sorted(
                self.full_weights(row).items(), key=lambda item: labels[item[0]]
            )
        }

    # --------------------------------------------------------- 网格曝光映射

    def exposure_ids(self, grid_id: int) -> dict[str, int]:
        """返回 {曝光标签: exposure_id},按网格缓存。"""
        cached = self._exposure_ids.get(grid_id)
        if cached is None:
            rows = self._conn.execute(
                "SELECT id, label FROM exposures WHERE grid_id = ? ORDER BY id",
                (grid_id,),
            ).fetchall()
            cached = {r["label"]: r["id"] for r in rows}
            self._exposure_ids[grid_id] = cached
        return cached

    def exposure_labels(self, grid_id: int) -> dict[int, str]:
        """返回 {exposure_id: 曝光标签},按网格缓存。"""
        cached = self._exposure_labels.get(grid_id)
        if cached is None:
            ids = self.exposure_ids(grid_id)
            cached = {exposure_id: label for label, exposure_id in ids.items()}
            self._exposure_labels[grid_id] = cached
        return cached

    # ------------------------------------------------------------- 内部

    def _load_table(self, table: str, image_id: int) -> dict[int, int]:
        rows = self._conn.execute(
            f"SELECT exposure_id, weight FROM {table} WHERE image_id = ?",
            (image_id,),
        ).fetchall()
        return {r["exposure_id"]: r["weight"] for r in rows}


def diff_weights(
    base_weights: Mapping[int, int], full_weights: Mapping[int, int]
) -> dict[int, int]:
    """计算派生图相对基准的最小差异。

    新增 / 修改的曝光存新权重,完整表中省去的曝光存 0(删除)。
    差异行数只随增删改的曝光数增长。
    """
    diff: dict[int, int] = {}
    for exposure_id, weight in full_weights.items():
        if base_weights.get(exposure_id, 0) != weight:
            diff[exposure_id] = weight
    for exposure_id in base_weights:
        if exposure_id not in full_weights:
            diff[exposure_id] = DELETED
    return diff
