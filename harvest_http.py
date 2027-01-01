# -*- coding: utf-8 -*-
"""harvest_http.py —— 统一 HTTP 韧性层（纯标准库，零第三方依赖）。

借鉴：
  - OpenAlex 官方 rate-limits：mailto polite pool、429 reason 与 Retry-After；
  - arXiv API ToU：3 秒间距、单连接、429/406/5xx 退避；
  - Scrapy AutoThrottle：按域名下载槽，依据响应延迟自适应调整节奏；
  - tenacity：指数退避 + 抖动 + 停止条件；
  - 熔断 / bulkhead / 超时分级 / fallback 与指标。

设计约束：
  - 不常驻、不新增依赖；状态落 tasks_state/domain_cooldown.json，可人工清除；
  - 同 host 串行（单连接礼貌抓取），不同 host 可由调用方并发；
  - 所有异常收敛为 FetchError，调用方只按 reason 记录与降级。
"""
from __future__ import annotations

import datetime as dt
import email.utils
import ipaddress
import json
import os
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# 证书校验保持开启（系统默认信任库）。此前全局 CERT_NONE，采集器到各数据源与
# 出版商之间的流量可被中间人窃听或替换；实测全部数据源在开启校验后握手正常。
_SSL = ssl.create_default_context()

# SSRF 防护：fetch 取的 URL 来自外部 API 的返回（OpenAlex locations、Unpaywall
# 解析出的直链、arXiv link 等），属于不可信数据；urllib 原生还支持 file:// 等scheme。
_BLOCKED_HOSTS: set[str] = set()


def _resolves_to_private(host: str) -> bool:
    """主机名解析出的任一地址落在环回/私有/链路本地/保留网段即判为不可外联。

    解析失败不在这里拦（返回 False），交给后面的请求自己报错——离线环境下
    不应因 DNS 不通而改变错误类型。
    """
    if host in _BLOCKED_HOSTS:
        return True
    addrs: list[str] = []
    # 整数/十六进制等非点分写法（如 2130706433 = 127.0.0.1）：Windows 的
    # getaddrinfo 不解析，但 inet_aton 认，补上避免漏网
    try:
        addrs.append(socket.inet_ntoa(socket.inet_aton(host)))
    except (OSError, ValueError):
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, ValueError):
        infos = []
    for info in infos:
        addrs.append(info[4][0])
    for addr in addrs:
        ip = ipaddress.ip_address(addr)
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            _BLOCKED_HOSTS.add(host)
            return True
    return False


def assert_safe_url(url: str) -> None:
    """只放行 http/https 且目标不是本机/内网/保留地址的 URL，否则抛 FetchError。"""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        raise FetchError("blocked:bad-url", url=url) from None
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"blocked:scheme:{parsed.scheme or 'none'}", url=url)
    host = parsed.hostname
    if not host:
        raise FetchError("blocked:no-host", url=url)
    if _resolves_to_private(host):
        raise FetchError(f"blocked:private-host:{host}", url=url)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向逐跳校验：公网地址 302 到 127.0.0.1 / file: 同样要拦。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_safe_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# 装成全局默认 opener：fetch 仍走 urllib.request.urlopen（测试可照旧打桩），
# 但重定向会经过上面的逐跳校验。
urllib.request.install_opener(urllib.request.build_opener(_SafeRedirectHandler))

def _registry_contact_email() -> str:
    """Windows 用户级环境变量回退：进程环境块未刷新时仍能读到已配置邮箱。

    只读取 HKCU\\Environment，不写入任何文件/配置；非 Windows 或读取失败返回空。
    """
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            v, _ = winreg.QueryValueEx(key, "WORKBENCH_CONTACT_EMAIL")
        return str(v).strip()
    except Exception:
        return ""


def _valid_contact_email(v: str) -> bool:
    return bool(v and "@" in v and not v.endswith("@example.com")
                and not v.endswith("@example.org"))


def _contact_email() -> str:
    """读取真实联系邮箱（环境变量，不落盘、不进仓库/日志）；无则沿用占位标识。

    优先序：WORKBENCH_CONTACT_EMAIL（统一入口）> OPENALEX_MAILTO > UNPAYWALL_EMAIL
    > Windows 用户级环境变量 WORKBENCH_CONTACT_EMAIL（进程环境未刷新时的回退）。
    """
    for k in ("WORKBENCH_CONTACT_EMAIL", "OPENALEX_MAILTO", "UNPAYWALL_EMAIL"):
        v = (os.environ.get(k) or "").strip()
        if _valid_contact_email(v):
            return v
    v = _registry_contact_email()
    if _valid_contact_email(v):
        return v
    return "research@example.com"


def has_real_contact_email() -> bool:
    """是否配置了真实联系邮箱；OpenAlex polite pool / Unpaywall 需要此判定。"""
    return not _contact_email().endswith("@example.com")


def _ua() -> str:
    """动态 UA：进程启动后设置的环境变量也能生效（不冻结在 import 时）。"""
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"WorkBuddy-Harvest/2.0 (+mailto:{_contact_email()})")


UA = _ua()

# 每域名最小间隔（秒）：arXiv 官方 ToU 明确要求 3s / 单连接
HOST_MIN_DELAY = {
    "export.arxiv.org": 3.0,
    "api.openalex.org": 0.35,
    "api.unpaywall.org": 0.40,
    "www.ebi.ac.uk": 0.30,
    "europepmc.org": 0.50,
    "eutils.ncbi.nlm.nih.gov": 0.40,
    "pubscholar.cn": 0.80,
}
HOST_MAX_DELAY = {
    "export.arxiv.org": 3.0,   # 固定 3s，不做自适应加速
    "api.openalex.org": 2.0,
}
DEFAULT_MIN_DELAY = 0.25
DEFAULT_MAX_DELAY = 6.0

# 熔断阈值：连续失败次数 → 冷却时长（秒）
# 12-25 实测：OpenAlex 匿名池瞬时 429 会带 Retry-After=35~38s；
# 阈值 5 + 冷却 900s 会让 10 个关键词里 8 个直接失联（只拿 25/250）。
# 现在：带 Retry-After 的 429 走 note_throttle 不累计熔断；仅无 Retry-After
# 的持续 429 才在 8 次后冷却 300s；daily_budget 仍 6h 硬冷却。
FAIL_LIMIT = {"429": 8, "403": 3, "timeout": 3, "5xx": 5}
COOLDOWN_SEC = {"429": 300, "daily_budget": 21600, "403": 86400, "timeout": 1800, "5xx": 600}
RETRYABLE = {406, 408, 429, 500, 502, 503, 504}


class FetchError(Exception):
    """统一网络异常，携带可诊断的 reason / status / retry_after。"""

    def __init__(self, reason: str, status: int = 0, retry_after: float = 0.0, url: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.retry_after = retry_after
        self.url = url


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def parse_retry_after(value: str | None) -> float:
    """解析 Retry-After（秒数或 HTTP-date），失败返回 0。"""
    if not value:
        return 0.0
    v = value.strip()
    if v.isdigit():
        return float(v)
    try:
        when = email.utils.parsedate_to_datetime(v)
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return max(0.0, (when - dt.datetime.now(dt.timezone.utc)).total_seconds())
    except Exception:
        return 0.0


def parse_openalex_reason(body: bytes) -> str:
    """OpenAlex 429 响应体给出 reason：requests_per_second / daily_budget 等。"""
    try:
        d = json.loads(body.decode("utf-8", "replace"))
        r = str(d.get("reason") or "")
        if "daily_budget" in r:
            return "daily_budget"
        return r or "429"
    except Exception:
        return "429"


def parse_body_retry_after(body: bytes) -> float:
    """OpenAlex 429 响应体也可能带 retryAfter 字段（匿名池限流）。"""
    try:
        d = json.loads(body.decode("utf-8", "replace"))
        v = d.get("retryAfter")
        return float(v) if isinstance(v, (int, float)) and v > 0 else 0.0
    except Exception:
        return 0.0


def is_pdf(data: bytes, min_size: int = 3072) -> bool:
    """只认真正的 %PDF- magic + 最小体积，排除 landing page / 错误页。"""
    return len(data) >= min_size and data[:5] == b"%PDF-"


def atomic_write(path: Path, data: bytes) -> None:
    """先写 .part 再原子替换，中断不留下半截 PDF。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    try:
        part.write_bytes(data)
        os.replace(part, path)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


class HostPolicy:
    """按 host 维护节奏、自适应延迟与熔断状态（线程安全）。"""

    def __init__(self, cooldown_file: Path | None = None):
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}
        self.cooldown_file = cooldown_file
        self.cooldowns: dict[str, dict] = {}
        if cooldown_file and cooldown_file.exists():
            try:
                self.cooldowns = json.loads(cooldown_file.read_text(encoding="utf-8")).get("hosts", {})
            except Exception:
                self.cooldowns = {}

    def _s(self, host: str) -> dict:
        st = self._state.get(host)
        if st is None:
            lo = HOST_MIN_DELAY.get(host, DEFAULT_MIN_DELAY)
            hi = HOST_MAX_DELAY.get(host, DEFAULT_MAX_DELAY)
            st = {"next_at": 0.0, "delay": lo, "min": lo, "max": hi,
                  "fail_streak": 0, "open_until": 0.0, "open_reason": ""}
            self._state[host] = st
        return st

    def save_cooldowns(self) -> None:
        if not self.cooldown_file:
            return
        try:
            self.cooldown_file.parent.mkdir(parents=True, exist_ok=True)
            active = {h: v for h, v in self.cooldowns.items()
                      if v.get("until", "") > dt.datetime.now().isoformat(timespec="seconds")}
            self.cooldown_file.write_text(
                json.dumps({"hosts": active}, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def is_open(self, host: str) -> str:
        """返回冷却原因（空串表示放行）。"""
        now = time.time()
        with self._lock:
            st = self._s(host)
            if st["open_until"] > now:
                return st["open_reason"]
            cd = self.cooldowns.get(host)
            if cd and cd.get("until_epoch", 0) > now:
                return str(cd.get("reason", "cooldown"))
            if st["open_until"] and st["open_until"] <= now:
                # 半开：放行一次试探
                st["open_until"] = 0.0
                st["fail_streak"] = 0
        return ""

    def wait_turn(self, host: str) -> None:
        """同一 host 串行排队；跨 host 互不阻塞。"""
        with self._lock:
            st = self._s(host)
            now = time.time()
            wait = max(0.0, st["next_at"] - now)
            st["next_at"] = now + wait + st["delay"]
        if wait > 0:
            time.sleep(wait)

    def note_throttle(self, host: str, retry_after: float) -> None:
        """服务端明确要求等待（Retry-After）：让出配额，不计入熔断失败。

        不设置 open_until——等待由 fetch 就地完成，避免下一轮被自己的
        软限流判定为 cooldown 而直接中断。
        """
        with self._lock:
            st = self._s(host)
            st["fail_streak"] = 0
            if host != "export.arxiv.org":
                st["delay"] = min(st["max"], max(st["min"], round(st["delay"] + 0.2, 3)))

    def note_success(self, host: str, latency: float) -> None:
        with self._lock:
            st = self._s(host)
            st["fail_streak"] = 0
            if host != "export.arxiv.org":
                # AutoThrottle 简化：延迟向 (latency / 1.0) 收敛，钳位在 [min, max]
                target = min(st["max"], max(st["min"], latency * 0.5))
                st["delay"] = round(0.5 * st["delay"] + 0.5 * target, 3)
            st["open_until"] = 0.0

    def note_failure(self, host: str, reason: str, retry_after: float = 0.0) -> None:
        """连续失败达阈值即熔断；403/反爬写入持久化冷却（默认 24h）。"""
        with self._lock:
            st = self._s(host)
            st["fail_streak"] += 1
            key = "5xx" if reason.startswith("5") or reason.startswith("HTTP 5") else reason
            limit = FAIL_LIMIT.get(key, 5)
            if reason == "daily_budget" or st["fail_streak"] >= limit:
                sec = max(COOLDOWN_SEC.get(key, 600), retry_after if reason in ("429", "daily_budget") else 0)
                until = time.time() + sec
                st["open_until"] = until
                st["open_reason"] = reason
                self.cooldowns[host] = {
                    "until": dt.datetime.fromtimestamp(until).isoformat(timespec="seconds"),
                    "until_epoch": until, "reason": reason, "hits": st["fail_streak"],
                }
                self.save_cooldowns()

    def reset(self, host: str) -> None:
        with self._lock:
            st = self._s(host)
            st["fail_streak"] = 0
            st["open_until"] = 0.0
            st["open_reason"] = ""
        if host in self.cooldowns:
            self.cooldowns.pop(host, None)
            self.save_cooldowns()

    def snapshot(self) -> dict:
        with self._lock:
            return {h: {"delay": s["delay"], "fail_streak": s["fail_streak"],
                        "open_reason": s["open_reason"] if s["open_until"] > time.time() else ""}
                    for h, s in self._state.items()}


POLICY = HostPolicy()


def guard_xml(text: str) -> str:
    """解析外部 XML 前调用：含 DTD/实体声明的响应直接拒收。

    标准库 ElementTree 默认不展开外部实体，这里再钉一道——数据源 API
    （arXiv Atom 等）从不返回 DOCTYPE，出现即视为异常输入。
    """
    head = text[:65536].upper()
    if "<!DOCTYPE" in head or "<!ENTITY" in head:
        raise FetchError("blocked:xml-dtd")
    return text


def jitter() -> float:
    """指数退避抖动，避免多请求同时撞墙（tenacity wait_random_exponential）。"""
    return random.uniform(0.0, 0.6)


def fetch(url: str, *, timeout: float = 25.0, connect_timeout: float = 6.0,
          retries: int = 2, headers: dict | None = None, max_bytes: int = 30 * 1024 * 1024,
          policy: HostPolicy | None = None, accept: str = "*/*") -> bytes:
    """统一 GET：自适应限速 + 指数退避抖动 + Retry-After + 熔断 + 流式体积上限。

    成功返回 bytes；失败抛 FetchError（调用方按 reason 降级，不阻断主流程）。
    """
    pol = policy or POLICY
    assert_safe_url(url)
    host = host_of(url)
    reason = "unknown"
    status = 0
    retry_after = 0.0
    hdr = {"User-Agent": _ua(), "Accept": accept}
    if headers:
        hdr.update(headers)

    attempt = 0
    throttles = 0
    while attempt <= retries:
        opened = pol.is_open(host)
        if opened:
            raise FetchError(f"cooldown:{opened}", status=0, url=url)
        pol.wait_turn(host)
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                chunks = []
                total = 0
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise FetchError(f"内容超过 {max_bytes // 1048576}MB 上限", url=url)
                    chunks.append(chunk)
                pol.note_success(host, time.monotonic() - started)
                return b"".join(chunks)
        except urllib.error.HTTPError as e:
            status = e.code
            body = b""
            try:
                body = e.read(4096)
            except Exception:
                pass
            retry_after = parse_retry_after(e.headers.get("Retry-After"))
            if status == 429:
                reason = parse_openalex_reason(body) if "openalex.org" in host else "429"
                if not retry_after:
                    retry_after = parse_body_retry_after(body)
                if reason == "daily_budget":
                    retry_after = max(retry_after, 3600)
            elif status == 403:
                reason = "403"
            elif status in RETRYABLE:
                reason = f"HTTP {status}"
            else:
                pol.note_failure(host, str(status))
                raise FetchError(f"HTTP {status}", status=status, url=url)
            # 服务端明确给出 Retry-After 的瞬时 429：守约等待、不计入熔断失败，
            # 避免一次匿名池限流把后续 8 个关键词全部打进 15 分钟冷却。
            if (status == 429 and retry_after > 0 and reason != "daily_budget"
                    and throttles < 2 and not pol.is_open(host)):
                pol.note_throttle(host, retry_after)
                throttles += 1
                time.sleep(min(retry_after, 65.0))
                continue
            pol.note_failure(host, reason, retry_after)
            # 403 若是出版商瞬时反爬，允许最多 1 次重试；若已熔断立即停止
            can_retry = (status in RETRYABLE or status == 403) and attempt < retries and not pol.is_open(host)
            if not can_retry:
                raise FetchError(reason, status=status, retry_after=retry_after, url=url)
            wait = retry_after if retry_after > 0 else min(15.0, (2 ** attempt) * 1.5) + jitter()
            time.sleep(min(wait, 65.0))
        except FetchError:
            raise
        except (TimeoutError, OSError) as e:
            # 仅网络层异常计入熔断；程序自身错误不应污染域名冷却状态
            reason = "timeout" if isinstance(e, TimeoutError) else type(e).__name__
            pol.note_failure(host, reason)
            if attempt >= retries or pol.is_open(host):
                raise FetchError(f"{reason}: {str(e)[:60]}", url=url)
            time.sleep(min(8.0, (2 ** attempt) * 1.5) + jitter())
        except Exception as e:
            raise FetchError(f"{type(e).__name__}: {str(e)[:60]}", url=url)
        attempt += 1
    raise FetchError(reason or "exhausted", status=status, retry_after=retry_after, url=url)


def load_json_state(path: Path, default: dict) -> dict:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return dict(default)


def save_json_state(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
