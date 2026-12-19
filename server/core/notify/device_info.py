"""设备信息登记簿。

固件版本由 OTA 侧写入（设备连上来时会带上自己的版本号），系统页读取。
其它页不要依赖这里 —— 拿不到就显示"--"。

两件事必须落盘（data/device_versions.json）：
1. 固件版本。notify 服务重启后设备不会立刻再发一次 OTA 请求
   （OTA 只在设备开机时检查），内存版登记簿一重启就空，系统页的
   "固件 xxx" 会退回 "--"。
2. 设备 IP。系统页的 MAC / IP / 在线状态全都靠它。

为什么不能用 core.notify.registry：
registry 记的是 **WebSocket 连接**，而设备走的是 MQTT；
填表的 websocket_server 在 MQTT 网关进程里，跟跑 8004 通知服务的
Python 进程不是同一个 —— registry.device_ids() 在通知服务里恒为空，
系统页会一直显示"设备未连接"。

所以这里改成从设备自己的 HTTP 流量反推：
- 设备每 60s 拉一次 page-<key>.bin → 通知服务在 do_GET 里记一次
  客户端 IP（note_seen）。
- 设备开机时发 OTA 请求 → OTA handler 记下 MAC ↔ IP 的对应关系。
两者结合就能还原"谁在线、IP 是多少、固件多少"。
"""
import json
import os
import threading
import time

# device_id -> {"version": str, "ip": str, "ts": float}
VERSIONS = {}

# 客户端 IP -> 最后一次见到的时间
SEEN = {}

_LOCK = threading.Lock()

# 超过这个时间没再见到，就算离线
ONLINE_TTL = 180.0

_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "device_versions.json")


def _load() -> None:
    try:
        with open(_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, dict) and v.get("version"):
                    VERSIONS[k] = {"version": str(v["version"]),
                                   "ip": str(v.get("ip") or ""),
                                   "model": str(v.get("model") or ""),
                                   "ts": float(v.get("ts") or 0)}
    except Exception:
        pass


def _save() -> None:
    try:
        os.makedirs(os.path.dirname(_FILE), exist_ok=True)
        tmp = f"{_FILE}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(VERSIONS, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _FILE)
    except Exception:
        pass


_load()


def set_version(device_id: str, version: str, ip: str = "",
                model: str = "") -> None:
    if not device_id or not version:
        return
    with _LOCK:
        old = VERSIONS.get(device_id) or {}
        VERSIONS[device_id] = {
            "version": str(version),
            "ip": str(ip or old.get("ip") or ""),
            "model": str(model or old.get("model") or ""),
            "ts": time.time(),
        }
        _save()


def get_version(device_id: str) -> str:
    return (VERSIONS.get(device_id) or {}).get("version") or ""


def note_seen(ip: str) -> None:
    """记一次设备请求（来自哪个 IP）。

    设备拉页的请求不带 MAC，但只有一台设备时可以直接认领：
    把最近见过的 IP 绑回那唯一一台。多台设备时不猜，等 OTA 请求来认。
    """
    if not ip:
        return
    with _LOCK:
        SEEN[ip] = time.time()
        if len(VERSIONS) == 1:
            did, v = next(iter(VERSIONS.items()))
            if not v.get("ip"):
                v["ip"] = ip
                _save()


def last_seen(ip: str) -> float:
    return float(SEEN.get(ip) or 0.0)


def is_online(ip: str, now: float | None = None) -> bool:
    if not ip:
        return False
    t = SEEN.get(ip) or 0.0
    if not t:
        # 没在本进程见过，但登记簿里的 ts 是 OTA 请求时间 —— 也算个弱信号
        for v in VERSIONS.values():
            if v.get("ip") == ip:
                t = float(v.get("ts") or 0.0)
                break
    if not t:
        return False
    return (now if now is not None else time.time()) - t <= ONLINE_TTL


def device_list() -> list[dict]:
    """按"最近活动"排序列出已知设备。

    返回 [{"device_id", "version", "ip", "ts", "online"}]
    """
    now = time.time()
    out = []
    for did, v in VERSIONS.items():
        ip = v.get("ip") or ""
        ts = max(float(v.get("ts") or 0.0), last_seen(ip))
        out.append({
            "device_id": did,
            "version": v.get("version") or "",
            "model": v.get("model") or "",
            "ip": ip,
            "ts": ts,
            "online": is_online(ip, now) if ip else False,
        })
    out.sort(key=lambda d: d["ts"], reverse=True)
    return out


def best_device() -> dict | None:
    """在线优先、其次最近活动的那台设备。"""
    devs = device_list()
    if not devs:
        return None
    for d in devs:
        if d["online"]:
            return d
    return devs[0]
