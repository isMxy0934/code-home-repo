"""Markdown 是主存储。SQLite 只索引变更文件，丢失或损坏时从主存储恢复。"""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .core import (ROOT, FOLDERS, Error, encode, publish, read, require, safe,
                   without_private)


def render(doc):
    meta = {k: v for k, v in doc.items() if k != "body"}
    return "---\n" + encode(meta) + "\n---\n" + doc.get("body", "") + "\n"


def parse(content, folder, stem):
    header, sep, body = content.partition("\n---\n")
    require(sep and header.startswith("---\n"), "缺少 Markdown 结构头。", "INVALID_DATA")
    data = json.loads(header[4:])
    require(isinstance(data, dict) and data.get("schema") == 1 and data.get("id") == stem
            and data.get("kind") == folder and type(data.get("rev")) is int
            and all(k in data for k in ("title", "status", "repos", "updated", "links")),
            "记录版本、路径或字段错误。", "INVALID_DATA")
    return dict(data, body=body.removesuffix("\n"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS source(path TEXT PRIMARY KEY, stamp TEXT);
CREATE TABLE IF NOT EXISTS docs(
  uid TEXT PRIMARY KEY, id TEXT, path TEXT, kind TEXT, status TEXT, updated TEXT, data TEXT
);
CREATE INDEX IF NOT EXISTS doc_id ON docs(id);
CREATE INDEX IF NOT EXISTS doc_path ON docs(path);
CREATE INDEX IF NOT EXISTS doc_list ON docs(kind,status,updated);
CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT, PRIMARY KEY(src,dst));
CREATE INDEX IF NOT EXISTS incoming ON edges(dst);
CREATE TABLE IF NOT EXISTS requests(key TEXT PRIMARY KEY, hash TEXT, uid TEXT);
CREATE INDEX IF NOT EXISTS req_uid ON requests(uid);
"""


class Store:
    def __init__(self, work, repos, db, warnings):
        self.live_gates = set()
        self.work = work
        self.home = ROOT / "work" / work["name"]
        self.repos = repos
        self.db = db
        self.warnings = warnings
        self.fts = True
        db.executescript(SCHEMA)
        try:
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS ft USING fts5(uid UNINDEXED, body, tokenize='trigram')")
        except sqlite3.OperationalError as e:
            if "tokenizer" not in str(e) and "module" not in str(e):
                raise
            self.fts = False
            warnings.append("本机缺少 FTS5 trigram，使用数据库子串查询。")
        self.refresh()

    def sources(self):
        for kind, folder in FOLDERS.items():
            parent = safe(self.home / folder)
            if not parent.exists():
                continue
            for path in parent.glob("*.md"):
                yield path, kind

    def refresh(self):
        pending = dict(self.db.execute("SELECT path,stamp FROM source"))
        changes = {}
        for path, kind in self.sources():
            name = str(path.relative_to(ROOT))
            st = path.lstat()
            stamp = f"{st.st_ino}:{st.st_ctime_ns}:{st.st_mtime_ns}:{st.st_size}"
            if pending.pop(name, None) != stamp:
                changes[name] = (stamp, kind)
        with self.db:
            for name in [*pending, *changes]:
                self.remove(name)
            for name, (stamp, kind) in changes.items():
                self.db.execute("INSERT INTO source VALUES (?,?)", (name, stamp))
                path = safe(ROOT / name)
                self.insert(name, parse(read(path), kind, path.stem))

    def remove(self, name):
        for (uid,) in self.db.execute("SELECT uid FROM docs WHERE path=?", (name,)):
            self.db.execute("DELETE FROM edges WHERE src=?", (uid,))
            self.db.execute("DELETE FROM requests WHERE uid=?", (uid,))
            if self.fts:
                self.db.execute("DELETE FROM ft WHERE uid=?", (uid,))
        self.db.execute("DELETE FROM docs WHERE path=?", (name,))
        self.db.execute("DELETE FROM source WHERE path=?", (name,))

    def insert(self, name, doc):
        uid = doc["id"]
        data = encode(doc)
        self.db.execute("INSERT INTO docs VALUES (?,?,?,?,?,?,?)",
                        (uid, doc["id"], name, doc["kind"], doc["status"], doc["updated"], data))
        for ref in doc["links"]:
            self.db.execute("INSERT OR IGNORE INTO edges VALUES (?,?)", (uid, ref.split("@")[0]))
        for key, fp in doc.get("_requests", {}).items():
            self.db.execute("INSERT INTO requests VALUES (?,?,?)", (key, fp, uid))
        if self.fts:
            self.db.execute("INSERT INTO ft VALUES (?,?)", (uid, self.searchable(doc)))

    @staticmethod
    def searchable(doc):
        visible = without_private(doc)
        return "\n".join([visible.pop("id"), visible.pop("title"), visible.pop("body", ""), encode(visible)])

    def replay(self, key, fingerprint):
        row = self.db.execute("SELECT hash,uid FROM requests WHERE key=?", (key,)).fetchone()
        if row:
            require(fingerprint == row[0], "幂等键已经用于不同的请求。", "CONFLICT")
            return self.get(row[1])

    def get(self, ref, kind=None):
        rows = self.db.execute("SELECT data FROM docs WHERE uid=?", (ref,)).fetchall()
        require(rows, "当前 Work 未找到记录。", "NOT_FOUND")
        doc = json.loads(rows[0][0])
        require(not kind or doc["kind"] == kind, "对象类型不匹配。", "NOT_FOUND")
        return doc

    def find(self, kind=None, *, status=None, repo=None, query=None, linked=None,
             limit=None, offset=0, field=None, value=None):
        filters, params = ["1"], []
        for key, val in (("kind", kind), ("status", status)):
            if val:
                filters.append(key + "=?")
                params.append(val)
        if linked:
            filters.append("uid IN (SELECT src FROM edges WHERE dst=?)")
            params.append(linked.split("@")[0])
            if "@" in linked:
                filters.append("EXISTS(SELECT 1 FROM json_each(data,'$.links') WHERE value=?)")
                params.append(linked)
        if repo:
            filters.append("EXISTS(SELECT 1 FROM json_each(data,'$.repos') WHERE value=?)")
            params.append(repo)
        if field:
            filters.append("json_extract(data,?)=?")
            params.extend(["$." + field, value])
        if query:
            if self.fts and len(query) >= 3:
                filters.append("uid IN (SELECT uid FROM ft WHERE ft MATCH ?)")
                params.append('"' + query.replace('"', '""') + '"')
            else:
                filters.append("instr(lower(id || ' ' || data),lower(?))>0")
                params.append(query)
        sql = "SELECT data FROM docs WHERE " + " AND ".join(filters) + " ORDER BY updated DESC,uid"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        return [json.loads(row[0]) for row in self.db.execute(sql, params)]

    def write(self, doc, previous=None):
        folder = self.home / FOLDERS[doc["kind"]]
        path = folder / (doc["id"] + ".md")
        require(path.parent == folder, "记录路径无效。", "READ_ONLY")
        # 先发布唯一主文件。即使下一次启动前进程崩溃，索引也会按源文件变更自动恢复。
        publish(path, render(doc), render(previous) if previous else None)


@contextmanager
def opened(work, repos, warnings, preview=False, rebuild=False):
    path = ROOT / "tmp" / "cache" / "sqlite" / work["name"] / "index.db"
    if not preview:
        safe(path.parent).mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            safe(Path(str(path) + suffix))
    db = None
    try:
        for attempt in range(2):
            if not preview and (rebuild or attempt):
                for suffix in ("", "-journal", "-wal", "-shm"):
                    safe(Path(str(path) + suffix)).unlink(missing_ok=True)
            db = sqlite3.connect(":memory:" if preview else path)
            try:
                db.execute("PRAGMA trusted_schema=OFF")
                store = Store(work, repos, db, warnings)
                break
            except sqlite3.IntegrityError:
                raise Error("INVALID_DATA", "重复对象 ID 或请求键。") from None
            except sqlite3.DatabaseError:
                db.close()
                if attempt or preview:
                    raise
                warnings.append("本地索引不可用，已尝试从源文件重建。")
        yield store
    finally:
        if db:
            db.close()
