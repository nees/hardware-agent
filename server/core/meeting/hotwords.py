# -*- coding: utf-8 -*-
"""X-ASR 热词表维护。

职责
----
1. 校验热词文件格式（**必须是普通中文，不能有注释行**）
2. 去重、保序
3. 保存前自动备份（带时间戳）
4. 与 BPE 词表联动：确认 BPE 词表存在且格式正确

为什么这么严
------------
sherpa-onnx 1.13.8 的热词解析器对行首 token 做 stof，遇到 # 直接抛
ValueError，**整个模型加载不了**（不是忽略这一行，是加载失败）。而且
modeling_unit='bpe' 单独传会段错误（exit 139），必须同时给 bpe_vocab，
且 bpe_vocab 的格式是每行 "token score"。

所以：热词文件一旦写错，生产会议会**直接起不来**。这个模块就是把「写错」
拦在写文件的这一侧。

重复词的处理
------------
保存时**静默去重**（保留第一次出现的位置，顺序不变）—— Web 页面上
不小心加了已存在的词，不该导致整个保存失败。
但校验一个**已存在的文件**时，重复词会报出来，让人知道文件有冗余。
"""
import io
import os
import re
import shutil
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

DEFAULT_HOTWORDS = os.path.join(REPO_ROOT, "models", "x-asr-hotwords.txt")
DEFAULT_BPE_VOCAB = os.path.join(REPO_ROOT, "models", "x-asr-bpe-vocab.txt")

# 普通中文热词：汉字 + 字母 + 数字 + 少量符号；不含空白、不含 #
_HOTWORD_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9·\-]+$")

# BPE 词表行： "<token> <score>"
_BPE_LINE_RE = re.compile(r"^\S+\s+[-+0-9.eE]+$")


class HotwordError(Exception):
    """热词校验失败。"""


def _read_lines(path):
    with io.open(path, encoding="utf-8") as f:
        return f.read().splitlines()


def validate_content(text, dedupe=False):
    """校验热词文本，返回 (合法词列表, 错误列表)。

    规则：
      - 跳过空行
      - 行首 # 视为注释 -> **报错**（sherpa 解析器会挂）
      - 词内含空白 -> 报错
      - 含非法字符 -> 报错
      - 重复词 -> dedupe=True 时静默丢弃；否则报出来
    """
    words = []
    errors = []
    seen = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#"):
            errors.append(
                "第 %d 行是注释行（以 # 开头）—— sherpa 解析热词时直接抛 "
                "ValueError 导致模型加载失败，注释不能写在文件里" % lineno)
            continue
        if "#" in s:
            errors.append("第 %d 行含 #：%r" % (lineno, s))
            continue
        if any(ch.isspace() for ch in s):
            errors.append(
                "第 %d 行含空白字符：%r（热词一行一个词，不能有空格）"
                % (lineno, s))
            continue
        if not _HOTWORD_RE.match(s):
            errors.append(
                "第 %d 行含非法字符：%r（只允许汉字/字母/数字/·/-）"
                % (lineno, s))
            continue
        if s in seen:
            if not dedupe:
                errors.append("第 %d 行与第 %d 行重复：%r"
                              % (lineno, seen[s], s))
            continue
        seen[s] = lineno
        words.append(s)
    return words, errors


def validate_file(path=DEFAULT_HOTWORDS):
    """校验热词文件。返回 dict: {ok, path, count, errors, words}"""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return {"ok": False, "path": path, "count": 0,
                "errors": ["文件不存在: %s" % path], "words": []}
    try:
        text = io.open(path, encoding="utf-8").read()
    except Exception as e:
        return {"ok": False, "path": path, "count": 0,
                "errors": ["读取失败: %s" % e], "words": []}
    words, errors = validate_content(text)
    return {"ok": not errors, "path": path, "count": len(words),
            "errors": errors, "words": words}


def validate_bpe_vocab(path=DEFAULT_BPE_VOCAB):
    """校验 BPE 词表格式（每行 "token score"）。

    这个文件错一个符号，1.13.8 上就是 exit 139 段错误（进程直接死），
    所以单独校验、不跟热词文件混在一起。
    """
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return {"ok": False, "path": path, "count": 0,
                "errors": ["文件不存在: %s" % path]}
    errors = []
    count = 0
    try:
        lines = _read_lines(path)
    except Exception as e:
        return {"ok": False, "path": path, "count": 0,
                "errors": ["读取失败: %s" % e]}
    for lineno, raw in enumerate(lines, 1):
        s = raw.rstrip()
        if not s:
            continue
        if not _BPE_LINE_RE.match(s):
            errors.append("第 %d 行格式不对: %r（应为 token score）"
                          % (lineno, raw[:60]))
            if len(errors) > 20:
                errors.append("...（错误过多，已截断）")
                break
        else:
            count += 1
    return {"ok": not errors, "path": path, "count": count, "errors": errors}


def backup(path=DEFAULT_HOTWORDS, stamp=None):
    """备份热词文件，返回备份路径（失败抛 HotwordError）。"""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        raise HotwordError("文件不存在，无法备份: %s" % path)
    stamp = stamp or time.strftime("%Y%m%d%H%M%S")
    dst = "%s.bak.%s" % (path, stamp)
    n = 0
    while os.path.exists(dst):
        n += 1
        dst = "%s.bak.%s.%d" % (path, stamp, n)
    try:
        shutil.copy2(path, dst)
    except Exception as e:
        raise HotwordError("备份失败: %s" % e)
    return dst


def save(words, path=DEFAULT_HOTWORDS, do_backup=True):
    """保存热词。**先校验再落盘**，任何错误都不写文件。

    重复词静默去重（保留第一次出现的位置）。

    返回 dict: {ok, path, count, backup, errors}
    """
    path = os.path.expanduser(path)
    if isinstance(words, str):
        text = words
    else:
        text = "\n".join(str(w).strip() for w in words if str(w).strip())
    ok_words, errors = validate_content(text, dedupe=True)
    if errors:
        return {"ok": False, "path": path, "count": 0, "backup": None,
                "errors": errors}
    bak = None
    try:
        if do_backup and os.path.isfile(path):
            bak = backup(path)
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(ok_words) + "\n")
        os.replace(tmp, path)
    except Exception as e:
        try:
            if os.path.isfile(path + ".tmp"):
                os.remove(path + ".tmp")
        except Exception:
            pass
        return {"ok": False, "path": path, "count": 0, "backup": bak,
                "errors": ["写入失败: %s" % e]}
    return {"ok": True, "path": path, "count": len(ok_words),
            "backup": bak, "errors": []}


def status(path=DEFAULT_HOTWORDS, bpe_vocab=DEFAULT_BPE_VOCAB):
    """给 Web 设置页用的只读状态快照。"""
    hot = validate_file(path)
    bpe = validate_bpe_vocab(bpe_vocab)
    return {
        "hotwords": {
            "path": hot["path"],
            "exists": os.path.isfile(hot["path"]),
            "count": hot["count"],
            "ok": hot["ok"],
            "errors": hot["errors"],
            "words": hot["words"],
        },
        "bpe_vocab": {
            "path": bpe["path"],
            "exists": os.path.isfile(bpe["path"]),
            "count": bpe["count"],
            "ok": bpe["ok"],
            "errors": bpe["errors"],
        },
        # 运行时是否真的会读热词（两个文件都在才生效）
        "active": bool(hot["ok"] and bpe["ok"] and hot["count"] > 0),
    }
