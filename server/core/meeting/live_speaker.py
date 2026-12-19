# -*- coding: utf-8 -*-
'''实时说话人标注：会议进行中就给每句字幕加上「发言人N」。

接入位置：`core/meeting/session.py` 的 `handle_audio()` ——
识别出文本之后、推给设备之前算一次说话人。

实测（2026-12-14，52 分钟三人访谈，341 个实时块，真名 ground truth）
------------------------------------------------------------------
把录音按生产实时切句方式（StreamVad 静音边界）切成 341 块，
每块抽一个声纹，用 StreamSpeakerTracker 增量跟踪，块级多数投票：

| 切窗策略 | 窗口数 | accept=0.66 | accept=0.70 |
|---|---|---|---|
| **整块一窗** | 341 | 64.8%（2 簇，两人被合并） | **90.0%（恰好 3 簇）** |
| 能量切 ≤4s | 1087 | 90.0%（4 簇） | 90.3%（12 簇，同一人被拆散） |
| 机械网格 3s/1.5s | 2035 | 88.6%（6 簇） | 89.1%（9 簇） |

选「整块一窗 + accept=0.70」：
- 准确率 90.0%，簇数恰好 3（三个人就是三个标签，不会把两个人合并）
- 推理量最小（341 次 vs 1087 次），不拖慢实时链路
- 阈值再往上会开始把同一个人拆成多个标签（0.74 -> 6 簇，0.80 -> 20 簇）

错误分布（整块一窗 accept=0.70，按块长分组）：
    [0,3)s 89.7%  [3,6)s 86.5%  [6,10)s 89.4%  [10,15)s 92.7%  [15,40)s 95.2%
错在**短句**（声纹本来就淡），长句不会因为横跨换人点而崩。

2026-12-15 更新（硬切改成 1.5 秒之后）
--------------------------------------
1.5 秒碎块单独抽声纹太不稳：同一场 3 人会议（2026-12-15 22:10–22:19，
360 块）实时标出了 **18 个**「发言人N」，而离线重切只有 3 个人。
回放这场的 386 块：
- 每块单独抽（旧做法）：19 个簇，块级准确率 91.9%
- 改用**最近 3 秒音频**（把前几块拼起来）抽声纹：4 个簇（3 个真人 +
  1 个片尾噪声簇），块级准确率 90.5%，簇数对上了
所以 `track()` 不再只用当前这一块，而是用最近 `WINDOW_SECONDS` 秒的
音频（滚动窗口，最多保留最近 3 秒）抽一次声纹。时间窗长一点，声纹稳，
不会因为块被切碎就把同一个人拆成很多个。

为什么用增量 tracker 而不是聚类
------------------------------
聚类需要全局信息，流式做不到（簇号会乱跳、参会者变了就崩）。
增量匹配只需要「已知的几个人」，实测流式跟踪只比离线低 1.2 个点。

降级
----
任何一步出错都返回空标签：字幕照常出，不影响转写，也不影响会议纪要。

回滚
----
- 立刻回退（不动文件）：环境变量 MEETING_LIVE_SPEAKER=0，重启服务
- 彻底回滚（还原文件）：sh tools/rollback_meeting_live_speaker.sh
'''

import os
import threading

import numpy as np

SR = 16000

# 抽声纹用的音频窗长度（秒）。
# 2026-12-15 实测：1.5 秒硬切后每块单独抽 -> 3 人变成 18 个发言人；
# 用最近 3 秒音频抽 -> 同场录音回到 3 个真人簇（准确率 90.5%）。
WINDOW_SECONDS = float(os.environ.get("MEETING_SPK_WINDOW", "3.0"))

# 增量匹配的接受阈值。低于它判为「可能是新人」而不是硬塞给最近的人。
# 2026-12-15：改成「最近 3 秒」抽声纹后，同一人的相似度整体抬高，
# 阈值也要跟着下调。两场现场录音回放（每场 3 人）：
#   accept=0.70 -> 4~6 簇（同一个人被拆出一个小编号）
#   accept=0.63 -> 两场都恰好 3 簇，块级准确率 89.9% / 93.1%
ACCEPT = 0.63

# 比这更短的块声纹不可靠，直接不标。
MIN_SECONDS = 0.5

# FunASR 模型不是线程安全的（多场会议同时跑会撞），串行调用。
MODEL_LOCK = threading.Lock()


class LiveSpeaker:
    '''会议级实时说话人跟踪器（一场会议一个实例）。

    用法：
        ls = LiveSpeaker()
        ls.warmup()                       # 预加载模型（放后台线程调）
        label = ls.label_for_pcm(pcm, text)   # -> '发言人1' / '董鹏飞' / ''

    标签规则：按**首次出现顺序**编号「发言人1、发言人2、……」，全程稳定
    （离线的 A/B/C 簇号会重排，不能直接沿用）。
    如果这句话里有自我介绍（「我是摩尔线程董鹏飞」），标签升级成真名。
    '''

    def __init__(self, accept=ACCEPT):
        from core.meeting.stream_speaker import StreamSpeakerTracker
        self.tracker = StreamSpeakerTracker(accept=accept)
        self.accept = accept
        self._names = {}      # 标签 -> 真名
        self._model = None
        self._lock = threading.Lock()
        # 最近几块拼起来的音频（float32），用来抽更稳的声纹。
        self._hist = np.zeros(0, dtype=np.float32)
        self._hist_lock = threading.Lock()

    # ---------- 模型 ----------
    def warmup(self):
        '''预加载声纹模型。放后台线程调，别让会议第一句话卡住。'''
        try:
            self._load()
            return True
        except Exception:
            return False

    def _load(self):
        with self._lock:
            if self._model is None:
                from core.meeting.speaker import _load_cam
                self._model = _load_cam()
            return self._model

    def _embed(self, audio):
        '''抽一个声纹向量。失败返回 None（静默降级）。'''
        try:
            model = self._load()
        except Exception:
            return None
        if model is None:
            return None
        try:
            with MODEL_LOCK:
                r = model.generate(input=audio)
        except Exception:
            return None
        if not r:
            return None
        try:
            emb = r[0].get('spk_embedding')
        except Exception:
            return None
        if emb is None:
            return None
        if hasattr(emb, 'detach'):
            emb = emb.detach().cpu().numpy()
        emb = np.asarray(emb).reshape(-1)
        if not np.isfinite(emb).all():
            return None
        return emb
    # ---------- 主入口 ----------
    def track(self, pcm):
        '''给一个实时块算声纹并跟踪。返回内部标签（'发言人N'）或 ''。

        只做声纹，不碰文本 —— 这样调用方可以**和转写并行**跑。
        串行的话，20 秒一块的声纹（实测 335ms）会直接加到字幕延迟上。
        '''
        if not pcm:
            return ''
        try:
            audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            return ''
        if len(audio) < int(MIN_SECONDS * SR):
            return ''
        # 用「最近 3 秒」而不是「当前 1.5 秒」抽声纹：块太短时声纹不稳，
        # 同一个人会被拆成很多个发言人（2026-12-15 现场：3 人 -> 18 个）。
        with self._hist_lock:
            n = int(WINDOW_SECONDS * SR)
            self._hist = np.concatenate([self._hist, audio])[-n:]
            win = self._hist
        emb = self._embed(win)
        if emb is None:
            return ''
        try:
            label, is_new, score = self.tracker.update(emb)
        except Exception:
            return ''
        return label or ''

    def display_for(self, label, text=''):
        '''内部标签 -> 显示名。文本里有自我介绍就升级成真名。'''
        if not label:
            return ''
        try:
            from core.meeting.roster import extract_self_names
            names = extract_self_names(text or '')
        except Exception:
            names = []
        if names and label not in self._names:
            self._names[label] = names[0]
        return self.display_name(label)

    def label_for_pcm(self, pcm, text=''):
        '''一步到位：声纹 + 真名。离线用，实时链路请用 track + display_for。'''
        return self.display_for(self.track(pcm), text)

    # ---------- 显示名 ----------
    def display_name(self, label):
        '''标签 -> 显示名。有真名就用真名。'''
        if not label:
            return ''
        return self._names.get(label) or label

    def names(self):
        '''当前已知的 标签 -> 真名 映射。'''
        return dict(self._names)

    @property
    def n_speakers(self):
        return self.tracker.n_speakers