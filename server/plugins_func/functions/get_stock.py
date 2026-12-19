import re
import subprocess
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

GET_STOCK_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_stock",
        "description": (
            "查询股票当前价格和涨跌幅。A股、港股、美股都支持。"
            "用户问某只股票的股价、多少钱、涨还是跌时调用此工具。"
            "参数直接用用户说的股票名，比如'交通银行''中芯国际''英伟达'，不要自己编代码。"
            "返回的是最新成交价，非交易时段返回的是最近一个交易日的收盘价。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "股票名称，例如交通银行、中芯国际、英伟达",
                },
            },
            "required": ["name"],
        },
    },
}

# 名称 -> 腾讯行情代码。只收常见的、会被问到的，查不到就明说没收录，不瞎猜。
STOCK_MAP = {
    # A 股
    "交通银行": "sh601328",
    "招商银行": "sh600036",
    "工商银行": "sh601398",
    "建设银行": "sh601939",
    "农业银行": "sh601288",
    "中国银行": "sh601988",
    "中国平安": "sh601318",
    "贵州茅台": "sh600519",
    "五粮液": "sz000858",
    "中芯国际": "sh688981",
    "寒武纪": "sh688256",
    "中微公司": "sh688012",
    "长鑫科技": "sh688825",
    "海康威视": "sz002415",
    "比亚迪": "sz002594",
    "宁德时代": "sz300750",
    "中国长城": "sz000066",
    "长江电力": "sh600900",
    "申能股份": "sh600642",
    "隆基绿能": "sh601012",
    "京东方": "sz000725",
    # 港股
    "小米": "hk01810",
    "小米集团": "hk01810",
    "智谱": "hk02513",
    "MiniMax": "hk00100",
    "腾讯": "hk00700",
    "阿里健康": "hk00241",
    "美团": "hk03690",
    "中芯国际H": "hk00981",
    # 美股
    "英伟达": "usNVDA",
    "NVDA": "usNVDA",
    "英伟达英伟达": "usNVDA",
    "阿里巴巴": "usBABA",
    "阿里": "usBABA",
    "BABA": "usBABA",
    "京东": "usJD",
    "拼多多": "usPDD",
    "特斯拉": "usTSLA",
    "苹果": "usAAPL",
    "微软": "usMSFT",
    "Microsoft": "usMSFT",
    "谷歌": "usGOOGL",
    "亚马逊": "usAMZN",
    "Circle": "usCRCL",
}

# 指数也能问，顺手带上
INDEX_MAP = {
    "上证指数": "sh000001",
    "上证": "sh000001",
    "深证成指": "sz399001",
    "深证": "sz399001",
    "创业板指": "sz399006",
    "创业板": "sz399006",
    "科创50": "sh000688",
    "科创板": "sh000688",
    "沪深300": "sh000300",
}

CURRENCY = {"sh": "元", "sz": "元", "hk": "港元", "us": "美元"}


def _resolve(name: str):
    """把用户说的名字解析成腾讯代码。支持名称、代码、指数。"""
    raw = (name or "").strip()
    if not raw:
        return None, None

    # 直接给了代码：601328 / sh601328 / 00700 / NVDA
    c = raw.replace(" ", "")
    if re.fullmatch(r"(sh|sz|hk|us)[A-Za-z0-9.]+", c):
        return c, None
    if re.fullmatch(r"\d{6}", c):
        return ("sh" if c[0] in "65" else "sz") + c, None
    if re.fullmatch(r"\d{4,5}", c):
        return "hk" + c.zfill(5), None

    # 名称精确匹配优先，再做包含匹配（"中芯国际的股价" -> 中芯国际）
    # 去掉"的股价""多少钱"之类的尾巴再试
    stripped = re.sub(r"(的)?(股价|价格|行情|涨跌|多少钱|怎么样|股票)$", "", raw)
    for table in (INDEX_MAP, STOCK_MAP):
        if stripped in table:
            return table[stripped], stripped
    # 最后做子串匹配，长的优先，避免"中芯国际"被"中芯国际H"抢走
    for key in sorted(STOCK_MAP, key=len, reverse=True):
        if key in raw:
            return STOCK_MAP[key], key
    return None, None


def _fetch(symbol: str) -> dict:
    """腾讯财经一次一条。curl 走 gbk，不需要 key。"""
    url = f"https://qt.gtimg.cn/q={symbol}"
    r = subprocess.run(
        ["curl", "-s", "--max-time", "10", url, "-H", "User-Agent: Mozilla/5.0"],
        capture_output=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"curl rc={r.returncode}")
    raw = r.stdout.decode("gbk", errors="ignore")
    m = re.search(r'="([^"]+)"', raw)
    if not m:
        raise RuntimeError("行情接口返回为空")
    f = m.group(1).split("~")
    if len(f) < 10:
        raise RuntimeError("行情字段不足")

    def num(i):
        try:
            return float(f[i]) if i < len(f) and f[i] not in ("", "-") else None
        except ValueError:
            return None

    price, prev = num(3), num(4)
    if price is None or prev is None:
        raise RuntimeError("行情数据无效")
    raw_time = f[30] if len(f) > 30 else ""
    digits = re.sub(r"\D", "", raw_time)
    return {
        "name": f[1],
        "code": f[2],
        "price": price,
        "prev_close": prev,
        "change": round(price - prev, 4),
        "change_pct": round((price - prev) / prev * 100, 2) if prev else None,
        "time": digits,
    }


def _fmt(symbol: str, q: dict) -> str:
    # 指数不能说“元”
    unit = "" if symbol in INDEX_MAP.values() else CURRENCY.get(symbol[:2], "")
    pct = q["change_pct"]
    if pct is None:
        direction = "平"
    elif pct > 0:
        direction = f"上涨{pct}%"
    elif pct < 0:
        direction = f"下跌{abs(pct)}%"
    else:
        direction = "持平"
    t = q.get("time") or ""
    when = ""
    if len(t) >= 12:
        # 腾讯行情时间戳是 YYYYMMDDHHMMSS，小时在 [8:10]
        when = f"数据截至{int(t[4:6])}月{int(t[6:8])}日{int(t[8:10])}点。"
    # 这句话是"直接回复"用的成品句，要能被 TTS 直接念出来：
    # 涨跌方向已经包含了绝对变动，"变动 +0.09" 是重复信息，去掉；
    # 时间戳写成中文日期，别让 EdgeTTS 去念 "2026-12-10 15:00"。
    return (
        f"{q['name']}最新价{q['price']}{unit}，{direction}，昨收{q['prev_close']}{unit}。{when}"
    )


@register_function("get_stock", GET_STOCK_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_stock(conn: "ConnectionHandler", name: str = None):
    # 全部走 Action.RESPONSE：下面每一条都是成品句子，走 RESPONSE 直接进 TTS，
    # 不用再让大模型重写一遍（省一轮模型往返 + 一次 TTS）。
    if not name:
        return ActionResponse(Action.RESPONSE, None, "你想问哪只股票？")

    symbol, matched = _resolve(name)
    if not symbol:
        return ActionResponse(
            Action.RESPONSE,
            None,
            f"没有收录'{name}'这只股票。目前支持常见 A 股、港股、美股和大盘指数，"
            f"可以换成股票代码再问，比如 601328。",
        )

    try:
        q = _fetch(symbol)
    except Exception as e:
        logger.bind(tag=TAG).error(f"get_stock 查询失败 symbol={symbol}: {e}")
        return ActionResponse(
            Action.RESPONSE, None, f"行情接口暂时查不到{name}，稍后再试一次。"
        )

    text = _fmt(symbol, q)
    logger.bind(tag=TAG).info(f"get_stock | {name} -> {symbol} | {text}")
    return ActionResponse(Action.RESPONSE, None, text)
