# -*- coding: utf-8 -*-
"""会议知识库：把会议纪要（含逐字稿）切块建 SQLite FTS5 索引，供语音检索。

存储 data/meeting_kb.db：
  docs(name PRIMARY KEY, mtime, size, indexed_at)
  chunks(id INTEGER PRIMARY KEY, mid, name, title, date, section, ts, text)
  chunks_fts(tokens)  —— 与 chunks.id 同 rowid，tokens 是 jieba 分词后用空格连接

search(query, limit) 返回相关片段（含会议标题、日期、部分、逐字稿时间戳），
由 search_minutes 工具交给 LLM 用口语总结回答。
"""
import hashlib
import os
import re
import sqlite3
import threading

OUT_DIR = os.path.expanduser("~/Documents/mynotebook/会议纪要")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
DB_PATH = os.path.join(REPO_ROOT, "data", "meeting_kb.db")

_LOCK = threading.RLock()
_STOP = set("的 了 是 在 和 与 就 都 很 不 我 你 他 她 它 这 那 也 之 又 再 还 只 把 被 从 对 为 及 所以 但是 因 个 们 么 呢 啊 呀 吧 嗯 哦".split())


def _mid(name):
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]


def _tokenize(text):
    s = str(text or "")
    toks = []
    try:
        import jieba
        toks = [t.strip().lower() for t in jieba.lcut_for_search(s)]
    except Exception:
        toks = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", s)
    out = []
    for t in toks:
        if not t or t in _STOP:
            continue
        if re.match(r"^[\W_]+$", t):
            continue
        out.append(t)
    return out


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS docs("
                "name TEXT PRIMARY KEY, mtime REAL, size INTEGER, indexed_at REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS chunks("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, mid TEXT, name TEXT, "
                "title TEXT, date TEXT, section TEXT, ts INTEGER, text TEXT)")
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts "
                "USING fts5(tokens)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_chunks_name ON chunks(name)")
    return con


def _title_of(name):
    base = re.sub(r"\.md$", "", name)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[-_](\d{2})(\d{2})[-_](.+)$", base)
    if m:
        d, hh, mm, rest = m.groups()
        label = "会议纪要" if rest in ("会议", "meeting") else rest
        return "%s %s:%s · %s" % (d, hh, mm, label)
    return base


def _date_of(name):
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", name)
    return m.group(1) if m else ""


def _ts_seconds(h, m, s):
    try:
        return int(h) * 3600 + int(m) * 60 + int(s)
    except (TypeError, ValueError):
        return 0


_LINE_RE = re.compile(r"^-\s*\[(\d+):(\d+):(\d+)\]\s*(.*)$")


def _parse_chunks(name, md):
    """Markdown -> [(section, ts, text), ...]"""
    title = _title_of(name)
    chunks = []
    section = ""
    para = []
    tr_buf = []
    tr_spk = None
    tr_ts = 0

    def flush_para():
        nonlocal para
        if para:
            t = " ".join(x.strip() for x in para if x.strip()).strip()
            if t:
                chunks.append((section or "正文", 0, t[:600]))
            para = []

    def flush_tr():
        nonlocal tr_buf, tr_spk, tr_ts
        if tr_buf:
            chunks.append(("逐字稿", tr_ts, "\n".join(tr_buf)[:900]))
            tr_buf = []
        tr_spk = None

    for raw in str(md or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            flush_para()
            flush_tr()
            section = line[3:].strip()
            continue
        if line.startswith("# ") or line.startswith("---"):
            continue
        if "逐字稿" in section:
            m = _LINE_RE.match(line)
            if not m:
                continue
            ts = _ts_seconds(m.group(1), m.group(2), m.group(3))
            rest = m.group(4).strip()
            mm = re.match(r"^([^：:]{1,20})[：:]\s*(.*)$", rest)
            spk = mm.group(1).strip() if mm else ""
            body = (mm.group(2).strip() if mm else rest)
            if tr_buf and (spk != tr_spk or sum(len(x) for x in tr_buf) + len(body) > 320):
                flush_tr()
            if not tr_buf:
                tr_spk = spk
                tr_ts = ts
            tr_buf.append("[%02d:%02d:%02d] %s%s" % (
                ts // 3600, (ts % 3600) // 60, ts % 60,
                (spk + "：") if spk else "", body))
            continue
        if "待办" in section:
            if line.startswith("|") and not re.match(r"^\|[\s:|-]+\|$", line):
                cells = [c.strip() for c in line.strip("|").split("|")]
                if any(c in ("负责人", "事项", "时限", "待办") for c in cells):
                    continue
                txt = "待办：" + "；".join(c for c in cells if c and c != "无")
                if txt.strip("；待办："):
                    chunks.append((section, 0, txt[:400]))
            continue
        if line.startswith("- ") or line.startswith("* "):
            flush_para()
            t = line[2:].strip()
            if t:
                chunks.append((section or "正文", 0, t[:600]))
            continue
        if line.startswith("|"):
            # 其他表格（少数）
            continue
        para.append(line)
        if sum(len(x) for x in para) > 300:
            flush_para()
    flush_para()
    flush_tr()
    return chunks


def _index_one(con, name, md, mtime, size):
    import time
    con.execute("DELETE FROM chunks_fts WHERE rowid IN "
                "(SELECT id FROM chunks WHERE name=?)", (name,))
    con.execute("DELETE FROM chunks WHERE name=?", (name,))
    mid = _mid(name)
    title = _title_of(name)
    date = _date_of(name)
    n = 0
    for section, ts, text in _parse_chunks(name, md):
        cur = con.execute(
            "INSERT INTO chunks(mid,name,title,date,section,ts,text) "
            "VALUES(?,?,?,?,?,?,?)",
            (mid, name, title, date, section, ts, text))
        tokens = " ".join(_tokenize(text + " " + title))
        con.execute("INSERT INTO chunks_fts(rowid, tokens) VALUES(?,?)",
                    (cur.lastrowid, tokens))
        n += 1
    con.execute(
        "INSERT INTO docs(name,mtime,size,indexed_at) VALUES(?,?,?,?) "
        "ON CONFLICT(name) DO UPDATE SET mtime=excluded.mtime, "
        "size=excluded.size, indexed_at=excluded.indexed_at",
        (name, mtime, size, time.time()))
    return n


def ensure_index(force=False):
    """增量扫描 OUT_DIR 下的 .md：新增/修改的重新切块，删掉已不存在的。"""
    with _LOCK:
        con = _connect()
        try:
            if force:
                con.execute("DELETE FROM chunks_fts")
                con.execute("DELETE FROM chunks")
                con.execute("DELETE FROM docs")
            names = []
            if os.path.isdir(OUT_DIR):
                for fn in os.listdir(OUT_DIR):
                    if fn.endswith(".md"):
                        names.append(fn)
            known = {r[0]: (r[1], r[2]) for r in
                     con.execute("SELECT name,mtime,size FROM docs")}
            # 删除已不存在的
            for name in list(known):
                if name not in names:
                    con.execute("DELETE FROM chunks_fts WHERE rowid IN "
                                "(SELECT id FROM chunks WHERE name=?)", (name,))
                    con.execute("DELETE FROM chunks WHERE name=?", (name,))
                    con.execute("DELETE FROM docs WHERE name=?", (name,))
            changed = 0
            for name in names:
                p = os.path.join(OUT_DIR, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                old = known.get(name)
                if old and abs(old[0] - st.st_mtime) < 1e-3 and old[1] == st.st_size:
                    continue
                with open(p, encoding="utf-8", errors="ignore") as f:
                    md = f.read()
                _index_one(con, name, md, st.st_mtime, st.st_size)
                changed += 1
            con.commit()
            return changed
        finally:
            con.close()


def index_file(path):
    """单份纪要入库（会议结束时调用）。"""
    try:
        name = os.path.basename(path)
        st = os.stat(path)
        with open(path, encoding="utf-8", errors="ignore") as f:
            md = f.read()
        with _LOCK:
            con = _connect()
            try:
                n = _index_one(con, name, md, st.st_mtime, st.st_size)
                con.commit()
                return n
            finally:
                con.close()
    except Exception:
        return 0


def _fts_query(q):
    toks = _tokenize(q)
    seen = []
    for t in toks:
        if t not in seen:
            seen.append(t)
    if not seen:
        return ""
    return " OR ".join('"%s"' % t.replace('"', "") for t in seen)


def _snippet(text, q):
    text = str(text or "").replace("\n", " ")
    qn = re.sub(r"\s+", "", str(q or ""))
    if qn:
        idx = text.find(str(q))
        if idx < 0:
            for t in _tokenize(q):
                if len(t) >= 2:
                    idx = text.find(t)
                    if idx >= 0:
                        break
        if idx >= 0:
            a = max(0, idx - 60)
            return ("…" if a else "") + text[a:a + 220] + ("…" if len(text) > a + 220 else "")
    return text[:220] + ("…" if len(text) > 220 else "")


def search(query, limit=5):
    q = str(query or "").strip()
    if not q:
        return []
    ensure_index(False)
    limit = max(1, min(10, int(limit or 5)))
    with _LOCK:
        con = _connect()
        try:
            hits = []
            fq = _fts_query(q)
            if fq:
                try:
                    rows = con.execute(
                        "SELECT c.mid,c.name,c.title,c.date,c.section,c.ts,c.text,"
                        "bm25(chunks_fts) AS rank FROM chunks_fts "
                        "JOIN chunks c ON c.id=chunks_fts.rowid "
                        "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                        (fq, limit)).fetchall()
                    hits = rows
                except Exception:
                    hits = []
            if not hits:
                # 兜底：LIKE（查询太短或分词没命中）
                like = "%" + q + "%"
                rows = con.execute(
                    "SELECT c.mid,c.name,c.title,c.date,c.section,c.ts,c.text,0 "
                    "FROM chunks c WHERE c.text LIKE ? OR c.title LIKE ? "
                    "ORDER BY c.name DESC LIMIT ?",
                    (like, like, limit)).fetchall()
                hits = rows
            out = []
            for mid, name, title, date, section, ts, text, _rank in hits:
                out.append({
                    "mid": mid, "name": name, "title": title,
                    "date": date, "section": section, "ts": int(ts or 0),
                    "text": text, "snippet": _snippet(text, q),
                })
            return out
        finally:
            con.close()


def stats():
    ensure_index(False)
    with _LOCK:
        con = _connect()
        try:
            nd = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
            nc = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            return {"meetings": int(nd), "chunks": int(nc),
                    "db": DB_PATH, "dir": OUT_DIR}
        finally:
            con.close()
