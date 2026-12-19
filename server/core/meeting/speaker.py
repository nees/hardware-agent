# -*- coding: utf-8 -*-
"""说话人区分（diarization）。

把逐字稿每一句对齐到录音里的时间窗 -> 每窗抽 ERes2Net v2 声纹 ->
层次聚类 + 质心迭代精修 -> 把标签写回逐字稿的每一行（「发言人A：xxx」）。

实测结论（2026-12-12，四套数据）：
- 说话人分段用的是「逐字稿句子时间窗」，不是能量切段。逐字稿本来就有
  精确到每句的时间戳，直接按句取窗，一个窗正好对应一个人的一句话，
  不存在一段里混了两个人的问题。能量切段在这段录音上会把三个人的
  声音混进同一段，聚类直接崩。
- 声纹模型用 ERes2Net v2（iic/speech_eres2netv2_sv_zh-cn_16k-common），
  不是 CAM++。同样这段录音，CAM++ 把三个人压成簇间相似度 0.54 的一团，
  ERes2Net v2 能干净地分成三簇（簇间 0.54 vs 簇内 0.69，
  三个簇分别对应马兆元 / 主持人 / 董鹏飞）。
- 判定人数用「轮廓系数取最大值」而不是固定阈值：
  单人独白 24 分钟 -> 最高 0.096（判 1 人）
  双人对话        -> 最高 0.903（判 2 人）
  三人对话        -> 最高 0.913（判 3 人）
  三人访谈实录    -> 最高 0.298（判 3 人）
  单人和多人的区分线在 0.15：单人最高 0.096，多人最低 0.298。
- 聚类要跑「质心迭代精修」：层次聚类的初始分簇不稳定，
  精修（按最近质心重新分配直到不动）后簇内相似度明显上升、
  人数判定也跟着变准。
- 纯标点行（ASR 把静音吐成「。」）是噪声，单独会聚成一个小簇，
  参与聚类前要先滤掉，否则会凭空多出「第四个人」。
"""
import os
import re
import threading

import numpy as np

from loguru import logger

TAG = __name__
SR = 16000

# 静音判定：帧长 20ms，能量低于峰值的这个比例算静音
FRAME = 0.02
SILENCE_REL = 0.06
# 静音超过这个时长就切一刀，短的静音留在同一段里
MIN_SILENCE = 0.25
# 最短语音段。太短的段声纹不可靠，直接丢掉
MIN_SEG = 0.4
# 轮廓系数下限，低于它就认为只有一个人。
# 单人独白最高 0.096，双人 0.903，三人 0.913，访谈实录 0.298。
# 0.15 落在单人和多人之间，两边都有余量。
SILHOUETTE_MIN = 0.15
# 少于这个片段数不做聚类（单段无法判断）
MIN_SEGMENTS = 4
# 一个簇至少要有这么多比例的句子，否则就是把零星几句当成一个人
MIN_CLUSTER_SHARE = 0.05
# 聚类前裁掉这一比例的离群窗口
TRIM_OUTLIER = 0.02
# 簇质心余弦相似度超过这个值就并回一个簇。
# 同一个人不同片段实测 0.72~0.84（2026-12-20 单人短会分成 3 簇），
# 不同人之间 0.05~0.55，取中间值。
CLUSTER_MERGE_SIM = 0.62

# 句子窗口：这一句最多往后取这么多秒
MAX_WIN = 3.0
# 短于这个长度的窗口要补零到 0.5 秒
MIN_WIN = 0.5

_CAM_MODEL = None
_CAM_LOCK = threading.Lock()

# 说话人显示名
NAMES = ["A", "B", "C", "D", "E", "F", "G", "H"]

# 声纹模型。ERES2Net v2 区分度显著优于 CAM++。
SPK_MODEL = "iic/speech_eres2netv2_sv_zh-cn_16k-common"

# 只有标点、没有任何实词的句子（ASR 把静音吐成「。」）
_JUNK_RE = re.compile(
    r"^[\s\u3000\.,\u3002\uff0c\uff01\uff1f\u3001\uff1b\u201c\u201d"
    r"\u2018\u2019\u300a\u300b\u3008\u3009\u2014\-\!\?]+$")


def _is_junk(text):
    t = (text or "").strip()
    if not t:
        return True
    return _JUNK_RE.match(t) is not None


def _log():
    return logger.bind(tag=TAG)


def _load_cam():
    """加载声纹模型（进程内缓存，只加载一次）。

    用 ERes2Net v2 而不是 CAM++：同一段三人访谈录音，
    CAM++ 把所有人压成簇间相似度 0.54 的一团分不开，
    ERes2Net v2 能干净分出三簇。

    用 threading.Lock 而不是 asyncio.Lock：调用方跑在事件循环里，
    模型加载是同步阻塞的，放到线程里做，不能在事件循环里 asyncio.run。
    """
    global _CAM_MODEL
    if _CAM_MODEL is not None:
        return _CAM_MODEL
    with _CAM_LOCK:
        if _CAM_MODEL is None:
            from funasr import AutoModel
            _CAM_MODEL = AutoModel(
                model=SPK_MODEL, device="cpu", disable_update=True)
    return _CAM_MODEL


def read_wav(path):
    """读 wav -> (float32 单声道数组, 采样率)。"""
    import soundfile as sf
    data, sr = sf.read(path, dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data, sr


def energy_segments(audio, sr):
    """按静音把音频切成语音段，返回 [(start_sec, end_sec), ...]。

    用能量而不是 FunASR VAD：VAD 默认会把几十秒合并成一段，
    而这里要的是「一句话一段」，能量切分粒度更合适也更快。
    """
    n = int(sr * FRAME)
    if len(audio) < n * 2:
        return []
    nf = len(audio) // n
    rms = np.sqrt((audio[:nf * n].reshape(nf, n) ** 2).mean(axis=1))
    peak = float(rms.max())
    if peak <= 0:
        return []
    thr = max(peak * SILENCE_REL, 1e-4)
    voiced = rms > thr

    segs = []
    start = None
    silence = 0
    for i, v in enumerate(voiced):
        if v:
            if start is None:
                start = i
            silence = 0
        else:
            if start is None:
                continue
            silence += 1
            if silence * FRAME >= MIN_SILENCE:
                end = i - silence + 1
                segs.append((start * FRAME, end * FRAME))
                start = None
                silence = 0
    if start is not None:
        segs.append((start * FRAME, nf * FRAME))
    return [(a, b) for a, b in segs if b - a >= MIN_SEG]


def embed_segments(audio, sr, segs):
    """每段抽一个 CAM++ 声纹。返回 (embeddings 数组, 有效段列表)。"""
    model = _load_cam()
    min_samples = int(0.3 * sr)
    min_len = int(0.5 * sr)
    embs = []
    kept = []
    for a, b in segs:
        chunk = audio[int(a * sr):int(b * sr)]
        # 太短的窗口先补零到 0.5 秒再判断长度，否则会被直接丢掉，
        # 导致后面按窗口顺序对回原句时错位
        if len(chunk) < min_len:
            chunk = np.pad(chunk, (0, min_len - len(chunk)))
        if len(chunk) < min_samples:
            continue
        try:
            r = model.generate(input=chunk)
        except Exception as e:
            _log().warning("cam++ embed failed on %.2f-%.2f: %s" % (a, b, e))
            continue
        emb = r[0].get("spk_embedding")
        if emb is None:
            continue
        if hasattr(emb, "detach"):
            emb = emb.detach().cpu().numpy()
        emb = np.asarray(emb).reshape(-1)
        if not np.isfinite(emb).all():
            continue
        embs.append(emb)
        kept.append((a, b))
    if not embs:
        return np.zeros((0, 0)), []
    return np.array(embs), kept


def _trim_outliers(x, frac=TRIM_OUTLIER):
    """裁掉离全局质心最远的那一小撮窗口。

    这些窗口通常横跨两个说话人（一人说一半）或混着背景音乐，
    声纹没有意义。它们会把层次聚类带偏：complete linkage 喜欢
    "给离群点单独开一个簇"（size=1），挤占本来属于某个真实说话人的位置，
    簇数判定跟着偏掉。（sklearn 的 silhouette 对单点簇给的是 0，不是 1.0。）

    实测 52 分钟三人访谈：裁掉 2% 之后 k=3 得到 [1235, 925, 1495]，
    与逐字稿真值的一致率 0.968；不裁的话 k=3 是 [2734, 920, 1]，
    第三个簇只剩一个点，最后被判成 2 人。
    """
    n = len(x)
    k = int(n * frac)
    keep = np.ones(n, dtype=bool)
    if k <= 0:
        return keep
    c = x.mean(axis=0)
    c = c / (np.linalg.norm(c) + 1e-9)
    sim = x @ c
    keep[np.argsort(sim)[:k]] = False
    return keep


def _cross_sim(x, labels):
    """两个簇之间的平均余弦相似度。

    - 同一个人不同片段之间：0.5-0.9
    - 不同的人之间：0.05-0.55（这段实录里有背景音乐，会偏高）
    """
    sizes = np.bincount(labels)
    cross = []
    for i in range(len(sizes)):
        for j in range(i + 1, len(sizes)):
            a = x[labels == i]
            b = x[labels == j]
            if len(a) and len(b):
                cross.append(float((a @ b.T).mean()))
    if not cross:
        return 1.0
    return float(np.mean(cross))


def _refine(x, labels, iters=50):
    """质心迭代精修：按最近质心重新分配，直到分簇不再变化。

    层次聚类给的初始分簇不稳定，实测在三人访谈上不精修会把
    两个人混在一簇里；精修之后簇内相似度从 0.65 升到 0.69，
    人数判定也跟着从 2 人变成 3 人。
    """
    k = len(set(labels.tolist()))
    if k < 2:
        return labels
    for _ in range(iters):
        cents = np.array([x[labels == c].mean(axis=0) for c in range(k)])
        cents = cents / (np.linalg.norm(cents, axis=1, keepdims=True) + 1e-9)
        new = np.argmax(x @ cents.T, axis=1)
        if (new == labels).all():
            break
        labels = new
    return labels


def cluster(embs, max_speakers=4):
    """层次聚类 + 精修。返回每个 embedding 的簇号。

    怎么判断「有几个人」是这道题的核心，用的是轮廓系数（silhouette）：
    对每个候选人数 k 做一次聚类，取轮廓系数最高的那个 k。
    最高分还低于 SILHOUETTE_MIN 就判定只有一个人。

    实测（2026-12-12，ERES2Net v2 声纹）：
      单人独白 24 分钟录音   最高 0.096 -> 判定单人
      两人对话 8 句           最高 0.903 -> 判定两人
      三人对话 9 句           最高 0.913 -> 判定三人
      三人访谈实录 52 分钟    最高 0.298 -> 判定三人

    聚类本身用 complete linkage + cosine 距离：complete 对「两个说话人
    各自内部相似度差异大」更稳，不会像 average 那样被中间值拉偏。
    """
    if len(embs) < 2:
        return np.zeros(len(embs), dtype=int)
    from sklearn.cluster import AgglomerativeClustering
    from sklearn.metrics import silhouette_score

    x = embs / (np.linalg.norm(embs, axis=1, keepdims=True) + 1e-9)
    n = len(x)
    best_labels = None
    best_score = SILHOUETTE_MIN
    min_size = max(2, int(n * MIN_CLUSTER_SHARE))
    keep = _trim_outliers(x)
    xs = x[keep]
    for k in range(2, min(max_speakers, n) + 1):
        if len(xs) < k:
            continue
        labels = AgglomerativeClustering(
            n_clusters=k, metric="cosine", linkage="complete").fit_predict(xs)
        labels = _refine(xs, labels)
        # 被裁掉的点按最近质心归回去
        cents = np.array([xs[labels == c].mean(axis=0) for c in range(k)])
        cents = cents / (np.linalg.norm(cents, axis=1, keepdims=True) + 1e-9)
        full = np.argmax(x @ cents.T, axis=1)
        sizes = np.bincount(full, minlength=k)
        # 最小簇不能太小，不然就是把零星几句当成一个人
        if len(sizes) < k or sizes.min() < min_size:
            continue
        try:
            score = float(silhouette_score(x, full, metric="cosine"))
        except Exception:
            continue
        if score > best_score:
            best_score = score
            best_labels = full
    if best_labels is None:
        return np.zeros(n, dtype=int)
    return _merge_similar(x, best_labels)


def _merge_similar(x, labels):
    """把质心太像的簇并掉。

    短会议（只有几句）声纹窗口很短，同一个人会被 silhouette 拆成
    2~3 个簇（2026-12-20 15:59 四人被拆成 A/B/C，簇间相似度 0.72~0.84）。
    不同说话人的簇间相似度只有 0.05~0.55，所以按质心相似度设一条
    合并线：先把最像的两个簇合并，再重新算质心，直到两两都低于阈值。
    """
    labels = np.asarray(labels, dtype=int).copy()
    for _ in range(8):
        ks = sorted(set(labels.tolist()))
        if len(ks) < 2:
            break
        cents = []
        for c in ks:
            v = x[labels == c].mean(axis=0)
            cents.append(v / (np.linalg.norm(v) + 1e-9))
        pair = None
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                sim = float(cents[i] @ cents[j])
                if pair is None or sim > pair[0]:
                    pair = (sim, ks[i], ks[j])
        if pair is None or pair[0] < CLUSTER_MERGE_SIM:
            break
        labels[labels == pair[2]] = pair[1]
    uniq = sorted(set(labels.tolist()))
    remap = {u: i for i, u in enumerate(uniq)}
    return np.array([remap[v] for v in labels], dtype=int)


def _line_windows(out):
    """逐字稿每一句 -> (起始秒, 结束秒) 音频窗口。

    一句话到下一句话之间就是它自己的时间跨度；最后一句往后按
    MAX_WIN 补。窗口比一句的实际时长略长一点没关系，
    前后多带一点上下文对声纹反而更稳。
    """
    # 按时间排好序，找出每句后面那句是谁
    order = sorted(range(len(out)), key=lambda i: float(out[i].get("t", 0.0)))
    nxt_of = {}
    for pos, i in enumerate(order):
        if pos + 1 < len(order):
            nxt_of[i] = float(out[order[pos + 1]].get("t", 0.0))
    wins = []
    for i, line in enumerate(out):
        t = float(line.get("t", 0.0))
        end = nxt_of.get(i, t + MAX_WIN)
        end = min(end, t + MAX_WIN)
        if end - t < 0.05:
            end = t + 0.05
        wins.append((t, end))
    return wins


def label_lines(lines, audio_path, max_speakers=4):
    """给逐字稿的每一行打上说话人标签。

    lines: [{"t": 秒, "text": ...}, ...]，t 是这一句在录音里的起始时间。
    返回新的 lines（不修改入参），每行多一个 "spk" 字段（"A"/"B"/...）。
    失败时原样返回，不影响纪要生成。

    做法：按每句话的时间窗取声纹（不是按静音切段）-> 聚类 ->
    把簇号写回同一句话。纯标点的句子不参与聚类（ASR 会把静音
    吐成「。」，留着会凭空多出一簇）。
    """
    out = [dict(x) if isinstance(x, dict) else {"t": 0.0, "text": x or ""}
           for x in lines]
    if not out or not audio_path or not os.path.isfile(audio_path):
        return out
    try:
        audio, sr = read_wav(audio_path)
        wins = _line_windows(out)
        embs, kept = embed_segments(audio, sr, wins)
        if len(embs) < MIN_SEGMENTS:
            _log().info("diarization skipped: only %d embeddings" % len(embs))
            return out
        # embed_segments 会跳过取不到声纹的窗口，用 kept 对回原句下标
        idx_map = []
        ki = 0
        for i in range(len(wins)):
            if ki < len(kept) and abs(kept[ki][0] - wins[i][0]) < 1e-6:
                idx_map.append(i)
                ki += 1
        if len(idx_map) != len(embs):
            _log().warn("diarization: window mapping mismatch %d vs %d"
                        % (len(idx_map), len(embs)))
            return out
        # 纯标点句不参与聚类
        use = [i for i in idx_map if not _is_junk(out[i].get("text", ""))]
        if len(use) < MIN_SEGMENTS:
            _log().info("diarization skipped: only %d content lines" % len(use))
            return out
        sub = embs[[idx_map.index(i) for i in use]]
        labels = cluster(sub, max_speakers=max_speakers)
        n_spk = len(set(labels.tolist()))
        _log().info("diarization: %d lines -> %d speakers" % (len(use), n_spk))
        if n_spk < 2:
            # 只有一个人，不加标签，免得每行都挂个无意义的「发言人A」
            return out
        for pos, i in enumerate(use):
            out[i]["spk"] = NAMES[int(labels[pos])]
        return out
    except Exception as e:
        _log().error("diarization failed: %s" % e)
        return out
