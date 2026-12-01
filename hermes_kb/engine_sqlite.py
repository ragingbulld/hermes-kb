"""SQLite 单文件知识库引擎。

移植来源：本目录 engine.py 的 LanceDB 版本（已备份为 engine_lancedb.py）。

设计要点（2026-10-20 重写）
--------------------------------------------------------------------------
1. **单文件存储**：一个 `kb.sqlite3` 同时装正文、元数据和向量（float32 BLOB）。
   LanceDB 那套把 FTS/ANN 索引放在表内、每次刷新要全表重算，
   `create_fts_index(replace=True)` 追加 1 行也要 7.66s（实测），
   60k 行规模下这等于每两小时烧掉几十小时 CPU。
2. **不用向量索引**：实测 61711 行 × 1024 维暴力余弦只要 12.8ms，
   比维护 ANN 索引划算得多，且永远不会出现「索引落后 N 行」。
3. **FTS5 真增量**：INSERT 即索引，实测 500 行 7~25ms。
   切词按字符类型分流：汉字走二字滑窗，ASCII 整词交给 unicode61。
   整串一律 bigram 会让英文碎成字母对，IDF 塌到 0.31、七成文档全命中；
   而 trigram 又对 2 字中文全失明（实测 '路由' 0 条）。依据见 _fts_tokens。
4. **对外接口与 LanceDB 版完全一致**，调用方（watcher/cli/注入插件）零改动。
"""

import hashlib
import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
from urllib.parse import urlsplit

import numpy as np
import requests

from .config import get_config

logger = logging.getLogger(__name__)

# 重试上限：同步路径（CLI / 显式工具）和异步池路径共用这一个数。
# 以前异步池是「不限次数、只有 cancel 才停」，上游真挂住时任务会一直转，
# 占着池位不放 —— 加上限后它自己会收手，不用等下次提交来挤。
MAX_ATTEMPTS = 5

# file_records 的写入语义：**哈希不变就绝不改时间**。
# 文件系统 mtime 会被整目录拷贝整片刷掉（实测 993 个文件落在同一秒），
# 所以「内容到底变没变」只认哈希 —— 它是唯一不会撒谎的信号。
# 三条时间各管一件事：
#   first_seen    第一次见到，写入后永不更新
#   last_changed  哈希真变才推进；hash 相同则一步不动
#   time_source   'live' 实测 / 'backfill' 从老 updated_at 补的近似值
_FILE_RECORD_UPSERT = """
    INSERT INTO file_records
        (file_path, file_hash, mtime, chunk_count, updated_at,
         first_seen, last_changed, time_source)
    VALUES (?,?,?,?,?,?,?,'live')
    ON CONFLICT(file_path) DO UPDATE SET
        chunk_count  = excluded.chunk_count,
        mtime        = excluded.mtime,
        updated_at   = excluded.updated_at,
        -- SET 里引用的 file_records.* 是**旧行**，与 SET 顺序无关
        first_seen   = COALESCE(file_records.first_seen, excluded.first_seen),
        last_changed = CASE
            WHEN file_records.file_hash IS excluded.file_hash
            THEN COALESCE(file_records.last_changed, excluded.last_changed)
            ELSE excluded.last_changed END,
        time_source  = CASE
            WHEN file_records.file_hash IS excluded.file_hash
            THEN COALESCE(file_records.time_source, 'backfill')
            ELSE 'live' END,
        file_hash    = excluded.file_hash
"""

# 块级时间，语义与 `_FILE_RECORD_UPSERT` 完全一致，只是从「文件」降到「一节」：
#   相同 fingerprint → 一步不动；变了 → 推进 last_changed 并转 'live'。
# 一个文件里只改了一节时，只有那一节的 last_changed 会动，其余各节保持原值 ——
# 这就是「块级」的全部意义（文件级做不到，改哪都算整卡更新）。
_CHUNK_TIME_UPSERT = """
    INSERT INTO chunk_times
        (file_path, heading_path, text_hash, first_seen, last_changed, time_source)
    VALUES (?,?,?,?,?,'live')
    ON CONFLICT(file_path, heading_path) DO UPDATE SET
        first_seen   = COALESCE(chunk_times.first_seen, excluded.first_seen),
        last_changed = CASE
            WHEN chunk_times.text_hash IS excluded.text_hash
            THEN COALESCE(chunk_times.last_changed, excluded.last_changed)
            ELSE excluded.last_changed END,
        time_source  = CASE
            WHEN chunk_times.text_hash IS excluded.text_hash
            THEN COALESCE(chunk_times.time_source, 'backfill')
            ELSE 'live' END,
        text_hash    = excluded.text_hash
"""

# 播种用：只补空缺、**不改**已有行，所以是 INSERT OR IGNORE 而不是上面那个
# upsert。补出来的值一律标 backfill —— 来源是 chunks.updated_at，那只是
# 「这个文件最后一次重切」的时刻，不是这一节自己的变化时刻。
_CHUNK_TIME_SEED = """
    INSERT OR IGNORE INTO chunk_times
        (file_path, heading_path, text_hash, first_seen, last_changed, time_source)
    VALUES (?,?,?,?,?,'backfill')
"""


def _section_fingerprint(hashes) -> str:
    """一节被切成 N 片时的复合指纹：按顺序拼起来再取 md5。

    ``hashes`` 是该节各片的 ``text_hash`` 列表，按写入顺序。
    为什么不直接 `"|".join`：片数会变，拼出来的串长度无上限，而且
    「A|B」和「AB」这种边界在真实哈希里撞不了，但没必要赌 —— 一次 md5
    定长 32 字符，索引和比较都省事。
    """
    return hashlib.md5("\x1f".join(hashes).encode("utf-8")).hexdigest()


class AbortSlot:
    """一次检索的中断句柄：把阻塞在读上的 HTTP 请求当场掐断。

    线程杀不死，但它正在读的那个 fd 关得掉 —— ``socket.shutdown(SHUT_RDWR)``
    之后，阻塞中的 ``getresponse()`` 立刻抛 ``RemoteDisconnected``，线程当场
    退出（实测 <1ms）。这是 CPython 里唯一干净的「取消正在跑的请求」手段。

    池层每个后台任务持有一个；engine 在请求建立后 ``bind`` 上 socket。
    ``cancel()`` 发生在 bind 之前 / 之中 / 之后都安全：
      * 之前 —— 只置标记，下一次 bind 立刻掐断；
      * 之中 —— 直接 shutdown，读操作当场醒；
      * 之后 —— socket 已 unbind，什么也不做。
    """

    __slots__ = ("_lock", "_sock", "_cancelled", "_budget", "_used")

    def __init__(self, max_attempts: int | None = MAX_ATTEMPTS) -> None:
        self._lock = threading.Lock()
        self._sock = None
        self._cancelled = False
        # 默认 MAX_ATTEMPTS 次；显式传 None 才是不限次数（只有探针需要）。
        self._budget = max_attempts
        self._used = 0

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def stopped(self) -> bool:
        """还要不要再试。**唯一判据**，调用方只看这一处。

        * ``cancelled`` —— 调用方不要了 / 池位不够被挤掉，socket 已掐断；
        * 额度用尽     —— 试满 ``max_attempts`` 次还没成，自己收手。

        两个出口都保留：池位淘汰负责「让位」，额度负责「别无限转」。
        """
        if self._cancelled:
            return True
        budget = self._budget
        return budget is not None and self._used >= budget

    def __iter__(self):
        """``for attempt in abort:`` —— 这就是这个类的全部用法。

        判据（``stopped``）、计数（``tick``）、编号（1 起）都封在这里，调用方
        不用自己写 ``while not stopped``，也不用在每个日志里 ``attempt + 1``。
        """
        while not self.stopped:
            yield self.tick()

    def tick(self) -> int:
        """取一次尝试额度，返回本次是第几次（从 1 开始）。"""
        with self._lock:
            self._used += 1
            return self._used

    def bind(self, sock) -> None:
        """登记当前正在阻塞的 socket；若此前已 cancel，立刻掐断。"""
        with self._lock:
            self._sock = sock
            fire = self._cancelled
        if fire:
            _shutdown_socket(sock)

    def unbind(self) -> None:
        """请求结束、连接即将 close 前调用 —— 别让 cancel 打到复用的 fd 上。"""
        with self._lock:
            self._sock = None

    def cancel(self) -> bool:
        """掐断。返回是否真 shutdown 了一个 socket（未 bind 时只置标记）。"""
        with self._lock:
            self._cancelled = True
            sock = self._sock
        if sock is None:
            return False
        return _shutdown_socket(sock)


def _shutdown_socket(sock) -> bool:
    try:
        sock.shutdown(socket.SHUT_RDWR)
        return True
    except OSError:
        return False


# 同步路径（CLI、显式工具调用）的重试兜底。异步池不传 abort 时也会落到这里 ——
# 但池里每个任务都带自己的 slot（无额度），所以正常检索永远走「不限次数」。
def _slot(abort):
    """没传 slot 就造一个带额度的：同步路径上没人会来喊停。"""
    return abort or AbortSlot()


class _VectorStore:
    """增量向量存储：预分配 ndarray + tombstone，写入摊销 O(1)。

    为什么不直接 np.vstack
    ----------------------
    vstack 每次都拷贝整个矩阵。实测追加 100 行：6 万行规模 27.95ms、
    12 万行 57.35ms，严格线性。改成预分配后 0.016~0.023ms 且**与规模无关**
    （1353x @6万 / 3563x @12万）。
    删除同理：np.isin + 布尔掩码拷贝 6 万行 43.02ms，改 tombstone 后 0.08ms（545x）。

    为什么 tombstone 不是直接删
    ---------------------------
    真删要移动后面所有行（O(N) 拷贝）。tombstone 只翻一个 bool，查询时多取
    4 倍候选再过 alive 掩码过滤。实测 1000 条 tombstone 对查询影响 < 1ms。
    攒够了由 compact() 一次性收拾（6 万行删 1.5 万后压实 51ms）。
    """

    def __init__(self, dim):
        self.dim = dim
        self._lock = threading.RLock()
        self._ids = np.empty(0, dtype=np.int64)
        self._mat = np.empty((0, dim), dtype=np.float32)
        self._alive = np.empty(0, dtype=bool)
        self._size = 0   # 已占用的槽位数
        self._tomb = 0   # 其中已删除（tombstone）的数量
        self.loaded = False

    def load(self, ids, vecs):
        """整体载入并 L2 归一化，容量预留 25% 给后续 append。"""
        with self._lock:
            n = len(ids)
            cap = max(1024, int(n * 1.25) + 1)
            self._ids = np.empty(cap, dtype=np.int64)
            self._mat = np.empty((cap, self.dim), dtype=np.float32)
            self._alive = np.zeros(cap, dtype=bool)
            if n:
                arr = np.asarray(vecs, dtype=np.float32).reshape(n, self.dim)
                norms = np.linalg.norm(arr, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                self._ids[:n] = np.asarray(ids, dtype=np.int64)
                self._mat[:n] = (arr / norms).astype(np.float32)
                self._alive[:n] = True
            self._size = n
            self._tomb = 0
            self.loaded = True
            return n

    def _grow(self, need):
        cap = self._ids.shape[0]
        if self._size + need <= cap:
            return
        newcap = cap or 1024
        while newcap < self._size + need:
            newcap *= 2
        ni = np.empty(newcap, dtype=np.int64)
        ni[: self._size] = self._ids[: self._size]
        nm = np.empty((newcap, self.dim), dtype=np.float32)
        nm[: self._size] = self._mat[: self._size]
        na = np.zeros(newcap, dtype=bool)
        na[: self._size] = self._alive[: self._size]
        self._ids, self._mat, self._alive = ni, nm, na
        logger.info("[KBEngine] vector store grown to capacity %d", newcap)

    def append(self, ids, vecs):
        n = len(ids)
        if not n:
            return
        with self._lock:
            self._grow(n)
            arr = np.asarray(vecs, dtype=np.float32).reshape(n, self.dim)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            s = self._size
            self._ids[s:s + n] = np.asarray(ids, dtype=np.int64)
            self._mat[s:s + n] = (arr / norms).astype(np.float32)
            self._alive[s:s + n] = True
            self._size += n

    def remove(self, ids):
        ids = list(ids)
        if not ids:
            return 0
        with self._lock:
            if self._size == 0:
                return 0
            m = np.isin(self._ids[: self._size], np.asarray(ids, dtype=np.int64))
            self._alive[: self._size] &= ~m
            k = int(m.sum())
            self._tomb += k
            return k

    def search(self, qv, k):
        """返回 (ids, scores)，已按分数降序，最多 k 条（不含 tombstone）。"""
        with self._lock:
            n = self._size
            if n == 0:
                return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float32)
            scores = self._mat[:n] @ qv
            k = min(int(k), n)
            if self._tomb == 0:
                idx = np.argpartition(-scores, k - 1)[:k]
                idx = idx[np.argsort(-scores[idx])]
                return self._ids[idx], scores[idx]
            # 有 tombstone：多取候选再过 alive 掩码
            pool = min(n, max(k * 4, k + 64))
            cand = np.argpartition(-scores, pool - 1)[:pool]
            cand = cand[self._alive[cand]]
            if len(cand) < k:
                # 候选被 tombstone 吃光了，兜底对全部存活行排序
                cand = np.flatnonzero(self._alive[:n])
            cand = cand[np.argsort(-scores[cand])][:k]
            return self._ids[cand], scores[cand]

    def compact(self):
        """把 tombstone 行真正移出，返回回收的槽位数。

        带比例阈值：为几个槽位拷整张矩阵不值当（实测回收 6 个槽位花 81.2ms、
        拷 303MB）。小库攒到 1000 行、大库攒到 10% 才压实。
        """
        with self._lock:
            if self._tomb < max(1000, self._size // 10):
                return 0
            n = self._size
            m = self._alive[:n]
            k = int(m.sum())
            if k:
                self._ids[:k] = self._ids[:n][m]
                self._mat[:k] = self._mat[:n][m]
            self._alive[:k] = True
            self._alive[k:n] = False
            freed = n - k
            self._size = k
            self._tomb = 0
            return freed

    def stats(self):
        with self._lock:
            return {
                "size": self._size,
                "capacity": int(self._ids.shape[0]),
                "tombstones": self._tomb,
                "matrix_mb": round(self._mat.nbytes / 1024 / 1024, 1),
            }


class KBEngine:
    """知识库引擎（SQLite 后端，类名沿用历史名以兼容调用方）。"""

    # FTS 切词：汉字段走二字滑窗，ASCII 段整词保留。分开处理的原因见 _fts_tokens。
    _TOKEN_RUN_RE = re.compile(r"[A-Za-z0-9_.\-/]+|[\u4e00-\u9fff]+")

    # 切词口径版本。改了 _fts_tokens 的切法就必须 +1，_init_db 据此重建 fts。
    _FTS_TOKENIZER_VERSION = 2
    # chunks 删除时同步删 fts 的触发器名（见 _ensure_fts_trigger）
    _FTS_TRIGGER = "chunks_fts_sync"

    # MATCH 表达式里 token 的数量上限：太多会拖慢 FTS 且容易 0 命中。
    # 主路径是 OR + `ORDER BY rank`（bm25 自带加权），所以这里放宽到 32：
    # 中文长句 13 个 token 完全在范围内，实测无一例触顶。
    _FTS_OR_MAX_TERMS = 32
    # 触顶后的兜底：只取靠前的 token 再 OR 一次，防止长查询整体 0 命中。
    _FTS_OR_FALLBACK_COUNT = 8

    def __init__(self):
        self.config = get_config()
        self.db_dir = self.config.get("db_dir") or os.path.expanduser(
            "~/.hermes/data/hermes_kb"
        )
        os.makedirs(self.db_dir, exist_ok=True)
        self.kb_path = self.config.get("sqlite_path") or os.path.join(
            self.db_dir, "kb.sqlite3"
        )

        self._vec_lock = threading.Lock()
        self._dim = int(self.config.get("embedding", {}).get("dimensions", 1024) or 1024)
        # 增量向量存储（预分配 + tombstone），替代原来的 _vec_ids/_vec_mat 全量拷贝
        self._vs = _VectorStore(self._dim)
        # 跨进程新鲜度探针：watcher 是独立进程，它写库本进程看不见。
        # 判据是 (chunk 行数, MAX(updated_at))，不是文件指纹 —— WAL 自动
        # checkpoint 会改 -wal 的 mtime/size，数据没变也会被判成 stale
        # （实测同一 turn 内因此白重载了一次）。也不是 PRAGMA data_version
        # —— 那个在 WAL 模式下跨连接提交后纹丝不动。
        # 探针连接按线程各持一条：sqlite3 连接不能跨线程用（``check_same_thread``
        # 默认 True，跨线程直接 ProgrammingError，实测 12 分钟 86 次探针失败，
        # 每次都判 stale 白重载）。共享单条连接 + 全局锁能修掉报错，但那把锁会把
        # 并发检索串行化；``threading.local`` 无锁、无竞争，连接数只等于活跃线程数。
        # 每次新建要 150ms（open + WAL pragma），复用后配 updated_at 索引约 3ms。
        self._db_state = None
        self._probe_local = threading.local()

        self._init_db()
        self._ensure_cache_model()

    # ------------------------------------------------------------------ 建库
    def _conn(self):
        conn = sqlite3.connect(self.kb_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunks (
                    id            INTEGER PRIMARY KEY,
                    chunk_id      TEXT UNIQUE NOT NULL,
                    file_path     TEXT NOT NULL,
                    heading_path  TEXT DEFAULT '',
                    title         TEXT DEFAULT '',
                    content       TEXT NOT NULL,
                    token_estimate INTEGER DEFAULT 0,
                    vector        BLOB NOT NULL,
                    updated_at    REAL NOT NULL,
                    text_hash     TEXT,
                    part_index    INTEGER DEFAULT 0,
                    h1            TEXT DEFAULT ''
                )
                """
            )
            # 老库是 ALTER 加上来的，新库直接建在 DDL 里。
            # 只靠 ALTER 的话，重建库 / 换机器 / 切后端时
            # 这张表没有 text_hash，向量缓存整条链会崩在 "no such column"。
            existing_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(chunks)")
            }
            if "text_hash" not in existing_cols:
                conn.execute("ALTER TABLE chunks ADD COLUMN text_hash TEXT")
                logger.info("[KBEngine] migrated chunks: added text_hash column")
            if "h1" not in existing_cols:
                # 文档一级标题，切分时原样带出。老数据为空 —— 下游回退到从
                # heading_path 反推，而反推在「标题自身含 " > "」时必错。
                conn.execute(
                    "ALTER TABLE chunks ADD COLUMN h1 TEXT DEFAULT ''"
                )
                logger.info("[KBEngine] migrated chunks: added h1 column")
            if "part_index" not in existing_cols:
                # 同一节被切成多片时的序号（1 起），整节一块记 0。
                # 以前靠把 " (Part N)" 拼进 heading_path 表达，污染了标题；
                # 现在位置单独存，老数据一律 0（没这个信息，不猜）。
                conn.execute(
                    "ALTER TABLE chunks ADD COLUMN part_index INTEGER DEFAULT 0"
                )
                logger.info("[KBEngine] migrated chunks: added part_index column")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(file_path)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_text_hash ON chunks(text_hash)"
            )
            # 跨进程新鲜度判据要查 MAX(updated_at)：无索引是全表扫描（实测 104ms），
            # 有索引 0.004ms。写入侧每次 INSERT 多维护一个索引，写卡是低频操作。
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunks_updated ON chunks(updated_at)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kb_meta ("
                "key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
            )
            # 文件级同步状态：并进同一个库，才能和 chunks 写入同事务。
            # 原来是独立的 sync_state.sqlite，跨库无法原子——
            # 写库成功但记状态失败会重复索引，反过来会丢数据。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_records (
                    file_path    TEXT PRIMARY KEY,
                    file_hash    TEXT,
                    mtime        REAL,
                    chunk_count  INTEGER,
                    updated_at   REAL,
                    -- 第一次见到这个文件，写入后永不更新。
                    first_seen   REAL,
                    -- 内容哈希真正变化的时刻。hash 不变就一步不动 ——
                    -- mtime 会被批量拷贝整片刷掉（实测 993 个文件同一秒），
                    -- 只有内容哈希不会撒谎。
                    last_changed REAL,
                    -- 'live' = 真测出来的；'backfill' = 从老 updated_at 补的近似值。
                    time_source  TEXT DEFAULT 'live'
                )
                """
            )
            # 块级时间。**不能挂在 chunks 上**：`_write_chunks_tx` 每次都是
            # `DELETE FROM chunks WHERE file_path=?` 后整文件重插，加在 chunks 的
            # 列会被一起删掉 —— 改一个字，整文件所有块的时间变「刚刚」，
            # 那正是 mtime 犯过的错。
            #
            # 主键用 (file_path, heading_path) 而不是 chunk_id：chunk_id 是
            # content 前 50 字的 md5，改开头就换 id，追踪不到同一节的演化。
            # 也不用 part_index —— 同节多片在行范围上本来就是同一节，
            # 读的时候分不出来，存两个时间没有意义。
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunk_times (
                    file_path    TEXT NOT NULL,
                    heading_path TEXT NOT NULL DEFAULT '',
                    -- 同节多片：各片 text_hash 按序拼接再取 md5，作为一个复合指纹。
                    text_hash    TEXT,
                    first_seen   REAL,
                    last_changed REAL,
                    time_source  TEXT DEFAULT 'live',
                    PRIMARY KEY (file_path, heading_path)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunk_times_path "
                "ON chunk_times(file_path)"
            )
            # 建表后补一次空洞 —— 新库、从备份恢复的库、写入失败那一轮
            # 都会留下「有 chunks 没时间」的文件，不补就读不到时间。
            self._seed_chunk_times(conn)
            # 老库是 ALTER 加上来的，新库直接建在 DDL 里 —— 两处都要有，
            # 否则重建库/换机器时这张表没有时间列，读侧会崩在 "no such column"。
            _fr_cols = {r[1] for r in conn.execute("PRAGMA table_info(file_records)")}
            for _col, _ddl in (
                ("first_seen", "REAL"),
                ("last_changed", "REAL"),
                ("time_source", "TEXT DEFAULT 'live'"),
            ):
                if _col not in _fr_cols:
                    conn.execute(
                        f"ALTER TABLE file_records ADD COLUMN {_col} {_ddl}"
                    )
                    logger.info(
                        "[KBEngine] migrated file_records: added %s column", _col
                    )
            # FTS5：bi 列存 _fts_tokens 切好的 token 串（汉字二字滑窗 + ASCII 整词）。
            # 行号用 FTS5 自带的 rowid（= chunks.id），不再另开 id UNINDEXED 列。
            # 原因：UNINDEXED 列不建索引，`DELETE ... WHERE id = ?` 会 SCAN 整张
            # 虚表——62k 行实测 98.74ms/条；改 rowid 后 0.86ms/条（121x），
            # 批量 IN 再快 1.6x。一次 222 片重索引从 23.0s 降到 0.12s。
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
                    bi,
                    tokenize='unicode61'
                )
                """
            )
            # 老库（fts5(bi, id UNINDEXED)）自动迁到 rowid 版。
            # 62k 行重建约 34s，只在首次启动发生一次。
            fts_cols = [r[1] for r in conn.execute("PRAGMA table_info(fts)")]
            if "id" in fts_cols:
                logger.info("[KBEngine] migrating fts: id UNINDEXED -> rowid ...")
                t_mig = time.time()
                conn.execute(
                    "CREATE VIRTUAL TABLE fts_rowid USING fts5(bi, tokenize='unicode61')"
                )
                conn.execute("INSERT INTO fts_rowid(rowid, bi) SELECT id, bi FROM fts")
                conn.execute("DROP TABLE fts")
                conn.execute("ALTER TABLE fts_rowid RENAME TO fts")
                conn.commit()
                logger.info(
                    "[KBEngine] fts migrated to rowid in %.2fs", time.time() - t_mig
                )
            self._migrate_fts_tokenizer(conn)
            self._ensure_fts_trigger(conn)
            conn.commit()

    def _seed_chunk_times(self, conn) -> int:
        """给 chunk_times 补空洞：有 chunks、没时间的文件，从切片反推一次。

        为什么必须自愈，而不是「上线时跑一次脚本」：`chunk_times` 只在内容
        真正变化时写入，所以下面三种情况都会留下空洞，而**空洞不报错** ——
        读侧只是查不到这一行、整块不显示时间：

        - 表建起来之前就已经索引好的文件（首次上线）；
        - 写入那一次抛异常回滚了（键值绑定写错那次就是这样）；
        - 从旧备份恢复库。

        反推值一律 ``backfill``：``chunks.updated_at`` 是「文件最后一次重切」
        的时刻，同一张卡改一节，其余节的这个值也会一起刷新 —— 拿它冒充
        「本节变化时刻」，就是把文件级的老毛病按节再犯一遍。

        幂等：只挑 `chunk_times` 里完全没有的文件 + `INSERT OR IGNORE`，
        所以正常运行全程只会扫到一个空结果（实测 68k 块 ~200ms）。
        """
        missing = conn.execute(
            "SELECT DISTINCT file_path FROM chunks "
            "WHERE file_path NOT IN (SELECT file_path FROM chunk_times)"
        ).fetchall()
        if not missing:
            return 0
        now = time.time()
        seeded = 0
        for (file_path,) in missing:
            rows = conn.execute(
                "SELECT coalesce(heading_path,''), text_hash, updated_at "
                "FROM chunks WHERE file_path=? ORDER BY id",
                (file_path,),
            ).fetchall()
            per_head = {}
            for heading, text_hash, updated_at in rows:
                per_head.setdefault(heading, []).append((text_hash, updated_at))
            for heading, items in per_head.items():
                stamps = [u for _t, u in items if u is not None]
                conn.execute(
                    _CHUNK_TIME_SEED,
                    (
                        file_path,
                        heading,
                        # 与 _write_chunks_tx 同一算法：按写入顺序拼各片哈希
                        _section_fingerprint([t or "" for t, _u in items]),
                        min(stamps) if stamps else now,
                        max(stamps) if stamps else now,
                    ),
                )
                seeded += 1
        conn.commit()
        logger.info(
            "[KBEngine] seeded chunk_times: %d sections / %d files (backfill)",
            seeded,
            len(missing),
        )
        return seeded

    def _migrate_fts_tokenizer(self, conn):
        """切词口径变了就重建 fts。

        fts.bi 存的是**已经切好的** token 串，切法一变，旧串就配不上新查询——
        而且不报错：MATCH 照样返回结果，只是全变成噪声。所以只能用版本号
        触发重建，探测不出来。
        """
        row = conn.execute(
            "SELECT value FROM kb_meta WHERE key='fts_tokenizer'"
        ).fetchone()
        if row and row[0] == str(self._FTS_TOKENIZER_VERSION):
            return
        t0 = time.time()
        logger.info(
            "[KBEngine] rebuilding fts with tokenizer v%d ...",
            self._FTS_TOKENIZER_VERSION,
        )
        # 先建新表、灌完再换名：中途失败旧 fts 还在，检索不会被打空。
        conn.execute("DROP TABLE IF EXISTS fts_next")
        conn.execute(
            "CREATE VIRTUAL TABLE fts_next USING fts5(bi, tokenize='unicode61')"
        )
        n, batch = 0, []
        for cid, heading, content in conn.execute(
            "SELECT id, heading_path, content FROM chunks"
        ):
            batch.append((cid, self._fts_tokens(f"{heading or ''} {content or ''}")))
            n += 1
            if len(batch) >= 500:
                conn.executemany(
                    "INSERT INTO fts_next(rowid, bi) VALUES (?,?)", batch
                )
                batch.clear()
        if batch:
            conn.executemany("INSERT INTO fts_next(rowid, bi) VALUES (?,?)", batch)
        # 触发器动作引用 fts：换表前先摘，新表就位后重建，
        # 否则 DROP TABLE 后触发器一执行就报 "no such table: fts"。
        conn.execute(f"DROP TRIGGER IF EXISTS {self._FTS_TRIGGER}")
        conn.execute("DROP TABLE fts")
        conn.execute("ALTER TABLE fts_next RENAME TO fts")
        self._ensure_fts_trigger(conn)
        conn.execute(
            "INSERT OR REPLACE INTO kb_meta(key, value, updated_at) VALUES(?,?,?)",
            ("fts_tokenizer", str(self._FTS_TOKENIZER_VERSION), time.time()),
        )
        logger.info("[KBEngine] fts rebuilt: %d rows in %.2fs", n, time.time() - t0)

    @staticmethod
    def _fts_delete(conn, ids):
        """按 rowid 批量删 fts 行。rowid 走 FTS5 自带 B 树，O(log N)。

        旧写法 `WHERE id = ?` 里 id 是 UNINDEXED 列，每次删除 SCAN 整张虚表：
        62k 行 98.74ms/条。这里批量 IN 后 222 条只要 116ms（198x）。
        分 500 一批，避开 SQLite 变量数上限。
        """
        ids = [int(i) for i in ids if i is not None]
        if not ids:
            return 0
        for s in range(0, len(ids), 500):
            part = ids[s : s + 500]
            ph = ",".join("?" * len(part))
            conn.execute(f"DELETE FROM fts WHERE rowid IN ({ph})", part)
        return len(ids)

    def _ensure_fts_trigger(self, conn):
        """把「删 chunks 必删 fts」交给数据库，而不是靠调用方记得配对。

        2026-11-25 之前这条不变量只由代码约定维护：三处 `DELETE FROM chunks`
        各自先调 `_fts_delete`。历史上有 911 行 fts 孤儿因此长期残留 ——
        10 月底到 11 月初的多次多段卡重切里，删除那一步失败后无人兜底，
        而 `optimize_table` 只清失联文件、不查行级差集。

        触发器让任何路径（本模块、手工 sqlite3、将来新写的代码）删 chunks 时
        都同步清 fts。热路径仍走 `_fts_delete` 批量删（rowid IN，500 一批）：
        触发器此时在 B 树里查不到行，是空操作，只做兜底。不改表结构。
        """
        conn.execute(
            f"""
            CREATE TRIGGER IF NOT EXISTS {self._FTS_TRIGGER}
            AFTER DELETE ON chunks
            BEGIN
                DELETE FROM fts WHERE rowid = OLD.id;
            END
            """
        )

    def _prune_orphan_fts(self) -> int:
        """清掉 fts 里找不到 chunks 正文的孤儿行，返回清掉的条数。

        触发器保证新数据不再产生孤儿；这里清两样东西：触发器建立之前的历史
        残骸，以及触发器被 DROP、或库被外部工具直改后的漏网。全库差集实测
        69k 行 0.09s，挂在 6 小时一次的维护线程里成本可忽略。
        """
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "SELECT COUNT(*) FROM fts WHERE rowid NOT IN (SELECT id FROM chunks)"
                ).fetchone()[0]
                if not n:
                    return 0
                conn.execute(
                    "DELETE FROM fts WHERE rowid NOT IN (SELECT id FROM chunks)"
                )
                conn.commit()
            logger.warning("[KBEngine] pruned %d orphan fts rows", n)
            return n
        except Exception as e:
            logger.warning("[KBEngine] _prune_orphan_fts error: %s", e)
            return 0

    # ---------------------------------------------------------- FTS 切词工具
    @classmethod
    def _fts_tokens(cls, text: str) -> str:
        """把正文切成 FTS token 串：汉字段走二字滑窗，ASCII 段整词保留。

        空白先归一化：否则 "端\\n口" 会切出 "端\\n" / "\\n口" 而丢掉 "端口"，
        导致跨行位置查不到（实测 LIKE 与 bigram 命中数不一致就是这个原因）。

        两种切法并列不是口味问题，是 IDF 决定的（全库 N=54,384 实测）：
        - 汉字必须自己切，unicode61 不切汉字（整段会变成一个 token）。二字
          滑窗够用——现代汉语双音节词占多数，实测中文 bigram 平均 IDF 3.59
          （"端口" 587 篇 1.1%，"快照" 1,074 篇 2.0%）。
        - ASCII 整词原样留下，交给 unicode61 按符号切。英文只有 26 个字母、
          二字组才 676 种，任意英文文本都覆盖绝大多数：实测英文 bigram 平均
          命中 73.7% 的库、IDF 只有 0.31，切碎等于往候选池灌噪声。
          "restic" 切成 re/es/st/ti/ic 后命中 27,356 条而真命中仅 206 条
          （133 倍差距），整词保留后回落到 206；"space-y-2" 6,415 → 22。
        """
        s = " ".join(str(text or "").split())
        if not s:
            return ""
        out = []
        for m in cls._TOKEN_RUN_RE.finditer(s):
            run = m.group(0)
            if run[0].isascii() or len(run) == 1:
                out.append(run)
            else:
                out.extend(run[i : i + 2] for i in range(len(run) - 1))
        return " ".join(out)

    def _build_fts_expr(self, query: str):
        """构造 FTS5 MATCH 表达式：**BM25 式词或组合**，不做全 AND 淘汰。

        每个 token 单独加引号，两个原因，都不是风格问题：

        1. **不加引号会语法报错**。`space-y-2`、`p-3` 这类专名里的 `-` 是
           FTS5 的运算符，`space-y-2` 会被读成「列 y 上的操作」，直接抛
           `OperationalError: no such column: y`，被调用方当 0 结果吞掉——
           于是所有带连字符的专名，词法这一路一直是静默失效的。
        2. **加引号才能保住专名内部的相邻性**。`"bpf_redirect_peer"` 由
           unicode61 切成 `bpf redirect peer` 并作为短语匹配，三个子词必须
           相邻；不加引号就成了三个独立词，`bpf` 和 `peer` 隔着几行也能命中。

        引号只能包单个 token，不能包整串：`"a b c"` 当短语等于要求这几个词
        在原文里**连续挨着写**，实测 `fts_candidate_limit candidate_limit rrf`
        这样查是 0 命中，改成三个 token 各自加引号再 OR 就有结果。

        ── 为什么是 OR 而不是 AND（2026-10-28 重构）──────────────────

        旧实现是 `" AND ".join(...)`，语义是「缺一个 token 就出局」。这与
        BM25 的本义相反：BM25 是「命中越多分越高」，**不是「少一个就淘汰」**。
        实测代价（6 条带正解标注的 query，真值判据 = 标题/小节路径字面）：

            硬 AND        GT 进前 15：3/6   （rrf-degen 直接 0 命中）
            OR + ORDER BY rank   ：5/6      （rrf-degen → GT@1）

        典型翻车：`restic 备份仓库 pack 零字节 打不开` 切出 9 个 token，AND
        全满足只剩 13 条且真卡不在其中；改 OR 后真卡排第 3。中文长句更糟，
        13 个 token 的 AND 只回来 3 条。

        更隐蔽的一层：`fts5` 的 `ORDER BY rank` 本身就是 bm25()，OR 组合下
        「命中 8 个词」天然排在「命中 2 个词」前面——**加权是排序器自带的，
        不需要自己算**。而旧的 AND 写法把这个能力彻底废掉，只剩精确匹配。

        降级链保留但换了位置：OR 是主路径；只有 token 过多导致整条 OR
        都 0 命中时，才回退到「取前 N 个 token」再 OR 一次（见 search()）。
        """
        terms = self._fts_tokens(query).split()
        if not terms:
            return None
        return " OR ".join(f'"{t}"' for t in terms[: self._FTS_OR_MAX_TERMS])

    # -------------------------------------------------------------- 向量矩阵
    def _load_vectors(self):
        """从 SQLite 整体载入向量库。容量预留 25%，后续 append 不再拷贝全表。"""
        ids, vecs = [], []
        with self._conn() as conn:
            for cid, blob in conn.execute("SELECT id, vector FROM chunks"):
                ids.append(cid)
                vecs.append(blob)
        if vecs:
            mat = np.frombuffer(b"".join(vecs), dtype=np.float32).reshape(
                len(vecs), self._dim
            )
        else:
            mat = np.zeros((0, self._dim), dtype=np.float32)
        n = self._vs.load(ids, mat)
        logger.info(
            "[KBEngine] vector store loaded: %d rows x %d dim, capacity %d",
            n, self._dim, self._vs.stats()["capacity"],
        )

    def _ensure_vectors(self):
        if self._vs.loaded and not self._vectors_stale():
            return self._vs
        with self._vec_lock:
            # 进锁后重判：等锁期间别的线程可能已经载完
            if self._vs.loaded and not self._vectors_stale():
                return self._vs
            # 先取状态再读数据：读的瞬间之后若 watcher 又写，下次检测能抓到
            state_before = self._db_state_now()
            t0 = time.time()
            self._load_vectors()
            self._db_state = state_before
            logger.info("[KBEngine] vector load took %.2fs", time.time() - t0)
        return self._vs

    # ---------------------------------------------------- 跨进程新鲜度（watcher）
    def _db_state_now(self):
        """库的当前状态：(chunk 行数, 最大 updated_at)。

        外部进程（watcher）改库，这两项至少一项会变：
        - 新增 / 替换 chunk → updated_at 更新（ON CONFLICT 里带 excluded.updated_at）
        - 删文件 → 行数减少
        探针连接按线程各持一条（``threading.local``）。sqlite3 连接不能跨线程，
        共享一条会在并发检索线程里直接抛 ProgrammingError。只读连接挂
        ``query_only``，杜绝探针误写。配 idx_chunks_updated 之后整个查询约 3~5ms。
        """
        conn = getattr(self._probe_local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.kb_path, timeout=30.0)
            conn.execute("PRAGMA query_only=ON")
            self._probe_local.conn = conn
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated_at), 0) FROM chunks"
        ).fetchone()
        return (int(row[0]), float(row[1]))

    def _vectors_stale(self) -> bool:
        """磁盘上的库比内存向量新，就返回 True。**只读，不改状态。**

        watcher 是独立进程（``hermes_kb/daemon.py``），它写库时本进程的内存向量
        不会自己更新。

        判据选用行数 + MAX(updated_at)，绕开了两个坑：
        - ``PRAGMA data_version``：实测在 WAL 模式下跨连接提交后纹丝不动
        - 文件指纹（mtime/size）：WAL 自动 checkpoint 会改 ``-wal``，数据没变
          也被判成 stale，实测同一 turn 内白重载一次

        刻意不在这里推进 ``_db_state``：``_ensure_vectors`` 会连续调用两次（进锁
        前、进锁后），检测器若带副作用，第二次就会误判为已新鲜而跳过重载。
        """
        try:
            state = self._db_state_now()
        except sqlite3.Error as e:
            # 探针坏了不该拖垮检索：宁可多载一次，不可直接报错。
            # 只清当前线程这条：别的线程的连接可能好好的。
            logger.warning("[KBEngine] db state probe failed: %s", e)
            conn = getattr(self._probe_local, "conn", None)
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                self._probe_local.conn = None
            return True
        if self._db_state is None:
            self._db_state = state
            return False
        return state != self._db_state

    def _ack_db_state(self) -> None:
        """承认内存已跟上磁盘：把基准推到当前库状态。

        自己写完库后调用（内存已由 _append_vectors/_remove_vectors 同步，
        不该再触发一次全量重载）。
        """
        try:
            self._db_state = self._db_state_now()
        except sqlite3.Error:
            self._db_state = None

    def _append_vectors(self, ids, vecs):
        if not ids:
            return
        # 未加载就不维护：_load_vectors() 会从库里全量重建，这里的增量纯属白占。
        # daemon 只写不查，旧实现让它的镜像单调累积、永不压实（6h 维护线程的
        # compact 因 loaded=False 线上跑过 0 次）。
        if self._vs.loaded:
            self._vs.append(ids, vecs)
            self._vs_compact_if_needed()
        self._ack_db_state()

    def _remove_vectors(self, ids):
        if not ids:
            return
        # 同理：loaded=False 时镜像里没有历史基线，remove 无从谈起。
        if self._vs.loaded:
            self._vs.remove(ids)
            self._vs_compact_if_needed()
        self._ack_db_state()

    def _vs_compact_if_needed(self) -> int:
        """谁维护谁压实：把 tombstone 回收挂在写入/删除路径上。

        原设计挂在 ``optimize_table()`` 的 6h 线程，而那个线程跑在只写的 daemon
        里，``self._vs.loaded`` 永远 False —— 逻辑写了，线上执行 0 次。阈值在
        ``_VectorStore.compact()`` 内部，这里只负责记账。
        """
        if not self._vs.loaded:
            return 0
        freed = self._vs.compact()
        if freed:
            st = self._vs.stats()
            logger.info(
                "[KBEngine] vector store compacted: freed %d slots, %d alive, %.1f MB matrix",
                freed, st["size"], st["matrix_mb"],
            )
        return freed

    # ------------------------------------------------------- embedding / rerank
    def compute_embedding(self, text: str, abort=None) -> list:
        """单条向量。和 rerank 一样：重试不设上限，唯一出口是 ``abort.stopped``。

        ``requests`` 拿不到 fd，掐不断正在读的那一次 —— 但 ``stopped`` 会在下一次
        尝试之前生效，所以最坏只多等一个 ``timeout``。
        """
        abort = _slot(abort)
        emb_cfg = self.config.get("embedding", {})
        api_key = emb_cfg.get("api_key", "")
        base_url = emb_cfg.get("base_url", "https://api.siliconflow.cn/v1")
        model = emb_cfg.get("model", "BAAI/bge-m3")
        # 单条超时（秒）。2026-11-24 由硬编码 15 改为读配置，默认 5。
        # 注意：config 里 embedding.timeout 曾是死配置（写着 60 却从没被读过），
        # 现在真读，所以实盘值必须同步改小，否则会从 15s 变成 60s。
        _emb_timeout = float(emb_cfg.get("timeout", 5))

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "input": [text[:8000]],
            "encoding_format": "float",
        }

        _errs = []
        for attempt in abort:
            _t0 = time.monotonic()
            try:
                res = requests.post(
                    f"{base_url}/embeddings", headers=headers, json=payload,
                    timeout=_emb_timeout,
                )
                if res.status_code == 200:
                    data = res.json()
                    return data["data"][0]["embedding"]
                _errs.append(f"HTTP{res.status_code} {res.text[:120]}")
                logger.warning(
                    "[KBEngine] embed attempt %d non-200: status=%s in %.0fms body=%s",
                    attempt, res.status_code,
                    (time.monotonic() - _t0) * 1000, res.text[:200],
                )
                time.sleep(0.5)
            except Exception as exc:
                _errs.append(f"{type(exc).__name__}: {exc}")
                logger.warning(
                    "[KBEngine] embed attempt %d raised %s after %.0fms: %s",
                    attempt, type(exc).__name__,
                    (time.monotonic() - _t0) * 1000, exc,
                )
                time.sleep(0.5)
        if abort.cancelled:
            logger.info(
                "[KBEngine] embed cancelled by caller after %d attempt(s) "
                "(url=%s text_len=%d)",
                len(_errs), f"{base_url}/embeddings", len(text),
            )
            return []
        logger.warning(
            "[KBEngine] embed gave up after %d attempt(s) (sync limit): url=%s "
            "text_len=%d timeout=%gs errors=%s",
            len(_errs), f"{base_url}/embeddings", len(text), _emb_timeout, _errs,
        )
        return []

    def compute_embeddings_batch(
        self, texts: list, batch_size: int = None, max_workers: int = 8, abort=None
    ) -> list:
        """批量向量。批次之间共用一份取消状态，但**各自计次**。

        12 批并行共用一个计数器会互相偷额度 —— 谁先失败谁把别人的次数吃掉。
        所以批次用尽自己的次数不算失败，而是降级到 ``compute_embedding`` 逐条取，
        那条路不限次数。这里的 ``MAX_ATTEMPTS`` 只是「什么时候别再整批试」。
        """
        if not texts:
            return []
        abort = _slot(abort)
        emb_cfg = self.config.get("embedding", {})
        # batch_size 必须读配置：此前默认硬编码 32，导致每次请求发 32 条切片
        # ≈ 2.1 万 token，超出小批量上限（约 1.2 万 token）→ 全被计为大批量扣费。
        if batch_size is None:
            try:
                batch_size = int(emb_cfg.get("batch_size", 12) or 12)
            except (TypeError, ValueError):
                batch_size = 12
        batch_size = max(1, batch_size)
        api_key = emb_cfg.get("api_key", "")
        base_url = emb_cfg.get("base_url", "https://api.siliconflow.cn/v1")
        model = emb_cfg.get("model", "BAAI/bge-m3")
        # 批量超时（秒）。2026-11-24 由硬编码 30 改为读配置，默认 15。
        _emb_batch_timeout = float(emb_cfg.get("batch_timeout", 15))
        # 单条超时（fallback 逐条时用，与 compute_embedding 同源同默认）
        _emb_timeout = float(emb_cfg.get("timeout", 5))

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        from concurrent.futures import ThreadPoolExecutor

        def embed_mini_batch(batch_idx_and_items):
            batch_idx, batch_items = batch_idx_and_items
            truncated_texts = [t[:8000] for t in batch_items]
            payload = {
                "model": model,
                "input": truncated_texts,
                "encoding_format": "float",
            }
            # 整批**不重试**：同一批 token 量、同一份超时，重发多半还是同一份超时，
            # 白白多等一个 batch_timeout。一次不成直接降到逐条 —— 小请求更容易过，
            # 那条路本来就不限次数。
            if abort.stopped:
                return batch_idx, []
            _t0 = time.monotonic()
            try:
                res = requests.post(
                    f"{base_url}/embeddings",
                    headers=headers,
                    json=payload,
                    timeout=_emb_batch_timeout,
                )
                if res.status_code == 200:
                    data = res.json()
                    return batch_idx, [
                        item["embedding"]
                        for item in sorted(data["data"], key=lambda x: x["index"])
                    ]
                logger.warning(
                    "[KBEngine] embed-batch %d non-200: status=%s in %.0fms body=%s",
                    batch_idx, res.status_code, (time.monotonic() - _t0) * 1000, res.text[:200],
                )
            except Exception as exc:
                logger.warning(
                    "[KBEngine] embed-batch %d raised %s after %.0fms: %s",
                    batch_idx, type(exc).__name__, (time.monotonic() - _t0) * 1000, exc,
                )
            logger.info(
                "[KBEngine] embed-batch %d -> per-item (%d items x up to %gs each, batch timeout was %gs)",
                batch_idx, len(batch_items), _emb_timeout, _emb_batch_timeout,
            )
            return batch_idx, [self.compute_embedding(t, abort=abort) for t in batch_items]

        # ---- 按「条数上限 + 字符预算」双重切组 ----
        # 只按条数切不够：单请求 token 超过约 1.2 万会被 Gitee 判为大批量
        # （响应时间恒定 ~718ms、按大批量计费），再往上还会被静默截断——
        # 向量质量掉了却没有任何报错。
        # 实测拐点落在 11,512（小批量）~ 13,402（大批量）之间，
        # 而本库切片平均 996 字符，12 条 = 11,952 token 正好贴着线，
        # 批次里只要混进几条 1500 字的长切片就越界了。
        # 所以用字符预算硬控：11,000 字符留足余量。
        char_budget = 11000
        try:
            char_budget = int(emb_cfg.get("char_budget", 11000) or 11000)
        except (TypeError, ValueError):
            char_budget = 11000

        groups, cur, cur_chars = [], [], 0
        for t in texts:
            tlen = min(len(t), 8000)          # 与 truncated_texts 截断口径一致
            if cur and (len(cur) >= batch_size or cur_chars + tlen > char_budget):
                groups.append(cur)
                cur, cur_chars = [], 0
            cur.append(t)
            cur_chars += tlen
        if cur:
            groups.append(cur)

        results_map = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for g_idx, embs in executor.map(embed_mini_batch, enumerate(groups)):
                results_map[g_idx] = embs

        all_embs = []
        for g_idx, g in enumerate(groups):
            embs = results_map.get(g_idx)
            if not embs or len(embs) != len(g):
                embs = [[0.0] * self._dim] * len(g)
            all_embs.extend(embs)

        if len(groups) > 1:
            logger.debug(
                "[KBEngine] embed %d texts -> %d groups (%d workers), budget %d chars",
                len(texts), len(groups), max_workers, char_budget,
            )
        return all_embs

    def rerank_pairs(self, query: str, documents: list, abort=None) -> list:
        """候选精排。重试次数**不设上限**，唯一出口是 ``abort.stopped``。

        异步池传进来的 slot 没有额度，只要没人喊停就一直试，唯一的出口是池位
        不够时的 ``cancel()``。同步路径（CLI、显式工具）不传，这里补一个
        ``MAX_ATTEMPTS`` 兜底 —— 那种场景没有人会来喊停，上游真挂了必须自己收手。
        """
        if not documents:
            return []
        abort = _slot(abort)
        rerank_cfg = self.config.get("reranker", {})
        api_key = rerank_cfg.get("api_key", "")
        base_url = rerank_cfg.get(
            "base_url", "https://api.siliconflow.cn/v1/rerank"
        )
        model = rerank_cfg.get("model", "BAAI/bge-reranker-v2-m3")
        # 单次超时（秒）。2026-11-24 由硬编码 15 改为读配置，默认 5。
        # 曾有过 reranker.timeout 键但代码从未读取（2026-10-21 已删），这次是真读。
        _req_timeout = float(rerank_cfg.get("timeout", 5))

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "query": query,
            "documents": [d[:4000] for d in documents],
            "top_n": len(documents),
            "return_documents": False,
        }

        req_url = base_url if base_url.endswith("/rerank") else f"{base_url}/rerank"

        # 每次重试都要留痕：降级最终只打一句「Reranker unavailable」，
        # 分不清是连不上、超时还是 5xx —— 2026-10-25 统计 25 次降级时就是盲的。
        # 这里按 attempt 逐次记异常类型/状态码/耗时，末尾再汇总一次。
        _rt_errs = []
        for attempt in abort:
            _t0 = time.monotonic()
            try:
                status, body = self._post_rerank(
                    req_url, headers, payload, _req_timeout, abort
                )
                _dt = (time.monotonic() - _t0) * 1000
                if status == 200:
                    data = json.loads(body or "{}")
                    results = data.get("results", [])
                    if attempt > 1:
                        logger.info(
                            "[KBEngine] rerank recovered on attempt %d in %.0fms (prev errors: %s)",
                            attempt, _dt, _rt_errs,
                        )
                    return sorted(
                        results, key=lambda x: x["relevance_score"], reverse=True
                    )
                # 非 200：把状态码和响应体前 200 字记下来（大量 4xx/5xx 都死在这一行）
                _rt_errs.append(f"HTTP{status} {body[:200]}")
                logger.warning(
                    "[KBEngine] rerank attempt %d non-200: status=%s in %.0fms body=%s",
                    attempt, status, _dt, body[:200],
                )
                time.sleep(0.5)
            except Exception as exc:
                _dt = (time.monotonic() - _t0) * 1000
                # 被调用方掐断：这不是故障，是「不要了」，别再重试也别刷警告。
                if abort.cancelled:
                    logger.info(
                        "[KBEngine] rerank cancelled mid-flight after %.0fms (url=%s docs=%d)",
                        _dt, req_url, len(documents),
                    )
                    break
                _rt_errs.append(f"{type(exc).__name__}: {exc}")
                logger.warning(
                    "[KBEngine] rerank attempt %d raised %s after %.0fms: %s",
                    attempt, type(exc).__name__, _dt, exc,
                )
                time.sleep(0.5)
        _tried = len(_rt_errs)
        if abort.cancelled:
            # 「不要了」不是「拿不到」：降级是调用方主动选的，别刷 warning 误导排障。
            logger.info(
                "[KBEngine] rerank abandoned after %d attempt(s), cancelled by caller "
                "(url=%s docs=%d)",
                _tried, req_url, len(documents),
            )
            return []
        logger.warning(
            "[KBEngine] rerank gave up after %d attempt(s) (sync limit): url=%s docs=%d "
            "timeout=%gs errors=%s",
            _tried, req_url, len(documents), _req_timeout, _rt_errs,
        )
        return []

    def _post_rerank(self, url: str, headers: dict, payload: dict,
                     timeout: float, abort):
        """发一次 rerank POST，返回 ``(status, body_text)``。

        不用 ``requests``：它的连接藏在 Session 池里，外面拿不到 fd，也就没法
        从另一个线程把正在阻塞的读掐断。``http.client`` 把 ``conn.sock`` 直接
        暴露出来，这是「取消正在跑的请求」能成立的唯一前提。
        """
        parts = urlsplit(url)
        https = parts.scheme == "https"
        conn_cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = conn_cls(
            parts.hostname, parts.port or (443 if https else 80), timeout=timeout
        )
        conn.connect()
        try:
            if abort is not None:
                abort.bind(conn.sock)      # 从这一刻起，外部 cancel() 能掐断它
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn.request(
                "POST", path,
                body=json.dumps(payload).encode("utf-8"),
                headers=headers,
            )
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace")
        finally:
            if abort is not None:
                abort.unbind()             # 先解绑再关，别让 cancel 打到复用的 fd
            conn.close()

    # -------------------------------------------------------------- 写入/删除
    def add_chunks(self, chunks: list):
        if not chunks:
            return
        vectors = self._embed_or_raise(chunks)

        now = time.time()
        fts_rows, new_ids, new_vecs = [], [], []
        with self._conn() as conn:
            for i, c in enumerate(chunks):
                v = vectors[i]
                chunk_id = c.get("chunk_id") or c.get("id") or hashlib.md5(
                    f"{c.get('file_path','')}::{i}::{c.get('content','')[:50]}".encode(
                        "utf-8"
                    )
                ).hexdigest()
                heading = c.get("heading_path", "") or ""
                # 优先用切分时带来的末级小节名。回退那条只对老 chunker 的产物
                # 生效 —— 它按 " > " 反推，标题本身含 " > " 时会切错
                # （实测「（64000 > 32768）」被切成「32768）」）。
                title = c.get("title") or (
                    heading.split(" > ")[-1] if " > " in heading else heading
                )
                # 一级标题：切分时原样带出，不从 heading_path 反推
                # （标题自身含 " > " 时反推必错）。
                h1_title = c.get("h1", "") or ""
                content = c.get("content", "") or ""
                token_estimate = int(
                    c.get("char_count", len(content)) / 2
                )
                vec_blob = np.asarray(v, dtype=np.float32).tobytes()
                cur = conn.execute(
                    """
                    INSERT INTO chunks
                        (chunk_id, file_path, heading_path, title, content,
                         token_estimate, vector, updated_at, part_index, h1)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        content=excluded.content,
                        heading_path=excluded.heading_path,
                        title=excluded.title,
                        token_estimate=excluded.token_estimate,
                        vector=excluded.vector,
                        updated_at=excluded.updated_at,
                        part_index=excluded.part_index,
                        h1=excluded.h1
                    """,
                    (
                        chunk_id,
                        c.get("file_path", ""),
                        heading,
                        title,
                        content,
                        token_estimate,
                        vec_blob,
                        now,
                        int(c.get("part_index") or 0),
                        h1_title,
                    ),
                )
                row_id = cur.lastrowid
                if row_id is None or row_id == 0:
                    fetched = conn.execute(
                        "SELECT id FROM chunks WHERE chunk_id=?", (chunk_id,)
                    ).fetchone()
                    row_id = fetched[0] if fetched else None
                if row_id is None:
                    continue
                # FTS 行：先删同 id 旧行，避免 upsert 之后残留重复
                self._fts_delete(conn, [row_id])
                fts_rows.append((row_id, self._fts_tokens(f"{heading} {content}")))
                new_ids.append(int(row_id))
                new_vecs.append(v)
            if fts_rows:
                conn.executemany("INSERT INTO fts(rowid, bi) VALUES (?,?)", fts_rows)
            conn.commit()

        # 向量矩阵增量同步（已存在的 id 先剔除，避免重复）
        if new_ids:
            self._remove_vectors(new_ids)
            self._append_vectors(new_ids, new_vecs)

    # ------------------------------------------------------------ 向量缓存
    @staticmethod
    def _chunk_text(c: dict) -> str:
        """喂给 embedding 的文本，必须和 chunker 逐字一致。

        chunker.py:137 是 `f"【路径】{heading_path}\n\n{content}"`。
        历史兜底路径写的是 `f"{heading}\n{content}"`（**没有【路径】前缀**），
        同一份内容会算出不同向量：缓存命不中，语义空间也分裂。
        """
        return c.get("vector_text") or (
            f"【路径】{c.get('heading_path', '') or ''}\n\n{c.get('content', '') or ''}"
        )

    @staticmethod
    def _text_key(text: str) -> str:
        return hashlib.md5((text or "").encode("utf-8", "ignore")).hexdigest()

    def _ensure_cache_model(self):
        """embedding 模型或维度变了就作废整个向量缓存。

        不复位的话，换模型后旧向量会被当成"命中"复用，
        两套语义空间混在一个库里，检索结果会莫名其妙地漂。
        """
        emb = self.config.get("embedding", {})
        cur = f"{emb.get('model', '')}|{self._dim}"
        with self._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kb_meta ("
                "key TEXT PRIMARY KEY, value TEXT, updated_at REAL)"
            )
            row = conn.execute(
                "SELECT value FROM kb_meta WHERE key='cache_model'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO kb_meta(key,value,updated_at) VALUES('cache_model',?,?)",
                    (cur, time.time()),
                )
            elif row[0] != cur:
                logger.warning(
                    "[KBEngine] embedding model changed %r -> %r, invalidating vector cache",
                    row[0], cur,
                )
                conn.execute("UPDATE chunks SET text_hash = NULL")
                conn.execute(
                    "UPDATE kb_meta SET value=?, updated_at=? WHERE key='cache_model'",
                    (cur, time.time()),
                )

    def _lookup_cached_vectors(self, keys):
        """按 text_hash 批量取已算好的向量。"""
        out = {}
        uniq = list({k for k in keys if k})
        if not uniq:
            return out
        with self._conn() as conn:
            for i in range(0, len(uniq), 400):
                part = uniq[i:i + 400]
                ph = ",".join("?" * len(part))
                for k, blob in conn.execute(
                    f"SELECT text_hash, vector FROM chunks WHERE text_hash IN ({ph})",
                    part,
                ):
                    if blob and len(blob) == self._dim * 4:
                        out[k] = blob
        return out

    def _embed_chunks(self, chunks):
        """带缓存的 embedding：命中复用旧向量，只对 miss 的调上游。

        返回 (vectors, hits, misses)。

        为什么值得：改一个文件的尾部时，前面所有切片的内容没变，
        以前整文件 6 片全重算；现在只算真正变了的那 1~2 片。
        双根 reflections 那种跨文件重复内容也能直接命中。
        """
        if not chunks:
            return [], []
        texts = [self._chunk_text(c) for c in chunks]
        keys = [self._text_key(t) for t in texts]
        cache = self._lookup_cached_vectors(keys)

        result = [None] * len(texts)
        miss_i, miss_t = [], []
        for i, (k, t) in enumerate(zip(keys, texts)):
            blob = cache.get(k)
            if blob is not None:
                result[i] = np.frombuffer(blob, dtype=np.float32)
            else:
                miss_i.append(i)
                miss_t.append(t)

        if miss_t:
            fresh = self._embed_texts_or_raise(miss_t)
            for i, v in zip(miss_i, fresh):
                result[i] = v
        hit_flags = [r is not None and i not in set(miss_i) for i, r in enumerate(result)]
        # 更直接的写法：先建 miss 集合再判定
        miss_set = set(miss_i)
        hit_flags = [i not in miss_set for i in range(len(texts))]
        return result, hit_flags

    def _embed_texts_or_raise(self, texts):
        """算 embedding，任何一条不合法就抛。

        以前失败会静默写 `[0.0]*dim`：归一化后仍是零，`mat @ qv` 恒为 0，
        这条切片永远不会被向量路召回，只靠 FTS 兜着，而且没人知道它坏了。
        fail loud 比静默降级好——调用方会记日志并在下次 sync 重试。
        """
        if not texts:
            return []
        vectors = self.compute_embeddings_batch(texts)

        # 校验不能写 `not v`：v 若是 numpy.ndarray，`bool(array)` 对多元素数组
        # 会抛 "truth value of an array is ambiguous"。上游现在返回 list，
        # 但任何一处换成 ndarray 就会把整条写入链炸掉。用 np.any 统一处理。
        bad = []
        for i, v in enumerate(vectors):
            if v is None:
                bad.append(i)
                continue
            try:
                if len(v) != self._dim:
                    bad.append(i)
                    continue
                if not np.any(v):
                    bad.append(i)
            except (TypeError, ValueError):
                bad.append(i)

        if bad:
            raise RuntimeError(
                f"embedding failed for {len(bad)}/{len(texts)} texts "
                f"(indexes {bad[:5]}{'...' if len(bad) > 5 else ''}); "
                f"refusing to write zero vectors"
            )
        return vectors

    def _embed_or_raise(self, chunks):
        """兼容旧调用：chunks -> vectors（走缓存）。"""
        vectors, _hit_flags = self._embed_chunks(chunks)
        return vectors

    # ------------------------------------------------------------ 同步状态
    def get_file_record(self, file_path: str):
        """返回 (file_hash, mtime, chunk_count) 或 None。"""
        with self._conn() as conn:
            return conn.execute(
                "SELECT file_hash, mtime, chunk_count FROM file_records WHERE file_path = ?",
                (file_path,),
            ).fetchone()

    def set_file_record(self, file_path, file_hash, mtime, chunk_count):
        """记录「这个文件被索引成了几块」，顺带按内容哈希推进时间。

        推进规则见 `_FILE_RECORD_UPSERT`：**hash 没变就不动 `last_changed`**。
        这条函数同时被 `watcher` 的「解析不出正文 → 清空索引」路径调用，
        那里 hash 通常是新的，所以照样会推进。
        """
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                _FILE_RECORD_UPSERT,
                (file_path, file_hash, mtime, chunk_count, now, now, now),
            )

    def delete_file_record(self, file_path: str):
        with self._conn() as conn:
            conn.execute("DELETE FROM file_records WHERE file_path = ?", (file_path,))

    def get_all_indexed_paths(self) -> set:
        with self._conn() as conn:
            return {
                r[0] for r in conn.execute("SELECT file_path FROM file_records")
            }

    def _write_chunks_tx(self, file_path, chunks, vectors, file_hash=None, mtime=None):
        """把「已算好向量」的切片原子写入：单事务删旧+写新+更新 file_records。

        拆出来是为了让 batch 路径能复用：embedding 批量算一次，
        写库仍按文件逐个走事务，既拿到并发也保住原子性。
        """
        now = time.time()
        fts_rows, new_ids, new_vecs = [], [], []
        # heading_path → 该节各片的 text_hash（按写入顺序）。循环后聚合成
        # 一个复合指纹写进 chunk_times；同一节被切成几片也只留一行时间。
        per_head = {}
        with self._conn() as conn:
            old_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM chunks WHERE file_path = ?", (file_path,)
                )
            ]
            if old_ids:
                self._fts_delete(conn, old_ids)
                conn.execute("DELETE FROM chunks WHERE file_path = ?", (file_path,))

            for i, c in enumerate(chunks):
                v = vectors[i]
                chunk_id = c.get("chunk_id") or c.get("id") or hashlib.md5(
                    f"{file_path}::{i}::{c.get('content', '')[:50]}".encode("utf-8")
                ).hexdigest()
                heading = c.get("heading_path", "") or ""
                # 优先用切分时带来的末级小节名。回退那条只对老 chunker 的产物
                # 生效 —— 它按 " > " 反推，标题本身含 " > " 时会切错
                # （实测「（64000 > 32768）」被切成「32768）」）。
                title = c.get("title") or (
                    heading.split(" > ")[-1] if " > " in heading else heading
                )
                # 一级标题：切分时原样带出，不从 heading_path 反推
                # （标题自身含 " > " 时反推必错）。
                h1_title = c.get("h1", "") or ""
                content = c.get("content", "") or ""
                token_estimate = int(c.get("char_count", len(content)) / 2)
                text_hash = self._text_key(self._chunk_text(c))
                cur = conn.execute(
                    """
                    INSERT INTO chunks
                        (chunk_id, file_path, heading_path, title, content,
                         token_estimate, vector, updated_at, text_hash, part_index, h1)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        file_path=excluded.file_path,
                        content=excluded.content,
                        heading_path=excluded.heading_path,
                        title=excluded.title,
                        token_estimate=excluded.token_estimate,
                        vector=excluded.vector,
                        updated_at=excluded.updated_at,
                        text_hash=excluded.text_hash,
                        part_index=excluded.part_index,
                        h1=excluded.h1
                    """,
                    (
                        chunk_id, file_path, heading, title, content,
                        token_estimate, np.asarray(v, dtype=np.float32).tobytes(), now,
                        text_hash, int(c.get("part_index") or 0), h1_title,
                    ),
                )
                row_id = cur.lastrowid
                if not row_id:
                    fetched = conn.execute(
                        "SELECT id FROM chunks WHERE chunk_id=?", (chunk_id,)
                    ).fetchone()
                    row_id = fetched[0] if fetched else None
                if row_id is None:
                    continue
                self._fts_delete(conn, [row_id])
                fts_rows.append((row_id, self._fts_tokens(f"{heading} {content}")))
                new_ids.append(int(row_id))
                new_vecs.append(v)
                per_head.setdefault(heading, []).append(text_hash)

            if fts_rows:
                conn.executemany("INSERT INTO fts(rowid, bi) VALUES (?,?)", fts_rows)

            # 同步状态和切片写在同一事务 —— 要么全成，要么全不成。
            if file_hash is not None:
                conn.execute(
                    _FILE_RECORD_UPSERT,
                    (file_path, file_hash, mtime or now, len(chunks), now, now, now),
                )

            # 块级时间：按 heading_path 聚合，同节多片拼成一个指纹。
            # 与 chunks 同事务 —— 块的增删和它的时间记录不能分开提交，
            # 否则中断会留下「块有了但时间没记」或反过来。
            if per_head:
                cur_heads = {}
                for _h, _hs in per_head.items():
                    cur_heads[_h] = _section_fingerprint(_hs)
                    conn.execute(
                        _CHUNK_TIME_UPSERT,
                        (file_path, _h, cur_heads[_h], now, now),
                    )
                # 这一节被删掉了（文件重切后这节没有了）→ 时间记录一起走
                _ph = ",".join("?" * len(cur_heads))
                conn.execute(
                    f"DELETE FROM chunk_times WHERE file_path=? "
                    f"AND heading_path NOT IN ({_ph})",
                    (file_path, *cur_heads.keys()),
                )
            else:
                conn.execute(
                    "DELETE FROM chunk_times WHERE file_path=?", (file_path,)
                )
        # with 退出即提交；异常自动 rollback，旧数据原样保留

        self._remove_vectors(old_ids)
        if new_ids:
            self._append_vectors(new_ids, new_vecs)
        return {
            "ok": True,
            "chunks": len(chunks),
            "deleted": len(old_ids),
            "inserted": len(new_ids),
        }

    def replace_file_chunks(self, file_path: str, chunks: list, file_hash=None, mtime=None) -> dict:
        """原子替换一个源文件的全部切片：算向量 → 单事务删旧写新。

        为什么需要这个
        --------------
        以前 `delete_by_file_path()` 和 `add_chunks()` 各自提交事务，中间 add 失败
        （embedding API 挂、网络抖动）时旧数据已删掉，文件从库里整个消失，
        直到下次 full_scan 才发现。实测确认过这个丢数据窗口。

        顺序：
          1. 事务外先算 embedding（网络调用不能持锁，否则整个库的写被堵住）
          2. 任一条失败 → 直接抛，**旧数据完好无损**
          3. 单事务内 DELETE 旧 + INSERT 新 + 更新 file_records，异常自动回滚
          4. 提交成功后才动内存向量库
        """
        vectors, hit_flags = self._embed_chunks(chunks)
        result = self._write_chunks_tx(file_path, chunks, vectors, file_hash, mtime)
        result["cache_hits"] = sum(1 for h in hit_flags if h)
        result["cache_misses"] = len(hit_flags) - result["cache_hits"]
        return result

    def replace_files_batch(self, entries: list) -> list:
        """批量替换多个文件：向量一次算完，再逐文件原子写库。

        entries: [{"file_path", "chunks", "file_hash", "mtime"}, ...]

        为什么要批量
        ------------
        `compute_embeddings_batch` 内部用 ThreadPoolExecutor(max_workers=8) 并发，
        但 watcher 是**逐文件**调用的，每个文件只有 5~20 条切片、按 batch_size=12
        拆成 1~2 个请求，并发度被文件边界卡死在一个文件里。
        full_scan 时 1 万个文件就是 1 万轮「等 2 个请求」。

        攒成一批后：请求总数不变，但并发度真正跑满，耗时从
        「文件数 × 每文件轮次」降到「总切片数 / batch_size / 并发数」。

        若任一批次 embedding 失败，该批次所有文件都不写——旧数据全部保留。
        """
        if not entries:
            return []
        flat, spans = [], []
        for e in entries:
            a = len(flat)
            flat.extend(e.get("chunks") or [])
            spans.append((a, len(flat)))

        # 一次大批量，内部并发；重复内容直接复用旧向量不往上发
        vectors, hit_flags = self._embed_chunks(flat)
        hits = sum(1 for h in hit_flags if h)
        if hits:
            print(
                f"[KBEngine] vector cache: {hits}/{len(flat)} chunks reused, "
                f"{len(flat)-hits} freshly embedded"
            )

        results = []
        for e, (a, b) in zip(entries, spans):
            try:
                r = self._write_chunks_tx(
                    e["file_path"], e.get("chunks") or [], vectors[a:b],
                    e.get("file_hash"), e.get("mtime"),
                )
                r["file_path"] = e["file_path"]
                span_flags = hit_flags[a:b]
                r["cache_hits"] = sum(1 for h in span_flags if h)
                r["cache_misses"] = len(span_flags) - r["cache_hits"]
                results.append(r)
            except Exception as ex:
                logger.warning(
                    "[KBEngine] batch write failed for %s: %s", e.get("file_path"), ex
                )
                results.append({
                    "ok": False, "file_path": e.get("file_path"), "error": str(ex)
                })
        return results

    def delete_by_file_path(self, file_path: str) -> bool:
        """删除指定源文件的全部切片。

        必须把失败暴露出来：此前的 ``except Exception: pass`` 会让删除失败静默通过，
        watcher 接着 ``add_chunks`` 追加新切片，结果是同一文件在库中多份并存
        （实测曾出现 50 行同 id 重复行）。
        """
        try:
            with self._conn() as conn:
                ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM chunks WHERE file_path = ?", (file_path,)
                    )
                ]
                if ids:
                    self._fts_delete(conn, ids)
                    conn.execute("DELETE FROM chunks WHERE file_path = ?", (file_path,))
                # 块级时间跟着走：文件没了还留着它的分节时间，读侧会把
                # 「已删除的节」当成有效块参与求交。
                conn.execute(
                    "DELETE FROM chunk_times WHERE file_path = ?", (file_path,)
                )
                conn.commit()
            self._remove_vectors(ids)
            return True
        except Exception as e:
            logger.warning(
                "[KBEngine] delete_by_file_path failed for %s: %s", file_path, e
            )
            return False

    # ------------------------------------------------------------------ 检索
    def _row_to_item(self, row):
        (_, chunk_id, fpath, heading, title, content,
         tok, updated, part_index, h1) = row
        return {
            "id": str(chunk_id),
            "chunk_id": chunk_id,
            "file_path": fpath,
            "heading_path": heading,
            "title": title,
            "content": content,
            "token_estimate": tok,
            "updated_at": updated,
            # 同一节被切成多片时的序号（1 起），整节一块为 0。
            # 老数据没有这个信息，一律 0 —— 不用「在标题里找 Part」去反推。
            "part_index": int(part_index or 0),
            # 一级标题：新数据由 chunker 带出；老数据为空，下游回退反推。
            "h1": h1 or "",
        }

    def search(
        self,
        query: str,
        limit: int = 30,
        rerank_top_n=None,
        use_reranker=None,
        rank_by=None,
        abort=None,
    ) -> list:
        if not query or not query.strip():
            return []
        _t0 = time.perf_counter()
        # 分段计时：三个 return 点都从 _finish 走，否则「快」和「空」在日志里分不开。
        # 在此之前 retrieve summary 只有 cand/kept/dropped，一个毫秒数都没有，
        # 「异步省了多少」只能靠 submit→INJECT 的时间差猜，而那段里混着工具执行与模型生成。
        # 现在能直接看出瓶颈是 embedding、FTS 还是 rerank（rerank 超时会顶到 15s+）。
        _phase = {"emb": 0.0, "vec": 0.0, "fts": 0.0, "rr": 0.0}

        def _finish(items, fused=None):
            # 注意 `vec` 的计时起点在 embedding 之前，所以 **emb ⊂ vec**：
            #   total ≈ vec + fts + rerank，别再单独加 emb（会重复算一次）。
            logger.info(
                "[KBEngine] search n=%d total=%.0fms | emb=%.0f vec=%.0f(含emb) fts=%.0f rerank=%.0f "
                "| fused=%s | q=%s",
                len(items), (time.perf_counter() - _t0) * 1000,
                _phase["emb"], _phase["vec"], _phase["fts"], _phase["rr"],
                "-" if fused is None else fused,
                " ".join(str(q_clean).split())[:60],
            )
            return items

        q_clean = query.strip()
        retrieval_cfg = self.config["retrieval"]
        vector_limit = max(1, int(limit or retrieval_cfg["candidate_limit"]))
        fts_limit = max(1, int(retrieval_cfg["fts_candidate_limit"]))
        if rerank_top_n is None:
            rerank_top_n = retrieval_cfg["rerank_top_n"]
        rerank_top_n = max(1, int(rerank_top_n))
        rrf_k = max(1, int(retrieval_cfg["rrf_k"]))

        candidates_map = {}

        def add_ranked(items, source):
            for rank, result in enumerate(items, start=1):
                if not isinstance(result, dict):
                    continue
                cid = result.get("id") or result.get("heading_path")
                if not cid:
                    continue
                cid = str(cid)
                item = candidates_map.get(cid)
                if item is None:
                    item = result.copy()
                    item["_vector_rank"] = None
                    item["_fts_rank"] = None
                    item["rrf_score"] = 0.0
                    candidates_map[cid] = item
                item[f"_{source}_rank"] = rank
                item["rrf_score"] += 1.0 / (rrf_k + rank)
        # ---- 向量路：内存矩阵暴力余弦
        _t_vec = time.perf_counter()
        try:
            _t_emb = time.perf_counter()
            q_vec = self.compute_embedding(q_clean, abort=abort)
            _phase["emb"] = (time.perf_counter() - _t_emb) * 1000
            if q_vec:
                vs = self._ensure_vectors()
                if vs.stats()["size"] > 0:
                    qv = np.asarray(q_vec, dtype=np.float32)
                    nv = np.linalg.norm(qv)
                    if nv > 0:
                        qv = qv / nv
                    hit_ids_arr, _scores = vs.search(qv, vector_limit)
                    hit_ids = [int(x) for x in hit_ids_arr]
                    with self._conn() as conn:
                        ph = ",".join("?" * len(hit_ids))
                        rows = {
                            r[0]: r
                            for r in conn.execute(
                                f"SELECT id, chunk_id, file_path, heading_path, title, content, token_estimate, updated_at, part_index, h1 FROM chunks WHERE id IN ({ph})",
                                hit_ids,
                            )
                        }
                    ordered = [
                        self._row_to_item(rows[i]) for i in hit_ids if i in rows
                    ]
                    add_ranked(ordered, "vector")
        except Exception as e:
            logger.warning("[KBEngine] Vector search error: %s", e)
        finally:
            _phase["vec"] = (time.perf_counter() - _t_vec) * 1000

        # ---- FTS 路：BM25 词或（OR + ORDER BY rank），无命中才收窄 token 重试
        # 不再预处理 q_clean：_fts_tokens 的正则本来就把 ｜|# 之类当分隔符，
        # 而旧写法连 _ / \ 也换成空格，会把 api_content、bpf_redirect_peer
        # 这类专名打散，跟索引侧的整词切法对不上（静默失配，不报错）。
        #
        # 2026-10-28 重构：主路径由「全 AND」改为「OR + 排序器加权」。
        # fts5 的 ORDER BY rank 就是 bm25()，「命中词多」天然排在「命中词少」
        # 前面，加权是排序器自带的；旧的全 AND 写法把这个能力废掉了，退化成
        # 精确匹配，缺一个 token 就整条淘汰。实测 GT 命中 3/6 → 5/6。
        _t_fts = time.perf_counter()
        if q_clean:
            try:
                expr = self._build_fts_expr(q_clean)
                hit_ids = []
                if expr:
                    with self._conn() as conn:
                        try:
                            hit_ids = [
                                r[0]
                                for r in conn.execute(
                                    "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?",
                                    (expr, fts_limit),
                                )
                            ]
                        except sqlite3.OperationalError:
                            hit_ids = []
                        # 兜底：token 过多导致整条 OR 都 0 命中时，只取靠前的
                        # 几个 token 再试一次。命中数恒为 0 才走这里，正常
                        # 查询不会触发。
                        if not hit_ids:
                            terms = self._fts_tokens(q_clean).split()
                            if len(terms) > self._FTS_OR_FALLBACK_COUNT:
                                fallback = " OR ".join(
                                    f'"{t}"'
                                    for t in terms[: self._FTS_OR_FALLBACK_COUNT]
                                )
                                hit_ids = [
                                    r[0]
                                    for r in conn.execute(
                                        "SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?",
                                        (fallback, fts_limit),
                                    )
                                ]
                if hit_ids:
                    with self._conn() as conn:
                        ph = ",".join("?" * len(hit_ids))
                        rows = {
                            r[0]: r
                            for r in conn.execute(
                                f"SELECT id, chunk_id, file_path, heading_path, title, content, token_estimate, updated_at, part_index, h1 FROM chunks WHERE id IN ({ph})",
                                hit_ids,
                            )
                        }
                    add_ranked(
                        [self._row_to_item(rows[i]) for i in hit_ids if i in rows],
                        "fts",
                    )
            except Exception as e:
                logger.debug("[KBEngine] FTS search skipped: %s", e)
        _phase["fts"] = (time.perf_counter() - _t_fts) * 1000

        fused_candidates = sorted(
            candidates_map.values(),
            key=lambda item: float(item.get("rrf_score", 0.0)),
            reverse=True,
        )
        # 同一结果集内按内容折叠完全重复的切片（双根镜像会产生同文两份）
        seen_content = set()
        deduped_candidates = []
        for item in fused_candidates:
            content_key = " ".join(str(item.get("content", "")).split())
            if content_key and content_key in seen_content:
                continue
            if content_key:
                seen_content.add(content_key)
            deduped_candidates.append(item)
        fused_candidates = deduped_candidates
        if not fused_candidates:
            return _finish([], 0)

        # RRF 后再交给 Cross-Encoder Reranker 精排。
        if use_reranker is None:
            use_reranker = bool(retrieval_cfg["use_reranker"])
        rerank_results = []
        if use_reranker:
            # 卡重排免费线：小批量免费按候选条数(<=25)判，
            # 送入 reranker 的文档数必须 <= 该值，否则整单按大批量计费。
            _rr_cap = max(1, int(retrieval_cfg["reranker_max_candidates"]))
            _rr_pool = fused_candidates[:_rr_cap]
            docs_to_rerank = [
                f"{c.get('heading_path', '')}\n{c.get('content', '')}" for c in _rr_pool
            ]
            _t_rr = time.perf_counter()
            rerank_results = self.rerank_pairs(
                q_clean, docs_to_rerank, abort=abort
            )
            _phase["rr"] = (time.perf_counter() - _t_rr) * 1000
        else:
            logger.info(
                "[KBEngine] Reranker disabled (use_reranker=false); returning RRF order, q=%s",
                " ".join(str(q_clean).split())[:80],
            )

        try:
            _all_scores = sorted(
                (
                    float(r.get("relevance_score"))
                    for r in (rerank_results or [])
                    if isinstance(r, dict) and r.get("relevance_score") is not None
                ),
                reverse=True,
            )
        except (TypeError, ValueError):
            _all_scores = []
        logger.info(
            "[KBEngine] rerank: fused=%d reranked=%d returned=%d | top scores=%s | q=%s",
            len(fused_candidates),
            len(_all_scores),
            min(int(rerank_top_n), len(_all_scores)),
            [round(s, 4) for s in _all_scores[:10]],
            " ".join(str(q_clean).split())[:80],
        )

        final_list = []
        if rerank_results:
            # 重排分只做「去噪闸门」，不再决定名次（2026-10-21 起默认 rank_by=rrf）。
            # 依据：Qwen3-Reranker 在同主题候选池上分数饱和 —— 实测 6 个场景里
            # 25 张候选平均 12.2 张 >= 0.99，分差落到 1e-5 噪声级，排序等于随机。
            # 同批场景 A/B：重排序命中第 1 名 4/6、平均位次 1.33；RRF 序 6/6、位次 1.00。
            # 故排序键交给 RRF（梯度干净），rerank_score 只供下游做阈值过滤。
            score_by_idx = {}
            for result in rerank_results:
                try:
                    idx = int(result.get("index"))
                    score = float(result.get("relevance_score"))
                except (TypeError, ValueError, AttributeError):
                    continue
                if 0 <= idx < len(fused_candidates):
                    score_by_idx[idx] = score
            _rank_by = str(
                rank_by if rank_by is not None else retrieval_cfg["rank_by"]
            ).lower()
            # 混合排序分界：rerank >= 此值的视为「饱和区」，交给 RRF 排；
            # 低于此值的视为「有梯度区」，按 rerank 分排。
            # 依据（2026-11-01 实测 6 条 query × 25 候选）：
            #   >=0.9 段 rerank 跨度仅 0.08~0.09（全挤在 1.0 附近，6 条候选 6 个不同值
            #   但差异在 1e-3 量级），同段 rrf 跨度 0.030→0.014 且唯一值 6/6；
            #   <0.9  段 rerank 跨度 0.55~0.88（真梯度），同段 rrf 退化（13/19 唯一值）。
            # 即两段各自的「有区分度信号」正好相反，故分段取键。
            _hybrid_t = float(retrieval_cfg["hybrid_rank_threshold"])

            def _hybrid_key(i):
                _sc = score_by_idx[i]
                if _sc >= _hybrid_t:
                    # 饱和区：先按段（0），段内按 rrf 降序（取负做升序）
                    return (0, -float(fused_candidates[i].get("rrf_score", 0.0)), 0.0)
                # 有梯度区：段 1，段内按 rerank 降序
                return (1, 0.0, -_sc)

            if score_by_idx:
                if _rank_by == "hybrid":
                    ordered_idx = sorted(score_by_idx.keys(), key=_hybrid_key)
                elif _rank_by == "rrf":
                    ordered_idx = sorted(
                        score_by_idx.keys(),
                        key=lambda i: float(fused_candidates[i].get("rrf_score", 0.0)),
                        reverse=True,
                    )
                else:
                    ordered_idx = sorted(
                        score_by_idx.keys(),
                        key=lambda i: score_by_idx[i],
                        reverse=True,
                    )
                for idx in ordered_idx[:rerank_top_n]:
                    item = fused_candidates[idx].copy()
                    item["rerank_score"] = score_by_idx[idx]
                    item["retrieval_score"] = score_by_idx[idx]
                    item["score_source"] = "reranker"
                    final_list.append(item)
                if final_list:
                    return _finish(final_list, len(fused_candidates))

        # Reranker 超时、返回空数组或返回坏索引时，保留 RRF 结果。
        # 不能让缺失 rerank_score 被下游当成 0 分，从而全量丢失召回。
        for item in fused_candidates[:rerank_top_n]:
            fallback = item.copy()
            fallback["retrieval_score"] = float(fallback.get("rrf_score", 0.0))
            fallback["score_source"] = "rrf_fallback"
            final_list.append(fallback)
        if use_reranker:
            logger.warning(
                "[KBEngine] Reranker unavailable or invalid; using RRF fallback for %d result(s)",
                len(final_list),
            )
        return _finish(final_list, len(fused_candidates))

    # ------------------------------------------------------------------ 维护
    def reconcile_and_prune_dead_files(self) -> int:
        """检查并清理在磁盘上已不存在的孤岛源文件切片"""
        try:
            with self._conn() as conn:
                paths = [
                    r[0] for r in conn.execute("SELECT DISTINCT file_path FROM chunks")
                ]
                dead = [p for p in paths if p and not os.path.exists(p)]
                if not dead:
                    return 0
                total = 0
                for p in dead:
                    ids = [
                        r[0]
                        for r in conn.execute(
                            "SELECT id FROM chunks WHERE file_path = ?", (p,)
                        )
                    ]
                    if ids:
                        self._fts_delete(conn, ids)
                        conn.execute("DELETE FROM chunks WHERE file_path = ?", (p,))
                        conn.execute("DELETE FROM file_records WHERE file_path = ?", (p,))
                        conn.execute("DELETE FROM chunk_times WHERE file_path = ?", (p,))
                        total += len(ids)
                conn.commit()
            logger.info("[KBEngine] pruned %d chunks from dead source files", total)
            return total
        except Exception as e:
            logger.warning("[KBEngine] reconcile_and_prune_dead_files error: %s", e)
            return 0

    def _vacuum_if_fragmented(self, min_free_pages: int = 5000) -> dict:
        """freelist 攒够才 VACUUM，否则跳过。

        为什么不能无条件跑：VACUUM 要整库复制一份，
        峰值占用 = 库大小 × 2（840MB 库就要 1.7GB 临时空间），
        而且全程独占写锁，运行中会把 watcher 的写入全部堵住。

        但也不能不跑：加列、批量回填这类操作会留下大量页空洞。
        实测一次 text_hash 回填（6.2 万行 × 2 遍 UPDATE）产生 112MB 空洞，
        VACUUM 后才还给文件系统。日常增删是「删行+插行」，
        空间会被 freelist 复用，不产生长期碎片（长期观察 freelist 仅 270 页 / 1.1MB）。

        判据只看 freelist_count —— 文件大小会骗人：
        数据删掉后文件不会缩小，但空间已经在 freelist 里可复用，
        这种情况 VACUUM 只换来一次全库重写，没有任何收益。
        """
        out = {"vacuumed": False, "freelist_pages": 0, "freelist_mb": 0.0}
        try:
            with self._conn() as conn:
                ps = conn.execute("PRAGMA page_size").fetchone()[0]
                fl = conn.execute("PRAGMA freelist_count").fetchone()[0]
            out["freelist_pages"] = fl
            out["freelist_mb"] = round(fl * ps / 1024 / 1024, 1)
            if fl < min_free_pages:
                return out

            # VACUUM 不能在事务里执行，用独立 autocommit 连接
            t0 = time.time()
            raw = sqlite3.connect(self.kb_path, timeout=600)
            try:
                raw.isolation_level = None
                raw.execute("VACUUM")
                # ⚠️ WAL 模式下 VACUUM 是把所有重写页打进 WAL 实现的，
                # 跑完 WAL 会膨胀到接近主库大小（实测 840MB 库 → WAL 846MB），
                # 不立刻 checkpoint 就等于白腾了空间：主文件小了 5MB，
                # WAL 却多了 846MB。必须截断。
                raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                raw.close()
            with self._conn() as conn:
                ps = conn.execute("PRAGMA page_size").fetchone()[0]
                after = conn.execute("PRAGMA freelist_count").fetchone()[0]
                pc = conn.execute("PRAGMA page_count").fetchone()[0]
            wal_bytes = 0
            wal_path = self.kb_path + "-wal"
            try:
                if os.path.exists(wal_path):
                    wal_bytes = os.path.getsize(wal_path)
            except OSError:
                pass
            out.update({
                "vacuumed": True,
                "reclaimed_mb": round((fl - after) * ps / 1024 / 1024, 1),
                "file_mb": round(pc * ps / 1024 / 1024, 0),
                "wal_mb_after_checkpoint": round(wal_bytes / 1024 / 1024, 1),
                "seconds": round(time.time() - t0, 1),
            })
            logger.info(
                "[KBEngine] VACUUM done: freelist %d -> %d pages, reclaimed %.1f MB "
                "in %.1fs (file %.0f MB, wal %.1f MB after truncate)",
                fl, after, out["reclaimed_mb"], out["seconds"],
                out["file_mb"], out["wal_mb_after_checkpoint"],
            )
        except Exception as ex:
            out["error"] = str(ex)
            logger.warning("[KBEngine] VACUUM skipped: %s", ex)
        return out

    def optimize_table(self, older_than_days: int = 1) -> dict:
        """SQLite 侧「维护」：清理死文件切片 + PRAGMA optimize。

        LanceDB 时代这里跑 compaction/prune/index，SQLite 不需要重建索引，
        写入即索引，所以只剩清孤儿和统计信息刷新。
        """
        stats = {
            "compacted": False,
            "indices_optimized": False,
            "cleaned": False,
            "pruned_dead_files": 0,
            "pruned_orphan_fts": 0,
            "rows": 0,
            "error": None,
        }
        try:
            stats["pruned_dead_files"] = self.reconcile_and_prune_dead_files()
            # fts 孤儿：触发器管新数据，这里清历史残骸与外部直改的漏网
            stats["pruned_orphan_fts"] = self._prune_orphan_fts()
            # tombstone 攒够了在这里一次性收拾（阈值在 compact 内部，碎压实直接退出）
            if getattr(self, "_vs", None) is not None and self._vs.loaded:
                freed = self._vs_compact_if_needed()
                if freed:
                    stats["vector_compacted"] = freed
            with self._conn() as conn:
                conn.execute("PRAGMA optimize")
                conn.execute("INSERT INTO fts(fts) VALUES('optimize')")
                conn.commit()
                stats["rows"] = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            stats["indices_optimized"] = True
            # 碎片攒够才整库重写；顺便回收批量回填/加列留下的页空洞
            stats["vacuum"] = self._vacuum_if_fragmented()
            stats["cleaned"] = True
            logger.info("[KBEngine] optimize() completed: %s", stats)
        except Exception as e:
            stats["error"] = str(e)
            logger.warning("[KBEngine] optimize_table warning: %s", e)
        return stats
