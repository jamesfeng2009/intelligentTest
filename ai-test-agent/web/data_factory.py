"""数据工厂 —— 纯函数工具库（不依赖 DB / FastAPI，可离线单测）。

能力：
1. 分类工具函数：编码解码 / 随机数据 / 加密 / 时间日期 / JSON / 文本；
2. REGISTRY 统一登记（name -> {fn, category, description, signature, example}）；
3. resolve_refs(text, vars)：统一解析 ${xxx}（变量池优先）与 ${func(args)}（工厂函数）；
4. run_custom(expr, context)：自定义 Python 表达式，走 AST 白名单（复用 api_flow.safe_eval）。

纯函数约束：本模块不 import web.db / web.models，DB 收敛在 router 层。
"""
from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json as _json
import random
import re
import string
import time
import uuid as _uuid
from datetime import datetime, timedelta
from typing import Any, Callable
from urllib.parse import quote, unquote

# 复用四期 api_flow 的最小 JSONPath 实现（标准库，无第三方依赖）
from agents.api_flow import json_path_first


class DataFactoryError(Exception):
    """结构化错误：哪个函数不存在 / 参数错 / 解析失败。

    .func  触发错误的函数或引用名（可为空）
    .reason 人类可读原因
    """

    def __init__(self, reason: str, func: str = ""):
        super().__init__(f"[{func}] {reason}" if func else reason)
        self.func = func
        self.reason = reason


# ----------------------------- 通用随机数据池 -----------------------------

_SURNAMES = list("王李张刘陈杨赵黄周吴徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董潘袁蔡蒋余杜")
_GIVEN_M = list("伟强磊军勇杰涛斌刚平辉鹏华飞鑫波斌宇浩凯健俊杰云学仁义礼智信建国志立仁")
_GIVEN_F = list("芳娟敏静秀丽艳娜秀英慧巧美玉兰凤洁琳素云莲真环雪荣爱妹霞香月莺媛婷")
_FIRST_EN = ["James", "Mary", "John", "Patricia", "Robert", "Jennifer", "Michael", "Linda",
             "David", "Elizabeth", "William", "Susan", "Richard", "Jessica", "Thomas", "Sarah"]
_LAST_EN = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis",
            "Rodriguez", "Martinez", "Hernandez", "Lopez", "Gonzalez", "Wilson", "Anderson"]
_DOMAINS = ["example.com", "test.com", "demo.org", "mail.cn", "sample.io"]
_TOP = [".com", ".cn", ".net", ".org", ".io"]
_PROVINCES = ["北京市", "上海市", "广东省", "浙江省", "江苏省", "四川省", "湖北省", "山东省"]
_CITIES = ["朝阳区", "海淀区", "浦东新区", "天河区", "西湖区", "鼓楼区", "锦江区", "历下区"]
_STREETS = ["人民路", "解放大道", "建国路", "中山路", "和平街", "科技大道", "滨江路", "文化路"]
_COMPANY_WORDS = ["华云", "博创", "星辰", "蓝海", "智联", "天工", "锐思", "极光"]
_COMPANY_SUF = ["科技有限公司", "信息技术有限公司", "网络科技有限公司", "软件股份有限公司", "数据服务有限公司"]


def _rand_int(a: int, b: int) -> int:
    return random.randint(a, b)


# ============================== 编码解码 ==============================

def base64_encode(text: str) -> str:
    """Base64 编码（UTF-8 文本 -> Base64 字符串）。"""
    return base64.b64encode(str(text).encode("utf-8")).decode("ascii")


def base64_decode(text: str) -> str:
    """Base64 解码（Base64 字符串 -> UTF-8 文本）。"""
    try:
        return base64.b64decode(str(text).strip().encode("ascii"), validate=True).decode("utf-8")
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"base64 解码失败: {e}", "base64_decode") from e


def url_encode(text: str) -> str:
    """URL 编码（application/x-www-form-urlencoded）。"""
    return quote(str(text), safe="")


def url_decode(text: str) -> str:
    """URL 解码。"""
    return unquote(str(text))


def hex_encode(text: str) -> str:
    """UTF-8 文本 -> 十六进制字符串。"""
    return str(text).encode("utf-8").hex()


def hex_decode(text: str) -> str:
    """十六进制字符串 -> UTF-8 文本。"""
    try:
        return bytes.fromhex(str(text).strip().replace(" ", "")).decode("utf-8")
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"hex 解码失败: {e}", "hex_decode") from e


def unicode_escape(text: str) -> str:
    """中文/特殊字符 -> \\uXXXX 转义形式。"""
    return str(text).encode("unicode_escape").decode("ascii")


def unicode_unescape(text: str) -> str:
    """\\uXXXX 转义形式 -> 原文。"""
    return str(text).encode("ascii", "ignore").decode("unicode_escape")


# ============================== 随机数据 ==============================

def random_chinese_name() -> str:
    """随机中文名（姓 + 男/女名）。"""
    name = random.choice(_SURNAMES)
    name += random.choice(_GIVEN_M if random.random() < 0.5 else _GIVEN_F)
    if random.random() < 0.5:
        name += random.choice(_GIVEN_M + _GIVEN_F)
    return name


def random_english_name() -> str:
    """随机英文名（First Last）。"""
    return f"{random.choice(_FIRST_EN)} {random.choice(_LAST_EN)}"


def random_phone() -> str:
    """随机中国大陆手机号：1[3-9] + 9 位数字，共 11 位。"""
    return "1" + str(random.randint(3, 9)) + "".join(str(random.randint(0, 9)) for _ in range(9))


def random_email() -> str:
    """随机邮箱（local@domain）。"""
    local = "u" + "".join(random.choices(string.ascii_lowercase + string.digits, k=random.randint(5, 9)))
    return f"{local}@{random.choice(_DOMAINS)}"


# GB11643 加权因子与校验码映射
_ID_WEIGHTS = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
_ID_CODES = ["1", "0", "X", "9", "8", "7", "6", "5", "4", "3", "2"]


def id_card_check_digit(d17: str) -> str:
    """由前 17 位计算 GB11643 校验码。"""
    if len(d17) != 17 or not d17.isdigit():
        raise DataFactoryError("前 17 位必须为纯数字", "id_card_check_digit")
    total = sum(int(d17[i]) * _ID_WEIGHTS[i] for i in range(17))
    return _ID_CODES[total % 11]


def is_valid_id_card(idno: str) -> bool:
    """校验 18 位身份证号是否合法（长度 + 校验位）。"""
    idno = str(idno).strip().upper()
    if len(idno) != 18:
        return False
    if not (idno[:17].isdigit()):
        return False
    return id_card_check_digit(idno[:17]) == idno[17]


def random_id_card() -> str:
    """随机合法 18 位身份证号（GB11643 校验位正确）。"""
    region = random.choice(["110101", "310101", "440103", "330106", "510104"])
    year = random.randint(1960, 2002)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    seq = random.randint(0, 999)
    d17 = f"{region}{year}{month:02d}{day:02d}{seq:03d}"
    return d17 + id_card_check_digit(d17)


def _luhn_check(num: str) -> bool:
    digits = [int(c) for c in str(num)]
    odd_sum = sum(digits[-1::-2])
    even_sum = sum(sum(divmod(d * 2, 10)) for d in digits[-2::-2])
    return (odd_sum + even_sum) % 10 == 0


def is_valid_bank_card(num: str) -> bool:
    """Luhn 校验（银行卡号合法性）。"""
    s = str(num).strip().replace(" ", "")
    if not s.isdigit() or len(s) < 12:
        return False
    return _luhn_check(s)


def random_bank_card() -> str:
    """随机合法银行卡号（16-19 位，Luhn 通过）。"""
    iin = random.choice(["622202", "622588", "436742", "621700", "510510"])  # 6 位发卡行标识
    total_len = random.randint(16, 19)
    body = iin + "".join(str(random.randint(0, 9)) for _ in range(total_len - 1 - len(iin)))
    # body 为前 total_len-1 位，补一位校验位使 Luhn 通过
    for check in range(10):
        candidate = body + str(check)
        if _luhn_check(candidate):
            return candidate
    return body + "0"  # 理论不会到这


def random_uuid4() -> str:
    """随机 UUID v4。"""
    return str(_uuid.uuid4())


def random_string(length: int = 8) -> str:
    """随机字符串（小写字母+数字）。"""
    n = int(length)
    if n <= 0:
        return ""
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=n))


def random_int(min_value: int = 0, max_value: int = 100) -> int:
    """随机整数 [min, max]。"""
    lo, hi = int(min_value), int(max_value)
    if lo > hi:
        lo, hi = hi, lo
    return random.randint(lo, hi)


def random_float(min_value: float = 0.0, max_value: float = 1.0, decimals: int = 2) -> float:
    """随机浮点 [min, max]，保留 decimals 位小数。"""
    lo, hi = float(min_value), float(max_value)
    if lo > hi:
        lo, hi = hi, lo
    return round(random.uniform(lo, hi), int(decimals))


def random_ipv4() -> str:
    """随机公网风格 IPv4（首段避开 0/127/255）。"""
    return f"{random.randint(1,223)}.{random.randint(0,255)}.{random.randint(0,255)}.{random.randint(1,254)}"


def random_url() -> str:
    """随机 URL。"""
    scheme = random.choice(["https", "http"])
    host = "".join(random.choices(string.ascii_lowercase, k=random.randint(4, 9)))
    return f"{scheme}://{host}{random.choice(_TOP)}/{random_string(5)}"


def random_address() -> str:
    """随机中国地址（省/市/街道/门牌）。"""
    return f"{random.choice(_PROVINCES)}{random.choice(_CITIES)}{random.choice(_STREETS)}{random.randint(1,200)}号"


def random_company() -> str:
    """随机公司名。"""
    return f"{random.choice(_COMPANY_WORDS)}{random.choice(_COMPANY_SUF)}"


# ============================== 加密 ==============================

def md5_hex(text: str) -> str:
    """MD5 十六进制摘要。"""
    return hashlib.md5(str(text).encode("utf-8")).hexdigest()


def sha1_hex(text: str) -> str:
    """SHA1 十六进制摘要。"""
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()


def sha256_hex(text: str) -> str:
    """SHA256 十六进制摘要。"""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def hmac_sha256(key: str, msg: str) -> str:
    """HMAC-SHA256（key + msg），十六进制输出。"""
    return hmac.new(str(key).encode("utf-8"), str(msg).encode("utf-8"), hashlib.sha256).hexdigest()


def aes_encrypt(text: str, key: str) -> str:
    """AES 加解密骨架：优先 pycryptodome；未安装时抛结构化提示（不引入硬依赖）。"""
    try:
        from Crypto.Cipher import AES  # type: ignore
        from Crypto.Util.Padding import pad  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(
            "AES 骨架未启用：请 pip install pycryptodome 后使用（标准库无 AES）",
            "aes_encrypt",
        ) from e
    # key 取前 32 字节（AES-256），IV 用固定派生（演示骨架，生产请改用随机 IV 并随密文传输）
    key_bytes = hashlib.sha256(str(key).encode("utf-8")).digest()
    iv = hashlib.md5(str(key).encode("utf-8")).digest()[:16]
    cipher = AES.new(key_bytes, AES.MODE_CBC, iv)
    ct = cipher.encrypt(pad(str(text).encode("utf-8"), AES.block_size))
    return base64.b64encode(ct).decode("ascii")


def aes_decrypt(token: str, key: str) -> str:
    """AES 解密骨架（与 aes_encrypt 对应）。"""
    try:
        from Crypto.Cipher import AES  # type: ignore
        from Crypto.Util.Padding import unpad  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(
            "AES 骨架未启用：请 pip install pycryptodome 后使用（标准库无 AES）",
            "aes_decrypt",
        ) from e
    key_bytes = hashlib.sha256(str(key).encode("utf-8")).digest()
    iv = hashlib.md5(str(key).encode("utf-8")).digest()[:16]
    cipher = AES.new(key_bytes, AES.MODE_CBC, iv)
    pt = unpad(cipher.decrypt(base64.b64decode(str(token).strip())), AES.block_size)
    return pt.decode("utf-8")


# ============================== 时间日期 ==============================

def now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """当前时间，默认 YYYY-MM-DD HH:MM:SS。"""
    return datetime.now().strftime(fmt)


# 别名：注册表用名 now，模块暴露同名
now = now_str


def timestamp() -> int:
    """当前 Unix 秒级时间戳。"""
    return int(time.time())


def offset_minutes(n: int = 0, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """当前时间偏移 n 分钟（可为负），按 fmt 格式化。"""
    return (datetime.now() + timedelta(minutes=int(n))).strftime(fmt)


def format_ts(ts: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """秒级时间戳 -> 格式化时间。"""
    return datetime.fromtimestamp(int(ts)).strftime(fmt)


def _cron_field_match(value: int, field: str) -> bool:
    """单个 cron 字段匹配：支持 * / a-b / a,b,c / */n / a-b/n。"""
    field = field.strip()
    if field == "*":
        return True
    # 步进 */n 或 a-b/n
    if "/" in field:
        base, step = field.split("/", 1)
        step_n = int(step)
        if base == "*":
            return value % step_n == 0
        if "-" in base:
            lo, hi = base.split("-", 1)
            return int(lo) <= value <= int(hi) and (value - int(lo)) % step_n == 0
        return value % step_n == 0
    if "," in field:
        return any(_cron_field_match(value, part) for part in field.split(","))
    if "-" in field:
        lo, hi = field.split("-", 1)
        return int(lo) <= value <= int(hi)
    return value == int(field)


def cron_next(expr: str, now: datetime | None = None) -> str:
    """简单 5 字段 cron 下次触发时间（分 时 日 月 周）。

    支持 *、列表、区间、步进；不支持复杂 L/W 语法。最多向前搜索 366 天。
    周字段：0-6（0=周日）。
    """
    parts = str(expr).split()
    if len(parts) != 5:
        raise DataFactoryError("cron 需 5 字段：分 时 日 月 周", "cron_next")
    minute, hour, dom, month, dow = parts
    cur = (now or datetime.now()).replace(second=0, microsecond=0)
    horizon = cur + timedelta(days=366)
    # 逐分钟步进（演示用；生产高频场景可优化为按月/按日跳转）
    step = timedelta(minutes=1)
    while cur < horizon:
        cur += step
        if (_cron_field_match(cur.month, month)
                and _cron_field_match(cur.hour, hour)
                and _cron_field_match(cur.minute, minute)
                and _cron_field_match(cur.day, dom)
                and _cron_field_match(cur.weekday() + 1 if cur.weekday() != 6 else 0, dow)):
            # weekday(): Mon=0..Sun=6；cron 约定 Sun=0。映射：Mon=1..Sat=6, Sun=0
            return cur.strftime("%Y-%m-%d %H:%M")
    raise DataFactoryError("366 天内未找到触发时间", "cron_next")


# ============================== JSON ==============================

def json_pretty(text: str) -> str:
    """JSON 美化（2 空格缩进，中文不转义）。"""
    try:
        obj = _json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"JSON 解析失败: {e}", "json_pretty") from e
    return _json.dumps(obj, ensure_ascii=False, indent=2)


def json_compact(text: str) -> str:
    """JSON 压缩（去空白）。"""
    try:
        obj = _json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"JSON 解析失败: {e}", "json_compact") from e
    return _json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def json_path_extract(text: str, path: str) -> str:
    """JSONPath 提取（复用 api_flow 最小实现）。返回 JSON 字符串。"""
    try:
        obj = _json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"JSON 解析失败: {e}", "json_path_extract") from e
    val = json_path_first(obj, path, None)
    return _json.dumps(val, ensure_ascii=False)


# ============================== 文本 ==============================

def regex_extract(text: str, pattern: str, group: int = 0) -> str:
    """正则提取首个匹配组（group 默认 0=整体）。无匹配返回空串。"""
    try:
        m = re.search(pattern, str(text))
    except re.error as e:
        raise DataFactoryError(f"正则语法错误: {e}", "regex_extract") from e
    if not m:
        return ""
    try:
        return m.group(int(group))
    except IndexError:
        return m.group(0)


def regex_replace(text: str, pattern: str, repl: str = "") -> str:
    """正则替换。"""
    try:
        return re.sub(pattern, repl, str(text))
    except re.error as e:
        raise DataFactoryError(f"正则语法错误: {e}", "regex_replace") from e


def upper(text: str) -> str:
    return str(text).upper()


def lower(text: str) -> str:
    return str(text).lower()


def pad_left(text: str, width: int = 4, char: str = "0") -> str:
    """左补齐（默认补零）。"""
    c = str(char)[0] if char else "0"
    return str(text).rjust(int(width), c)


def pad_right(text: str, width: int = 4, char: str = " ") -> str:
    """右补齐（默认补空格）。"""
    c = str(char)[0] if char else " "
    return str(text).ljust(int(width), c)


# ============================== 注册表 ==============================

def _reg(category: str, fn: Callable, description: str, signature: str, example: str) -> dict:
    return {"fn": fn, "category": category, "description": description,
            "signature": signature, "example": example}


REGISTRY: dict[str, dict] = {
    # 编码解码
    "base64_encode": _reg("编码解码", base64_encode, "Base64 编码", "base64_encode(text)", "${base64_encode('hello')}"),
    "base64_decode": _reg("编码解码", base64_decode, "Base64 解码", "base64_decode(text)", "${base64_decode('aGVsbG8=')}"),
    "url_encode": _reg("编码解码", url_encode, "URL 编码", "url_encode(text)", "${url_encode('a b&c')}"),
    "url_decode": _reg("编码解码", url_decode, "URL 解码", "url_encode(text)", "${url_decode('a%20b')}"),
    "hex_encode": _reg("编码解码", hex_encode, "文本 -> 十六进制", "hex_encode(text)", "${hex_encode('hi')}"),
    "hex_decode": _reg("编码解码", hex_decode, "十六进制 -> 文本", "hex_decode(text)", "${hex_decode('6869')}"),
    "unicode_escape": _reg("编码解码", unicode_escape, "中文 -> \\uXXXX 转义", "unicode_escape(text)", "${unicode_escape('你好')}"),
    "unicode_unescape": _reg("编码解码", unicode_unescape, "\\uXXXX 转义 -> 原文", "unicode_unescape(text)", "${unicode_unescape('\\u4f60\\u597d')}"),
    # 随机
    "random_chinese_name": _reg("随机数据", random_chinese_name, "随机中文名", "random_chinese_name()", "${random_chinese_name()}"),
    "random_english_name": _reg("随机数据", random_english_name, "随机英文名", "random_english_name()", "${random_english_name()}"),
    "random_phone": _reg("随机数据", random_phone, "随机手机号 1[3-9]xxxx", "random_phone()", "${random_phone()}"),
    "random_email": _reg("随机数据", random_email, "随机邮箱", "random_email()", "${random_email()}"),
    "random_id_card": _reg("随机数据", random_id_card, "随机合法身份证(GB11643)", "random_id_card()", "${random_id_card()}"),
    "random_bank_card": _reg("随机数据", random_bank_card, "随机合法银行卡(Luhn)", "random_bank_card()", "${random_bank_card()}"),
    "random_uuid4": _reg("随机数据", random_uuid4, "随机 UUID v4", "random_uuid4()", "${random_uuid4()}"),
    "random_string": _reg("随机数据", random_string, "随机字符串", "random_string(length=8)", "${random_string(10)}"),
    "random_int": _reg("随机数据", random_int, "随机整数", "random_int(min, max)", "${random_int(1, 100)}"),
    "random_float": _reg("随机数据", random_float, "随机浮点", "random_float(min, max, decimals=2)", "${random_float(0, 1, 4)}"),
    "random_ipv4": _reg("随机数据", random_ipv4, "随机 IPv4", "random_ipv4()", "${random_ipv4()}"),
    "random_url": _reg("随机数据", random_url, "随机 URL", "random_url()", "${random_url()}"),
    "random_address": _reg("随机数据", random_address, "随机地址", "random_address()", "${random_address()}"),
    "random_company": _reg("随机数据", random_company, "随机公司名", "random_company()", "${random_company()}"),
    # 加密
    "md5": _reg("加密摘要", md5_hex, "MD5 摘要", "md5(text)", "${md5('abc')}"),
    "sha1": _reg("加密摘要", sha1_hex, "SHA1 摘要", "sha1(text)", "${sha1('abc')}"),
    "sha256": _reg("加密摘要", sha256_hex, "SHA256 摘要", "sha256(text)", "${sha256('abc')}"),
    "hmac_sha256": _reg("加密摘要", hmac_sha256, "HMAC-SHA256", "hmac_sha256(key, msg)", "${hmac_sha256('k','m')}"),
    "aes_encrypt": _reg("加密摘要", aes_encrypt, "AES 加密(需 pycryptodome)", "aes_encrypt(text, key)", "${aes_encrypt('data','key')}"),
    "aes_decrypt": _reg("加密摘要", aes_decrypt, "AES 解密(需 pycryptodome)", "aes_decrypt(token, key)", "${aes_decrypt('...','key')}"),
    # 时间
    "now": _reg("时间日期", now_str, "当前时间", "now(fmt?)", "${now()}"),
    "timestamp": _reg("时间日期", timestamp, "当前时间戳", "timestamp()", "${timestamp()}"),
    "offset_minutes": _reg("时间日期", offset_minutes, "当前时间偏移 N 分钟", "offset_minutes(n, fmt?)", "${offset_minutes(-30)}"),
    "format_ts": _reg("时间日期", format_ts, "时间戳格式化", "format_ts(ts, fmt?)", "${format_ts(1700000000)}"),
    "cron_next": _reg("时间日期", cron_next, "cron 下次触发(5字段)", "cron_next(expr)", "${cron_next('*/5 * * * *')}"),
    # JSON
    "json_pretty": _reg("JSON", json_pretty, "JSON 美化", "json_pretty(text)", "${json_pretty('{\"a\":1}')}"),
    "json_compact": _reg("JSON", json_compact, "JSON 压缩", "json_compact(text)", "${json_compact('{ \"a\" : 1 }')}"),
    "json_path_extract": _reg("JSON", json_path_extract, "JSONPath 提取", "json_path_extract(text, path)", "${json_path_extract('{\"a\":{\"b\":1}}','$.a.b')}"),
    # 文本
    "regex_extract": _reg("文本", regex_extract, "正则提取", "regex_extract(text, pattern, group=0)", "${regex_extract('x123','(\\d+)')}"),
    "regex_replace": _reg("文本", regex_replace, "正则替换", "regex_replace(text, pattern, repl)", "${regex_replace('a1b','\\d','9')}"),
    "upper": _reg("文本", upper, "转大写", "upper(text)", "${upper('abc')}"),
    "lower": _reg("文本", lower, "转小写", "lower(text)", "${lower('ABC')}"),
    "pad_left": _reg("文本", pad_left, "左补齐", "pad_left(text, width=4, char='0')", "${pad_left(7,4,'0')}"),
    "pad_right": _reg("文本", pad_right, "右补齐", "pad_right(text, width=4, char=' ')", "${pad_right('ab',4,'_')}"),
}

CATEGORIES: list[str] = ["编码解码", "随机数据", "加密摘要", "时间日期", "JSON", "文本"]


def call_func(name: str, args: list | tuple = ()) -> Any:
    """按名称调用注册函数，args 为位置参数。未注册/参数错 -> DataFactoryError。"""
    entry = REGISTRY.get(name)
    if entry is None:
        raise DataFactoryError(f"函数不存在: {name}", name)
    try:
        return entry["fn"](*args)
    except DataFactoryError:
        raise
    except TypeError as e:
        raise DataFactoryError(f"参数错误（签名 {entry['signature']}）: {e}", name) from e
    except Exception as e:  # noqa: BLE001
        raise DataFactoryError(f"执行失败: {e}", name) from e


# ============================== ${} 引用解析 ==============================

# 匹配 ${ ... }（内部不含 }）
_REF_RE = re.compile(r"\$\{([^{}]+)\}")


def _parse_ref(inner: str) -> tuple[str, Any]:
    """解析 ${...} 内部表达式。

    返回 ("var", name) 或 ("call", (func_name, args_tuple))。
    语法不合法 -> DataFactoryError。
    """
    expr = inner.strip()
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise DataFactoryError(f"引用语法错误: {e}", expr) from e
    body = tree.body
    # 裸标识符 -> 变量
    if isinstance(body, ast.Name):
        return ("var", body.id)
    # 函数调用 name(args)
    if isinstance(body, ast.Call) and isinstance(body.func, ast.Name):
        fname = body.func.id
        # 仅允许位置实参为字面量（字符串/数字/布尔/None），禁止嵌套调用/属性/推导
        args: list[Any] = []
        for a in body.args:
            try:
                args.append(ast.literal_eval(a))
            except (ValueError, SyntaxError) as e:
                raise DataFactoryError(
                    f"参数必须是字面量常量（函数 {fname}）", fname) from e
        if body.keywords:
            raise DataFactoryError(f"暂不支持关键字参数（函数 {fname}）", fname)
        return ("call", (fname, tuple(args)))
    raise DataFactoryError(f"不支持的引用形式: ${{{inner}}}")


def resolve_refs(text: Any, vars: dict | None = None) -> Any:
    """递归解析文本/结构中的 ${xxx} 与 ${func(args)}。

    - ${var}：优先查变量池 vars，未命中则原样保留；
    - ${func(args)}：调用数据工厂注册函数，args 仅允许字面量；
    - 解析失败抛 DataFactoryError（结构化：哪个函数/原因），不静默吞。
    dict/list 递归，str 替换，其余原样。
    """
    pool = vars or {}
    if isinstance(text, str):
        def _sub(m: re.Match) -> str:
            inner = m.group(1)
            kind, payload = _parse_ref(inner)
            if kind == "var":
                if payload in pool:
                    v = pool[payload]
                    if isinstance(v, (dict, list)):
                        return _json.dumps(v, ensure_ascii=False)
                    return str(v)
                return m.group(0)  # 变量未命中，保留原样
            # call
            fname, args = payload
            result = call_func(fname, list(args))
            if isinstance(result, (dict, list)):
                return _json.dumps(result, ensure_ascii=False)
            return str(result)
        return _REF_RE.sub(_sub, text)
    if isinstance(text, dict):
        return {k: resolve_refs(v, pool) for k, v in text.items()}
    if isinstance(text, list):
        return [resolve_refs(v, pool) for v in text]
    return text


# ============================== 自定义表达式（AST 白名单） ==============================

def run_custom(expr: str, context: dict | None = None) -> Any:
    """执行自定义 Python 表达式（AST 白名单，禁止 eval 危险 import/属性）。

    复用 agents.api_flow.safe_eval：仅允许白名单运算/比较/白名单函数，
    context 中的变量可参与计算。
    """
    from agents.api_flow import safe_eval, SandboxError

    try:
        return safe_eval(expr, context or {})
    except SandboxError as e:
        raise DataFactoryError(str(e), "custom") from e
