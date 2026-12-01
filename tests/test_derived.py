"""派生图(带基准叠加图)的存储、读取与试算测试。"""
from __future__ import annotations

import sqlite3
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.weights import WeightResolver

LEGACY_SCHEMA = """
CREATE TABLE grids (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE exposures (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id INTEGER NOT NULL REFERENCES grids (id),
    label   TEXT NOT NULL,
    UNIQUE (grid_id, label)
);
CREATE TABLE images (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id  INTEGER NOT NULL REFERENCES grids (id),
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('original', 'stack')),
    readable INTEGER NOT NULL DEFAULT 1,
    UNIQUE (grid_id, name)
);
CREATE TABLE image_weights (
    image_id    INTEGER NOT NULL REFERENCES images (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    weight      INTEGER NOT NULL CHECK (weight != 0),
    PRIMARY KEY (image_id, exposure_id)
);
CREATE TABLE plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    grid_id      INTEGER NOT NULL REFERENCES grids (id),
    old_image_id INTEGER NOT NULL REFERENCES images (id),
    status       TEXT NOT NULL DEFAULT 'computed' CHECK (status IN ('computed', 'issued')),
    created_at   TEXT NOT NULL,
    issued_at    TEXT
);
CREATE TABLE plan_bad_exposures (
    plan_id     INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    exposure_id INTEGER NOT NULL REFERENCES exposures (id),
    PRIMARY KEY (plan_id, exposure_id)
);
CREATE TABLE plan_terms (
    plan_id  INTEGER NOT NULL REFERENCES plans (id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images (id),
    num      INTEGER NOT NULL,
    den      INTEGER NOT NULL CHECK (den > 0),
    PRIMARY KEY (plan_id, image_id)
);
"""


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return path


@pytest.fixture()
def client(db_path):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def legacy_client(tmp_path, monkeypatch):
    """用旧版 schema 建的库启动服务,模拟直接挂原 SQLite 卷。"""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executescript(
        """
        INSERT INTO grids (name) VALUES ('legacy');
        INSERT INTO exposures (grid_id, label) VALUES (1, 'E1'), (1, 'E2'), (1, 'E3');
        INSERT INTO images (grid_id, name, kind, readable) VALUES
            (1, 'legacy-old', 'stack', 1),
            (1, 'legacy-a', 'stack', 1);
        INSERT INTO image_weights (image_id, exposure_id, weight) VALUES
            (1, 1, 1), (1, 2, 1), (1, 3, 1),
            (2, 1, 1), (2, 2, 2), (2, 3, 1);
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(path))
    with TestClient(app) as c:
        yield c, path


# ------------------------------------------------------------------ 辅助


def make_grid(client, name="field-1"):
    r = client.post("/grids", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_exposures(client, grid_id, labels):
    r = client.post(f"/grids/{grid_id}/exposures", json={"labels": labels})
    assert r.status_code == 201, r.text
    return {e["label"]: e["id"] for e in r.json()["exposures"]}


def add_image(client, grid_id, name, weights, kind="stack", readable=True, base=None):
    payload = {
        "name": name,
        "kind": kind,
        "readable": readable,
        "weights": weights,
    }
    if base is not None:
        payload["base_image_id"] = base
    return client.post(f"/grids/{grid_id}/images", json=payload)


def table_count(db_path, table, image_id):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE image_id = ?", (image_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def diff_rows(db_path, image_id):
    return table_count(db_path, "image_weight_diffs", image_id)


def combined(client, terms):
    total = {}
    for t in terms:
        img = client.get(f"/images/{t['image_id']}").json()
        coef = Fraction(t["numerator"], t["denominator"])
        assert t["coefficient"] == str(coef)
        for label, w in img["weights"].items():
            total[label] = total.get(label, Fraction(0)) + coef * w
    return {k: v for k, v in total.items() if v != 0}


# ------------------------------------------------------------------ 登记


def test_derived_image_stores_only_changes(client, db_path):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1, "E3": 1}).json()

    # 完整权重表改两项:E2 权重 1→3,E3 删除(省略)
    derived_weights = {"E1": 1, "E2": 3}
    r = add_image(client, gid, "derived", derived_weights, base=base["id"])
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["weights"] == derived_weights
    assert out["base_image_id"] == base["id"]

    # 派生图:不存完整表,只存两项差异(新增改 1 行 + 删除 1 行)
    assert table_count(db_path, "image_weights", out["id"]) == 0
    assert diff_rows(db_path, out["id"]) == 2
    # 基准图仍保存完整权重
    assert table_count(db_path, "image_weights", base["id"]) == 3


def test_derived_diff_only_grows_with_changed_items(client, db_path):
    gid = make_grid(client)
    add_exposures(client, gid, [f"E{i}" for i in range(1, 9)])
    base = add_image(client, gid, "base", {f"E{i}": 1 for i in range(1, 9)}).json()

    # 8 个曝光里只改 1 项:差异行数为 1,而不是 8
    r = add_image(client, gid, "derived", {"E1": 1, **{f"E{i}": 1 for i in range(2, 9)}, "E3": 5}, base=base["id"])
    assert r.status_code == 201, r.text
    assert r.json()["weights"]["E3"] == 5
    assert diff_rows(db_path, r.json()["id"]) == 1

    # 与基准完全一致:差异为 0,只有固定的引用开销
    r = add_image(client, gid, "same", {f"E{i}": 1 for i in range(1, 9)}, base=base["id"])
    assert r.status_code == 201
    assert diff_rows(db_path, r.json()["id"]) == 0


def test_derived_deletion_and_re_add(client, db_path):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1}).json()

    # 删除 E2
    d1 = add_image(client, gid, "derived-del", {"E1": 1}, base=base["id"]).json()
    assert d1["weights"] == {"E1": 1}

    # 派生图可作新基准?不允许链式:必须直接登记的基准图
    r = add_image(client, gid, "chained", {"E1": 1}, base=d1["id"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "base_image_not_direct"


def test_unknown_base_rejected(client, db_path):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    orig = add_image(client, gid, "orig-e1", {"E1": 1}, kind="original").json()
    base = add_image(client, gid, "base", {"E1": 1}).json()

    # 基准不存在
    r = add_image(client, gid, "d1", {"E1": 1}, base=9999)
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "base_image_not_in_grid"

    # 基准是原片而非叠加图
    r = add_image(client, gid, "d2", {"E1": 1}, base=orig["id"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "invalid_base_image"

    # 派生图本身不能声明为 original
    r = add_image(client, gid, "d3", {"E1": 1}, kind="original", base=base["id"])
    assert r.status_code == 422

    # 跨网格的基准
    other = make_grid(client, "field-2")
    add_exposures(client, other, ["E1"])
    foreign = add_image(client, other, "foreign-base", {"E1": 1}).json()
    r = add_image(client, gid, "d4", {"E1": 1}, base=foreign["id"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "base_image_not_in_grid"

    # 以上失败都没有留下图或残余差异
    names = {i["name"] for i in client.get(f"/grids/{gid}/images").json()["images"]}
    assert names == {"orig-e1", "base"}
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM image_weight_diffs").fetchone()[0] == 0
    finally:
        conn.close()


def test_failed_registration_leaves_nothing(client, db_path):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1}).json()

    # 未知曝光:校验发生在插入之前
    r = add_image(client, gid, "bad", {"E1": 1, "NOPE": 2}, base=base["id"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_exposures"

    # 图重名:插入失败回滚
    r = add_image(client, gid, "base", {"E1": 1}, base=base["id"])
    assert r.status_code == 409

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM image_weight_diffs").fetchone()[0] == 0
    finally:
        conn.close()


# ------------------------------------------------------------------ 读取与试算


def test_get_image_returns_exact_full_weights(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1, "E3": 1}).json()
    d = add_image(client, gid, "derived", {"E1": 2, "E3": -1}, base=base["id"]).json()

    assert client.get(f"/images/{d['id']}").json()["weights"] == {"E1": 2, "E3": -1}
    listed = client.get(f"/grids/{gid}/images").json()["images"]
    assert {i["name"]: i["weights"] for i in listed}["derived"] == {"E1": 2, "E3": -1}


def test_reconstruct_uses_derived_full_weights(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1, "E3": 1}, readable=False).json()
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1, "E3": 1}).json()
    # 派生图权重精确等于"旧图减去 E2"
    d = add_image(client, gid, "derived", {"E1": 1, "E3": 1}, base=base["id"]).json()

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    plan = r.json()
    terms = {t["image_name"]: Fraction(t["numerator"], t["denominator"]) for t in plan["terms"]}
    assert terms == {"derived": Fraction(1)}
    assert combined(client, plan["terms"]) == {"E1": Fraction(1), "E3": Fraction(1)}


def test_derived_image_with_offline_base_still_usable(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False).json()
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1}).json()
    d = add_image(client, gid, "derived", {"E1": 1}, base=base["id"]).json()

    # 基准图下线,派生图仍可读
    assert client.patch(f"/images/{base['id']}", json={"readable": False}).status_code == 200

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    assert {t["image_name"] for t in r.json()["terms"]} == {"derived"}
    assert combined(client, r.json()["terms"]) == {"E1": Fraction(1)}


def test_shared_base_weights_read_once_per_reconstruction(client, db_path, monkeypatch):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1, "E3": 1}, readable=False).json()
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1, "E3": 1}).json()
    # 三张派生图共享同一基准
    d1 = add_image(client, gid, "d1", {"E1": 1, "E3": 1}, base=base["id"]).json()
    d2 = add_image(client, gid, "d2", {"E1": 1, "E2": 2}, base=base["id"]).json()
    d3 = add_image(client, gid, "d3", {"E1": 1, "E2": 1, "E3": 5}, base=base["id"]).json()

    loads: dict[tuple[str, int], int] = {}
    original = WeightResolver._load_table

    def counting(self, table, image_id):
        key = (table, image_id)
        loads[key] = loads.get(key, 0) + 1
        return original(self, table, image_id)

    monkeypatch.setattr(WeightResolver, "_load_table", counting)
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text

    # 基准完整权重在本次试算中只读取一遍,每张派生图只读一遍自身差异
    assert loads[("image_weights", base["id"])] == 1
    assert loads[("image_weight_diffs", d1["id"])] == 1
    assert loads[("image_weight_diffs", d2["id"])] == 1
    assert loads[("image_weight_diffs", d3["id"])] == 1


def test_plan_target_weights_use_derived_full_weights(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    base = add_image(client, gid, "base", {"E1": 1, "E2": 1, "E3": 1}).json()
    # 旧图本身也是派生图:完整权重 {E1:4, E2:2, E3:1},基准 {E1:1,E2:1,E3:1}
    old = add_image(client, gid, "stack-old", {"E1": 4, "E2": 2, "E3": 1}, base=base["id"]).json()
    # 候选里再放一张可精确凑出目标的可读图
    solver_img = add_image(client, gid, "solver", {"E1": 2, "E2": 1, "E3": 1}).json()
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["target_weights"] == {"E1": 4, "E3": 1}
    terms = {t["image_name"]: Fraction(t["numerator"], t["denominator"]) for t in plan["terms"]}
    assert terms == {
        "base": Fraction(-4),
        "stack-old": Fraction(-1),
        "solver": Fraction(6),
    }
    assert combined(client, plan["terms"]) == {"E1": Fraction(4), "E3": Fraction(1)}
    # 回查方案(新连接)仍按完整权重给出目标
    assert client.get(f"/plans/{plan['id']}").json()["target_weights"] == {
        "E1": 4,
        "E3": 1,
    }


# ------------------------------------------------------------------ 旧库兼容


def test_legacy_database_stack_can_be_base(legacy_client):
    client, path = legacy_client
    # 启动时已迁移:旧 images 表补上 base_image_id
    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(images)")}
        assert "base_image_id" in cols
        assert "image_weight_diffs" in {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()

    # 旧库中的叠加图直接作基准登记派生图,完整权重表照交
    r = add_image(client, 1, "legacy-derived", {"E1": 1, "E2": 3}, base=2)
    assert r.status_code == 201, r.text
    assert r.json()["weights"] == {"E1": 1, "E2": 3}
    assert diff_rows(path, r.json()["id"]) == 2  # E2 改权重, E3 删除
    assert table_count(path, "image_weights", r.json()["id"]) == 0

    # 旧库中直接登记叠加图(不附基准)仍写完整权重表
    direct = add_image(client, 1, "legacy-direct", {"E1": 2, "E2": 1}).json()
    assert direct["base_image_id"] is None
    assert table_count(path, "image_weights", direct["id"]) == 2

    # 旧库中的旧图照常试算,派生图 / 新图作为候选参与
    r = client.post(
        "/grids/1/reconstructions",
        json={"old_image_id": 1, "bad_exposures": ["E3"]},
    )
    assert r.status_code == 201, r.text
    assert combined(client, r.json()["terms"]) == {"E1": Fraction(1), "E2": Fraction(1)}


def test_legacy_database_rejects_unregistered_exposure(legacy_client):
    client, path = legacy_client
    # 迁移后旧库的校验与事务行为不变
    r = add_image(client, 1, "bad", {"E1": 1, "NOPE": 1}, base=2)
    assert r.status_code == 422
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM image_weight_diffs").fetchone()[0] == 0
    finally:
        conn.close()
