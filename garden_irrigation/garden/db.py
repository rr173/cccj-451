"""SQLite persistence: schema, connections and deterministic simulated actors.

The database file is the durable state of the backend.  Restarting the HTTP
process and pointing it at the same file continues all orders, consents,
map versions and the acceptance ledger.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS actors (
    actor_id   TEXT PRIMARY KEY,
    role       TEXT NOT NULL CHECK (role IN ('admin','group','applicant')),
    name       TEXT NOT NULL,
    token      TEXT NOT NULL UNIQUE,
    group_id   TEXT
);

CREATE TABLE IF NOT EXISTS garden (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- Global monotonic acceptance sequence.  Every accepted mutating request gets
-- one row here inside its write transaction, giving the total受理顺序.
CREATE TABLE IF NOT EXISTS events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    actor_id   TEXT,
    request_no TEXT,
    target     TEXT,
    detail     TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS map_versions (
    seq         INTEGER PRIMARY KEY,
    accept_seq  INTEGER NOT NULL,
    request_no  TEXT NOT NULL,
    actor_id    TEXT NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS partition_rects (
    version_seq INTEGER NOT NULL REFERENCES map_versions(seq),
    idx         INTEGER NOT NULL,
    group_id    TEXT NOT NULL,
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    PRIMARY KEY (version_seq, idx)
);
CREATE INDEX IF NOT EXISTS idx_partition_version ON partition_rects(version_seq);

CREATE TABLE IF NOT EXISTS map_changes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    from_version    INTEGER NOT NULL,
    to_version      INTEGER NOT NULL,
    request_no      TEXT NOT NULL,
    accept_seq      INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_fragments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id   INTEGER NOT NULL REFERENCES map_changes(id),
    idx         INTEGER NOT NULL,
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    old_group_id TEXT,
    new_group_id TEXT,
    area_mm2     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_change_fragments_change ON change_fragments(change_id);

CREATE TABLE IF NOT EXISTS orders (
    code                 TEXT PRIMARY KEY,
    applicant_id         TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('open','in_progress','completed')),
    request_no           TEXT NOT NULL,
    accept_seq           INTEGER NOT NULL,
    created_at           TEXT NOT NULL,
    started_at           TEXT,
    started_accept_seq   INTEGER,
    started_map_version  INTEGER,
    start_snapshot       TEXT,
    completed_at         TEXT,
    completed_accept_seq INTEGER
);

CREATE TABLE IF NOT EXISTS order_rects (
    order_code TEXT NOT NULL REFERENCES orders(code),
    idx        INTEGER NOT NULL,
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    PRIMARY KEY (order_code, idx)
);

CREATE TABLE IF NOT EXISTS consents (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code         TEXT NOT NULL REFERENCES orders(code),
    group_id           TEXT NOT NULL,
    sign_map_version   INTEGER NOT NULL,
    request_no         TEXT NOT NULL,
    accept_seq         INTEGER NOT NULL,
    created_at         TEXT NOT NULL,
    area_mm2           INTEGER NOT NULL,
    note               TEXT
);
CREATE INDEX IF NOT EXISTS idx_consents_order ON consents(order_code);

CREATE TABLE IF NOT EXISTS consent_fragments (
    consent_id INTEGER NOT NULL REFERENCES consents(id),
    idx        INTEGER NOT NULL,
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    area_mm2   INTEGER NOT NULL,
    PRIMARY KEY (consent_id, idx)
);

CREATE TABLE IF NOT EXISTS consent_invalidations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    consent_id         INTEGER NOT NULL REFERENCES consents(id),
    change_fragment_id INTEGER NOT NULL REFERENCES change_fragments(id),
    map_change_id      INTEGER NOT NULL REFERENCES map_changes(id),
    idx                INTEGER NOT NULL,
    x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    x2 INTEGER NOT NULL, y2 INTEGER NOT NULL,
    area_mm2           INTEGER NOT NULL,
    lost_to_group      TEXT NOT NULL,
    accept_seq         INTEGER NOT NULL,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invalidations_consent ON consent_invalidations(consent_id);

-- Idempotency ledger for client-supplied request numbers (请求号).
CREATE TABLE IF NOT EXISTS request_receipts (
    request_no    TEXT PRIMARY KEY,
    actor_id     TEXT NOT NULL,
    op           TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    http_status  INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    accept_seq   INTEGER,
    created_at   TEXT NOT NULL
);

-- --------------------------------------------------------------- pipe network
-- One fixed network per database; row 1 exists only after admin registration.
CREATE TABLE IF NOT EXISTS network_meta (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    request_no  TEXT NOT NULL,
    accept_seq  INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS network_nodes (
    node_id     TEXT PRIMARY KEY,
    idx         INTEGER NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('source','outlet','junction')),
    critical    INTEGER NOT NULL DEFAULT 0,   -- 1 for must-keep-wet outlets
    weight      INTEGER                      -- positive weight for normal outlets
);

CREATE TABLE IF NOT EXISTS network_pipes (
    pipe_id     INTEGER PRIMARY KEY,
    idx         INTEGER NOT NULL,
    node_a      TEXT NOT NULL,
    node_b      TEXT NOT NULL,
    valve_id    TEXT UNIQUE                   -- NULL: valveless, always connected
);
CREATE INDEX IF NOT EXISTS idx_pipes_node_a ON network_pipes(node_a);
CREATE INDEX IF NOT EXISTS idx_pipes_node_b ON network_pipes(node_b);

CREATE TABLE IF NOT EXISTS network_valves (
    valve_id        TEXT PRIMARY KEY,
    idx             INTEGER NOT NULL,
    pipe_id         INTEGER NOT NULL REFERENCES network_pipes(pipe_id),
    confirmed_state TEXT NOT NULL CHECK (confirmed_state IN ('open','closed'))
);

-- Pending/settled field commands.  One row per 指令号; the valve may change
-- position only via a settled command reporting the target position.
CREATE TABLE IF NOT EXISTS valve_commands (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    valve_id        TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('close','open')),
    status          TEXT NOT NULL CHECK (status IN ('pending','done','no_action')),
    request_no      TEXT NOT NULL,
    accept_seq      INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    settled_at      TEXT,
    settled_accept_seq INTEGER
);
CREATE INDEX IF NOT EXISTS idx_commands_valve ON valve_commands(valve_id);
CREATE INDEX IF NOT EXISTS idx_commands_status ON valve_commands(status);

-- Valveless pipes a work order needs taken out of service for repair.
CREATE TABLE IF NOT EXISTS order_pipes (
    order_code TEXT NOT NULL REFERENCES orders(code),
    pipe_id    INTEGER NOT NULL REFERENCES network_pipes(pipe_id),
    PRIMARY KEY (order_code, pipe_id)
);

-- 停水挂牌.  Released (released_at IS NOT NULL) only by the order's completion.
-- Two orders repairing the same pipe each hold their own lockout row.
CREATE TABLE IF NOT EXISTS lockouts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code           TEXT NOT NULL REFERENCES orders(code),
    pipe_id              INTEGER NOT NULL REFERENCES network_pipes(pipe_id),
    request_no           TEXT NOT NULL,
    accept_seq           INTEGER NOT NULL,
    created_at           TEXT NOT NULL,
    released_at          TEXT,
    released_accept_seq  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_lockouts_order ON lockouts(order_code);
-- At most one ACTIVE lockout per order/pipe; re-tagging replays the original.
CREATE UNIQUE INDEX IF NOT EXISTS idx_lockout_active_pair
    ON lockouts(order_code, pipe_id) WHERE released_at IS NULL;

-- ----------------------------------------------------- spare parts / recall
-- 备件品类（category）。批号在首次到货时登记，一个批号固定一个品类。
CREATE TABLE IF NOT EXISTS part_categories (
    category_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    request_no  TEXT NOT NULL,
    accept_seq  INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

-- 备件批号。recalled=1 即召回生效：该批不能再发料或安装；此后到货/退料
-- 一律计入隔离在库。
CREATE TABLE IF NOT EXISTS part_batches (
    batch_no           TEXT PRIMARY KEY,
    category_id        TEXT NOT NULL REFERENCES part_categories(category_id),
    request_no         TEXT NOT NULL,
    accept_seq         INTEGER NOT NULL,
    created_at         TEXT NOT NULL,
    recalled           INTEGER NOT NULL DEFAULT 0,
    recall_request_no  TEXT,
    recall_accept_seq  INTEGER,
    recall_created_at  TEXT,
    recall_reason      TEXT
);

-- 数量台账（只追加）。每个批号的守恒不变量：
--   累计到货 = 在库总量 + 各工单手持总量 + 当前在装总量 + 累计废件总量
-- 在库可用/隔离的区分由 part_batches.recalled 实时决定，台账不重复记账。
CREATE TABLE IF NOT EXISTS part_stock_ledger (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no         TEXT NOT NULL REFERENCES part_batches(batch_no),
    movement_type    TEXT NOT NULL CHECK (movement_type IN
                         ('arrival','issue','return','install','scrap')),
    warehouse_change INTEGER NOT NULL,   -- 在库桶有符号变化（可用+隔离合计）
    held_change      INTEGER NOT NULL,   -- 工单手持桶有符号变化
    installed_change INTEGER NOT NULL,   -- 当前在装桶有符号变化
    scrapped_change  INTEGER NOT NULL,   -- 累计废件桶有符号变化（只增不减）
    order_code       TEXT REFERENCES orders(code),
    request_no       TEXT NOT NULL,
    accept_seq       INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    note             TEXT
);
CREATE INDEX IF NOT EXISTS idx_stock_batch ON part_stock_ledger(batch_no);
CREATE INDEX IF NOT EXISTS idx_stock_order ON part_stock_ledger(order_code);

-- 安装记录：每个位置（管段+安装位编号）至多一条 status='installed' 的记录；
-- 换件把旧记录置为 removed 并登记废件，新记录拿到自己的 record_id。
CREATE TABLE IF NOT EXISTS installed_parts (
    record_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no              TEXT NOT NULL REFERENCES part_batches(batch_no),
    category_id           TEXT NOT NULL REFERENCES part_categories(category_id),
    pipe_id               INTEGER NOT NULL REFERENCES network_pipes(pipe_id),
    position_no           TEXT NOT NULL,
    order_code            TEXT NOT NULL REFERENCES orders(code),
    status                TEXT NOT NULL CHECK (status IN ('installed','removed')),
    expected_record_id    INTEGER,   -- 提交时预期的当前记录；NULL 表示空位新装
    replaced_record_id    INTEGER REFERENCES installed_parts(record_id),
    request_no            TEXT NOT NULL,
    accept_seq            INTEGER NOT NULL,
    installed_at          TEXT NOT NULL,
    removed_at            TEXT,
    removed_accept_seq    INTEGER,
    removed_by_order_code TEXT REFERENCES orders(code)
);
-- 同一处安装位同时至多一条在装记录。
CREATE UNIQUE INDEX IF NOT EXISTS idx_installed_active_position
    ON installed_parts(pipe_id, position_no) WHERE status = 'installed';
-- 每批每个位置（全历史）至多操作一次。
CREATE UNIQUE INDEX IF NOT EXISTS idx_installed_batch_position
    ON installed_parts(batch_no, pipe_id, position_no);
CREATE INDEX IF NOT EXISTS idx_installed_order ON installed_parts(order_code);
CREATE INDEX IF NOT EXISTS idx_installed_batch ON installed_parts(batch_no);
"""

# Fixed garden: 120000 mm x 80000 mm = 120 m x 80 m.  Coordinates are large
# enough to demonstrate that nothing scales with millimeter area.
SEED_GARDEN = (0, 0, 120_000, 80_000)

# Initial exact partition.  team-a holds TWO non-adjacent rectangles (same
# group manages multiple rectangles); team-b and team-c split the middle band.
SEED_PARTITION: list[tuple[str, tuple[int, int, int, int]]] = [
    ("team-a", (0, 0, 50_000, 80_000)),
    ("team-a", (100_000, 0, 120_000, 80_000)),
    ("team-c", (50_000, 0, 100_000, 40_000)),
    ("team-b", (50_000, 40_000, 100_000, 80_000)),
]

SEED_ACTORS: list[dict[str, str]] = [
    {
        "actor_id": "admin",
        "role": "admin",
        "name": "共耕园管理处（园方）",
        "token": "tok-admin-0001",
        "group_id": None,
    },
    {
        "actor_id": "team-a",
        "role": "group",
        "name": "第一管理小组·甲",
        "token": "tok-team-a-0002",
        "group_id": "team-a",
    },
    {
        "actor_id": "team-b",
        "role": "group",
        "name": "第二管理小组·乙",
        "token": "tok-team-b-0003",
        "group_id": "team-b",
    },
    {
        "actor_id": "team-c",
        "role": "group",
        "name": "第三管理小组·丙",
        "token": "tok-team-c-0004",
        "group_id": "team-c",
    },
    {
        "actor_id": "applicant-wang",
        "role": "applicant",
        "name": "王师傅（工单申请人）",
        "token": "tok-wang-0005",
        "group_id": None,
    },
    {
        "actor_id": "applicant-li",
        "role": "applicant",
        "name": "李师傅（工单申请人）",
        "token": "tok-li-0006",
        "group_id": None,
    },
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection tuned for the serialized-write service layer."""
    path = str(db_path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 20000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        # Some filesystems / :memory: setups reject WAL; rollback journal is
        # still correct because the service serializes all writes.
        pass
    return conn


def init_db(db_path: str | Path) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        seed_if_empty(conn)
    finally:
        conn.close()


def seed_if_empty(conn: sqlite3.Connection) -> None:
    """Insert deterministic simulated identities and the fixed initial map."""
    count = conn.execute("SELECT COUNT(*) AS n FROM actors").fetchone()["n"]
    if count == 0:
        now = utc_now_iso()
        conn.executemany(
            """
            INSERT INTO actors (actor_id, role, name, token, group_id)
            VALUES (:actor_id, :role, :name, :token, :group_id)
            """,
            SEED_ACTORS,
        )
        conn.execute(
            "INSERT INTO garden (id, x1, y1, x2, y2, created_at) VALUES (1,?,?,?,?,?)",
            (*SEED_GARDEN, now),
        )
        # Baseline acceptance event / map version 1.
        cur = conn.execute(
            "INSERT INTO events (kind, actor_id, request_no, target, detail, created_at) "
            "VALUES ('map.seed', 'admin', 'system-seed', 'map-v1', ?, ?)",
            ('{"seed": true}', now),
        )
        seed_seq = cur.lastrowid
        conn.execute(
            """
            INSERT INTO map_versions (seq, accept_seq, request_no, actor_id, note, created_at)
            VALUES (1, ?, 'system-seed', 'admin', '初始园地分区', ?)
            """,
            (seed_seq, now),
        )
        for idx, (group_id, rect) in enumerate(SEED_PARTITION):
            conn.execute(
                """
                INSERT INTO partition_rects
                    (version_seq, idx, group_id, x1, y1, x2, y2)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                """,
                (idx, group_id, *rect),
            )
        change_cur = conn.execute(
            """
            INSERT INTO map_changes (from_version, to_version, request_no, accept_seq, created_at)
            VALUES (0, 1, 'system-seed', ?, ?)
            """,
            (seed_seq, now),
        )
        change_id = change_cur.lastrowid
        for idx, (group_id, rect) in enumerate(SEED_PARTITION):
            conn.execute(
                """
                INSERT INTO change_fragments
                    (change_id, idx, x1, y1, x2, y2, old_group_id, new_group_id, area_mm2)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    change_id,
                    idx,
                    rect[0],
                    rect[1],
                    rect[2],
                    rect[3],
                    group_id,
                    (rect[2] - rect[0]) * (rect[3] - rect[1]),
                ),
            )
