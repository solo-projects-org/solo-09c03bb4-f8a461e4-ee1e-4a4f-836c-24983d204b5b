"""API 端到端测试:登记 → 试算 → 签发全流程。"""
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ 辅助


def make_grid(client, name="field-1"):
    r = client.post("/grids", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_exposures(client, grid_id, labels):
    r = client.post(f"/grids/{grid_id}/exposures", json={"labels": labels})
    assert r.status_code == 201, r.text
    return {e["label"]: e["id"] for e in r.json()["exposures"]}


def add_image(client, grid_id, name, weights, kind="stack", readable=True):
    r = client.post(
        f"/grids/{grid_id}/images",
        json={"name": name, "kind": kind, "readable": readable, "weights": weights},
    )
    assert r.status_code == 201, r.text
    return r.json()


def combined(client, terms):
    """按方案系数合成权重向量 {标签: Fraction},并校验 coefficient 字符串。"""
    total = {}
    for t in terms:
        img = client.get(f"/images/{t['image_id']}").json()
        coef = Fraction(t["numerator"], t["denominator"])
        assert t["coefficient"] == str(coef)
        for label, w in img["weights"].items():
            total[label] = total.get(label, Fraction(0)) + coef * w
    return {k: v for k, v in total.items() if v != 0}


def fractional_scenario(client):
    """旧图 {E1:3, E2:1} 已离线;可读图 A={E1:2,E2:2}、B={E2:1}。

    剔除 E2 的唯一解:A×3/2 + B×(-3)。
    """
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 3, "E2": 1}, readable=False)
    a = add_image(client, gid, "stack-a", {"E1": 2, "E2": 2})
    b = add_image(client, gid, "stack-b", {"E2": 1})
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    return gid, r.json(), {"old": old, "a": a, "b": b}


# ------------------------------------------------------------------ 登记


def test_register_and_read_back(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    img = add_image(client, gid, "stack-a", {"E1": 1, "E2": 2, "E3": 1})
    assert img["weights"] == {"E1": 1, "E2": 2, "E3": 1}
    assert img["kind"] == "stack"
    assert img["readable"] is True

    r = client.get(f"/grids/{gid}/images")
    assert [i["name"] for i in r.json()["images"]] == ["stack-a"]

    r = client.get(f"/images/{img['id']}")
    assert r.json()["weights"]["E2"] == 2


def test_register_validation(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    add_image(client, gid, "stack-a", {"E1": 1})

    # 网格重名
    assert client.post("/grids", json={"name": "field-1"}).status_code == 409
    # 图重名
    r = client.post(
        f"/grids/{gid}/images",
        json={"name": "stack-a", "kind": "stack", "weights": {}},
    )
    assert r.status_code == 409
    # 未登记的曝光
    r = client.post(
        f"/grids/{gid}/images",
        json={"name": "x", "kind": "stack", "weights": {"E9": 1}},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_exposures"
    # 零权重
    r = client.post(
        f"/grids/{gid}/images",
        json={"name": "y", "kind": "stack", "weights": {"E1": 0}},
    )
    assert r.status_code == 422
    # 非法图类型
    r = client.post(
        f"/grids/{gid}/images",
        json={"name": "z", "kind": "mosaic", "weights": {}},
    )
    assert r.status_code == 422


def test_readability_update(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    img = add_image(client, gid, "orig-e1", {"E1": 1}, kind="original")

    r = client.patch(f"/images/{img['id']}", json={"readable": False})
    assert r.status_code == 200 and r.json()["readable"] is False
    r = client.patch(f"/images/{img['id']}", json={"readable": True})
    assert r.json()["readable"] is True
    assert client.patch("/images/9999", json={"readable": True}).status_code == 404


# ------------------------------------------------------------------ 试算


def test_reconstruct_from_readable_images(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    add_image(client, gid, "orig-e1", {"E1": 1}, kind="original")
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")
    add_image(client, gid, "orig-e3", {"E3": 1}, kind="original")
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1, "E3": 1})

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["status"] == "computed"
    assert plan["bad_exposures"] == ["E2"]
    assert plan["target_weights"] == {"E1": 1, "E3": 1}
    # 组合结果:坏曝光 E2 为 0,其余保留旧图权重
    assert combined(client, plan["terms"]) == {"E1": Fraction(1), "E3": Fraction(1)}


def test_reconstruct_via_subtraction(client):
    # 旧图可读、坏曝光原片可读:旧图 - 坏曝光原片
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 2, "E2": 1})
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    terms = {
        t["image_name"]: Fraction(t["numerator"], t["denominator"])
        for t in r.json()["terms"]
    }
    assert terms == {"stack-old": Fraction(1), "orig-e2": Fraction(-1)}
    assert combined(client, r.json()["terms"]) == {"E1": Fraction(2)}


def test_reconstruct_exact_fraction_coefficients(client):
    _, plan, _ = fractional_scenario(client)
    terms = {
        t["image_name"]: Fraction(t["numerator"], t["denominator"])
        for t in plan["terms"]
    }
    assert terms == {"stack-a": Fraction(3, 2), "stack-b": Fraction(-3)}
    assert combined(client, plan["terms"]) == {"E1": Fraction(3)}


def test_reconstruct_no_solution(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False)
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")
    # E1 原片已离线,目标 E1=1 无法凑出
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "no_solution"


def test_extra_exposure_forced_to_zero(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E9"])
    old = add_image(client, gid, "stack-old", {"E1": 1}, readable=False)
    add_image(client, gid, "mix", {"E1": 1, "E9": 1})
    add_image(client, gid, "extra", {"E9": 1})
    # 不剔除任何曝光:E9 是额外曝光,组合后必须为 0
    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": []},
    )
    assert r.status_code == 201, r.text
    assert combined(client, r.json()["terms"]) == {"E1": Fraction(1)}


def test_old_image_offline_rebuild_from_originals(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False)
    add_image(client, gid, "orig-e1", {"E1": 1}, kind="original")
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["E2"]},
    )
    assert r.status_code == 201, r.text
    used_names = {t["image_name"] for t in r.json()["terms"]}
    assert used_names == {"orig-e1"}
    assert combined(client, r.json()["terms"]) == {"E1": Fraction(1)}


def test_reconstruct_validation(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1"])
    old = add_image(client, gid, "stack-old", {"E1": 1})

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": old["id"], "bad_exposures": ["NOPE"]},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_exposures"

    r = client.post(
        f"/grids/{gid}/reconstructions",
        json={"old_image_id": 9999, "bad_exposures": []},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "old_image_not_in_grid"


# ------------------------------------------------------------------ 签发


def test_issue_plan(client):
    _, plan, _ = fractional_scenario(client)
    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "issued"
    # 重复签发幂等
    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.json()["status"] == "issued"


def test_issue_rejected_when_used_image_offline(client):
    _, plan, imgs = fractional_scenario(client)
    r = client.patch(f"/images/{imgs['a']['id']}", json={"readable": False})
    assert r.status_code == 200

    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "stale_plan"
    assert detail["offline_images"] == [
        {"image_id": imgs["a"]["id"], "name": "stack-a"}
    ]
    # 退回后仍保持 computed,可重新试算
    assert client.get(f"/plans/{plan['id']}").json()["status"] == "computed"
    # 用图重新上线后可签发
    client.patch(f"/images/{imgs['a']['id']}", json={"readable": True})
    assert client.post(f"/plans/{plan['id']}/issue").status_code == 200


def test_issued_plan_is_historical(client):
    _, plan, imgs = fractional_scenario(client)
    assert client.post(f"/plans/{plan['id']}/issue").status_code == 200
    # 签发后用图下线:已签发是历史事实,重复签发幂等返回,不再复核
    client.patch(f"/images/{imgs['a']['id']}", json={"readable": False})
    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.status_code == 200
    assert r.json()["status"] == "issued"


def test_issue_unaffected_by_unrelated_image_offline(client):
    gid, plan, _ = fractional_scenario(client)
    # 方案算出后登记一张无关图并下线
    add_exposures(client, gid, ["E7"])
    unrelated = add_image(client, gid, "unrelated", {"E7": 1}, kind="original")
    client.patch(f"/images/{unrelated['id']}", json={"readable": False})

    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "issued"


def test_issue_unknown_plan(client):
    assert client.post("/plans/9999/issue").status_code == 404
