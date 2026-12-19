# -*- coding: utf-8 -*-
"""小智服务台 —— 后台页面集合。

原来只有 /settings 一个页面，既要管会议配置，又要管热词、花名册，
还得塞下设备/通知/日志，越滚越大。这里按「左侧导航」拆成多页：

    /                    总览
    /meeting/settings    会议 · 运行配置
    /meeting/hotwords    会议 · 热词
    /meeting/roster      会议 · 花名册
    /meeting/minutes     会议 · 会议纪要目录
    /meeting/audit       会议 · 配置审计
    /devices             设备
    /notify              通知与屏幕
    /logs                日志

设计原则
--------
1. **只编辑运行时能生效的东西**（会议运行配置、热词、花名册）。
   模型/MQTT/OTA/网络这类改完要重启的，只读展示 + 给出文件路径，
   免得在后台一按就把自己锁在门外。
2. **写操作要凭据**。本机访问免 token；外网读受
   server.require_token_read 控制，写必须带 token（?token= / 头 / cookie）。
3. **token 登录一次到位**：`?token=xxx` 命中后种 HttpOnly cookie（xz_admin），
   并 302 到去掉 token 的干净地址，之后浏览器自动带上。
"""
import asyncio
import hashlib
import html
import hmac
import inspect
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime

from aiohttp import web

from core.meeting import hotwords as hotwords_mod
from core.meeting import runtime_settings as rs
from core.meeting.settings_view import _is_local, _read_token
from core.web.layout import page

# 行内「试听」按钮图标：线性小喇叭（比 emoji 干净，跟随按钮文字颜色）
# 总览/页面用的线性图标（24x24，stroke=currentColor，不用 emoji）
_ICONS = {
    "device": "<rect x='4' y='4' width='16' height='16' rx='3'/>"
              "<rect x='9' y='9' width='6' height='6' rx='1'/>",
    "bell": "<path d='M18 16H6l2-3v-4a4 4 0 0 1 8 0v4z'/>"
            "<path d='M10 19a2 2 0 0 0 4 0'/>",
    "spark": "<path d='M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z'/>",
    "speaker": "<path d='M11 5 6 9H2v6h4l5 4z'/>"
               "<path d='M15.5 8.5a5 5 0 0 1 0 7'/>"
               "<path d='M18.5 5.5a9 9 0 0 1 0 13'/>",
    "bolt": "<path d='M13 2 4 14h6l-1 8 9-12h-6z'/>",
    "radio": "<circle cx='12' cy='12' r='2'/>"
             "<path d='M7.5 7.5a6.4 6.4 0 0 0 0 9M16.5 7.5a6.4 6.4 0 0 1 0 9'/>",
    "calendar": "<rect x='3' y='5' width='18' height='16' rx='2'/>"
                "<path d='M8 3v4M16 3v4M3 10h18'/>",
}


def _icon(name):
    body = _ICONS.get(str(name), "")
    return ("<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' "
            "stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round' "
            "aria-hidden='true'>%s</svg>" % body)



_EDGE_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓（女）"),
    ("zh-CN-XiaoyiNeural", "晓伊（女）"),
    ("zh-CN-YunjianNeural", "云健（男）"),
    ("zh-CN-YunxiNeural", "云希（男）"),
    ("zh-CN-YunxiaNeural", "云夏（男·童声）"),
    ("zh-CN-YunyangNeural", "云扬（男·新闻）"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北（东北话）"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮（陕西话）"),
    ("zh-HK-HiuGaaiNeural", "曉佳（粤）"),
    ("zh-HK-HiuMaanNeural", "曉曼（粤）"),
    ("zh-HK-WanLungNeural", "雲龍（粤·男）"),
    ("zh-TW-HsiaoChenNeural", "曉臻（台）"),
    ("zh-TW-HsiaoYuNeural", "曉雨（台）"),
    ("zh-TW-YunJheNeural", "雲哲（台·男）"),
]


_PREVIEW_ICON = (
    "<svg viewBox='0 0 24 24' width='13' height='13' fill='none' "
    "stroke='currentColor' stroke-width='1.8' stroke-linecap='round' "
    "stroke-linejoin='round' aria-hidden='true'>"
    "<path d='M11 5 6 9H2v6h4l5 4z'/>"
    "<path d='M15.5 8.5a5 5 0 0 1 0 7'/>"
    "<path d='M18.5 5.5a9 9 0 0 1 0 13'/></svg>"
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(REPO_ROOT, "data")
ROSTER_PATH = os.path.join(DATA_DIR, "meeting_roster.json")
LOG_PATH = os.path.join(REPO_ROOT, "tmp", "server.log")
MINUTES_DIR = os.path.expanduser("~/Documents/mynotebook/会议纪要")
WATCHLIST_PATH = os.path.expanduser(
    "~/.openclaw/workspace/main/skills/stock-watch/watchlist.json")
CONFIG_YAML = os.path.join(DATA_DIR, ".config.yaml")
BIN_DIR = os.path.join(DATA_DIR, "bin")

COOKIE_NAME = "xz_admin"
COOKIE_MAX_AGE = 31536000  # 一年

# 位图参数：400x215、1bpp、行优先 MSB 在前、stride=50、bit=1 为黑
BMP_W, BMP_H, BMP_STRIDE = 400, 215, 50


def _esc(v) -> str:
    return html.escape("" if v is None else str(v))


def _fmt_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "--"
    if n >= 1048576:
        return "%.1f MB" % (n / 1048576.0)
    if n >= 1024:
        return "%.0f KB" % (n / 1024.0)
    return "%d B" % int(n)


def _ts(t: float) -> str:
    if not t:
        return "--"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def _rel(t: float) -> str:
    if not t:
        return "--"
    d = max(0, int(time.time() - t))
    if d < 60:
        return "%d 秒前" % d
    if d < 3600:
        return "%d 分钟前" % (d // 60)
    if d < 86400:
        return "%d 小时前" % (d // 3600)
    return "%d 天前" % (d // 86400)


# ---------------------------------------------------------------- 配置项描述

SETTING_FIELDS = [
    ("partial_asr", "partial 后端", "fun=老路径（累积重解，O(n²)）；sherpa=X-ASR 增量解码",
     "select", [("fun", "fun 老路径"), ("sherpa", "sherpa X-ASR 增量")]),
    ("energy_vad", "能量通道参与分段",
     "off=只用 silero；assist=离线长段用能量再切；fallback=实时兜底；primary=纯能量",
     "select", [("off", "off 关闭"), ("assist", "assist 离线再切"),
                ("fallback", "fallback 实时兜底"), ("primary", "primary 纯能量")]),
    ("energy_factor", "能量噪声门限系数", "门限 = 噪声底 10 分位 × 系数。×4 实测最优",
     "number", None),
    ("energy_silence_ms", "能量通道静音阈值(毫秒)", "连续静音多久算一句话说完（离线分段用）",
     "number", None),
    ("energy_split_max", "silero 长段再切阈值(秒)", "silero 段超过这么久就用能量边界再切",
     "number", None),
    ("energy_min_piece", "能量碎片并回阈值(秒)", "短于这个长度的碎片并进相邻段",
     "number", None),
    ("energy_fallback_sec", "实时切句兜底(秒)", "energy_vad=fallback 时 silero 切不出句子就让能量接管",
     "number", None),
    ("partial_interval", "partial 刷新间隔(秒)", "每多少秒推一次当前句到屏幕",
     "number", None),
    ("max_utt_stream", "流式单句最长(秒)", "兜底硬切上限，防止一直说话不出字",
     "number", None),
    ("silence_ms", "切句静音阈值(毫秒)", "连续静音多久算一句话说完",
     "number", None),
    # TTS 引擎 / 音色 统一在「模型」页配置（2026-12-19 起不再在这里重复展示）
]


# ---------------------------------------------------------------- 位图解码

def _bpp_to_png(raw: bytes) -> bytes:
    """把 400x215 1bpp 位图解成 8 位灰度 PNG（bit=1 为黑）。"""
    import struct
    import zlib

    rows = []
    for y in range(BMP_H):
        base = y * BMP_STRIDE
        line = bytearray()
        for x in range(BMP_W):
            idx = base + (x >> 3)
            byte = raw[idx] if idx < len(raw) else 0
            bit = (byte >> (7 - (x & 7))) & 1
            line.append(0 if bit else 255)
        rows.append(bytes(line))
    rawdata = b"".join(b"\x00" + r for r in rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", BMP_W, BMP_H, 8, 0, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(rawdata, 9))
    png += chunk(b"IEND", b"")
    return png


def _notify_service():
    """拿到本进程里的 NotifyService（没有就 None）。"""
    try:
        from core.notify import notify_server
        return notify_server.current_service()
    except Exception:
        return None


def _page_bitmap(service, key: str):
    """取某个分页的位图路径：5 分钟内的缓存直接用，过期才重渲染。"""
    try:
        from core.notify import pages as _pages
        if key not in _pages.PAGE_KEYS:
            return None
        root = service.store.root
        name = "demo.bin" if key == "overview" else ("page-%s.bin" % key)
        full = os.path.join(root, name)
        if os.path.isfile(full) and (time.time() - os.path.getmtime(full)) < 300:
            return full
        return service.page_screen_path(key)
    except Exception:
        return None


# ---------------------------------------------------------------- 主视图

_SCHEDULE_JS = r"""
window.addEventListener('DOMContentLoaded', function(){
  var JOBS = __JOBS__;
  var SKILLS = __SKILLS__;

  function cpost(p){
    postJSON('/api/cron', p).then(function(j){
      say(j.message || '已保存', true);
      setTimeout(function(){ location.reload(); }, 400);
    }).catch(function(err){ say('失败：' + err.message, false); });
  }

  function parseCron(expr){
    var p = String(expr || '').trim().split(/\s+/);
    if (p.length !== 5 || p[3] !== '*') return {freq:'custom'};
    if (!/^\d+$/.test(p[0]) || !/^\d+$/.test(p[1])) return {freq:'custom'};
    var mi = parseInt(p[0], 10), hh = parseInt(p[1], 10);
    if (mi > 59 || hh > 23) return {freq:'custom'};
    var clock = (hh < 10 ? '0' : '') + hh + ':' + (mi < 10 ? '0' : '') + mi;
    if (p[2] === '*' && p[4] === '*') return {freq:'daily', clock:clock};
    if (p[2] === '*' && p[4] === '1-5') return {freq:'weekdays', clock:clock};
    if (p[2] === '*' && /^[0-6](,[0-6])*$/.test(p[4]))
      return {freq:'weekly', clock:clock, days:p[4].split(',')};
    if (p[4] === '*' && /^\d+$/.test(p[2]))
      return {freq:'monthly', clock:clock, dom:p[2]};
    return {freq:'custom'};
  }

  function cronControlsHtml(p){
    var days = [['1','一'],['2','二'],['3','三'],['4','四'],['5','五'],['6','六'],['0','日']];
    var h = "<div id='" + p + "Box' style='display:flex;flex-wrap:wrap;gap:2px;align-items:center'>"
      + "<select id='" + p + "Freq' aria-label='重复频率'><option value='daily'>每天</option>"
      + "<option value='weekdays'>每个工作日</option><option value='weekly'>每周</option>"
      + "<option value='monthly'>每月</option><option value='custom'>自定义</option></select> "
      + "<span id='" + p + "Week' style='display:none'>";
    for (var i = 0; i < days.length; i++) {
      h += "<label style='white-space:nowrap'><input type='checkbox' class='cron-day' value='"
        + days[i][0] + "'>" + days[i][1] + "</label> ";
    }
    h += "</span><span id='" + p + "Month' style='display:none'><select id='" + p + "MonthDay' aria-label='每月几号'>";
    for (var d = 1; d <= 31; d++) h += "<option value='" + d + "'>" + d + "</option>";
    h += "</select>号</span> <input type='time' id='" + p + "Clock' value='08:00' "
      + "aria-label='时间' style='width:96px'>"
      + " <span id='" + p + "ExprWrap' style='display:none'><input type='text' id='" + p
      + "Expr' placeholder='0 8 * * 1-5' aria-label='自定义 cron 表达式' style='width:100px'></span>"
      + "<div class='muted' id='" + p + "Preview' style='flex-basis:100%'></div></div>";
    return h;
  }

  function buildCronFrom(p){
    var f = document.getElementById(p + 'Freq').value;
    if (f === 'custom') return (document.getElementById(p + 'Expr').value || '').trim();
    var clk = (document.getElementById(p + 'Clock').value || '').split(':');
    if (clk.length < 2) return '';
    var hh = parseInt(clk[0], 10), mm = parseInt(clk[1], 10);
    if (isNaN(hh) || isNaN(mm)) return '';
    if (f === 'daily') return mm + ' ' + hh + ' * * *';
    if (f === 'weekdays') return mm + ' ' + hh + ' * * 1-5';
    if (f === 'weekly') {
      var ds = [], bs = document.getElementById(p + 'Week').querySelectorAll('.cron-day');
      for (var i = 0; i < bs.length; i++) if (bs[i].checked) ds.push(bs[i].value);
      if (!ds.length) return '';
      return mm + ' ' + hh + ' * * ' + ds.join(',');
    }
    if (f === 'monthly') {
      return mm + ' ' + hh + ' ' + document.getElementById(p + 'MonthDay').value + ' * *';
    }
    return '';
  }

  function syncCron(p){
    var f = document.getElementById(p + 'Freq').value;
    document.getElementById(p + 'Week').style.display = f === 'weekly' ? '' : 'none';
    document.getElementById(p + 'Month').style.display = f === 'monthly' ? '' : 'none';
    document.getElementById(p + 'ExprWrap').style.display = f === 'custom' ? '' : 'none';
    document.getElementById(p + 'Clock').style.display = f === 'custom' ? 'none' : '';
    var pv = document.getElementById(p + 'Preview');
    if (pv) {
      var ex = buildCronFrom(p);
      pv.textContent = ex ? ('保存为：' + ex) : '';
    }
  }

  function setupCron(p, expr){
    var st = parseCron(expr);
    var fEl = document.getElementById(p + 'Freq');
    fEl.value = st.freq;
    if (st.clock) document.getElementById(p + 'Clock').value = st.clock;
    var bs = document.getElementById(p + 'Week').querySelectorAll('.cron-day');
    if (st.freq === 'weekly') {
      var set = st.days || [];
      for (var i = 0; i < bs.length; i++) bs[i].checked = set.indexOf(bs[i].value) >= 0;
    }
    if (st.freq === 'monthly' && st.dom) document.getElementById(p + 'MonthDay').value = st.dom;
    if (st.freq === 'custom') document.getElementById(p + 'Expr').value = expr || '';
    fEl.onchange = function(){ syncCron(p); };
    document.getElementById(p + 'Clock').onchange = function(){ syncCron(p); };
    document.getElementById(p + 'Expr').oninput = function(){ syncCron(p); };
    document.getElementById(p + 'MonthDay').onchange = function(){ syncCron(p); };
    for (var j = 0; j < bs.length; j++) bs[j].onchange = function(){ syncCron(p); };
    syncCron(p);
  }

  var btnCal = document.getElementById('btnSaveCal');
  if (btnCal) btnCal.onclick = function(){
    postJSON('/api/page-config', {values:{
      calendar_ttl: document.getElementById('calTtl').value,
      calendar_refresh_sec: document.getElementById('calRefresh').value
    }}).then(function(){ say('已保存', true); })
      .catch(function(e){ say('失败：' + e.message, false); });
  };

  document.getElementById('btnTestNotify').onclick = function(){
    var t = (document.getElementById('testText').value || '').trim()
      || '这是一条测试播报，收到请确认。';
    say('正在下发…', true);
    postJSON('/api/schedule/test', {text:t}).then(function(j){
      say(j.message || '已下发', true);
    }).catch(function(e){ say('失败：' + e.message, false); });
  };

  function syncForm(){
    var k = document.getElementById('jobKind').value;
    var a = document.getElementById('jobAction').value;
    document.getElementById('wrapCron').style.display = k === 'cron' ? '' : 'none';
    document.getElementById('wrapOnce').style.display = k === 'once' ? '' : 'none';
    document.getElementById('wrapSay').style.display = a === 'say' ? '' : 'none';
    document.getElementById('wrapSkill').style.display = a === 'skill' ? '' : 'none';
  }
  document.getElementById('jobKind').onchange = syncForm;
  document.getElementById('jobAction').onchange = syncForm;
  syncForm();
  setupCron('j', '');

  function skillOpts(sel){
    var h = '';
    for (var i = 0; i < SKILLS.length; i++) {
      var s = SKILLS[i];
      h += "<option value='" + s.id + "'" + (s.id === sel ? ' selected' : '') + ">"
        + String(s.name || s.id).replace(/</g, '&lt;') + "</option>";
    }
    return h;
  }

  function syncEdit(tr){
    var k = tr.querySelector('#eiKind').value;
    tr.querySelector('#eiCronBox').style.display = k === 'cron' ? '' : 'none';
    tr.querySelector('#eiOnceBox').style.display = k === 'once' ? '' : 'none';
    var a = tr.querySelector('#eiAction').value;
    tr.querySelector('#eiSay').style.display = a === 'say' ? '' : 'none';
    tr.querySelector('#eiSkill').style.display = a === 'skill' ? '' : 'none';
  }

  var trEditing = null;

  function startEdit(id, btn){
    if (trEditing) {
      if (trEditing !== btn.closest('tr')) location.reload();
      return;
    }
    var j = null;
    for (var i = 0; i < JOBS.length; i++) if (JOBS[i].id === id) { j = JOBS[i]; break; }
    if (!j) return;
    var tr = btn.closest('tr'), c = tr.cells;
    trEditing = tr;
    c[0].innerHTML = "<input type='text' id='eiName' aria-label='任务名称' style='width:130px'>";
    c[1].innerHTML = "<select id='eiKind' aria-label='触发类型'><option value='cron'>周期性</option><option value='once'>一次性</option></select>";
    c[2].innerHTML = "<span id='eiCronBox'>" + cronControlsHtml('ei') + "</span>"
      + "<span id='eiOnceBox' style='display:none'><input type='date' id='eiDate' aria-label='日期'> "
      + "<input type='time' id='eiTime' aria-label='时间' style='width:96px'></span>";
    c[3].innerHTML = "<select id='eiAction' aria-label='内容类型'><option value='say'>固定文本</option><option value='skill'>技能</option></select> "
      + "<input type='text' id='eiSay' aria-label='固定文本' style='width:160px'>"
      + "<select id='eiSkill' aria-label='技能' style='display:none'>" + skillOpts(j.skill || '') + "</select>";
    c[6].innerHTML = "<button class='btn mini' data-save-edit='" + id + "'>保存</button> "
      + "<button class='btn ghost mini' data-cancel-edit='1'>取消</button>";
    tr.querySelector('#eiName').value = j.name || '';
    if (j.once) {
      tr.querySelector('#eiKind').value = 'once';
      var p = (j.once || '').split(' ');
      tr.querySelector('#eiDate').value = p[0] || '';
      tr.querySelector('#eiTime').value = p[1] || '';
      setupCron('ei', '');
    } else {
      tr.querySelector('#eiKind').value = 'cron';
      setupCron('ei', j.expr || '');
    }
    if (j.say) {
      tr.querySelector('#eiAction').value = 'say';
      tr.querySelector('#eiSay').value = j.say || '';
    } else {
      tr.querySelector('#eiAction').value = 'skill';
      tr.querySelector('#eiSkill').value = j.skill || '';
    }
    tr.querySelector('#eiKind').onchange = function(){ syncEdit(tr); };
    tr.querySelector('#eiAction').onchange = function(){ syncEdit(tr); };
    syncEdit(tr);
  }

  function saveEdit(id, btn){
    var tr = btn.closest('tr');
    var n = (tr.querySelector('#eiName').value || '').trim();
    var k = tr.querySelector('#eiKind').value;
    var a = tr.querySelector('#eiAction').value;
    if (!n) { say('名称必填', false); return; }
    var job = {name:n};
    if (k === 'cron') {
      var ex = buildCronFrom('ei');
      if (!ex) { say('请选择时间，或补齐自定义 cron 表达式', false); return; }
      job.expr = ex;
    } else {
      var d = (tr.querySelector('#eiDate').value || '').trim();
      var tm = (tr.querySelector('#eiTime').value || '').trim();
      if (!d || !tm) { say('日期和时间都要填', false); return; }
      job.once = d + ' ' + tm;
    }
    if (a === 'say') {
      var s = (tr.querySelector('#eiSay').value || '').trim();
      if (!s) { say('固定文本必填', false); return; }
      job.say = s;
    } else {
      job.skill = tr.querySelector('#eiSkill').value;
    }
    say('正在保存…', true);
    postJSON('/api/cron', {action:'update', id:id, job:job}).then(function(){
      say('已保存', true);
      setTimeout(function(){ location.reload(); }, 400);
    }).catch(function(err){ say('失败：' + err.message, false); });
  }

  document.addEventListener('click', function(e){
    var tb = e.target.closest('[data-test-notify]');
    if (tb) {
      var t = tb.getAttribute('data-test-notify') || '';
      say('正在下发…', true);
      postJSON('/api/schedule/test', {text:t}).then(function(j){
        say(j.message || '已下发', true);
      }).catch(function(err){ say('失败：' + err.message, false); });
      return;
    }
    var ed = e.target.closest('[data-edit-cron]');
    if (ed) { startEdit(ed.getAttribute('data-edit-cron'), ed); return; }
    var sv = e.target.closest('[data-save-edit]');
    if (sv) { saveEdit(sv.getAttribute('data-save-edit'), sv); return; }
    var cc = e.target.closest('[data-cancel-edit]');
    if (cc) { location.reload(); return; }
    var tr = e.target.closest('[data-test-cron]');
    if (tr) {
      say('正在执行…（技能可能要十几秒）', true);
      postJSON('/api/cron', {action:'run', id:tr.getAttribute('data-test-cron')})
        .then(function(j){
          say(j.message || '已执行', true);
          setTimeout(function(){ location.reload(); }, 800);
        }).catch(function(err){ say('失败：' + err.message, false); });
      return;
    }
    var g = e.target.closest('[data-toggle-cron]');
    if (g) { cpost({action:'toggle', id:g.getAttribute('data-toggle-cron')}); return; }
    var dd = e.target.closest('[data-del-cron]');
    if (dd) {
      if (!confirm('删除这条？')) return;
      cpost({action:'delete', id:dd.getAttribute('data-del-cron')});
      return;
    }
  });

  document.getElementById('addJob').onclick = function(){
    var n = (document.getElementById('jobName').value || '').trim();
    var k = document.getElementById('jobKind').value;
    var a = document.getElementById('jobAction').value;
    if (!n) { say('先填名称', false); return; }
    var job = {name:n};
    if (k === 'cron') {
      var ex = buildCronFrom('j');
      if (!ex) { say('请选择时间，或补齐自定义 cron 表达式', false); return; }
      job.expr = ex;
    } else {
      var d = (document.getElementById('jobDate').value || '').trim();
      var tm = (document.getElementById('jobTime').value || '').trim();
      if (!d || !tm) { say('日期和时间都要填', false); return; }
      job.once = d + ' ' + tm;
    }
    if (a === 'say') {
      var s = (document.getElementById('jobSay').value || '').trim();
      if (!s) { say('固定文本必填', false); return; }
      job.say = s;
    } else {
      job.skill = document.getElementById('jobSkill').value;
    }
    cpost({action:'add', job:job});
  };

  var dEl = document.getElementById('jobDate');
  if (dEl && !dEl.value) {
    var nd = new Date();
    dEl.value = nd.getFullYear() + '-' + String(nd.getMonth() + 1).padStart(2, '0')
      + '-' + String(nd.getDate()).padStart(2, '0');
  }
});
"""



class AdminView:
    """小智服务台的页面集合。"""

    def __init__(self, config: dict = None):
        self.config = config or {}
        self.token = _read_token()
        server_cfg = self.config.get("server") or {}
        self.require_token_read = bool(server_cfg.get("require_token_read", False))

    # ---------------- 权限 ----------------

    def _token_ok(self, got: str) -> bool:
        return bool(got) and hmac.compare_digest(str(got), self.token)

    def _authorized(self, request, read: bool = False) -> bool:
        if _is_local(request):
            return True
        if read and not self.require_token_read:
            return True
        got = (request.query.get("token") or "").strip()
        if not got:
            got = (request.headers.get("X-Settings-Token") or "").strip()
        if not got:
            got = (request.cookies.get(COOKIE_NAME) or "").strip()
        return self._token_ok(got)

    def _clean_path(self, request) -> str:
        items = [(k, v) for k, v in request.rel_url.query.items() if k != "token"]
        if items:
            return request.path + "?" + "&".join("%s=%s" % (k, v) for k, v in items)
        return request.path

    def _login_page(self, request) -> str:
        body = (
            "<div class='err'><b>需要访问令牌。</b>"
            "令牌在服务器 <code>data/meeting_settings_token.txt</code>。"
            "填一次就会记住这台浏览器（HttpOnly cookie）。</div>"
            "<form method='get' action='%s'>"
            "<input type='text' name='token' placeholder='粘贴令牌' "
            "style='width:320px' autofocus>"
            "<button class='btn' type='submit'>进入</button></form>"
            "<p class='muted'>本机访问无需令牌；非本机写操作一律要令牌。</p>"
        ) % _esc(request.path)
        return page("需要令牌", "overview", body)

    async def _serve(self, request, active, fn):
        """统一入口：token 登录 → 落 cookie → 干净跳转；再判权限。"""
        qtok = (request.query.get("token") or "").strip()
        if qtok and self._token_ok(qtok):
            resp = web.HTTPFound(self._clean_path(request))
            resp.set_cookie(COOKIE_NAME, qtok, max_age=COOKIE_MAX_AGE,
                            httponly=True, samesite="Lax", path="/")
            return resp
        if not self._authorized(request, read=True):
            return web.Response(text=self._login_page(request),
                                content_type="text/html", status=403)
        try:
            body = fn()
            if inspect.isawaitable(body):
                body = await body
        except Exception as e:  # 单页出错不该把整个后台带崩
            body = page("出错了", active,
                        "<div class='err'>%s</div>" % _esc(e))
        return web.Response(text=body, content_type="text/html")

    # ---------------- 公共数据 ----------------

    def _devices(self) -> list:
        try:
            from core.notify import device_info
            return device_info.device_list()
        except Exception:
            return []

    def _minutes(self) -> list:
        out = []
        try:
            from core.meeting import minutes_view as mv
            for name in mv._scan_files():
                out.append({
                    "name": name,
                    "mid": mv._mid_for(name),
                    "summary": mv._summary_of(mv._read_meeting(name)),
                    "mtime": os.path.getmtime(os.path.join(mv.OUT_DIR, name))
                    if os.path.isfile(os.path.join(mv.OUT_DIR, name)) else 0,
                })
        except Exception:
            return []
        out.sort(key=lambda d: d["mtime"], reverse=True)
        return out

    def _roster(self) -> dict:
        try:
            from core.meeting.roster import Roster
            r = Roster.load(ROSTER_PATH)
            return {"people": r.summary(), "version": r.version}
        except Exception:
            return {"people": [], "version": 1}

    def _log_tail(self, lines: int = 400) -> tuple:
        try:
            size = os.path.getsize(LOG_PATH)
            with open(LOG_PATH, "rb") as f:
                f.seek(max(0, size - 400_000))
                text = f.read().decode("utf-8", "replace")
            rows = text.splitlines()[-lines:]
            return rows, size
        except Exception:
            return [], 0

    # ---------------- 总览 ----------------

    async def _overview(self) -> str:
        from core import cron_store, skills as sk_mod, voice_store
        from core.notify import pages as _pages
        cfg = self.config or {}
        devs = self._devices()
        online = [d for d in devs if d.get("online")]
        minutes = self._minutes()
        service = _notify_service()
        sel = cfg.get("selected_module") or {}
        llm_all = cfg.get("LLM") or {}

        # 当前模型（fallback 链显示主模型）
        lname = sel.get("LLM") or "-"
        lnode = llm_all.get(lname) or {}
        if str(lnode.get("type")) == "fallback":
            pri = lnode.get("primary")
            pnode = llm_all.get(pri) or {}
            model_val = str(pnode.get("model_name") or pri or "-")
            model_sub = "主 %s · 备用 %d" % (pri, len(lnode.get("fallback") or []))
        else:
            model_val = str(lnode.get("model_name") or lname)
            model_sub = str(lname)

        # 当前 TTS 引擎与音色
        eng = str(rs.get("tts_engine") or "config")
        tts_sel = sel.get("TTS") or "-"
        if eng == "edge" or (eng == "config" and tts_sel == "EdgeTTS"):
            ev = str(((cfg.get("TTS") or {}).get("EdgeTTS") or {}).get("voice") or "")
            tts_val = "Edge · " + (ev or "未配置")
        elif eng == "kokoro" or (eng == "config" and tts_sel == "KokoroLocalTTS"):
            tts_val = "Kokoro · sid %s" % rs.get_int("tts_kokoro_sid")
        else:
            clone = str(rs.get("tts_moss_clone") or "")
            if clone:
                c = voice_store.get(clone) or {}
                voice = str(c.get("name") or clone)
            else:
                voice = str(rs.get("tts_moss_voice")
                            or ((cfg.get("TTS") or {}).get("MossNanoTTS") or {})
                            .get("voice") or "Yuewen")
            tts_val = "MOSS · " + voice

        sk_all = sk_mod.load()
        sk_on = [s for s in sk_all if s.get("enabled", True)]
        today_jobs = []
        try:
            today_jobs = cron_store.todays()
        except Exception:
            today_jobs = []
        pending = [x for x in today_jobs if not x.get("fired")]

        cards = [
            ("在线设备", "device", "%d / %d" % (len(online), len(devs)),
             "", "/devices"),
            ("通知服务", "bell", "在线" if service else "未启动", "", "/notify"),
            ("当前模型", "spark", model_val, model_sub, "/llm"),
            ("当前音色", "speaker", tts_val, "", "/voice"),
            ("技能", "bolt", "%d / %d" % (len(sk_on), len(sk_all)),
             "启用 / 总数", "/skills"),
            ("今日播报", "radio", "%d 待播" % len(pending),
             "共 %d 条" % len(today_jobs), "/schedule"),
        ]
        cards_html = "".join(
            "<a class='card stat-card' href='%s'>"
            "<div class='stat-head'><span class='stat-ico'>%s</span>"
            "<span class='lbl'>%s</span></div>"
            "<div class='num sm'>%s</div>%s</a>"
            % (_esc(href), _icon(icon), _esc(lbl), _esc(val),
               ("<div class='lbl'>%s</div>" % _esc(sub)) if sub else "")
            for lbl, icon, val, sub, href in cards)

        try:
            events = await asyncio.to_thread(_pages.calendar_events, 6)
        except Exception:
            events = []
        ev_rows = ""
        for e in events:
            title = str(e.get("title") or "").strip()
            right = str(e.get("right") or "").strip()
            if not title or title == "今天没有日程":
                continue
            ev_rows += (
                "<div style='display:flex;gap:10px;padding:5px 0;"
                "border-bottom:1px solid var(--line-soft)'><span class='nowrap k' "
                "style='width:52px'>%s</span><span style='flex:1'>%s%s</span></div>"
                % (_esc(str(e.get("time") or "")), _esc(title),
                   ("<span class='muted'> · %s</span>" % _esc(right))
                   if right else ""))
        ev_html = ev_rows or "<div class='muted' style='margin-top:6px'>今天没有日程</div>"

        job_rows = ""
        for x in today_jobs:
            job_rows += (
                "<div style='display:flex;gap:8px;align-items:center;padding:5px 0;"
                "border-bottom:1px solid var(--line-soft)'><span class='nowrap k' "
                "style='width:52px'>%s</span><span style='flex:1'>%s</span>"
                "<span class='pill %s'>%s</span></div>"
                % (_esc(str(x.get("time") or "")), _esc(str(x.get("text") or "")),
                   "ok" if x.get("fired") else "",
                   "已播" if x.get("fired") else "待播"))
        job_html = job_rows or (
            "<div class='muted' style='margin-top:6px'>今天没有安排播报</div>")

        quick = (
            "<div class='card' style='display:block;line-height:2'>"
            "<div><span class='muted'>会议</span>　<a href='/meeting/minutes'>纪要</a> · "
            "<a href='/meeting/settings'>运行配置</a> · "
            "<a href='/meeting/hotwords'>热词</a> · "
            "<a href='/meeting/roster'>花名册</a></div>"
            "<div><span class='muted'>提醒</span>　<a href='/schedule'>定时与提醒</a> · "
            "<a href='/notify'>屏幕分页</a></div>"
            "<div><span class='muted'>能力</span>　<a href='/skills'>技能</a> · "
            "<a href='/mcp'>MCP</a> · <a href='/llm'>模型</a> · "
            "<a href='/voice'>音色库</a></div>"
            "<div><span class='muted'>数据</span>　<a href='/sources/weather'>天气</a> · "
            "<a href='/sources/news'>新闻</a> · <a href='/sources/stocks'>股市</a> · "
            "<a href='/music'>音乐</a> · "
            "<a href='/mail'>邮箱</a> · <a href='/devices'>设备</a> · "
            "<a href='/logs'>日志</a></div>"
            "</div>"
        )

        audit = rs.read_audit(5)
        audit_rows = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                _esc(a.get("ts")), _esc(a.get("action")),
                _esc(json.dumps(a.get("detail", {}), ensure_ascii=False)[:80]))
            for a in audit) or "<tr><td colspan='3' class='muted'>暂无记录</td></tr>"

        cal_title = ("<div class='card-title-row'><span class='stat-ico sm'>%s</span>"
                     "<span class='lbl'>今日日程</span></div>" % _icon("calendar"))
        job_title = ("<div class='card-title-row'><span class='stat-ico sm'>%s</span>"
                     "<span class='lbl'>今日播报</span></div>" % _icon("radio"))
        body = (
            "<div class='cards'>%s</div>"
            "<h2>今天</h2>"
            "<div class='cards'>"
            "<div class='card' style='flex:1 1 380px;display:block'>"
            "%s%s"
            "<div style='margin-top:6px'><a href='/schedule'>查看全部 →</a></div></div>"
            "<div class='card' style='flex:1 1 380px;display:block'>"
            "%s%s"
            "<div style='margin-top:6px'><a href='/schedule'>管理定时与提醒 →</a></div>"
            "</div></div>"
            "<h2>快速入口</h2>%s"
            "<h2>最近配置变更</h2>"
            "<table><tr><th>时间</th><th>动作</th><th>详情</th></tr>%s</table>"
        ) % (cards_html, cal_title, ev_html, job_title, job_html, quick,
             audit_rows)
        return page("总览", "overview", body)


    async def handle_overview(self, request):
        return await self._serve(request, "overview", self._overview)

    # ---------------- 会议 · 运行配置 ----------------

    def _settings_page(self) -> str:
        snap = rs.snapshot()
        src_txt = {"file": "配置文件", "env": "环境变量", "default": "内置默认"}

        def row(key, label, hint, kind, options):
            item = snap.get(key, {})
            val = item.get("value")
            src = item.get("source", "default")
            if kind == "select":
                opts = options
                if opts is None:
                    opts = [(v, v) for v in (rs.MOSS_TTS_VOICES or [])]
                o_html = "".join(
                    "<option value='%s'%s>%s</option>" % (
                        _esc(o), " selected" if str(val) == o else "", _esc(ol))
                    for o, ol in opts)
                ctrl = ("<select data-key='%s' aria-label='%s'>%s</select>"
                        % (_esc(key), _esc(label), o_html))
            elif kind == "number":
                ctrl = ("<input type='number' step='0.1' data-key='%s' "
                        "value='%s' aria-label='%s'>"
                        % (_esc(key), _esc(val), _esc(label)))
            else:
                ctrl = ("<input type='text' data-key='%s' value='%s' "
                        "aria-label='%s'>"
                        % (_esc(key), _esc(val), _esc(label)))
            return (
                "<tr><td class='k'>%s<div class='hint'>%s</div></td>"
                "<td>%s</td><td class='src'>%s</td>"
                "<td><button class='btn ghost mini' data-reset='%s'>清回默认</button>"
                "</td></tr>" % (_esc(label), _esc(hint), ctrl,
                               _esc(src_txt.get(src, src)), _esc(key)))

        rows = "".join(row(*f) for f in SETTING_FIELDS)
        body = (
            "<p class='muted'>写 <code>%s</code>，会议进程每次用的时候读它，"
            "不用重启服务。TTS 相关项要设备下次连接才生效。</p>"
            "<table><tr><th>配置项</th><th>值</th><th>来源</th><th></th></tr>"
            "%s</table>"
            "<p><button class='btn' id='saveSettings'>保存并生效</button> "
            "<button class='btn ghost' id='reload'>重载</button></p>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "document.getElementById('saveSettings').onclick=function(){"
            "var ch={};document.querySelectorAll('[data-key]').forEach(function(el){"
            "var k=el.getAttribute('data-key'),v=el.value;"
            "if(k==='silence_ms'||k==='energy_silence_ms'||k==='tts_kokoro_sid')"
            "v=parseInt(v,10);"
            "else if(k!=='partial_asr'&&k!=='energy_vad'&&k!=='tts_engine'"
            "&&k!=='tts_moss_voice')v=parseFloat(v);"
            "ch[k]=v;});"
            "postJSON('/settings/api',{action:'settings',changes:ch})"
            ".then(function(){say('配置已保存，立即生效',true);})"
            ".catch(function(e){say('保存失败：'+e.message,false);});};"
            "document.getElementById('reload').onclick=function(){location.reload();};"
            "document.addEventListener('click',function(e){"
            "var r=e.target.closest('[data-reset]');if(!r)return;"
            "var k=r.getAttribute('data-reset');"
            "postJSON('/settings/api',{action:'settings',changes:{},reset:[k]})"
            ".then(function(){say(k+' 已清回默认',true);setTimeout(function(){"
            "location.reload();},400);}).catch(function(e){say('失败：'+e.message,false);});"
            "});});</script>"
        ) % (_esc(rs.settings_path()), rows)
        return page("会议 · 运行配置", "settings", body)

    async def handle_settings(self, request):
        return await self._serve(request, "settings", self._settings_page)

    # ---------------- 会议 · 热词 ----------------

    def _hotwords_page(self) -> str:
        st = hotwords_mod.status()
        words = st["hotwords"]["words"]
        chips = "".join(
            "<span class='chip'>%s<button data-del='%s'>&times;</button></span>"
            % (_esc(w), _esc(w)) for w in words)
        if not chips:
            chips = "<span class='muted'>（空）</span>"
        errs = st["hotwords"]["errors"] + st["bpe_vocab"]["errors"]
        err_html = ""
        if errs:
            err_html = ("<div class='err'><b>校验未通过：</b><br>"
                        + "<br>".join(_esc(e) for e in errs[:20]) + "</div>")
        body = (
            "%s"
            "<p class='muted'>热词文件：<code>%s</code>　·　"
            "BPE 词表：<code>%s</code>　·　"
            "当前状态：<span class='pill %s'>%s</span></p>"
            "<div style='margin:10px 0'>%s</div>"
            "<p><input type='text' id='newWord' placeholder='新增热词，回车添加' "
            "aria-label='新增热词' style='width:260px'> "
            "<button class='btn' id='saveWords'>保存热词</button></p>"
            "<p class='muted'><b>下次会议生效</b>：当前会议的识别器已经加载好了。"
            "保存时先校验再写盘，并自动备份。</p>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "document.getElementById('saveWords').onclick=function(){"
            "var w=Array.from(document.querySelectorAll('#chips .chip'))"
            ".map(function(c){return c.firstChild.textContent.trim();});"
            "var nw=document.getElementById('newWord').value.trim();if(nw)w.push(nw);"
            "postJSON('/settings/api',{action:'hotwords',words:w})"
            ".then(function(j){say('热词已保存（'+((j.result||{}).count||w.length)+"
            "' 个），下次会议生效',true);document.getElementById('newWord').value='';"
            "setTimeout(function(){location.reload();},600);})"
            ".catch(function(e){say('保存失败：'+e.message,false);});};"
            "document.getElementById('newWord').onkeydown=function(e){"
            "if(e.key==='Enter')document.getElementById('saveWords').click();};"
            "document.addEventListener('click',function(e){"
            "var b=e.target.closest('[data-del]');if(!b)return;"
            "b.parentNode.removeChild(b);});});</script>"
        ) % (err_html, _esc(st["hotwords"]["path"]),
             _esc(st["bpe_vocab"]["path"]),
             "ok" if st["active"] else "",
             "已生效" if st["active"] else "未生效",
             chips)
        return page("会议 · 热词", "hotwords", body)

    async def handle_hotwords(self, request):
        return await self._serve(request, "hotwords", self._hotwords_page)

    # ---------------- 会议 · 花名册 ----------------

    def _roster_page(self) -> str:
        r = self._roster()
        people = r["people"]
        rows = []
        for p in people:
            aliases = "、".join(p.get("aliases") or []) or "--"
            surs = "、".join(p.get("surnames") or []) or "--"
            roles = "、".join(p.get("roles") or []) or "--"
            meets = p.get("meetings") or []
            rows.append(
                "<tr><td class='k'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td>%d 场</td>"
                "<td><button class='btn ghost mini' data-del='%s'>删除</button></td>"
                "</tr>" % (_esc(p.get("name")), _esc(aliases), _esc(surs),
                           _esc(roles), len(meets), _esc(p.get("name"))))
        if not rows:
            rows.append("<tr><td colspan='6' class='muted'>花名册还是空的</td></tr>")

        body = (
            "<p class='muted'>跨会议身份靠<b>内容锚点</b>认人（自称全名 / "
            "别人称呼你），不靠声纹。花名册文件：<code>%s</code></p>"
            "<table><tr><th>姓名</th><th>别名（称呼）</th><th>姓氏</th>"
            "<th>角色</th><th>出现</th><th></th></tr>%s</table>"
            "<h2>添加 / 修正</h2>"
            "<div class='cards'>"
            "<div class='card'><div class='lbl'>新增人员</div>"
            "<input type='text' id='npName' placeholder='姓名' "
            "aria-label='姓名' style='width:140px'> "
            "<input type='text' id='npAliases' placeholder='别名，逗号分隔' "
            "aria-label='别名' style='width:200px'> "
            "<button class='btn mini' id='addPerson'>添加</button></div>"
            "<div class='card'><div class='lbl'>新增别名</div>"
            "<input type='text' id='alName' placeholder='姓名' aria-label='姓名' "
            "style='width:120px'> "
            "<input type='text' id='alAlias' placeholder='如 董总' aria-label='别名' "
            "style='width:120px'> "
            "<button class='btn mini' id='addAlias'>添加</button></div>"
            "</div>"
            "<p class='muted'>改名 = 删掉旧人再新增；纪要里的说话人标签靠别名匹配，"
            "所以别名要写「别人怎么称呼你」。</p>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "function call(payload,okMsg){"
            "postJSON('/api/roster',payload).then(function(){say(okMsg,true);"
            "setTimeout(function(){location.reload();},500);})"
            ".catch(function(e){say('失败：'+e.message,false);});}"
            "document.getElementById('addPerson').onclick=function(){"
            "var n=document.getElementById('npName').value.trim();"
            "if(!n){say('请填姓名',false);return;}"
            "var a=document.getElementById('npAliases').value.split(/[,，;；]/)"
            ".map(function(x){return x.trim();}).filter(Boolean);"
            "call({action:'add_person',name:n,aliases:a},'已添加 '+n);};"
            "document.getElementById('addAlias').onclick=function(){"
            "var n=document.getElementById('alName').value.trim();"
            "var al=document.getElementById('alAlias').value.trim();"
            "if(!n||!al){say('姓名和别名都要填',false);return;}"
            "call({action:'add_alias',name:n,alias:al},'已记下：'+n+' = '+al);};"
            "document.addEventListener('click',function(e){"
            "var b=e.target.closest('[data-del]');if(!b)return;"
            "call({action:'remove_person',name:b.getAttribute('data-del')},'已删除');}"
            ");});</script>"
        ) % (_esc(ROSTER_PATH), "".join(rows))
        return page("会议 · 花名册", "roster", body)

    async def handle_roster(self, request):
        return await self._serve(request, "roster", self._roster_page)

    async def handle_roster_api(self, request):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, **self._roster()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)

        from core.meeting.roster import Roster
        r = Roster.load(ROSTER_PATH)
        action = payload.get("action")
        name = (payload.get("name") or "").strip()
        if action == "add_person":
            if not name:
                return web.json_response({"ok": False, "errors": ["姓名不能为空"]},
                                         status=400)
            aliases = payload.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [x.strip() for x in aliases.split(",") if x.strip()]
            r.add_person(name, aliases=[str(a).strip() for a in aliases if a])
            msg = "已添加 %s" % name
        elif action == "add_alias":
            alias = (payload.get("alias") or "").strip()
            if not name or not alias:
                return web.json_response(
                    {"ok": False, "errors": ["姓名和别名都要填"]}, status=400)
            r.add_alias(name, alias)
            msg = "已记下 %s = %s" % (name, alias)
        elif action == "remove_person":
            if name not in r.people:
                return web.json_response({"ok": False, "errors": ["没有这个人"]},
                                         status=404)
            r.people.pop(name, None)
            msg = "已删除 %s" % name
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

        try:
            if os.path.isfile(ROSTER_PATH):
                bak = ROSTER_PATH + ".bak." + time.strftime("%Y%m%d%H%M%S")
                with open(ROSTER_PATH, "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            r.save(ROSTER_PATH)
        except Exception as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        rs.audit("roster", msg)
        return web.json_response({"ok": True, "message": msg, **self._roster()})

    # ---------------- 记忆 ----------------

    def _memory_page(self) -> str:
        from core import local_memory as lm
        items = lm.list_items()
        s = lm.load_settings()
        rows = []
        for it in items:
            ts = float(it.get("updated") or it.get("created") or 0)
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "--"
            src = str(it.get("source") or "")
            src_txt = "手动" if src == "manual" else ("自动" if src.startswith("auto") else (src or "手动"))
            tags = " ".join("<span class='pill'>%s</span>" % _esc(t)
                            for t in (it.get("tags") or []))
            rows.append(
                "<tr><td style='white-space:normal'>%s"
                "<div class='muted'>%s · %s</div></td>"
                "<td>%s</td><td style='white-space:nowrap'>%s</td>"
                "<td style='white-space:nowrap'>"
                "<button class='btn ghost mini' data-medit='%s' "
                "data-text='%s'>编辑</button> "
                "<button class='btn danger mini' data-mdel='%s'>删除</button>"
                "</td></tr>" % (
                    _esc(it.get("text")), _esc(src_txt), _esc(when),
                    tags or "<span class='muted'>-</span>", _esc(when),
                    _esc(it.get("id")), _esc(it.get("text")),
                    _esc(it.get("id"))))
        if not rows:
            rows.append("<tr><td colspan='4' class='muted'>还没有记忆。"
                        "可以直接对设备说「记住……」或在上方手动添加。</td></tr>")
        checked = " checked" if s.get("auto_extract", True) else ""
        body = (
            "<p class='muted'>长期记忆保存在 <code>data/memories.json</code>；"
            "对话时会按相关度取若干条注入。语音说「记住…」/「忘掉…」会调用工具写入或删除。"
            "<a href='/memory/meetings'>→ 会议知识库</a></p>"
            "<div class='card'>"
            "<div style='display:flex;gap:14px;align-items:center;flex-wrap:wrap'>"
            "<label><input type='checkbox' id='memAuto'" + checked + "> "
            "对话结束时自动提炼长期记忆</label>"
            "<label>最多 <input id='memMax' type='number' min='10' max='1000' "
            "value='%d' style='width:72px'> 条</label>"
            "<button class='btn' id='memSetSave'>保存设置</button>"
            "<span class='muted'>当前 %d 条</span>"
            "</div>"
            "<div style='margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap'>"
            "<input id='memNew' placeholder='例如：用户的车停在 B2 区' "
            "style='width:320px'>"
            "<button class='btn' id='memAdd'>添加记忆</button>"
            "</div></div>"
            "<h2>记忆列表</h2>"
            "<table><colgroup><col style='width:52%%'>"
            "<col style='width:20%%'><col style='width:12%%'>"
            "<col style='width:16%%'></colgroup>"
            "<tr><th>内容</th><th>标签</th><th>时间</th>"
            "<th>操作</th></tr>%s</table>"
            "<script>"
            "function memPost(p){return postJSON('/api/memory',p);}"
            "function memReload(msg){say(msg,true);setTimeout(function(){location.reload();},350);}"
            "document.getElementById('memAdd').onclick=function(){"
            "var t=document.getElementById('memNew').value.trim();"
            "if(!t){say('请输入内容',false);return;}"
            "memPost({action:'add',text:t}).then(function(){memReload('已添加');})"
            ".catch(function(e){say(e.message||String(e),false);});};"
            "document.getElementById('memSetSave').onclick=function(){"
            "memPost({action:'settings',"
            "auto_extract:document.getElementById('memAuto').checked,"
            "max_items:parseInt(document.getElementById('memMax').value,10)||200})"
            ".then(function(){memReload('设置已保存');})"
            ".catch(function(e){say(e.message||String(e),false);});};"
            "document.querySelectorAll('[data-medit]').forEach(function(b){"
            "b.onclick=function(){var t=prompt('编辑记忆',b.getAttribute('data-text'));"
            "if(t===null)return;t=t.trim();if(!t)return;"
            "memPost({action:'update',id:b.getAttribute('data-medit'),text:t})"
            ".then(function(){memReload('已更新');})"
            ".catch(function(e){say(e.message||String(e),false);});};});"
            "document.querySelectorAll('[data-mdel]').forEach(function(b){"
            "b.onclick=function(){if(!confirm('删除这条记忆？'))return;"
            "memPost({action:'delete',id:b.getAttribute('data-mdel')})"
            ".then(function(){memReload('已删除');})"
            ".catch(function(e){say(e.message||String(e),false);});};});"
            "</script>"
        ) % (int(s.get("max_items") or 200), len(items), "".join(rows))
        return page("长期记忆", "memory_facts", body)

    def _meeting_kb_page(self) -> str:
        from core.meeting import kb
        try:
            st = kb.stats()
        except Exception as e:
            st = {"meetings": 0, "chunks": 0, "db": str(e)}
        body = (
            "<p class='muted'>会议知识库索引 <code>%s</code> 下的会议纪要（含逐字稿原话），"
            "已索引 <b>%d</b> 场会议、<b>%d</b> 个片段。语音问「上次会上提到…」"
            "会调用 search_minutes 检索。</p>"
            "<p class='muted'>索引文件：<code>%s</code>；会议结束生成纪要时会自动入库，"
            "这里也可以手动重建。<a href='/memory'>← 长期记忆</a></p>"
            "<div class='card'>"
            "<div style='display:flex;gap:8px;align-items:center;flex-wrap:wrap'>"
            "<button class='btn ghost mini' id='kbRebuild'>重建索引</button>"
            "<input id='kbQ' placeholder='输入关键词，如：算力 / 待办 / 出口管制' "
            "style='width:300px'>"
            "<button class='btn' id='kbGo'>搜索测试</button>"
            "<span class='muted' id='kbStat'></span></div>"
            "<div id='kbRes' style='margin-top:10px'></div></div>"
            "<script>"
            "document.getElementById('kbRebuild').onclick=function(){"
            "if(!confirm('重建整个会议知识库索引？'))return;"
            "postJSON('/api/meeting-kb/rebuild',{}).then(function(j){"
            "say('已重建，共 '+j.stats.meetings+' 场 / '+j.stats.chunks+' 片段',true);"
            "setTimeout(function(){location.reload();},500);"
            "}).catch(function(e){say(e.message||String(e),false);});};"
            "document.getElementById('kbGo').onclick=function(){"
            "var q=document.getElementById('kbQ').value.trim();"
            "var box=document.getElementById('kbRes');"
            "var st=document.getElementById('kbStat');"
            "if(!q){st.textContent='请输入关键词';return;}"
            "st.textContent='搜索中…';box.innerHTML='';"
            "fetch('/api/meeting-kb/search?q='+encodeURIComponent(q))"
            ".then(function(r){return r.json();}).then(function(j){"
            "if(!j.ok)throw new Error((j.errors||['搜索失败']).join('；'));"
            "st.textContent='找到 '+j.hits.length+' 条';"
            "if(!j.hits.length)return;"
            "var tb=document.createElement('table');"
            "var hr=tb.insertRow();['会议','部分','内容'].forEach(function(h){"
            "var th=document.createElement('th');th.textContent=h;hr.appendChild(th);});"
            "j.hits.forEach(function(h){"
            "var tr=tb.insertRow();"
            "tr.insertCell().textContent=(h.title||'')+'（'+(h.date||'')+'）';"
            "tr.insertCell().textContent=h.section||'';"
            "tr.insertCell().textContent=h.snippet||'';});"
            "box.appendChild(tb);wrapTables(box);"
            "}).catch(function(e){st.textContent=e.message||String(e);});};"
            "</script>"
        ) % (_esc(st.get("dir", "")), int(st.get("meetings") or 0),
             int(st.get("chunks") or 0), _esc(st.get("db", "")))
        return page("会议知识库", "meeting_kb", body)

    # ---------------- 会议 · 纪要目录 ----------------

    def _minutes_page(self, page_no=1) -> str:
        mins = self._minutes()
        per = 12
        total = len(mins)
        try:
            pg = max(1, int(page_no or 1))
        except Exception:
            pg = 1
        pages = max(1, (total + per - 1) // per)
        pg = min(pg, pages)
        chunk = mins[(pg - 1) * per: pg * per]

        def _title(name):
            base = re.sub(r"\.md$", "", str(name or ""))
            m = re.match(r"^(\d{4}-\d{2}-\d{2})[-_](\d{2})(\d{2})[-_](.+)$", base)
            if m:
                d, hh, mm, rest = m.groups()
                label = "会议纪要" if rest in ("会议", "meeting") else rest
                return "%s %s:%s · %s" % (d, hh, mm, label)
            return base

        from core.meeting import share_link
        cards = []
        for m in chunk:
            href = share_link.signed_path(m["mid"])
            qr_src = share_link.signed_path(m["mid"], "/qr.png")
            cards.append(
                "<a class='card min-card' href='%s'>"
                "<div class='min-top'><div class='min-head'>"
                "<div class='min-title'>%s</div>"
                "<div class='min-meta'>更新于 %s · %s</div></div>"
                "<img class='min-qr' src='%s' alt='手机扫码打开' "
                "title='手机扫码打开' loading='lazy'></div>"
                "<div class='min-ex'>%s</div>"
                "<div class='min-foot'><span class='muted'>%s</span>"
                "<span>阅读全文 →</span></div></a>"
                % (_esc(href), _esc(_title(m["name"])),
                   _esc(_ts(m["mtime"])), _esc(_rel(m["mtime"])), _esc(qr_src),
                   _esc(m["summary"][:240] or "（没有摘要）"), _esc(m["name"])))

        pager = ""
        if pages > 1:
            prev_link = ("<a class='btn ghost mini' href='/meeting/minutes?page=%d'>"
                         "← 上一页</a>" % (pg - 1)) if pg > 1 else (
                         "<span class='btn ghost mini' style='opacity:.4'>← 上一页</span>")
            next_link = ("<a class='btn ghost mini' href='/meeting/minutes?page=%d'>"
                         "下一页 →</a>" % (pg + 1)) if pg < pages else (
                         "<span class='btn ghost mini' style='opacity:.4'>下一页 →</span>")
            pager = ("<div class='pager'>%s <span>第 %d / %d 页 · 共 %d 份</span> %s</div>"
                     % (prev_link, pg, pages, total, next_link))

        body = (
            "<p class='muted'>共 %d 份纪要，目录：<code>%s</code>。"
            "点卡片看详情（<code>/m/&lt;id&gt;</code> 短链保留，设备二维码指向它）。</p>"
            "<div class='min-grid'>%s</div>%s"
        ) % (total, _esc(MINUTES_DIR),
             "".join(cards) or (
                 "<div class='card' style='display:block'><p class='muted'>"
                 "还没有会议纪要</p></div>"), pager)
        return page("会议 · 会议纪要", "minutes", body)


    async def handle_minutes(self, request):
        pg = request.query.get("page") or "1"
        return await self._serve(request, "minutes", lambda: self._minutes_page(pg))

    # ---------------- 会议 · 审计 ----------------

    def _audit_page(self) -> str:
        records = rs.read_audit(200)
        rows = "".join(
            "<tr><td>%s</td><td>%s</td><td><span class='pill %s'>%s</span></td>"
            "<td>%s</td></tr>" % (
                _esc(a.get("ts")), _esc(a.get("action")),
                "ok" if a.get("ok") else "bad",
                "成功" if a.get("ok") else "失败",
                _esc(json.dumps(a.get("detail", {}), ensure_ascii=False)[:200]))
            for a in records)
        if not rows:
            rows = "<tr><td colspan='4' class='muted'>暂无审计记录</td></tr>"
        body = (
            "<p class='muted'>审计文件：<code>data/meeting_settings_audit.log</code>"
            "（JSONL，新的在前，最多显示 200 条）。</p>"
            "<table><tr><th>时间</th><th>动作</th><th>结果</th><th>详情</th></tr>"
            "%s</table>"
        ) % rows
        return page("会议 · 配置审计", "audit", body)

    async def handle_audit(self, request):
        return await self._serve(request, "audit", self._audit_page)

    # ---------------- 设备 ----------------

    # ---------------- 设备 · 固件 ----------------

    def _firmware_list(self) -> list:
        """data/bin 里的固件包：[{model, version, filename, size, mtime}]，版本倒序。"""
        out = []
        try:
            import glob
            for p in glob.glob(os.path.join(BIN_DIR, "*.bin")):
                fname = os.path.basename(p)
                m = re.match(r"^(.+?)_([0-9][A-Za-z0-9.\-_]*)\.bin$", fname)
                if not m:
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out.append({
                    "model": m.group(1),
                    "version": m.group(2),
                    "filename": fname,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
        except Exception:
            pass
        out.sort(key=lambda x: [int(n) for n in re.findall(r"\d+", x["version"])],
                 reverse=True)
        return out

    def _gateway_cfg(self) -> dict:
        return (self.config.get("notify") or {}).get("gateway") or {}

    def _gateway_signature_key(self) -> str:
        gw = self._gateway_cfg()
        if gw.get("signature_key"):
            return str(gw.get("signature_key"))
        env = os.path.expanduser("~/Documents/esp32/xiaozhi-mqtt-gateway/.env")
        try:
            with open(env, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MQTT_SIGNATURE_KEY="):
                        return line.split("=", 1)[1].strip()
        except Exception:
            pass
        return ""

    def _device_client_id(self, device_id: str, model: str = "") -> str:
        """设备在 MQTT 网关里的 client_id（GID_<model>@@@<mac>@@@<mac>）。"""
        gw = self._gateway_cfg()
        cid = str(gw.get("client_id") or "")
        mac = device_id.replace(":", "_")
        if cid and mac.lower() in cid.lower():
            return cid
        if model:
            gid = "GID_" + model.replace(":", "_").replace(" ", "_")
            return "%s@@@%s@@@%s" % (gid, mac, mac)
        return ""

    async def _device_tool_call(self, device_id: str, tool: str, args: dict):
        """经设备当前的 WebSocket 连接（registry）下发一次 MCP 工具调用。"""
        if not device_id:
            return {"success": False, "error": "缺少设备 ID"}
        from core.notify.registry import registry
        conn = registry.get(device_id)
        if conn is None:
            return {"success": False, "error": "设备不在线（没有 WebSocket 连接）"}
        mcp_client = getattr(conn, "mcp_client", None)
        if mcp_client is None:
            return {"success": False, "error": "设备 MCP 客户端未初始化"}
        try:
            if not await mcp_client.is_ready():
                return {"success": False, "error": "设备 MCP 客户端尚未就绪"}
            # 直接发 MCP tools/call：设备上 user-only 的工具（self.reboot /
            # self.upgrade_firmware）不在 LLM 可见的 tools/list 里，但 tools/call 能调。
            from core.providers.tools.device_mcp.mcp_handler import send_mcp_message
            tool_call_id = await mcp_client.get_next_id()
            fut = asyncio.get_running_loop().create_future()
            await mcp_client.register_call_result_future(tool_call_id, fut)
            await send_mcp_message(conn, {
                "jsonrpc": "2.0", "id": tool_call_id, "method": "tools/call",
                "params": {"name": tool, "arguments": args or {}},
            })
            try:
                raw = await asyncio.wait_for(fut, timeout=20)
            except asyncio.TimeoutError:
                # 设备可能已执行（reboot 时主循环被占住，回执常常发不出来）——
                # 超时不算失败，按「已下发」返回。
                return {"success": True, "data": "no-response（设备未回执）"}
            if isinstance(raw, dict) and raw.get("isError") is True:
                return {"success": False,
                        "error": str(raw.get("error") or "工具调用返回错误")}
            content = raw.get("content") if isinstance(raw, dict) else None
            if isinstance(content, list) and content and isinstance(content[0], dict):
                return {"success": True, "data": content[0].get("text")}
            return {"success": True, "data": str(raw)}
        except Exception as e:
            return {"success": False, "error": str(e)[:200]}
    def _firmware_url(self, filename: str) -> str:
        try:
            from core.utils.util import get_vision_url
            base = get_vision_url(self.config)
            return base.replace("/mcp/vision/explain",
                                "/xiaozhi/ota/download/" + filename)
        except Exception:
            return ""

    def _devices_page(self) -> str:
        devs = self._devices()
        fws = self._firmware_list()

        def vtuple(v):
            return [int(n) for n in re.findall(r"\d+", str(v or ""))] or [0]

        latest_by_model = {}
        for f in fws:
            latest_by_model.setdefault(f["model"], f)

        rows = []
        for d in devs:
            did = str(d.get("device_id") or "")
            model = str(d.get("model") or "")
            version = str(d.get("version") or "")
            latest = latest_by_model.get(model)
            if latest is None and len(latest_by_model) == 1:
                latest = list(latest_by_model.values())[0]
            upd = bool(latest and vtuple(latest["version"]) > vtuple(version))
            ops = ("<button class='btn ghost mini' data-reboot='%s'>重启</button>"
                   % _esc(did))
            if upd:
                ops += (" <button class='btn mini' data-upgrade='%s' "
                        "data-file='%s'>升级到 %s</button>"
                        % (_esc(did), _esc(latest["filename"]),
                           _esc(latest["version"])))
            rows.append(
                "<tr><td class='k'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td><span class='pill %s'>%s</span></td><td>%s</td>"
                "<td>%s</td></tr>" % (
                    _esc(did), _esc(model or "--"), _esc(d.get("ip")),
                    _esc(version),
                    "ok" if d.get("online") else "",
                    "在线" if d.get("online") else "离线",
                    _esc(_rel(d.get("ts"))), ops))
        if not rows:
            rows.append("<tr><td colspan='7' class='muted'>"
                        "还没有登记到设备（设备开机时会发 OTA 请求）</td></tr>")

        frows = []
        for f in fws:
            frows.append(
                "<tr><td>%s</td><td class='k'>%s</td><td>%s</td>"
                "<td class='muted'>%s</td>"
                "<td><button class='btn ghost mini' data-file='%s'>刷此版本</button>"
                "</td></tr>" % (
                    _esc(f["model"]), _esc(f["version"]),
                    _esc("%.2f MB" % (f["size"] / 1048576.0)),
                    _esc(_ts(f["mtime"])), _esc(f["filename"])))
        if not frows:
            frows.append("<tr><td colspan='5' class='muted'>"
                         "data/bin 里没有固件包</td></tr>")

        dev_opts = "".join(
            "<option value='%s'>%s（%s）</option>"
            % (_esc(d.get("device_id")), _esc(d.get("device_id")),
               _esc(d.get("version") or "--")) for d in devs)

        service = _notify_service()
        indoor = ""
        if service is not None and getattr(service, "indoor", None):
            indoor = ("<p class='muted'>设备上报室内环境：温度 %s　湿度 %s</p>"
                      % (_esc(service.indoor.get("temp")),
                         _esc(service.indoor.get("humi"))))
        body = (
            "%s<table><tr><th>设备 ID</th><th>型号</th><th>IP</th><th>固件</th>"
            "<th>状态</th><th>最后活动</th><th>操作</th></tr>%s</table>"
            "<p class='muted'>设备信息来自 OTA 登记簿 "
            "<code>data/device_versions.json</code>（设备开机时上报）+ "
            "拉取分页位图的来源 IP 反推。</p>"
            "<div class='tabs'>"
            "<button class='tab on' id='tabBtnLocal'>本机固件（%d）</button>"
            "<button class='tab' id='tabBtnHub'>社区包</button>"
            "</div>"
            "<div id='tabLocal'>"
            "<p class='muted'>data/bin 里的固件。刷固件走设备 MCP 工具 "
            "<code>self.upgrade_firmware</code>：设备从本机下载 .bin 刷写并重启，"
            "约 1–2 分钟不可用。<b>先选设备</b>：</p>"
            "<p><select id='fwDev' aria-label='选择设备' style='min-width:280px'>"
            "%s</select></p>"
            "<table><tr><th>型号</th><th>版本</th><th>大小</th><th>时间</th>"
            "<th>操作</th></tr>%s</table>"
            "</div>"
            "<div id='tabHub' style='display:none'>"
            "<p class='muted'>来自 <a href='https://hub.waveshare.net/devices/"
            "ESP32-S3-RLCD-4.2' target='_blank' rel='noopener'>微雪固件社区</a>"
            "（hub.waveshare.net）的社区包，实时拉取、缓存 10 分钟。"
            "社区包多是<b>全量镜像</b>（从 0x0 烧），不能走设备的 OTA 通道，"
            "要点「去烧录」在电脑上用 Chrome/Edge 的 WebSerial（USB 直连）烧录。"
            "本机 OTA 只认 data/bin 里按 <code>型号_版本.bin</code> 命名、"
            "只含 app 分区的包。</p>"
            "<div id='hubList' class='muted'>点开加载…</div>"
            "<div id='hubMsg' class='muted' style='margin-top:8px'></div>"
            "</div>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var HUB_KEY='esp32-s3-rlcd-4.2';"
            "var local=document.getElementById('tabLocal'),"
            "hub=document.getElementById('tabHub'),"
            "bl=document.getElementById('tabBtnLocal'),"
            "bh=document.getElementById('tabBtnHub');"
            "function showLocal(){local.style.display='';"
            "hub.style.display='none';bl.className='tab on';bh.className='tab';}"
            "function showHub(){local.style.display='none';"
            "hub.style.display='';bl.className='tab';bh.className='tab on';"
            "loadHub();}"
            "bl.onclick=showLocal;bh.onclick=showHub;"
            "function esc(s){return String(s==null?'':s).replace(/[&<>\"]/g,"
            "function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;',"
            "'\"':'&quot;'}[c];});}"
            "var hubLoaded=false;"
            "function loadHub(){if(hubLoaded)return;"
            "var box=document.getElementById('hubList');"
            "box.textContent='加载中…';"
            "fetch('/api/hub/projects?device='+encodeURIComponent(HUB_KEY))"
            ".then(function(r){return r.json();})"
            ".then(function(j){"
            "if(!j.ok){box.textContent='加载失败：'+(j.errors||[]).join('；');return;}"
            "var ps=j.projects||[];"
            "if(!ps.length){box.textContent='没有找到社区包';return;}"
            "var h='<table><tr><th>项目</th><th>作者</th><th>固件</th>"
            "<th>烧录次数</th><th></th></tr>';"
            "ps.forEach(function(p){"
            "var fw=(p.firmwares||[]).map(function(f){"
            "return '<div style=\"margin:2px 0\">'+esc(f.file_name)"
            "+(f.size?'（'+(f.size/1048576).toFixed(2)+' MB）':'')"
            "+' <button class=\"btn ghost mini\" data-hubfile=\"'+esc(f.id)"
            "+'\" data-code=\"'+esc(p.code)+'\">下载</button></div>';"
            "}).join('')||'—';"
            "h+='<tr><td class=\"k\">'+esc(p.title)"
            "+(p.official?' <span class=\"pill ok\">官方</span>':'')"
            "+'<div class=\"hint\">'+esc(String(p.summary||'').slice(0,70))"
            "+'</div></td><td>'+esc(p.author)+'</td><td>'+fw+'</td>'"
            "+'<td>'+esc(p.flashes)+'</td>'"
            "+'<td><a class=\"btn ghost mini\" target=\"_blank\" rel=\"noopener\" "
            "href=\"https://hub.waveshare.net/projects/'+esc(p.code)+'/flash\">"
            "去烧录</a>'"
            "+' <a class=\"btn ghost mini\" target=\"_blank\" rel=\"noopener\" "
            "href=\"https://hub.waveshare.net/projects/'+esc(p.code)+'\">项目</a>"
            "</td></tr>';"
            "});"
            "h+='</table>';box.innerHTML=h;hubLoaded=true;"
            "}).catch(function(e){box.textContent='加载失败：'+e;});}"
            "function call(p){"
            "postJSON('/api/device/firmware',p).then(function(j){"
            "say(j.message||'已下发',true);"
            "}).catch(function(e){say('失败：'+e.message,false);});}"
            "document.addEventListener('click',function(e){"
            "var hb=e.target.closest('[data-hubfile]');"
            "if(hb){var hm=document.getElementById('hubMsg');"
            "if(hm)hm.textContent='下载中…（十几 MB，等一会）';"
            "postJSON('/api/hub/download',{device:HUB_KEY,"
            "project_code:hb.getAttribute('data-code'),"
            "firmware_id:hb.getAttribute('data-hubfile')})"
            ".then(function(j){if(hm)hm.textContent=j.message||'已下载';})"
            ".catch(function(err){if(hm)hm.textContent='失败：'+err.message;});"
            "return;}"
            "var b=e.target.closest('[data-reboot],[data-upgrade],[data-file]');"
            "if(!b)return;"
            "var sel=document.getElementById('fwDev');"
            "if(b.hasAttribute('data-reboot')){"
            "var dev=b.getAttribute('data-reboot');"
            "if(!confirm('确定重启 '+dev+' ？'))return;"
            "call({device_id:dev,action:'reboot'});return;}"
            "var file=b.getAttribute('data-file')||'';"
            "var dev=b.getAttribute('data-upgrade')||(sel?sel.value:'');"
            "if(!dev){say('先选一台设备',false);return;}"
            "if(!confirm('把 '+file+' 刷到 '+dev+' ？设备会下载、刷写并重启，"
            "期间约 1-2 分钟不可用。'))return;"
            "call({device_id:dev,action:'upgrade',filename:file});"
            "});});</script>"
        ) % (indoor, "".join(rows), len(fws), dev_opts, "".join(frows))
        return page("设备", "devices", body)

    async def handle_devices(self, request):
        return await self._serve(request, "devices", self._devices_page)

    async def handle_device_firmware_api(self, request):
        """设备页的固件操作：POST {device_id, action: reboot|upgrade, filename}。"""
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "firmwares": self._firmware_list()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        device_id = str(payload.get("device_id") or "").strip()
        action = str(payload.get("action") or "").strip()
        filename = str(payload.get("filename") or "").strip()
        dev = None
        for d in self._devices():
            if str(d.get("device_id")) == device_id:
                dev = d
                break
        if dev is None:
            return web.json_response(
                {"ok": False, "errors": ["没有这台设备：%s" % device_id]}, status=404)

        if action == "reboot":
            res = await self._device_tool_call(device_id, "self.reboot", {})
            if not res.get("success"):
                return web.json_response(
                    {"ok": False, "errors": [str(res.get("error") or "下发失败")]},
                    status=502)
            rs.audit("device", "重启设备 %s" % device_id)
            return web.json_response({"ok": True, "message": "已下发重启，设备约 5 秒后重启"})

        if action == "upgrade":
            fw = None
            for f in self._firmware_list():
                if f["filename"] == filename:
                    fw = f
                    break
            if fw is None:
                return web.json_response(
                    {"ok": False, "errors": ["没有这个固件包：%s" % filename]},
                    status=404)
            model = str(dev.get("model") or "")
            if model and fw["model"] != model:
                return web.json_response(
                    {"ok": False, "errors": [
                        "固件型号 %s 与设备型号 %s 不一致" % (fw["model"], model)]},
                    status=400)
            url = self._firmware_url(filename)
            if not url:
                return web.json_response(
                    {"ok": False, "errors": ["拼不出下载地址"]}, status=500)
            res = await self._device_tool_call(
                device_id, "self.upgrade_firmware", {"url": url})
            if not res.get("success"):
                return web.json_response(
                    {"ok": False, "errors": [str(res.get("error") or "下发失败")]},
                    status=502)
            rs.audit("device", "刷固件 %s -> %s" % (device_id, filename))
            return web.json_response({
                "ok": True,
                "message": "已下发：设备开始下载 %s 并刷写，完成后自动重启"
                           % fw["version"]})

        return web.json_response(
            {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

    async def handle_hub_projects(self, request):
        """/api/hub/projects?device=<型号 key>：微雪固件社区的社区包列表。"""
        if not self._authorized(request, read=True):
            return web.json_response({"ok": False, "errors": ["无权限"]}, status=403)
        key = (request.query.get("device") or "esp32-s3-rlcd-4.2").strip().lower()
        try:
            items = await asyncio.to_thread(_hub_projects, key)
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=500)
        return web.json_response({"ok": True, "projects": items})

    async def handle_hub_download(self, request):
        """POST {device, project_code, firmware_id}：把社区固件下到 data/community/。"""
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        device = str(payload.get("device") or "esp32-s3-rlcd-4.2").strip().lower()
        code = str(payload.get("project_code") or "").strip()
        fid = str(payload.get("firmware_id") or "").strip()
        if not code or not fid:
            return web.json_response(
                {"ok": False, "errors": ["缺少 project_code / firmware_id"]}, status=400)
        res = await asyncio.to_thread(
            _hub_download_firmware, device, code, fid)
        if not res.get("ok"):
            return web.json_response(
                {"ok": False, "errors": [res.get("error") or "下载失败"]}, status=502)
        rs.audit("device", "下载社区固件 %s/%s" % (code, res.get("file_name")))
        if res.get("ota_ok"):
            msg = ("已下载到 data/community/%s/%s（%.2f MB，app 镜像 OTA 兼容）"
                   % (code, res.get("file_name"), res.get("size", 0) / 1048576.0))
        else:
            msg = ("已下载到 data/community/%s/%s（%.2f MB，全量镜像，"
                   "只能 USB/串口烧录）"
                   % (code, res.get("file_name"), res.get("size", 0) / 1048576.0))
        return web.json_response({"ok": True, "message": msg, **res})

    # ---------------- 通知与屏幕 ----------------

    def _notify_page(self) -> str:
        try:
            from core.notify import pages as _pages
            page_list = list(_pages.PAGES)
        except Exception:
            page_list = []
        figs = "".join(
            "<figure><a href='/api/page-preview/%s' target='_blank'>"
            "<img src='/api/page-preview/%s?ts=%d' alt='%s' loading='lazy'>"
            "</a><figcaption>%s　<code>%s</code></figcaption></figure>"
            % (_esc(k), _esc(k), int(time.time()), _esc(t), _esc(t), _esc(k))
            for k, t in page_list)
        service = _notify_service()
        if service is not None:
            facts = [
                ("监听端口", service.port),
                ("对外地址", service.base_url),
                ("访问令牌", "已配置" if service.token else "未配置"),
                ("强制校验令牌", "开" if service.require_token else "关"),
                ("音频目录", service.store.root),
                ("字幕间隔", "%d ms" % service.default_subtitle_ms),
            ]
        else:
            facts = [("状态", "通知服务未在本进程启动")]
        frows = "".join("<tr><td class='k'>%s</td><td>%s</td></tr>" % (
            _esc(k), _esc(v)) for k, v in facts)
        from core.notify import page_config as pc
        snap = pc.snapshot()
        refresh = (
            "<h2>刷新频率</h2>"
            "<p class='muted'>跨页的全局刷新项；天气、新闻、股市、日程、邮箱的"
            "缓存与刷新在各自页面。</p>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            % (self._pc_num(snap, "main_loop_sec", "主循环",
                             "服务端后台刷新一轮的间隔")
               + self._pc_num(snap, "mem_ttl", "内存 / 系统",
                               "屏幕系统信息页的内存缓存"))
        )
        body = (
            "<h2>服务状态</h2><table>%s</table>"
            "<h2>屏幕分页预览</h2>"
            "<p class='muted'>设备是 400×215 的 1bpp 位图，这里把服务端渲染的位图"
            "原样解成 PNG（5 分钟内用缓存）。点图看大图。</p>"
            "<div class='grid8'>%s</div>"
            "%s"
            "%s"
        ) % (frows, figs or "<p class='muted'>没有可用分页</p>",
             refresh, self._pc_save())
        return page("通知与屏幕", "notify", body)

    async def handle_notify(self, request):
        return await self._serve(request, "notify", self._notify_page)

    async def handle_page_preview(self, request):
        if not self._authorized(request, read=True):
            return web.Response(status=403, text="需要令牌")
        key = (request.match_info.get("key") or "").strip()
        service = _notify_service()
        if service is None:
            return web.Response(status=503, text="通知服务未启动")
        path = _page_bitmap(service, key)
        if not path or not os.path.isfile(path):
            return web.Response(status=404, text="没有这一页")
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as e:
            return web.Response(status=500, text=str(e))
        png = _bpp_to_png(raw)
        return web.Response(body=png, content_type="image/png",
                            headers={"Cache-Control": "no-store"})

    # ---------------- 日志 ----------------

    def _logs_page(self) -> str:
        """日志页：首屏给末尾 500 行，之后前端按字节偏移增量拉取。"""
        rows, size = self._log_tail(500)
        text = "\n".join(rows) or "(日志为空)"
        body = (
            "<p class='muted'>日志文件：<code>%s</code>（%.1f MB）　·　"
            "实时增量推送，每 1.5 秒拉一次新行。"
            "<button class='btn ghost mini' id='btnPause'>暂停</button> "
            "<button class='btn ghost mini' id='btnClear'>清屏</button> "
            "<label class='muted' style='margin-left:10px'>"
            "<input type='checkbox' id='chkAuto' checked> 自动滚动</label></p>"
            "<pre class='log' id='logbox'>%s</pre>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var box=document.getElementById('logbox');"
            "var pos=%d;var paused=false;var timer=null;"
            "function nearBottom(){"
            "return box.scrollTop+box.clientHeight>=box.scrollHeight-40;}"
            "function tick(){"
            "fetch('/api/logs/tail?since='+pos).then(function(r){return r.json();})"
            ".then(function(j){"
            "if(!j||!j.ok)return;"
            "if(j.reset){box.textContent='';}"
            "if(j.text){box.textContent+=j.text;}"
            "pos=j.size;"
            "var ln=box.textContent.split('\\n');"
            "if(ln.length>3000){"
            "box.textContent=ln.slice(ln.length-3000).join('\\n');}"
            "if(document.getElementById('chkAuto').checked||nearBottom()){"
            "box.scrollTop=box.scrollHeight;}"
            "}).catch(function(){});"
            "}"
            "document.getElementById('btnPause').onclick=function(){"
            "paused=!paused;this.textContent=paused?'继续':'暂停';"
            "if(!paused)tick();};"
            "document.getElementById('btnClear').onclick=function(){"
            "box.textContent='';pos=0;box.scrollTop=box.scrollHeight;};"
            "box.scrollTop=box.scrollHeight;"
            "timer=setInterval(function(){if(!paused)tick();},1500);"
            "});</script>"
        ) % (_esc(LOG_PATH), size / 1048576.0, _esc(text), size)
        return page("日志", "logs", body)

    async def handle_logs(self, request):
        return await self._serve(request, "logs", self._logs_page)

    # ---------------- 日志增量接口 ----------------

    async def handle_logs_tail(self, request):
        """/api/logs/tail?since=<字节偏移>：只回传新增内容，前端轮询用。"""
        if not self._authorized(request, read=True):
            return web.json_response({"ok": False, "errors": ["无权限"]}, status=403)
        try:
            since = int(request.query.get("since") or 0)
        except (TypeError, ValueError):
            since = 0
        if since < 0:
            since = 0
        try:
            size = os.path.getsize(LOG_PATH)
        except OSError:
            return web.json_response({"ok": True, "size": 0, "text": "",
                                      "reset": False})
        reset = False
        if since > size:
            # 日志被截断或轮转了，从头再来
            since = 0
            reset = True
        if since == 0:
            rows, size = self._log_tail(500)
            text = "\n".join(rows)
            if text and not text.endswith("\n"):
                text += "\n"
            return web.json_response({"ok": True, "size": size, "text": text,
                                      "reset": reset})
        try:
            with open(LOG_PATH, "rb") as f:
                f.seek(since - 1)
                prev = f.read(1)
                f.seek(since)
                chunk = f.read(256 * 1024)
        except OSError as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        text = chunk.decode("utf-8", "replace")
        if chunk and prev not in (b"\n", b""):
            # 切在半行中间，先补个换行，别和上一行粘在一起
            text = "\n" + text
        return web.json_response({"ok": True, "size": since + len(chunk),
                                  "text": text, "reset": reset})

    # ---------------- 数据源与刷新频率 ----------------

    def _qweather_host(self) -> str:
        """语音问答天气（get_weather 插件）用的和风 api_host；读不到就给个占位。"""
        try:
            import yaml
            with open(CONFIG_YAML, encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            gw = ((cfg.get("plugins") or {}).get("get_weather") or {})
            return str(gw.get("api_host") or "未配置")
        except Exception:
            return "读取失败"

    def _pc_pill(self, src):
        return "<span class='pill %s'>%s</span>" % (
            "ok" if src == "file" else "", _esc(src))

    def _pc_num(self, snap, key, label, hint, unit="秒"):
        from core.notify import page_config as pc
        lo, hi = pc.RANGES.get(key, ("", ""))
        return (
            "<tr><td class='k'>%s<div class='hint'>%s</div></td>"
            "<td><input type='number' data-cfg='%s' aria-label='%s' value='%s' "
            "min='%s' max='%s' step='any' style='width:120px'> "
            "<span class='muted'>%s</span></td>"
            "<td class='src'>%s</td></tr>"
        ) % (_esc(label), _esc(hint), key, _esc(label),
             _esc(snap[key]["value"]), _esc(lo), _esc(hi), _esc(unit),
             self._pc_pill(snap[key]["source"]))

    def _pc_text(self, snap, key, label, hint, ph=""):
        return (
            "<tr><td class='k'>%s<div class='hint'>%s</div></td>"
            "<td><input type='text' data-cfg='%s' aria-label='%s' value='%s' "
            "style='width:100%%;max-width:460px' placeholder='%s'></td>"
            "<td class='src'>%s</td></tr>"
        ) % (_esc(label), _esc(hint), key, _esc(label),
             _esc(snap[key]["value"]), _esc(ph),
             self._pc_pill(snap[key]["source"]))

    def _pc_save(self):
        return (
            "<p style='margin-top:18px'>"
            "<button class='btn' id='btnSave'>保存全部</button> "
            "<button class='btn ghost' id='btnReload'>放弃修改</button></p>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "document.getElementById('btnSave').onclick=function(){"
            "var o={};"
            "document.querySelectorAll('[data-cfg]').forEach(function(el){"
            "if(el.type==='checkbox'){o[el.getAttribute('data-cfg')]=el.checked;"
            "return;}"
            "o[el.getAttribute('data-cfg')]=el.value;});"
            "if(document.querySelector('input.nws')){var ns=[];"
            "document.querySelectorAll('input.nws:checked').forEach(function(e){"
            "ns.push(e.value);});o.news_sources=ns;}"
            "postJSON('/api/page-config',{values:o}).then(function(){"
            "say('已保存',true);setTimeout(function(){location.reload();},600);"
            "}).catch(function(e){say('失败：'+e.message,false);});};"
            "document.getElementById('btnReload').onclick=function(){"
            "location.reload();};"
            "});</script>"
        )

    def _weather_page(self) -> str:
        from core.notify import page_config as pc
        snap = pc.snapshot()
        _wopts = (("qweather", "和风天气（QWeather，默认）"),
                  ("open-meteo", "Open-Meteo（免 key 兜底）"))
        wsel = "".join(
            "<option value='%s'%s>%s</option>"
            % (v, " selected" if snap["weather_source"]["value"] == v else "",
               lbl)
            for v, lbl in _wopts)
        src = (
            "<tr><td class='k'>屏幕天气源<div class='hint'>屏幕天气页/总览用；"
            "语音问答里的天气是另一路（见下）</div></td>"
            "<td><select data-cfg='weather_source' aria-label='屏幕天气源'>%s"
            "</select></td>"
            "<td class='src'>%s</td></tr>"
            % (wsel, self._pc_pill(snap["weather_source"]["source"]))
        ) + self._pc_text(snap, "weather_city", "城市名", "显示在天气页顶栏", "上海") \
          + self._pc_num(snap, "weather_lat", "纬度", "Open-Meteo 坐标", "°") \
          + self._pc_num(snap, "weather_lon", "经度", "Open-Meteo 坐标", "°")
        freq = (self._pc_num(snap, "weather_ttl", "天气缓存",
                             "屏幕天气页的数据缓存时长")
                + self._pc_num(snap, "weather_main_sec", "主区天气刷新",
                               "总览区天气的刷新间隔"))
        voice = (
            "<tr><td class='k'>语音问答天气（get_weather 工具）"
            "<div class='hint'>主源和风，失败回落 Open-Meteo；只读</div></td>"
            "<td>和风天气（<code>%s</code>）+ Open-Meteo 兜底</td>"
            "<td class='src'>plugins_func/functions/get_weather.py</td></tr>"
            % _esc(self._qweather_host())
        )
        body = (
            "<p class='muted'>天气配置存在 <code>%s</code>，改完<b>立即生效</b>。</p>"
            "<h2>天气源</h2>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            "<h2>刷新与缓存</h2>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            "<h2>语音天气</h2>"
            "<table><tr><th>项目</th><th>值</th><th>位置</th></tr>%s</table>"
            "%s"
        ) % (_esc(pc.path()), src, freq, voice, self._pc_save())
        return page("天气", "weather", body)

    def _news_page(self) -> str:
        from core.notify import page_config as pc
        snap = pc.snapshot()
        cur = snap["news_sources"]["value"] or []
        boxes = " ".join(
            "<label class='pill' style='margin-right:10px'>"
            "<input type='checkbox' class='nws' value='%s'%s> %s</label>"
            % (s, " checked" if s in cur else "", _esc(s))
            for s in pc.KNOWN_NEWS_SOURCES)
        src = (
            "<tr><td class='k'>新闻源<div class='hint'>按勾选顺序轮播，"
            "至少留一个</div></td>"
            "<td>%s</td><td class='src'>%s</td></tr>"
            % (boxes, self._pc_pill(snap["news_sources"]["source"]))
        ) + self._pc_text(snap, "aihot_url", "AIHOT 接口", "AI 热榜抓取地址") \
          + self._pc_text(snap, "hn_url", "HN 接口", "Hacker News 兜底地址")
        freq = (self._pc_num(snap, "news_ttl", "新闻缓存", "新闻抓取缓存")
                + self._pc_num(snap, "news_interval_ms", "新闻轮播间隔",
                               "设备上每条新闻停留多久", "毫秒"))
        body = (
            "<p class='muted'>新闻配置存在 <code>%s</code>，改完<b>立即生效</b>。</p>"
            "<h2>新闻源</h2>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            "<h2>刷新与轮播</h2>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            "%s"
        ) % (_esc(pc.path()), src, freq, self._pc_save())
        return page("新闻", "news", body)

    def _stocks_page(self) -> str:
        from core.notify import page_config as pc
        snap = pc.snapshot()
        src = (
            "<tr><td class='k'>行情源<div class='hint'>代码写死，暂不可配置</div>"
            "</td><td><code>qt.gtimg.cn</code>（腾讯财经）</td>"
            "<td class='src'>skills/stock-watch/scripts/quote.py</td></tr>"
            "<tr><td class='k'>分时数据源</td>"
            "<td><code>web.ifzq.gtimg.cn</code></td>"
            "<td class='src'>skills/stock-watch/scripts/market.py</td></tr>"
        )
        freq = (self._pc_num(snap, "quotes_trading_sec", "行情刷新（交易时段）",
                             "交易时段行情轮询频率")
                + self._pc_num(snap, "quotes_off_sec", "行情刷新（休市）",
                               "休市时自动降频")
                + self._pc_num(snap, "trend_ttl", "行情走势缓存",
                               "屏幕行情页的分时数据缓存"))
        body = (
            "<p class='muted'>行情源配置与自选股在同一页；自选股唯一事实源是 "
            "<code>%s</code>。</p>"
            "<h2>行情源</h2>"
            "<table><tr><th>项目</th><th>值</th><th>位置</th></tr>%s</table>"
            "<h2>刷新与缓存</h2>"
            "<table><tr><th>项目</th><th>值</th><th>来源</th></tr>%s</table>"
            "%s"
            "%s"
        ) % (_esc(WATCHLIST_PATH), src, freq, self._pc_save(),
               self._watchlist_body())
        return page("股市", "stocks", body)

    # ---------------- 音乐 ----------------

    def _music_conf(self):
        """曲库目录和允许的扩展名，跟 play_music 插件读同一份配置。"""
        pcfg = ((self.config.get("plugins") or {}).get("play_music") or {})
        d = str(pcfg.get("music_dir") or "./music")
        if not os.path.isabs(d):
            d = os.path.normpath(os.path.join(REPO_ROOT, d))
        exts = pcfg.get("music_ext") or [".mp3", ".wav", ".p3"]
        exts = tuple(sorted(set(str(x).lower() for x in exts
                               if str(x).strip())))
        return d, exts

    def _music_cache_clear(self):
        try:
            from plugins_func.functions import play_music
            play_music.MUSIC_CACHE.clear()
        except Exception:
            pass

    def _music_online_block(self) -> str:
        from core import online_music as om
        s = om.load_settings()
        st = om.cache_stats()
        cl = om.cache_list()
        rows = []
        for it in cl:
            sid = it.get("id") or ""
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td>"
                "<td style='white-space:nowrap'>"
                "<button class='btn ghost mini' data-play-cache='%s'>试听</button> "
                "<button class='btn ghost mini' data-promote='%s'>转存到曲库</button> "
                "<button class='btn danger mini' data-cache-del='%s'>删除</button>"
                "</td></tr>" % (
                    _esc(it.get("title") or sid),
                    _esc(it.get("artist") or ""),
                    _esc(_fmt_size(it.get("size"))),
                    _esc(sid), _esc(sid), _esc(sid)))
        if not rows:
            rows.append("<tr><td colspan='4' class='muted'>"
                        "还没有在线缓存歌曲。</td></tr>")
        checked = " checked" if s.get("enabled") else ""
        return (
            "<div class='card' style='margin-top:12px'>"
            "<div style='display:flex;gap:12px;align-items:center;flex-wrap:wrap'>"
            "<strong>在线搜歌</strong>"
            "<label><input type='checkbox' id='onlEn'%s> 开启"
            "<span class='muted'>（本地曲库没匹配到时）</span></label>"
            "<label>缓存 <input id='onlTtl' type='number' min='1' max='365' "
            "value='%d' style='width:64px'> 天</label>"
            "<button class='btn' id='onlSave'>保存</button>"
            "<span class='muted'>缓存 %d 首 · %s</span>"
            "<button class='btn ghost mini' id='onlClear'>清空缓存</button>"
            "</div>"
            "<div style='margin-top:10px;display:flex;gap:8px;align-items:center;"
            "flex-wrap:wrap'>"
            "<input id='onlQ' placeholder='输入歌名测试在线搜索' "
            "style='width:220px'>"
            "<button class='btn ghost mini' id='onlGo'>搜索测试</button>"
            "<span class='muted' id='onlRes'></span></div>"
            "<div id='onlBox' style='margin-top:8px'></div>"
            "<div style='margin-top:10px' class='muted'>音源：网易云公开接口"
            "（非官方，失败会自动回退本地曲库）</div>"
            "<table style='margin-top:8px'><colgroup>"
            "<col style='width:28%%'><col style='width:24%%'>"
            "<col style='width:10%%'><col style='width:38%%'></colgroup>"
            "<tr><th>缓存歌曲</th><th>歌手</th><th>大小</th>"
            "<th>操作</th></tr>%s</table>"
            "<script>"
            "document.querySelectorAll('[data-play-cache]').forEach(function(b){"
            "b.onclick=function(){var pv=document.getElementById('pv'),"
            "bar=document.getElementById('pvbar'),"
            "tt=document.getElementById('pvt');"
            "pv.src='/api/music/file?cache=1&name='+"
            "encodeURIComponent(b.getAttribute('data-play-cache')+'.mp3');"
            "tt.textContent='正在试听：'+b.parentNode.parentNode.cells[0].textContent;"
            "bar.style.display='flex';pv.play().catch(function(){});};});"
            "document.querySelectorAll('[data-promote]').forEach(function(b){"
            "b.onclick=function(){postJSON('/api/music/cache/promote',"
            "{id:b.getAttribute('data-promote')}).then(function(j){"
            "say('已转存：'+(j.file||''),true);"
            "setTimeout(function(){location.reload();},500);"
            "}).catch(function(e){say(e.message||String(e),false);});};});"
            "document.querySelectorAll('[data-cache-del]').forEach(function(b){"
            "b.onclick=function(){if(!confirm('删除这首缓存歌曲？'))return;"
            "postJSON('/api/music/cache/remove',"
            "{id:b.getAttribute('data-cache-del')}).then(function(){"
            "say('已删除缓存',true);setTimeout(function(){location.reload();},400);"
            "}).catch(function(e){say(e.message||String(e),false);});};});"
            "document.getElementById('onlSave').onclick=function(){"
            "postJSON('/api/music/online',{enabled:"
            "document.getElementById('onlEn').checked,cache_ttl_days:"
            "parseInt(document.getElementById('onlTtl').value,10)||7})"
            ".then(function(){say('已保存',true);"
            "setTimeout(function(){location.reload();},300);})"
            ".catch(function(e){say(e.message||String(e),false);});};"
            "document.getElementById('onlClear').onclick=function(){"
            "if(!confirm('清空全部在线缓存？'))return;"
            "postJSON('/api/music/cache/clear',{}).then(function(j){"
            "say('已清空 '+j.cleared+' 首',true);"
            "setTimeout(function(){location.reload();},400);})"
            ".catch(function(e){say(e.message||String(e),false);});};"
            "function onlBtnBox(s){"
            "var td=document.createElement('td');td.style.whiteSpace='nowrap';"
            "var bp=document.createElement('button');bp.className='btn ghost mini';"
            "bp.textContent='试听';"
            "bp.onclick=function(){bp.disabled=true;bp.textContent='加载中…';"
            "postJSON('/api/music/search/preview',s).then(function(j){"
            "var pv=document.getElementById('pv'),bar=document.getElementById('pvbar'),"
            "tt=document.getElementById('pvt');"
            "pv.src='/api/music/file?cache=1&name='+encodeURIComponent(j.id+'.mp3')+'&_='+Date.now();"
            "tt.textContent='正在试听：'+j.title+(j.artist?' - '+j.artist:'');"
            "bar.style.display='flex';pv.play().catch(function(){});"
            "bp.disabled=false;bp.textContent='试听';"
            "}).catch(function(e){bp.disabled=false;bp.textContent='试听';"
            "say(e.message||String(e),false);});};"
            "var bs=document.createElement('button');bs.className='btn ghost mini';"
            "bs.textContent='保存到曲库';bs.style.marginLeft='6px';"
            "bs.onclick=function(){bs.disabled=true;bs.textContent='保存中…';"
            "postJSON('/api/music/search/save',s).then(function(j){"
            "bs.textContent='已保存';say('已保存到曲库：'+(j.file||''),true);"
            "}).catch(function(e){bs.disabled=false;bs.textContent='保存到曲库';"
            "say(e.message||String(e),false);});};"
            "td.appendChild(bp);td.appendChild(bs);return td;}"
            "document.getElementById('onlGo').onclick=function(){"
            "var q=document.getElementById('onlQ').value.trim();"
            "var st=document.getElementById('onlRes');"
            "var box=document.getElementById('onlBox');"
            "if(!q){st.textContent='请输入歌名';return;}"
            "st.textContent='搜索中…';box.innerHTML='';"
            "fetch('/api/music/search?q='+encodeURIComponent(q))"
            ".then(function(r){return r.json();}).then(function(j){"
            "if(!j.ok)throw new Error((j.errors||['搜索失败']).join('；'));"
            "st.textContent=j.songs.length?('找到 '+j.songs.length+' 条（点「试听」会下载并缓存）'):'没有结果';"
            "var tb=document.createElement('table');"
            "var hr=tb.insertRow();['歌名','歌手','时长','操作'].forEach(function(h){"
            "var th=document.createElement('th');th.textContent=h;hr.appendChild(th);});"
            "j.songs.forEach(function(s){"
            "var tr=tb.insertRow();tr.insertCell().textContent=s.title;"
            "tr.insertCell().textContent=s.artist||'-';"
            "var d=Math.round((s.duration||0)/1000),cd=tr.insertCell();"
            "cd.textContent=Math.floor(d/60)+':'+('0'+(d%%60)).slice(-2);"
            "tr.appendChild(onlBtnBox(s));});"
            "box.appendChild(tb);wrapTables(box);"
            "}).catch(function(e){st.textContent=e.message||String(e);});};"
            "</script></div>"
        ) % (checked, int(s.get("cache_ttl_days") or 7),
             int(st.get("count") or 0), _esc(_fmt_size(st.get("bytes") or 0)),
             "".join(rows))

    def _music_page(self) -> str:
        d, exts = self._music_conf()
        rows = []
        n = 0
        total = 0
        items = []
        if os.path.isdir(d):
            for root, _dirs, files in os.walk(d):
                for fn in files:
                    if os.path.splitext(fn)[1].lower() not in exts:
                        continue
                    p = os.path.join(root, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    items.append((os.path.splitext(fn)[0],
                                  os.path.relpath(p, d), st.st_size))
        items.sort(key=lambda x: x[0])
        for name, rel, size in items:
            n += 1
            total += size
            rows.append(
                "<tr><td>%s</td><td class='src'>%s</td><td>%s</td>"
                "<td style='white-space:nowrap'>"
                "<button class='btn ghost mini' data-play='%s' "
                "data-name='%s'>试听</button> "
                "<button class='btn danger mini' data-del='%s' "
                "data-name='%s'>删除</button></td></tr>" % (
                    _esc(name), _esc(rel), _esc(_fmt_size(size)),
                    _esc(rel), _esc(name), _esc(rel), _esc(name)))
        if not rows:
            rows.append("<tr><td colspan='4' class='muted'>"
                        "曲库为空，选几个音频上传试试。</td></tr>")
        body = (
            "<p class='muted'>本地曲库 <code>%s</code> · %d 首 · %s。"
            "语音说「播放 歌名」会按曲名相似度匹配。</p>"
            "<div class='card'>"
            "<div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
            "<input type='file' id='mf' multiple accept='.mp3,.wav,.p3,audio/*'>"
            "<button class='btn' id='up'>上传到曲库</button>"
            "<span class='muted' id='ustat'></span></div>"
            "</div>"
            "%s"
            "<h2>曲库列表</h2>"
            "<table><colgroup><col style='width:18%%'><col style='width:32%%'>"
            "<col style='width:8%%'><col style='width:42%%'></colgroup>"
            "<tr><th>曲名</th><th>文件</th><th>大小</th>"
            "<th>操作</th></tr>%s</table>"
            "<div id='pvbar' style='display:none;position:fixed;left:50%%;"
            "bottom:18px;transform:translateX(-50%%);z-index:90;"
            "background:var(--surface);border:1px solid var(--line);"
            "border-radius:12px;box-shadow:0 8px 24px rgba(16,24,40,.16);"
            "padding:8px 12px;align-items:center;gap:10px;max-width:92vw'>"
            "<span class='muted' id='pvt' style='white-space:nowrap;"
            "overflow:hidden;text-overflow:ellipsis;max-width:180px'></span>"
            "<audio id='pv' controls preload='none' style='height:32px'></audio>"
            "<button class='btn ghost mini' id='pvclose'>关闭</button></div>"
            "<script>"
            "(function(){var pv=document.getElementById('pv'),"
            "bar=document.getElementById('pvbar'),"
            "tt=document.getElementById('pvt');"
            "document.querySelectorAll('[data-play]').forEach(function(b){"
            "b.onclick=function(){pv.src='/api/music/file?name='+"
            "encodeURIComponent(b.getAttribute('data-play'))+'&_='+Date.now();"
            "tt.textContent='正在试听：'+b.getAttribute('data-name');"
            "bar.style.display='flex';pv.play().catch(function(){});};});"
            "pv.onended=function(){bar.style.display='none';};"
            "document.getElementById('pvclose').onclick=function(){"
            "pv.pause();bar.style.display='none';};})();"
            "document.querySelectorAll('[data-del]').forEach(function(b){"
            "b.onclick=function(){"
            "if(!confirm('删除《'+b.getAttribute('data-name')+'》？文件会移到 data/music_trash/')) return;"
            "postJSON('/api/music/delete',{file:b.getAttribute('data-del')}).then(function(){"
            "say('已移入回收站',true);setTimeout(function(){location.reload();},400);"
            "}).catch(function(e){say(e.message||String(e),false);});};});"
            "document.getElementById('up').onclick=function(){"
            "var inp=document.getElementById('mf');"
            "if(!inp.files.length){say('先选音频文件',false);return;}"
            "var fd=new FormData();"
            "for(var i=0;i<inp.files.length;i++)fd.append('files',inp.files[i]);"
            "var st=document.getElementById('ustat');st.textContent='上传中…';"
            "fetch('/api/music/upload',{method:'POST',body:fd})"
            ".then(function(r){return r.json();}).then(function(j){"
            "if(!j.ok)throw new Error((j.errors||['上传失败']).join('；'));"
            "say('已上传 '+j.saved.length+' 首'+(j.errors&&j.errors.length?('，失败 '+j.errors.length+' 首'):''),true);"
            "setTimeout(function(){location.reload();},600);"
            "}).catch(function(e){st.textContent='';say(e.message||String(e),false);});};"
            "</script>"
        ) % (_esc(d), n, _esc(_fmt_size(total)),
               self._music_online_block(), "".join(rows))
        return page("音乐", "music", body)

    async def handle_memory(self, request):
        return await self._serve(request, "memory_facts", self._memory_page)

    async def handle_memory_api(self, request):
        from core import local_memory as lm
        if request.method == "GET":
            if not self._authorized(request, read=True):
                return web.json_response(
                    {"ok": False, "errors": ["无权限"]}, status=403)
            return web.json_response({"ok": True, "items": lm.list_items(),
                                      "settings": lm.load_settings()})
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        action = str((payload or {}).get("action") or "")
        if action == "add":
            text = str(payload.get("text") or "").strip()
            if not text:
                return web.json_response(
                    {"ok": False, "errors": ["内容不能为空"]}, status=400)
            lm.add(text, source="manual")
            rs.audit("memory", "手动添加记忆：%s" % text[:60])
        elif action == "update":
            mid = str(payload.get("id") or "")
            if not lm.update(mid, text=payload.get("text")):
                return web.json_response(
                    {"ok": False, "errors": ["找不到这条记忆"]}, status=404)
            rs.audit("memory", "编辑记忆：%s" % mid)
        elif action == "delete":
            if not lm.delete(payload.get("id")):
                return web.json_response(
                    {"ok": False, "errors": ["找不到这条记忆"]}, status=404)
            rs.audit("memory", "删除记忆：%s" % payload.get("id"))
        elif action == "settings":
            lm.save_settings(auto_extract=payload.get("auto_extract"),
                             max_items=payload.get("max_items"))
            rs.audit("memory", "修改记忆设置")
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知操作"]}, status=400)
        return web.json_response({"ok": True, "items": lm.list_items(),
                                  "settings": lm.load_settings()})

    async def handle_meeting_kb(self, request):
        return await self._serve(request, "meeting_kb", self._meeting_kb_page)

    async def handle_meeting_kb_search(self, request):
        if not self._authorized(request, read=True):
            return web.json_response(
                {"ok": False, "errors": ["无权限"]}, status=403)
        q = (request.query.get("q") or "").strip()
        try:
            from core.meeting import kb
            hits = await asyncio.to_thread(kb.search, q, 5)
            return web.json_response({"ok": True, "hits": [
                {"mid": h.get("mid"), "title": h.get("title"),
                 "date": h.get("date"), "section": h.get("section"),
                 "ts": h.get("ts"), "snippet": h.get("snippet")}
                for h in hits]})
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=500)

    async def handle_meeting_kb_rebuild(self, request):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            from core.meeting import kb
            n = await asyncio.to_thread(kb.ensure_index, True)
            st = await asyncio.to_thread(kb.stats)
            rs.audit("memory", "重建会议知识库：%d 份变更" % n)
            return web.json_response({"ok": True, "reindexed": n, "stats": st})
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=500)

    async def handle_music(self, request):
        return await self._serve(request, "music", self._music_page)

    async def handle_music_file(self, request):
        if not self._authorized(request, read=True):
            return web.Response(status=403, text="无权限")
        name = (request.query.get("name") or "").strip()
        if request.query.get("cache"):
            from core import online_music as om
            sid = re.sub(r"[^0-9A-Za-z_-]", "", name[:-4]
                         if name.endswith(".mp3") else name)
            p = os.path.join(om.CACHE_DIR, sid + ".mp3")
            if not sid or not os.path.isfile(p):
                return web.Response(status=404, text="找不到缓存音频")
            return web.FileResponse(p)
        d, exts = self._music_conf()
        base = os.path.realpath(d)
        p = os.path.realpath(os.path.join(base, name))
        if (not name or not p.startswith(base + os.sep)
                or not os.path.isfile(p)
                or os.path.splitext(p)[1].lower() not in exts):
            return web.Response(status=404, text="找不到音频")
        return web.FileResponse(p)

    async def handle_music_upload(self, request):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        d, exts = self._music_conf()
        os.makedirs(d, exist_ok=True)
        try:
            reader = await request.multipart()
        except Exception:
            return web.json_response(
                {"ok": False, "errors": ["请用 multipart 上传"]}, status=400)
        saved, errs = [], []
        while True:
            part = await reader.next()
            if part is None:
                break
            if getattr(part, "name", "") not in ("files", "file"):
                continue
            fn = os.path.basename(str(part.filename or "").replace("\\", "/"))
            ext = os.path.splitext(fn)[1].lower()
            if not fn or ext not in exts:
                errs.append("%s：不支持的格式" % (fn or "?"))
                continue
            dest = os.path.join(d, fn)
            stem, _e = os.path.splitext(fn)
            k = 1
            while os.path.exists(dest):
                dest = os.path.join(d, "%s (%d)%s" % (stem, k, ext))
                k += 1
            try:
                total = 0
                with open(dest, "wb") as fh:
                    while True:
                        chunk = await part.read_chunk(256 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > 60 * 1024 * 1024:
                            raise ValueError("单个文件超过 60MB")
                        fh.write(chunk)
                if total == 0:
                    os.remove(dest)
                    errs.append("%s：空文件" % fn)
                else:
                    saved.append(os.path.basename(dest))
            except Exception as e:
                try:
                    if os.path.exists(dest):
                        os.remove(dest)
                except Exception:
                    pass
                errs.append("%s：%s" % (fn, str(e)[:80]))
        if saved:
            self._music_cache_clear()
            rs.audit("music", "上传 %d 首：%s" % (len(saved), "、".join(saved)))
        return web.json_response({"ok": bool(saved) or not errs,
                                  "saved": saved, "errors": errs})

    async def handle_music_online(self, request):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        try:
            from core import online_music as om
            s = om.save_settings(
                enabled=payload.get("enabled") if "enabled" in payload else None,
                cache_ttl_days=payload.get("cache_ttl_days"))
            rs.audit("music", "在线搜歌设置：enabled=%s ttl=%s" % (
                s.get("enabled"), s.get("cache_ttl_days")))
            return web.json_response({"ok": True, "settings": s,
                                      "stats": om.cache_stats()})
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=400)

    async def handle_music_search(self, request):
        if not self._authorized(request, read=True):
            return web.json_response(
                {"ok": False, "errors": ["无权限"]}, status=403)
        q = (request.query.get("q") or "").strip()
        if not q:
            return web.json_response({"ok": True, "songs": []})
        try:
            from core import online_music as om
            songs = await asyncio.to_thread(om.search, q, 5)
            return web.json_response({"ok": True, "songs": [
                {"id": s.get("id"), "title": s.get("title"),
                 "artist": s.get("artist"), "duration": s.get("duration")}
                for s in songs]})
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=502)

    async def _music_search_pick(self, request, action):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        sid = str((payload or {}).get("id") or "").strip()
        if not sid.isdigit():
            return web.json_response(
                {"ok": False, "errors": ["歌曲 id 无效"]}, status=400)
        song = {
            "id": sid,
            "title": str(payload.get("title") or ""),
            "artist": str(payload.get("artist") or ""),
            "duration": int(payload.get("duration") or 0),
            "fee": int(payload.get("fee") or 0),
        }
        from core import online_music as om
        try:
            await asyncio.to_thread(om.download, song)
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=400)
        if action == "save":
            d, exts = self._music_conf()
            try:
                fn = await asyncio.to_thread(om.promote, sid, d, exts)
            except Exception as e:
                return web.json_response(
                    {"ok": False, "errors": [str(e)[:200]]}, status=400)
            self._music_cache_clear()
            rs.audit("music", "在线搜歌保存到曲库：%s -> %s" % (
                song["title"] or sid, fn))
            return web.json_response({"ok": True, "id": sid, "file": fn,
                                      "title": song["title"]})
        rs.audit("music", "在线搜歌试听（缓存）：%s" % (song["title"] or sid))
        return web.json_response({"ok": True, "id": sid,
                                  "title": song["title"] or sid,
                                  "artist": song["artist"]})

    async def handle_music_search_preview(self, request):
        return await self._music_search_pick(request, "preview")

    async def handle_music_search_save(self, request):
        return await self._music_search_pick(request, "save")

    async def _music_cache_op(self, request, op):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        from core import online_music as om
        if op == "clear":
            n = await asyncio.to_thread(om.clear_cache)
            rs.audit("music", "清空在线缓存 %d 首" % n)
            return web.json_response({"ok": True, "cleared": n})
        sid = str((payload or {}).get("id") or "")
        if op == "remove":
            await asyncio.to_thread(om.remove_cache, sid)
            rs.audit("music", "删除在线缓存 %s" % sid)
            return web.json_response({"ok": True})
        if op == "promote":
            d, exts = self._music_conf()
            try:
                fn = await asyncio.to_thread(om.promote, sid, d, exts)
            except Exception as e:
                return web.json_response(
                    {"ok": False, "errors": [str(e)[:200]]}, status=400)
            self._music_cache_clear()
            rs.audit("music", "缓存转存到曲库：%s -> %s" % (sid, fn))
            return web.json_response({"ok": True, "file": fn})
        return web.json_response({"ok": False, "errors": ["未知操作"]},
                                 status=400)

    async def handle_music_cache_promote(self, request):
        return await self._music_cache_op(request, "promote")

    async def handle_music_cache_remove(self, request):
        return await self._music_cache_op(request, "remove")

    async def handle_music_cache_clear(self, request):
        return await self._music_cache_op(request, "clear")

    async def handle_music_delete(self, request):
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        rel = str((payload or {}).get("file") or "").strip()
        d, exts = self._music_conf()
        base = os.path.realpath(d)
        p = os.path.realpath(os.path.join(base, rel))
        if (not rel or not p.startswith(base + os.sep)
                or not os.path.isfile(p)
                or os.path.splitext(p)[1].lower() not in exts):
            return web.json_response(
                {"ok": False, "errors": ["找不到这首音乐"]}, status=404)
        trash = os.path.join(DATA_DIR, "music_trash")
        os.makedirs(trash, exist_ok=True)
        dest = os.path.join(trash, "%s-%s" % (
            datetime.now().strftime("%Y%m%d-%H%M%S"), os.path.basename(p)))
        k = 1
        while os.path.exists(dest):
            dest = os.path.join(trash, "%s-%d-%s" % (
                datetime.now().strftime("%Y%m%d-%H%M%S"), k,
                os.path.basename(p)))
            k += 1
        try:
            os.replace(p, dest)
        except OSError:
            import shutil
            shutil.move(p, dest)
        self._music_cache_clear()
        rs.audit("music", "删除（移入回收站）：%s" % rel)
        return web.json_response({"ok": True, "trash": dest})

    async def handle_sources(self, request):
        """旧地址：刷新频率已并入「通知与屏幕」。"""
        target = "/notify"
        tok = (request.query.get("token") or "").strip()
        if tok:
            from urllib.parse import quote
            target += "?token=" + quote(tok)
        raise web.HTTPFound(target)


    async def handle_weather_page(self, request):
        return await self._serve(request, "weather", self._weather_page)

    async def handle_news_page(self, request):
        return await self._serve(request, "news", self._news_page)

    async def handle_stocks_page(self, request):
        return await self._serve(request, "stocks", self._stocks_page)

    async def handle_page_config_api(self, request):
        from core.notify import page_config as pc
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "values": pc.snapshot(),
                                      "path": pc.path()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        values = payload.get("values") if isinstance(payload, dict) else None
        if not isinstance(values, dict) or not values:
            return web.json_response({"ok": False, "errors": ["没有要保存的内容"]},
                                     status=400)
        res = pc.save(values)
        if not res.get("ok"):
            return web.json_response({"ok": False, "errors": res.get("errors")},
                                     status=400)
        rs.audit("page_config", "更新 %d 项：%s" % (
            len(values), "、".join(sorted(values.keys()))))
        return web.json_response({"ok": True, "message": "已保存",
                                  "values": pc.snapshot()})


    # ---------------- 自选股 ----------------

    def _watchlist_data(self) -> dict:
        try:
            with open(WATCHLIST_PATH, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _watchlist_body(self) -> str:
        d = self._watchlist_data()
        stocks = [s for s in (d.get("stocks") or []) if isinstance(s, dict)]
        indices = [i for i in (d.get("indices") or []) if isinstance(i, dict)]
        srows = "".join(
            "<tr><td class='k'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td>"
            "<td><button class='btn ghost mini' data-sdel='%s'>删除</button> "
            "<button class='btn ghost mini' data-srename='%s'>改名</button></td></tr>"
            % (_esc(s.get("code")), _esc(s.get("name")), _esc(s.get("market")),
               _esc(s.get("currency")), _esc(s.get("note")),
               _esc(s.get("code")), _esc(s.get("code")))
            for s in stocks) or "<tr><td colspan='6' class='muted'>还没有股票</td></tr>"
        irows = "".join(
            "<tr><td class='k'>%s</td><td>%s</td>"
            "<td><button class='btn ghost mini' data-idel='%s'>删除</button></td></tr>"
            % (_esc(i.get("code")), _esc(i.get("name")), _esc(i.get("code")))
            for i in indices) or "<tr><td colspan='3' class='muted'>还没有指数</td></tr>"
        upd = d.get("_updated") or "—"
        body = (
            "<p class='muted'>唯一事实源：<code>%s</code>（stock-watch skill 的 "
            "watchlist.json，所有行情脚本都读它）。这里改完立刻生效，"
            "写前自动备份。最后更新：<b>%s</b>。</p>"
            "<h2>自选股</h2>"
            "<table><tr><th>代码</th><th>名称</th><th>市场</th><th>货币</th>"
            "<th>备注</th><th></th></tr>%s</table>"
            "<div class='cards'>"
            "<div class='card'><div class='lbl'>新增股票</div>"
            "<input type='text' id='nsCode' placeholder='代码 sh688981' "
            "aria-label='股票代码' style='width:140px'> "
            "<input type='text' id='nsName' placeholder='名称' aria-label='股票名称' "
            "style='width:120px'> "
            "<input type='text' id='nsNote' placeholder='备注（可空）' aria-label='备注' "
            "style='width:160px'> "
            "<button class='btn mini' id='addStock'>添加</button></div>"
            "</div>"
            "<h2>指数</h2>"
            "<table><tr><th>代码</th><th>名称</th><th></th></tr>%s</table>"
            "<div class='cards'>"
            "<div class='card'><div class='lbl'>新增指数</div>"
            "<input type='text' id='niCode' placeholder='sh000001' "
            "aria-label='指数代码' style='width:140px'> "
            "<input type='text' id='niName' placeholder='上证指数' aria-label='指数名称' "
            "style='width:140px'> "
            "<button class='btn mini' id='addIndex'>添加</button></div>"
            "</div>"
            "<p class='muted'>市场/货币按代码前缀自动判断（sh/sz/bj→A 股 CNY，"
            "hk→港股 HKD，其余→美股 USD）。</p>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "function call(p,ok){"
            "postJSON('/api/watchlist',p).then(function(){say(ok,true);"
            "setTimeout(function(){location.reload();},500);})"
            ".catch(function(e){say('失败：'+e.message,false);});}"
            "document.getElementById('addStock').onclick=function(){"
            "var c=document.getElementById('nsCode').value.trim();"
            "var n=document.getElementById('nsName').value.trim();"
            "if(!c||!n){say('代码和名称都要填',false);return;}"
            "call({action:'add_stock',code:c,name:n,"
            "note:document.getElementById('nsNote').value.trim()},"
            "'已添加 '+c);};"
            "document.getElementById('addIndex').onclick=function(){"
            "var c=document.getElementById('niCode').value.trim();"
            "var n=document.getElementById('niName').value.trim();"
            "if(!c||!n){say('代码和名称都要填',false);return;}"
            "call({action:'add_index',code:c,name:n},'已添加 '+c);};"
            "document.addEventListener('click',function(e){"
            "var b=e.target.closest('[data-sdel],[data-idel],[data-srename]');"
            "if(!b)return;"
            "var sd=b.getAttribute('data-sdel');"
            "var id=b.getAttribute('data-idel');"
            "var rn=b.getAttribute('data-srename');"
            "if(sd){call({action:'remove_stock',code:sd},'已删除 '+sd);return;}"
            "if(id){call({action:'remove_index',code:id},'已删除 '+id);return;}"
            "if(rn){var nn=prompt('新的名称',rn);"
            "if(nn&&nn!==rn)call({action:'rename_stock',code:rn,name:nn},"
            "'已改名');}"
            "});});</script>"
        ) % (_esc(WATCHLIST_PATH), _esc(upd), srows, irows)
        return body

    async def handle_watchlist(self, request):
        """旧地址：自选股已并入「股市」页。"""
        target = "/sources/stocks"
        tok = (request.query.get("token") or "").strip()
        if tok:
            from urllib.parse import quote
            target += "?token=" + quote(tok)
        raise web.HTTPFound(target)

    async def handle_watchlist_api(self, request):
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "data": self._watchlist_data(),
                                      "path": WATCHLIST_PATH})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = payload.get("action")
        d = self._watchlist_data()
        stocks = [s for s in (d.get("stocks") or []) if isinstance(s, dict)]
        indices = [i for i in (d.get("indices") or []) if isinstance(i, dict)]
        code = (payload.get("code") or "").strip()
        name = (payload.get("name") or "").strip()
        msg = ""
        if action == "add_stock":
            if not code or not name:
                return web.json_response(
                    {"ok": False, "errors": ["代码和名称都要填"]}, status=400)
            if any(str(s.get("code")) == code for s in stocks):
                return web.json_response(
                    {"ok": False, "errors": ["已经有 %s 了" % code]}, status=409)
            lc = code.lower()
            if lc.startswith(("sh", "sz", "bj")):
                market = "A"
            elif lc.startswith("hk"):
                market = "HK"
            else:
                market = "US"
            currency = {"A": "CNY", "HK": "HKD"}.get(market, "USD")
            stocks.append({"code": code, "name": name, "market": market,
                           "currency": currency,
                           "note": (payload.get("note") or "").strip()})
            msg = "已添加 %s %s" % (code, name)
        elif action == "remove_stock":
            n0 = len(stocks)
            stocks = [s for s in stocks if str(s.get("code")) != code]
            if len(stocks) == n0:
                return web.json_response(
                    {"ok": False, "errors": ["没有 %s" % code]}, status=404)
            msg = "已删除 %s" % code
        elif action == "rename_stock":
            hit = [s for s in stocks if str(s.get("code")) == code]
            if not hit:
                return web.json_response(
                    {"ok": False, "errors": ["没有 %s" % code]}, status=404)
            hit[0]["name"] = name or hit[0].get("name")
            msg = "%s 已改名为 %s" % (code, hit[0]["name"])
        elif action == "add_index":
            if not code or not name:
                return web.json_response(
                    {"ok": False, "errors": ["代码和名称都要填"]}, status=400)
            if any(str(i.get("code")) == code for i in indices):
                return web.json_response(
                    {"ok": False, "errors": ["已经有 %s 了" % code]}, status=409)
            indices.append({"code": code, "name": name})
            msg = "已添加指数 %s %s" % (code, name)
        elif action == "remove_index":
            n0 = len(indices)
            indices = [i for i in indices if str(i.get("code")) != code]
            if len(indices) == n0:
                return web.json_response(
                    {"ok": False, "errors": ["没有 %s" % code]}, status=404)
            msg = "已删除指数 %s" % code
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

        d["stocks"] = stocks
        d["indices"] = indices
        d["_updated"] = time.strftime("%Y-%m-%d")
        try:
            if os.path.isfile(WATCHLIST_PATH):
                bak = WATCHLIST_PATH + ".bak." + time.strftime("%Y%m%d%H%M%S")
                with open(WATCHLIST_PATH, "rb") as src, \
                        open(bak, "wb") as dst:
                    dst.write(src.read())
            tmp = WATCHLIST_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
            os.replace(tmp, WATCHLIST_PATH)
        except Exception as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        rs.audit("watchlist", msg)
        return web.json_response({"ok": True, "message": msg,
                                  "data": self._watchlist_data()})

    # ---------------- 日程与播报 ----------------

    async def _schedule_page(self) -> str:
        from core.notify import pages as _pages
        events = []
        try:
            # 日程抓取会调 icalBuddy / osascript，可能慢到秒级，别堵住事件循环
            events = await asyncio.to_thread(_pages.calendar_events, 10)
        except Exception:
            events = []
        from core import cron_store
        from core import skills as sk_mod
        from core.notify import page_config as pc
        jobs = cron_store.load()
        pcsnap = pc.snapshot()
        task_skills = list(sk_mod.enabled("task"))
        sk_opts = "".join(
            "<option value='%s'>%s</option>" % (_esc(s.get("id")), _esc(s.get("name")))
            for s in task_skills)
        wd_opts = "".join(
            "<label style='white-space:nowrap'><input type='checkbox' class='cron-day' "
            "value='%s'>%s</label> " % (d, n)
            for d, n in (("1", "一"), ("2", "二"), ("3", "三"), ("4", "四"),
                         ("5", "五"), ("6", "六"), ("0", "日")))
        month_opts = "".join("<option value='%d'>%d</option>" % (i, i)
                             for i in range(1, 32))

        def _cron_human(expr):
            parts = str(expr or "").split()
            if len(parts) != 5:
                return ""
            mi, hh, dom, mon, dow = parts
            if mon != "*" or not (mi.isdigit() and hh.isdigit()):
                return ""
            t = "%02d:%02d" % (int(hh), int(mi))
            if dom == "*" and dow == "*":
                return "每天 " + t
            if dom == "*" and dow == "1-5":
                return "每个工作日 " + t
            if dom == "*" and dow:
                names = {"0": "周日", "1": "周一", "2": "周二", "3": "周三",
                         "4": "周四", "5": "周五", "6": "周六"}
                ds = [d.strip() for d in dow.split(",")]
                if ds and all(d in names for d in ds):
                    seen = sorted({int(d) for d in ds})
                    return "每" + "、".join(names[str(d)] for d in seen) + " " + t
            if dow == "*" and dom.isdigit():
                return "每月 %s 号 %s" % (dom, t)
            return ""

        now_hm = datetime.now().strftime("%H:%M")

        def _is_past(e):
            tm = str(e.get("time") or "").strip()
            if not re.match(r"^\d{1,2}:\d{2}$", tm):
                return False
            return tm.zfill(5) < now_hm

        erows = ""
        for e in events:
            title = str(e.get("title") or "").strip()
            right = str(e.get("right") or "").strip()
            past = _is_past(e)
            cls = " class='muted'" if past else ""
            note = ("<div class='muted' style='font-size:12px'>%s</div>"
                    % _esc(right)) if right else ""
            btn = ("<button class='btn ghost mini' data-test-notify='%s'>测试</button>"
                   % _esc(title)) if title not in ("", "今天没有日程") else ""
            erows += (
                "<tr><td class='nowrap'><span%s>%s</span></td>"
                "<td><span%s>%s</span>%s</td><td class='nowrap'>%s</td></tr>"
                % (cls, _esc(str(e.get("time") or "")), cls, _esc(title),
                   note, btn))
        erows = erows or "<tr><td colspan='3' class='muted'>今天没有日程</td></tr>"

        def _what(j):
            say = str(j.get("say") or "").strip()
            if say:
                return ("<span class='pill' style='margin-right:4px'>固定文本</span>"
                        + _esc(say))
            sid = str(j.get("skill") or "")
            sk = sk_mod.get(sid) if sid else None
            name = str((sk or {}).get("name") or sid or "（未配置）")
            return ("<span class='pill' style='margin-right:4px'>技能</span>"
                    + _esc(name))

        jrows = ""
        for j in jobs:
            jid = str(j.get("id") or "")
            once = bool(j.get("once"))
            done = bool(j.get("done")) if once else False
            if not j.get("enabled", True):
                st = "<span class='pill'>已停用</span>"
            elif once:
                st = "<span class='pill %s'>%s</span>" % (
                    "ok" if done else "", "已播" if done else "待播")
            else:
                st = "<span class='pill ok'>启用</span>"
            if once:
                time_html = "<code>%s</code>" % _esc(str(j.get("once") or ""))
            else:
                expr_s = str(j.get("expr") or "")
                hum = _cron_human(expr_s)
                if hum:
                    time_html = ("%s<div class='muted'><code>%s</code></div>"
                                 % (_esc(hum), _esc(expr_s)))
                else:
                    time_html = "<code>%s</code>" % _esc(expr_s)
            last_run = str(j.get("last_run") or "—")
            last_res = str(j.get("last_result") or "").strip()
            last_html = _esc(last_run)
            if last_res:
                last_html += ("<div class='muted' style='font-size:12px'>%s</div>"
                              % _esc(last_res[:90]))
            jrows += (
                "<tr data-job-row='%s'><td>%s</td><td class='nowrap'>%s</td>"
                "<td>%s</td>"
                "<td>%s</td><td class='nowrap'>%s</td><td>%s</td>"
                "<td><button class='btn ghost mini' data-test-cron='%s'>测试</button> "
                "<button class='btn ghost mini' data-toggle-cron='%s'>%s</button> "
                "<button class='btn ghost mini' data-edit-cron='%s'>编辑</button> "
                "<button class='btn ghost mini' data-del-cron='%s'>删除</button></td></tr>"
                % (_esc(jid), _esc(j.get("name") or ""),
                   "一次性" if once else "周期性",
                   time_html, _what(j), st, last_html,
                   _esc(jid), _esc(jid),
                   "停用" if j.get("enabled", True) else "启用",
                   _esc(jid), _esc(jid)))
        jrows = jrows or ("<tr><td colspan='7' class='muted'>"
                          "还没有定时任务或提醒</td></tr>")

        import json as _json
        jobs_json = _json.dumps(jobs, ensure_ascii=False).replace("</", "<\\/")
        skills_json = _json.dumps(
            [{"id": s.get("id"), "name": s.get("name")} for s in task_skills],
            ensure_ascii=False).replace("</", "<\\/")
        js = (_SCHEDULE_JS.replace("__JOBS__", jobs_json)
              .replace("__SKILLS__", skills_json))

        body = (
            "<p class='muted'>日程来自 icalBuddy / Calendar.app / 提醒事项。"
            "「定时与提醒」统一管理：<b>固定文本</b>到点直接播（不过模型），"
            "<b>技能</b>到点执行 task 型技能（新闻、股票等）；"
            "语音里说的「20 分钟后提醒我喝水」也写在这里（一次性）。</p>"
            "<h2>今日日程</h2>"
            "<table class='sched day'><colgroup>"
            "<col style='width:72px'><col><col style='width:88px'></colgroup>"
            "<tr><th>时间</th><th>事项</th><th>操作</th></tr>%s</table>"
            "<div class='muted' style='margin:2px 0 12px'>日程缓存 "
            "<input type='number' id='calTtl' value='%s' aria-label='日程缓存秒数' "
            "style='width:90px'> 秒 · "
            "服务端重抓 <input type='number' id='calRefresh' value='%s' "
            "aria-label='服务端重抓间隔秒数' style='width:90px'> 秒 "
            "<button class='btn ghost mini' id='btnSaveCal'>保存</button></div>"
            "<h2>定时与提醒</h2>"
            "<table class='sched'><colgroup>"
            "<col style='width:15%%'><col style='width:6%%'><col style='width:15%%'>"
            "<col style='width:21%%'><col style='width:6%%'><col style='width:20%%'>"
            "<col style='width:17%%'></colgroup>"
            "<tr><th>名称</th><th>类型</th><th>时间</th><th>内容</th>"
            "<th>状态</th><th>前次播报时间</th><th>操作</th></tr>%s</table>"
            "<div class='cards'><div class='card' style='display:block'>"
            "<div class='lbl'>新增提醒 / 定时任务</div>"
            "<input type='text' id='jobName' placeholder='名称，如 上班提醒' "
            "aria-label='任务名称' style='width:150px'> "
            "<select id='jobKind' aria-label='触发类型'><option value='cron'>周期性</option>"
            "<option value='once'>一次性</option></select> "
            "<span id='wrapCron'>"
            "<select id='jFreq' aria-label='重复频率'><option value='daily'>每天</option>"
            "<option value='weekdays'>每个工作日</option><option value='weekly'>每周</option>"
            "<option value='monthly'>每月</option><option value='custom'>自定义 cron</option>"
            "</select> "
            "<span id='jWeek' style='display:none'>%s</span>"
            "<span id='jMonth' style='display:none'><select id='jMonthDay' "
            "aria-label='每月几号'>%s</select>号</span> "
            "<input type='time' id='jClock' value='08:00' aria-label='时间' "
            "style='width:96px'> "
            "<span id='jExprWrap' style='display:none'><input type='text' id='jExpr' "
            "placeholder='0 8 * * 1-5' aria-label='自定义 cron 表达式' "
            "style='width:110px'></span>"
            "</span>"
            "<span id='wrapOnce' style='display:none'>"
            "<input type='date' id='jobDate' aria-label='日期'> "
            "<input type='time' id='jobTime' value='08:00' aria-label='时间' "
            "style='width:96px'></span> "
            "<select id='jobAction' aria-label='内容类型'><option value='say'>固定文本</option>"
            "<option value='skill'>技能</option></select> "
            "<span id='wrapSay'><input type='text' id='jobSay' "
            "placeholder='要念的话，如 该上班了' aria-label='固定文本' "
            "style='width:220px'></span>"
            "<span id='wrapSkill' style='display:none'>"
            "<select id='jobSkill' aria-label='技能'>%s</select></span> "
            "<button class='btn mini' id='addJob'>添加</button>"
            "<div class='muted' id='jPreview' style='margin-top:6px'></div>"
            "<div class='muted' style='margin-top:4px'>"
            "周期用「每天 / 每个工作日 / 每周 / 每月」选，"
            "只有需要冷门表达式时才选「自定义 cron」。</div></div></div>"
            "<h2>测试播报</h2>"
            "<p class='muted'>立刻走一遍通知服务：合成语音 → 网关 → 设备播放，"
            "验证播报链路（不影响真实提醒）。</p>"
            "<p><input type='text' id='testText' "
            "value='这是一条测试播报，收到请确认。' aria-label='测试播报文本' "
            "style='width:100%%;max-width:420px'> "
            "<button class='btn' id='btnTestNotify'>立即播报</button></p>"
            "<script>%s</script>"
        ) % (erows, pcsnap["calendar_ttl"]["value"],
               pcsnap["calendar_refresh_sec"]["value"], jrows,
               wd_opts, month_opts, sk_opts, js)
        return page("日程与播报", "schedule", body)


    async def handle_schedule(self, request):
        return await self._serve(request, "schedule", self._schedule_page)

    async def handle_reminders_api(self, request):
        """兼容旧接口：一次性提醒已并入 data/cron.json（once + say）。"""
        from core import cron_store
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)

        def _items(items):
            return [{"id": j.get("id"), "due": j.get("once"),
                     "text": j.get("name") or j.get("say"),
                     "say": j.get("say"), "fired": bool(j.get("done"))}
                    for j in items if j.get("once")]

        if request.method == "GET":
            jobs = cron_store.load()
            return web.json_response({"ok": True, "items": _items(jobs),
                                      "path": cron_store.path()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = str(payload.get("action") or "")
        jobs = [dict(j) for j in cron_store.load()]
        if action == "add":
            due = cron_store.normalize_once(payload.get("due"))
            text = str(payload.get("text") or "").strip()
            if not due or not text:
                return web.json_response(
                    {"ok": False, "errors": ["时间和内容都要填"]}, status=400)
            tpl = ((self.config or {}).get("notify") or {}).get(
                "reminder_template", "时间到了，该{text}了。")
            jobs.append({"id": "rem_%d" % int(time.time() * 1000),
                         "name": text, "once": due,
                         "say": str(tpl).replace("{text}", text),
                         "enabled": True, "done": False})
            msg = "已添加提醒 %s" % due
        elif action == "remove":
            due = cron_store.normalize_once(payload.get("due"))
            text = str(payload.get("text") or "").strip()
            n0 = len(jobs)
            jobs = [j for j in jobs
                    if not (j.get("once")
                            and cron_store.normalize_once(j.get("once")) == due
                            and (str(j.get("name") or "") == text
                                 or str(j.get("say") or "") == text))]
            if len(jobs) == n0:
                return web.json_response(
                    {"ok": False, "errors": ["没有这条提醒"]}, status=404)
            msg = "已删除提醒"
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)
        cron_store.save(jobs)
        rs.audit("reminders", msg)
        return web.json_response({"ok": True, "message": msg,
                                  "items": _items(jobs)})


    async def handle_schedule_test(self, request):
        """测试播报：立刻经通知服务推一条语音到设备。"""
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("text") or "").strip()
        if not text:
            text = "这是一条测试播报，收到请确认。"
        text = text[:120]
        service = _notify_service()
        if service is None:
            return web.json_response(
                {"ok": False, "errors": ["通知服务未在本进程启动"]}, status=503)
        try:
            # 2026-12-19: 设备改走 WS 直连后连接在本进程 registry 里，先 broadcast；
            # 没人接（例如还挂在 MQTT 网关）再回退 gateway_notify。
            res = await service.broadcast(text)
            if not res:
                res = await service.gateway_notify(text)
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:200]]}, status=500)
        if res is None:
            return web.json_response(
                {"ok": False, "errors": ["网关下发失败（检查 notify.gateway 配置）"]},
                status=502)
        rs.audit("notify", "测试播报 " + text[:20])
        return web.json_response({"ok": True, "message": "已下发测试播报"})

    # ---------------- 定时任务（data/cron.json） ----------------

    async def handle_cron_api(self, request):
        from core import cron_store
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "jobs": cron_store.load()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = str(payload.get("action") or "")
        jobs = [dict(j) for j in cron_store.load()]

        def _parse_job_fields(j):
            """校验并抽取可写字段，返回 (fields, error)。"""
            j = j or {}
            name = str((j or {}).get("name") or "").strip()
            if not name:
                return None, "名称必填"
            expr = str((j or {}).get("expr") or "").strip()
            once = cron_store.normalize_once((j or {}).get("once"))
            skill_id = str((j or {}).get("skill") or "").strip()
            say = str((j or {}).get("say") or "").strip()
            if once:
                dt = cron_store.parse_once(once)
                if dt is None:
                    return None, "一次性时间格式应为 YYYY-MM-DD HH:MM"
                if dt <= datetime.now():
                    return None, "一次性时间已经过去了"
            elif expr:
                if len(expr.split()) != 5:
                    return None, "cron 表达式要 5 段：分 时 日 月 周"
            else:
                return None, "要么填 cron 表达式，要么填一次性时间"
            if len(say) > 500:
                return None, "固定文本太长（最多 500 字）"
            if not say:
                if not skill_id:
                    return None, "固定文本和技能至少要填一个"
                from core import skills as sk_mod
                sk = sk_mod.get(skill_id)
                if not sk or str(sk.get("kind")) != "task":
                    return None, "技能不存在或不是 task 型：%s" % skill_id
            fields = {"name": name, "enabled": True}
            if once:
                fields["once"] = once
                fields["done"] = False
            else:
                fields["expr"] = expr
            if say:
                fields["say"] = say
            else:
                fields["skill"] = skill_id
            return fields, None

        if action in ("add", "update"):
            j = payload.get("job") or {}
            fields, err = _parse_job_fields(j)
            if err:
                return web.json_response(
                    {"ok": False, "errors": [err]}, status=400)
            if action == "update":
                jid = str(payload.get("id") or "").strip()
                hit = next((x for x in jobs if x.get("id") == jid), None)
                if hit is None:
                    return web.json_response(
                        {"ok": False, "errors": ["没有这条任务"]}, status=404)
                for k in ("expr", "once", "say", "skill", "done"):
                    hit.pop(k, None)
                hit.update(fields)
                hit.pop("last_run", None)
                hit.pop("last_result", None)
                msg = "修改%s %s" % (
                    "提醒" if fields.get("once") else "定时任务", fields["name"])
            else:
                jid = str((j or {}).get("id") or "").strip() or (
                    "job_" + str(int(time.time())))
                while any(x.get("id") == jid for x in jobs):
                    jid = jid + "_x"
                item = {"id": jid}
                item.update(fields)
                jobs.append(item)
                msg = "新增%s %s" % (
                    "提醒" if fields.get("once") else "定时任务", fields["name"])

        elif action == "delete":
            jid = str(payload.get("id") or "").strip()
            n0 = len(jobs)
            jobs = [x for x in jobs if x.get("id") != jid]
            if len(jobs) == n0:
                return web.json_response(
                    {"ok": False, "errors": ["没有这条任务"]}, status=404)
            msg = "删除定时任务/提醒 %s" % jid
        elif action == "toggle":
            jid = str(payload.get("id") or "").strip()
            hit = next((x for x in jobs if x.get("id") == jid), None)
            if hit is None:
                return web.json_response(
                    {"ok": False, "errors": ["没有这条任务"]}, status=404)
            hit["enabled"] = not bool(hit.get("enabled", True))
            msg = "%s：%s" % (hit.get("name"), "启用" if hit["enabled"] else "停用")
        elif action == "run":
            jid = str(payload.get("id") or "").strip()
            job = next((x for x in jobs if x.get("id") == jid), None)
            if job is None:
                return web.json_response(
                    {"ok": False, "errors": ["没有这条任务"]}, status=404)
            say = str(job.get("say") or "").strip()
            out = None
            if say:
                service = _notify_service()
                if service is None:
                    return web.json_response(
                        {"ok": False, "errors": ["通知服务未在本进程启动"]},
                        status=503)
                try:
                    res = await service.broadcast(say)
                    if not res:
                        res = await service.gateway_notify(say)
                except Exception as e:
                    return web.json_response(
                        {"ok": False, "errors": [str(e)[:200]]}, status=500)
                if not res:
                    return web.json_response(
                        {"ok": False, "errors": ["网关未下发（检查 notify.gateway 配置）"]},
                        status=502)
                out = "已播报：" + say[:120]
            else:
                from core import skills as sk_mod, skill_runner
                sk = sk_mod.get(str(job.get("skill") or ""))
                if not sk or str(sk.get("kind")) != "task":
                    return web.json_response(
                        {"ok": False, "errors": ["绑定的技能不存在或不是 task 型"]},
                        status=400)
                try:
                    out = await skill_runner.run(sk, self.config or {})
                except Exception as e:
                    return web.json_response(
                        {"ok": False, "errors": [str(e)[:200]]}, status=500)
                out = "已执行：" + ((out or "完成")[:200])
            job["last_run"] = time.strftime("%Y-%m-%d %H:%M")
            job["last_result"] = (out or "")[:200]
            cron_store.save(jobs)
            rs.audit("cron", "手动测试 %s" % job.get("name"))
            return web.json_response({"ok": True, "message": out or "完成"})
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

        try:
            if os.path.isfile(cron_store.path()):
                bak = cron_store.path() + ".bak." + time.strftime("%Y%m%d%H%M%S")
                with open(cron_store.path(), "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            cron_store.save(jobs)
        except Exception as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        rs.audit("cron", msg)
        return web.json_response({"ok": True, "message": msg, "jobs": cron_store.load()})


    # ---------------- 邮箱（IMAP 配置） ----------------

    def _mail_page(self) -> str:
        from core.notify import mail_feed as mf
        from core.notify import page_config as pc
        mail_ttl = pc.snapshot()["mail_ttl"]["value"]
        cfg = mf._cfg()
        has_pwd = bool(str(cfg.get("app_password") or "").strip())
        cache_ts = 0.0
        cache_n = 0
        cache_items = []
        try:
            with open(mf.CACHE, encoding="utf-8") as f:
                d = json.load(f)
            cache_ts = float(d.get("ts") or 0)
            cache_items = d.get("items") or []
            cache_n = len(cache_items)
        except Exception:
            pass
        imap_on = mf.has_imap_credentials()
        src = ("IMAP 直连 Gmail（xiaozhi-server 每 5 分钟刷新）"
               if imap_on else
               "Mail.app AppleScript（OpenClaw 的「重要邮件缓存刷新」每 5 分钟跑）")
        rows = "".join(
            "<tr><td>%s</td><td>%s</td><td class='muted'>%s</td></tr>"
            % (_esc(i.get("from")), _esc(i.get("subject")), _esc(i.get("time")))
            for i in cache_items[:8]) or (
            "<tr><td colspan='3' class='muted'>还没有缓存</td></tr>")
        body = (
            "<h2>状态</h2>"
            "<table>"
            "<tr><td class='k'>当前来源</td><td>%s</td></tr>"
            "<tr><td class='k'>缓存</td><td>%s（上次刷新 %s）</td></tr>"
            "<tr><td class='k'>邮件缓存（屏幕）</td><td>"
            "<input type='number' id='mailTtl' value='%s' aria-label='邮件缓存时长' "
            "style='width:100px'> 秒 "
            "<button class='btn ghost mini' id='btnSaveMailTtl'>保存</button></td></tr>"
            "</table>"
            "<h2>邮箱设置</h2>"
            "<p class='muted'>IMAP 直连 Gmail 需要一个 <b>应用专用密码</b>："
            "Google 账号 → 安全性 → 两步验证 → 应用专用密码（生成 16 位）。"
            "它不是 Google 账号密码。</p>"
            "<div class='card' style='display:block'>"
            "<div class='hint'>邮箱地址</div>"
            "<input type='text' id='mailEmail' value='%s' aria-label='邮箱地址' "
            "style='width:100%%'>"
            "<div class='hint'>应用专用密码%s</div>"
            "<input type='password' id='mailPwd' value='' placeholder='%s' "
            "aria-label='应用专用密码' style='width:100%%'>"
            "<div class='hint'>读取的标签/邮箱名（Gmail 的「重要」标签）</div>"
            "<input type='text' id='mailBox' value='%s' aria-label='读取的标签或邮箱名' "
            "style='width:100%%'>"
            "<div class='hint'>扫描多少封</div>"
            "<input type='number' id='mailScan' value='%s' aria-label='扫描邮件数量' "
            "style='width:120px'>"
            "<p style='margin-top:14px'>"
            "<button class='btn' id='btnSaveMail'>保存</button> "
            "<button class='btn ghost' id='btnRefreshMail'>立即刷新</button></p>"
            "</div>"
            "<h2>最近邮件（缓存）</h2>"
            "<table><tr><th>发件人</th><th>主题</th><th>时间</th></tr>%s</table>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "document.getElementById('btnSaveMail').onclick=function(){"
            "var p={action:'save',email:document.getElementById('mailEmail').value.trim(),"
            "app_password:document.getElementById('mailPwd').value,"
            "mailbox:document.getElementById('mailBox').value.trim(),"
            "scan:document.getElementById('mailScan').value};"
            "postJSON('/api/mail',p).then(function(){say('已保存',true);"
            "setTimeout(function(){location.reload();},500);})"
            ".catch(function(e){say('失败：'+e.message,false);});};"
            "document.getElementById('btnRefreshMail').onclick=function(){"
            "say('正在刷新…',true);"
            "postJSON('/api/mail',{action:'refresh'}).then(function(j){"
            "say(j.message||'已刷新',true);"
            "setTimeout(function(){location.reload();},600);})"
            ".catch(function(e){say('失败：'+e.message,false);});};"
            "document.getElementById('btnSaveMailTtl').onclick=function(){"
            "postJSON('/api/page-config',{values:{mail_ttl:"
            "document.getElementById('mailTtl').value}}).then(function(){"
            "say('已保存',true);}).catch(function(e){"
            "say('失败：'+e.message,false);});};"
            "});</script>"
        ) % (_esc(src), _esc("%d 封" % cache_n),
             _esc(_ts(cache_ts) if cache_ts else "—"),
             _esc(mail_ttl),
             _esc(cfg.get("email") or ""),
             "（已设置，留空不改）" if has_pwd else "（还没设置）",
             "留空不改" if has_pwd else "粘贴 16 位应用专用密码",
             _esc(cfg.get("mailbox") or "重要"),
             _esc(cfg.get("scan") or 30),
             rows)
        return page("邮箱", "mail", body)

    async def handle_mail(self, request):
        return await self._serve(request, "mail", self._mail_page)

    async def handle_mail_api(self, request):
        from core.notify import mail_feed as mf
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            c = mf._cfg()
            return web.json_response({
                "ok": True,
                "source": "imap" if mf.has_imap_credentials() else "applescript",
                "email": c.get("email") or "",
                "mailbox": c.get("mailbox") or "重要",
                "scan": c.get("scan") or 30,
                "has_password": bool(str(c.get("app_password") or "").strip()),
            })
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = str(payload.get("action") or "")
        if action == "save":
            email = str(payload.get("email") or "").strip()
            pwd = str(payload.get("app_password") or "").strip()
            mailbox = str(payload.get("mailbox") or "重要").strip() or "重要"
            try:
                scan = max(1, min(60, int(payload.get("scan") or 30)))
            except Exception:
                scan = 30
            cur = dict(mf._cfg())
            cur["email"] = email
            cur["mailbox"] = mailbox
            cur["scan"] = scan
            if pwd:
                cur["app_password"] = pwd
            try:
                if os.path.isfile(mf.CONF):
                    bak = mf.CONF + ".bak." + time.strftime("%Y%m%d%H%M%S")
                    with open(mf.CONF, "rb") as src, open(bak, "wb") as dst:
                        dst.write(src.read())
                tmp = mf.CONF + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(cur, f, ensure_ascii=False, indent=1)
                os.chmod(tmp, 0o600)
                os.replace(tmp, mf.CONF)
            except Exception as e:
                return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
            rs.audit("mail", "保存邮箱设置 %s" % email)
            return web.json_response({"ok": True, "message": "已保存邮箱设置"})
        if action == "refresh":
            if not mf.has_imap_credentials():
                return web.json_response(
                    {"ok": False, "errors": ["还没配置应用专用密码，无法 IMAP 刷新"]},
                    status=400)
            rows, err = await asyncio.to_thread(mf.refresh)
            if err:
                return web.json_response({"ok": False, "errors": [err]}, status=502)
            return web.json_response({"ok": True,
                                      "message": "已刷新 %d 封邮件" % len(rows)})
        return web.json_response(
            {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

    # ---------------- 技能（data/skills.json） ----------------

    def _skills_page(self) -> str:
        from core import skills as sk_mod
        skills = sk_mod.load()
        kinds = [
            ("prompt", "提示词型", "拼进系统提示词，语音口令触发（设备下次连接生效）"),
            ("dialog", "对话模式", "整段系统提示词 + 关工具，立即生效"),
            ("task", "任务型", "无头执行（LLM + 工具），定时任务或手动测试触发"),
        ]
        groups = []
        for k, lbl, desc in kinds:
            items = [s for s in skills if str(s.get("kind") or "prompt") == k]
            if not items:
                continue
            cards = []
            for s in items:
                sid = str(s.get("id") or "")
                enabled = bool(s.get("enabled", True))
                trg = [str(x) for x in (s.get("triggers") or []) if str(x).strip()]
                if k == "task":
                    trig_note = "定时 / 手动触发"
                elif trg:
                    trig_note = "触发：" + "、".join(trg[:3]) + ("…" if len(trg) > 3 else "")
                else:
                    trig_note = "未设触发语"
                prompt = " ".join(str(s.get("prompt") or "").split())
                if len(prompt) > 90:
                    prompt = prompt[:90] + "…"
                cards.append(
                    "<a class='card skill-card' href='/skills/%s'>"
                    "<div class='skill-head'>"
                    "<div class='name'>%s</div>"
                    "<span class='pill %s'>%s</span></div>"
                    "<div class='skill-id'>%s</div>"
                    "<div class='desc'>%s</div>"
                    "<div class='skill-foot'>%s</div></a>"
                    % (_esc(sid), _esc(s.get("name") or sid),
                       "ok" if enabled else "",
                       "启用" if enabled else "停用", _esc(sid),
                       _esc(prompt or "（无提示词）"), _esc(trig_note)))
            groups.append(
                "<div class='section-head'><h2>%s</h2>"
                "<span class='muted'>%s</span></div>"
                "<div class='skill-grid'>%s</div>"
                % (_esc(lbl), _esc(desc), "".join(cards)))
        n_on = sum(1 for s in skills if s.get("enabled", True))
        body = (
            "<div class='page-head'><p class='muted'>共 %d 个技能，%d 个启用。"
            "点卡片查看 / 编辑。</p>"
            "<a class='btn' href='/skills/new'>新增技能</a></div>"
            "%s"
            "<p class='muted' style='margin-top:20px'>技能文件：<code>%s</code></p>"
        ) % (len(skills), n_on,
             "".join(groups) or (
                 "<div class='card' style='display:block'><p class='muted'>"
                 "还没有技能，点右上角「新增技能」。</p></div>"),
             _esc(sk_mod.path()))
        return page("技能", "skills", body)


    async def handle_skills(self, request):
        return await self._serve(request, "skills", self._skills_page)

    def _skill_edit_page(self, sid=None) -> str:
        from core import skills as sk_mod
        is_new = sid is None
        s = {} if is_new else (sk_mod.get(str(sid)) or {})
        if not is_new and not s:
            return page("技能", "skills",
                        "<p><a href='/skills'>← 返回技能列表</a></p>"
                        "<div class='err'>没有这个技能：%s</div>" % _esc(sid))
        kind = str(s.get("kind") or "prompt")
        sid_v = "" if is_new else str(s.get("id") or "")
        title = "新增技能" if is_new else ("技能 · %s" % (s.get("name") or sid_v))
        del_btn = "" if is_new else (
            "<button class='btn ghost' id='btnDelSkill' style='margin-left:auto'>删除</button>")
        form_card = (
            "<div class='card' style='display:block'>"
            "<div class='form-grid'>"
            "<div class='field'><label for='skId'>ID（小写字母/数字/下划线/连字符）</label>"
            "<input type='text' id='skId' value='%s'%s></div>"
            "<div class='field'><label for='skName'>名称</label>"
            "<input type='text' id='skName' value='%s'></div>"
            "<div class='field'><label for='skKind'>类型</label>"
            "<select id='skKind'>"
            "<option value='prompt'%s>提示词型</option>"
            "<option value='dialog'%s>对话模式</option>"
            "<option value='task'%s>任务型（无头执行）</option></select></div>"
            "<div class='field'><label>状态</label><label class='muted' "
            "style='font-weight:400'><input type='checkbox' id='skEnabled'%s> 启用</label></div>"
            "<div class='field'><label for='skTriggers'>触发语（逗号或换行分隔；"
            "对话模式按子串匹配）</label>"
            "<input type='text' id='skTriggers' value='%s'></div>"
            "<div class='field'><label for='skExits'>退出口令（对话模式用）</label>"
            "<input type='text' id='skExits' value='%s'></div>"
            "<div class='field full'><label for='skPrompt'>提示词</label>"
            "<textarea id='skPrompt' rows='7'>%s</textarea></div>"
            "<div class='field full'><label for='skEnter'>进入时回复（对话模式）</label>"
            "<input type='text' id='skEnter' value='%s'></div>"
            "</div>"
            "<p class='form-actions'><button class='btn' id='btnSaveSkill'>保存</button>%s</p>"
            "</div>"
        ) % (_esc(sid_v), " readonly" if not is_new else "",
             _esc(s.get("name") or ""),
             " selected" if kind == "prompt" else "",
             " selected" if kind == "dialog" else "",
             " selected" if kind == "task" else "",
             " checked" if s.get("enabled", True) else "",
             _esc("、".join(str(x) for x in (s.get("triggers") or []))),
             _esc("、".join(str(x) for x in (s.get("exit_triggers") or []))),
             _esc(s.get("prompt") or ""),
             _esc(s.get("enter_reply") or ""), del_btn)

        tabs = ""
        ai_panel = ""
        if is_new:
            tabs = (
                "<div class='tabs' role='tablist' aria-label='创建方式'>"
                "<button type='button' class='tab on' id='tabBtnManual' role='tab' "
                "aria-selected='true' aria-controls='tabManual'>人工创建</button>"
                "<button type='button' class='tab' id='tabBtnAi' role='tab' "
                "aria-selected='false' aria-controls='tabAi'>智能创建</button></div>"
            )
            ai_panel = (
                "<div id='tabAi' class='tab-panel' role='tabpanel' hidden>"
                "<div class='card' style='display:block'>"
                "<div class='form-grid'><div class='field full'>"
                "<label for='genDesc'>描述你想要的技能</label>"
                "<textarea id='genDesc' rows='7' "
                "placeholder='例如：创建一个辩论技能，小智作为反方和我辩论，观点鲜明、说话简短。'></textarea>"
                "<div class='hint'>说清用途、规则和互动方式。生成后会自动填入"
                "「人工创建」表单，你可以检查修改再保存。</div>"
                "</div></div>"
                "<div class='form-actions'><button class='btn' id='btnGenSkill'>"
                "智能生成技能</button><span id='genStatus' class='muted'></span></div>"
                "</div></div>"
            )

        script = (
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var ISNEW=%s;"
            "function list(v){return String(v||'').split(/[,，、;；\\n]+/)"
            ".map(function(x){return x.trim();}).filter(Boolean);}"
            "document.getElementById('btnSaveSkill').onclick=function(){"
            "var s={id:(document.getElementById('skId').value||'').trim(),"
            "name:(document.getElementById('skName').value||'').trim(),"
            "kind:document.getElementById('skKind').value,"
            "enabled:document.getElementById('skEnabled').checked,"
            "triggers:list(document.getElementById('skTriggers').value),"
            "exit_triggers:list(document.getElementById('skExits').value),"
            "prompt:document.getElementById('skPrompt').value||'',"
            "enter_reply:document.getElementById('skEnter').value||''};"
            "postJSON('/api/skills',{action:ISNEW?'add':'save',skill:s})"
            ".then(function(){say('已保存',true);"
            "setTimeout(function(){location.href='/skills';},500);})"
            ".catch(function(err){say('失败：'+err.message,false);});};"
            "var db=document.getElementById('btnDelSkill');"
            "if(db)db.onclick=function(){"
            "if(!confirm('删除这个技能？'))return;"
            "postJSON('/api/skills',{action:'delete',id:document.getElementById('skId').value})"
            ".then(function(){location.href='/skills';})"
            ".catch(function(err){say('失败：'+err.message,false);});};"
            "function showTab(n){"
            "var bs=document.querySelectorAll('.tabs .tab');"
            "for(var i=0;i<bs.length;i++){var on=bs[i].getAttribute('aria-controls')"
            "===(n==='manual'?'tabManual':'tabAi');"
            "bs[i].classList.toggle('on',on);"
            "bs[i].setAttribute('aria-selected',on?'true':'false');}"
            "var pm=document.getElementById('tabManual'),pa=document.getElementById('tabAi');"
            "if(pm)pm.hidden=(n!=='manual');if(pa)pa.hidden=(n!=='ai');}"
            "var bm=document.getElementById('tabBtnManual');"
            "if(bm)bm.onclick=function(){showTab('manual');};"
            "var ba=document.getElementById('tabBtnAi');"
            "if(ba)ba.onclick=function(){showTab('ai');};"
            "var bg=document.getElementById('btnGenSkill');"
            "if(bg)bg.onclick=function(){"
            "var d=(document.getElementById('genDesc').value||'').trim();"
            "if(!d){say('先写一句技能描述',false);return;}"
            "var st=document.getElementById('genStatus');"
            "st.textContent='正在生成…';say('正在生成技能定义…',true);"
            "fetch('/api/skills/generate',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({description:d})}).then(function(r){"
            "return r.json().then(function(j){"
            "if(!r.ok)throw new Error((j.errors||[]).join('；')||'生成失败');"
            "return j;});}).then(function(j){var s=j.skill||{};"
            "document.getElementById('skId').value=s.id||'';"
            "document.getElementById('skName').value=s.name||'';"
            "document.getElementById('skKind').value=s.kind||'dialog';"
            "document.getElementById('skTriggers').value=(s.triggers||[]).join('、');"
            "document.getElementById('skExits').value=(s.exit_triggers||[]).join('、');"
            "document.getElementById('skPrompt').value=s.prompt||'';"
            "document.getElementById('skEnter').value=s.enter_reply||'';"
            "st.textContent='已生成，请检查后保存';showTab('manual');"
            "say('已生成，请检查后保存',true);"
            "}).catch(function(e){st.textContent='';"
            "say('生成失败：'+e.message,false);});};"
            "});</script>"
        ) % ("true" if is_new else "false")

        if is_new:
            body = (
                "<div class='page-head'><p><a href='/skills'>← 返回技能列表</a></p></div>"
                + tabs
                + "<div id='tabManual' class='tab-panel' role='tabpanel'>"
                + form_card + "</div>" + ai_panel + script
            )
        else:
            body = (
                "<div class='page-head'><p><a href='/skills'>← 返回技能列表</a></p></div>"
                + form_card + script
            )
        return page(title, "skills", body)


    async def handle_skill_new(self, request):
        return await self._serve(request, "skills", lambda: self._skill_edit_page(None))

    async def handle_skill_detail(self, request):
        sid = request.match_info.get("sid") or ""
        return await self._serve(request, "skills",
                                 lambda: self._skill_edit_page(sid))

    async def handle_skills_api(self, request):
        from core import skills as sk_mod
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "skills": sk_mod.load(),
                                      "path": sk_mod.path()})
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = str(payload.get("action") or "")
        skills = [dict(s) for s in sk_mod.load()]

        def _parse_list(v):
            if isinstance(v, list):
                return [str(x).strip() for x in v if str(x).strip()]
            return [x.strip() for x in re.split(r"[,，、;；\n]+", str(v or ""))
                    if x.strip()]

        def _norm(raw, is_new):
            sid = str(raw.get("id") or "").strip().lower()
            if is_new:
                if not re.match(r"^[a-z0-9][a-z0-9_-]{1,40}$", sid):
                    return None, "id 只能用小写字母/数字/下划线/连字符（2-41 位）"
                if any(x.get("id") == sid for x in skills):
                    return None, "id 已存在：%s" % sid
            name = str(raw.get("name") or "").strip()
            if not name:
                return None, "名称不能为空"
            kind = str(raw.get("kind") or "prompt")
            if kind not in ("prompt", "dialog", "task"):
                return None, "kind 只能是 prompt / dialog / task"
            prompt = str(raw.get("prompt") or "")
            if not prompt.strip():
                return None, "提示词不能为空"
            return {
                "id": sid,
                "name": name,
                "kind": kind,
                "enabled": bool(raw.get("enabled", True)),
                "triggers": _parse_list(raw.get("triggers")),
                "exit_triggers": _parse_list(raw.get("exit_triggers")),
                "prompt": prompt,
                "enter_reply": str(raw.get("enter_reply") or ""),
            }, None

        if action == "delete":
            sid = str(payload.get("id") or "").strip()
            n0 = len(skills)
            skills = [s for s in skills if s.get("id") != sid]
            if len(skills) == n0:
                return web.json_response(
                    {"ok": False, "errors": ["没有这个技能：%s" % sid]}, status=404)
            msg = "删除技能 %s" % sid
        elif action in ("save", "add"):
            raw = payload.get("skill")
            if not isinstance(raw, dict):
                return web.json_response(
                    {"ok": False, "errors": ["缺少 skill"]}, status=400)
            is_new = action == "add"
            sk, err = _norm(raw, is_new)
            if err:
                return web.json_response({"ok": False, "errors": [err]}, status=400)
            if is_new:
                skills.append(sk)
                msg = "新增技能 %s" % sk["id"]
            else:
                hit = False
                for i, s in enumerate(skills):
                    if s.get("id") == sk["id"]:
                        skills[i] = sk
                        hit = True
                        break
                if not hit:
                    return web.json_response(
                        {"ok": False, "errors": ["没有这个技能：%s" % sk["id"]]},
                        status=404)
                msg = "保存技能 %s" % sk["id"]
        else:
            return web.json_response(
                {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

        try:
            if os.path.isfile(sk_mod.path()):
                bak = sk_mod.path() + ".bak." + time.strftime("%Y%m%d%H%M%S")
                with open(sk_mod.path(), "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            sk_mod.save(skills)
        except Exception as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        rs.audit("skills", msg)
        return web.json_response({"ok": True, "message": msg, "skills": sk_mod.load()})

    async def handle_skill_generate(self, request):
        """POST {description}：用「创建技能」技能让 LLM 生成技能定义（不落盘）。"""
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        desc = str((payload or {}).get("description") or "").strip()
        if not desc:
            return web.json_response(
                {"ok": False, "errors": ["请填写技能描述"]}, status=400)
        from core import skill_runner
        try:
            skill = await asyncio.to_thread(
                skill_runner.generate_skill, desc[:2000], self.config or {})
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": [str(e)[:300]]}, status=502)
        try:
            rs.audit("skills", "智能生成技能 %s" % skill.get("id"))
        except Exception:
            pass
        return web.json_response({"ok": True, "skill": skill})

    # ---------------- MCP ----------------

    def _mcp_page(self) -> str:
        # 1) 设备 MCP 工具（设备在 tools/list 时上报，mcp_handler 落盘）
        devices = {}
        try:
            with open(os.path.join(DATA_DIR, "mcp_device_tools.json"),
                      encoding="utf-8") as f:
                devices = (json.load(f) or {}).get("devices") or {}
        except Exception:
            devices = {}
        dev_tools_total = 0
        dev_html = []
        for did, info in devices.items():
            tools = info.get("tools") or []
            dev_tools_total += len(tools)
            rows = "".join(
                "<tr><td class='nw'><code>%s</code></td><td>%s</td></tr>"
                % (_esc(t.get("name")), _esc((t.get("description") or "")[:200]))
                for t in tools) or "<tr><td colspan='2' class='muted'>（空）</td></tr>"
            dev_html.append(
                "<h3 class='subhead'><code>%s</code> "
                "<span class='muted'>· 上报于 %s</span> "
                "<span class='pill'>%d 个工具</span></h3>"
                "<table><tr><th>工具</th><th>说明</th></tr>%s</table>"
                % (_esc(did), _esc(_ts(info.get("ts") or 0)), len(tools), rows))
        if not dev_html:
            dev_html.append(
                "<p class='muted'>还没有设备上报过 MCP 工具（设备重连后会更新）。</p>")

        # 2) 本地函数工具（plugins_func）
        local_rows = ""
        local_total = 0
        local_on = 0
        try:
            from plugins_func.loadplugins import auto_import_modules
            auto_import_modules("plugins_func.functions")
        except Exception:
            pass
        try:
            from plugins_func.register import all_function_registry, module_func_map
            cfg = self.config or {}
            cfg_funcs = [str(x) for x in
                         ((((cfg.get("Intent") or {}).get("function_call") or {})
                           .get("functions")) or [])]
            mod_of = {}
            for mod, names in (module_func_map or {}).items():
                for n2 in names:
                    mod_of[n2] = mod
            items = []
            for name, item in sorted(all_function_registry.items()):
                d = getattr(item, "description", None)
                if isinstance(d, dict):
                    desc = str((d.get("function") or {}).get("description") or "")
                else:
                    desc = str(d or "")
                tname = getattr(getattr(item, "type", None), "name", "")
                on = (name in cfg_funcs) or (mod_of.get(name) in cfg_funcs)
                if on:
                    local_on += 1
                local_total += 1
                items.append(
                    "<tr><td class='nw'><code>%s</code></td>"
                    "<td class='nw'><span class='pill %s'>%s</span></td>"
                    "<td class='nw muted'>%s</td><td>%s</td></tr>"
                    % (_esc(name), "ok" if on else "",
                       "启用" if on else "未列出", _esc(tname), _esc(desc[:200])))
            local_rows = "".join(items)
        except Exception as e:
            local_rows = ("<tr><td colspan='4' class='muted'>读取失败：%s</td></tr>"
                          % _esc(e))

        # 3) 外部 MCP 接入点
        ep = str((self.config or {}).get("mcp_endpoint") or "").strip()
        ep_set = bool(ep and "你的" not in ep)
        if not ep_set:
            ep_html = ("<span class='muted'>未配置（data/.config.yaml 的 "
                       "mcp_endpoint 还是占位）</span>")
        else:
            ep_html = "<code>%s</code>" % _esc(re.sub(r"token=[^&]+", "token=***", ep))

        cards = (
            "<div class='cards'>"
            "<div class='card'><div class='lbl'>设备 MCP</div>"
            "<div class='num sm'>%d 台 · %d 个工具</div></div>"
            "<div class='card'><div class='lbl'>本地函数</div>"
            "<div class='num sm'>%d / %d 启用</div></div>"
            "<div class='card'><div class='lbl'>外部 MCP</div>"
            "<div class='num sm'>%s</div></div>"
            "</div>"
        ) % (len(devices), dev_tools_total, local_on, local_total,
             "已配置" if ep_set else "未配置")

        body = (
            "%s"
            "<div class='section-head'><h2>设备 MCP 工具</h2>"
            "<span class='muted'>设备上报的 tools/list，保存在 "
            "<code>data/mcp_device_tools.json</code></span></div>%s"
            "<div class='section-head'><h2>本地函数工具（function call）</h2>"
            "<span class='muted'>在 <code>Intent.function_call.functions</code> "
            "里列出才启用</span></div>"
            "<table><tr><th>名字</th><th>状态</th><th>类型</th><th>说明</th></tr>"
            "%s</table>"
            "<div class='section-head'><h2>外部 MCP 接入点</h2></div>"
            "<table><tr><th>接入点</th><td>%s</td></tr></table>"
        ) % (cards, "".join(dev_html), local_rows, ep_html)
        return page("MCP", "mcp", body)


    async def handle_mcp(self, request):
        return await self._serve(request, "mcp", self._mcp_page)

    # ---------------- 模型（base_url / api_key 可编辑） ----------------

    def _llm_page(self) -> str:
        try:
            import yaml
            with open(CONFIG_YAML, encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
        except Exception as e:
            return page("模型", "llm",
                        "<div class='err'>读取配置失败：%s</div>" % _esc(e))
        sel = cfg.get("selected_module") or {}
        llm_all = cfg.get("LLM") or {}

        def mask(v):
            s = str(v or "")
            if not s:
                return "（空）"
            if "你的" in s:
                return "未填写（占位符）"
            if len(s) <= 8:
                return "*" * len(s)
            return "%s…%s（%d 字符）" % (s[:4], s[-4:], len(s))

        edit_names = [f[0] for f in LLM_EDIT_FIELDS]

        def editable_rows(section, name, node):
            node = node or {}
            out = []
            if "type" in node:
                out.append(
                    "<tr><td class='k'>类型（type）</td><td><code>%s</code>"
                    " <span class='muted'>只读</span></td></tr>"
                    % _esc(node.get("type")))
            for field, label, kind in LLM_EDIT_FIELDS:
                if field not in node and field not in (
                        "model_name", "base_url", "api_key"):
                    continue
                cur = node.get(field)
                if kind == "password":
                    out.append(
                        "<tr><td class='k'>%s</td><td>"
                        "<input type='password' data-sec='%s' data-name='%s' "
                        "data-field='%s' aria-label='%s' value='' placeholder='留空不改' "
                        "style='width:100%%;max-width:460px'> "
                        "<span class='muted'>当前：%s</span></td></tr>"
                        % (_esc(label), _esc(section), _esc(name),
                           _esc(field), _esc(label), _esc(mask(cur))))
                else:
                    out.append(
                        "<tr><td class='k'>%s</td><td>"
                        "<input type='text' data-sec='%s' data-name='%s' "
                        "data-field='%s' aria-label='%s' value='%s' data-orig='%s' "
                        "style='width:100%%;max-width:460px'></td></tr>"
                        % (_esc(label), _esc(section), _esc(name),
                           _esc(field), _esc(label), _esc(cur), _esc(cur)))
            for k, v in node.items():
                if k == "type" or k in edit_names:
                    continue
                if isinstance(v, (dict, list)):
                    continue
                if any(t in str(k).lower() for t in ("key", "secret", "password")):
                    v = mask(v)
                out.append("<tr><td class='k'>%s</td><td>%s</td></tr>"
                           % (_esc(k), _esc(v)))
            return "".join(out)

        def ro_rows(node):
            out = []
            for k, v in (node or {}).items():
                if isinstance(v, (dict, list)):
                    continue
                if any(t in str(k).lower() for t in ("key", "secret", "password")):
                    v = mask(v)
                out.append("<tr><td class='k'>%s</td><td>%s</td></tr>"
                           % (_esc(k), _esc(v)))
            return "".join(out) or (
                "<tr><td colspan='2' class='muted'>（空）</td></tr>")

        chain = []
        lname = sel.get("LLM")
        node = llm_all.get(lname) or {}
        if str(node.get("type")) == "fallback":
            pri = node.get("primary")
            chain.append(("主", pri, llm_all.get(pri) or {}))
            for fb in (node.get("fallback") or []):
                chain.append(("备用", fb, llm_all.get(fb) or {}))
        else:
            chain.append(("当前", lname, node))
        order_txt = " → ".join(
            "%s（%s）" % (nm, order) for order, nm, _ in chain)

        chain_html = ""
        for order, nm, nd in chain:
            chain_html += (
                "<h3 class='subhead'>%s · %s</h3>"
                "<table>%s</table>"
                % (_esc(order), _esc(nm), editable_rows("LLM", nm, nd)))

        vllm_name = sel.get("VLLM")
        vllm_node = (cfg.get("VLLM") or {}).get(vllm_name) or {}
        vllm_html = (
            "<h2>视觉模型（VLLM）</h2>"
            "<p class='muted'>selected_module.VLLM = <code>%s</code></p>"
            "<table>%s</table>"
            % (_esc(vllm_name), editable_rows("VLLM", vllm_name, vllm_node)))
        asr_html = (
            "<h2>语音识别（ASR）</h2>"
            "<p class='muted'>selected_module.ASR = <code>%s</code></p>"
            "<table>%s</table>"
            % (_esc(sel.get("ASR")),
               ro_rows((cfg.get("ASR") or {}).get(sel.get("ASR")))))
        tts_name = sel.get("TTS")
        tts_node = (cfg.get("TTS") or {}).get(tts_name) or {}
        tts_other = []
        for k, v in tts_node.items():
            if isinstance(v, (dict, list)) or k in ("voice", "sid"):
                continue
            if any(t in str(k).lower() for t in ("key", "secret", "password")):
                v = mask(v)
            tts_other.append("<tr><td class='k'>%s</td><td>%s</td></tr>"
                             % (_esc(k), _esc(v)))
        from core import voice_store
        tts_all_cfg = cfg.get("TTS") or {}
        raw_eng = str(rs.get("tts_engine") or "config")
        tts_mod_for = {"moss": "MossNanoTTS", "edge": "EdgeTTS",
                       "kokoro": "KokoroLocalTTS"}
        if raw_eng in tts_mod_for and tts_mod_for[raw_eng] in tts_all_cfg:
            eng = raw_eng
        else:
            eng = "edge" if tts_name == "EdgeTTS" else (
                "kokoro" if tts_name == "KokoroLocalTTS" else "moss")
        cur_voice = str(rs.get("tts_moss_voice") or tts_node.get("voice") or "Yuewen")
        cur_clone = str(rs.get("tts_moss_clone") or "")
        edge_voice = str(((cfg.get("TTS") or {}).get("EdgeTTS") or {})
                         .get("voice") or "")
        builtins = list(getattr(rs, "MOSS_TTS_VOICES", []) or [])
        clones = voice_store.load()
        try:
            cur_sid = rs.get_int("tts_kokoro_sid")
        except Exception:
            cur_sid = tts_node.get("sid", 0)

        def eng_choice(val, label, sub):
            return ("<label class='choice'><input type='radio' name='ttsEngine' "
                    "value='%s'%s><span class='choice-main'>%s</span>"
                    "<span class='muted'>%s</span></label>"
                    % (val, " checked" if eng == val else "",
                       _esc(label), _esc(sub)))
        engines_ui = [
            eng_choice("moss", "MossNanoTTS", "本地 · 音色库内置 + 克隆"),
            eng_choice("edge", "EdgeTTS", "云端音色"),
        ]
        if "KokoroLocalTTS" in tts_all_cfg:
            engines_ui.append(eng_choice("kokoro", "KokoroLocalTTS", "本地 Kokoro"))
        engine_ui = "".join(engines_ui)

        moss_rows = []
        for v in builtins:
            checked = (not cur_clone) and str(v) == cur_voice
            moss_rows.append(
                "<div class='voice-item'><label class='voice-pick'>"
                "<input type='radio' name='ttsPick' value='b:%s'%s>"
                "<span>%s</span></label><span class='voice-actions'>"
                "<button type='button' class='btn ghost mini icon' "
                "data-tts-preview='1' data-tts-engine='moss' data-tts-voice='%s' "
                "title='试听' aria-label='试听'>%s</button></span></div>"
                % (_esc(v), " checked" if checked else "", _esc(v), _esc(v),
                   _PREVIEW_ICON))
        for c in clones:
            cid = str(c.get("id"))
            checked = cid == cur_clone
            moss_rows.append(
                "<div class='voice-item'><label class='voice-pick'>"
                "<input type='radio' name='ttsPick' value='c:%s'%s>"
                "<span>%s</span></label><span class='voice-meta'>%ss</span>"
                "<span class='voice-actions'>"
                "<button type='button' class='btn ghost mini icon' "
                "data-tts-preview='1' data-tts-engine='moss' data-tts-clone='%s' "
                "title='试听' aria-label='试听'>%s</button></span></div>"
                % (_esc(cid), " checked" if checked else "", _esc(c.get("name")),
                   _esc(c.get("duration") or "?"), _esc(cid), _PREVIEW_ICON))

        edge_list = list(_EDGE_VOICES)
        if edge_voice and edge_voice not in [v for v, _ in edge_list]:
            edge_list.insert(0, (edge_voice, edge_voice + "（当前配置）"))
        edge_rows = "".join(
            "<div class='voice-item'><label class='voice-pick'>"
            "<input type='radio' name='edgeVoice' value='%s'%s>"
            "<span>%s</span></label><span class='voice-actions'>"
            "<button type='button' class='btn ghost mini icon' "
            "data-tts-preview='1' data-tts-engine='edge' data-tts-voice='%s' "
            "title='试听' aria-label='试听'>%s</button></span></div>"
            % (_esc(v), " checked" if v == edge_voice else "", _esc(lbl),
               _esc(v), _PREVIEW_ICON)
            for v, lbl in edge_list)

        panels = (
            "<div id='ttsPanelMoss' class='tts-panel'>"
            "<div class='voice-grid'>%s</div></div>"
            "<div id='ttsPanelEdge' class='tts-panel'>"
            "<div class='voice-grid dense'>%s</div></div>"
        ) % ("".join(moss_rows) or "<span class='muted'>（无）</span>",
             edge_rows or "<span class='muted'>（无）</span>")
        if tts_name == "KokoroLocalTTS":
            panels += (
                "<div id='ttsPanelKokoro' class='tts-panel'><table><tr>"
                "<td class='k'>sid（音色编号）</td><td>"
                "<input type='number' id='ttsSid' value='%s' data-orig='%s' "
                "min='0' max='102' min='0' aria-label='Kokoro 音色编号' "
                "style='width:120px'> "
                "<button type='button' class='btn ghost mini icon' "
                "data-tts-preview='1' data-tts-engine='kokoro' "
                "title='试听' aria-label='试听'>%s</button> "
                "<span class='muted'>0~102（3/47 女声，58/91 男声）</span>"
                "</td></tr></table></div>" % (cur_sid, cur_sid, _PREVIEW_ICON))
        pick_orig = ("c:" + cur_clone) if cur_clone else ("b:" + cur_voice)

        tts_html = (
            "<div class='section-head'><h2>语音合成（TTS）</h2>"
            "<span class='muted'>selected_module.TTS = <code>%s</code></span></div>"
            "<div class='choice-grid'>%s</div>%s"
            "<p class='muted'>音色存在 <code>data/meeting_runtime.json</code>"
            "（tts_engine / tts_moss_voice / tts_moss_clone / tts_kokoro_sid）和 "
            "<code>data/.config.yaml</code>（EdgeTTS.voice）；设备下次连接生效；"
            "改完点页面底部「保存模型配置」。</p>"
            "<input type='hidden' id='ttsEngineOrig' value='%s'>"
            "<input type='hidden' id='ttsPickOrig' value='%s'>"
            "<input type='hidden' id='edgeVoiceOrig' value='%s'>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var PREVIEW_TEXT='你好，我是小智，非常乐意为您效劳！';"
            "function toggleTtsPanels(){"
            "var en=document.querySelector('input[name=ttsEngine]:checked');"
            "var show=en?en.value:'moss';"
            "var panels=document.querySelectorAll('.tts-panel');"
            "for(var i=0;i<panels.length;i++)panels[i].style.display='none';"
            "var el=document.getElementById('ttsPanel'+show.charAt(0).toUpperCase()+show.slice(1));"
            "if(el)el.style.display='block';}"
            "var ers=document.querySelectorAll('input[name=ttsEngine]');"
            "for(var i=0;i<ers.length;i++)ers[i].onchange=toggleTtsPanels;"
            "toggleTtsPanels();"
            "document.addEventListener('click',function(e){"
            "var b=e.target.closest('[data-tts-preview]');if(!b)return;"
            "var body={text:PREVIEW_TEXT};"
            "var e2=b.getAttribute('data-tts-engine');if(e2)body.engine=e2;"
            "var cl=b.getAttribute('data-tts-clone');if(cl)body.clone=cl;"
            "var vc=b.getAttribute('data-tts-voice');if(vc)body.voice=vc;"
            "if(e2==='kokoro'){var se=document.getElementById('ttsSid');if(se)body.sid=se.value;}"
            "say('正在合成试听…',true);"
            "fetch('/api/tts/preview',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify(body)}).then(function(r){"
            "if(!r.ok)return r.text().then(function(x){throw new Error(x);});"
            "return r.blob();}).then(function(b2){"
            "var a=new Audio(URL.createObjectURL(b2));a.play();})"
            ".catch(function(err){say('试听失败：'+err.message,false);});});"
            "});</script>"
        ) % (_esc(tts_name), engine_ui, panels, _esc(eng), _esc(pick_orig),
             _esc(edge_voice))


        body = (
            "<p class='muted'>模型链路在 <code>%s</code> 里定义。"
            "下面可以直接改 <b>model_name / base_url / api_key / "
            "temperature / max_tokens / top_p</b>：保存时只改那几行（注释不动）、"
            "写前备份，并同步到进程内配置，<b>新连接立即生效</b>；"
            "改 <code>type</code> 或增删模型仍需手工改文件并重启。</p>"
            "<h2>LLM 链路</h2>"
            "<p class='muted'>selected_module.LLM = <code>%s</code>　·　"
            "故障转移顺序：%s</p>"
            "%s"
            "%s"
            "%s"
            "%s"
            "<p style='margin-top:18px'>"
            "<button class='btn' id='btnSaveLlm'>保存模型配置</button></p>"
            "<h2>其它模块</h2><table><tr><th>模块</th><th>当前</th></tr>%s</table>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var btn=document.getElementById('btnSaveLlm');"
            "if(!btn)return;"
            "btn.onclick=function(){"
            "var edits=[];"
            "document.querySelectorAll('input[data-sec]').forEach(function(el){"
            "var v=el.value;"
            "if(el.type==='password'&&!v.trim()){return;}"
            "if(el.type!=='password'&&v===el.getAttribute('data-orig')){return;}"
            "edits.push({section:el.getAttribute('data-sec'),"
            "name:el.getAttribute('data-name'),"
            "field:el.getAttribute('data-field'),value:v.trim()});"
            "});"
            "var enR=document.querySelector('input[name=ttsEngine]:checked');"
            "var pkR=document.querySelector('input[name=ttsPick]:checked');"
            "var eeR=document.querySelector('input[name=edgeVoice]:checked');"
            "var enV=enR?enR.value:'config';"
            "var pkV=pkR?pkR.value:'';"
            "var eeV=eeR?eeR.value:'';"
            "var enO=document.getElementById('ttsEngineOrig');"
            "var pkO=document.getElementById('ttsPickOrig');"
            "var eeO=document.getElementById('edgeVoiceOrig');"
            "var sidEl=document.getElementById('ttsSid');"
            "var voiceChanged=(enO&&enV!==enO.value)||(pkO&&pkV!==pkO.value)"
            "||(eeO&&eeV!==eeO.value)"
            "||(sidEl&&sidEl.getAttribute('data-orig')!==null"
            "&&sidEl.value!==sidEl.getAttribute('data-orig'));"
            "if(!edits.length&&!voiceChanged){say('没有改动',false);return;}"
            "var p=Promise.resolve();"
            "if(edits.length)p=postJSON('/api/llm',{edits:edits});"
            "if(voiceChanged)p=p.then(function(){return postJSON('/api/voices',"
            "{action:'save',engine:enV,pick:pkV,edge_voice:eeV,"
            "sid:sidEl?sidEl.value:''});});"
            "p.then(function(){"
            "say('已保存（写前已备份，新连接立即生效）',true);"
            "setTimeout(function(){location.reload();},700);"
            "}).catch(function(e){say('失败：'+e.message,false);});"
            "};"
            "});</script>"
        ) % (
            _esc(CONFIG_YAML), _esc(lname), _esc(order_txt), chain_html,
            vllm_html, asr_html, tts_html,
            "".join("<tr><td class='k'>%s</td><td><code>%s</code></td></tr>"
                    % (_esc(k), _esc(sel.get(k))) for k in
                    ("VAD", "ASR", "LLM", "VLLM", "TTS", "Memory", "Intent")),
        )
        return page("模型", "llm", body)

    # ---------------- 音色管理（TTS 引擎 / 音色 / 克隆） ----------------

    def _voice_page(self) -> str:
        from core import voice_store
        cfg = self.config or {}
        tts_all = cfg.get("TTS") or {}
        eng = str(rs.get("tts_engine") or "config")
        sel_type = (cfg.get("selected_module") or {}).get("TTS", "-")
        cur_voice = str(rs.get("tts_moss_voice") or "Yuewen")
        cur_clone = str(rs.get("tts_moss_clone") or "")
        edge_voice = str((tts_all.get("EdgeTTS") or {}).get("voice") or "")
        clones = voice_store.load()
        builtins = list(getattr(rs, "MOSS_TTS_VOICES", []) or [])

        edge_active = (eng == "edge") or (eng == "config" and sel_type == "EdgeTTS")
        kokoro_active = (eng == "config" and sel_type == "KokoroLocalTTS")
        moss_active = (not edge_active) and (not kokoro_active)
        if edge_active:
            cur_desc = "Edge · " + (edge_voice or "（未配置）")
        elif kokoro_active:
            cur_desc = "Kokoro · sid %s" % rs.get_int("tts_kokoro_sid")
        elif cur_clone:
            c = voice_store.get(cur_clone) or {}
            cur_desc = "MOSS · %s（克隆）" % (c.get("name") or cur_clone)
        else:
            cur_desc = "MOSS · " + cur_voice

        def vitem(name, active, preview_attrs, meta="", del_id=""):
            h = ("<div class='voice-item%s'><span class='voice-name'>"
                 "<span>%s</span></span>" % (
                     " cur" if active else "", _esc(name)))
            if meta:
                h += "<span class='voice-meta'>%s</span>" % _esc(meta)
            h += ("<span class='voice-actions'>"
                  "<button type='button' class='btn ghost mini icon' data-vp='%s' "
                  "data-eng='%s' %s title='试听' aria-label='试听'>%s</button>"
                  % (preview_attrs[0], preview_attrs[1], preview_attrs[2],
                     _PREVIEW_ICON))
            if del_id:
                h += ("<button type='button' class='btn ghost mini' data-del-clone='%s' "
                      "title='删除' aria-label='删除音色'>删</button>" % _esc(del_id))
            h += "</span></div>"
            return h

        moss_rows = []
        for v in builtins:
            active = moss_active and (not cur_clone) and v == cur_voice
            moss_rows.append(vitem(v, active, ("b:" + str(v), "moss", "")))
        for c in clones:
            cid = str(c.get("id"))
            active = moss_active and cid == cur_clone
            moss_rows.append(vitem(
                str(c.get("name") or cid), active,
                ("c:" + cid, "moss", ""),
                meta="%ss" % (c.get("duration") or "?"), del_id=cid))
        moss_html = "".join(moss_rows) or "<span class='muted'>（无）</span>"

        edge_list = list(_EDGE_VOICES)
        if edge_voice and edge_voice not in [v for v, _ in edge_list]:
            edge_list.insert(0, (edge_voice, edge_voice + "（当前配置）"))
        edge_rows = "".join(
            vitem(lbl, edge_active and v == edge_voice,
                  ("edge", "edge", "data-edge-voice='%s'" % _esc(v)))
            for v, lbl in edge_list) or "<span class='muted'>（无）</span>"

        body = (
            "<p class='muted'>当前使用：<b>%s</b>　·　"
            "<a href='/llm'>去模型页切换引擎 / 音色 →</a></p>"
            "<div class='section-head'><h2>MOSS 音色</h2>"
            "<span class='muted'>内置 %d 个 · 克隆 %d 个 · 点小喇叭试听</span></div>"
            "<div class='voice-grid'>%s</div>"
            "<div class='section-head'><h2>Edge 音色</h2>"
            "<span class='muted'>云端口音色，只读；需要切换请去模型页</span></div>"
            "<div class='voice-grid dense'>%s</div>"
            "<div class='section-head'><h2>音色克隆（MOSS）</h2>"
            "<span class='muted'>参考音 5~20 秒、单人、清晰、无背景音乐</span></div>"
            "<div class='card' style='display:block'>"
            "<div class='form-grid'>"
            "<div class='field'><label for='cloneName'>音色名</label>"
            "<input type='text' id='cloneName' placeholder='如 老李' aria-label='音色名'></div>"
            "<div class='field'><label for='cloneFile'>参考音频（wav / mp3 / m4a）</label>"
            "<input type='file' id='cloneFile' accept='audio/*' "
            "aria-label='选择参考音频文件'></div>"
            "</div>"
            "<div class='form-actions'><button class='btn' id='btnCloneUpload'>上传并克隆</button>"
            "<button class='btn ghost' id='btnRecord'>开始录音</button>"
            "<span id='recStatus' class='muted'></span></div>"
            "<p class='muted' style='margin:4px 0 0'>也可在本机（127.0.0.1 / https）用浏览器录音。</p>"
            "</div>"
            "<script>window.addEventListener('DOMContentLoaded',function(){"
            "var PT='你好，我是小智，非常乐意为您效劳！';"
            "function postFD(fd){return fetch('/api/voices/clone',{method:'POST',"
            "body:fd}).then(function(r){return r.json();}).then(function(j){"
            "if(!j.ok)throw new Error((j.errors||[]).join('；')||'失败');"
            "say('已添加音色',true);setTimeout(function(){location.reload();},600);"
            "}).catch(function(e){say('失败：'+e.message,false);});}"
            "document.addEventListener('click',function(e){"
            "var pb=e.target.closest('[data-vp]');"
            "if(pb){var v=pb.getAttribute('data-vp');var eng=pb.getAttribute('data-eng');"
            "var body={text:PT,engine:eng};"
            "if(v==='edge'){body.voice=pb.getAttribute('data-edge-voice')||'';}"
            "else if(v.indexOf('c:')===0){body.clone=v.slice(2);}"
            "else if(v.indexOf('b:')===0){body.voice=v.slice(2);}"
            "say('正在合成试听…',true);"
            "fetch('/api/tts/preview',{method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify(body)}).then(function(r){"
            "if(!r.ok)return r.text().then(function(x){throw new Error(x);});"
            "return r.blob();}).then(function(b){"
            "var a=new Audio(URL.createObjectURL(b));a.play();})"
            ".catch(function(err){say('试听失败：'+err.message,false);});return;}"
            "var db=e.target.closest('[data-del-clone]');if(db){"
            "if(!confirm('删除这个克隆音色？'))return;"
            "postJSON('/api/voices',{action:'delete_clone',"
            "id:db.getAttribute('data-del-clone')}).then(function(){"
            "say('已删除',true);setTimeout(function(){location.reload();},500);})"
            ".catch(function(err){say('失败：'+err.message,false);});}"
            "});"
            "document.getElementById('btnCloneUpload').onclick=function(){"
            "var f=document.getElementById('cloneFile').files[0];"
            "var n=(document.getElementById('cloneName').value||'').trim();"
            "if(!f){say('先选一个音频文件',false);return;}"
            "if(!n){say('给音色起个名字',false);return;}"
            "var fd=new FormData();fd.append('name',n);fd.append('file',f);"
            "say('正在上传并克隆…',true);postFD(fd);};"
            "var rec=null,chunks=[];"
            "document.getElementById('btnRecord').onclick=function(){"
            "var btn=this;"
            "if(rec&&rec.state==='recording'){rec.stop();return;}"
            "var n=(document.getElementById('cloneName').value||'').trim();"
            "if(!n){say('先填音色名再录音',false);return;}"
            "if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){"
            "say('当前页面不能用麦克风（需 127.0.0.1 或 https）',false);return;}"
            "navigator.mediaDevices.getUserMedia({audio:true}).then(function(st){"
            "chunks=[];rec=new MediaRecorder(st);"
            "rec.ondataavailable=function(ev){"
            "if(ev.data&&ev.data.size)chunks.push(ev.data);};"
            "rec.onstop=function(){st.getTracks().forEach(function(t){t.stop();});"
            "btn.textContent='开始录音';"
            "var blob=new Blob(chunks,{type:rec.mimeType||'audio/webm'});"
            "var fd=new FormData();fd.append('name',n);"
            "fd.append('file',blob,'record.webm');"
            "document.getElementById('recStatus').textContent='上传中…';"
            "postFD(fd);};"
            "rec.start();btn.textContent='停止录音';"
            "document.getElementById('recStatus').textContent='录音中…';"
            "}).catch(function(e){say('麦克风不可用：'+e.message,false);});};"
            "});</script>"
        ) % (_esc(cur_desc), len(builtins), len(clones), moss_html, edge_rows)
        return page("音色库", "voice", body)


    async def handle_voice(self, request):
        return await self._serve(request, "voice", self._voice_page)

    async def handle_voices_api(self, request):
        from core import voice_store
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({
                "ok": True,
                "engine": str(rs.get("tts_engine") or "config"),
                "voice": str(rs.get("tts_moss_voice") or "Yuewen"),
                "clone": str(rs.get("tts_moss_clone") or ""),
                "sid": rs.get_int("tts_kokoro_sid"),
                "builtin": list(rs.MOSS_TTS_VOICES),
                "clones": voice_store.load(),
            })
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        action = str(payload.get("action") or "")
        if action == "save":
            engine = str(payload.get("engine") or "config")
            if engine not in ("config", "moss", "kokoro", "edge"):
                return web.json_response(
                    {"ok": False, "errors": ["未知引擎：%s" % engine]}, status=400)
            pick = str(payload.get("pick") or "")
            changes = {"tts_engine": engine}
            if pick.startswith("b:"):
                changes["tts_moss_voice"] = pick[2:]
                changes["tts_moss_clone"] = ""
            elif pick.startswith("c:"):
                cid = pick[2:]
                if not voice_store.get(cid):
                    return web.json_response(
                        {"ok": False, "errors": ["克隆音色不存在：%s" % cid]}, status=404)
                changes["tts_moss_clone"] = cid
            sid = payload.get("sid")
            if sid not in (None, ""):
                changes["tts_kokoro_sid"] = sid
            res = rs.save(changes)
            if not res.get("ok"):
                return web.json_response(
                    {"ok": False, "errors": res.get("errors")}, status=400)
            # Edge 的 voice 写在 data/.config.yaml 的 TTS.EdgeTTS.voice
            edge_voice = str(payload.get("edge_voice") or "").strip()
            if edge_voice:
                try:
                    import yaml
                    with open(CONFIG_YAML, encoding="utf-8") as f:
                        _cfg_text = f.read()
                    _cfg_obj = yaml.safe_load(_cfg_text) or {}
                    cur_ev = str((((_cfg_obj.get("TTS") or {})
                                   .get("EdgeTTS") or {}).get("voice")) or "")
                    if cur_ev and cur_ev != edge_voice:
                        _lines = _cfg_text.split("\n")
                        if _yaml_apply_edit(_lines, "TTS", "EdgeTTS", "voice",
                                            edge_voice):
                            _new = "\n".join(_lines)
                            if yaml.safe_load(_new):
                                with open(CONFIG_YAML + ".bak." + time.strftime(
                                        "%Y%m%d%H%M%S"), "wb") as _b:
                                    _b.write(_cfg_text.encode("utf-8"))
                                with open(CONFIG_YAML, "w", encoding="utf-8") as f:
                                    f.write(_new)
                except Exception:
                    pass
            rs.audit("voices", "保存音色设置 %s" % engine)
            return web.json_response({"ok": True, "message": "已保存"})
        if action == "delete_clone":
            vid = str(payload.get("id") or "").strip()
            if not voice_store.delete(vid):
                return web.json_response(
                    {"ok": False, "errors": ["没有这个克隆音色"]}, status=404)
            try:
                if str(rs.get("tts_moss_clone") or "") == vid:
                    rs.save({"tts_moss_clone": ""})
            except Exception:
                pass
            rs.audit("voices", "删除克隆音色 %s" % vid)
            return web.json_response({"ok": True, "message": "已删除"})
        return web.json_response(
            {"ok": False, "errors": ["未知 action: %r" % action]}, status=400)

    async def handle_voice_clone(self, request):
        """上传/录音的参考音 → 规整成 wav 登记成克隆音色（multipart: name + file）。"""
        from core import voice_store
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        name = ""
        data = None
        ext = ".wav"
        ct = (request.content_type or "").lower()
        try:
            if "multipart" in ct:
                post = await request.post()
                name = str(post.get("name") or "").strip()
                f = post.get("file")
                if f is not None and hasattr(f, "file"):
                    data = f.file.read()
                    fn = str(getattr(f, "filename", "") or "")
                    ext = os.path.splitext(fn)[1].lower() or ".wav"
            else:
                payload = await request.json()
                name = str((payload or {}).get("name") or "").strip()
                import base64
                b64 = str((payload or {}).get("data") or "")
                if b64:
                    data = base64.b64decode(b64)
                    ext = os.path.splitext(
                        str((payload or {}).get("filename") or ""))[1].lower() or ".wav"
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": ["读取上传失败：%s" % str(e)[:160]]}, status=400)
        if not data:
            return web.json_response(
                {"ok": False, "errors": ["没有音频文件"]}, status=400)
        if len(data) > 20 * 1024 * 1024:
            return web.json_response(
                {"ok": False, "errors": ["音频超过 20MB"]}, status=413)
        if not name:
            return web.json_response(
                {"ok": False, "errors": ["缺少音色名"]}, status=400)
        if ext not in (".wav", ".mp3", ".m4a", ".webm", ".ogg", ".opus", ".aac", ".flac"):
            ext = ".wav"
        tmp = os.path.join(REPO_ROOT, "tmp", "clone_in_%d%s" % (time.time_ns(), ext))
        try:
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            rec = await asyncio.to_thread(voice_store.add, name, tmp)
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": ["处理失败：%s" % str(e)[:200]]}, status=500)
        finally:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:
                pass
        rs.audit("voices", "新增克隆音色 %s (%s)" % (name, rec.get("id")))
        return web.json_response({"ok": True, "message": "已添加", "voice": rec})

    def _tts_selected_name(self):
        cfg = self.config or {}
        tts_all = cfg.get("TTS") or {}
        sel = (cfg.get("selected_module") or {}).get("TTS") or "MossNanoTTS"
        try:
            eng = str(rs.get("tts_engine") or "config")
            for eng_name, mod in (("moss", "MossNanoTTS"),
                                  ("kokoro", "KokoroLocalTTS"),
                                  ("edge", "EdgeTTS")):
                if eng == eng_name and mod in tts_all:
                    return mod
        except Exception:
            pass
        return sel

    async def handle_tts_voice_api(self, request):
        """POST {voice?, sid?}：保存 TTS 音色到 data/meeting_runtime.json。"""
        if not self._authorized(request, read=False):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        voice = str(payload.get("voice") or "").strip()
        sid = payload.get("sid")
        changes = {}
        if voice:
            changes["tts_moss_voice"] = voice
        if sid not in (None, ""):
            changes["tts_kokoro_sid"] = sid
        if not changes:
            return web.json_response(
                {"ok": False, "errors": ["没有要保存的音色"]}, status=400)
        res = rs.save(changes)
        if not res.get("ok"):
            return web.json_response({"ok": False, "errors": res.get("errors")},
                                     status=400)
        # 2026-12-21: 立即更新在线连接的 TTS 实例，不用等设备重连。
        applied = 0
        try:
            from core.notify.registry import registry
            for conn in registry.list().values():
                tts = getattr(conn, "tts", None)
                if tts is None:
                    continue
                if (voice and hasattr(tts, "voice") and hasattr(tts, "voices")
                        and voice in tts.voices):
                    tts.voice = voice
                    if hasattr(tts, "prompt_audio_path"):
                        tts.prompt_audio_path = None
                    applied += 1
                if sid not in (None, ""):
                    try:
                        if hasattr(tts, "sid"):
                            tts.sid = int(sid)
                            applied += 1
                    except Exception:
                        pass
        except Exception:
            pass
        msg = ("已保存，在线设备即时生效" if applied
               else "已保存，设备下次连接生效")
        return web.json_response({"ok": True, "message": msg,
                                  "applied": applied})

    async def handle_tts_preview(self, request):
        """POST {text, voice?, sid?}：用当前 TTS 合成一段试听音频（wav）返回。"""
        if not self._authorized(request, read=False):
            return web.Response(status=403, text="无权限：写操作需要 token")
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        text = str((payload or {}).get("text") or "").strip()[:80] or "你好，我是小智。"
        voice = str((payload or {}).get("voice") or "").strip()
        sid = (payload or {}).get("sid")
        engine = str((payload or {}).get("engine") or "").strip()
        clone = str((payload or {}).get("clone") or "").strip()
        cfg = self.config or {}
        tts_all = cfg.get("TTS") or {}
        sel = self._tts_selected_name()
        if engine in ("moss", "kokoro", "edge"):
            cand = {"moss": "MossNanoTTS", "kokoro": "KokoroLocalTTS",
                    "edge": "EdgeTTS"}.get(engine)
            if cand in tts_all:
                sel = cand
        node = dict(tts_all.get(sel) or {})
        if not node:
            return web.Response(status=400, text="TTS 未配置")
        if clone:
            from core import voice_store
            cp = voice_store.path_of(clone)
            if not cp:
                return web.Response(status=400, text="找不到这个克隆音色")
            node["prompt_audio_path"] = cp
        if voice:
            node["voice"] = voice
        if sid not in (None, ""):
            try:
                node["sid"] = int(sid)
            except Exception:
                pass
        node.setdefault("tts_timeout", cfg.get("tts_timeout", 15))
        out = os.path.join(REPO_ROOT, "tmp",
                           "tts_preview_%d.wav" % time.time_ns())
        try:
            from core.utils import tts as tts_utils
            tts_type = node.get("type") or sel
            provider = tts_utils.create_instance(tts_type, node, True)
            await provider.text_to_speak(text, out)
        except Exception as e:
            return web.Response(status=500,
                                text="TTS 合成失败：%s" % str(e)[:200])
        if not os.path.isfile(out):
            return web.Response(status=500, text="TTS 没有产生音频")
        try:
            with open(out, "rb") as f:
                data = f.read()
        finally:
            try:
                os.remove(out)
            except Exception:
                pass
        ct = "audio/wav"
        if data[:4] != b"RIFF":
            if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF
                                      and (data[1] & 0xE0) == 0xE0):
                ct = "audio/mpeg"
            elif data[:4] == b"OggS":
                ct = "audio/ogg"
        return web.Response(body=data, content_type=ct,
                            headers={"Cache-Control": "no-store"})

    async def handle_llm(self, request):
        return await self._serve(request, "llm", self._llm_page)

    async def handle_llm_api(self, request):
        """GET 拿路径；POST 改 LLM / VLLM 节点的标量值（只改那一行，注释保留）。"""
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response({"ok": True, "path": CONFIG_YAML})
        try:
            import yaml
        except Exception as e:
            return web.json_response({"ok": False, "errors": [str(e)]}, status=500)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        edits = payload.get("edits") if isinstance(payload, dict) else None
        if not isinstance(edits, list) or not edits:
            return web.json_response(
                {"ok": False, "errors": ["没有要保存的内容"]}, status=400)
        try:
            with open(CONFIG_YAML, encoding="utf-8") as f:
                text = f.read()
            before = yaml.safe_load(text) or {}
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": ["读取配置失败: %s" % e]}, status=500)

        errors = []
        clean = []
        for e in edits:
            if not isinstance(e, dict):
                errors.append("edits 的每一元素必须是对象")
                continue
            sec = str(e.get("section") or "")
            nm = str(e.get("name") or "")
            fd = str(e.get("field") or "")
            val = e.get("value")
            if sec not in ("LLM", "VLLM"):
                errors.append("不支持改 %s 段" % sec)
                continue
            if not nm or not fd:
                errors.append("缺少 name/field")
                continue
            if fd not in ("model_name", "base_url", "api_key",
                          "temperature", "max_tokens", "top_p"):
                errors.append("不支持改字段 %s" % fd)
                continue
            if val is None or str(val).strip() == "":
                errors.append("%s.%s 不能为空" % (nm, fd))
                continue
            if not isinstance((before.get(sec) or {}).get(nm), dict):
                errors.append("配置里没有 %s.%s" % (sec, nm))
                continue
            clean.append({"section": sec, "name": nm, "field": fd,
                          "value": str(val).strip()})
        if errors:
            return web.json_response({"ok": False, "errors": errors}, status=400)

        lines = text.split("\n")
        for e in clean:
            if not _yaml_apply_edit(lines, e["section"], e["name"],
                                    e["field"], e["value"]):
                return web.json_response(
                    {"ok": False, "errors": ["找不到 %s.%s.%s 的位置" % (
                        e["section"], e["name"], e["field"])]}, status=400)
        new_text = "\n".join(lines)
        try:
            after = yaml.safe_load(new_text) or {}
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": ["改完 YAML 不合法: %s" % e]}, status=500)
        bad = []
        for e in clean:
            got = (((after.get(e["section"]) or {}).get(e["name"]) or {})
                   .get(e["field"]))
            if str(got) == e["value"]:
                continue
            try:
                if float(got) == float(e["value"]):
                    continue
            except Exception:
                pass
            bad.append("%s.%s.%s" % (e["section"], e["name"], e["field"]))
        if bad:
            return web.json_response(
                {"ok": False, "errors": ["回读校验失败：%s" % "、".join(bad)]},
                status=500)

        try:
            bak = CONFIG_YAML + ".bak." + time.strftime("%Y%m%d%H%M%S")
            with open(CONFIG_YAML, "rb") as src, open(bak, "wb") as dst:
                dst.write(src.read())
            tmp = CONFIG_YAML + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(new_text)
            os.replace(tmp, CONFIG_YAML)
        except Exception as e:
            return web.json_response(
                {"ok": False, "errors": ["写盘失败: %s" % e]}, status=500)

        # 同步到进程内的 config 字典：LLM 是每条新连接初始化时读的
        for e in clean:
            try:
                node = (self.config.setdefault(e["section"], {})
                        .setdefault(e["name"], {}))
                v = e["value"]
                if e["field"] in ("temperature", "top_p"):
                    v = float(v)
                elif e["field"] == "max_tokens":
                    v = int(float(v))
                node[e["field"]] = v
            except Exception:
                pass
        rs.audit("llm", "改模型配置：" + "、".join(
            "%s.%s.%s" % (e["section"], e["name"], e["field"]) for e in clean))
        return web.json_response({"ok": True, "message": "已保存"})


# ---------------- YAML 就地改值（保留注释） ----------------

LLM_EDIT_FIELDS = (
    ("model_name", "模型名", "text"),
    ("base_url", "Base URL", "text"),
    ("api_key", "API Key", "password"),
    ("temperature", "temperature", "text"),
    ("max_tokens", "max_tokens", "text"),
    ("top_p", "top_p", "text"),
)


def _yaml_scalar(field: str, value: str) -> str:
    if field in ("temperature", "top_p", "max_tokens"):
        try:
            float(value)
            return value
        except ValueError:
            pass
    return json.dumps(str(value), ensure_ascii=False)


def _yaml_apply_edit(lines: list, section: str, name: str, field: str,
                     value: str) -> bool:
    """在 lines（list[str]）里就地改/插入一个标量。成功返回 True。"""
    sec_i = None
    for i, ln in enumerate(lines):
        if ln.startswith(section + ":"):
            sec_i = i
            break
    if sec_i is None:
        return False
    name_i = None
    child_indent = 0
    for i in range(sec_i + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if ln[0] not in (" ", "\t"):
            break
        m = re.match(r"^(\s+)" + re.escape(name) + r"\s*:", ln)
        if m:
            name_i = i
            child_indent = len(m.group(1))
            break
    if name_i is None:
        return False
    block_end = len(lines)
    for j in range(name_i + 1, len(lines)):
        ln = lines[j]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind <= child_indent:
            block_end = j
            break
    field_i = None
    field_indent = child_indent + 2
    for j in range(name_i + 1, block_end):
        ln = lines[j]
        m = re.match(r"^(\s+)" + re.escape(field) + r"\s*:", ln)
        if m:
            field_i = j
            field_indent = len(m.group(1))
            break
    val = _yaml_scalar(field, value)
    if field_i is not None:
        lines[field_i] = " " * field_indent + field + ": " + val
    else:
        ins = block_end
        while ins > name_i + 1 and not lines[ins - 1].strip():
            ins -= 1
        lines.insert(ins, " " * field_indent + field + ": " + val)
    return True


# ---------------- 微雪固件社区（hub.waveshare.net） ----------------

HUB_BASE = "https://hub.waveshare.net"

# 设备型号 key → 社区的产品 UUID（hub 的 /api/v1/projects/?device=<uuid>）
# 型号 key 是固件按 "型号_版本.bin" 命名时用的那个，也等于设备 OTA 上报的 board type。
HUB_PRODUCTS = {
    "esp32-s3-rlcd-4.2": {
        "uuid": "50851443-f959-4005-a601-54436d317424",
        "docs": "https://docs.waveshare.net/ESP32-S3-RLCD-4.2/",
    },
}

_hub_cache = {"data": {}}
_HUB_TTL = 600.0


def _hub_get_json(url: str, timeout: int = 8):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            enc = (r.headers.get("Content-Encoding") or "").lower()
            if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                import gzip
                raw = gzip.decompress(raw)
            return json.loads(raw.decode()), None
    except Exception as e:
        return None, str(e)[:200]


def _hub_projects(device_key: str) -> list:
    """微雪固件社区里该型号的项目（带固件名/大小），内存缓存 10 分钟。"""
    key = (device_key or "").strip().lower()
    info = HUB_PRODUCTS.get(key)
    if not info:
        return []
    now = time.time()
    cached = _hub_cache["data"].get(key)
    if cached is not None and now - cached["ts"] < _HUB_TTL:
        return cached["items"]

    raw = []
    url = "%s/api/v1/projects/?device=%s" % (HUB_BASE, info["uuid"])
    for _ in range(3):
        data, _err = _hub_get_json(url)
        if not data:
            break
        raw.extend(data.get("results") or [])
        nxt = data.get("next")
        if not nxt:
            break
        url = nxt

    out = []
    for p in raw:
        code = str(p.get("code") or "")
        detail, _ = _hub_get_json("%s/api/v1/projects/%s/" % (HUB_BASE, code))
        d = detail or p
        fws = []
        for f in (d.get("firmwares") or []):
            fws.append({
                "id": str(f.get("id") or ""),
                "file_name": str(f.get("file_name") or ""),
                "size": int(f.get("size") or 0),
                "updated": str(f.get("file_updated_at") or ""),
            })
        out.append({
            "code": code,
            "title": str(p.get("title") or ""),
            "summary": str(p.get("summary") or ""),
            "official": bool(p.get("is_official")),
            "author": str((p.get("author") or {}).get("name") or ""),
            "flashes": int(((p.get("stats") or {}).get("flashes") or 0)),
            "views": int(((p.get("stats") or {}).get("views") or 0)),
            "published_at": str(p.get("published_at") or ""),
            "firmwares": fws,
        })
    out.sort(key=lambda x: (x["official"], x["flashes"]), reverse=True)
    _hub_cache["data"][key] = {"ts": now, "items": out}
    return out


COMMUNITY_DIR = os.path.join(DATA_DIR, "community")


def _safe_name(name: str) -> str:
    base = os.path.basename(str(name or ""))
    for ch in ('/', '\\', '\x00'):
        base = base.replace(ch, '_')
    return base or "firmware.bin"


def _hub_download_firmware(device_key: str, project_code: str,
                           firmware_id: str) -> dict:
    """走微雪社区的 flash-session 流程拿固件文件，存到 data/community/<code>/。

    流程（跟浏览器烧录页一个路子）：
      1) GET  /api/v1/auth/session/                    拿 CSRF token + cookie
      2) POST /api/v1/flash-sessions/                  建会话 → token
      3) POST /api/v1/flash-sessions/{id}/file/        → 临时下载 url + sha256
      4) GET  url                                     下载
    回来后看第 32 字节（app_desc magic）判断是不是 app-only 镜像。
    """
    key = (device_key or "").strip().lower()
    info = HUB_PRODUCTS.get(key)
    if not info:
        return {"ok": False, "error": "未知型号 key：%s" % key}
    project_code = str(project_code or "").strip()
    firmware_id = str(firmware_id or "").strip()
    if not project_code or not firmware_id:
        return {"ok": False, "error": "缺少 project_code / firmware_id"}

    detail, _ = _hub_get_json("%s/api/v1/projects/%s/" % (HUB_BASE, project_code))
    fw = None
    for f in ((detail or {}).get("firmwares") or []):
        if str(f.get("id") or "") == firmware_id:
            fw = f
            break
    if fw is None:
        return {"ok": False, "error": "项目里没有这个固件"}
    fname = _safe_name(fw.get("file_name") or "firmware.bin")

    try:
        import http.cookiejar
        cj = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        with op.open(HUB_BASE + "/api/v1/auth/session/", timeout=15) as r:
            csrf = (json.loads(r.read().decode()) or {}).get("csrf_token") or ""
        if not csrf:
            return {"ok": False, "error": "拿不到 CSRF token"}

        def post_json(path, body):
            req = urllib.request.Request(
                HUB_BASE + path, data=json.dumps(body).encode(), method="POST",
                headers={"Content-Type": "application/json",
                         "X-CSRFToken": csrf,
                         "Referer": HUB_BASE + "/"})
            with op.open(req, timeout=20) as r2:
                return json.loads(r2.read().decode())

        sess = post_json("/api/v1/flash-sessions/", {
            "project_code": project_code,
            "product_id": info["uuid"],
            "firmware_id": firmware_id,
            "write_baud": 921600,
        })
        got = post_json(
            "/api/v1/flash-sessions/%s/file/" % sess.get("id"), {
                "token": sess.get("token"),
            })
        url = got.get("url") or ""
        want_sha = str(got.get("sha256") or "")
        if not url:
            return {"ok": False, "error": "社区没有返回下载地址"}
    except Exception as e:
        return {"ok": False, "error": "建会话失败：%s" % str(e)[:160]}

    dest_dir = os.path.join(COMMUNITY_DIR, project_code)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, fname)
    part = dest + ".part"
    try:
        h = hashlib.sha256()
        size = 0
        head = b""
        with urllib.request.urlopen(url, timeout=120) as rr, \
                open(part, "wb") as out:
            while True:
                chunk = rr.read(256 * 1024)
                if not chunk:
                    break
                if len(head) < 64:
                    head += chunk[:64 - len(head)]
                h.update(chunk)
                out.write(chunk)
                size += len(chunk)
        if want_sha and h.hexdigest() != want_sha:
            os.remove(part)
            return {"ok": False, "error": "sha256 校验失败"}
        os.replace(part, dest)
    except Exception as e:
        try:
            if os.path.exists(part):
                os.remove(part)
        except Exception:
            pass
        return {"ok": False, "error": "下载失败：%s" % str(e)[:160]}

    # app 镜像在 offset 32 有 esp_app_desc_t magic 0xABCD5432（小端 32 54 cd ab）
    ota_ok = len(head) >= 36 and head[32:36] == b"\x32\x54\xcd\xab"
    return {"ok": True, "path": dest, "file_name": fname, "size": size,
            "sha256": h.hexdigest(), "ota_ok": ota_ok}