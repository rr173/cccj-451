# 共耕园灌溉维修协同后端（Python + SQLite，本地可运行）

灌溉维修临时穿过由不同小组照管的地块时，园方需要：工人到场即可开工，并清楚
还有哪些小组尚未同意；地块刚调整过也要保留仍然有效的同意。在此之外，几段
灌溉管路同时维修、几张工单共用同一处停水隔离时，园方还要能**停水挂牌**并
**分批复水**：一张工单完工后尽早给可恢复的用水点复水，同时保证仍在维修的
管段持续断水、持续供水点不中断。本项目用一个**仅依赖 Python 标准库
（`http.server` + `sqlite3`）** 的 HTTP 后端实现这两套规则，所有几何计算都是
整数毫米的精确运算，不按毫米面积铺开。

## 1. 快速开始

环境：Python 3.10+（开发与测试在 Python 3.11 / SQLite 3.40 上完成），无需
`pip install` 任何依赖。

```bash
cd garden_irrigation

# 方式 A：一键启动（默认 127.0.0.1:8000，数据库 ./data/garden.db）
./run.sh

# 方式 B：直接用模块
GARDEN_PORT=8000 GARDEN_DB=./data/garden.db python3 -m garden
```

启动后打印全部模拟身份与令牌。健康检查：

```bash
curl -s http://127.0.0.1:8000/api/health
curl -s http://127.0.0.1:8000/api/actors      # 查看模拟身份和令牌
```

另一个终端运行自带的场景演示（会在临时数据库里内嵌启动服务，自动跑完
必展场景并做断言）：

```bash
python3 demo.py
# 停水挂牌与分批复水场景（共享隔离、现场回报延迟）：
python3 demo_network.py
# 备件按批次领用、装换与召回场景（完工守卫、跨工单换件）：
python3 demo_parts.py
# 用水结算场景（启用计费表、出账、缴款、补正调整、预存冲抵、拒更正）：
python3 demo_water.py
# 或指向已运行的服务：
python3 demo.py --base-url http://127.0.0.1:8000
python3 demo_water.py --base-url http://127.0.0.1:8000
```

自动化测试（57 个用例，含真实 HTTP、并发竞赛、重启恢复）：

```bash
python3 -m unittest discover -s tests -v
# 只跑几何内核：
python3 -m unittest tests.test_geom -v
# 只跑地图同意/换界：
python3 -m unittest tests.test_api -v
# 只跑管网挂牌/复水：
python3 -m unittest tests.test_network -v
# 只跑备件批号领用/装换/召回：
python3 -m unittest tests.test_parts -v
# 只跑用水结算（14 例：核算/取整/补正调整/缴款冲抵/并发/重启）：
python3 -m unittest tests.test_water -v
```

## 2. 模拟身份（本地模拟，非真实鉴权）

所有写请求需要身份。推荐用法：请求头 `Authorization: Bearer <token>`；
也接受 `X-Actor-Token: <token>` 或便捷的 `X-Actor-Id: <actor_id>`。
服务首次初始化时写入以下身份（令牌也可经 `GET /api/actors` 获取）：

| actor_id | 角色 | 令牌 | 说明 |
|---|---|---|---|
| `admin` | 园方 | `tok-admin-0001` | 唯一可登记/整份更新地图 |
| `team-a` | 地块管理小组 | `tok-team-a-0002` | 甲小组（种子地图中管理两个不相邻矩形） |
| `team-b` | 地块管理小组 | `tok-team-b-0003` | 乙小组 |
| `team-c` | 地块管理小组 | `tok-team-c-0004` | 丙小组 |
| `applicant-wang` | 工单申请人 | `tok-wang-0005` | 王师傅，工单 `WO-*` 的申请人 |
| `applicant-li` | 工单申请人 | `tok-li-0006` | 李师傅，用于验证“本人开工/完工” |

权限矩阵：

| 操作 | 园方 admin | 小组（以自己身份） | 工单申请人（仅本人工单） |
|---|---:|---:|---:|
| 登记/整份更新分区 `POST /api/map/updates` | ✅ | 403 | 403 |
| 提交工单 `POST /api/orders` | 403 | 403 | ✅ |
| 签字 `POST /api/orders/{code}/consents` | 403 | ✅（只能签本小组） | 403 |
| 开工 `POST /api/orders/{code}/start` | 403 | 403 | ✅ 仅本人工单 |
| 完工 `POST /api/orders/{code}/complete` | 403 | 403 | ✅ 仅本人工单 |
| 备件品类/到货/发退料/召回 `POST /api/parts/*` | ✅ | 403 | 403 |
| 安装/换件 `POST /api/orders/{code}/parts/install` | 403 | 403 | ✅ 仅本人且施工中工单 |

## 3. 核心业务规则与实现对应

### 3.1 矩形与分区（精确、可覆盖大型园区）

- 位置一律是**整数毫米半开矩形** `[x1,x2) × [y1,y2)`（JSON 中为
  `{"x1":..,"y1":..,"x2":..,"y2":..}`，也接受 `[x1,y1,x2,y2]` 数组）。
- 边缘接触（如 `[0,10)` 与 `[10,20)`）交集面积为 0，**不算重叠**。
- 园方登记**一块固定矩形园地**（种子为 `[0,120000)×[0,80000)`，即 120m×80m），
  以及覆盖整园的分区；每个分区矩形归属一个小组，**同一小组可拥有多个矩形**
  （种子里 `team-a` 就有左右两条）。
- 每次地图更新都是**整份替换**。提交前用坐标压缩网格校验：把所有矩形边和
  园地边作为切线，得到若干初等单元格；园内每个单元格必须**恰好被一个分区
  覆盖**——多一个管理人即重叠、零个即缺口，全部返回 `400 partition_not_exact`。
- 复杂度只与矩形/边的数量有关（网格单元格数 O(n²)），**不随坐标毫米跨度或
  地图面积增长**；`tests/test_geom.py::test_results_independent_of_millimeter_scale`
  用 1 mm 与 10⁹ mm 同拓扑对比验证面积成比例且耗时可忽略。

### 3.2 工单与作业面积

- 工单有客户端编号 `code`（`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`）和一个或
  多个园内矩形；所有矩形必须在固定园地内且边长为正。
- 重叠部分按**同一处作业面积**处理：范围 `W` 是提交矩形的并集
  （`garden/geom.py` 的坐标压缩并集分解），面积只计一次。
- 同 `code` 同范围由同一申请人重复提交是安全的业务重放；同号不同范围
  `409 order_code_conflict`；同号被其他申请人占用 `409 order_code_taken`。

### 3.3 同意的时间语义（本系统的关键）

每次签字记录：签字时地图版本 `v_s`、小组 `g`、以及精确的签字区域
`C = W ∩（v_s 中 g 管理的全部矩形并集）`，以互不重叠的整数矩形片段持久化。

每次整份换界（`v_{k-1} → v_k`）先算出**换手片段**集合
`F = {p : m_{k-1}(p) ≠ m_k(p)}`，每个片段带 `old_group → new_group`。
对每个仍处于 `open` 状态工单的每份签字 `S`：

```
新失效片段 = (F ∩ C_S) − 该签字此前已失效的全部几何
```

- 也就是说，**签字后只要某点换过管理人，该签字在该点的同意就永久失效**；
  即使后来界线转回原小组也不复活（旧失效片段参与减法，不会被第二次换界重复
  记账）。
- 签字后**始终由原小组管理**的部分继续有效；矩形编号、拆分、合并本身不影响
  同意——系统只认几何点上的管理人历史，不认矩形身份。
- 小组可以随时对 `open` 工单**重新签字**：新签字按当前地图计算
  `C_new = W ∩ 当前该组管理区域`，把新划入（包括“转走又转回”）的面积重新
  纳入有效同意。

工单详情实时给出：

- `coverage.missing_area_mm2` 与 `coverage.missing_groups[]`：当前仍缺
  现时有效同意的面积，以及按**当前管理人**归组的负责小组和矩形片段——这就是
  “还需要哪些小组同意”的答案；
- 每份签字的 `signed_area_mm2 / valid_area_mm2 / valid_rects / fragments`；
- `consents[].invalidations[]`：每条失效对应哪次换界
  （`map_version_seq`、`change_fragment_id`、`old_group_id → lost_to_group`、
  受理序号、时间、面积、矩形），可事后核对“签过什么、哪次换手使哪部分失效”；
- `timeline` 与全局 `GET /api/events` 是按 `events.seq` 排列的受理台账。

### 3.4 开工、施工中换界限制、完工冻结

- 只有 `coverage.consent_complete == true`（作业范围内每一处都有某份**现时
  有效**同意）时，工单申请人才可 `POST .../start`；否则
  `409 consent_incomplete`，响应 `details.coverage` 直接带缺面积/小组。
- 开工时写入 `start_snapshot`：开工地图版本、当时全园管理人矩形、工单范围、
  以及被认可的各签字有效片段。工单变为 `in_progress`。
- 开工后园方仍可调整**其他地方**；但一次整份分区更新只要其换手片段与任何
  `in_progress` 工单的 `W` 有正面积交集，就**整份拒绝**
  （`409 map_update_blocked_by_active_orders`，`details.blocking_orders` 列出
  工单与相交矩形），地图版本不前进。拒绝发生在任何写入之前的校验阶段。
- 申请人本人 `POST .../complete` 后工单 `completed`，换界限制解除；此后地图
  可穿过原范围变化，但已完成工单的范围、开工时管理人、签字与失效审计**全部
  冻结保留**（系统不再为非 `open` 工单追加失效记录，且快照持久化）。

### 3.5 并发受理顺序与请求号幂等

- 每个写请求在服务进程内经过同一把可重入写锁，并在一个
  `BEGIN IMMEDIATE` SQLite 事务中完成“校验→写入→回执”；SQLite 另开
  WAL、`busy_timeout`。因此签字、换界、开工的并发执行对应**某个完整的串行
  受理顺序**，顺序就是 `events.seq`（单调递增）。
- 每个写请求必须带客户端 `request_no`（请求号）。`request_receipts` 表按
  请求号保存身份、操作、规范化载荷哈希、HTTP 状态与原始响应：
  - 同请求号 + 同身份 + 同内容 → 重放**原回执**（响应头
    `X-Idempotent-Replay: true`，含被拒绝的业务回执）；
  - 同请求号 + 同身份 + 不同内容 → `409 request_no_payload_mismatch`；
  - 同请求号 + 另一身份 → `403 request_no_actor_mismatch`（冒用请求号）。
- 业务校验失败（如缺同意、换界被拦）也会作为该请求号的回执落库，所以“同号
  同内容重试”永远得到第一次的结论；想在状态变化后重新办理，请用**新请求号**。

### 3.6 重启继续办理

所有状态在 SQLite 文件中（默认 `data/garden.db`，WAL 旁生
`garden.db-wal/-shm`）。重启进程并指向同一 `GARDEN_DB` 即恢复：身份、地图
全部版本与换手片段、工单、签字、失效审计、事件台账与请求回执都在。
`tests/test_api.py::test_state_survives_process_restart` 用两个服务器实例
复用同一数据库文件验证了这一点。

## 4. 固定管网、停水挂牌与分批复水

第二套规则围绕一套**固定管网**展开（`garden/network.py` 图引擎 +
`garden/service_network.py` 服务）。园方先登记一次，之后现场阀位的唯一变化
来源就是已签发指令的回报。

### 4.1 管网模型与有水判定

- 管网是节点间的**无向图**：管段双向；每只管段要么带**一只阀**（一只阀只
  控制一段管，全系统最多 **14 只阀**），要么是**无阀管段**（始终连通）。
- 节点分三类：供水源 `source`、用水点 `outlet`、普通节点 `junction`。
- 用水点又分两种：`critical: true` 的**持续供水点**（不设权重），其余普通
  用水点各带一个**正整数复水权重** `weight`。
- 登记时给出每只阀**已确认的开关位置**；从任一水源沿当前连通管段能到达的
  节点算**有水**。登记会校验：结构连通、普通用水点权重为正整数、且初始阀位
  已满足全部持续供水要求（否则 `400 initial_supply_violated`）。
- 无阀管段才能登记为工单的**停水检修管段**；带阀管段被引用直接
  `400 pipe_has_valve`。

### 4.2 关阀指令批次与现场回报

- 园方一次可在 `POST /api/network/valves/close-batch` 签发多条关阀指令。
  只有**当前确认开启且没有未决指令**的阀可关；同一阀一次只能有一条未决指令
  （违反分别报 `409 valve_not_open` / `409 valve_has_pending_command`）。
- 整批以任意顺序执行、任意部分成功，仍须维持持续供水：由于关阀只会缩小可达
  范围，服务用“本批全部到位”这一最干情形做一次判定，持续供水点会断水即整批
  拒绝（`409 continuous_supply_violated`），不产生任何指令。
- 现场按**指令号** `POST /api/network/commands/{id}/report` 回报：
  - `result=done`：已到目标位，阀的确认位置翻转（关阀指令→`closed`，开阀→`open`）；
  - `result=no_action`：未动作，确认位置保持原位；
  - 回报前阀可能仍在原位、也可能已到目标位，不同阀的结果独立；
  - 迟到回报只能结算自己的指令；对已结算指令的**冲突回报**报
    `409 command_result_conflict`，**重复同一回报**（新请求号）取回原结果
    （响应 `repeat: true`）。现场状态变化仅来自这些指令。

### 4.3 “全部可能阀位”的世界模型与挂牌

- 在任意时刻，已确认阀位是固定的；每只带未决指令的阀则可能仍在原位、也可能
  已到目标位。`network.possible_worlds` 据此枚举当前**仍可能发生的全部阀位
  世界**（不同阀独立，故为 2^未决数 个世界，无未决时只有一个世界）。
- 工单挂牌 `POST /api/network/lockouts` 的条件：在**全部可能世界**里，该工单
  每条检修管段的**两端都与水源断开**。任一世界里有一端仍有水即
  `409 lockout_not_achievable`，并在 `details` 给出肇事世界与湿端点。
- 须停水的工单仍由申请人按原规则开工（同意齐备等不变），且**开工时必须已经
  挂牌**，否则 `409 lockout_not_tagged`。挂牌从受理起就约束复水；只有申请人
  **完工**才解除该工单自己的挂牌（`lockout.release` 事件）。两张工单即使检修
  同一段，也各自挂牌、各自解除（`lockouts` 表按工单+管段独立成行，部分唯一
  索引保证同工单同管段同时只有一个有效挂牌）。

### 4.4 分批复水的择优算法

`POST /api/network/valves/reopen-batch` 由服务自动选一批开阀（允许空批）。

- 候选阀 = **已确认关闭且自身没有未决指令**的阀（最多 14 只，枚举 2^候选数
  个选项，最坏约 0.8 秒）。
- 对每个候选子集，在每个可能世界（含**其他未决动作的任何结果**）下校验：
  - 本批**只打开一部分**（任意真子集，含一只不开）以及**整批全开**时，所有
    挂牌未完工检修管段的两端都仍与水源断开；
  - 持续供水在所有这些配置下都成立（最干的零开阀情形已给出下界）。
- 在全部安全选项中，按“**整批全成功、其他未决结果仍未知时能保证有水的普通
  用水点总权重**”择优；保证有水 = 该用水点在整批全开的每个世界里都湿（取
  交集）。同权重选**阀最少**，再选阀编号**字典序最小**的一组。
- 响应给出选中的阀、签发的开阀指令（沿用同一回报规则）以及保证有水的普通
  用水点与总权重；空批返回 200、非空批返回 201。

### 4.5 查询与持久化

- `GET /api/network`：节点/管段/阀、各阀确认位置与未决指令、当前湿节点集合与
  持续供水是否成立；`GET /api/network/commands`（及 `/commands/{id}`）查指令；
  工单详情 `GET /api/orders/{code}` 新增 `repair_pipes`、`lockouts` 与汇总
  `lockout`（`required / active_count / all_tagged`）。
- 管网、阀位、指令、挂牌、事件台账与请求回执全部落 SQLite，进程重启后继续
  办理；签发、回报、挂牌、开工、完工并发时经同一把写锁 + `BEGIN IMMEDIATE`
  事务按一个完整受理顺序（`events.seq`）生效，请求号幂等规则与既有功能一致。

### 4.6 必展场景与测试对应

- **共享隔离下的部分复水 + 现场回报延迟**：`demo_network.py` 与
  `tests/test_network.py::test_shared_isolation_partial_reopen_and_delayed_reports`。
  演示管网两支路共用同一水源侧隔离，每支路“上游阀 → 普通用水点 → 下游隔离阀
  → 无阀检修管 → 末端用水点”；两单各自挂牌后，复水只选上游阀恢复普通用水点
  （权重 30），下游隔离阀始终不选；开阀指令未决期间再办复水只得空批，迟到的
  “未动作/已到位”独立结算后用水点按实际阀位恢复。
- 其余覆盖：登记校验与初始供水、关阀批次持续供水拦截、未决不确定性下拒挂牌、
  回报冲突/重复/迟到、开工验牌与完工解牌、权重→阀数→字典序择优、并发回报线性
  化、请求号幂等与重启持久化（共 13 个管网用例）。

## 5. 备件按批号领用、装换与召回

第三套规则围绕**备件批号**展开（`garden/service_parts.py` 服务 + 只追加的
数量台账）。园方收到供货商召回通知时，要能回答：这一批还剩多少在库房、多少
在维修人员手上、当前装在哪些管段的哪些安装位、哪些仍需换下。

### 5.1 批号、品类与只追加数量台账

- 园方先登记**备件品类**（`POST /api/parts/categories`，如 `VALVE-100`），
  再按**批号**登记到货（`POST /api/parts/batches/arrivals`）。同一批号可
  **分次到货**、数量累加，但**品类固定**：对已存在批号报不同品类直接
  `409 batch_category_fixed`；首次到货引用不存在的品类 `404 category_not_found`。
- 所有数量都是**正整数件**。数量变化全部写只追加表 `part_stock_ledger`，
  每行带在库/手持/在装/废件四个桶的有符号变化（四者之和恒为 0）。每个批号
  守恒不变量：
  `累计到货 = 在库总量 + 各工单手持总量 + 当前在装总量 + 累计废件总量`。
- 在库的**可用/隔离**区分不另记账，而由批号召回标记实时推导：未召回批的在库
  即可用；召回批的在库全部隔离。因此**召回之后的到货、退料自动计入隔离库存**。

### 5.2 发料与退料（多批次、整批成败）

- 园方从可用库存向**尚未完工**（`open`/`in_progress`）的管段检修工单发料
  （`POST /api/parts/issue`），或确认工单把手上**未安装余料**退回
  （`POST /api/parts/return`）。一次请求可含多个批号条目。
- **任一条目不成立就整次拒绝、不写任何台账**：未知批号 `404 batch_not_found`、
  可用库存不足 `409 insufficient_available_stock`、手持不足
  `409 insufficient_held_parts`、同请求批号重复 `400 duplicate_batch_in_request`、
  向已完工工单办理 `409 order_not_unfinished`。
- 退料回到**该批自己的在库桶**，再按该批当前召回状态处置（召回批退料即隔离），
  手持数量按 `order_code + batch_no` 独立追踪。

### 5.3 安装与换件（记录号身份是关键）

申请人本人可为**施工中**工单登记一批安装或换件
（`POST /api/orders/{code}/parts/install`）。每条目提交：检修管段 `pipe_id`、
安装位编号 `position_no`（正整数或字符串，统一按字符串识别）、实际使用批号
`batch_no`，以及该安装位**预期的当前安装记录编号** `expected_record_id`——
空位必须明确写 `null`（缺键 `400 missing_expected_record_id`）。

- 安装位按**管段 + 编号**识别，每个位置同时至多一条在装记录（部分唯一索引）；
  **每批每个位置全历史至多操作一次**（`409 batch_position_already_operated`）。
- 服务为**每次安装返回自己的记录编号** `record_id`。换件必须对上**当时仍在装
  的那条记录**：预期 `null` 但位置有人 `409 position_not_empty`；预期号与当前
  在装号不符 `409 expected_record_mismatch`（响应给出实际记录号）。哪怕同批次
  换过一回，新旧记录编号也始终区分。
- 每个位置装一件；**换件须用相同品类**，否则 `409 category_mismatch`。
- 被换下的件**登记为废件**（台账 `scrap` 移动、安装记录置 `removed` 并记录
  拆换工单），不能再发给其他工单。
- 安装位置必须落在**本工单的检修管段**内（`409 pipe_outside_order_scope`），
  且必须能从本工单手上**足量取得未召回备件**（召回批 `409 batch_recalled`，
  含已发到手上的件；数量不足 `409 insufficient_held_parts`）。
- **整批安装和换件一起生效**：先把本批所有被替换记录置 `removed`，再统一插入
  新记录与台账；任何一条校验失败整批拒绝、现场不变。

### 5.4 召回、待换清单与查询

- 园方按批号发布召回（`POST /api/parts/recall`，可带 `reason`）。生效后该批
  **不能再发料或安装**——包括此前已发到工单手上的件；同批后来的到货/退回仍
  计入隔离库存。重复发布召回返回业务重放（`business_replay: true`）。
- 批号全景 `GET /api/parts/batches/{batch_no}` 返回：
  - `quantity`：`arrived_total / warehouse_total / available / quarantined /
    held_total / installed_total / scrapped_total`；
  - `held_by_order`：仍由各工单持有的件数；
  - `installed`：**当前装有该批**的管段、安装位，以及**是哪张工单装的**；
  - `pending_replacement`：**待换清单**——当前在装且属召回批的位置；已拆件
    自然从清单消失；
  - `removed_records`：已拆下件的**原安装及拆换记录**（安装工单、拆换工单、
    被替换记录号、时间），可事后追溯。
- 列表 `GET /api/parts/batches?category_id=&recalled=true|false`，品类列表
  `GET /api/parts/categories`。同一处若先由甲工单（已完工）安装、后由乙工单
  换掉，召回**按当前在装情况**列报：旧批号进入废件与 `removed_records`，
  待换清单只看当前在装记录。

### 5.5 完工与解除挂牌守卫、跨工单换件

- 工单只要**还有手持备件**（`held_parts`），或**它装的召回件仍在位**
  （`recalled_parts_installed`），就不能办理完工、也就不能解除挂牌：
  `409 order_completion_blocked_by_parts`，`details` 列出具体手持件与在装召回件。
  现场退清余料并换下仍在位的召回件后即可继续办理。
- **召回已经完工工单所装备件**时，可以用另一张**覆盖相应管段**的检修工单换件：
  新工单对同管段独立挂牌、开工，凭当前仍在装的记录号办理换件；拆换记录同时
  保留原安装工单与实际拆换工单。

### 5.6 并发、幂等与持久化

发退料、安装、召回与完工都走与地图/管网相同的**进程内写锁 + `BEGIN IMMEDIATE`
事务**，在一个完整受理顺序（`events.seq`）内完成“校验→写入→回执”，因此数量、
安装位置、工单状态与挂牌共同符合某个线性化结局（如召回与安装并发时，只有
“召回先生效则安装被拒”或“安装先生效则进入待换清单”两种一致结果）。全部写请求
沿用模拟身份与 `request_no` 请求号幂等回执，状态落 SQLite，**重启后能继续追踪
和办理**（`tests/test_parts.py` 含真实并发竞赛与跨重启用例）。

## 6. 用水结算：总表/分表、责任交接、月度出账、补正调整与缴款

第四套规则解决题目中的结算闭环：园方按**总表**向供水方付费，再按绑定到
既有用水点的**分表**向管理小组收费；抄表时刻不齐、月底收款后又收到补抄或
交接更正时，系统用**版本化记录 + 不可变账单 + 签出差额调整单**保证
"结账、收款、更正后查清各组欠费/预存"全部可核对、可重启续办。

所有时间字段都是 **UTC 整秒 epoch 整数**（如 `1767225600` =
`2026-01-01T00:00:00Z`），所有金额都是**整数分**，读数是**非负整数升**；
核算全程用 `fractions.Fraction` 精确有理运算（`garden/water_settle.py`），
没有浮点误差。

### 6.1 一次启用一套计费表（仅一次）

`POST /api/water/scheme`（admin）启用唯一一套计费表，必须**先登记固定管网**
（`POST /api/network`），因为分表要绑定到 `network_nodes.kind='outlet'` 的
既有用水点：

- `start_at`：统一起算时刻，必须是 **UTC 月初 00:00:00 整秒**（校验
  `day=1, h/m/s=0`），也是第一个可出账月；
- `unit_price_fen`：全园单价，正整数分/升，总表与各分表同价；
- `master_meter`：恰好一块总表 `{meter_id, initial_reading}`，起始累计读数
  固定为起算时刻的 version=1 `initial` 记录；
- `sub_meters[]`：一块或多块分表，各含 `meter_id`、`outlet_id`（必须是已
  登记的普通/持续供水**用水点**，且**不同分表绑定不同用水点**）、
  `initial_reading`、`initial_group_id`（必须是 `role='group'` 的种子身份
  `team-a/team-b/team-c`）。

表号 `meter_id` 全表唯一（总表与分表也不能重号）。重复启用（新请求号）返回
`409 water_scheme_exists`；起始读数与初始责任之后**不可改**。

```bash
curl -X POST http://127.0.0.1:8000/api/water/scheme \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "water-scheme-202601",
    "start_at": 1767225600,
    "unit_price_fen": 1,
    "master_meter": {"meter_id": "M-TOTAL", "initial_reading": 0},
    "sub_meters": [
      {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0, "initial_group_id": "team-a"},
      {"meter_id": "M-B", "outlet_id": "P-B", "initial_reading": 0, "initial_group_id": "team-b"},
      {"meter_id": "M-C", "outlet_id": "P-C", "initial_reading": 0, "initial_group_id": "team-c"}
    ]
  }'
```

`GET /api/water/scheme`（admin）返回方案、每块表的全部**当前有效读数槽**
（`record_id/version/at/reading/kind`）与各分表当前有效交接，是更正时引用
版本号的依据。

### 6.2 抄表读数与责任交接：版本化、整份补正

`POST /api/water/corrections`（admin）一次申报可同时携带：

- `readings[]`：`{meter_id, at, reading, expected_version?}` —— 给某表某
  时刻补录抄表；读数非负整数升，`at` 必须晚于起算时刻；
- `handovers[]`：`{meter_id, at, group_id, expected_version?}` —— 仅分表；
  表示从 `at` 起由 `group_id` 付费（初始责任取方案里的
  `initial_group_id`）。

版本规则（与备件安装的 `expected_record_id` 同一乐观并发思路）：

- 每个 `(meter_id, at)` 槽位的第一条记录是 `version=1`（补录/补登）；
- 更正**已有**记录必须引用当前版本：传 `expected_version`（或
  `expected_record_id`）；版本不符 `409 expected_version_mismatch`（响应
  给出实际版本/记录号），不引用则 `409 correction_reference_required`；
- 更正追加 `version+1` 新行并 `supersedes` 旧行，旧版本永久保留；同一时刻
  始终只有最高版本为有效读数/交接；
- 同一申报内同一 `(meter_id, at)` 重复 → `400 duplicate_*_slot_in_request`；
- 申报后完整序列必须满足：每块表累计读数沿时间**不下降**，否则
  `409 reading_cumulative_decreases`。

**整份受理或拒绝**：所有引用与形状校验通过后才开一个受理事件
（`events.seq`）并插入全部新版本行；随后按申报后的完整状态做单调性检查，
并对**每个已出账月份**重算合法性（见 6.4）。任何一步失败都随保存点回滚，
不留任何记录；失败回执本身也按请求号落库，同号同内容重放原拒绝。

```bash
# 一次补正：补录 1 月月末读数 + 在月中交接 M-A 的责任给 team-b
curl -X POST http://127.0.0.1:8000/api/water/corrections \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "water-wc-001",
    "readings": [
      {"meter_id": "M-TOTAL", "at": 1769904000, "reading": 10000},
      {"meter_id": "M-A", "at": 1768089600, "reading": 1000},
      {"meter_id": "M-A", "at": 1769904000, "reading": 4000},
      {"meter_id": "M-B", "at": 1769904000, "reading": 3000},
      {"meter_id": "M-C", "at": 1769904000, "reading": 2000}
    ],
    "handovers": [
      {"meter_id": "M-A", "at": 1768089600, "group_id": "team-b"}
    ]
  }'

# 月底后更正 M-A 的月末读数：必须带上当前版本 expected_version=1
curl -X POST http://127.0.0.1:8000/api/water/corrections \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "water-wc-correct-a",
    "readings": [
      {"meter_id": "M-A", "at": 1769904000, "reading": 3000, "expected_version": 1}
    ]
  }'
```

### 6.3 月度核算规则（精确、可核对）

`POST /api/water/bills`（admin）body 为 `{"request_no":..., "month":"YYYY-MM"}`。

出账闸门：

1. 月份不得早于起算月；
2. **按 UTC 自然月顺序**：起算月之后的月份要求上一个月已有账单，否则
   `409 bill_order_gap`（响应给出 `required_previous_month`）；
3. 同一月重复出账 `409 bill_already_issued`（账单不可变，更正走调整单）；
4. 月份必须是**已过去的完整 UTC 自然月**（月末边界 `period_end <= 当前
   UTC 秒`），当月 `409 month_not_elapsed`；
5. **每块表都要有读数覆盖整月**：有效读数序列最早时刻 `<= period_start`
   且最晚时刻 `>= period_end`，否则 `409 month_reading_coverage_incomplete`
   并列出该表当前最早/最晚读数时刻；不作读数范围外推算。

核算：

- 相邻读数间按**经过时长等比插值**累计升数：`R(t)=R_i+(R_{i+1}-R_i)·
  (t-t_i)/(t_{i+1}-t_i)`，全部用 `Fraction`；
- 月用量 = `R(period_end) − R(period_start)`；
- 分表用量按交接时刻切成区间：区间 `[a,b)` 的责任小组取 `at <= a` 的最新
  有效交接（无则初始小组）；交接时刻恰在月初时新组从月初承担，恰在月末
  时只影响下月；
- **余量归园方**：`U_garden = U_master − Σ 各分表全部归属用量`；
- **任一时段 dominance 检查**：把总表与所有分表的读数时刻（月内部分）取
  并集切出最细单元格；每个单元格内所有累计曲线都是线性的，因此逐格检查
  `Σ 分表用量 <= 总表用量` 就等价于检查"任一时段"。任一单元格违反即
  `409 sub_meter_exceeds_master_in_period`，`details` 给出时段、双方精确
  用量与超出量——**即使全月相抵后还有余量也拒绝出账**。

费用取整与分配（题目规定的最大余数法）：

1. 各方（每个在该月承担用量的小组 + 园方）精确应计费用
   `F_i = U_i × unit_price_fen`（有理数分）；
2. 因为用量恰好 Partition 总表，`Σ F_i = 总表精确费用`；**总表费用向下
   取整到分** `P = floor(Σ F_i)`，即分配的整数分总额；
3. 各方先取 `base_i = floor(F_i)`；差额 `K = P − Σ base_i`（=
   `floor(Σ 小数部分)`，`0 <= K < 方数`）按剩余小数部分（精确 `Fraction`）
   **从大到小**每方最多补 1 分；
4. 同余数按**小组编号字典序**优先，**园方排最后**（排序键
   `(-remainder, (0, group_id) | (1, ""))`）；
5. 最终 `amount_fen = base_i + bonus_i`，且 `Σ amount_fen == P`。

账单 `GET /api/water/bills/WB-YYYY-MM`（admin 全量；相关小组返回只含
`my_line` 与 `my_segments` 的受限视图）持久化：总表/各方精确用量与费用
（`numerator/denominator`）、基础分、余数、补分标记、最终金额，以及
`snapshot`——出账时**每块表采用的当前读数记录 `record_id/version`、每条
交接的 `record_id/version`、每个归属分段与每个 dominance 单元格**。日后
更正追加新版本不会改动原账单快照，因此账单可随时核对"当时用的是哪一版
读数与交接"。

### 6.4 出账后的补正与调整单（差额签出）

补正批次成功写入新状态后，服务对**每个已出账月份**（保守起见重算全部
账单月）按申报后完整状态重新执行 6.3 的合法性与分配：

- 若任一月不能合法结算（覆盖缺失或时段超限），整份补正以
  `409 correction_breaks_billed_month` 拒绝，`details` 带 `month` 与
  底层 `reason_code`，本批所有写入回滚；
- 对每个仍合法的月份，取各方重算整数金额与"原账单金额 + 该月历次调整
  差额净额"比较；**差额非零的方**生成一条调整行，某月全部方都无变化则
  不生成调整单（"无变化的金额无需记一笔"）；
- 一张补正申报可对多个月份各生成一张调整单
  `WA-YYYY-MM-<accept_seq>`（`water_adjustments` + `water_adjustment_lines`，
  只记非零差额行：`previous_net_fen / recomputed_amount_fen / delta_fen`），
  并保存重算后的完整快照（含新版本读数/交接引用）。

调整单可分别查询：`GET /api/water/adjustments`（admin 全量；小组只返回
含本组差额的行）与 `GET /api/water/adjustments/{adjustment_no}`（admin
含完整 `recomputed` 快照；小组得到 `my_line` 受限视图）。原账单
`WB-*`、历次调整 `WA-*`、收款回执 `PAY-*` 三类记录各自独立可查。

### 6.5 小组缴款、欠费与预存余额

`POST /api/water/payments`（admin）登记小组缴款：`{request_no,
group_id, amount_fen}`，`amount_fen` 必须是正整数分且
**不超过办理时该组欠费**，否则 `409 payment_exceeds_arrears`（响应带
`balance_fen/arrears_fen/credit_fen/requested_fen`）。缴款回执
`PAY-<accept_seq>` 记录办理前余额。

每组余额（实时由不可变账单行 + 调整差额行 + 缴款行计算）：

```
balance_fen = Σ 账单 amount_fen（本组）
            + Σ 调整 delta_fen（本组，可为负）
            − Σ 缴款 amount_fen
arrears_fen = max(balance, 0)   # 欠费
credit_fen  = max(-balance, 0)  # 补正多收形成的预存
```

补正导致费用下调而此前已缴款时，`balance` 变负即**预存余额**，留在本组
自动冲抵以后账单：下月账单计入 `charged` 后余额自然回升，只有仍为正的
欠费部分才可登记新缴款（`tests/test_water.py` 的生命周期用例完整验证了
"缴清 → 更正 −1000 → 预存 1000 → 次月账单 1600 → 自动冲抵后欠 600 →
补缴 600 归零"）。

查询：

- `GET /api/water/balances`（admin）：全部种子小组的
  `charged/adjustment_net/paid/balance/arrears/credit` 与园方余量累计；
- `GET /api/water/payments[?group_id=]`、
  `GET /api/water/payments/{payment_no}`（admin 可按组过滤；小组令牌强制
  只返回本组，查他组回执 `403`）；
- `GET /api/water/my/settlement`（group 令牌）：本组余额 + 本组全部账单
  （含 `my_amount_fen`）、调整（含 `delta_fen`）、缴款回执的聚合视图。

权限矩阵（用水部分）：

| 操作 | admin 园方 | group 小组（本组） | applicant | 匿名 |
|---|---:|---:|---:|---:|
| 启用方案 / 补正申报 / 出账 / 登记缴款 `POST /api/water/*` | ✅ | 403 | 403 | 401 |
| `GET /api/water/scheme`、`/balances` | ✅ | 403 | 403 | 401 |
| `GET /api/water/bills`、`/bills/{no}` | 全量 | 仅含本组的账单/`my_line` | 403 | 401 |
| `GET /api/water/adjustments`、`/adjustments/{no}` | 全量+快照 | 仅本组差额行 | 403 | 401 |
| `GET /api/water/payments`、`/payments/{no}` | 全部 | 仅本组回执 | 403 | 401 |
| `GET /api/water/my/settlement` | 403 | ✅ 本组聚合 | 403 | 401 |

### 6.6 并发、幂等与重启

出账、补正、缴款与地图/管网/备件共用同一套串行机制：进程内可重入写锁 +
每个写请求一个 `BEGIN IMMEDIATE` 事务，"校验→写入→回执"完整串行，因此
并发的出账/补正/缴款对应某个完整受理顺序（`events.seq`，事件类型
`water.scheme_enable / water.correction_batch / water.bill_issue /
water.payment`）。测试覆盖：8 笔 150 分并发缴款对 1000 分欠费恰好 6 笔
成功、2 笔 `payment_exceeds_arrears`，最终已缴 900、欠 100；同一月 3 个
并发出账只有 1 张 `201`、其余 `bill_already_issued`；两个并发补正批次
都生效。

请求号规则与既有功能完全一致（同号同身份同内容重放原回执，响应头
`X-Idempotent-Replay: true`，**被拒绝的业务回执也会重放**；同号不同
内容 `409 request_no_payload_mismatch`；同号另一身份 `403`）。所有用水
表都在同一个 SQLite 文件中，重启进程指向同一 `GARDEN_DB` 后方案、版本
记录、账单、调整、缴款与回执全部恢复并可继续办理
（`WaterRestartTestCase` 与 `demo_water.py --base-url` 均可验证）。

### 6.7 端到端演示与测试

- `python3 demo_water.py`：内嵌临时真实 HTTP 服务，打印 10 步剧情并做
  断言（启用→1 月出账与取整→缴款→超额拦截→版本化更正→调整单→预存
  冲抵 2 月→非法更正整份拒绝+拒绝回执重放→小组隔离→余数内核），退出码
  非 0 即不变量被破坏；也可 `--base-url http://127.0.0.1:8000` 指向
  `./run.sh` 启动的服务。
- `python3 -m unittest tests.test_water -v`：14 个真实 HTTP 端到端用例，
  含方案校验、覆盖/顺序/已过月闸门、交接分摊、最大余数与同余排序
  （四方案同余 1/2 分、K=2 时恰好甲/乙补分、园方最后）、月度有余量但
  时段超限拒绝、版本引用/整批原子性/重放、更正调整与信用冲抵全链路、
  破坏已出账月份的整批拒绝、交接更正转移责任、小组权限、三类并发竞赛
  与跨重启续办。

## 7. HTTP API 一览

所有响应为 JSON；错误体形如
`{"error":{"code":"...","message":"...","details":{...}}}`。

| 方法与路径 | 身份 | 说明 |
|---|---|---|
| `GET /api/health` | 公开 | 健康、SQLite 版本、计数 |
| `GET /api/actors` | 公开 | 模拟身份与令牌（本地演示用） |
| `GET /api/me` | 任意身份 | 当前身份 |
| `GET /api/garden` | 登录 | 固定园地矩形与面积 |
| `GET /api/map` | 登录 | 当前地图版本、分区、相对上一版的换手片段 |
| `GET /api/map/versions` | 登录 | 版本列表（矩形数/换手片段数） |
| `GET /api/map/versions/{seq}` | 登录 | 指定版本详情 |
| `POST /api/map/updates` | admin | 整份更新分区（见下） |
| `GET /api/orders?status=&applicant_id=` | 登录 | 工单列表（含完整覆盖分析） |
| `POST /api/orders` | applicant | 提交工单 |
| `GET /api/orders/{code}` | 登录 | 工单完整详情（范围/覆盖/签字/审计/时间线/快照） |
| `POST /api/orders/{code}/consents` | group | 本小组签字（body 可带 `note`） |
| `POST /api/orders/{code}/start` | 工单申请人本人 | 确认开工（停水工单须已挂牌） |
| `POST /api/orders/{code}/complete` | 工单申请人本人 | 完工（解除本工单挂牌） |
| `POST /api/network` | admin | 登记固定管网（仅一次） |
| `GET /api/network` | 登录 | 管网、确认阀位、未决指令、当前湿节点 |
| `GET /api/network/commands` / `GET /api/network/commands/{id}` | 登录 | 指令台账/单条指令 |
| `POST /api/network/valves/close-batch` | admin | 一次签发多条关阀指令 |
| `POST /api/network/commands/{id}/report` | admin | 现场回报 `done` / `no_action` |
| `POST /api/network/lockouts` | admin | 工单停水挂牌（全部可能阀位下断水） |
| `POST /api/network/valves/reopen-batch` | admin | 服务择优办理一批开阀复水（允许空批） |
| `POST /api/parts/categories` | admin | 登记备件品类 |
| `GET /api/parts/categories` | 登录 | 备件品类列表 |
| `POST /api/parts/batches/arrivals` | admin | 按批号登记到货（同批可分次到货，品类固定） |
| `GET /api/parts/batches` | 登录 | 批号列表（可按 `category_id` / `recalled` 过滤） |
| `GET /api/parts/batches/{batch_no}` | 登录 | 批号全景：可用/隔离在库、各工单手持、当前在装、待换清单、拆换记录 |
| `POST /api/parts/issue` | admin | 向未完工工单发料（多批次，整批成败） |
| `POST /api/parts/return` | admin | 确认工单退回未安装余料（整批成败） |
| `POST /api/parts/recall` | admin | 按批号发布召回 |
| `POST /api/orders/{code}/parts/install` | 工单申请人本人 | 登记一批安装/换件（含预期记录号，空位写 null） |
| `POST /api/water/scheme` | admin | 一次启用一套计费表（总表+绑定既有用水点的分表、起算月初时刻、起始读数、初始小组、单价） |
| `GET /api/water/scheme` | admin | 方案、各表当前读数/交接版本记录 |
| `POST /api/water/corrections` | admin | 一次整份补正多表读数与分表交接（版本引用，整份受理/拒绝，已出账月重算签调整） |
| `POST /api/water/bills` | admin | 按 `month=YYYY-MM` 顺序为已过去月份出账 |
| `GET /api/water/bills` | admin/小组 | 账单列表（小组仅本组） |
| `GET /api/water/bills/{bill_no}` | admin/小组 | 账单详情与读数/交接版本快照（小组为 `my_line` 受限视图） |
| `GET /api/water/adjustments` / `/{adjustment_no}` | admin/小组 | 历次调整单与重算快照（小组仅本组差额） |
| `POST /api/water/payments` | admin | 登记小组缴款（正整数分且不超过办理时欠费） |
| `GET /api/water/payments` / `/{payment_no}` | admin/小组 | 收款回执（小组仅本组，可 `?group_id=` 供 admin 过滤） |
| `GET /api/water/balances` | admin | 各组欠费/预存与园方余量累计 |
| `GET /api/water/my/settlement` | group | 本组账单+调整+缴款+余额聚合视图 |
| `GET /api/events?limit=N` | 登录 | 全局受理台账（`seq` 倒序） |

写请求体均需含 `request_no`。示例：

```bash
# 园方整份更新分区（必须恰好覆盖全园）
curl -X POST http://127.0.0.1:8000/api/map/updates \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "map-20261205-001",
    "partitions": [
      {"group_id": "team-a", "rect": {"x1": 0, "y1": 0, "x2": 50000, "y2": 80000}},
      {"group_id": "team-b", "rect": {"x1": 50000, "y1": 0, "x2": 120000, "y2": 80000}}
    ]
  }'

# 申请人提交跨界线工单
curl -X POST http://127.0.0.1:8000/api/orders \
  -H "Authorization: Bearer tok-wang-0005" -H "Content-Type: application/json" -d '{
    "request_no": "order-0001",
    "code": "WO-IRR-001",
    "rects": [{"x1": 20000, "y1": 20000, "x2": 80000, "y2": 80000}]
  }'

# 小组签字 / 开工 / 完工
curl -X POST http://127.0.0.1:8000/api/orders/WO-IRR-001/consents \
  -H "Authorization: Bearer tok-team-a-0002" -H "Content-Type: application/json" \
  -d '{"request_no": "sign-a-0001"}'
curl -X POST http://127.0.0.1:8000/api/orders/WO-IRR-001/start \
  -H "Authorization: Bearer tok-wang-0005" -H "Content-Type: application/json" \
  -d '{"request_no": "start-0001"}'

# 园方登记固定管网（一次）：水源、持续供水点、普通用水点与阀位
curl -X POST http://127.0.0.1:8000/api/network \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "net-0001",
    "nodes": [
      {"node_id": "S",  "kind": "source"},
      {"node_id": "C1", "kind": "outlet", "critical": true},
      {"node_id": "P1", "kind": "outlet", "weight": 10}
    ],
    "pipes": [
      {"a": "S", "b": "C1"},
      {"a": "S", "b": "P1", "valve_id": "V1", "state": "open"}
    ]
  }'

# 一次签发多条关阀指令；按指令号回报；挂牌；服务择优复水
curl -X POST http://127.0.0.1:8000/api/network/valves/close-batch \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" \
  -d '{"request_no": "close-0001", "valve_ids": ["V1"]}'
curl -X POST http://127.0.0.1:8000/api/network/commands/1/report \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" \
  -d '{"request_no": "report-0001", "result": "done"}'
curl -X POST http://127.0.0.1:8000/api/network/lockouts \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" \
  -d '{"request_no": "tag-0001", "order_code": "WO-IRR-001"}'
curl -X POST http://127.0.0.1:8000/api/network/valves/reopen-batch \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" \
  -d '{"request_no": "reopen-0001"}'

# 备件品类与批号到货（同一批号可分次到货，品类固定）
curl -X POST http://127.0.0.1:8000/api/parts/categories \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "cat-0001", "category_id": "VALVE-100", "name": "100mm 灌溉截止阀"
  }'
curl -X POST http://127.0.0.1:8000/api/parts/batches/arrivals \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "arr-0001", "batch_no": "LOT-2026-A",
    "category_id": "VALVE-100", "quantity": 10
  }'

# 多批次发料 / 余料退料（任一项不成立整次拒绝）
curl -X POST http://127.0.0.1:8000/api/parts/issue \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "issue-0001", "order_code": "WO-IRR-001",
    "items": [{"batch_no": "LOT-2026-A", "quantity": 4}]
  }'
curl -X POST http://127.0.0.1:8000/api/parts/return \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "return-0001", "order_code": "WO-IRR-001",
    "items": [{"batch_no": "LOT-2026-A", "quantity": 1}]
  }'

# 申请人本人登记安装/换件：空位写 null；换件给当前在装记录号
curl -X POST http://127.0.0.1:8000/api/orders/WO-IRR-001/parts/install \
  -H "Authorization: Bearer tok-wang-0005" -H "Content-Type: application/json" -d '{
    "request_no": "inst-0001",
    "entries": [
      {"pipe_id": 5, "position_no": "P-01", "batch_no": "LOT-2026-A",
       "expected_record_id": null}
    ]
  }'

# 园方按批号召回；查询批号全景（可用/隔离、手持、在装、待换清单）
curl -X POST http://127.0.0.1:8000/api/parts/recall \
  -H "Authorization: Bearer tok-admin-0001" -H "Content-Type: application/json" -d '{
    "request_no": "recall-0001", "batch_no": "LOT-2026-A",
    "reason": "供货商铸造裂纹通知"
  }'
curl -s http://127.0.0.1:8000/api/parts/batches/LOT-2026-A \
  -H "Authorization: Bearer tok-admin-0001"
```

## 8. 必展场景在哪里被验证

- **同意跨越换界后仍部分有效（且转回不复活、重新签字补齐）**：
  `tests/test_api.py::ApiTestCase.test_partial_consent_survives_boundary_change_and_return`
  与 `demo.py` 场景一。数字断言（mm²）：
  - 工单 W = `[20000,80000)²`，面积 3.6×10⁹；v2 界线 x=60000，甲签 2.4×10⁹、
    乙签 1.2×10⁹；
  - v3 界线移到 50000：条带 `[50000,60000)×[20000,80000)`（6×10⁸）由甲失效，
    甲旧同意仅剩 1.8×10⁹（西部 `[20000,50000)`）；缺同意归乙；
  - 乙补签后 v4 界线转回 60000：甲旧同意在回转条带上**仍失效**（失效记录仍 1
    条），乙第二次签字在该条带首次失效 6×10⁸；缺同意归甲；
  - 甲再次签字后齐备 → 开工；穿界更新被 409 拒绝；范围外调整放行；完工后
    穿界更新放行，工单冻结在开工时的 v4 与 4 份签字。
- **开工与换界相遇的结果**：
  - 确定顺序两种：`test_boundary_change_then_start_is_refused_and_resign_fixes`
    （换界先 → 开工 409 `consent_incomplete`，同请求号重放原拒绝，补签后
    开工成功）与 `test_start_then_boundary_change_is_blocked`（开工先 → 换界
    409 `map_update_blocked_by_active_orders`，版本不前进）；`demo.py` 场景二
    同样依次演示两者。
  - 真实并发：`test_concurrent_start_and_map_update_obey_one_acceptance_order`
    每轮用屏障同时发出开工与换界，连跑 4 轮，断言只可能出现两种线性化结局
    之一且与工单状态、地图版本一致；`demo.py` 场景三现场并发并打印实际受理
    顺序（多次运行可观察到两种分支）。
- 其余覆盖：几何内核 8 例（含边缘接触、并集、集合差、分区校验、尺度无关）、
  幂等/冒用/换内容、编号冲突、角色与本人权限、分区非法输入、重启持久化。
- **共享隔离下的部分复水与现场回报延迟**：
  `tests/test_network.py::test_shared_isolation_partial_reopen_and_delayed_reports`
  与 `demo_network.py`。两张工单共用同一处水源隔离、各自挂牌；复水批次只选
  上游阀恢复普通用水点（保证权重 30），下游隔离阀在挂牌期间绝不被选；开阀
  指令未决时再办复水只得空批，迟到的 `no_action/done` 独立结算，湿节点按实际
  阀位变化，完工只解除本工单挂牌。另有 12 个管网用例覆盖登记校验、持续供水
  拦截、未决不确定性拒挂牌、回报冲突/重复、择优规则、并发回报与重启持久化。
- **备件批号领用、装换与召回闭环**：`tests/test_parts.py`（14 例）与
  `demo_parts.py`。覆盖：分次到货与品类固定、多批次发/退料的整批原子性与库存
  守恒、安装/换件的记录号身份（预期不符、同批每位一次、同品类换件、废件登记）、
  召回后停发停装与在库隔离、待换清单随当前在装列报、完工守卫（手持件/在位召回件）、
  **已完工工单召回件由覆盖同管段的另一张工单换件**、召回对安装的真实并发竞赛
  （4 轮屏障，只有两种线性化结局）、发料对完工的并发竞赛，以及跨重启的台账、
  待换清单与请求号幂等。
- **用水结算全闭环**：`tests/test_water.py`（14 例）与 `demo_water.py`。覆盖：
  方案启用校验（先管网、UTC 月初时刻、单价正整数、用水点存在且不重复绑定、
  小组身份、表号唯一、每库一套）；覆盖/顺序/重复/已过月闸门；相邻读数等比插值与
  交接分段归属（含交接时刻恰在分段点的整数断言）；最大余数分配与同余字典序、
  园方最后（四方案同余 1/2 分的精确断言）；**全月有余量但某时段分表超总表仍拒
  出账**；读数/交接版本引用、错版本/无引用/申报内重复/累计下降与整批原子回滚、
  同号重放；出账后更正生成带符号调整单且原账单冻结在旧版本快照；更正使已出账月
  不可结算时整份拒绝且拒绝回执可重放；交接更正转移责任并签调整；缴款上限守卫与
  更正多收→预存→次月账单自动冲抵→补缴净额；小组令牌只查本组、写操作 admin-only、
  applicant/匿名 403/401；8 笔并发缴款对欠费的线性化（恰 6 笔成功）、同月并发
  出账唯一赢家、并发补正双生效；以及跨重启的方案/账单/余额/版本引用/回执续办。

## 9. 目录结构

```
garden_irrigation/
├── run.sh                  # 本地启动脚本
├── demo.py                 # 分区同意/开工换界端到端演示
├── demo_network.py        # 停水挂牌/分批复水/延迟回报端到端演示
├── demo_parts.py           # 备件批号领用/装换/召回/完工守卫端到端演示
├── demo_water.py           # 用水结算：出账/缴款/补正调整/预存冲抵端到端演示
├── README.md
├── data/                   # 默认 SQLite 数据目录（运行后生成 garden.db）
├── garden/
│   ├── geom.py             # 整数半开矩形 + 坐标压缩网格/集合运算/分区校验/换界差异
│   ├── network.py          # 管网图引擎：有水 BFS、可能阀位世界枚举、挂牌断水判定
│   ├── water_settle.py     # 用水核算内核：UTC 月界、Fraction 等比插值、最大余数分配
│   ├── db.py               # SQLite schema（含管网/备件/用水方案/版本记录/账单/调整/缴款表）
│   ├── coverage.py         # 同意有效性与缺面积/负责小组分析
│   ├── service_core.py     # ApiError、规范化哈希、串行事务、请求回执幂等、健康计数
│   ├── service_map.py      # 地图读取、整份更新、阻断检查、失效记账
│   ├── service_network.py  # 管网登记、关阀批次、回报、挂牌、复水择优
│   ├── service_orders.py   # 工单提交/签字/开工（验牌）/完工（备件守卫+解牌）、详情
│   ├── service_parts.py   # 品类/批号到货、发退料、安装换件、召回、批号全景查询
│   ├── service_water.py   # 计费方案、版本化读数/交接、月度核算出账、补正调整、缴款与小组视图
│   ├── service.py           # GardenService 组合门面
│   ├── httpapi.py          # stdlib HTTP 路由、鉴权、create_server/main
│   └── __main__.py         # python -m garden
└── tests/
    ├── test_geom.py        # 几何内核单测（8 例）
    ├── test_api.py         # 地图/工单 HTTP 端到端 + 并发 + 重启（8 个用例，含多轮场景）
    ├── test_network.py     # 管网挂牌/复水/回报/并发/重启（13 例）
    ├── test_parts.py       # 备件批号领用/装换/召回/并发/重启（14 例）
    └── test_water.py       # 用水结算核算/补正调整/缴款冲抵/权限/并发/重启（14 例）
```

## 10. 运行配置与说明

- 环境变量：`GARDEN_HOST`（默认 `127.0.0.1`，仅本机；如需局域网访问可设
  `0.0.0.0`，但本项目的令牌是模拟身份，请勿暴露到公网）、`GARDEN_PORT`
  （默认 `8000`）、`GARDEN_DB`（默认项目内 `data/garden.db`）。
- 删除 `data/garden.db*` 即可重置到种子状态。
- 设计上为单进程本地后端：写操作由进程内锁 + SQLite 写事务双重串行化；
  几何算法全部基于边坐标压缩，处理量随矩形/版本数量增长，与毫米坐标跨度或
  园区面积无关。
