# -*- coding: utf-8 -*-
"""设备分页位图（core/notify/pages.py + minutes_feed.py）回归测试。

2026-12-16 需求：KEY 短按循环切换 总览/新闻/日程/行情/纪要列表。
页序与固件 waveshare-s3-rlcd-4.2.cc 的 kPageKeys 一一对应，改动必须同步。
"""
import os
import sys
import time
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.notify import main_feed, mail_feed, minutes_feed, pages, reminders_feed


class _Logger:
    def bind(self, **kw):
        return self

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


class _Service:
    def __init__(self, data=None):
        self.main_data = data
        self.indoor = None
        self.logger = _Logger()


def test_page_keys_order_matches_firmware():
    # 固件 kPageKeys 必须与之完全一致（顺序即按键循环顺序）
    # 2026-12-17 第二轮：新闻页改名"今日要闻"并移到邮件页之后，新增系统页
    assert pages.PAGE_KEYS == ["overview", "weather", "calendar", "stocks",
                               "minutes", "email", "news", "system"]
    assert [(k, t) for k, t in pages.PAGES][0] == ("overview", "总览")
    assert ("weather", "天气") in pages.PAGES
    assert ("email", "重要邮件") in pages.PAGES
    assert ("news", "今日要闻") in pages.PAGES
    assert ("system", "系统") in pages.PAGES


def test_firmware_source_contains_same_page_keys():
    # 固件仓库里的 kPageKeys 与服务端页序一致（固件仓库不在时跳过）
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(here))            # .../main/xiaozhi-server
    esp32 = os.path.dirname(os.path.dirname(os.path.dirname(repo)))
    fw = os.path.join(esp32, "xiaozhi-esp32", "main", "boards", "waveshare",
                     "esp32-s3-rlcd-4.2", "waveshare-s3-rlcd-4.2.cc")
    if not os.path.exists(fw):
        pytest.skip("固件仓库不在本机")
    src = open(fw, encoding="utf-8").read()
    for key in pages.PAGE_KEYS:
        assert ('"%s"' % key) in src, "固件 kPageKeys 缺少 %s" % key


def test_all_pages_render_exact_bitmap_size(monkeypatch, tmp_path):
    def fake_news(limit=6):
        return [{"title": "测试标题", "source": "HN", "clock": "08:00"}] * limit

    def fake_cal(limit=10):
        return [{"time": "09:30", "title": "开会", "right": ""}]

    def fake_quotes():
        return ({"indices": [{"name": "上证", "value": "3000.00", "chg": "+1.00%",
                               "open": "2990.00", "high": "3010.00", "low": "2980.00"}],
                 "stocks": [{"name": "中芯国际A", "price": "119.72", "chg": "-1.19%",
                             "open": "120.00", "high": "122.58", "low": "119.11"}]}, None)

    def fake_weather_detail():
        return {"desc": "多云", "temp": "12°", "feels": "10°", "humi": "55%",
                "wind": "3级", "tmin": "8°", "tmax": "15°",
                "hours": [{"time": "现在", "temp": "12°", "precip": "30%"}] * 6,
                "days": [{"label": "今天", "date": "12/16", "desc": "多云",
                          "tmin": "8°", "tmax": "15°"}] * 4}, None

    monkeypatch.setattr("core.notify.news_feed.fetch_items", fake_news)
    monkeypatch.setattr("core.notify.main_feed.fetch_calendar",
                        lambda limit=10: (fake_cal(), None))
    monkeypatch.setattr("core.notify.main_feed.fetch_quotes", fake_quotes)
    monkeypatch.setattr(main_feed, "fetch_weather_detail", fake_weather_detail)
    monkeypatch.setattr(pages, "_WX", {"ts": 0.0, "data": None, "err": None})
    monkeypatch.setattr(pages, "_WX_FILE", str(tmp_path / "weather_cache.json"))
    monkeypatch.setattr(mail_feed, "fetch_important",
                        lambda limit=5: ([{"from": "张三", "subject": "重要通知",
                                           "time": "09:30"}], None))
    monkeypatch.setattr(pages, "_MAIL", {"ts": 0.0, "items": None, "err": None})
    monkeypatch.setattr(reminders_feed, "today",
                        lambda limit=3: [{"time": "21:00", "text": "做眼保健操",
                                          "fired": False}])
    monkeypatch.setattr(pages, "_CAL", {"ts": 0.0, "events": None})
    monkeypatch.setattr(minutes_feed, "recent",
                        lambda limit=5: [{"time": "2026-12-16 21:44",
                                          "nlines": "7", "summary": "摘要"}])

    data = {"events": [], "weather": {"desc": "晴", "temp": "8~15°"},
            "indoor": {"temp": "21°", "humi": "45%"}, "indices": [], "stocks": []}
    svc = _Service(data)

    for key in pages.PAGE_KEYS:
        img = pages.render_page(key, svc)
        blob = pages.to_1bpp(img)
        assert len(blob) == 50 * 215, key
        assert img.size == (400, 215)


def test_minutes_feed_parses_md(tmp_path, monkeypatch):
    md = tmp_path / "2026-12-16-2144-会议.md"
    md.write_text(
        "# 会议\n\n- 时间：2026-12-16 21:44\n- 句数：7\n\n## 一句话摘要\n"
        "这是摘要正文。\n", encoding="utf-8")
    monkeypatch.setattr(minutes_feed, "MINUTES_DIR", str(tmp_path))
    monkeypatch.setattr(minutes_feed, "_CACHE", {"ts": 0.0, "items": []})

    items = minutes_feed.recent(5)
    assert len(items) == 1
    assert items[0]["time"] == "2026-12-16 21:44"
    assert items[0]["nlines"] == "7"
    assert "摘要正文" in items[0]["summary"]


def test_minutes_feed_missing_dir_is_empty(monkeypatch):
    monkeypatch.setattr(minutes_feed, "MINUTES_DIR", "/nonexistent/应为空")
    monkeypatch.setattr(minutes_feed, "_CACHE", {"ts": 0.0, "items": []})
    assert minutes_feed.recent(3) == []


def test_weather_detail_parses(monkeypatch):
    from datetime import datetime, timedelta
    base = datetime.now().replace(minute=0, second=0, microsecond=0)
    htimes = [(base + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M') for i in range(8)]
    daily_times = [(base + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(4)]
    fake = {
        'current': {'temperature_2m': 12.4, 'relative_humidity_2m': 55,
                    'apparent_temperature': -0.4, 'weather_code': 2,
                    'wind_speed_10m': 15.0},
        'hourly': {'time': htimes,
                   'temperature_2m': [12, 13, 14, 15, 16, 17, 18, 19],
                   'weather_code': [2] * 8,
                   'precipitation_probability': [10, 30, 0, 0, 0, 0, 0, 0]},
        'daily': {'time': daily_times,
                  'weather_code': [2, 61, 0, 3],
                  'temperature_2m_max': [15, 10, 12, 9],
                  'temperature_2m_min': [8, 4, 3, 2]},
    }
    monkeypatch.setattr(main_feed, '_http_json', lambda *a, **k: (fake, None))
    d, err = main_feed.fetch_weather_detail()
    assert err is None
    assert d['desc'] == '多云'
    assert d['temp'] == '12°'
    assert d['feels'] == '0°'   # -0.4 四舍五入为 0，不能是 '-0°'
    assert d['wind'] == '3级'
    assert d['hours'][0]['time'] == '现在'
    assert d['hours'][1]['precip'] == '30%'
    # 第 4 天的标签是星期几，取决于测试跑的那天 —— 不能写死
    from core.notify.main_feed import WEEKDAY_CN
    expect4 = WEEKDAY_CN[(base.weekday() + 3) % 7]
    assert [x['label'] for x in d['days']] == ['今天', '明天', '后天', expect4]
    assert d['days'][1]['desc'] == '雨'


def test_reminders_feed_today_only_and_sorted(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta
    from core import cron_store
    today = datetime.now().strftime('%Y-%m-%d')
    tomorrow = (datetime.now() + timedelta(days=1)).strftime('%Y-%m-%d')
    p = tmp_path / 'cron.json'
    p.write_text(json.dumps([
        {'id': 'b', 'name': 'B', 'once': today + ' 21:00', 'say': 'B',
         'enabled': True, 'done': False},
        {'id': 'a', 'name': 'A', 'once': today + ' 09:20', 'say': 'A',
         'enabled': True, 'done': True},
        {'id': 'c', 'name': 'C', 'once': tomorrow + ' 08:00', 'say': 'C',
         'enabled': True, 'done': False},
    ], ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(cron_store, '_PATH', str(p))
    cron_store._cache.update(mtime=None, data=None)
    items = reminders_feed.today(3)
    assert [i['text'] for i in items] == ['A', 'B']
    assert items[0]['time'] == '09:20' and items[0]['fired'] is True
    assert items[1]['fired'] is False
    cron_store._cache.update(mtime=None, data=None)


def test_cron_today_parses_common_patterns():
    thu = datetime(2026, 12, 17, 12, 0)        # 周四
    sat = datetime(2026, 12, 19, 12, 0)        # 周六
    assert reminders_feed._cron_today("0 7 * * *", thu) == (7, 0)
    assert reminders_feed._cron_today("0 20 * * 1-5", thu) == (20, 0)
    assert reminders_feed._cron_today("0 20 * * 1-5", sat) is None
    assert reminders_feed._cron_today("30 8 * * 6,0", sat) == (8, 30)
    assert reminders_feed._cron_today("0 9 1 * *", thu) is None     # 每月 1 号才跑
    assert reminders_feed._cron_today("bad expr", thu) is None


def test_scheduled_today_reads_openclaw_automations(tmp_path, monkeypatch):
    """主动播报右栏的来源之一：OpenClaw automations 里调 xz-notify 的那些。"""
    import json, sqlite3
    from datetime import datetime
    db = tmp_path / "auto.sqlite"
    now = datetime.now()
    due7 = now.replace(hour=7, minute=0, second=0, microsecond=0)
    jobs = [
        ("每日语音新闻播报", 1,
         {"name": "每日语音新闻播报",
          "schedule": {"kind": "cron", "expr": "0 7 * * *"},
          "payload": {"kind": "command",
                      "argv": ["sh", "-lc", "bash voice-news-xiaozhi.sh"]}},
         {"lastRunAtMs": int(due7.timestamp() * 1000) + 60000}),
        ("洗澡提醒", 1,
         {"name": "洗澡提醒",
          "schedule": {"kind": "cron", "expr": "0 22 * * *"},
          "payload": {"kind": "agentTurn",
                      "message": "bash xz-notify.sh \"该洗澡了\""}},
         {"lastRunAtMs": 0}),
        ("重要邮件缓存刷新", 1,
         {"name": "重要邮件缓存刷新",
          "schedule": {"kind": "cron", "expr": "*/5 * * * *"},
          "payload": {"kind": "command", "argv": ["sh", "-lc", "mail_feed"]}},
         {}),
        ("停用播报", 0,
         {"name": "停用播报",
          "schedule": {"kind": "cron", "expr": "0 8 * * *"},
          "payload": {"kind": "command", "argv": ["sh", "-lc", "xz-notify.sh"]}},
         {}),
    ]
    con = sqlite3.connect(str(db))
    con.execute("create table cron_jobs (name text, enabled int, job_json text, state_json text)")
    for name, en, job, st in jobs:
        con.execute("insert into cron_jobs values (?,?,?,?)",
                    (name, en, json.dumps(job, ensure_ascii=False),
                     json.dumps(st)))
    con.commit()
    con.close()
    monkeypatch.setattr(reminders_feed, "AUTOMATIONS_DB", str(db))
    items = reminders_feed.scheduled_today(4)
    assert [i["text"] for i in items] == ["每日语音新闻播报", "洗澡提醒"]
    assert items[0]["time"] == "07:00" and items[0]["fired"] is True
    assert items[1]["time"] == "22:00" and items[1]["fired"] is False


def test_mail_feed_parses_mail_app_output():
    out = (
        "2026年12月9日 星期三 16:52:58||OpenStreetMap <web@noreply.openstreetmap.org>||"
        "[OpenStreetMap] 欢迎加入 OpenStreetMap||true\n"
        "2026年10月28日 星期三 07:22:31||Google <noreply-accounts@google.com>||"
        "共享了一些 Google 账号数据||false\n"
        "2025年6月1日 星期日 09:00:00||bob@example.com||Hi||true\n"
    )
    items = mail_feed._parse(out)
    assert len(items) == 3
    assert items[0]["from"] == "OpenStreetMap"
    assert items[0]["unread"] is False
    assert items[1]["unread"] is True
    assert items[1]["time"] == "10/28"
    assert items[2]["from"] == "bob@example.com"


def test_mail_feed_reads_cache(tmp_path, monkeypatch):
    import json
    p = tmp_path / "mail_cache.json"
    p.write_text(json.dumps({"ts": 1, "items": [
        {"from": "A", "subject": "s", "time": "1/1", "unread": True}]}),
        encoding="utf-8")
    monkeypatch.setattr(mail_feed, "CACHE", str(p))
    items, err = mail_feed.fetch_important(5)
    assert err is None and items[0]["from"] == "A"
    monkeypatch.setattr(mail_feed, "CACHE", str(tmp_path / "missing.json"))
    items, err = mail_feed.fetch_important(5)
    assert items == [] and err == "mail cache missing"


def test_mail_feed_sender_name():
    assert mail_feed._sender_name('"张三" <zhang@example.com>') == "张三"
    assert mail_feed._sender_name("bob@example.com") == "bob@example.com"


# ---------------- 2026-12-17 页面美化 ----------------

def test_weather_page_big_date_left_and_dividers(monkeypatch):
    wx = {
        "desc": "阵雪", "temp": "2°", "feels": "-1°", "humi": "83%",
        "wind": "2级", "tmin": "2°", "tmax": "6°",
        "hours": [{"time": "现在", "temp": "2°", "precip": "22%"}] * 6,
        "days": [
            {"label": "今天", "date": "12/17", "desc": "阵雪", "tmin": "2°", "tmax": "6°", "precip": "40%"},
            {"label": "明天", "date": "12/18", "desc": "阴", "tmin": "0°", "tmax": "7°", "precip": "10%"},
            {"label": "后天", "date": "12/19", "desc": "雨", "tmin": "4°", "tmax": "9°", "precip": "80%"},
            {"label": "周六", "date": "12/20", "desc": "阵雨", "tmin": "5°", "tmax": "8°", "precip": "60%"},
        ],
    }
    monkeypatch.setattr(pages, "_WX", {"ts": 9e9, "data": wx, "err": None})
    img = pages.render_weather(_Service())
    assert img.size == (400, 215)
    px = img.load()
    # 2026-12-17：三天预报不再画方框，改为竖线分隔（三列等宽 cw=(390-10)/3）
    cw = (pages.RIGHT - pages.PAD) / 3
    for bx in (round(pages.PAD + cw), round(pages.PAD + 2 * cw)):
        ink = [y for y in range(150, 213) if px[bx, y] < 128]
        assert len(ink) > 40, "三天预报分隔竖线缺失 x=%d" % bx
    # 2026-12-17 第二轮：左边只有日期；右边图标放大到 64、上下居中；温度/描述在图标右侧；
    # 温度区间/体感/湿度靠最右。
    assert any(px[x, y] < 128 for x in range(10, 90) for y in range(18, 48)), "左侧大日期缺失"
    assert any(px[x, y] < 128 for x in range(300, 396) for y in range(16, 82)), "右侧区间/体感/湿度缺失"

    # 2026-12-17 第三轮：图标+温度+描述这一块在「日期」和右侧数据之间水平居中
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    dx1 = 10 + d.textlength("12月17日", font=pages.dr.F_WX_BIG)
    # 2026-12-17 第四轮：右侧三项字号放大后锚点也左移，
    # 这里要用同一套字体常量推算右块起点，否则测的是旧版几何。
    sx = pages.RIGHT - 10 - max(
        d.textlength("今天 2°~6°", font=pages.F_WX_STAT),
        d.textlength("体感 -1°", font=pages.F_WX_STAT2),
        d.textlength("湿度 83%", font=pages.F_WX_STAT2),
    )
    cols = [x for x in range(int(dx1) + 1, int(sx))
            for y in range(22, 101) if px[x, y] < 128]
    assert cols, "图标/温度/描述块缺失"
    left_gap, right_gap = min(cols) - dx1, sx - max(cols)
    assert abs(left_gap - right_gap) <= 12, (
        "今日天气块没居中: 左空 %.0f 右空 %.0f" % (left_gap, right_gap))
    assert min(cols) - dx1 > 30, "图标仍然贴着左侧日期"
    # 三天预报每列内容居中：各自列的墨迹重心应贴近列中心
    for i in range(3):
        x0 = pages.PAD + i * cw
        x1 = x0 + cw
        tot = wt = 0
        for x in range(int(x0) + 2, int(x1) - 2):
            for y in range(150, 213):
                if px[x, y] < 128:
                    tot += 1
                    wt += x
        assert tot > 80, "第 %d 列预报为空" % (i + 1)
        centroid = wt / tot
        assert abs(centroid - (x0 + cw / 2)) < 8, "第 %d 列预报没居中 (%.1f vs %.1f)" % (
            i + 1, centroid, x0 + cw / 2)


def test_lunar_text_matches_known_dates():
    # 2026-12-17：农历冬月初九；2025-10-06：八月十五（中秋）；2027-02-06：正月初一（春节）
    assert pages._lunar_text(datetime(2026, 12, 17, 12)) == "农历冬月初九"
    assert pages._lunar_text(datetime(2025, 10, 6, 12)) == "农历八月十五"
    assert pages._lunar_text(datetime(2027, 2, 6, 12)) == "农历正月初一"
    # 闰月要带"闰"字，否则 2025-10-06 会被看成普通八月
    assert pages._lunar_text(datetime(2025, 7, 25, 12)) == "农历闰六月初一"


def test_weather_page_draws_lunar_under_weekday(monkeypatch):
    wx = {
        "desc": "阵雪", "temp": "2°", "feels": "-1°", "humi": "83%",
        "wind": "2级", "tmin": "2°", "tmax": "6°",
        "hours": [{"time": "现在", "temp": "2°", "precip": "22%"}] * 6,
        "days": [
            {"label": "今天", "date": "12/17", "desc": "阵雪", "tmin": "2°", "tmax": "6°"},
            {"label": "明天", "date": "12/18", "desc": "阴", "tmin": "0°", "tmax": "7°"},
            {"label": "后天", "date": "12/19", "desc": "雨", "tmin": "4°", "tmax": "9°"},
        ],
    }
    monkeypatch.setattr(pages, "_WX", {"ts": 9e9, "data": wx, "err": None})
    img = pages.render_weather(_Service())
    px = img.load()
    # 2026-12-17：左下角加农历。必须在星期几下面、分隔线(104)上面，
    # 而且不能压到右边的图标块（图标从 x≈151 开始）。
    ink = [(x, y) for x in range(10, 140) for y in range(78, 104)
           if px[x, y] < 128]
    assert len(ink) > 80, "农历那一行没画出来"
    ys = [y for _, y in ink]
    xs = [x for x, _ in ink]
    assert min(ys) >= 80, "农历和星期几叠上了"
    assert max(ys) <= 100, "农历压到分隔线了"
    assert max(xs) < 140, "农历压到图标块了"


def test_weather_hours_two_rows_and_three_day_fallback(monkeypatch):
    # 2026-12-19：小时区只画两行（时间 / 温度+天气），不再画降水；
    # 数据源只有 3 天时退化为今天/明天/后天，三列都要有内容。
    wx = {
        "desc": "中雨", "temp": "6°", "feels": "0°", "humi": "87%",
        "wind": "2级", "tmin": "3°", "tmax": "7°",
        "hours": [{"time": "现在", "temp": "7°", "desc": "小雨", "precip": "75%"}] * 6,
        "days": [
            {"label": "今天", "date": "12/19", "desc": "中雨", "tmin": "3°", "tmax": "7°"},
            {"label": "明天", "date": "12/20", "desc": "阴", "tmin": "1°", "tmax": "7°"},
            {"label": "后天", "date": "12/21", "desc": "多云", "tmin": "2°", "tmax": "7°"},
        ],
    }
    monkeypatch.setattr(pages, "_WX", {"ts": 9e9, "data": wx, "err": None})
    img = pages.render_weather(_Service())
    px = img.load()
    ys = [y for y in range(105, 148)
          if any(px[x, y] < 128 for x in range(10, 390))]
    assert ys, "小时预报没画出来"
    assert max(ys) < 148, "小时预报越过下分隔线"
    cw = (pages.RIGHT - pages.PAD) / 3
    for i in range(3):
        x0 = pages.PAD + i * cw
        n = sum(1 for x in range(int(x0) + 2, int(x0 + cw) - 2)
                for y in range(150, 213) if px[x, y] < 128)
        assert n > 80, "第 %d 列预报为空" % (i + 1)


def test_weather_icon_names_cover_rain_snow_thunder_mist():
    for desc, want in (("阵雪", "snow"), ("小雨", "rain"), ("雷阵雨", "thunder"),
                       ("雾", "mist"), ("霾", "mist"), ("阴", "cloud"), ("晴", "sun")):
        assert pages.dr.icon_name_for(desc) == want, desc


def test_calendar_page_is_left_right_split(monkeypatch):
    monkeypatch.setattr(pages, "_CAL", {"ts": 9e9, "events": [
        {"time": "09:30", "title": "项目周会", "right": "2h后"}]})
    monkeypatch.setattr(reminders_feed, "today", lambda limit=3: [
        {"time": "21:00", "text": "做眼保健操", "fired": False}])
    img = pages.render_calendar(_Service())
    px = img.load()
    # 中间竖分隔线在 x=201，且左右两侧都画了内容
    assert px[201, 60] < 128
    assert px[201, 200] < 128
    assert any(px[x, y] < 128 for x in range(10, 200) for y in range(44, 72))
    assert any(px[x, y] < 128 for x in range(210, 390) for y in range(44, 80))


def test_calendar_page_has_section_icons_and_bullets(monkeypatch):
    # 2026-12-17：分区标题前有图标，播报条目用圆点引导
    monkeypatch.setattr(pages, "_CAL", {"ts": 9e9, "events": [
        {"time": "09:30", "title": "项目周会", "right": "2h后"}]})
    monkeypatch.setattr(reminders_feed, "today", lambda limit=3: [
        {"time": "21:00", "text": "做眼保健操", "fired": False}])
    img = pages.render_calendar(_Service())
    px = img.load()
    # 左上角日历图标 / 右上角铃铛图标
    assert any(px[x, y] < 128 for x in range(10, 28) for y in range(22, 40)), "缺少日历图标"
    assert any(px[x, y] < 128 for x in range(210, 228) for y in range(22, 40)), "缺少铃铛图标"
    # 播报条目圆点：右栏第一行左侧 210..222 有墨
    assert any(px[x, y] < 128 for x in range(210, 222) for y in range(46, 58)), "缺少播报圆点"


def test_system_page_renders_device_and_service(monkeypatch):
    # 2026-12-17 新增系统页
    from core.notify import device_info
    monkeypatch.setattr(device_info, "VERSIONS",
                        {"3c:0f:02:fa:85:80": {"version": "2.7.6",
                                                 "ip": "192.168.1.6",
                                                 "ts": time.time()}},
                        raising=False)
    monkeypatch.setattr(device_info, "SEEN", {"192.168.1.6": time.time()},
                        raising=False)
    monkeypatch.setattr(pages, "_WX", {"ts": 9e9, "data": {
        "desc": "晴", "temp": "8°"}, "err": None})

    class _Svc(_Service):
        base_url = "http://192.168.1.4:8004"
        started_at = 1000.0

    img = pages.render_system(_Svc())
    assert img.size == (400, 215)
    px = img.load()
    # 齿轮图标 + 左右两栏内容
    assert any(px[x, y] < 128 for x in range(10, 28) for y in range(24, 42)), "缺少齿轮图标"
    assert any(px[x, y] < 128 for x in range(205, 395) for y in range(14, 135)), "右栏为空"


def test_sess_min_maps_trading_minutes():
    assert pages._sess_min("0930") == 0
    assert pages._sess_min("1130") == 120
    assert pages._sess_min("1300") == 120
    assert pages._sess_min("1500") == 240
    assert pages._sess_min("1000") == 30


def test_fetch_index_trend_parses_minute_series(monkeypatch):
    fake = {"data": {"sh000001": {
        "data": {"date": "20261216",
                 "data": ["0930 3608.43 100 200", "0931 3616.89 50 100"]},
        "qt": {"sh000001": ["v_sh000001", "3622.14", "3608.43", "3622.14",
                            "3627.56", "0"]}}}}
    monkeypatch.setattr(main_feed, "_http_json", lambda *a, **k: (fake, None))
    d, err = main_feed.fetch_index_trend("sh000001")
    assert err is None
    assert d["points"] == [("0930", 3608.43), ("0931", 3616.89)]
    assert d["prev_close"] == 3627.56
    assert d["date"] == "20261216"


def test_draw_trend_spans_full_width():
    from PIL import Image, ImageDraw
    img = Image.new("L", (400, 215), 255)
    d = ImageDraw.Draw(img)
    pts = [("0930", 100.0), ("1130", 110.0), ("1300", 105.0), ("1500", 120.0)]
    rng = pages._draw_trend(d, 12, 44, 188, 166, pts, 108.0)
    assert rng == (100.0, 120.0)
    px = img.load()
    cols = [x for x in range(12, 189) if any(px[x, y] < 128 for y in range(44, 167))]
    assert cols[0] == 12 and cols[-1] == 188, "曲线没有铺满整个横轴"


def _fake_trend(points=None):
    return {"points": points or [("0930", 100.0), ("1130", 110.0),
                                  ("1300", 105.0), ("1500", 120.0)],
            "prev_close": 108.0}


def test_stocks_page_draws_three_index_charts(monkeypatch):
    # 2026-12-17：左侧改成三条指数分时曲线，缓存按 symbol 分开存
    monkeypatch.setattr(pages, "_TREND", {"ts": 9e9, "data": {
        "sh000001": _fake_trend(),
        "sz399001": _fake_trend(),
        "sz399006": _fake_trend()}, "err": None})
    monkeypatch.setattr(pages, "_TREND_BUSY", {"on": False})
    data = {
        "indices": [{"name": "上证", "symbol": "sh000001", "value": "3622.14",
                     "chg": "-0.15%", "open": "3608.43", "high": "3638.81", "low": "3606.47"},
                    {"name": "深成", "symbol": "sz399001", "value": "10806.19", "chg": "+0.32%"},
                    {"name": "创业板", "symbol": "sz399006", "value": "2329.16", "chg": "+0.51%"}],
        "stocks": [{"name": "中芯国际A", "price": "119.72", "chg": "-1.19%",
                    "open": "120.00", "high": "122.58", "low": "119.11"}],
    }
    img = pages.render_stocks(_Service(data))
    px = img.load()
    # 右侧竖分隔线仍在
    assert px[197, 60] < 128
    assert px[197, 200] < 128
    # 左侧三个图区各有一条铺满宽度的曲线
    for y0, y1 in ((36, 80), (100, 144), (164, 208)):
        cols = [x for x in range(12, 189)
                if any(px[x, y] < 128 for y in range(y0, y1))]
        assert len(cols) > 150, "第 %d 行图区没有铺满曲线" % y0


def test_stocks_page_drops_old_footer_text(monkeypatch):
    # 底部不再有"低/高"这类文字（空间让给曲线）
    monkeypatch.setattr(pages, "_TREND", {"ts": 9e9, "data": {
        "sh000001": _fake_trend()}, "err": None})
    monkeypatch.setattr(pages, "_TREND_BUSY", {"on": False})
    data = {"indices": [{"name": "上证", "symbol": "sh000001", "value": "3622.14",
                         "chg": "-0.15%"}], "stocks": []}
    img = pages.render_stocks(_Service(data))
    px = img.load()
    # 曲线自己占的行可以有墨，但不该再有横跨整幅底部的文字行
    rows = [y for y in range(190, 209)
            if sum(1 for x in range(12, 189) if px[x, y] < 128) > 60]
    assert not rows, "底部仍有大段文字"


def test_minutes_and_email_pages_have_guide_bar(monkeypatch, tmp_path):
    monkeypatch.setattr(minutes_feed, "recent", lambda limit=5: [
        {"time": "2026-12-16 21:44", "nlines": "7", "summary": "讨论了分页交互方案"}])
    img = pages.render_minutes(_Service())
    px = img.load()
    guide = [y for y in range(3, 212) if all(px[x, y] < 128 for x in (10, 11, 12))]
    assert guide, "纪要页缺少条目引导竖线"

    monkeypatch.setattr(mail_feed, "fetch_important", lambda limit=5: (
        [{"from": "A", "subject": "s", "time": "12/01", "unread": True}], None))
    img = pages.render_email(_Service())
    px = img.load()
    guide = [y for y in range(3, 212) if all(px[x, y] < 128 for x in (10, 11, 12))]
    assert guide, "邮件页缺少条目引导竖线"


def test_device_info_version_persisted_to_disk(monkeypatch, tmp_path):
    # 2026-12-17：服务重启后系统页仍要能显示固件版本（内存版登记簿一重启就空）
    from core.notify import device_info
    f = tmp_path / "device_versions.json"
    monkeypatch.setattr(device_info, "_FILE", str(f))
    monkeypatch.setattr(device_info, "VERSIONS", {})
    device_info.set_version("3c:0f:02:fa:85:80", "2.7.6")
    assert f.is_file(), "版本没落盘"
    # 模拟重启：清内存后从磁盘读回
    monkeypatch.setattr(device_info, "VERSIONS", {})
    device_info._load()
    assert device_info.get_version("3c:0f:02:fa:85:80") == "2.7.6"


def test_device_info_online_detection(monkeypatch):
    # 2026-12-17：设备在线判定 = 最近一次拉页在 TTL 内
    from core.notify import device_info
    monkeypatch.setattr(device_info, "SEEN", {}, raising=False)
    monkeypatch.setattr(device_info, "VERSIONS", {}, raising=False)
    device_info.note_seen("192.168.1.6")
    assert device_info.is_online("192.168.1.6") is True
    assert device_info.is_online("192.168.1.99") is False
    # 过期 -> 离线
    monkeypatch.setattr(device_info, "SEEN", {"192.168.1.6": time.time() - 9999})
    assert device_info.is_online("192.168.1.6") is False


def test_system_page_shows_ip_and_firmware(monkeypatch):
    # 2026-12-17：系统页必须真的画出 MAC / 固件 / IP 三行
    from core.notify import device_info
    monkeypatch.setattr(device_info, "VERSIONS",
                        {"3c:0f:02:fa:85:80": {"version": "2.7.6",
                                                 "ip": "192.168.1.6",
                                                 "ts": time.time()}},
                        raising=False)
    monkeypatch.setattr(device_info, "SEEN", {"192.168.1.6": time.time()},
                        raising=False)
    monkeypatch.setattr(pages, "_WX", {"ts": 9e9, "data": {
        "desc": "晴", "temp": "8°"}, "err": None})

    class _Svc(_Service):
        base_url = "http://192.168.1.4:8004"
        started_at = 1000.0

    img = pages.render_system(_Svc())
    px = img.load()

    def ink(x0, x1, y0, y1):
        return sum(1 for x in range(x0, x1) for y in range(y0, y1) if px[x, y] < 128)

    assert ink(34, 200, 44, 60) > 50, "MAC 行没墨（设备信息没取到）"
    assert ink(34, 200, 61, 77) > 20, "固件行没墨"
    assert ink(34, 200, 78, 94) > 20, "IP/在线行没墨"


def test_system_page_config_facts_and_memory(monkeypatch, tmp_path):
    # 2026-12-17 第二轮：系统页去掉时钟/室内温湿度，改为设备内存 + 关键配置项
    from core.notify import device_info
    monkeypatch.setattr(device_info, "VERSIONS",
                        {"3c:0f:02:fa:85:80": {"version": "2.7.6",
                                                 "ip": "192.168.1.6",
                                                 "ts": time.time()}},
                        raising=False)
    monkeypatch.setattr(device_info, "SEEN", {"192.168.1.6": time.time()},
                        raising=False)

    class _Svc(_Service):
        base_url = "http://192.168.1.4:8004"
        started_at = 1000.0
        config = {
            "selected_module": {"LLM": "ResilientLLM", "TTS": "MossNanoTTS",
                                 "ASR": "FunASR", "Intent": "function_call"},
            "LLM": {"ResilientLLM": {"type": "fallback", "primary": "DeepSeekLLM"},
                    "DeepSeekLLM": {"model_name": "deepseek-chat"}},
            "TTS": {"MossNanoTTS": {"voice": "Yuewen"}},
            "ASR": {"FunASR": {"model_dir": "models/SenseVoiceSmall"}},
            "wakeup_words": ["你好小智"],
        }

    facts = dict(pages._cfg_facts(_Svc()))
    assert facts.get("大模型") == "deepseek-chat"
    assert facts.get("音色") == "Yuewen"
    assert facts.get("识别") == "SenseVoiceSmall"
    assert facts.get("唤醒") == "你好小智"

    log = tmp_path / "monitor.log"
    log.write_text("... SystemInfo: free sram: 157431 minimal sram: 42116\n",
                   encoding="utf-8")
    monkeypatch.setattr(pages, "_RLCD_LOG", str(log))
    monkeypatch.setattr(pages, "_MEM", {"ts": 0.0, "free": None, "min": None})
    m = pages.device_mem()
    assert m["free"] == 157431 and m["min"] == 42116

    img = pages.render_system(_Svc())
    px = img.load()
    # 右栏是配置项（在 y 24..150 有墨）
    assert any(px[x, y] < 128 for x in range(205, 395) for y in range(24, 150)), "右栏配置为空"
    # 左栏内存行（y 94..110, x 34..200）有墨
    assert any(px[x, y] < 128 for x in range(34, 200) for y in range(94, 110)), "缺少内存行"


def test_system_page_lists_services_and_config_icon_indent(monkeypatch):
    # 2026-12-17 第三轮：服务下列出 通知/OTA/Web配置/网关；配置标题加图标、配置项缩进
    from core.notify import device_info
    monkeypatch.setattr(device_info, "VERSIONS",
                        {"3c:0f:02:fa:85:80": {"version": "2.7.6",
                                                 "ip": "192.168.1.6",
                                                 "ts": time.time()}},
                        raising=False)
    monkeypatch.setattr(device_info, "SEEN", {"192.168.1.6": time.time()},
                        raising=False)

    class _Svc(_Service):
        base_url = "http://192.168.1.4:8004"
        port = 8004
        started_at = 1000.0
        config = {
            "server": {"http_port": 8003},
            "notify": {"gateway": {"url": "http://127.0.0.1:8007"}},
            "selected_module": {"LLM": "ResilientLLM", "TTS": "MossNanoTTS",
                                 "ASR": "FunASR", "Intent": "function_call"},
            "LLM": {"ResilientLLM": {"type": "fallback", "primary": "DeepSeekLLM"},
                    "DeepSeekLLM": {"model_name": "deepseek-chat"}},
            "TTS": {"MossNanoTTS": {"voice": "Yuewen"}},
            "ASR": {"FunASR": {"model_dir": "models/SenseVoiceSmall"}},
            "wakeup_words": ["你好小智"],
        }

    facts = dict(pages._service_facts(_Svc()))
    assert facts["对话"] == "WS 直连"
    assert facts["通知"] == ":8004"
    assert facts["OTA"] == ":8003/xiaozhi/ota/"
    assert facts["Web配置"] == ":8003/settings 本机"
    # 没配 server.mqtt_gateway（设备已走 WS 直连）时不再列网关
    assert "网关" not in facts

    class _SvcGw(_Svc):
        config = dict(_Svc.config, server=dict(_Svc.config["server"], mqtt_gateway="192.168.1.4:1883"))

    gw_facts = dict(pages._service_facts(_SvcGw()))
    assert gw_facts["对话"] == "MQTT 网关"
    assert gw_facts["网关"] == ":8007"

    img = pages.render_system(_Svc())
    px = img.load()
    # 配置标题前有图标（与「设备」「服务」一致）
    assert any(px[x, y] < 128 for x in range(205, 226) for y in range(20, 42)), \
        "配置标题缺少图标"
    # 配置项缩进：标题下方 x=205..227 这段留空，内容从 229 开始
    assert not any(px[x, y] < 128 for x in range(205, 228) for y in range(44, 150)), \
        "配置项没有缩进"
    # 服务 4 行 + 运行 都在左栏（y 122/137/152/167/182 各有一行墨迹）
    for y in (122, 137, 152, 167, 182):
        assert any(px[x, yy] < 128 for x in range(34, 199) for yy in range(y, y + 14)), \
            "服务信息行缺失 y=%d" % y
