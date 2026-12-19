# -*- coding: utf-8 -*-
"""小智服务台：统一页面骨架（左侧导航 + 主区 + 公共样式/脚本）。

2026-12-18：按 taste-skill 的「系统层」重做——一层 design token、一套字号/圆角/间距，
去掉装饰噪音（h2 蓝条、重复的面包屑），补上 hover/focus-visible、skip link、
aria-current，消息条改成右上角 toast；表格统一由 wrapTables 包 .tablewrap（窄屏可横滚）。
"""
import html
import time

# 导航结构：(key, 标题, 路径, 子项)
NAV = [
    ("overview", "总览", "/", []),
    ("devices", "设备", "/devices", []),
    ("notify", "通知与屏幕", "/notify", []),
    ("meeting", "会议", "/meeting/settings", [
        ("settings", "运行配置", "/meeting/settings"),
        ("hotwords", "热词", "/meeting/hotwords"),
        ("roster", "花名册", "/meeting/roster"),
        ("minutes", "会议纪要", "/meeting/minutes"),
        ("audit", "审计", "/meeting/audit"),
    ]),
    ("memory", "记忆", "/memory", [
        ("memory_facts", "长期记忆", "/memory"),
        ("meeting_kb", "会议知识库", "/memory/meetings"),
    ]),
    ("data", "数据", "/sources/weather", [
        ("weather", "天气", "/sources/weather"),
        ("news", "新闻", "/sources/news"),
        ("stocks", "股市", "/sources/stocks"),
        ("music", "音乐", "/music"),
        ("schedule", "日程与播报", "/schedule"),
        ("mail", "邮箱", "/mail"),
    ]),
    ("cap", "能力", "/skills", [
        ("skills", "技能", "/skills"),
        ("mcp", "MCP", "/mcp"),
    ]),
    ("llm", "模型", "/llm", []),
    ("voice", "音色库", "/voice", []),
    ("logs", "日志", "/logs", []),
]

CSS = """
:root{
  --bg:#f5f6f8;--surface:#fff;--line:#e4e7ec;--line-soft:#eef0f3;
  --ink:#1d2939;--ink-2:#475467;--ink-3:#667085;
  --accent:#2f6feb;--accent-ink:#1f4fd1;--accent-soft:#eaf1ff;
  --ok:#1e7b34;--ok-soft:#e8f6ec;--ok-line:#bfe0bf;--ok-bg:#f0f8f0;
  --bad:#b42318;--bad-soft:#fdecec;--bad-line:#f0c8c8;--bad-bg:#fff4f4;
  --line-strong:#d0d5dd;--surface-2:#f9fafb;--bg-subtle:#fbfcfd;
  --chip-bg:#f2f4f7;--placeholder:#98a2b3;--code-bg:#f6f8fa;--quote-bg:#f8fafc;
  --danger:#d64545;--accent-hover:#2560d8;--term-bg:#0f172a;--term-ink:#d6e2f0;--on-accent:#fff;
  --fs-xs:12px;--fs-sm:13px;--fs-base:14px;--fs-md:16px;--fs-lg:20px;--fs-xl:24px;
  --r:10px;--r-sm:6px;
}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
 color:var(--ink);background:var(--bg);font-size:var(--fs-base);line-height:1.6;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
button,input,select,textarea{font:inherit}
button{cursor:pointer}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.skip{position:absolute;left:-999px;top:6px;z-index:100;background:var(--accent);color:var(--on-accent);
 padding:8px 12px;border-radius:8px}
.skip:focus{left:10px}
.layout{display:flex;min-height:100vh}
.side{width:216px;flex:0 0 216px;background:var(--surface);border-right:1px solid var(--line);
 padding:18px 10px 16px;position:sticky;top:0;height:100vh;overflow:auto}
.brand{font-size:var(--fs-md);font-weight:700;padding:2px 10px 16px;color:var(--ink);letter-spacing:.01em}
.brand small{display:block;font-size:var(--fs-xs);color:var(--ink-3);font-weight:400;margin-top:2px}
.nav a{display:block;padding:8px 10px;border-radius:8px;color:var(--ink-2);
 text-decoration:none;margin:1px 0;font-size:var(--fs-base)}
.nav a:hover{background:var(--chip-bg);color:var(--ink)}
.nav a.top{font-weight:600;color:var(--ink)}
.nav a.on{background:var(--accent-soft);color:var(--accent-ink);font-weight:600}
.nav .sub a{font-size:var(--fs-sm);padding-left:26px;color:var(--ink-2)}
.nav .sub a.on{background:none;color:var(--accent-ink)}
.main{flex:1;min-width:0;max-width:1180px;margin:0 auto;padding:28px 32px 64px}
h1{font-size:var(--fs-lg);font-weight:700;letter-spacing:-.01em;margin:0 0 16px}
h2{font-size:var(--fs-md);font-weight:600;margin:28px 0 10px;padding-bottom:6px;
 border-bottom:1px solid var(--line);color:var(--ink)}
h3,.subhead{font-size:var(--fs-base);font-weight:600;margin:16px 0 6px;color:var(--ink)}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:var(--r);background:var(--surface)}
table{border-collapse:collapse;width:100%;font-size:var(--fs-sm);background:var(--surface);
 border:1px solid var(--line);border-radius:var(--r);overflow:hidden}
.tablewrap table{border:0;border-radius:0}
th,td{border-bottom:1px solid var(--line-soft);padding:8px 10px;text-align:left;vertical-align:top}
th{background:var(--surface-2);font-size:var(--fs-xs);color:var(--ink-3);font-weight:600;white-space:nowrap}
tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--bg-subtle)}
.k{font-weight:600;width:34%}
.hint{font-weight:400;font-size:var(--fs-xs);color:var(--ink-3);margin-top:2px}
.src{font-size:var(--fs-xs);color:var(--ink-3);width:14%}
table.minlist{table-layout:fixed}
.minlist .min-name{word-break:break-all}
.minlist .min-name a{font-weight:600}
.minlist .min-sum{color:var(--ink-2);line-height:1.5}
.minlist .min-time,.minlist .min-rel{white-space:nowrap}
.minlist .min-rel{text-align:right}
table.sched{table-layout:fixed;min-width:1000px}
table.sched.day{min-width:0}
.sched td{word-break:break-word}
.sched .nowrap{white-space:nowrap}
.sched td code{font-size:var(--fs-xs)}
.sched .btn.mini{font-size:var(--fs-xs);padding:2px 5px}
.muted{color:var(--ink-3);font-size:var(--fs-xs)}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin:12px 0}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);
 padding:12px 14px;min-width:170px;flex:1 1 170px;
 transition:box-shadow .15s,border-color .15s,transform .15s}
.card .num{font-size:var(--fs-xl);font-weight:700;margin-top:2px;letter-spacing:-.01em}
.card .num.sm{font-size:var(--fs-md);font-weight:600;letter-spacing:0}
.card .lbl{font-size:var(--fs-xs);color:var(--ink-3)}
.card .btn.mini{height:32px;padding:0 12px}
.stat-head{display:flex;align-items:center;gap:8px}
.stat-ico{display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;
 border-radius:8px;background:var(--accent-soft);color:var(--accent-ink);flex:0 0 auto;
 transition:background .15s,color .15s}
.stat-ico svg{width:16px;height:16px}
.stat-ico.sm{width:22px;height:22px;border-radius:6px}
.stat-ico.sm svg{width:13px;height:13px}
.card-title-row{display:flex;align-items:center;gap:8px;margin-bottom:2px}
a.stat-card:hover .stat-ico{background:var(--accent);color:var(--on-accent)}
.section-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;
 margin:26px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.section-head h2{margin:0;padding:0;border:0}
.page-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;
 flex-wrap:wrap;margin-bottom:4px}
.page-head p{margin:0;max-width:780px}
.skill-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;margin:12px 0}
a.skill-card{display:flex;flex-direction:column;min-height:138px;padding:15px 16px;
 text-decoration:none;color:inherit;border-radius:12px}
.skill-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.skill-card .name{font-size:var(--fs-md);font-weight:600;line-height:1.45;color:var(--ink);min-width:0}
.skill-head .pill{flex:0 0 auto;margin-top:1px}
.skill-card .skill-id{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
 font-size:var(--fs-xs);color:var(--ink-3);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.skill-card .desc{color:var(--ink-2);font-size:var(--fs-sm);line-height:1.55;margin-top:10px;flex:1;
 display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.skill-card .skill-foot{margin-top:10px;padding-top:8px;border-top:1px solid var(--line-soft);
 font-size:var(--fs-xs);color:var(--ink-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.min-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin:14px 0}
a.min-card{display:flex;flex-direction:column;min-height:186px;padding:12px 18px 12px;
 text-decoration:none;color:inherit;border-radius:12px}
.min-card .min-meta{display:flex;gap:6px;font-size:var(--fs-xs);color:var(--ink-3);margin-top:4px}
.min-top{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}
.min-head{flex:1;min-width:0}
.min-head .min-meta{margin-top:1px}
.min-card .min-qr{width:64px;height:64px;flex:0 0 auto;border:1px solid var(--line);
 border-radius:6px;padding:2px;background:var(--surface);margin-top:-2px;margin-right:-2px}
.min-card .min-title{font-size:var(--fs-md);font-weight:600;line-height:1.45;margin-top:0;color:var(--ink)}
.min-card .min-ex{color:var(--ink-2);font-size:var(--fs-sm);line-height:1.75;margin-top:6px;flex:1;
 display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.min-card .min-foot{display:flex;justify-content:space-between;align-items:center;
 border-top:1px solid var(--line-soft);padding-top:8px;margin-top:9px;font-size:var(--fs-xs)}
.min-card .min-foot span:last-child{color:var(--accent)}
.pager{display:flex;align-items:center;gap:10px;margin:18px 0;font-size:var(--fs-xs);color:var(--ink-3)}
@media (max-width:760px){.min-grid{grid-template-columns:1fr}}
.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px 18px}
.form-grid .full{grid-column:1/-1}
.form-grid input,.form-grid select,.form-grid textarea{width:100%}
.field label{display:block;font-size:var(--fs-xs);color:var(--ink-3);margin-bottom:4px}
.field input,.field select,.field textarea{width:100%}
.field textarea{min-height:140px;resize:vertical}
.form-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:16px 0}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:6px 0 16px}
.tab{background:none;border:0;padding:9px 14px;font-size:var(--fs-sm);color:var(--ink-2);
 border-bottom:2px solid transparent;margin-bottom:-1px;cursor:pointer;font-weight:500}
.tab:hover{color:var(--ink)}
.tab.on{color:var(--accent-ink);border-bottom-color:var(--accent);font-weight:600}
.tab-panel[hidden]{display:none}
.choice-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px;margin:10px 0}
.choice{display:flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:8px;
 padding:9px 11px;background:var(--surface);cursor:pointer;font-size:var(--fs-sm)}
.choice:has(input:checked){border-color:var(--accent);background:var(--accent-soft)}
.choice .choice-main{font-weight:600}
.voice-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px;margin:10px 0}
.voice-grid.dense{grid-template-columns:repeat(auto-fill,minmax(170px,1fr))}
.voice-item{display:flex;align-items:center;gap:6px;border:1px solid var(--line);
 border-radius:8px;padding:6px 8px 6px 10px;background:var(--surface);min-height:40px}
.voice-item.cur{border-color:var(--accent);background:var(--accent-soft)}
.voice-item.cur .voice-name>span:first-child{font-weight:600;color:var(--accent-ink)}
.voice-item.cur .voice-name::after{content:"✓";flex:0 0 auto;width:16px;height:16px;
 border-radius:50%;background:var(--accent);color:#fff;font-size:11px;line-height:16px;
 text-align:center}
.voice-pick{display:flex;align-items:center;gap:6px;flex:1;min-width:0;cursor:pointer;
 font-size:var(--fs-sm)}
.voice-pick span,.voice-name>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.voice-name{display:flex;align-items:center;gap:6px;flex:1;min-width:0;font-size:var(--fs-sm)}
.voice-meta{font-size:var(--fs-xs);color:var(--ink-3);white-space:nowrap}
.voice-actions{display:flex;gap:4px;flex-shrink:0}
.tts-panel{display:none}
.nw{white-space:nowrap}
@media (max-width:760px){.form-grid{grid-template-columns:1fr}}
a.card{display:block;color:inherit;text-decoration:none}
a.card:hover{transform:translateY(-1px);border-color:var(--line-strong);box-shadow:0 4px 14px rgba(16,24,40,.08)}
input[type=text],input[type=number],input[type=password],input[type=date],input[type=time],
input[type=email],input[type=search],input[type=url],input[type=tel],input[type=datetime-local],select,textarea{
 border:1px solid var(--line-strong);border-radius:var(--r-sm);padding:5px 9px;font-size:var(--fs-sm);
 line-height:1.4;height:32px;font-family:inherit;vertical-align:middle;
 background:var(--surface);color:var(--ink);max-width:100%}
textarea{height:auto;min-height:72px}
input[type=checkbox],input[type=radio]{vertical-align:middle;margin:0 3px 0 0}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent);
 box-shadow:0 0 0 3px rgba(47,111,235,.14)}
input::placeholder{color:var(--placeholder)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 14px;
 border-radius:8px;background:var(--accent);color:var(--on-accent);border:1px solid transparent;
 cursor:pointer;font-size:var(--fs-sm);font-weight:500;line-height:1.2;text-decoration:none;
 transition:background .15s,transform .06s}
.btn:hover{background:var(--accent-hover);text-decoration:none}
.btn:active{transform:translateY(1px)}
.btn.ghost{background:var(--surface);color:var(--ink);border-color:var(--line)}
.btn.ghost:hover{background:var(--surface-2)}
.btn.mini{padding:3px 9px;font-size:var(--fs-xs);border-radius:var(--r-sm)}
.btn.icon{width:24px;height:22px;padding:0;border-radius:var(--r-sm)}
.btn.icon svg{display:block}
.btn.danger{background:var(--danger)}
.chip{display:inline-block;background:var(--chip-bg);border-radius:999px;
 padding:3px 6px 3px 10px;margin:3px;font-size:var(--fs-sm)}
.chip button{border:0;background:transparent;cursor:pointer;font-size:var(--fs-md);color:var(--ink-3);padding:0 4px}
.msg{position:fixed;top:16px;right:20px;z-index:60;min-width:220px;max-width:min(420px,calc(100vw - 32px));
 padding:10px 14px;border-radius:var(--r);font-size:var(--fs-sm);display:none;
 box-shadow:0 8px 24px rgba(16,24,40,.16)}
.msg.ok{background:var(--ok-bg);border:1px solid var(--ok-line);color:var(--ok)}
.msg.bad{background:var(--bad-bg);border:1px solid var(--bad-line);color:var(--bad)}
.err{background:var(--bad-bg);border:1px solid var(--bad-line);color:var(--bad);padding:10px 12px;
 border-radius:8px;font-size:var(--fs-sm);margin:10px 0}
.pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:var(--fs-xs);
 background:var(--chip-bg);color:var(--ink-2)}
.pill.ok{background:var(--ok-soft);color:var(--ok)}
.pill.bad{background:var(--bad-soft);color:var(--bad)}
.tabs{display:flex;gap:4px;margin:20px 0 12px;border-bottom:1px solid var(--line)}
.tab{padding:9px 14px;border:0;background:transparent;cursor:pointer;font-size:var(--fs-base);
 color:var(--ink-2);border-bottom:2px solid transparent;margin-bottom:-1px}
.tab:hover{color:var(--ink)}
.tab.on{color:var(--accent-ink);border-bottom-color:var(--accent);font-weight:600}
.grid8{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin:10px 0}
.grid8 figure{margin:0;background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px}
.grid8 img{width:100%;height:auto;border:1px solid var(--line-strong);border-radius:4px}
.grid8 figcaption{font-size:var(--fs-xs);color:var(--ink-2);margin-top:4px}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:var(--fs-xs);
 background:var(--chip-bg);padding:1px 5px;border-radius:4px}
pre.log{background:var(--term-bg);color:var(--term-ink);padding:14px;border-radius:var(--r);
 overflow:auto;font-size:var(--fs-xs);line-height:1.5;max-height:520px}
#hubList{overflow-x:auto}
@media (max-width:760px){
 .layout{display:block}
 .side{width:auto;height:auto;position:static;border-right:0;border-bottom:1px solid var(--line);
  padding:10px 10px 6px}
 .nav .sub{display:inline-block;vertical-align:top}
 .nav a{display:inline-block;padding:5px 8px}
 .nav a.top{margin-right:2px}
 .main{padding:16px 14px 44px;max-width:none}
 .main input[type=text],.main input[type=number],.main input[type=password],.main input[type=date],
 .main input[type=time],.main input[type=email],.main input[type=search],.main input[type=url],
 .main input[type=tel],.main input[type=datetime-local],.main select,.main textarea{
  width:100%!important;max-width:100%!important}
 .cards .card{min-width:100%}
 h1{font-size:var(--fs-lg)}
}
@media (prefers-reduced-motion:reduce){
 *,*::before,*::after{transition:none!important;animation:none!important}
 a.card:hover{transform:none}
 .btn:active{transform:none}
}
"""

JS = """
function say(txt, ok){
  var m=document.getElementById('msg');
  if(!m){alert(txt); return;}
  m.textContent=txt; m.className='msg '+(ok?'ok':'bad'); m.style.display='block';
  clearTimeout(window.__msgT);
  window.__msgT=setTimeout(function(){m.style.display='none';}, ok?3500:8000);
}
function postJSON(url, payload){
  return fetch(url, {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify(payload)}).then(function(r){
    return r.text().then(function(t){
      var j=null; try{j=JSON.parse(t);}catch(e){}
      if(!r.ok || (j && j.ok === false)){
        var e = (j && (j.errors||j.error)) || t || ('HTTP ' + r.status);
        throw new Error(Array.isArray(e) ? e.join('；') : String(e));
      }
      return j || t;
    });
  });
}
function wrapTables(root){
  var scope = root || document;
  scope.querySelectorAll('table').forEach(function(t){
    var p = t.parentNode;
    if(p && p.classList && p.classList.contains('tablewrap')) return;
    if(t.closest('.grid8')) return;
    var w=document.createElement('div'); w.className='tablewrap';
    p.insertBefore(w, t); w.appendChild(t);
  });
}
document.addEventListener('DOMContentLoaded', function(){ wrapTables(document); });
"""


def page(title, active, body, crumb="", show_token_hint=False):
    """拼一整页 HTML。active 用于高亮导航（顶级 key 或子项 key）。"""
    active_top = active
    for key, _label, _href, children in NAV:
        for ckey, _clabel, _chref in children:
            if ckey == active:
                active_top = key
    nav = []
    for key, label, href, children in NAV:
        on = " on" if (key == active or key == active_top) else ""
        cur = " aria-current='page'" if key == active else ""
        nav.append("<a class='top%s' href='%s'%s>%s</a>" % (on, href, cur, html.escape(label)))
        if children:
            sub = []
            for ckey, clabel, chref in children:
                con = ckey == active
                sub.append("<a class='%s' href='%s'%s>%s</a>" % (
                    "on" if con else "", chref,
                    " aria-current='page'" if con else "",
                    html.escape(clabel)))
            nav.append("<div class='sub'>%s</div>" % "".join(sub))
    token_hint = ""
    if show_token_hint:
        token_hint = ("<p class='muted'>从别的机器访问要带 ?token=…（"
                      "<code>data/meeting_settings_token.txt</code>）；带一次后会记 cookie。"
                      "</p>")
    crumb_html = ("<div class='crumb'>%s</div>" % html.escape(crumb)) if crumb else ""
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>%s · 小智服务台</title><style>%s</style></head><body>"
        "<a class='skip' href='#main'>跳到正文</a>"
        "<div class='layout'><aside class='side'>"
        "<div class='brand'>小智服务台<small>ESP32-S3-RLCD · 本地服务</small></div>"
        "<nav class='nav' aria-label='主导航'>%s</nav></aside>"
        "<main id='main' class='main' tabindex='-1'>%s<h1>%s</h1>"
        "<div id='msg' class='msg' role='status' aria-live='polite'></div>%s%s</main></div>"
        "<script>%s</script></body></html>"
    ) % (html.escape(title), CSS, "".join(nav), crumb_html,
         html.escape(title), body, token_hint, JS)
