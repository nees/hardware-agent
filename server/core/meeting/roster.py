# -*- coding: utf-8 -*-
'''跨会议身份锚点：靠**内容**认人，不靠声纹。

为什么不用声纹（2026-12-14 实测）：
- 同场会议：声纹可靠（91.5%~95.8%）
- 跨场会议：最佳分与次高分差距仅 0.023~0.036（随机波动量级），**认不了人**
- 换表示法（单质心/全样本/分段质心）无效，换模型（ERes2Net v2 -> CAM++）也无效

所以跨场身份必须靠**文本锚点**。两级证据：

- **强锚点**：说话人自称 -> 全名。「我是摩尔线程董鹏飞」-> 这就是董鹏飞
- **弱锚点**：**别人**用「姓+头衔」称呼**你** -> 你是那个姓的人。
  「我想请教一下马教授」（下一位发言人回答）-> 马教授 = 马兆元

**最容易搞错的地方（两个）**：
1. 「主持人说：...分别是摩尔线程的董鹏飞、董总」—— 这里的「董鹏飞」**不是**主持人。
   所以「介绍别人」和「称呼」都只产出**指向他人的弱锚点**，不能反推说话人身份。
2. 「刚才像董总」「比如马老师」是**提及第三人**，不是呼语，不能拿来认人。
   呼语特征：前面有请求词（请/想请教/麻烦），后面紧跟第二人称或句子结束。

本模块只做计算，不改动任何现有调用方。
'''

import json
import os
import re

# ---- 角色名：不是人名，不能当身份 ----
ROLE_NAMES = {
    '主持人', '主持', '嘉宾', '听众', '提问者', '来宾', '观众',
    '男嘉宾', '女嘉宾', '记者', '编辑', '助理', '翻译',
}

# ---- 头衔：跟在人名后面，用来切出名字（长的排前面，避免「董事长」被切成「长」）----
TITLES = ('教授', '老师', '博士', '院士', '先生', '女士', '董事长', '经理',
          '院长', '主任', '研究员', '工程师', '创始人', '总监', '主管', '总')

# ---- 常见姓氏（覆盖绝大多数中文人名）----
_SUR = ('赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍虞万支柯管卢莫经房解应宗丁宣邓郁单杭洪包左石崔吉龚程嵇邢裴陆荣翁荀羊惠甄曲封储靳糜松段富巫乌焦巴牧山谷车侯班秋仲伊宫宁仇栾暴甘厉戎祖武符刘景詹束龙叶幸韶郜黎薄印宿白怀从鄂索赖卓蔺屠蒙池乔胥苍双闻莘党翟谭劳姬申冉雍桑桂牛寿通边燕浦尚农温庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖步都耿满弘国文广东欧沃利越隆师巩聂敖融冷辛阚那简饶空沙鞠丰巢关相查荆红游权盖桓公'
          '欧阳司马上官诸葛夏侯东方皇甫尉迟公羊慕容')
_SURNAMES = set(_SUR)

# ---- 不能出现在人名里的虚词 ----
_STOP = set('的了是在有和与就都很不我你他她它这那也很之乎者也又再还只把被从对为及所以但是因个们么呢啊呀吧嗯哦')

# ---- 机构/抽象词尾，用来滤掉「夏基金」----
_BAD_TAIL = ('基金', '科技', '大学', '学院', '学校', '集团', '公司', '股份', '有限', '银行', '证券', '保险', '研究院', '研究所', '实验室', '工作室', '资本', '资产', '创业', '能源', '医药', '电子', '信息', '网络', '通信', '汽车', '制造', '产业', '方向', '问题', '方面', '时间', '方式', '方法', '角度', '层面', '时代', '社会', '世界', '未来', '项目', '中心', '部门', '领导', '专家', '老师', '经理', '总监', '院长', '主任', '博士', '院士', '先生', '女士', '总', '员', '部', '局', '委', '组', '台', '站')

# ---- 自称：说话人指认自己（强锚点，全名）----
_SELF_RE = re.compile(r'我(?:是|叫)([\u4e00-\u9fa5]{2,14})')

# ---- 介绍别人：指向他人（不是说话人自己）----
_INTRO_RE = re.compile(r'(?:分别是|分别叫|分别|邀请了|邀请到|欢迎|还有|接下来是|介绍一下)[\u4e00-\u9fa5]{0,16}?([\u4e00-\u9fa5]{2,12})')

# ---- 称呼：姓 + 头衔（弱锚点）----
_TITLE_RE = re.compile('([\u4e00-\u9fa5]{1,4})(%s)' % '|'.join(TITLES))
# 「总」只有在真的是头衔时才算：总裁/总工程师 里的「总」不算
_TITLE_PRE_BLOCK = ('副', '总', '执', '兼', '助理')
_TITLE_POST_BLOCK = {'总': ('裁', '工', '监')}

# 句内切分用的标点
_SPLIT_RE = re.compile(r'[，,。；;！!？?、\n\s]')

# 呼语判定：**只认正向信号**，没有正向信号一律当「提及别人」跳过。
# 正向信号 1：称呼后面紧跟第二人称或请求句式 -> 「马教授，您的看法呢」
_VOCATIVE_AFTER = ('您', '你', '能不能', '可不可以', '好不好', '怎么样')
# 正向信号 2：称呼前面有请求/呼唤词 -> 「我想请教一下马教授」「那董总能不能……」
_VOCATIVE_BEFORE = ('请', '请问', '想问', '想请教', '麻烦', '有请', '辛苦')


def parse_transcript_md(path):
    '''解析纪要 markdown 的「附：逐字稿」部分。

    返回 [{'t': 秒, 'spk': '董鹏飞', 'text': '...'}, ...]
    格式：- [00:00:53] 董鹏飞：我是摩尔线程董鹏飞
    '''
    out = []
    if not path or not os.path.isfile(path):
        return out
    line_re = re.compile(r'^\s*-\s*\[(\d+):(\d+):(\d+)\]\s*([^：:]{0,30})[：:]\s*(.*)$')
    started = False
    with open(path, encoding='utf-8') as f:
        for raw in f:
            if not started:
                if '逐字稿' in raw:
                    started = True
                continue
            m = line_re.match(raw.rstrip('\n'))
            if not m:
                continue
            h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
            out.append({
                't': h * 3600 + mi * 60 + s,
                'spk': m.group(4).strip(),
                'text': m.group(5).strip(),
            })
    return out


def _cjk(s):
    return ''.join(ch for ch in (s or '') if '\u4e00' <= ch <= '\u9fa5')


def _is_role(name):
    if not name:
        return True
    if name in ROLE_NAMES:
        return True
    if re.match(r'^发言人', name):
        return True
    return False


def _has_stop(s):
    '''名字内部不能夹虚词（「金的人」不是名字）。'''
    return any(ch in _STOP for ch in s)


def _clean(s):
    '''只去掉**首尾**的虚词；中间的虚词保留。

    「摩尔线程的董鹏飞」不能被截成「摩尔线程」—— 中间的「的」要留着。
    '''
    out = _cjk(s)
    while out and out[0] in _STOP:
        out = out[1:]
    while out and out[-1] in _STOP:
        out = out[:-1]
    return out


def _name_ok(nm):
    '''这真的是一个人名吗？用来滤掉「夏基金」这类机构/抽象词。'''
    if not nm or len(nm) < 2:
        return False
    if nm[0] in _STOP or nm[-1] in _STOP:
        return False
    for t in _BAD_TAIL:
        if nm.endswith(t):
            return False
    return True


def _full_name(s):
    '''从一段汉字里取出**完整姓名**（2-3 字），取不出来就返回空。

    「摩尔线程董鹏飞」-> 董鹏飞
    「南方科技大学教授马兆元」-> 马兆元
    「顾新峰」-> 顾新峰
    '''
    s = _clean(s)
    if not s:
        return ''
    if len(s) <= 3:
        return s if (s[0] in _SURNAMES and _name_ok(s)) else ''
    for n in (3, 2):
        cand = s[-n:]
        if cand[0] in _SURNAMES and _name_ok(cand) and not _has_stop(cand):
            return cand
    return ''


def _surname_of(s):
    '''从称呼里取姓（「马教授」-> 「马」）。取不出返回空。'''
    s = _clean(s)
    if not s:
        return ''
    for ch in reversed(s):
        if ch in _SURNAMES:
            return ch
    return ''


def _roster_match(cand, roster):
    '''自称的词正好等于（或以）花名册里的人名（结尾），返回全名。

    花名册里可能有「首」这类不在常见姓氏表里的姓，所以不能只靠
    _SURNAMES；直接拿花名册里的名字做精确/后缀匹配，宁缺毋滥。
    '''
    if not cand or roster is None:
        return ''
    people = getattr(roster, 'people', None) or {}
    for nm in sorted(people.keys(), key=len, reverse=True):
        if nm and (cand == nm or cand.endswith(nm)):
            return nm
    for nm, info in people.items():
        for a in (info.get('aliases') or []):
            if a and (cand == a or cand.endswith(a)):
                return nm
    return ''


def extract_self_names(text, roster=None):
    '''从一句话里抽「说话人自称的名字」。返回 [全名, ...]。

    「我是摩尔线程董鹏飞」-> ['董鹏飞']
    「大家好，我叫顾新峰」-> ['顾新峰']
    「我不是董鹏飞」-> []      否定句不算自我介绍
    「他叫董鹏飞」-> []        那是别人，不是说话人自己

    roster: 可选 Roster。传了就能认出姓氏不在 _SURNAMES 里的名字
    （例如「我是首义」）。
    '''
    out = []
    if not text:
        return out
    for seg in _SPLIT_RE.split(text):
        if not seg:
            continue
        for m in _SELF_RE.finditer(seg):
            # 「我不是叫董鹏飞」：否定句，排除
            if m.start() > 0 and seg[m.start() - 1] == '不':
                continue
            nm = _full_name(m.group(1)) or _roster_match(m.group(1), roster)
            if nm and not _is_role(nm) and nm not in out:
                out.append(nm)
    return out


def extract_anchors(lines):
    '''从逐字稿抽身份锚点（只看「说话人自己说了什么」）。

    返回 {说话人: {'self': [自称全名],
                         'mentioned_surname': [被称呼/提及的姓],
                         'mentioned_name': [被介绍的全名]}}
    '''
    anchors = {}
    for ln in lines:
        spk = (ln.get('spk') or '').strip()
        text = ln.get('text') or ''
        if not spk or not text:
            continue
        a = anchors.setdefault(spk, {'self': [], 'mentioned_surname': [], 'mentioned_name': []})
        for seg in _SPLIT_RE.split(text):
            if not seg:
                continue
            for m in _SELF_RE.finditer(seg):
                nm = _full_name(m.group(1))
                if nm and not _is_role(nm) and nm not in a['self']:
                    a['self'].append(nm)
            for m in _INTRO_RE.finditer(seg):
                nm = _full_name(m.group(1))
                if nm and not _is_role(nm) and nm not in a['mentioned_name']:
                    a['mentioned_name'].append(nm)
            for m in _title_hits(seg):
                sur = _surname_of(m.group(1))
                if sur and sur not in a['mentioned_surname']:
                    a['mentioned_surname'].append(sur)
    return anchors


def _title_hits(seg):
    '''找出真正的「姓+头衔」，排除「副总裁」「总工程师」这类误命中。'''
    for m in _TITLE_RE.finditer(seg):
        title = m.group(2)
        ts = m.start(2)
        if ts > 0 and seg[ts - 1] in _TITLE_PRE_BLOCK:
            continue
        blocked = _TITLE_POST_BLOCK.get(title)
        if blocked and seg[m.end(2):m.end(2) + 1] in blocked:
            continue
        yield m


def _is_vocative(seg, m):
    '''这个「姓+头衔」是在**叫对方**，还是在**提第三人**？

    m 是 _TITLE_RE 的匹配结果，group(1)=前缀，group(2)=头衔。
    '''
    # 用标题**紧前面**的一段文字做上下文：前缀组会把「请教一下马」整个吞掉，
    # 只看 m.start(1) 会丢掉「请教」这个呼语信号。
    ts = m.start(2)
    before = seg[max(0, ts - 10):ts]
    after = seg[m.end(2):]
    for k in _VOCATIVE_AFTER:
        if after.startswith(k):
            return True
    for k in _VOCATIVE_BEFORE:
        if k in before:
            return True
    return False


def extract_addresses(lines):
    '''找出「谁在叫谁」。

    呼语在 A 的话里，下一位发言人 B 多半就是被叫的人。
    返回 [{'turn': 行号, 'caller': A, 'addressee': B, 'surname': '马', 'alias': '马教授'}]
    '''
    out = []
    for i, ln in enumerate(lines):
        spk = (ln.get('spk') or '').strip()
        text = ln.get('text') or ''
        if not spk or not text:
            continue
        if i + 1 >= len(lines):
            continue
        nxt = (lines[i + 1].get('spk') or '').strip()
        if not nxt or nxt == spk:
            continue
        for seg in _SPLIT_RE.split(text):
            if not seg:
                continue
            for m in _title_hits(seg):
                sur = _surname_of(m.group(1))
                if not sur or not _is_vocative(seg, m):
                    continue
                out.append({
                    'turn': i,
                    'caller': spk,
                    'addressee': nxt,
                    'surname': sur,
                    'alias': sur + m.group(2),
                })
    return out

def bind_speakers(lines, roster=None, anchors=None, addresses=None, min_support=2):
    '''把这一场会议的说话人标签绑到**稳定的人**上。

    三级证据，从强到弱：
    1. 标签本身是真名（纪要里直接写「董鹏飞：」）
    2. 自称（「我是摩尔线程董鹏飞」）—— 强锚点
    3. 别人用「姓+头衔」称呼你，且**至少 min_support 次**、
       且花名册里该姓唯一 —— 弱锚点

    绑不出来的标签原样保留（「A」「发言人B」），**绝不瞎猜**。
    '''
    anchors = anchors if anchors is not None else extract_anchors(lines)
    addresses = addresses if addresses is not None else extract_addresses(lines)
    bind = {}
    evid = {}

    # --- 1) 标签本身是真名 ---
    if roster is not None:
        for spk in anchors:
            if _is_role(spk):
                continue
            hits = roster.find_by_alias(spk)
            if len(hits) == 1:
                bind[spk] = hits[0]
                evid[spk] = {'how': '标签即真名'}

    # --- 2) 自称（强锚点）---
    for spk, a in anchors.items():
        if spk in bind:
            continue
        if a['self']:
            nm = a['self'][0]
            bind[spk] = nm
            evid[spk] = {'how': '自称', 'name': nm, 'all': a['self'],
                         'conflict': len(a['self']) > 1}

    # --- 3) 称呼（弱锚点）：别人这样叫你 ---
    votes = {}
    for ev in addresses:
        votes.setdefault(ev['addressee'], {}).setdefault(ev['surname'], []).append(ev)
    if roster is not None:
        for spk, a in anchors.items():
            if spk in bind:
                continue
            sur_votes = votes.get(spk) or {}
            resolved = {}
            ambiguous = {}
            for sur, evs in sur_votes.items():
                cands = roster.find_by_surname(sur)
                if len(cands) == 1:
                    resolved[sur] = (cands[0], len(set(e['turn'] for e in evs)), evs)
                elif len(cands) > 1:
                    ambiguous[sur] = cands
            if not resolved:
                if ambiguous:
                    evid[spk] = {'how': '称呼有歧义',
                                 'candidates': sorted(set(c for cs in ambiguous.values() for c in cs))}
                continue
            if len(resolved) > 1:
                evid[spk] = {'how': '称呼有歧义',
                             'candidates': sorted(set(p for p, _, _ in resolved.values()))}
                continue
            sur, (person, support, evs) = next(iter(resolved.items()))
            if support < min_support:
                evid[spk] = {'how': '称呼证据不足', 'surname': sur, 'support': support}
                continue
            bind[spk] = person
            evid[spk] = {'how': '称呼+花名册', 'surname': sur, 'support': support,
                         'callers': sorted(set(e['caller'] for e in evs))}

    unknown = [spk for spk in anchors if spk not in bind]
    return {'bind': bind, 'evidence': evid, 'unknown': unknown}


class Roster:
    '''花名册：人 -> 别名/姓氏/角色，跨会议稳定。

    存盘格式：
        {'version': 1, 'people': {'董鹏飞': {'aliases': ['董总'], 'surnames': ['董'],
                                       'roles': [], 'meetings': [...]}}}
    '''

    def __init__(self, path=None, data=None):
        self.path = path
        self.people = dict((data or {}).get('people') or {})
        self.version = (data or {}).get('version', 1)

    # ---------- 读写 ----------
    @classmethod
    def load(cls, path):
        if not path or not os.path.isfile(path):
            return cls(path=path)
        with open(path, encoding='utf-8') as f:
            return cls(path=path, data=json.load(f))

    def save(self, path=None):
        p = path or self.path
        if not p:
            raise ValueError('没有指定花名册路径')
        data = {'version': self.version, 'people': self.people}
        tmp = p + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return p

    # ---------- 查人 ----------
    def find_by_surname(self, sur):
        '''姓 -> 人名列表。'''
        out = []
        for name, info in self.people.items():
            if sur in (info.get('surnames') or []):
                out.append(name)
        return out

    def find_by_alias(self, alias):
        '''别名/全名 -> 人名列表。'''
        out = []
        for name, info in self.people.items():
            if alias == name or alias in (info.get('aliases') or []):
                out.append(name)
        return out

    # ---------- 记人 ----------
    def add_person(self, name, aliases=None, roles=None, surname=None):
        info = self.people.setdefault(name, {'aliases': [], 'surnames': [], 'roles': [], 'meetings': []})
        for a in (aliases or []):
            if a not in info['aliases']:
                info['aliases'].append(a)
        for r in (roles or []):
            if r not in info['roles']:
                info['roles'].append(r)
        surs = list(info['surnames'])
        if surname and surname not in surs:
            surs.append(surname)
        if not surname and name:
            surname = name[0]
        if surname and surname not in surs:
            surs.append(surname)
        info['surnames'] = surs
        return info

    def add_alias(self, name, alias):
        '''把「董总」这种称呼记成 董鹏飞 的别名。'''
        if not name or not alias or alias == name:
            return
        info = self.add_person(name)
        if alias not in info['aliases']:
            info['aliases'].append(alias)

    def record_meeting(self, meeting_id, bindings, addresses=None, person_of=None):
        '''把这一场的绑定结果记进花名册。bindings: {标签: 人名}'''
        for label, person in (bindings or {}).items():
            if not person:
                continue
            info = self.add_person(person)
            if meeting_id not in info['meetings']:
                info['meetings'].append(meeting_id)
        for ev in (addresses or []):
            person = (person_of or {}).get(ev['addressee'])
            if person:
                self.add_alias(person, ev['alias'])
        return self

    def summary(self):
        rows = []
        for name, info in sorted(self.people.items()):
            rows.append({'name': name,
                         'aliases': info.get('aliases') or [],
                         'surnames': info.get('surnames') or [],
                         'roles': info.get('roles') or [],
                         'meetings': info.get('meetings') or []})
        return rows


def build_roster(transcript_path, roster=None, meeting_id=None, min_support=2):
    '''把一场会议的逐字稿并进花名册，返回 (roster, report)。

    report: {'bind': {...}, 'evidence': {...}, 'unknown': [...], 'lines': N}
    '''
    lines = parse_transcript_md(transcript_path)
    roster = roster if roster is not None else Roster()
    addresses = extract_addresses(lines)
    res = bind_speakers(lines, roster=roster, addresses=addresses, min_support=min_support)
    mid = meeting_id or os.path.splitext(os.path.basename(transcript_path))[0]
    res['lines'] = len(lines)
    res['meeting_id'] = mid
    res['addresses'] = addresses
    roster.record_meeting(mid, res['bind'], addresses=addresses, person_of=res['bind'])
    return roster, res


def _main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(description='跨会议身份锚点：把会议说话人绑到稳定的人名')
    ap.add_argument('--transcript', required=True, help='纪要 markdown 路径')
    ap.add_argument('--roster', default=None, help='花名册 json 路径（读+更新）')
    ap.add_argument('--meeting-id', default=None, help='会议 id，默认用文件名')
    ap.add_argument('--min-support', type=int, default=2, help='弱锚点最少佐证次数')
    ap.add_argument('--dry-run', action='store_true', help='只报告，不写花名册')
    args = ap.parse_args(argv)

    lines = parse_transcript_md(args.transcript)
    if not lines:
        print('没解析出逐字稿行：', args.transcript)
        return 2

    roster = Roster.load(args.roster) if args.roster else Roster()
    res = bind_speakers(lines, roster=roster, min_support=args.min_support)
    mid = args.meeting_id or os.path.splitext(os.path.basename(args.transcript))[0]

    print('会议 %s：%d 行逐字稿，%d 个说话人' % (mid, len(lines), len(res['bind']) + len(res['unknown'])))
    for spk in list(res['bind']) + list(res['unknown']):
        e = res['evidence'].get(spk) or {}
        print('  %-10s -> %-8s  [%s]' % (spk, res['bind'].get(spk, '未定'), e.get('how', '无锚点')))

    if not args.dry_run and args.roster:
        roster.record_meeting(mid, res['bind'])
        roster.save()
        print('花名册已更新：%s（%d 人）' % (args.roster, len(roster.people)))
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(_main())