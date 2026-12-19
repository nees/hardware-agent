# -*- coding: utf-8 -*-
"""会议设置页（/settings）。

为什么是这一页而不是全量配置后台
--------------------------------
只做两件真正影响会议效果的事：
  1. 看/改当前运行配置（partial 后端、能量分段参数、切句静音阈值）
  2. 看/改 X-ASR 热词表

其它配置（MQTT、模型地址、固件…）不在这里动 —— 那些改错了要重启，
放进来只会误触。

写操作是**真的写生产用的东西**
------------------------------
- 热词：直接写 models/x-asr-hotwords.txt（XAsrStreamer 下次建 recognizer
  时读的就是这个文件），写前校验 + 备份。热词**下次会议生效**（当前会议
  的 recognizer 已经加载好了）。
- 运行配置：写 data/meeting_runtime.json，session.py 每次用的时候读，
  不用重启服务。

权限
----
页面本身要防外网误触：绑定在局域网可达的 8003 端口上，所以写操作要带
token。token 存在 data/meeting_settings_token.txt（0600），第一次访问
页面时生成并打印到日志；没 token 的写请求一律 403。
"""
import html
import json
import os
import time

from aiohttp import web

from core.meeting import hotwords as hotwords_mod
from core.meeting import runtime_settings as rs

TOKEN_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "meeting_settings_token.txt")

# 允许的来源：只放行本机。其它来源要带 token。
LOCAL_IPS = ("127.0.0.1", "::1", "localhost")


def _gen_token():
    import secrets
    return secrets.token_urlsafe(24)


def _read_token():
    try:
        if os.path.isfile(TOKEN_PATH):
            with open(TOKEN_PATH, encoding="utf-8") as f:
                t = f.read().strip()
            if t:
                return t
    except Exception:
        pass
    t = _gen_token()
    try:
        os.makedirs(os.path.dirname(TOKEN_PATH), exist_ok=True)
        with open(TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(t)
        os.chmod(TOKEN_PATH, 0o600)
    except Exception:
        pass
    return t


def _local_addrs():
    """本机所有地址（127.0.0.1 + 本机网卡 IP）。

    浏览器从同一台机器上用 http://192.168.1.4:8003 打开时，对端地址是
    192.168.1.4 而不是 127.0.0.1 —— 之前会当“外机”要求 token，
    在页面上点写操作就 403。本机 IP 也算本机。
    """
    out = set(LOCAL_IPS)
    try:
        import socket
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None):
                out.add(str(info[4][0]))
        except Exception:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                out.add(s.getsockname()[0])
            finally:
                s.close()
        except Exception:
            pass
    except Exception:
        pass
    return out


def _is_local(request):
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if not peer:
        return False
    host = peer[0] if isinstance(peer, (tuple, list)) else str(peer)
    return host in LOCAL_IPS or host in _local_addrs()


class SettingsView:
    """GET  /settings      设置页
       GET  /settings/api  状态 JSON（只读）
       POST /settings/api  改配置 / 热词（要 token 或本机）
    """

    def __init__(self, config: dict = None):
        self.token = _read_token()
        # RLCD-SEC: 读接口（/settings、/settings/api）默认放行，免得本人在
        # 局域网里用浏览器打开就被拦；暴露到公网前把 server.require_token_read
        # 打开，读也必须带 token。
        server_cfg = (config or {}).get("server") or {}
        self.require_token_read = bool(server_cfg.get("require_token_read", False))

    # ---- 权限 ----
    def _authorized(self, request, read: bool = False):
        if _is_local(request):
            return True
        if read and not self.require_token_read:
            return True
        got = (request.query.get("token") or "").strip()
        if not got:
            got = (request.headers.get("X-Settings-Token") or "").strip()
        if not got:
            # 服务台登录后种的 HttpOnly cookie（core.web.admin 落的）
            got = (request.cookies.get("xz_admin") or "").strip()
        return bool(got) and got == self.token

    # ---- 状态 ----
    def _status(self):
        st = {
            "settings": rs.snapshot(),
            "hotwords": hotwords_mod.status(),
            "settings_path": rs.settings_path(),
            "audit": rs.read_audit(30),
            "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            import sherpa_onnx
            st["sherpa_version"] = sherpa_onnx.__version__
        except Exception:
            st["sherpa_version"] = None
        return st

    async def handle_api(self, request):
        if not self._authorized(request, read=(request.method == "GET")):
            return web.json_response(
                {"ok": False, "errors": ["无权限：需要 token"]}, status=403)
        if request.method == "GET":
            return web.json_response(self._status())
        if not self._authorized(request):
            return web.json_response(
                {"ok": False, "errors": ["无权限：写操作需要 token"]},
                status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "errors": ["请求体必须是 JSON 对象"]}, status=400)
        return web.json_response(self._apply(payload))

    def _apply(self, payload):
        action = payload.get("action")

        if action == "settings":
            changes = payload.get("changes") or {}
            reset = payload.get("reset") or []
            if not isinstance(changes, dict):
                return {"ok": False, "errors": ["changes 必须是对象"]}
            if not isinstance(reset, list):
                return {"ok": False, "errors": ["reset 必须是数组"]}
            r = rs.save(changes, reset)
            if r["ok"]:
                return {"ok": True, "result": r, "status": self._status()}
            return {"ok": False, "errors": r["errors"], "result": r}

        if action == "hotwords":
            words = payload.get("words")
            if isinstance(words, str):
                words = [w for w in words.splitlines()]
            if not isinstance(words, list):
                return {"ok": False, "errors": ["words 必须是数组"]}
            r = hotwords_mod.save(words)
            if r["ok"]:
                return {"ok": True, "result": r, "status": self._status()}
            return {"ok": False, "errors": r["errors"], "result": r}

        return {"ok": False, "errors": ["未知 action: %r" % action]}

    # ---- 页面 ----
    async def handle_index(self, request):
        token = (request.query.get("token") or "").strip()
        if not self._authorized(request, read=True):
            # 非本机且没带 token：只回提示，不泄露任何配置内容
            return web.Response(
                text=("<html><meta charset='utf-8'><body style='font-family:sans-serif'>"
                      "<h3>需要访问令牌</h3><p>从别的机器访问设置页要带 ?token=…"
                      "（令牌在服务器 data/meeting_settings_token.txt）。</p>"
                      "</body></html>"),
                content_type="text/html", status=403)
        st = self._status()
        return web.Response(text=self._page(st, token),
                            content_type="text/html")

    def _page(self, st, token):
        s = st["settings"]
        hw = st["hotwords"]

        def row(key, label, hint, kind="text", options=None):
            item = s.get(key, {})
            val = item.get("value")
            src = item.get("source", "default")
            src_txt = {"file": "配置文件", "env": "环境变量",
                       "default": "内置默认"}.get(src, src)
            if kind == "select":
                opts = ""
                for o, olabel in (options or (("fun", "fun"),
                                              ("sherpa", "sherpa"))):
                    sel = " selected" if str(val) == o else ""
                    opts += "<option value='%s'%s>%s</option>" % (
                        o, sel, olabel)
                ctrl = "<select data-key='%s'>%s</select>" % (key, opts)
            elif kind == "bool":
                opts = ""
                for o in ("off", "assist", "primary"):
                    sel = " selected" if str(val) == o else ""
                    label_o = {"off": "关闭", "assist": "辅助",
                               "primary": "主信号"}.get(o, o)
                    opts += "<option value='%s'%s>%s</option>" % (
                        o, sel, label_o)
                ctrl = "<select data-key='%s'>%s</select>" % (key, opts)
            elif kind == "number":
                ctrl = ("<input type='number' step='%s' data-key='%s' "
                        "value='%s'>" % (
                            "1" if key in ("silence_ms", "tts_kokoro_sid")
                            else "0.1",
                            key, html.escape(str(val))))
            else:
                ctrl = "<input type='text' data-key='%s' value='%s'>" % (
                    key, html.escape(str(val)))
            return (
                "<tr><td class='k'>%s<div class='hint'>%s</div></td>"
                "<td>%s</td>"
                "<td class='src' data-src='%s'>%s</td>"
                "<td><button class='btn ghost mini' data-reset='%s'>"
                "清回默认</button></td></tr>"
                % (html.escape(label), html.escape(hint), ctrl,
                   src, src_txt, key))

        rows = "".join([
            row("partial_asr", "partial 后端",
                "fun=老路径（累积重解，O(n²)）；sherpa=X-ASR 增量解码",
                "select"),
            row("energy_vad", "能量通道参与分段",
                "off=只用 silero（现状）；assist=离线长段用能量再切；"
                "fallback=实时：silero 切不出句子时能量接管；primary=纯能量",
                "select",
                options=(("off", "off 关闭"), ("assist", "assist 离线再切"),
                         ("fallback", "fallback 实时兜底"),
                         ("primary", "primary 纯能量"))),
            row("energy_factor", "能量噪声门限系数",
                "门限 = 噪声底 10 分位 × 系数。×4 实测最优；×2 召回不足，×6 误切飙升"),
            row("energy_silence_ms", "能量通道静音阈值(毫秒)",
                "连续静音多久算一句话说完（离线分段用）"),
            row("energy_split_max", "silero 长段再切阈值(秒)",
                "silero 段超过这么久就用能量边界再切"),
            row("energy_min_piece", "能量碎片并回阈值(秒)",
                "短于这个长度的碎片并进相邻段，避免出现乱码碎片"),
            row("energy_fallback_sec", "实时切句兜底(秒)",
                "energy_vad=fallback 时：silero 连续这么多秒没切点就让能量接管"),
            row("partial_interval", "partial 刷新间隔(秒)",
                "每多少秒推一次当前句到屏幕"),
            row("max_utt_stream", "流式单句最长(秒)",
                "兜底硬切上限，防止一直说话不出字"),
            row("silence_ms", "切句静音阈值(毫秒)",
                "连续静音多久算一句话说完"),
            row("tts_engine", "TTS 引擎",
                "config=跟随配置文件（当前 MossNanoTTS）；moss=本地 MOSS-TTS-Nano（0.1B ONNX）；"
                "kokoro=本地 Kokoro（sherpa-onnx）；edge=EdgeTTS（云端）。设备下次连接生效",
                "select",
                options=(("config", "config 跟随配置文件"),
                         ("moss", "moss 本地 MOSS-TTS-Nano"),
                         ("kokoro", "kokoro 本地 Kokoro"),
                         ("edge", "edge EdgeTTS 云端"))),
            row("tts_kokoro_sid", "Kokoro 音色编号(sid)",
                "0~102：3/47 女声，58/91 男声（覆盖配置文件里的 sid）。"
                "设备下次连接生效", "number"),
            row("tts_moss_voice", "MOSS 音色",
                "内置音色：Junhao / Zhiming / Weiguo / Xiaoyu / Yuewen / Lingyu。"
                "默认 Yuewen；覆盖配置文件里的 voice，设备下次连接生效",
                "select",
                options=tuple((v, v) for v in rs.MOSS_TTS_VOICES)),
        ])

        words = hw["hotwords"]["words"]
        chips = "".join(
            "<span class='chip'>%s<button data-del='%s'>&times;</button>"
            "</span>" % (html.escape(w), html.escape(w)) for w in words)
        if not chips:
            chips = "<span class='muted'>（空）</span>"

        errs = hw["hotwords"]["errors"] + hw["bpe_vocab"]["errors"]
        err_html = ""
        if errs:
            err_html = ("<div class='err'><b>校验未通过：</b><br>"
                        + "<br>".join(html.escape(e) for e in errs[:20])
                        + "</div>")

        audit_rows = "".join(
            "<tr><td>%s</td><td>%s</td><td class='%s'>%s</td>"
            "<td class='det'>%s</td></tr>" % (
                html.escape(str(a.get("ts", ""))),
                html.escape(str(a.get("action", ""))),
                "ok" if a.get("ok") else "bad",
                "成功" if a.get("ok") else "失败",
                html.escape(json.dumps(a.get("detail", {}),
                                       ensure_ascii=False)[:160]))
            for a in st["audit"][:20])

        token_hint = ""
        if token:
            token_hint = ("<p class='muted'>已带 token，"
                          "本页可直接保存。</p>")
        else:
            token_hint = ("<p class='muted'>从别的机器访问时需要 token："
                          "服务日志（~/Library/Logs/xiaozhi-server.log）里"
                          "有打印。</p>")

        return """<!DOCTYPE html><html><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>会议设置</title><style>
body{font-family:-apple-system,system-ui,sans-serif;max-width:760px;
margin:0 auto;padding:20px 16px;line-height:1.6;color:#222;background:#fff}
h1{font-size:22px;margin-bottom:4px}
h2{font-size:17px;margin-top:28px;border-left:4px solid #2f6feb;
padding-left:8px}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{border-bottom:1px solid #eee;padding:8px 6px;text-align:left;
vertical-align:top}
th{background:#f5f6f8;font-size:13px}
.k{font-weight:600;width:38%}
.hint{font-weight:400;font-size:12px;color:#888;margin-top:2px}
.src{font-size:12px;color:#666;width:16%}
input[type=text],input[type=number],select{border:1px solid #ddd;
border-radius:6px;padding:6px 8px;font-size:14px;width:150px;
background:#fff}
button.btn{display:inline-block;padding:9px 16px;border-radius:8px;
background:#2f6feb;color:#fff;border:0;cursor:pointer;font-size:14px}
button.btn.ghost{background:#eef2f7;color:#333}
button.btn.mini{padding:3px 8px;font-size:12px}
button.btn.danger{background:#d64545}
.chip{display:inline-block;background:#eef2f7;border-radius:14px;
padding:4px 6px 4px 12px;margin:4px;font-size:14px}
.chip button{border:0;background:transparent;cursor:pointer;
font-size:16px;color:#888;padding:0 4px}
.muted{color:#888;font-size:13px}
.err{background:#fff4f4;border:1px solid #f0c8c8;color:#a33;
padding:10px 12px;border-radius:8px;font-size:13px;margin:10px 0}
.msg{padding:10px 12px;border-radius:8px;margin:12px 0;font-size:14px;
display:none}
.msg.ok{background:#f0f8f0;border:1px solid #bfe0bf;color:#276}
.msg.bad{background:#fff4f4;border:1px solid #f0c8c8;color:#a33}
.det{font-size:11px;color:#888;max-width:260px;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}
tr td.ok{color:#276}tr td.bad{color:#a33}
.meta{font-size:12px;color:#888;margin-top:6px}
</style></head><body>
<h1>会议设置</h1>
<p class='muted'>小智会议记录设备 · X-ASR 实时字幕</p>

<div id='msg' class='msg'></div>

<h2>运行配置</h2>
<p class='muted'>改完<b>立即生效</b>，不用重启服务（TTS 两项是设备下次连接生效）。
值来源标在右边：「配置文件」= 本页改的，「环境变量」= plist 里的启动默认值，
「内置默认」= 代码兜底。</p>
<table>
<tr><th>项</th><th>当前值</th><th>来源</th><th></th></tr>
""" + rows + """
</table>
<p style='margin-top:12px'>
<button class='btn' id='saveSettings'>保存配置</button>
</p>

<h2>X-ASR 热词</h2>
<p class='muted'>共 """ + str(hw["hotwords"]["count"]) + """ 个词。
<b>下次会议生效</b>（当前会议的 recognizer 已经加载好了）。
热词文件路径：<code>""" + html.escape(hw["hotwords"]["path"]) + """</code><br>
BPE 词表：<code>""" + html.escape(hw["bpe_vocab"]["path"]) + """</code>
（""" + str(hw["bpe_vocab"]["count"]) + """ 行，格式 token score）</p>
""" + err_html + """
<div id='chips' style='margin:10px 0'>""" + chips + """</div>
<p>
<input type='text' id='newWord' placeholder='输入新热词后回车'
style='width:260px'>
<button class='btn' id='saveWords'>保存热词</button>
</p>
<p class='meta'>注意：热词文件<b>不能有注释行</b>，一行一个普通中文词。
写错了会让 X-ASR 模型整个加载失败。</p>

<h2>审计日志</h2>
<table>
<tr><th>时间</th><th>操作</th><th>结果</th><th>详情</th></tr>
""" + (audit_rows or "<tr><td colspan='4' class='muted'>（空）</td></tr>") + """
</table>

<p class='muted' style='margin-top:30px'>
sherpa-onnx """ + html.escape(str(st.get("sherpa_version") or "?")) + """
· 服务器时间 """ + html.escape(st["server_time"]) + """
</p>
""" + token_hint + """
<script>
function say(txt, ok){
  var m=document.getElementById('msg');
  m.textContent=txt; m.className='msg '+(ok?'ok':'bad');
  m.style.display='block';
  window.scrollTo(0,0);
}
function post(payload){
  var body=Object.assign({}, payload);
  var q=new URLSearchParams(location.search).get('token');
  if(q) body.token=q;
  return fetch('/settings/api',{method:'POST',
    headers:{'Content-Type':'application/json','X-Settings-Token':q||''},
    body:JSON.stringify(body)})
   .then(function(r){return r.json().then(function(j){return {code:r.status,j:j};});});
}
document.getElementById('saveSettings').onclick=function(){
  var changes={};
  document.querySelectorAll('[data-key]').forEach(function(el){
    var k=el.getAttribute('data-key');
    var v=el.value;
    if(k==='silence_ms' || k==='energy_silence_ms' || k==='tts_kokoro_sid') v=parseInt(v,10);
    else if(k!=='partial_asr' && k!=='energy_vad' && k!=='tts_engine' && k!=='tts_moss_voice') v=parseFloat(v);
    changes[k]=v;
  });
  post({action:'settings',changes:changes}).then(function(r){
    if(r.j.ok){ say('配置已保存，立即生效',true); setTimeout(load,400);}
    else say('保存失败：'+(r.j.errors||[]).join('；'),false);
  }).catch(function(e){say('请求失败：'+e,false);});
};
document.getElementById('saveWords').onclick=function(){
  var words=Array.from(document.querySelectorAll('#chips .chip'))
     .map(function(c){return c.firstChild.textContent.trim();});
  var nw=document.getElementById('newWord').value.trim();
  if(nw) words.push(nw);
  post({action:'hotwords',words:words}).then(function(r){
    if(r.j.ok){ say('热词已保存（'+r.j.result.count+' 个），下次会议生效',true);
      document.getElementById('newWord').value=''; setTimeout(load,400);}
    else say('保存失败：'+(r.j.errors||[]).join('；'),false);
  }).catch(function(e){say('请求失败：'+e,false);});
};
document.getElementById('newWord').addEventListener('keydown',function(e){
  if(e.key==='Enter'){document.getElementById('saveWords').click();}
});
document.addEventListener('click',function(e){
  var b=e.target.closest('[data-del]');
  if(b){ var w=b.getAttribute('data-del');
    var c=b.parentNode; c.parentNode.removeChild(c); b=null;}
  var r=e.target.closest('[data-reset]');
  if(r){ var k=r.getAttribute('data-reset');
    post({action:'settings',changes:{},reset:[k]}).then(function(res){
      if(res.j.ok){say(k+' 已清回默认',true); setTimeout(load,400);}
      else say('失败：'+(res.j.errors||[]).join('；'),false);});
  }
});
function load(){ location.reload(); }
</script></body></html>"""
