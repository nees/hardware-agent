# -*- coding: utf-8 -*-
"""热词维护 + 运行时配置 + 设置页的回归测试（2026-12-16）。

被测行为：
  1. 热词校验：注释行 / 空白 / 非法字符 / 重复词 全部被拦下
     （sherpa 1.13.8 遇到注释行是**模型整个加载失败**，不是忽略这一行）。
  2. 热词保存：先校验再落盘，出错不写文件；成功时自动备份。
  3. BPE 词表格式校验（1.13.8 上格式错 = exit 139 段错误）。
  4. 运行时配置：优先级 file > env > default；非法值被拒；清回默认。
  5. 设置页 API：本机可写；非法热词/非法配置返回明确错误。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

from core.meeting import hotwords as hw
from core.meeting import runtime_settings as rs


# ── 热词校验 ─────────────────────────────────────────────

def test_comment_line_rejected():
    """sherpa 解析热词时对行首 token 做 stof，遇到 # 直接 ValueError。"""
    words, errors = hw.validate_content("正常词\n# 这是注释\n")
    assert words == ["正常词"]
    assert len(errors) == 1
    assert "注释" in errors[0]


def test_blank_and_illegal_rejected():
    words, errors = hw.validate_content("正常词\n带 空格\n带#号\n")
    assert words == ["正常词"]
    assert len(errors) == 2


def test_duplicate_reported():
    words, errors = hw.validate_content("洋山\n洋山\n")
    assert words == ["洋山"]
    assert len(errors) == 1
    assert "重复" in errors[0]


def test_empty_lines_skipped():
    words, errors = hw.validate_content("洋山\n\n\n岸桥\n")
    assert words == ["洋山", "岸桥"]
    assert errors == []


def test_real_hotwords_file_valid():
    """生产热词文件必须始终合法 —— 坏了模型就加载不了。"""
    st = hw.status()
    assert st["hotwords"]["ok"], st["hotwords"]["errors"]
    assert st["hotwords"]["count"] > 0
    assert st["bpe_vocab"]["ok"], st["bpe_vocab"]["errors"]


# ── 热词保存 ─────────────────────────────────────────────

def test_save_rejects_invalid_without_writing(tmp_path):
    p = str(tmp_path / "hw.txt")
    r = hw.save(["好词", "#坏注释"], path=p)
    assert r["ok"] is False
    assert r["errors"]
    # 文件根本没被创建
    assert not os.path.exists(p)


def test_save_backs_up_and_dedups(tmp_path):
    p = str(tmp_path / "hw.txt")
    with open(p, "w", encoding="utf-8") as f:
        f.write("旧词\n")
    r = hw.save(["新词", "新词", "另一个"], path=p)
    assert r["ok"] is True, r["errors"]
    assert r["count"] == 2
    assert r["backup"] and os.path.isfile(r["backup"])
    with open(p, encoding="utf-8") as f:
        content = f.read()
    assert content.split() == ["新词", "另一个"]
    # 备份里还是旧内容
    with open(r["backup"], encoding="utf-8") as f:
        assert f.read().strip() == "旧词"


# ── BPE 词表 ─────────────────────────────────────────────

def test_bpe_vocab_format_checked(tmp_path):
    p = str(tmp_path / "bpe.txt")
    with open(p, "w", encoding="utf-8") as f:
        f.write("▁a 1.0\n▁b 2.0\n")
    r = hw.validate_bpe_vocab(p)
    assert r["ok"] is True
    assert r["count"] == 2

    with open(p, "w", encoding="utf-8") as f:
        f.write("▁a 1.0\n▁b\n")
    r2 = hw.validate_bpe_vocab(p)
    assert r2["ok"] is False
    assert r2["errors"]


# ── 运行时配置 ───────────────────────────────────────────

@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    p = str(tmp_path / "rt.json")
    monkeypatch.setenv("MEETING_SETTINGS_PATH", p)
    rs._cache["mtime"] = None
    rs._cache["data"] = None
    yield p
    rs._cache["mtime"] = None
    rs._cache["data"] = None


def test_default_when_nothing_set(tmp_settings):
    assert rs.get("partial_asr") == "fun"
    assert rs.source_of("partial_asr") == "default"


def test_file_overrides_env(tmp_settings, monkeypatch):
    monkeypatch.setenv("MEETING_PARTIAL_ASR", "fun")
    r = rs.save({"partial_asr": "sherpa"})
    assert r["ok"] is True
    assert rs.get("partial_asr") == "sherpa"
    assert rs.source_of("partial_asr") == "file"


def test_env_used_when_file_absent(tmp_settings, monkeypatch):
    monkeypatch.setenv("MEETING_PARTIAL_ASR", "sherpa")
    rs._cache["mtime"] = None
    rs._cache["data"] = None
    assert rs.get("partial_asr") == "sherpa"
    assert rs.source_of("partial_asr") == "env"


def test_invalid_value_rejected_and_not_written(tmp_settings):
    r = rs.save({"partial_asr": "bogus"})
    assert r["ok"] is False
    assert not os.path.exists(tmp_settings)


def test_reset_to_default_removes_key(tmp_settings):
    rs.save({"partial_asr": "sherpa"})
    r = rs.save({}, reset_to_default=["partial_asr"])
    assert r["ok"] is True
    assert rs.get("partial_asr") == "fun"
    assert rs.source_of("partial_asr") == "default"


def test_numeric_bounds_enforced(tmp_settings):
    assert rs.save({"silence_ms": 10})["ok"] is False
    assert rs.save({"max_utt_stream": 9999})["ok"] is False
    assert rs.save({"partial_interval": 99})["ok"] is False
    assert rs.save({"silence_ms": 400})["ok"] is True
    assert rs.get_int("silence_ms") == 400


def test_audit_log_written(tmp_settings):
    rs.save({"partial_asr": "sherpa"})
    rs.save({"partial_asr": "sherpa"})  # 再来一次，备份会带序号
    rec = rs.read_audit(10)
    assert len(rec) >= 2
    assert rec[0]["action"] == "settings.save"


# ── 设置页 API ───────────────────────────────────────────

async def test_settings_api_rejects_bad_hotwords(tmp_settings, monkeypatch):
    from aiohttp import web
    from core.meeting.settings_view import SettingsView

    monkeypatch.setenv("MEETING_SETTINGS_PATH", tmp_settings)
    rs._cache["mtime"] = None
    rs._cache["data"] = None

    v = SettingsView()
    app = web.Application()
    app.add_routes([
        web.get("/settings", v.handle_index),
        web.get("/settings/api", v.handle_api),
        web.post("/settings/api", v.handle_api),
    ])
    from aiohttp.test_utils import TestClient, TestServer
    async with TestClient(TestServer(app)) as c:
        r = await c.post("/settings/api",
                         json={"action": "hotwords", "words": ["好", "#坏"]})
        j = await r.json()
        assert j["ok"] is False
        assert j["errors"]

        r = await c.post("/settings/api",
                         json={"action": "settings",
                               "changes": {"partial_asr": "nope"}})
        j = await r.json()
        assert j["ok"] is False
        assert j["errors"]

        r = await c.get("/settings")
        body = await r.text()
        assert r.status == 200
        assert "会议设置" in body


async def test_settings_api_status_shape(tmp_settings, monkeypatch):
    from aiohttp import web
    from core.meeting.settings_view import SettingsView

    monkeypatch.setenv("MEETING_SETTINGS_PATH", tmp_settings)
    rs._cache["mtime"] = None
    rs._cache["data"] = None

    v = SettingsView()
    app = web.Application()
    app.add_routes([web.get("/settings/api", v.handle_api)])
    from aiohttp.test_utils import TestClient, TestServer
    async with TestClient(TestServer(app)) as c:
        r = await c.get("/settings/api")
        j = await r.json()
        assert "settings" in j
        assert "hotwords" in j
        assert "audit" in j
        assert j["settings"]["partial_asr"]["source"] in ("file", "env",
                                                           "default")


# ── TTS 引擎开关（Web 配置项，2026-12-16 加） ─────────────

def test_tts_engine_runtime_setting(tmp_settings):
    assert rs.get("tts_engine") == "config"
    assert rs.save({"tts_engine": "bogus"})["ok"] is False
    assert rs.save({"tts_engine": "kokoro"})["ok"] is True
    assert rs.get("tts_engine") == "kokoro"
    assert rs.save({"tts_kokoro_sid": 999})["ok"] is False
    assert rs.save({"tts_kokoro_sid": 47})["ok"] is True
    assert rs.get_int("tts_kokoro_sid") == 47


def test_settings_page_shows_tts_engine(tmp_settings):
    from core.meeting.settings_view import SettingsView

    v = SettingsView()
    page = v._page(v._status(), "")
    assert "TTS 引擎" in page
    assert "Kokoro 音色编号" in page
    assert "data-key='tts_engine'" in page


def test_initialize_tts_obeys_runtime_engine(tmp_settings, monkeypatch):
    from core.utils import modules_initialize as mi
    rs.save({"tts_engine": "kokoro", "tts_kokoro_sid": 47})
    captured = {}

    def fake_create_instance(class_name, cfg, delete_audio):
        captured["class_name"] = class_name
        captured["cfg"] = cfg
        return object()

    monkeypatch.setattr(mi.tts, "create_instance", fake_create_instance)
    cfg = {
        "selected_module": {"TTS": "EdgeTTS"},
        "TTS": {"EdgeTTS": {"type": "edge"},
                "KokoroLocalTTS": {"type": "kokoro_local", "sid": 3}},
    }
    mi.initialize_tts(cfg)
    assert captured["class_name"] == "kokoro_local"
    assert captured["cfg"]["sid"] == 47


def test_moss_voice_runtime_setting(tmp_settings):
    assert rs.get("tts_moss_voice") == "Yuewen"
    assert rs.save({"tts_moss_voice": "bogus"})["ok"] is False
    assert rs.save({"tts_engine": "moss"})["ok"] is True
    assert rs.save({"tts_moss_voice": "Xiaoyu"})["ok"] is True
    assert rs.get("tts_engine") == "moss"
    assert rs.get("tts_moss_voice") == "Xiaoyu"
    # 6 个内置音色都可选
    for v in rs.MOSS_TTS_VOICES:
        assert rs.save({"tts_moss_voice": v})["ok"] is True


def test_settings_page_shows_moss_voice(tmp_settings):
    from core.meeting.settings_view import SettingsView

    v = SettingsView()
    page = v._page(v._status(), "")
    assert "tts_moss_voice" in page
    assert "Yuewen" in page and "Lingyu" in page
    assert "moss 本地 MOSS-TTS-Nano" in page


def test_initialize_tts_obeys_moss_engine(tmp_settings, monkeypatch):
    from core.utils import modules_initialize as mi
    rs.save({"tts_engine": "moss", "tts_moss_voice": "Xiaoyu"})
    captured = {}

    def fake_create_instance(class_name, cfg, delete_audio):
        captured["class_name"] = class_name
        captured["cfg"] = cfg
        return object()

    monkeypatch.setattr(mi.tts, "create_instance", fake_create_instance)
    cfg = {
        "selected_module": {"TTS": "KokoroLocalTTS"},
        "TTS": {"KokoroLocalTTS": {"type": "kokoro_local", "sid": 3},
                "MossNanoTTS": {"type": "moss_nano_local", "voice": "Yuewen"}},
    }
    mi.initialize_tts(cfg)
    assert captured["class_name"] == "moss_nano_local"
    assert captured["cfg"]["voice"] == "Xiaoyu"
