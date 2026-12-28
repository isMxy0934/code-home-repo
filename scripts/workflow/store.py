"""Markdown 是主存储。SQLite 只索引变更文件，丢失或损坏时从主存储恢复。"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .core import (CLOSED, ROOT, FOLDERS, Error, encode, publish, read, require, safe,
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


INDEX_VERSION = 3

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
CREATE TABLE IF NOT EXISTS deps(src TEXT, dst TEXT, PRIMARY KEY(src,dst));
CREATE INDEX IF NOT EXISTS deps_dst ON deps(dst);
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
            cols = [r[1] for r in db.execute("PRAGMA table_info(ft)").fetchall()]
            has_docs = bool(db.execute("SELECT 1 FROM docs LIMIT 1").fetchone())
            cur_ver = db.execute("PRAGMA user_version").fetchone()[0]
            if ((cols and cols != ["uid", "title", "body", "meta", "history"])
                    or (not cols and has_docs)
                    or (has_docs and cur_ver != INDEX_VERSION)):
                with db:
                    if cols:
                        db.execute("DROP TABLE ft")
                    db.execute("DELETE FROM source")
                    db.execute("DELETE FROM docs")
                    db.execute("DELETE FROM edges")
                    db.execute("DELETE FROM deps")
                    db.execute("DELETE FROM requests")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS ft USING fts5(uid UNINDEXED, title, body, meta, history, tokenize='trigram')")
            if cur_ver != INDEX_VERSION:
                db.execute(f"PRAGMA user_version = {INDEX_VERSION}")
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
            self.db.execute("DELETE FROM deps WHERE src=?", (uid,))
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
        if doc.get("kind") == "task":
            for dep in doc.get("depends_on") or ():
                self.db.execute("INSERT OR IGNORE INTO deps VALUES (?,?)", (uid, dep))
        for key, fp in doc.get("_requests", {}).items():
            self.db.execute("INSERT INTO requests VALUES (?,?,?)", (key, fp, uid))
        if self.fts:
            title_s, body_s, meta_s, hist_s = self.searchable_parts(doc)
            self.db.execute("INSERT INTO ft VALUES (?,?,?,?,?)", (uid, title_s, body_s, meta_s, hist_s))

    @staticmethod
    def searchable_parts(doc):
        visible = without_private(doc)
        uid = visible.pop("id", "")
        title = visible.pop("title", "")
        body = visible.pop("body", "")
        visible.pop("next", None)
        versions = visible.pop("versions", None)
        title_s = f"{uid} {title}".strip()
        meta_s = encode(visible)
        hist_s = encode(versions) if versions else ""
        return title_s, body, meta_s, hist_s

    @staticmethod
    def searchable(doc):
        return "\n".join(p for p in Store.searchable_parts(doc) if p)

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

    @staticmethod
    def _query_terms(query):
        phrase = " ".join(query.strip().split())
        if not phrase:
            return "", []
        terms = list(dict.fromkeys(re.split(r"\s+", phrase)))
        return phrase, terms

    @staticmethod
    def _snippet_from(text_val, terms, phrase, limit=160):
        cleaned = re.sub(r"\s+", " ", text_val or "").strip()
        if not cleaned:
            return ""
        low = cleaned.lower()
        pos = low.find(phrase.lower()) if phrase else -1
        if pos < 0:
            for t in terms:
                idx = low.find(t.lower())
                if idx >= 0 and (pos < 0 or idx < pos):
                    pos = idx
        if pos < 0:
            return cleaned[:limit] + ("..." if len(cleaned) > limit else "")
        start = max(0, pos - 40)
        end = min(len(cleaned), start + limit)
        if end - start < limit and start > 0:
            start = max(0, end - limit)
        out = cleaned[start:end].strip()
        if start > 0:
            out = "..." + out
        if end < len(cleaned):
            out = out + "..."
        return out

    @staticmethod
    def _score_doc(doc, phrase, terms, *, include_history=True, incoming_links=0):
        title_s, body_s, meta_s, hist_s = Store.searchable_parts(doc)
        title_l, body_l, meta_l, hist_l = title_s.lower(), body_s.lower(), meta_s.lower(), hist_s.lower()
        cur_all = f"{title_l}\n{body_l}\n{meta_l}"
        all_text = f"{cur_all}\n{hist_l}" if include_history else cur_all
        for t in terms:
            if t.lower() not in all_text:
                return None
        score = 0
        pl = phrase.lower()
        if pl in title_l:
            score += 100
        elif pl in body_l:
            score += 40
        elif pl in meta_l:
            score += 25
        elif include_history and pl in hist_l:
            score += 10

        title_hits = 0
        body_hits = 0
        meta_hits = 0
        history_only = False
        for t in terms:
            tl = t.lower()
            in_t = tl in title_l
            in_b = tl in body_l
            in_m = tl in meta_l
            if in_t:
                title_hits += 1
                score += 20
            if in_b:
                body_hits += 1
                score += 10
            if in_m:
                meta_hits += 1
                score += 6
            if not (in_t or in_b or in_m):
                history_only = True
                score += 2
        if title_hits == len(terms):
            score += 60
        if doc.get("status") not in CLOSED:
            score += 3
        score += min(len(doc.get("links") or ()) + incoming_links, 5)

        if history_only:
            match_in = "history"
            snippet = Store._snippet_from(hist_s, terms, phrase)
        elif body_hits:
            match_in = "title+body" if title_hits else "body"
            snippet = Store._snippet_from(body_s, terms, phrase)
        elif title_hits:
            match_in = "title"
            snippet = Store._snippet_from(doc.get("title", ""), terms, phrase)
        else:
            match_in = "meta"
            meta_src = " | ".join(
                str(x) for x in (
                    doc.get("conclusion") or "",
                    " ".join(doc.get("decisions") or ()),
                    doc.get("acceptance") or "",
                    meta_s,
                ) if x
            )
            snippet = Store._snippet_from(meta_src, terms, phrase)
        return score, match_in, snippet

    def find(self, kind=None, *, status=None, exclude_statuses=(), exclude_ids=(), repo=None,
             query=None, linked=None, limit=None, offset=0, field=None, value=None,
             include_history=True, with_match_info=False):
        filters, params = ["1"], []
        for key, val in (("kind", kind), ("status", status)):
            if val:
                filters.append(key + "=?")
                params.append(val)
        if exclude_statuses:
            vals = sorted(set(exclude_statuses))
            filters.append("status NOT IN (" + ",".join("?" for _ in vals) + ")")
            params.extend(vals)
        if exclude_ids:
            vals = sorted(set(exclude_ids))
            filters.append("uid NOT IN (" + ",".join("?" for _ in vals) + ")")
            params.extend(vals)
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
        phrase, terms = self._query_terms(query) if query else ("", [])
        if terms:
            for term in terms:
                if self.fts and len(term) >= 3:
                    escaped = '"' + term.replace('"', '""') + '"'
                    expr = escaped if include_history else "{title body meta} : " + escaped
                    filters.append("uid IN (SELECT uid FROM ft WHERE ft MATCH ?)")
                    params.append(expr)
                elif self.fts:
                    cols = "title || char(10) || body || char(10) || meta"
                    if include_history:
                        cols += " || char(10) || history"
                    filters.append(f"uid IN (SELECT uid FROM ft WHERE instr(lower({cols}),lower(?))>0)")
                    params.append(term)
                else:
                    filters.append("instr(lower(id || ' ' || data),lower(?))>0")
                    params.append(term)
            sql = "SELECT data FROM docs WHERE " + " AND ".join(filters) + " ORDER BY updated DESC,uid"
            rows = [json.loads(row[0]) for row in self.db.execute(sql, params)]
            in_counts = dict(self.db.execute("SELECT dst, count(*) FROM edges GROUP BY dst").fetchall()) if rows else {}
            scored = []
            for doc in rows:
                info = self._score_doc(doc, phrase, terms, include_history=include_history,
                                       incoming_links=in_counts.get(doc["id"], 0))
                if info is None:
                    continue
                score, match_in, snippet = info
                if with_match_info:
                    doc = dict(doc, _match_in=match_in, _match_snippet=snippet, _match_score=score)
                scored.append((score, doc.get("updated") or "", doc["id"], doc))
            # 按相关性降序、同分按 updated 降序、uid 升序排列
            scored.sort(key=lambda item: item[2])
            scored.sort(key=lambda item: item[1], reverse=True)
            scored.sort(key=lambda item: item[0], reverse=True)
            docs = [item[3] for item in scored]
            if offset:
                docs = docs[offset:]
            if limit is not None:
                docs = docs[:limit]
            return docs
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
def opened(work, repos, warnings, preview=False, rebuild=False, read_only=False):
    path = ROOT / "tmp" / "cache" / "sqlite" / work["name"] / "index.db"
    use_mem = bool(preview)
    if not use_mem:
        try:
            safe(path.parent).mkdir(parents=True, exist_ok=True)
            for suffix in ("", "-journal", "-wal", "-shm"):
                safe(Path(str(path) + suffix))
            if read_only and (not os.access(path.parent, os.W_OK) or (path.exists() and not os.access(path, os.W_OK))):
                use_mem = True
        except PermissionError:
            if not read_only:
                raise
            use_mem = True
    db = None
    try:
        for attempt in range(2):
            if not use_mem and (rebuild or attempt):
                try:
                    for suffix in ("", "-journal", "-wal", "-shm"):
                        safe(Path(str(path) + suffix)).unlink(missing_ok=True)
                except PermissionError:
                    if not read_only:
                        raise
                    use_mem = True
            try:
                db = sqlite3.connect(":memory:" if use_mem else path)
                db.execute("PRAGMA trusted_schema=OFF")
                store = Store(work, repos, db, warnings)
                break
            except sqlite3.IntegrityError:
                raise Error("INVALID_DATA", "重复对象 ID 或请求键。") from None
            except (sqlite3.DatabaseError, PermissionError) as exc:
                if db:
                    db.close()
                    db = None
                if use_mem:
                    raise
                if read_only and (isinstance(exc, PermissionError)
                                  or "readonly" in str(exc).lower()
                                  or "unable to open" in str(exc).lower()):
                    use_mem = True
                    continue
                if attempt:
                    raise
                warnings.append("本地索引不可用，已尝试从源文件重建。")
        yield store
    finally:
        if db:
            db.close()
