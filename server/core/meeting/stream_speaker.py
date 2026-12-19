# -*- coding: utf-8 -*-
"""流式说话人匹配（只读原型，尚未接入生产路径）。

目标：会议进行中就给出「发言人X」，而不是等会议结束再聚类。

与现有离线路径的分工：
- 离线（speaker.py/segment.py）：全局聚类，簇号即字母，会重排
- 本模块：增量匹配，已知人的质心 + 阈值拒识，编号按**首次出现顺序**（稳定、直观）

实测（52 分钟三人访谈，176 个句窗，真名 ground truth）：
- 离线全局聚类（生产 `cluster()`）：91.5%
- 本模块**从零**流式跟踪：90.3%（阈值 0.66~0.74，簇数正好 3）
- 首次出现即注册（模拟「自我介绍」）：91.3%
→ 流式只比离线低 1.2 个百分点，可用。

关键：流式**聚类**不可用（没有阈值能同时做到簇数对 + 准确率高），
流式**匹配**才可用 —— 匹配不需要全局信息。

⚠️ **输入粒度比算法更关键**（同一条录音，只换切窗方式，实测）：

| 粒度 | 单位数 | 平均时长 | 离线聚类 | 本模块流式 |
| --- | --- | --- | --- | --- |
| **句窗**（ASR 分句对齐，`_line_windows`） | 176 | 2.9s | **91.5%** | **90.3%** |
| 段级（VAD 静音边界） | 313 | 9.7s | 65.8% | 66.7% |
| 细窗（机械 2s 网格 / 0.75hop） | 3655 | 2s | 45.4% | 52.7% |

句窗和细窗**时长几乎一样**（2.9s vs 2s），准确率却差 46 个百分点 ——
因为机械网格窗会**横跨换人点**，声纹是两个人的混合。
**窗口与语音边界对齐 > 窗口够长。**

所以调用方必须喂「**和语音边界对齐的句窗**」（ASR 逐字稿每句的时间戳 +
约 3 秒），不要喂固定网格窗，也不要直接喂超长 VAD 段。

本文件只提供纯函数/类，不改动任何现有调用方；接不接、怎么接由后续决定。
"""

import numpy as np

# 最近质心匹配的接受阈值。低于它判为「未知/新面孔」。
DEFAULT_ACCEPT = 0.65

# 判为新说话人时，需要攒够多少样本才建簇（样本太少质心不稳）。
MIN_ENROLL = 2

# 候选池里，两个样本相似到这个程度才算同一个人
# （防止两个新说话人各说一句就被混成一簇）
CANDIDATE_MERGE = 0.60

# 每个已知人保留的质心个数 —— 同一人的音色会随状态变化（兴奋/疲惫/远近距离），
# 单一质心容易被拉偏。
MAX_CENTROIDS = 4


class StreamSpeakerTracker:
    """增量说话人跟踪器。

    用法：
        t = StreamSpeakerTracker()
        for emb in embeddings:            # 实时到达的声纹向量（已 L2 归一化）
            label, is_new, score = t.update(emb)

    编号规则：按**首次出现顺序**分配 1,2,3...（与离线簇号无关）。
    这样「发言人1」在会议全程保持不变，比离线的字母簇号直观。
    """

    def __init__(self, accept=DEFAULT_ACCEPT, min_enroll=MIN_ENROLL,
                 max_centroids=MAX_CENTROIDS, candidate_merge=CANDIDATE_MERGE):
        self.accept = accept
        self.min_enroll = min_enroll
        self.max_centroids = max_centroids
        self.candidate_merge = candidate_merge
        self._groups = []   # 每组: [list[centroid], list[member_emb], name|None]
        self._pending = []  # 待确认的新说话人候选，每个元素是一个样本列表
        self._counter = 0

    @staticmethod
    def _norm(v):
        v = np.asarray(v, dtype=np.float64).reshape(-1)
        n = np.linalg.norm(v)
        return v / n if n > 1e-9 else v

    def _best_match(self, emb):
        """返回 (最佳簇号, 相似度)。没有簇时返回 (-1, -1)。"""
        best, bs = -1, -1.0
        for gi, g in enumerate(self._groups):
            s = max(float(emb @ c) for c in g[0])
            if s > bs:
                bs, best = s, gi
        return best, bs

    def _label(self, gi):
        g = self._groups[gi]
        if g[2]:
            return g[2]
        return "发言人%d" % (gi + 1)

    def update(self, emb):
        """喂入一个声纹向量。返回 (标签, 是否新说话人, 匹配分数)。

        - 还没有任何簇时，**第一个样本直接建簇**（冷启动）。
        - 匹配上（相似度 >= 阈值）：并入该簇，更新质心。
        - 没匹配上：样本先挂到最像的簇上，同时累计「新说话人」的候选；
          候选攒够 min_enroll 个且仍低于阈值，才正式开新簇。
        """
        emb = self._norm(emb)
        if not self._groups:
            self._groups.append(([emb], [emb], None))
            self._counter += 1
            return self._label(0), True, 1.0

        gi, score = self._best_match(emb)
        if gi >= 0 and score >= self.accept:
            g = self._groups[gi]
            g[1].append(emb)
            if len(g[0]) < self.max_centroids:
                g[0].append(emb)
            else:
                # 质心满了：用最新的簇内均值替换最旧的那个
                mu = np.mean(g[1], axis=0)
                g[0][0] = mu / (np.linalg.norm(mu) + 1e-9)
            return self._label(gi), False, score

        # 没匹配上：可能是同一人这次没匹配上（样本脏），也可能真的是新说话人。
        # 先放进「候选池」，等凑够 min_enroll 个才正式开簇。
        # 注意：**不把样本塞进旧簇** —— 一旦它其实是新说话人，就会污染旧簇的质心。
        best_p, best_ps = -1, -1.0
        for pi, cand in enumerate(self._pending):
            mu = np.mean(cand, axis=0)
            mu = mu / (np.linalg.norm(mu) + 1e-9)
            ps = float(emb @ mu)
            if ps > best_ps:
                best_ps, best_p = ps, pi
        if best_p >= 0 and best_ps >= self.candidate_merge:
            # 和某个候选够像 -> 同一个新说话人
            self._pending[best_p].append(emb)
            cand = self._pending[best_p]
        else:
            # 新的候选（可能是另一个新说话人，别混进已有候选）
            self._pending.append([emb])
            cand = self._pending[-1]
        if len(cand) >= self.min_enroll:
            newemb = np.mean(cand, axis=0)
            newemb = newemb / (np.linalg.norm(newemb) + 1e-9)
            self._groups.append(([newemb], list(cand), None))
            self._counter += 1
            # 这个候选已升格成簇，把它从候选池移除
            for k in range(len(self._pending)):
                if self._pending[k] is cand:
                    self._pending.pop(k)
                    break
            return self._label(len(self._groups) - 1), True, score
        # 还没攒够：先给最像的那个簇做临时标注（不确定，但比不标好）
        if gi >= 0:
            return self._label(gi), False, score
        return None, False, score

    def register(self, emb, name=None):
        """显式注册一个说话人（如「自我介绍」事件）。返回标签。

        有 name 时用它做标签，否则用「发言人N」。
        """
        emb = self._norm(emb)
        self._groups.append(([emb], [emb], name))
        self._counter += 1
        return self._label(len(self._groups) - 1)

    @property
    def n_speakers(self):
        return len(self._groups)

    def snapshot(self):
        """当前各簇的质心，供落盘/调试。"""
        out = []
        for gi, g in enumerate(self._groups):
            out.append({
                "id": gi + 1,
                "label": self._label(gi),
                "name": g[2],
                "n_samples": len(g[1]),
                "centroids": [c.tolist() for c in g[0]],
            })
        return out

    # ----------------------------------------------------------------
    # 跨会议花名册：导出/导入已知人的质心
    #
    # 这不是「跨会议说话人识别」，而是**有花名册时的开集匹配**：
    # 花名册里存的是「人 -> 若干个声纹质心」，下一场会议来了新音频，
    # 判断「这段声音像不像花名册里的某某」。
    #
    # 重要限制（实测）：
    #   跨会议的质心相似度区分力很弱 —— 52 分钟三人访谈里，
    #   三个人的质心与另一场会议两个人的交叉相似度落在 0.558~0.770，
    #   最高值只比次高多 0.003，**不足以稳定认人**。
    #   所以花名册只能当**辅助置信度**，不能当责任归属的唯一依据；
    #   姓名仍应以逐字稿内容（自我介绍、称呼）为准。
    # ----------------------------------------------------------------

    def export_profiles(self, confirmed_only=False):
        """导出花名册（可 JSON 序列化）。

        confirmed_only=True 时只导出有真名的簇 ——
        没确认身份的「发言人3」进了花名册，下次开会就会叫错人。
        """
        out = []
        for gi, g in enumerate(self._groups):
            name = g[2]
            if confirmed_only and not name:
                continue
            out.append({
                "name": name,
                "label": self._label(gi),
                "n_samples": len(g[1]),
                "centroids": [c.tolist() for c in g[0]],
            })
        return out

    def load_profiles(self, profiles):
        """把花名册灌进 tracker —— 这些人从此是「已知人」，新音频会直接匹配上。

        profiles: export_profiles() 的输出，或从 JSON 文件读出来的 list。
        返回成功载入的人数。
        """
        n = 0
        for p in profiles or []:
            cents = [self._norm(c) for c in (p.get("centroids") or [])]
            if not cents:
                continue
            name = p.get("name")
            self._groups.append((cents, cents, name))
            self._counter += 1
            n += 1
        return n

    def match_known(self, emb, threshold=None):
        """只和**已知人**比，返回 (name, score, is_known)。

        用来做拒识：score 低于阈值就判「不认识这个人」，
        而不是硬塞给最近的簇（硬塞会把陌生人认成熟人）。
        """
        th = self.accept if threshold is None else threshold
        emb = self._norm(emb)
        best, bs = None, -1.0
        for g in self._groups:
            s = max(float(emb @ c) for c in g[0])
            if s > bs:
                bs, best = s, g[2]
        if best is None or bs < th:
            return None, bs, False
        return best, bs, True

    def save_profiles(self, path, confirmed_only=True):
        """把花名册写到 JSON 文件。

        默认只导出已确认身份的人（confirmed_only=True）。
        """
        import json
        data = {
            "version": 1,
            "profiles": self.export_profiles(confirmed_only=confirmed_only),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return len(data["profiles"])

    @staticmethod
    def load_profiles_file(path):
        """读花名册文件，返回 profiles list。"""
        import json
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data.get("profiles") or []
        return data or []