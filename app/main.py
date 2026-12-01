"""巡天叠加图重建取图方案服务。

在同一网格上登记原片 / 叠加图及其所含原始曝光的整数权重;
针对"旧图剔除坏曝光"的目标,从当前可读图中做有理数域精确试算,
返回用图图号与精确分数系数;方案签发前复核用图可读性,
任一用图已下线则退回重算,无关图下线不影响签发。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fractions import Fraction

from fastapi import FastAPI, HTTPException

from .db import db_session, init_db
from .schemas import (
    ExposureOut,
    ExposuresCreate,
    ExposuresOut,
    GridCreate,
    GridOut,
    ImageCreate,
    ImageOut,
    ImagesOut,
    PlanOut,
    PlanTermOut,
    ReadabilityUpdate,
    ReconstructionRequest,
)
from .solver import solve_combination
from .weights import WeightResolver, diff_weights


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="叠加图重建取图方案", version="1.0.0", lifespan=lifespan)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_grid(conn: sqlite3.Connection, grid_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM grids WHERE id = ?", (grid_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "grid_not_found", "grid_id": grid_id})
    return row


def _get_image(conn: sqlite3.Connection, image_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "image_not_found", "image_id": image_id})
    return row


def _image_out(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    resolver: WeightResolver | None = None,
) -> ImageOut:
    resolver = resolver or WeightResolver(conn)
    return ImageOut(
        id=row["id"],
        grid_id=row["grid_id"],
        name=row["name"],
        kind=row["kind"],
        readable=bool(row["readable"]),
        base_image_id=row["base_image_id"],
        weights=resolver.label_weights(row),
    )


def _plan_out(
    conn: sqlite3.Connection,
    plan_id: int,
    resolver: WeightResolver | None = None,
) -> PlanOut:
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise HTTPException(404, detail={"error": "plan_not_found", "plan_id": plan_id})
    resolver = resolver or WeightResolver(conn)
    old = conn.execute(
        "SELECT name FROM images WHERE id = ?", (plan["old_image_id"],)
    ).fetchone()
    bad = conn.execute(
        """
        SELECT e.label AS label FROM plan_bad_exposures pbe
        JOIN exposures e ON e.id = pbe.exposure_id
        WHERE pbe.plan_id = ? ORDER BY e.label
        """,
        (plan_id,),
    ).fetchall()
    bad_labels = {b["label"] for b in bad}
    target_weights = resolver.label_weights(plan["old_image_id"])
    terms = conn.execute(
        """
        SELECT pt.image_id AS image_id, i.name AS name, pt.num AS num, pt.den AS den
        FROM plan_terms pt JOIN images i ON i.id = pt.image_id
        WHERE pt.plan_id = ? ORDER BY pt.image_id
        """,
        (plan_id,),
    ).fetchall()
    return PlanOut(
        id=plan["id"],
        grid_id=plan["grid_id"],
        old_image_id=plan["old_image_id"],
        old_image_name=old["name"],
        status=plan["status"],
        bad_exposures=sorted(bad_labels),
        target_weights={
            label: weight
            for label, weight in target_weights.items()
            if label not in bad_labels
        },
        terms=[
            PlanTermOut(
                image_id=t["image_id"],
                image_name=t["name"],
                numerator=t["num"],
                denominator=t["den"],
                coefficient=str(Fraction(t["num"], t["den"])),
            )
            for t in terms
        ],
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------- 网格与曝光


@app.post("/grids", status_code=201, response_model=GridOut)
def create_grid(body: GridCreate) -> GridOut:
    with db_session() as conn:
        try:
            cur = conn.execute("INSERT INTO grids (name) VALUES (?)", (body.name,))
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "grid_exists", "name": body.name}
            )
        return GridOut(id=cur.lastrowid, name=body.name)


@app.get("/grids/{grid_id}", response_model=GridOut)
def get_grid(grid_id: int) -> GridOut:
    with db_session() as conn:
        row = _get_grid(conn, grid_id)
        return GridOut(id=row["id"], name=row["name"])


@app.post("/grids/{grid_id}/exposures", status_code=201, response_model=ExposuresOut)
def register_exposures(grid_id: int, body: ExposuresCreate) -> ExposuresOut:
    """登记网格内的原始曝光(幂等:已存在的标签原样返回)。"""
    with db_session() as conn:
        _get_grid(conn, grid_id)
        for label in body.labels:
            conn.execute(
                "INSERT OR IGNORE INTO exposures (grid_id, label) VALUES (?, ?)",
                (grid_id, label),
            )
        marks = ", ".join("?" for _ in body.labels)
        rows = conn.execute(
            f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})"
            " ORDER BY id",
            (grid_id, *body.labels),
        ).fetchall()
        return ExposuresOut(
            grid_id=grid_id,
            exposures=[ExposureOut(id=r["id"], label=r["label"]) for r in rows],
        )


@app.get("/grids/{grid_id}/exposures", response_model=ExposuresOut)
def list_exposures(grid_id: int) -> ExposuresOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        rows = conn.execute(
            "SELECT id, label FROM exposures WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        return ExposuresOut(
            grid_id=grid_id,
            exposures=[ExposureOut(id=r["id"], label=r["label"]) for r in rows],
        )


# -------------------------------------------------------------------- 图登记


@app.post("/grids/{grid_id}/images", status_code=201, response_model=ImageOut)
def register_image(grid_id: int, body: ImageCreate) -> ImageOut:
    """登记原片 / 叠加图,weights 为 {曝光标签: 非零整数权重}。

    叠加图可附 base_image_id 指向同网格内直接登记的基准图:
    此时 weights 仍是完整权重表,库中只保存与基准的差异(增删改)。
    登记失败(未知曝光 / 重名 / 基准非法)时整体回滚,不留图或残余权重。
    """
    with db_session() as conn:
        _get_grid(conn, grid_id)
        base = _resolve_base(conn, grid_id, body)
        found = _exposure_ids(conn, grid_id, sorted(body.weights))
        base_weights: dict[int, int] | None = None
        if base is not None:
            base_weights = WeightResolver(conn).full_weights(base)
        try:
            cur = conn.execute(
                "INSERT INTO images (grid_id, name, kind, readable, base_image_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    grid_id,
                    body.name,
                    body.kind,
                    int(body.readable),
                    base["id"] if base is not None else None,
                ),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "image_exists", "name": body.name}
            )
        image_id = cur.lastrowid
        if base_weights is not None:
            diff = diff_weights(
                base_weights, {found[label]: weight for label, weight in body.weights.items()}
            )
            for exposure_id, weight in diff.items():
                conn.execute(
                    "INSERT INTO image_weight_diffs (image_id, exposure_id, weight)"
                    " VALUES (?, ?, ?)",
                    (image_id, exposure_id, weight),
                )
        else:
            for label, weight in body.weights.items():
                conn.execute(
                    "INSERT INTO image_weights (image_id, exposure_id, weight)"
                    " VALUES (?, ?, ?)",
                    (image_id, found[label], weight),
                )
        return _image_out(conn, _get_image(conn, image_id))


def _resolve_base(
    conn: sqlite3.Connection, grid_id: int, body: ImageCreate
) -> sqlite3.Row | None:
    """校验派生图的基准图引用:必须同网格、叠加图、且为直接登记(无基准)。"""
    if body.base_image_id is None:
        return None
    base = conn.execute(
        "SELECT * FROM images WHERE id = ?", (body.base_image_id,)
    ).fetchone()
    if base is None or base["grid_id"] != grid_id:
        raise HTTPException(
            422,
            detail={
                "error": "base_image_not_in_grid",
                "base_image_id": body.base_image_id,
                "grid_id": grid_id,
            },
        )
    if body.kind != "stack" or base["kind"] != "stack":
        raise HTTPException(
            422,
            detail={"error": "invalid_base_image", "base_image_id": base["id"]},
        )
    if base["base_image_id"] is not None:
        raise HTTPException(
            422,
            detail={"error": "base_image_not_direct", "base_image_id": base["id"]},
        )
    return base


def _exposure_ids(
    conn: sqlite3.Connection, grid_id: int, labels: list[str]
) -> dict[str, int]:
    """把曝光标签解析为 exposure_id;有未登记标签时返回 422。"""
    if not labels:
        return {}
    marks = ", ".join("?" for _ in labels)
    rows = conn.execute(
        f"SELECT id, label FROM exposures WHERE grid_id = ? AND label IN ({marks})",
        (grid_id, *labels),
    ).fetchall()
    found = {r["label"]: r["id"] for r in rows}
    missing = [label for label in labels if label not in found]
    if missing:
        raise HTTPException(
            422, detail={"error": "unknown_exposures", "labels": missing}
        )
    return found


@app.get("/grids/{grid_id}/images", response_model=ImagesOut)
def list_images(grid_id: int) -> ImagesOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        rows = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        resolver = WeightResolver(conn)
        return ImagesOut(
            grid_id=grid_id, images=[_image_out(conn, r, resolver) for r in rows]
        )


@app.get("/images/{image_id}", response_model=ImageOut)
def get_image(image_id: int) -> ImageOut:
    with db_session() as conn:
        return _image_out(conn, _get_image(conn, image_id))


@app.patch("/images/{image_id}", response_model=ImageOut)
def update_readability(image_id: int, body: ReadabilityUpdate) -> ImageOut:
    """更新可读状态(上线 / 下线)。"""
    with db_session() as conn:
        _get_image(conn, image_id)
        conn.execute(
            "UPDATE images SET readable = ? WHERE id = ?",
            (int(body.readable), image_id),
        )
        return _image_out(conn, _get_image(conn, image_id))


# -------------------------------------------------------------------- 试算


@app.post("/grids/{grid_id}/reconstructions", status_code=201, response_model=PlanOut)
def reconstruct(grid_id: int, body: ReconstructionRequest) -> PlanOut:
    """指定旧图与要剔除的曝光,从本网格可读图中精确试算取图方案。

    目标向量:旧图权重中坏曝光置零;网格内其余曝光(额外曝光)目标为 0。
    候选图:本网格全部可读图(含旧图自身,若仍可读)。系数为精确分数,
    允许负值(减图)。无可行组合时返回 422 no_solution。
    """
    with db_session() as conn:
        _get_grid(conn, grid_id)
        old = conn.execute(
            "SELECT * FROM images WHERE id = ?", (body.old_image_id,)
        ).fetchone()
        if old is None or old["grid_id"] != grid_id:
            raise HTTPException(
                404,
                detail={
                    "error": "old_image_not_in_grid",
                    "old_image_id": body.old_image_id,
                    "grid_id": grid_id,
                },
            )

        bad_labels = list(dict.fromkeys(body.bad_exposures))
        bad_ids: set[int] = set()
        if bad_labels:
            found = _exposure_ids(conn, grid_id, bad_labels)
            bad_ids = set(found.values())

        exposures = conn.execute(
            "SELECT id FROM exposures WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        index = {r["id"]: i for i, r in enumerate(exposures)}
        resolver = WeightResolver(conn)

        # 目标向量:旧图权重,坏曝光置零
        target = [0] * len(exposures)
        for exposure_id, weight in resolver.full_weights(old).items():
            if exposure_id not in bad_ids:
                target[index[exposure_id]] = weight

        # 候选图:本网格全部可读图。同一基准的多张派生图共享解析结果,
        # 基准权重在一次试算内只读取一遍。
        candidates = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? AND readable = 1 ORDER BY id",
            (grid_id,),
        ).fetchall()
        columns: list[list[int]] = []
        for cand in candidates:
            col = [0] * len(exposures)
            for exposure_id, weight in resolver.full_weights(cand).items():
                col[index[exposure_id]] = weight
            columns.append(col)

        solution = solve_combination(columns, target)
        if solution is None:
            raise HTTPException(
                422,
                detail={
                    "error": "no_solution",
                    "message": "无法重建:当前可读图无法在不引入坏曝光 / 额外曝光的前提下组合出旧图权重",
                },
            )

        used = [
            (candidates[j], solution[j], columns[j])
            for j in range(len(candidates))
            if solution[j] != 0
        ]

        # 自检:组合结果必须逐曝光等于目标(坏曝光与额外曝光均为 0)
        check = [Fraction(0)] * len(exposures)
        for _, coef, col in used:
            for i, w in enumerate(col):
                if w:
                    check[i] += coef * w
        assert check == [Fraction(t) for t in target], "试算结果自检失败"

        cur = conn.execute(
            "INSERT INTO plans (grid_id, old_image_id, status, created_at)"
            " VALUES (?, ?, 'computed', ?)",
            (grid_id, old["id"], _now()),
        )
        plan_id = cur.lastrowid
        for exposure_id in bad_ids:
            conn.execute(
                "INSERT INTO plan_bad_exposures (plan_id, exposure_id) VALUES (?, ?)",
                (plan_id, exposure_id),
            )
        for cand, coef, _ in used:
            conn.execute(
                "INSERT INTO plan_terms (plan_id, image_id, num, den)"
                " VALUES (?, ?, ?, ?)",
                (plan_id, cand["id"], coef.numerator, coef.denominator),
            )
        return _plan_out(conn, plan_id, resolver)


# -------------------------------------------------------------------- 方案


@app.get("/plans/{plan_id}", response_model=PlanOut)
def get_plan(plan_id: int) -> PlanOut:
    with db_session() as conn:
        return _plan_out(conn, plan_id)


@app.post("/plans/{plan_id}/issue", response_model=PlanOut)
def issue_plan(plan_id: int) -> PlanOut:
    """签发试算方案:复核全部用图仍可读。

    任一用图已下线 → 409 stale_plan(退回重算);无关图下线不影响签发。
    """
    with db_session() as conn:
        plan = conn.execute(
            "SELECT * FROM plans WHERE id = ?", (plan_id,)
        ).fetchone()
        if plan is None:
            raise HTTPException(
                404, detail={"error": "plan_not_found", "plan_id": plan_id}
            )
        if plan["status"] == "issued":
            return _plan_out(conn, plan_id)
        used = conn.execute(
            """
            SELECT i.id AS id, i.name AS name, i.readable AS readable
            FROM plan_terms pt JOIN images i ON i.id = pt.image_id
            WHERE pt.plan_id = ? ORDER BY i.id
            """,
            (plan_id,),
        ).fetchall()
        offline = [r for r in used if not r["readable"]]
        if offline:
            raise HTTPException(
                409,
                detail={
                    "error": "stale_plan",
                    "message": "方案用图已下线,退回重算",
                    "offline_images": [
                        {"image_id": r["id"], "name": r["name"]} for r in offline
                    ],
                },
            )
        conn.execute(
            "UPDATE plans SET status = 'issued', issued_at = ? WHERE id = ?",
            (_now(), plan_id),
        )
        return _plan_out(conn, plan_id)
