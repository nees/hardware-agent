# -*- coding: utf-8 -*-
"""会议纪要短链页面。

设备结束时会把一个二维码推到屏幕上，二维码指向
    http://<本机IP>:8003/m/<short_id>
手机扫码后打开的就是这份纪要（Markdown 渲染成 HTML）。

另外提供：
    GET /m            会议纪要目录（按时间倒序列出全部纪要）
    GET /m/{mid}.md   原始 Markdown 下载（用于转发成文件）
"""
import io
import json
import os
import re
import time
import html
import hashlib
import asyncio
import urllib.parse
from datetime import datetime

from aiohttp import web

from core.meeting import share_link

OUT_DIR = os.path.expanduser("~/Documents/mynotebook/会议纪要")
INDEX_PATH = os.path.join(OUT_DIR, ".index.json")


def _mid_for(filename: str) -> str:
    """短 id 算法，必须与 core/meeting/session.py 的 _register_meeting 保持一致。"""
    return hashlib.sha1(filename.encode("utf-8")).hexdigest()[:8]


def _scan_files():
    """扫描目录里的全部纪要文件，按文件名倒序（文件名以时间开头，即时间倒序）。"""
    try:
        names = [n for n in os.listdir(OUT_DIR)
                 if n.endswith(".md") and not n.startswith(".")]
    except Exception:
        return []
    return sorted(names, reverse=True)


def _summary_of(md: str) -> str:
    """取「一句话摘要」那一段，用作列表页的预览。"""
    try:
        lines = md.split("\n")
        for i, line in enumerate(lines):
            if line.strip().startswith("## ") and "摘要" in line:
                for nxt in lines[i + 1:]:
                    s = nxt.strip()
                    if s:
                        return s
                return ""
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#"):
                return s
    except Exception:
        pass
    return ""


def _display_title(name):
    base = re.sub(r"\.md$", "", str(name or ""))
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[-_](\d{2})(\d{2})[-_](.+)$", base)
    if m:
        d, hh, mm, rest = m.groups()
        label = "会议纪要" if rest in ("会议", "meeting") else rest
        return "%s %s:%s · %s" % (d, hh, mm, label)
    return base


def _mtime_of(name):
    try:
        return os.path.getmtime(os.path.join(OUT_DIR, name))
    except Exception:
        return 0.0


def _ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _rel(ts):
    try:
        d = time.time() - float(ts)
    except Exception:
        return ""
    if d < 60:
        return "刚刚"
    if d < 3600:
        return "%d 分钟前" % int(d // 60)
    if d < 86400:
        return "%d 小时前" % int(d // 3600)
    if d < 86400 * 30:
        return "%d 天前" % int(d // 86400)
    return _ts(ts)[:10]


def _strip_generic_h1(md):
    lines = md.split("\n")
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m and m.group(1).strip() in ("会议", "会议纪要", "会议记录"):
            return "\n".join(lines[:i] + lines[i + 1:]).lstrip("\n")
        break
    return md


_PAGE_CSS = """
:root{--bg:#f5f6f8;--surface:#fff;--line:#e4e7ec;--line-soft:#eef0f3;
 --ink:#1d2939;--ink-2:#475467;--ink-3:#667085;--accent:#2f6feb;--accent-ink:#1f4fd1}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;font-size:15px;line-height:1.8;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.wrap{max-width:760px;margin:0 auto;padding:18px 16px 56px}
.topnav{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:2px 2px 14px;font-size:13px}
.topnav a{color:var(--ink-2)}
.topnav a:hover{color:var(--accent);text-decoration:none}
.topnav .brand{color:var(--ink-3)}
.doc-head{padding:6px 2px 4px}
.kicker{font-size:11px;color:var(--ink-3);letter-spacing:.08em}
h1.doc-title{font-size:21px;line-height:1.4;margin:4px 0 6px;letter-spacing:-.01em}
.doc-meta{font-size:12px;color:var(--ink-3);display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center}
.doc-meta code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--ink-3);background:#eef1f5;padding:1px 6px;border-radius:4px}
.actions{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 16px}
.btn{display:inline-flex;align-items:center;justify-content:center;min-height:38px;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--surface);color:var(--ink);font-size:13px;font-weight:500;cursor:pointer;text-decoration:none;font-family:inherit;line-height:1.3}
.btn:hover{border-color:#d0d5dd;background:#f9fafb;text-decoration:none}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary:hover{background:#2560d8}
.toc{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:0 0 14px;font-size:13px}
.toc summary{cursor:pointer;color:var(--ink-2);font-weight:600}
.toc ol{margin:8px 0 2px;padding-left:20px;line-height:1.9}
.toc a{color:var(--ink-2)}
.toc a:hover{color:var(--accent);text-decoration:none}
.doc{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:22px 24px 28px;line-height:1.85;font-size:15px;color:var(--ink)}
.doc h1{font-size:20px;margin:20px 0 12px;line-height:1.4}
.doc h1:first-child{margin-top:0}
.doc h2{font-size:17px;margin:30px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--line);line-height:1.4}
.doc h3{font-size:15px;margin:22px 0 8px;color:var(--ink)}
.doc p{margin:10px 0}
.doc ul,.doc ol{padding-left:22px;margin:8px 0}
.doc li{margin:3px 0}
.doc table{border-collapse:collapse;width:100%;font-size:13px;margin:12px 0}
.doc th,.doc td{border:1px solid var(--line);padding:7px 9px;text-align:left;vertical-align:top}
.doc th{background:#f9fafb;font-weight:600}
.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px;margin:12px 0;-webkit-overflow-scrolling:touch}
.tablewrap table{border:0;margin:0;min-width:420px}
.doc blockquote{margin:12px 0;padding:8px 14px;border-left:3px solid #cfd8e3;background:#f8fafc;color:var(--ink-2);border-radius:0 6px 6px 0}
.doc code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:#f2f4f7;padding:1px 5px;border-radius:4px;font-size:13px}
.doc pre{background:#f6f8fa;padding:12px;border-radius:8px;overflow:auto;line-height:1.55}
.doc pre code{background:transparent;padding:0}
.doc hr{border:0;border-top:1px solid var(--line);margin:24px 0}
.doc img{max-width:100%;height:auto}
.foot{margin-top:18px;text-align:center;color:var(--ink-3);font-size:12px}
.list{display:flex;flex-direction:column;gap:12px;margin-top:16px}
.card{display:block;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:16px 18px;text-decoration:none;color:inherit;transition:border-color .15s,box-shadow .15s,transform .15s}
.card:hover{border-color:#d0d5dd;box-shadow:0 4px 14px rgba(16,24,40,.08);transform:translateY(-1px);text-decoration:none}
.card-meta{font-size:12px;color:var(--ink-3)}
.card-title{font-size:16px;font-weight:600;line-height:1.45;margin-top:4px;color:var(--ink)}
.card-sum{font-size:13px;color:var(--ink-2);line-height:1.7;margin-top:6px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.card-foot{display:flex;justify-content:space-between;align-items:center;margin-top:10px;padding-top:8px;border-top:1px solid var(--line-soft);font-size:12px}
.card-foot .go{color:var(--accent)}
.muted{color:var(--ink-3);font-size:13px}
@media (max-width:600px){
 .wrap{padding:12px 12px 44px}
 h1.doc-title{font-size:19px}
 .doc{padding:16px 15px 22px;border-radius:10px}
 .doc h2{font-size:16px;margin-top:24px}
 .btn{flex:1 1 calc(50% - 4px);min-width:0;padding:9px 8px}
}
@media (prefers-reduced-motion:reduce){.card{transition:none}}
@media print{body{background:#fff}.topnav,.actions,.toc,.foot{display:none}.wrap{max-width:none;padding:0}.doc{border:0;padding:0}}
"""

_PAGE_JS = r"""
function fileName(){var d=new Date();return '会议纪要-'+d.getFullYear()+String(d.getMonth()+1).padStart(2,'0')+String(d.getDate()).padStart(2,'0')+'.txt';}
function fallbackCopy(){var ta=document.createElement('textarea');ta.value=MD;document.body.appendChild(ta);ta.select();try{document.execCommand('copy');}catch(e){}document.body.removeChild(ta);alert('已复制全文，粘贴到微信即可');}
function copyDoc(){if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(MD).then(function(){alert('已复制全文，粘贴到微信即可');}).catch(fallbackCopy);}else{fallbackCopy();}}
function shareDoc(){var f=new File([MD],fileName(),{type:'text/plain'});var nav=navigator;if(nav.canShare&&nav.canShare({files:[f]})){nav.share({files:[f],title:'会议纪要'}).catch(function(){});}else{var a=document.createElement('a');a.href=URL.createObjectURL(f);a.download=fileName();a.click();setTimeout(function(){URL.revokeObjectURL(a.href);},3000);alert('已下载 .txt 文件。微信里请先发到「文件传输助手」，再从聊天记录中转发该文件到目标群/好友');}}
function pushDoc(){fetch('/m/'+encodeURIComponent(MIDV)+'/push',{method:'POST'}).then(function(r){return r.text();}).then(function(t){alert(t||'已推送');}).catch(function(e){alert('推送失败：'+e);});}
function buildToc(){var doc=document.getElementById('doc');var hs=doc.querySelectorAll('h2,h3');if(hs.length<2)return;var toc=document.getElementById('toc');var ol=toc.querySelector('ol');for(var i=0;i<hs.length;i++){var h=hs[i];h.id='sec-'+(i+1);var li=document.createElement('li');var a=document.createElement('a');a.href='#'+h.id;a.textContent=h.textContent;if(h.tagName==='H3'){li.style.marginLeft='14px';}li.appendChild(a);ol.appendChild(li);}toc.hidden=false;}
function wrapTables(){var doc=document.getElementById('doc');if(!doc)return;var ts=doc.querySelectorAll('table');for(var i=0;i<ts.length;i++){var t=ts[i];if(t.parentNode&&t.parentNode.className==='tablewrap')continue;var w=document.createElement('div');w.className='tablewrap';t.parentNode.insertBefore(w,t);w.appendChild(t);}}
var bc=document.getElementById('btnCopy');if(bc)bc.onclick=copyDoc;
var bs=document.getElementById('btnShare');if(bs)bs.onclick=shareDoc;
var bp=document.getElementById('btnPush');if(bp)bp.onclick=pushDoc;
buildToc();wrapTables();
"""


def _load_index():
    """读取登记索引，并把目录里没登记过的纪要自动补登记（历史纪要也能拿到短链）。"""
    index = {}
    try:
        if os.path.isfile(INDEX_PATH):
            with io.open(INDEX_PATH, encoding="utf-8") as f:
                index = json.load(f) or {}
    except Exception:
        index = {}
    changed = False
    for name in _scan_files():
        mid = _mid_for(name)
        if index.get(mid) != name:
            index[mid] = name
            changed = True
    if changed:
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            with io.open(INDEX_PATH, "w", encoding="utf-8") as f:
                json.dump(index, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
    return index


def _read_meeting(name: str) -> str:
    path = os.path.join(OUT_DIR, name)
    if not path or not os.path.isfile(path):
        return ""
    try:
        with io.open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


try:
    from markdown_it import MarkdownIt
    _MD = MarkdownIt(
        "commonmark",
        {"html": False, "linkify": False, "typographer": False},
    ).enable(["table", "strikethrough"])
except Exception:  # 装不上就退回下面的简易渲染器
    _MD = None


def _md_to_html(md: str) -> str:
    """Markdown -> HTML。优先 markdown-it-py（表格 / 嵌套列表 / 强调 / 代码块 / 引用），
    html=False，原始 HTML 会被转义，避免纪要里的尖括号变成标签。"""
    if _MD is not None:
        try:
            return _MD.render(md)
        except Exception:
            pass
    return _md_to_html_basic(md)


def _md_to_html_basic(md: str) -> str:
    """兜底：只处理标题、列表、表格、段落。"""
    out = []
    in_table = False
    in_list = False

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def close_table():
        nonlocal in_table
        if in_table:
            out.append("</table>")
            in_table = False

    for raw in md.split("\n"):
        line = raw.rstrip()
        if not line.strip():
            close_list()
            close_table()
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(set(c) <= set("-: ") and c for c in cells):
                continue  # 表格分隔行
            if not in_table:
                close_list()
                out.append("<table>")
                in_table = True
                out.append("<tr>" + "".join(
                    "<th>%s</th>" % html.escape(c) for c in cells) + "</tr>")
            else:
                out.append("<tr>" + "".join(
                    "<td>%s</td>" % html.escape(c) for c in cells) + "</tr>")
            continue
        close_table()
        if line.startswith("### "):
            close_list()
            out.append("<h3>%s</h3>" % html.escape(line[4:]))
        elif line.startswith("## "):
            close_list()
            out.append("<h2>%s</h2>" % html.escape(line[3:]))
        elif line.startswith("# "):
            close_list()
            out.append("<h1>%s</h1>" % html.escape(line[2:]))
        elif line.startswith("- "):
            if not in_list:
                close_table()
                out.append("<ul>")
                in_list = True
            out.append("<li>%s</li>" % html.escape(line[2:]))
        elif line.strip() == "---":
            close_list()
            close_table()
            out.append("<hr>")
        else:
            close_list()
            out.append("<p>%s</p>" % html.escape(line))
    close_list()
    close_table()
    return "\n".join(out)


class MeetingMinutesView:
    """把 /m/{mid} 映射到会议纪要文件。"""

    def _resolve(self, mid: str) -> str:
        """短 id -> 纪要文件名。找不到返回空串。"""
        index = _load_index()
        # /m/{mid}.md 下载入口：去掉后缀再查登记
        key = mid
        for suffix in (".md", ".txt"):
            if mid.endswith(suffix):
                key = mid[:-len(suffix)]
                break
        name = index.get(key, "")
        if not name:
            # 兜底：允许直接用文件名当 id
            name = mid if (mid.endswith(".md") or mid.endswith(".txt")) else ""
        if not name:
            return ""
        if not os.path.isfile(os.path.join(OUT_DIR, name)):
            return ""
        return name

    async def handle(self, request):
        # 2026-12-21: 公网短链必须带有效签名（?exp=&sig=，默认 7 天过期）
        if not share_link.verify(request.path, request.query.get("exp", ""),
                                 request.query.get("sig", "")):
            return web.Response(
                text=("<meta charset='utf-8'><meta name='viewport' "
                      "content='width=device-width,initial-scale=1'>"
                      "<h3>链接已失效或缺少签名</h3>"
                      "<p>请从后台重新打开，或重新扫描设备上的二维码。</p>"),
                content_type="text/html", status=403)
        mid = request.match_info.get("mid", "")
        name = self._resolve(mid)
        if not name:
            return web.Response(
                text="<meta charset='utf-8'><h3>纪要不存在或已过期</h3>",
                content_type="text/html", status=404)
        md = _read_meeting(name)

        # 原始文档下载：/m/{mid}.md 或 /m/{mid}.txt 走同一个 handler
        if mid.endswith(".md") or mid.endswith(".txt"):
            return web.Response(
                body=md.encode("utf-8"),
                content_type=("text/markdown" if mid.endswith(".md")
                              else "text/plain"),
                charset="utf-8",
                headers={"Content-Disposition":
                         'attachment; filename="%s"'
                         % (name[:-3] + (".md" if mid.endswith(".md")
                                         else ".txt"))})

        raw_json = json.dumps(md, ensure_ascii=False).replace("<", "\\u003c")
        title = _display_title(name)
        mt = _mtime_of(name)
        doc_html = _md_to_html(_strip_generic_h1(md))
        page = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='theme-color' content='#f5f6f8'>"
            "<title>" + html.escape(title) + " · 小智会议纪要</title>"
            "<style>" + _PAGE_CSS + "</style></head><body><div class='wrap'>"
            "<nav class='topnav'><a href='/m'>← 会议纪要目录</a>"
            "<span class='brand'>小智会议记录</span></nav>"
            "<header class='doc-head'><div class='kicker'>MEETING NOTE</div>"
            "<h1 class='doc-title'>" + html.escape(title) + "</h1>"
            "<div class='doc-meta'><span>" + html.escape(_ts(mt)) + "</span>"
            "<span>更新于 " + html.escape(_rel(mt)) + "</span>"
            "<code>/m/" + html.escape(mid) + "</code></div></header>"
            "<div class='actions'>"
            "<button class='btn primary' id='btnCopy'>复制全文</button>"
            "<button class='btn' id='btnShare'>转发到微信</button>"
            "<button class='btn' id='btnPush'>推送到企微群</button>"
            "<a class='btn' href='" + html.escape(
                share_link.signed_path(mid, ".txt"), quote=True)
            + "'>下载 .txt</a></div>"
            "<details class='toc' id='toc' hidden><summary>目录</summary>"
            "<ol></ol></details>"
            "<article class='doc' id='doc'>" + doc_html + "</article>"
            "<div class='foot'>来自小智会议记录设备</div></div>"
            "<script>var MD=" + raw_json + ";var MIDV="
            + json.dumps(mid) + ";" + _PAGE_JS + "</script>"
            "</body></html>")
        return web.Response(text=page, content_type="text/html")


    async def handle_qr(self, request):
        """纪要短链的二维码 PNG（手机扫码打开 /m/{mid}）。"""
        if not share_link.verify(request.path, request.query.get("exp", ""),
                                 request.query.get("sig", "")):
            return web.Response(status=403, text="链接已失效或缺少签名")
        mid = request.match_info.get("mid", "")
        name = self._resolve(mid)
        if not name:
            return web.Response(status=404, text="纪要不存在")
        host = (request.host or "").split(":")[0]
        scheme = request.headers.get("X-Forwarded-Proto") or request.scheme or "http"
        try:
            port = request.url.port
        except Exception:
            port = None
        if host in ("127.0.0.1", "localhost", "::1", "", "0.0.0.0"):
            try:
                from core.utils.util import get_local_ip
                host = get_local_ip()
            except Exception:
                host = "192.168.1.4"
            scheme = "http"
            port = 8003
        elif host.endswith(".nextclaw.cn"):
            # 公网域名走 nginx 的 443
            scheme = "https"
            port = None
        if not port:
            port = 443 if scheme == "https" else 8003
        netloc = host if ((scheme == "https" and port == 443)
                          or (scheme == "http" and port == 80)) \
            else "%s:%s" % (host, port)
        url = "%s://%s%s" % (scheme, netloc, share_link.signed_path(mid))
        try:
            import qrcode
            qr = qrcode.QRCode(box_size=5, border=2,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
        except Exception as e:
            return web.Response(status=500, text="二维码生成失败：%s" % e)
        return web.Response(body=buf.getvalue(), content_type="image/png",
                            headers={"Cache-Control": "max-age=3600"})

    async def handle_push(self, request):
        """手动把这份纪要推到企业微信群。"""
        mid = request.match_info.get("mid", "")
        name = self._resolve(mid)
        if not name:
            return web.Response(text="纪要不存在", content_type="text/plain",
                                status=404)
        md = _read_meeting(name)
        from core.meeting.push import push_minutes
        result = await asyncio.to_thread(
            push_minutes, name, md, _summary_of(md))
        if not result:
            result = "未配置企微机器人 webhook，推送未执行"
        return web.Response(text=result, content_type="text/plain")

    async def handle_index(self, request):
        """会议纪要目录：按时间倒序列出全部纪要。"""
        index = _load_index()
        names = _scan_files()
        rows = []
        for name in names:
            mid = _mid_for(name)
            index.setdefault(mid, name)
            md = _read_meeting(name)
            summary = _summary_of(md)
            mt = _mtime_of(name)
            rows.append(
                "<a class='card' href='/m/%s'>"
                "<div class='card-title'>%s</div>"
                "<div class='card-meta'>更新于 %s · %s</div>"
                "<div class='card-sum'>%s</div>"
                "<div class='card-foot'><span class='muted'>%s</span>"
                "<span class='go'>阅读全文 →</span></div></a>"
                % (urllib.parse.quote(mid), html.escape(_display_title(name)),
                   html.escape(_ts(mt)), html.escape(_rel(mt)),
                   html.escape(summary[:160]), html.escape(name)))
        if not rows:
            rows.append(
                "<div class='card'><p class='muted'>还没有会议纪要</p></div>")
        page = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta name='theme-color' content='#f5f6f8'>"
            "<title>会议纪要目录 · 小智会议记录</title>"
            "<style>" + _PAGE_CSS + "</style></head><body><div class='wrap'>"
            "<nav class='topnav'><span class='brand'>小智会议记录</span></nav>"
            "<header class='doc-head'><div class='kicker'>MEETING NOTES</div>"
            "<h1 class='doc-title'>会议纪要</h1>"
            "<div class='doc-meta'>共 " + str(len(names)) + " 份</div></header>"
            "<div class='list'>" + "".join(rows) + "</div></div>"
            "</body></html>")
        return web.Response(text=page, content_type="text/html")

