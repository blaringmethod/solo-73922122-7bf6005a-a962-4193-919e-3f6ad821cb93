# 展台调平配垫服务

木工在拼展台时，几块台面要拼到同一高度。这个服务登记板脚的未垫高度、现场垫片的
厚度与总片数，按"先少返工、再少用片"的规则开出一张配垫单；已拧紧的脚和实际叠法
会保留在记录里，高度记错时更正后再开单，就会把需要改叠法的紧固脚列为返工。

* 尺寸单位统一为**十分之一毫米**（0.1 mm），全部接口输入输出都是整数。
* 每脚最多叠两片，垫后所有脚必须同高；各厚度用量不得超过登记的总片数。
* 开单只给建议，绝不改动实装记录；找不到可行配法时也照常留一张单并写明原因。

## 启动

```bash
docker compose up --build
```

然后打开：

* 交互式接口文档：<http://localhost:8000/docs>
* 健康检查：<http://localhost:8000/health>

SQLite 文件位于命名卷 `stand-data` 的 `/data/stand.db`，重建容器不丢数据。
删库重来：`docker compose down -v`。

不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
DATABASE_URL=sqlite:///./data/stand.db uvicorn app.main:app --reload
```

跑测试：`python3 -m pytest -q`（不依赖 Docker，使用临时 SQLite 文件）。

## 数据模型

| 资源 | 说明 |
| --- | --- |
| `shim_types` | 垫片型号：名称、厚度、总片数。至多 4 种，名称与厚度不可重复。 |
| `feet` | 板脚：名称、未垫高度（最新值）、是否拧紧、实际叠法（型号 id 列表）。总脚数 2～6。 |
| `height_records` | 每次登记或更正高度都追加一条，最新的即当前值。 |
| `tightening_records` | 每次登记/撤销紧固都追加一条，保留实际叠法。 |
| `shim_sheets` / `sheet_lines` | 配垫单快照：目标高度、各脚建议叠法、用量、返工脚、单据生成时的脚状态与垫片目录。 |

实际叠法用垫片型号 id 表示，例如 `[1, 2]` 表示一片 1 号垫片加一片 2 号垫片。
单据行同时返回 `stack_detail`（型号名与厚度），便于现场核对。

## 求解规则（`app/solver.py`）

1. 枚举所有能让全部板脚同高的目标高度——每脚的可达高度至多 `1 + T + T(T+1)/2`
   个（T ≤ 4），取交集后逐目标做小规模动态规划。
2. 每脚叠法只能是空、单片的某型号、或两片（可同型号）的组合。
3. 紧固脚：
   * 建议叠法与其实际叠法相同 → **保留**，其实装垫片继续计入该型号用量；
   * 不同 → 记为**返工**，原实装垫片释放回库存，新叠法重新占用片数。
   * 连"不垫片"也是一种叠法，所以实际为空、建议为空时不算返工。
4. 目标按字典序比较：`(返工脚数, 总片数)` 最小；再按目标高度、用量向量排序，保证同样
   输入永远得到同一张单。
5. 不可行的情况：没有任何共同高度（`无法用每脚至多两片垫片让所有板脚达到同一高度`），
   或共同高度存在但片数不够（`…总片数不足…`）。

## 在 /docs 试一张"更正高度后的返工单"

以下步骤对应 `tests/test_api.py::test_full_rework_flow_after_height_correction`。

1. `POST /shim-types` 两次：

   ```json
   {"label": "10mm", "thickness_dmm": 10, "total_pieces": 8}
   {"label": "20mm", "thickness_dmm": 20, "total_pieces": 8}
   ```

2. `POST /feet` 三次：A=1000、B=990、C=1000。

3. `POST /feet/1/tightening`（A 已拧紧，实际叠了一片 10 和一片 20）：

   ```json
   {"tightened": true, "actual_stack": [1, 2]}
   ```

4. `POST /sheets`。第一张单：目标 1030，A 保留原叠法，B 叠两片 20，C 叠 10+20，
   `rework_count = 0`，`kept_usage = {"10mm": 1, "20mm": 1}`。

5. 发现 A 的未垫高度记错了 10（十分之一毫米），`POST /feet/1/height-correction`：

   ```json
   {"unshimmed_height_dmm": 1010}
   ```

   高度历史新增一条；A 的 `tightened` 与 `actual_stack` 不变。

6. 再 `POST /sheets`。第二张单：目标 1010，`rework_feet = ["A"]`，
   A 的 `stack = []`（原 30 的叠法必须拆掉），B 补一片 20、C 补一片 10，
   `total_pieces = 2`，`kept_usage` 归零、`new_usage = {"10mm": 1, "20mm": 1}`。
   A 的 `actual_stack` 仍显示 `[1, 2]`，实装记录没有被开单动作改写。

7. `GET /feet/1/records` 可以看到两条高度记录（1010、1000）和一条紧固记录。

若要试无解单据：把两种垫片的总片数改成 1，再开单，会得到 `feasible=false` 与原因，
单据与各脚的实装记录仍然保存。

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/shim-types` | 登记垫片型号（≤ 4 种） |
| GET | `/shim-types` | 列出垫片型号 |
| PATCH | `/shim-types/{id}` | 更正厚度/总片数/名称 |
| DELETE | `/shim-types/{id}` | 删除型号（历史单据保留快照） |
| POST | `/feet` | 登记板脚（总数 2～6） |
| GET | `/feet` | 列出板脚最新状态 |
| GET | `/feet/{id}` | 板脚详情含历史 |
| DELETE | `/feet/{id}` | 删除板脚（历史单据保留快照） |
| POST | `/feet/{id}/height-correction` | 更正未垫高度并留痕 |
| POST | `/feet/{id}/tightening` | 登记/撤销紧固及实际叠法 |
| GET | `/feet/{id}/records` | 高度与紧固记录（最新在前） |
| POST | `/sheets` | 按最新记录开配垫单 |
| GET | `/sheets` | 配垫单列表 |
| GET | `/sheets/{id}` | 配垫单详情 |

## 文件

```
app/solver.py    纯求解器：候选高度枚举 + 每型号用量 DP
app/models.py    SQLAlchemy 模型（脚、历史、垫片、单据快照）
app/schemas.py   Pydantic 请求/响应
app/main.py      FastAPI 路由与单据组装
app/db.py        SQLite 引擎、建表、外键开启
tests/           单元、接口、暴力对拍测试
```
