# -*- coding: utf-8 -*-
'''跨会议身份锚点（内容锚点）测试。

核心断言：
1. 强锚点（自称）-> 全名绑定
2. 弱锚点（**别人**用「姓+头衔」称呼**你**）-> 全名绑定
3. **提到别人 ≠ 说话人自己**（最常见的语义错误）
4. 姓氏有歧义 / 无锚点 / 佐证不足 -> **不定**，绝不瞎猜
5. 跨会议：花名册能把第二场的匿名簇号绑回第一场的人
'''

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.meeting.roster import (
    Roster, bind_speakers, extract_addresses, extract_anchors, parse_transcript_md)


MD_1955 = '/Users/evan/Documents/mynotebook/会议纪要/2026-12-12-1955-会议.md'
MD_2146 = '/Users/evan/Documents/mynotebook/会议纪要/2026-12-12-2146-会议.md'


def _lines(spk, text, t=0):
    return [{'t': t, 'spk': spk, 'text': text}]


def _roster(**people):
    data = {'people': {}}
    for name, sur in people.items():
        data['people'][name] = {'aliases': [], 'surnames': [sur], 'roles': [], 'meetings': []}
    return Roster(data=data)


# ---------- 强锚点 ----------
def test_self_intro_is_strong_anchor():
    a = extract_anchors(_lines('A', '大家好，我是摩尔线程董鹏飞，很高兴参加今天的访谈。'))
    assert a['A']['self'] == ['董鹏飞'], a


def test_org_prefix_stripped():
    a = extract_anchors(_lines('A', '我是南方科技大学教授马兆元。'))
    assert a['A']['self'] == ['马兆元'], a


def test_de_in_middle_not_truncated():
    '''「摩尔线程**的**董鹏飞」中间的「的」不能把名字截没。'''
    a = extract_anchors(_lines('A', '我是摩尔线程的董鹏飞。'))
    assert a['A']['self'] == ['董鹏飞'], a


def test_stop_char_inside_name_rejected():
    a = extract_anchors(_lines('A', '我是那个夏基金的人。'))
    assert not a['A']['self'], a


def test_role_name_is_not_identity():
    a = extract_anchors(_lines('发言人A', '大家好，我是主持人，今天由我来主持。'))
    assert not a['发言人A']['self'], a


def test_garbage_rejected():
    a = extract_anchors(_lines('A', '我是谁也不认识的那个人。'))
    assert not a['A']['self'], a


# ---------- 语义：提到别人 ≠ 说话人自己 ----------
def test_intro_of_other_does_not_bind_speaker():
    '''「分别是摩尔线程的董鹏飞、董总」里，董鹏飞不是主持人。'''
    a = extract_anchors(_lines('主持人', '我们今天邀请了两位嘉宾，分别是摩尔线程的董鹏飞、董总。'))
    assert not a['主持人']['self'], a


def test_intro_extracts_other_person_name():
    a = extract_anchors(_lines('主持人', '我们邀请了摩尔线程高级副总裁董鹏飞来参加访谈。'))
    assert '董鹏飞' in a['主持人']['mentioned_name'], a
    assert not a['主持人']['self'], a


def test_mention_is_not_vocative():
    '''「刚才马教授谈到了…」是提及第三人，不是呼语。'''
    evs = extract_addresses(_lines('主持人', '刚才马教授谈到了物理引擎的问题。'))
    assert evs == [], evs


def test_asking_other_person_does_not_bind_self():
    '''「请马教授讲讲」—— 被叫的是马教授，**不是**说话人。'''
    r = _roster(马兆元='马')
    res = bind_speakers(_lines('B', '请马教授再详细讲讲物理AI。'), roster=r)
    assert res['bind'] == {}, res
    assert res['unknown'] == ['B'], res


# ---------- 弱锚点：别人这样称呼你 ----------
def test_vocative_binds_addressee():
    '''A 呼语喊「马教授」，下一位发言人就是被叫的人。'''
    lines = [
        {'t': 0, 'spk': 'A', 'text': '我想请教一下马教授，您怎么看物理AI？'},
        {'t': 5, 'spk': 'B', 'text': '我觉得关键在于物理引擎的仿真能力。'},
    ]
    evs = extract_addresses(lines)
    assert len(evs) == 1, evs
    assert evs[0]['caller'] == 'A' and evs[0]['addressee'] == 'B', evs
    assert evs[0]['surname'] == '马', evs


def test_weak_anchor_needs_support():
    '''只被叫过一次 -> 证据不足，不定。'''
    r = _roster(马兆元='马')
    lines = [
        {'t': 0, 'spk': 'A', 'text': '我想请教一下马教授。'},
        {'t': 5, 'spk': 'B', 'text': '好的。'},
    ]
    res = bind_speakers(lines, roster=r)
    assert res['bind'] == {}, res
    assert res['evidence']['B']['how'] == '称呼证据不足', res


def test_weak_anchor_binds_with_support():
    r = _roster(马兆元='马')
    lines = [
        {'t': 0, 'spk': 'A', 'text': '我想请教一下马教授。'},
        {'t': 5, 'spk': 'B', 'text': '好的。'},
        {'t': 9, 'spk': 'A', 'text': '还想再请教一下马教授关于仿真的问题。'},
        {'t': 15, 'spk': 'B', 'text': '好，我再说说。'},
    ]
    res = bind_speakers(lines, roster=r)
    assert res['bind'].get('B') == '马兆元', res
    assert res['evidence']['B']['how'] == '称呼+花名册', res


def test_ambiguous_surname_not_bound():
    r = _roster(马兆元='马', 马文君='马')
    lines = [
        {'t': 0, 'spk': 'A', 'text': '我想请教一下马教授。'},
        {'t': 5, 'spk': 'B', 'text': '好的。'},
        {'t': 9, 'spk': 'A', 'text': '我还想请教一下马教授。'},
        {'t': 15, 'spk': 'B', 'text': '好。'},
    ]
    res = bind_speakers(lines, roster=r)
    assert 'B' not in res['bind'], res
    assert res['evidence']['B']['how'] == '称呼有歧义', res


# ---------- 不定就明确不定 ----------
def test_no_anchor_stays_unknown():
    res = bind_speakers(_lines('发言人A', '我们开始吧。'))
    assert res['bind'] == {}, res
    assert res['unknown'] == ['发言人A'], res


def test_roster_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'roster.json')
        r = Roster(path=p)
        r.add_person('董鹏飞', aliases=['董总'], roles=['嘉宾'])
        r.record_meeting('m1', {'发言人B': '董鹏飞'})
        r.save()
        r2 = Roster.load(p)
        assert '董鹏飞' in r2.people, r2.summary()
        assert r2.find_by_alias('董总') == ['董鹏飞'], r2.summary()
        assert r2.find_by_surname('董') == ['董鹏飞'], r2.summary()


# ---------- 真实会议 ----------
def test_real_1955_meeting():
    if not os.path.isfile(MD_1955):
        return
    lines = parse_transcript_md(MD_1955)
    assert len(lines) > 100, len(lines)
    res = bind_speakers(lines)
    b = res['bind']
    assert b.get('主持人') == '顾新峰', b
    assert b.get('董鹏飞') == '董鹏飞', b
    assert b.get('马兆元') == '马兆元', b


def test_real_1955_vocative_addressing():
    '''真实数据：主持人呼语「马教授」-> 马兆元，「董总」-> 董鹏飞。'''
    if not os.path.isfile(MD_1955):
        return
    lines = parse_transcript_md(MD_1955)
    evs = extract_addresses(lines)
    m = {}
    for e in evs:
        m.setdefault(e['surname'], set()).add(e['addressee'])
    assert m.get('马') == {'马兆元'}, m
    assert m.get('董') == {'董鹏飞'}, m


def test_real_2146_meeting_no_anchor():
    '''2146 场没有自我介绍 —— 必须一个都不认，不能瞎猜。'''
    if not os.path.isfile(MD_2146):
        return
    lines = parse_transcript_md(MD_2146)
    res = bind_speakers(lines)
    assert res['bind'] == {}, res
    assert set(res['unknown']) == {'发言人A', '发言人B'}, res


def test_cross_meeting_binding():
    '''跨会议：第二场用匿名标签，靠内容锚点绑回第一场的人。'''
    if not os.path.isfile(MD_1955):
        return
    m1 = parse_transcript_md(MD_1955)
    r = Roster()
    r.record_meeting('m1', bind_speakers(m1)['bind'])
    assert set(r.people) == {'顾新峰', '董鹏飞', '马兆元'}, r.summary()

    m2 = [
        {'t': 0, 'spk': 'A', 'text': '大家好，我是摩尔线程董鹏飞。'},
        {'t': 5, 'spk': 'B', 'text': '谢谢。我想请教一下马教授，您怎么看物理AI？'},
        {'t': 9, 'spk': 'C', 'text': '我觉得关键在于物理引擎的仿真能力。'},
        {'t': 20, 'spk': 'B', 'text': '那董总能不能用大白话讲一讲？'},
        {'t': 25, 'spk': 'A', 'text': '好，我举个例子。'},
        {'t': 30, 'spk': 'B', 'text': '我还想请教一下马教授关于仿真的问题。'},
        {'t': 35, 'spk': 'C', 'text': '关于仿真，我再补充一点。'},
    ]
    res = bind_speakers(m2, roster=r)
    b = res['bind']
    assert b.get('A') == '董鹏飞', b
    assert b.get('C') == '马兆元', b
    assert 'B' not in b, b
