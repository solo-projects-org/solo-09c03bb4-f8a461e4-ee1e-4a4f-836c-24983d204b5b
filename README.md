# 叠加图重建取图方案服务

巡天组场景:一张叠加图混入坏曝光,部分原片已离线。本服务在同一网格上登记
原片 / 叠加图及其所含原始曝光的整数权重,针对"旧图剔除坏曝光"的目标,从
当前**可读**的图中做有理数域上的**精确试算**,给出取图方案(图号 + 精确分数
系数,允许负系数即"减图"),并在方案签发前复核用图可读性。

技术栈:FastAPI + SQLite(标准库 `sqlite3`)+ `fractions.Fraction` 精确求解。

## 核心思路

把每张图看作曝光空间中的一个整数列向量 `v`(第 i 个分量 = 该图含第 i 个曝光
的权重)。指定旧图与要剔除的坏曝光后:

- **目标向量 t**:旧图权重中坏曝光置 0;网格内其余曝光(额外曝光)目标为 0;
- **候选图**:本网格全部可读图(含旧图自身,若仍可读——`旧图 − 坏曝光原片`
  往往是最省的方案);
- **求解**:`V·c = t` 在 **Q** 上精确求解(Gauss-Jordan 消元,`Fraction`
  运算,无浮点误差),自由变量取 0。组合后坏曝光与额外曝光权重必为 0,
  其余曝光精确保留旧图权重;
- **无解** → `422 no_solution`(无法重建);
- **签发**:复核方案全部用图仍可读,任一已下线 → `409 stale_plan`
  (退回重算);无关图下线不影响签发。已签发的方案是历史事实,重复签发幂等
  返回,不再复核。

## 派生图的稀疏存储

同一基准叠加图的派生物往往只差几项曝光权重。登记派生图时照常交**完整权重
表**,另附 `base_image_id` 指向**同网格内直接登记**的基准叠加图(基准不能再
挂基准,避免链式引用):

```json
{"name": "derived-a", "kind": "stack", "base_image_id": 2,
 "weights": {"E1": 1, "E3": 1}}
```

- 基准图在 `image_weights` 中保存完整权重;派生图只在
  `image_weight_diffs`(曝光, 新权重)中保存差异——**完整表中省去的曝光即
  删除(权重 0)**,其余为新增 / 修改后的权重。
- 每张派生图新增的权重行数只随**增删改的项数**增长(相对基准完全一致时为 0
  行),另加一个固定的 `base_image_id` 引用。
- 查图、试算、回查方案都按各图**完整精确权重**处理:完整权重 = 基准权重叠加
  差异,由 `app/weights.py` 按需解析。
- 一次试算中所有候选图共用一个解析缓存,同一基准的完整权重**只从库里读一遍**,
  多张候选派生图只各读一次自身差异。
- 基准图下线后,仍可读的派生图照常参与试算(解析只读取存储,不看可读状态)。
- 登记失败(未知曝光 / 重名 / 基准非法)整事务回滚,库中不留新图或残余权重。
- 直接用原 SQLite 卷启动时,`init_db()` 就地迁移旧库(`images` 补
  `base_image_id` 列、建索引、建差异表),旧库里已有叠加图可直接作基准。

## 快速启动(Docker Compose)

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ,SQLite 数据持久化在命名卷 app-data(/data/app.db)
```

本地开发(不需要 Docker):

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # 默认库文件 ./app.db,可用 DATABASE_PATH 覆盖
pytest                               # 运行测试
```

## 试跑

服务启动后执行端到端脚本(依赖 `curl`、`jq`,可用 `BASE` 覆盖地址):

```bash
./examples/requests.sh
```

脚本覆盖:登记网格/曝光/图 → 试算剔除坏曝光 → 用图下线后签发被退回(409)→
重新试算(自动改用减图)→ 无关图下线照常签发(200)→ 退回方案恢复 →
无解示例(422)→ 基准 + 派生图稀疏登记 → 查派生图回显完整权重 →
基准下线后派生图照常试算。

手工 curl 示例:

```bash
# 建网格、登记曝光
curl -X POST localhost:8000/grids -H 'Content-Type: application/json' -d '{"name":"field-1"}'
curl -X POST localhost:8000/grids/1/exposures -H 'Content-Type: application/json' \
  -d '{"labels":["E1","E2","E3"]}'

# 登记原片与旧叠加图(weights 为 {曝光标签: 非零整数权重})
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"orig-e2","kind":"original","weights":{"E2":1}}'
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"stack-old","kind":"stack","weights":{"E1":1,"E2":1,"E3":1}}'

# 登记派生图:完整权重表 + base_image_id(省去的曝光即删除)
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"stack-derived","kind":"stack","base_image_id":2,
       "weights":{"E1":1,"E3":1}}'

# 下线上线
curl -X PATCH localhost:8000/images/1 -H 'Content-Type: application/json' -d '{"readable":false}'

# 试算:旧图剔除坏曝光 E2
curl -X POST localhost:8000/grids/1/reconstructions -H 'Content-Type: application/json' \
  -d '{"old_image_id":2,"bad_exposures":["E2"]}'

# 签发方案
curl -X POST localhost:8000/plans/1/issue
```

响应中每个方案项给出 `image_id`、`numerator`/`denominator` 及字符串形式的
`coefficient`(如 `"3/2"`、`"-1"`),均为精确分数。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/grids` | 建网格(重名 409) |
| GET | `/grids/{id}` | 查网格 |
| POST | `/grids/{id}/exposures` | 批量登记曝光(幂等) |
| GET | `/grids/{id}/exposures` | 列曝光 |
| POST | `/grids/{id}/images` | 登记原片/叠加图及整数权重;叠加图可附 `base_image_id` 稀疏存储(未知曝光 / 非法基准 422,重名 409) |
| GET | `/grids/{id}/images` | 列图 |
| GET | `/images/{id}` | 查图 |
| PATCH | `/images/{id}` | 更新可读状态 `{readable: bool}` |
| POST | `/grids/{id}/reconstructions` | 试算取图方案(无解 422 `no_solution`) |
| GET | `/plans/{id}` | 查方案 |
| POST | `/plans/{id}/issue` | 签发方案(用图下线 409 `stale_plan`) |

## 测试

```bash
pytest        # 34 个用例:求解器单测 + API 端到端(含派生图稀疏存储、共用基准、旧库迁移、签发复核)
```

## 设计取舍与已知限制

- 候选图包含旧图自身(若可读):允许"旧图 − 坏曝光原片"这类最省方案;
  旧图已离线时自动退化为用其他可读图重建。
- 多解时取自由变量为 0 的特解(确定性,按图号顺序选主元),不做"用图最少"
  等优化——可作为后续改进项。
- 图登记后权重不可变(只有可读状态可更新),保证已算方案不被悄悄改坏。
- 派生图必须挂同网格内直接登记的基准叠加图:基准的权重不依赖其他基准,
  解析是确定的两层结构;基准图下线不影响派生图读取。
- 派生图与基准图的可读状态各自独立;基准下线后派生图仍可被列为候选。
- SQLite 单写者,适合单实例部署;多实例/高并发需换外部数据库。
- 未做认证鉴权;曝光标签、图名按网格隔离,跨网格互不可见。
