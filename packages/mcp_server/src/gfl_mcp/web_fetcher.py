"""三层内置网页阅读器：Tier 1 快通道、Tier 2 浏览器渲染、Tier 3 多模态交互与本地登录抓证。"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import inspect
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import warnings
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover
    curl_requests = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]

warnings.filterwarnings(
    "ignore",
    message=r".*PySocks.*",
    module=r"urllib3\.contrib\.socks",
)

try:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=r".*PySocks.*")
        import trafilatura
except ImportError:  # pragma: no cover
    trafilatura = None  # type: ignore[assignment]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MAX_REDIRECTS = 5
TIER1_TIMEOUT_SEC = 15.0
TIER2_TIMEOUT_MS = 25000
MAX_SESSIONS = 2
SESSION_TTL_SEC = 90.0
_DNS_CACHE_TTL = 300.0

_FORBIDDEN_HOSTNAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
_DNS_OK_CACHE: dict[str, float] = {}
_DNS_CACHE_LOCK = threading.Lock()
_COOKIE_FILE_LOCK = threading.Lock()

# 同站多域名共享组（如 NGA 三个官方镜像域共用登录态）
_SHARED_DOMAIN_GROUPS: tuple[tuple[str, ...], ...] = (
    ("nga.178.com", "bbs.nga.cn", "ngabbs.com"),
    ("zhihu.com", "zhuanlan.zhihu.com"),
)

# 常见二级公共后缀，用于零依赖提取根域名
_TWO_PART_SUFFIXES = frozenset(
    {
        "com.cn",
        "org.cn",
        "net.cn",
        "gov.cn",
        "edu.cn",
        "co.jp",
        "co.uk",
        "org.uk",
        "com.tw",
        "org.tw",
        "com.hk",
    }
)

# Tier 2/3 自动通行后顺手反哺给 Tier 1 快通道的高价值通行证 Cookie 名（严禁收录短命访客令牌）
_AUTO_SYNC_COOKIE_NAMES = frozenset(
    {
        "cf_clearance",
        "ngaPassportUid",
        "ngaPassportCid",
        "z_c0",
        "d_c0",
        "SESSDATA",
        "bili_jct",
        "buvid3",
        "buvid4",
        "over18",
    }
)

_EPHEMERAL_NGA_COOKIE_NAMES = frozenset(
    {
        "guestJs",
        "lastvisit",
        "ngaPassportGuest",
        "lastpath",
    }
)


def _is_ephemeral_nga_cookie(name: str, val: str) -> bool:
    if name in _EPHEMERAL_NGA_COOKIE_NAMES:
        return True
    return name == "ngaPassportUid" and val.strip().lower().startswith("guest")

_CAPTCHA_STRONG_PATTERNS = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
    "hcaptcha.com",
    "recaptcha/api",
    "geetest",
    "nc_1_n1z",
    "verify you are human",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "请完成安全验证",
    "滑动验证",
    "滑块验证",
    "拖动滑块",
    "人机验证",
    "请输入验证码",
    "enter the characters you see",
    "enable javascript and cookies to continue",
)

_LOGIN_WALL_PATTERNS = (
    "您需要登录",
    "请先登录",
    "登录后查看",
    "请登录后",
    "访客不能直接访问",
    "login required",
    "sign in to continue",
)

_CF_CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "请稍候",
    "正在进行安全验证",
    "正在验证您是否是真人",
    "验证成功",
    "正在等待",
)

_CF_TRANSITION_BODY_MARKERS: tuple[str, ...] = (
    "正在进行安全验证",
    "正在验证您是否是真人",
    "验证成功",
    "正在等待",
    "正在重定向",
)

_CF_PASSING_MARKERS: tuple[str, ...] = (
    "验证成功",
    "正在等待",
    "verification successful",
    "waiting for",
    "正在重定向",
)

_CF_SOFT_HANG_WAIT_MARKERS: tuple[str, ...] = (
    "验证成功",
    "正在等待",
    "verification successful",
    "waiting for",
)

_CF_SOFT_HANG_TIMEOUT_MARKERS: tuple[str, ...] = (
    "为什么验证时间较长",
    "taking longer than expected",
    "having trouble",
    "刷新此页面",
    "refresh this page",
)

_NGA_HARD_RESTRICTED_PATTERNS: tuple[str, ...] = (
    "帖子已被隐藏",
    "已被删除",
    "主题不存在",
    "用户组权限不足",
    "没有权限查看",
)

_GENERIC_MAIN_SELECTORS: tuple[str, ...] = (
    "article",
    "main",
    "[role='main']",
    "#content",
    ".content",
)
_TRAFILATURA_MIN_CHARS = 60

_SPA_SHELL_MARKERS = (
    'id="app"',
    "id='app'",
    'id="root"',
    "id='root'",
    'id="__next"',
    "id='__next'",
    "window.__nuxt__",
    "__next_data__",
    "ng-app",
    "enable javascript",
    "需要启用 javascript",
    "正在跳转",
    "location.replace(",
    "document.cookie",
)

_OVERLAY_CLOSE_SELECTORS = (
    ".Modal-closeButton",
    "button[aria-label='关闭']",
    "button[aria-label='Close']",
    "button[aria-label='close']",
    ".SignFlowModal .Button--plain",
    ".login-tip-close",
    ".modal-close",
    ".bili-mini-close-icon",
)


_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _getenv_ci(names: tuple[str, ...] | list[str]) -> str:
    low_map = {k.lower(): v for k, v in os.environ.items()}
    for n in names:
        val = str(low_map.get(n.lower()) or "").strip()
        if val:
            return val
    return ""


def _normalize_proxy_url(raw: str | None, *, for_browser: bool = False) -> str | None:
    s = str(raw or "").strip()
    if not s or s.lower() in {"direct://", "none"}:
        return None
    if ".pac" in s.lower().split("?", 1)[0]:
        return None
    if "://" not in s:
        s = f"http://{s}"
    parsed = urlparse(s)
    scheme = parsed.scheme.lower()
    if scheme in {"socks", "socks5", "socks5h"}:
        target_scheme = "socks5" if for_browser else "socks5h"
        return urlunparse(parsed._replace(scheme=target_scheme))
    if scheme in {"http", "https", "socks4"}:
        return urlunparse(parsed._replace(scheme=scheme))
    return None


def _parse_windows_proxy_server(raw: str) -> dict[str, str]:
    text = str(raw or "").strip()
    if not text:
        return {}
    if "=" not in text:
        return {"http": text, "https": text, "all": text}
    out: dict[str, str] = {}
    for part in re.split(r"[;\s]+", text):
        seg = part.strip()
        if not seg or "=" not in seg:
            continue
        proto, addr = seg.split("=", 1)
        pk = proto.strip().lower()
        pv = addr.strip()
        if not pv:
            continue
        if pk == "socks" and "://" not in pv:
            pv = f"socks://{pv}"
        if pk in {"http", "https"}:
            out[pk] = pv
        elif pk in {"socks", "socks5", "socks5h"}:
            out.setdefault("all", pv)
    if "https" not in out and "http" in out:
        out["https"] = out["http"]
    if "http" not in out and "https" in out:
        out["http"] = out["https"]
    return out


def _split_bypass_rules(rules: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if not rules:
        return []
    raw_items = [rules] if isinstance(rules, str) else [str(x) for x in rules]
    out: list[str] = []
    for item in raw_items:
        for tok in re.split(r"[,;\s]+", item.strip()):
            clean = tok.strip()
            if clean:
                out.append(clean)
    return out


def _host_matches_bypass(host: str, rules: str | list[str] | tuple[str, ...] | None) -> bool:
    clean = (host or "").strip().lower().strip("[]").rstrip(".")
    if not clean or not rules:
        return False
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(clean)
    except ValueError:
        ip_obj = None

    for rule in _split_bypass_rules(rules):
        r = rule.lower().rstrip(".")
        if not r:
            continue
        if r in {"<local>", "localhost"}:
            if clean in _FORBIDDEN_HOSTNAMES or "." not in clean:
                return True
            if ip_obj is not None and ip_obj.is_loopback:
                return True
            continue
        if "/" in r and ip_obj is not None:
            try:
                net = ipaddress.ip_network(r, strict=False)
                if ip_obj in net:
                    return True
                continue
            except ValueError:
                pass
        if r == clean:
            return True
        if r.startswith("*."):
            dom = r[2:]
            if clean == dom or clean.endswith("." + dom):
                return True
            continue
        if r.startswith("."):
            dom = r.lstrip(".")
            if clean == dom or clean.endswith("." + dom):
                return True
            continue
        if ("*" in r or "?" in r) and fnmatch.fnmatchcase(clean, r):
            return True
    return False


def _format_chromium_bypass(rules: str | list[str] | tuple[str, ...] | None) -> str:
    kept: list[str] = []
    seen: set[str] = set()
    for r in _split_bypass_rules(rules):
        if r.lower() in {"<local>", "<-loopback>"}:
            continue
        if r not in seen:
            seen.add(r)
            kept.append(r)
    return ",".join(kept)


def detect_system_proxy() -> dict[str, Any]:
    """跨平台探测桌面系统代理（GFL_WEB_PROXY > 环境变量 > Windows注册表 > urllib > gsettings）。"""
    no_proxy = _getenv_ci(["NO_PROXY"])

    explicit = _getenv_ci(["GFL_WEB_PROXY"])
    if explicit:
        norm = _normalize_proxy_url(explicit)
        if norm:
            return {
                "source": "GFL_WEB_PROXY",
                "http": explicit,
                "https": explicit,
                "all": explicit,
                "bypass": no_proxy,
            }

    env_https = _getenv_ci(["HTTPS_PROXY"])
    env_http = _getenv_ci(["HTTP_PROXY"])
    env_all = _getenv_ci(["ALL_PROXY"])
    if any(_normalize_proxy_url(v) for v in (env_https, env_http, env_all)):
        return {
            "source": "env",
            "http": env_http or env_all,
            "https": env_https or env_http or env_all,
            "all": env_all,
            "bypass": no_proxy,
        }

    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                enabled = 0
                with contextlib.suppress(OSError):
                    enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
                if enabled == 1:
                    raw_srv = ""
                    override = ""
                    with contextlib.suppress(OSError):
                        raw_srv = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "").strip()
                    with contextlib.suppress(OSError):
                        override = str(winreg.QueryValueEx(key, "ProxyOverride")[0] or "").strip()
                    parsed_win = _parse_windows_proxy_server(raw_srv)
                    if any(_normalize_proxy_url(v) for v in parsed_win.values()):
                        return {
                            "source": "winreg",
                            "http": parsed_win.get("http", ""),
                            "https": parsed_win.get("https", ""),
                            "all": parsed_win.get("all", ""),
                            "bypass": override or no_proxy,
                        }

    with contextlib.suppress(Exception):
        u_proxies = urllib.request.getproxies()
        uh = str(u_proxies.get("http") or "").strip()
        uhs = str(u_proxies.get("https") or "").strip()
        uall = str(u_proxies.get("all") or "").strip()
        uno = str(u_proxies.get("no") or no_proxy or "").strip()
        if any(_normalize_proxy_url(v) for v in (uhs, uh, uall)):
            return {
                "source": "urllib",
                "http": uh or uall,
                "https": uhs or uh or uall,
                "all": uall,
                "bypass": uno,
            }

    if sys.platform.startswith("linux") and shutil.which("gsettings"):
        with contextlib.suppress(Exception):
            mode_res = subprocess.run(
                ["gsettings", "get", "org.gnome.system.proxy", "mode"],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if mode_res.returncode == 0 and "manual" in mode_res.stdout.lower():
                g_map: dict[str, str] = {}
                for sub_k, scheme_pfx in (
                    ("http", "http"),
                    ("https", "http"),
                    ("socks", "socks"),
                ):
                    h_res = subprocess.run(
                        ["gsettings", "get", f"org.gnome.system.proxy.{sub_k}", "host"],
                        capture_output=True,
                        text=True,
                        timeout=1,
                    )
                    p_res = subprocess.run(
                        ["gsettings", "get", f"org.gnome.system.proxy.{sub_k}", "port"],
                        capture_output=True,
                        text=True,
                        timeout=1,
                    )
                    gh = h_res.stdout.strip().strip("'\"")
                    gp_s = p_res.stdout.strip()
                    gp = int(gp_s) if gp_s.isdigit() else 0
                    if gh and gp > 0:
                        g_map["all" if sub_k == "socks" else sub_k] = f"{scheme_pfx}://{gh}:{gp}"
                g_bypass = no_proxy
                ign_res = subprocess.run(
                    ["gsettings", "get", "org.gnome.system.proxy", "ignore-hosts"],
                    capture_output=True,
                    text=True,
                    timeout=1,
                )
                if ign_res.returncode == 0 and ign_res.stdout.strip():
                    with contextlib.suppress(Exception):
                        ign_val = ast.literal_eval(ign_res.stdout.strip())
                        if isinstance(ign_val, list):
                            g_bypass = ",".join(str(x) for x in ign_val if x)
                if g_map:
                    return {
                        "source": "gsettings",
                        "http": g_map.get("http", ""),
                        "https": g_map.get("https", ""),
                        "all": g_map.get("all", ""),
                        "bypass": g_bypass,
                    }

    return {"source": "none", "http": "", "https": "", "all": "", "bypass": no_proxy}


def _resolve_proxy_for_url(
    url: str,
    *,
    for_browser: bool = False,
    proxy_info: dict[str, Any] | None = None,
) -> str | None:
    parsed = urlparse(str(url or ""))
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    info = proxy_info if proxy_info is not None else detect_system_proxy()
    if _host_matches_bypass(host, info.get("bypass")):
        return None
    raw = (
        info.get(scheme)
        or info.get("https" if scheme == "https" else "http")
        or info.get("all")
    )
    return _normalize_proxy_url(raw, for_browser=for_browser)


def _resolve_browser_proxy(proxy_info: dict[str, Any] | None = None) -> dict[str, str] | None:
    info = proxy_info if proxy_info is not None else detect_system_proxy()
    raw = info.get("https") or info.get("http") or info.get("all")
    server = _normalize_proxy_url(raw, for_browser=True)
    if not server:
        return None
    bypass = _format_chromium_bypass(info.get("bypass"))
    out = {"server": server}
    if bypass:
        out["bypass"] = bypass
    return out


def _root_domain(host: str) -> str:
    clean = host.lower().strip().strip(".")
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return clean
    tail2 = ".".join(parts[-2:])
    if tail2 in _TWO_PART_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return tail2


def _expand_shared_hosts(host: str) -> set[str]:
    clean = host.lower().strip().strip(".")
    out = {clean}
    for group in _SHARED_DOMAIN_GROUPS:
        if any(clean == d or clean.endswith("." + d) for d in group):
            out.update(group)
    return out


def validate_public_url(url: str, *, via_proxy: bool = False) -> str:
    """校验 URL 仅限公网 http/https，兼容经由代理与 TUN Fake-IP (198.18.0.0/15) 解析。"""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("URL 不能为空")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"仅允许 http/https 协议，拒绝: {scheme or 'empty'}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("URL 缺少有效主机名")
    low_host = host.lower().rstrip(".")
    if low_host in _FORBIDDEN_HOSTNAMES or low_host.endswith((".local", ".internal")):
        raise ValueError(f"禁止访问内网或本地主机: {host}")

    try:
        ip_lit = ipaddress.ip_address(low_host)
    except ValueError:
        ip_lit = None
    if ip_lit is not None:
        if _is_forbidden_ip(ip_lit) or ip_lit in _TUN_FAKE_IP_NET:
            raise ValueError(f"禁止访问非公网 IP 地址: {ip_lit}")
        return raw

    if via_proxy:
        return raw

    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        exp = _DNS_OK_CACHE.get(low_host)
        if exp is not None and exp > now:
            return raw

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"DNS 解析失败 ({host}): {exc}") from exc
    if not infos:
        raise ValueError(f"DNS 未返回任何可用地址: {host}")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f"无法识别的解析地址 ({ip_str}): {exc}") from exc
        if ip_obj in _TUN_FAKE_IP_NET:
            continue
        if _is_forbidden_ip(ip_obj):
            raise ValueError(f"域名 {host} 解析到受禁私网/回环地址 {ip_obj}")

    with _DNS_CACHE_LOCK:
        _DNS_OK_CACHE[low_host] = now + _DNS_CACHE_TTL
    return raw


_GOOGLE_REDIRECT_HOST_RE = re.compile(r"^(?:www\.)?google\.[a-z.]+$", flags=re.IGNORECASE)


def _is_grounding_redirect_url(url: str) -> bool:
    """检测 Google Vertex AI / Grounding 重定向短链（易 404 或失效）。"""
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    low_host = (parsed.hostname or "").strip().lower().rstrip(".")
    low_path = (parsed.path or "").lower()
    return low_host == "vertexaisearch.cloud.google.com" and low_path.startswith(
        "/grounding-api-redirect/"
    )


def _is_search_redirect_proxy_url(url: str) -> bool:
    """检测已知搜索引擎 / Grounding 重定向代理短链。"""
    if _is_grounding_redirect_url(url):
        return True
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    low_host = (parsed.hostname or "").strip().lower().rstrip(".")
    low_path = (parsed.path or "").lower()
    if _GOOGLE_REDIRECT_HOST_RE.match(low_host) and low_path == "/url":
        return True
    if low_host in {"bing.com", "www.bing.com"} and low_path.startswith("/ck/a"):
        return True
    if low_host in {"baidu.com", "www.baidu.com"} and low_path == "/link":
        return True
    if low_host in {"duckduckgo.com", "www.duckduckgo.com"} and low_path.startswith("/l/"):
        return True
    return low_host == "r.search.yahoo.com"


def _build_search_redirect_proxy_error(
    url: str,
    *,
    status_code: int | None = None,
    tier: str = "validation",
) -> dict[str, Any]:
    """为搜索引擎/Grounding 重定向代理短链生成清晰的可操作错误提示。"""
    status_note = f"（HTTP {status_code}）" if status_code else ""
    out: dict[str, Any] = {
        "ok": False,
        "tier": tier,
        "adapter": "redirect_proxy_guard",
        "url": url,
        "title": "",
        "text": "",
        "char_count": 0,
        "truncated": False,
        "blocked": True,
        "needs_interaction": False,
        "reason": "search_redirect_proxy_url",
        "suggested_next": "use_canonical_url_or_search_by_site_and_title",
        "error": (
            f"检测到搜索引擎 / Grounding 重定向代理链接{status_note}，"
            "此类临时跳转代理链接常发生 404 或失效，无法稳定抓取正文。"
            "请不要将重定向代理链接（如 vertexaisearch.cloud.google.com/grounding-api-redirect/）"
            "传入 fetch_web_page，请改用目标站点的规范直链（如 bbs.nga.cn / iopwiki.com / "
            "zhuanlan.zhihu.com 等），或按「站点名 + 标题」重新检索原站 URL 后再抓取。"
        ),
        "session_id": None,
    }
    if status_code is not None:
        out["status_code"] = int(status_code)
    return out


def _cookie_file_path(repo_root: Path) -> Path:
    return Path(repo_root) / "config" / "web_cookies.local.json"


def _load_saved_user_agent(repo_root: Path, host: str) -> str:
    """读取与本地通行证（如 cf_clearance）匹配的真实浏览器 User-Agent。"""
    cfg_path = _cookie_file_path(repo_root)
    if not cfg_path.is_file():
        return USER_AGENT
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return USER_AGENT
    if not isinstance(data, dict):
        return USER_AGENT
    meta = data.get("__meta__")
    if not isinstance(meta, dict):
        return USER_AGENT

    clean_host = (host or "").lower().strip(".")
    candidates: list[str] = []
    if clean_host:
        for h in _expand_shared_hosts(clean_host):
            candidates.append(f"ua:{h}")
        candidates.append(f"ua:{_root_domain(clean_host)}")
    candidates.append("browser_ua")

    for key in candidates:
        val = str(meta.get(key) or "").strip()
        if val:
            return val
    return USER_AGENT


def _has_desktop_display() -> bool:
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def _is_linux_root_or_container() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    return is_root or Path("/.dockerenv").is_file()


def _has_system_chrome() -> bool:
    if sys.platform == "win32":
        for root_env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(root_env, "").strip()
            if base and (Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe").is_file():
                return True
        return False
    if sys.platform == "darwin":
        return Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()
    return bool(shutil.which("google-chrome") or shutil.which("google-chrome-stable"))


def load_local_cookies(repo_root: Path, host: str) -> dict[str, str]:
    """从 config/web_cookies.local.json 读取匹配域名的本地 Cookie（支持同站镜像域共享）。"""
    cfg_path = _cookie_file_path(repo_root)
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}

    candidate_hosts = _expand_shared_hosts(host)
    merged: dict[str, str] = {}
    for domain_key, cookie_map in data.items():
        if not isinstance(domain_key, str) or domain_key.startswith("__"):
            continue
        dk = domain_key.lower().strip(".")
        if not dk:
            continue
        if any(h == dk or h.endswith("." + dk) for h in candidate_hosts):
            if isinstance(cookie_map, dict):
                for cname, cval in cookie_map.items():
                    s_name = str(cname or "").strip()
                    s_val = str(cval or "").strip()
                    if (
                        s_name
                        and s_val
                        and not s_val.startswith("REPLACE_WITH_YOUR_")
                        and not _is_ephemeral_nga_cookie(s_name, s_val)
                    ):
                        merged[s_name] = s_val
            elif isinstance(cookie_map, list):
                for item in cookie_map:
                    if isinstance(item, dict):
                        s_name = str(item.get("name") or "").strip()
                        s_val = str(item.get("value") or "").strip()
                        if (
                            s_name
                            and s_val
                            and not s_val.startswith("REPLACE_WITH_YOUR_")
                            and not _is_ephemeral_nga_cookie(s_name, s_val)
                        ):
                            merged[s_name] = s_val
    return merged


def save_local_cookies(
    repo_root: Path,
    domain_cookies: dict[str, dict[str, str]],
    *,
    meta_update: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将捕获的 Cookie 原子合并写入 config/web_cookies.local.json（仅返回脱敏摘要）。"""
    cfg_path = _cookie_file_path(repo_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    with _COOKIE_FILE_LOCK:
        existing: dict[str, Any] = {}
        if cfg_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded

        saved_summary: dict[str, list[str]] = {}
        total_saved = 0
        for raw_domain, cmap in domain_cookies.items():
            dk = str(raw_domain or "").lower().strip().lstrip(".")
            if not dk or dk.startswith("__") or not isinstance(cmap, dict):
                continue
            cur = existing.get(dk)
            if not isinstance(cur, dict):
                cur = {}
            updated_names: list[str] = []
            for cname, cval in cmap.items():
                s_name = str(cname or "").strip()
                s_val = str(cval or "").strip()
                if not s_name or not s_val or s_val.startswith("REPLACE_WITH_YOUR_"):
                    continue
                cur[s_name] = s_val
                updated_names.append(s_name)
            if updated_names:
                existing[dk] = cur
                saved_summary[dk] = sorted(set(updated_names))
                total_saved += len(saved_summary[dk])

        if meta_update:
            meta_box = existing.get("__meta__")
            if not isinstance(meta_box, dict):
                meta_box = {}
            meta_box.update(meta_update)
            existing["__meta__"] = meta_box

        # 原子写入避免并发损坏
        tmp_path = cfg_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, cfg_path)

    return {
        "saved_path": str(cfg_path),
        "domains": saved_summary,
        "cookie_count": total_saved,
    }


def import_cookie_header(repo_root: Path, domain: str, raw_header: str) -> dict[str, Any]:
    """解析浏览器 DevTools 复制的 Cookie 请求头字符串并保存到本地配置。"""
    clean_domain = domain.strip().lower()
    if "://" in clean_domain:
        clean_domain = (urlparse(clean_domain).hostname or "").lower()
    clean_domain = clean_domain.lstrip(".")
    if not clean_domain:
        raise ValueError("domain 不能为空")

    text = raw_header.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    parsed_map: dict[str, str] = {}
    for seg in text.split(";"):
        part = seg.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            parsed_map[k] = v

    if not parsed_map:
        raise ValueError("未能从 Cookie 字符串中解析出任何 key=value 对")

    return save_local_cookies(
        repo_root,
        {clean_domain: parsed_map},
        meta_update={f"last_import:{clean_domain}": time.strftime("%Y-%m-%d %H:%M:%S")},
    )


def list_saved_cookie_domains(repo_root: Path) -> dict[str, list[str]]:
    """列出本地已保存的站点及 Cookie 键名（绝不返回明文值）。"""
    cfg_path = _cookie_file_path(repo_root)
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}

    out: dict[str, list[str]] = {}
    for dk, cmap in data.items():
        if not isinstance(dk, str) or dk.startswith("__"):
            continue
        if isinstance(cmap, dict):
            names = [
                str(k)
                for k, v in cmap.items()
                if str(v or "").strip() and not str(v).startswith("REPLACE_WITH_YOUR_")
            ]
            if names:
                out[dk] = sorted(names)
    return out


def _filter_cookies_for_hosts(
    raw_cookies: list[dict[str, Any]],
    relevant_hosts: set[str],
    *,
    only_whitelist_names: bool = False,
) -> dict[str, dict[str, str]]:
    """按目标域名根域过滤浏览器 Cookie，剔除无关第三方追踪器。"""
    expanded: set[str] = set()
    for h in relevant_hosts:
        if h:
            expanded.update(_expand_shared_hosts(h))
    allowed_roots = {_root_domain(h) for h in expanded if h}

    grouped: dict[str, dict[str, str]] = {}
    for c in raw_cookies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        dom = str(c.get("domain") or "").lower().strip().lstrip(".")
        if not name or not val or not dom:
            continue
        if only_whitelist_names and (
            name not in _AUTO_SYNC_COOKIE_NAMES or _is_ephemeral_nga_cookie(name, val)
        ):
            continue
        if _root_domain(dom) in allowed_roots or any(
            h == dom or h.endswith("." + dom) for h in expanded
        ):
            grouped.setdefault(dom, {})[name] = val
    return grouped


def capture_site_auth(
    repo_root: Path,
    url: str,
    *,
    timeout_sec: int = 180,
    use_persistent_profile: bool = True,
) -> dict[str, Any]:
    """弹出可见浏览器让用户手动登录或过验证，关窗后自动收割 Cookie 写入本地配置。"""
    browser_proxy = _resolve_browser_proxy()
    clean_url = validate_public_url(url, via_proxy=bool(browser_proxy))
    target_host = (urlparse(clean_url).hostname or "").lower()
    repo_root = Path(repo_root)

    if (
        sys.platform.startswith("linux")
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
    ):
        return {
            "ok": False,
            "url": clean_url,
            "host": target_host,
            "cookie_count": 0,
            "domains": {},
            "message": (
                "当前 Linux 无图形桌面环境（未检测到 DISPLAY 或 WAYLAND_DISPLAY），"
                "请在本地浏览器复制 Cookie 后使用 "
                "`python -m gfl_mcp.web_fetcher import-cookie` 导入。"
            ),
        }

    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        from playwright.sync_api import sync_playwright  # type: ignore[no-redef]

    profile_dir = repo_root / ".cache" / "web_browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    temp_dir: Path | None = None

    pw = sync_playwright().start()
    ctx: Any = None
    used_fallback_tmp = False
    try:
        # 优先复用主 Profile（保存完整会话）；若 MCP 后台正占用锁则自动退回临时目录抓 Cookie
        launch_dir = profile_dir if use_persistent_profile else None
        if launch_dir is None:
            temp_dir = Path(tempfile.mkdtemp(prefix="gfl_login_"))
            launch_dir = temp_dir
            used_fallback_tmp = True

        def _launch(u_dir: Path) -> Any:
            kwargs: dict[str, Any] = {
                "user_data_dir": str(u_dir),
                "headless": False,
                "viewport": {"width": 1280, "height": 860},
                "no_viewport": False,
            }
            if browser_proxy:
                kwargs["proxy"] = browser_proxy
            try:
                return pw.chromium.launch_persistent_context(channel="chrome", **kwargs)
            except Exception:
                return pw.chromium.launch_persistent_context(**kwargs)

        try:
            ctx = _launch(launch_dir)
        except Exception:
            if temp_dir is None:
                temp_dir = Path(tempfile.mkdtemp(prefix="gfl_login_"))
                used_fallback_tmp = True
                ctx = _launch(temp_dir)
            else:
                raise

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        with contextlib.suppress(Exception):
            page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)

        visited_hosts: set[str] = {target_host}
        last_cookies: list[dict[str, Any]] = []
        deadline = time.monotonic() + max(15, int(timeout_sec))

        while time.monotonic() < deadline:
            try:
                open_pages = list(ctx.pages)
            except Exception:
                break
            if not open_pages:
                break
            for p in open_pages:
                with contextlib.suppress(Exception):
                    h = (urlparse(str(p.url or "")).hostname or "").lower()
                    if h:
                        visited_hosts.add(h)
            with contextlib.suppress(Exception):
                snap = ctx.cookies()
                if snap:
                    last_cookies = list(snap)
            time.sleep(0.8)

        # 超时退出前再取一次最新快照
        with contextlib.suppress(Exception):
            snap = ctx.cookies()
            if snap:
                last_cookies = list(snap)
    finally:
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.close()
        with contextlib.suppress(Exception):
            pw.stop()
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)

    grouped = _filter_cookies_for_hosts(last_cookies, visited_hosts, only_whitelist_names=False)
    if not grouped:
        return {
            "ok": False,
            "url": clean_url,
            "host": target_host,
            "cookie_count": 0,
            "domains": {},
            "used_temp_profile": used_fallback_tmp,
            "message": "未捕获到目标站点的有效 Cookie（可能未完成登录或窗口关闭过快）。",
        }

    saved = save_local_cookies(
        repo_root,
        grouped,
        meta_update={
            f"last_login:{_root_domain(target_host)}": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    return {
        "ok": True,
        "url": clean_url,
        "host": target_host,
        "cookie_count": saved["cookie_count"],
        "domains": saved["domains"],
        "saved_path": saved["saved_path"],
        "used_temp_profile": used_fallback_tmp,
        "message": (
            f"已捕获并保存 {saved['cookie_count']} 条 Cookie（覆盖域名: "
            f"{', '.join(saved['domains'].keys())}），后续 fetch_web_page 将自动生效。"
        ),
    }


def _is_cf_soft_hang(html: str, text: str = "") -> bool:
    """识别 Cloudflare 前端假通过但后端长期卡死（Soft-Hang）页面。"""
    if len(text.strip()) >= 800:
        return False
    combined = f"{html[:40000]}\n{text[:8000]}".lower()
    has_wait = any(m in combined for m in _CF_SOFT_HANG_WAIT_MARKERS)
    has_timeout = any(m in combined for m in _CF_SOFT_HANG_TIMEOUT_MARKERS)
    return bool(has_wait and has_timeout)


def detect_captcha_or_block(
    url: str,
    title: str,
    html: str,
    text: str,
    status_code: int = 200,
) -> tuple[bool, str]:
    """识别网关风控、CAPTCHA / Turnstile / 人机验证 / HTTP 阻断 / 登录拦阻页。"""
    combined = f"{url}\n{title}\n{html[:30000]}\n{text[:8000]}".lower()
    clean_len = len(text.strip())

    # 知乎 40362 等纯 JSON 网关限流（无交互控件，不可靠点击解决）
    if ("40362" in combined or "您当前请求存在异常" in combined) and clean_len < 400:
        return True, "ip_or_account_rate_limited_40362"

    # NGA 硬权限/删帖拦截页（无正文且明确提示不可访问，直接关页促发换源）
    if (
        _is_nga_url(url)
        and "postcontent" not in combined
        and any(pat in combined for pat in _NGA_HARD_RESTRICTED_PATTERNS)
    ):
        return True, "nga_hard_restricted"

    # NGA 访客/登录引导页（ERROR: 15 等，走访客自动点击/回访原帖与有图保活分流）
    if "postcontent" not in combined and (
        re.search(r"error\s*:\s*15\b", combined)
        or "查看所需的权限/条件" in combined
        or "访客不能直接访问" in combined
        or re.search(r"可能需要\s*\[?登录\]?\s*后访问", combined)
    ):
        return True, "nga_login_required_error15"

    if _is_cf_soft_hang(html, text):
        return True, "cloudflare_soft_hang"

    for pat in _CAPTCHA_STRONG_PATTERNS:
        if pat in combined and (status_code in {403, 429, 503} or clean_len < 600):
            return True, "captcha_or_anti_bot_gate"

    title_low = title.lower()
    if any(m in title_low for m in _CF_CHALLENGE_TITLE_MARKERS) and clean_len < 400:
        return True, "captcha_or_anti_bot_gate"
    if any(m in combined for m in _CF_TRANSITION_BODY_MARKERS) and clean_len < 400:
        return True, "captcha_or_anti_bot_gate"
    if "/cdn-cgi/challenge-platform" in combined and (
        status_code in {403, 429, 503} or clean_len < 300
    ):
        return True, "captcha_or_anti_bot_gate"

    if status_code in {403, 429, 451} and clean_len < 500:
        return True, f"http_{status_code}_blocked"

    if clean_len < 450:
        for pat in _LOGIN_WALL_PATTERNS:
            if pat in combined:
                return True, "login_required"

    return False, ""


def _normalize_charset(name: str | None) -> str | None:
    if not name:
        return None
    low = name.strip().strip("'\"").lower()
    if low in {"gb2312", "gbk", "gb_2312", "gb-2312", "cp936", "x-gbk"}:
        return "gb18030"
    if low in {"utf8", "utf-8"}:
        return "utf-8"
    return low


def _decode_html_bytes(raw: bytes, content_type: str | None = None, url: str = "") -> str:
    ct_charset = None
    if content_type:
        m = re.search(r"charset=([^\s;]+)", content_type, flags=re.IGNORECASE)
        if m:
            ct_charset = _normalize_charset(m.group(1))

    head_probe = raw[:4096].decode("ascii", errors="ignore")
    meta_charset = None
    m_meta = re.search(
        r'<meta[^>]+charset=["\']?\s*([a-zA-Z0-9_-]+)',
        head_probe,
        flags=re.IGNORECASE,
    )
    if m_meta:
        meta_charset = _normalize_charset(m_meta.group(1))

    host = (urlparse(url).hostname or "").lower()
    is_nga = any(
        host == d or host.endswith("." + d)
        for d in ("nga.178.com", "bbs.nga.cn", "ngabbs.com")
    )

    candidates: list[str] = []
    for enc in (meta_charset, ct_charset, "gb18030" if is_nga else None, "utf-8", "gb18030"):
        if enc and enc not in candidates:
            candidates.append(enc)

    for enc in candidates:
        try:
            decoded = raw.decode(enc)
            if "\ufffd" not in decoded[:2000]:
                return decoded
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode(candidates[0] if candidates else "utf-8", errors="replace")


def _clean_whitespace(text: str) -> str:
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in text.splitlines()]
    out: list[str] = []
    prev_blank = False
    for ln in lines:
        if not ln:
            if not prev_blank and out:
                out.append("")
            prev_blank = True
        else:
            out.append(ln)
            prev_blank = False
    return "\n".join(out).strip()


def _html_fragment_to_text(
    html: str,
    *,
    keep_selectors: tuple[str, ...] = (),
    use_trafilatura: bool = False,
) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""

    if use_trafilatura and not keep_selectors and trafilatura is not None:
        extracted: str | None = None
        with contextlib.suppress(Exception):
            extracted = trafilatura.extract(
                html,
                include_comments=True,
                include_tables=True,
                favor_recall=True,
            )
        if extracted:
            cleaned = _clean_whitespace(extracted)
            if len(cleaned) >= _TRAFILATURA_MIN_CHARS:
                return title, cleaned

    for tag_name in ("script", "style", "noscript", "svg", "iframe"):
        for node in soup.find_all(tag_name):
            node.decompose()
    for noise_sel in (
        ".mw-editsection",
        ".navbox",
        ".vertical-navbox",
        "#toc",
        ".toc",
        "nav",
        "footer",
        "aside",
        ".sidebar",
        "#sidebar",
        ".advertisement",
        "#wm-ipp-base",
        "#donato",
    ):
        for node in soup.select(noise_sel):
            node.decompose()

    target_root: Any = None
    for sel in keep_selectors:
        found = soup.select_one(sel)
        if found is not None:
            target_root = found
            break
    if target_root is None and use_trafilatura:
        for sel in _GENERIC_MAIN_SELECTORS:
            found = soup.select_one(sel)
            if found is not None and _clean_whitespace(found.get_text("\n", strip=False)):
                target_root = found
                break
    if target_root is None:
        target_root = soup.body or soup

    return title, _clean_whitespace(target_root.get_text("\n", strip=False))


def _is_ptt_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return (
        host == "ptt.cc"
        or host.endswith(".ptt.cc")
        or host == "pttweb.tw"
        or host == "pttweb.cc"
        or host.endswith(".pttweb.cc")
        or host == "pttgamer.com"
        or host.endswith(".pttgamer.com")
    )


def _build_ptt_mirror_url(url: str) -> str | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {"www.ptt.cc", "ptt.cc"}:
        return None
    path = parsed.path or ""
    m_idx = re.match(r"^/bbs/([A-Za-z0-9_.-]+)(?:/index\d*\.html|/?)$", path)
    if m_idx:
        return f"https://www.pttweb.cc/bbs/{m_idx.group(1)}"
    m_art = re.match(r"^/bbs/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\.html$", path)
    if m_art:
        return f"https://www.pttweb.cc/bbs/{m_art.group(1)}/{m_art.group(2)}"
    return None


def _is_nga_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(
        host == d or host.endswith("." + d)
        for d in ("nga.178.com", "bbs.nga.cn", "ngabbs.com")
    )


def _is_zhihu_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "zhihu.com" or host.endswith(".zhihu.com")


def _is_gf2_bbs_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "gf2-bbs.exiliumgf.com" or host.endswith(".gf2-bbs.exiliumgf.com")


def _is_bilibili_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "bilibili.com" or host.endswith(".bilibili.com")


def _is_mediawiki_candidate(url: str) -> tuple[bool, list[str], str | None]:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "web.archive.org" or host.endswith(".archive.org"):
        return False, [], None
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    known_wiki_hosts = ("iopwiki.com", "gfwiki.org", "wiki.biligame.com", "moegirl.org.cn")
    is_known = any(host == d or host.endswith("." + d) for d in known_wiki_hosts)

    title: str | None = None
    api_candidates: list[str] = []
    origin = f"{parsed.scheme}://{parsed.netloc}"

    if "/wiki/" in path:
        prefix, page_part = path.split("/wiki/", 1)
        title = unquote(page_part.strip("/"))
        base = f"{origin}{prefix}"
        api_candidates.extend([f"{base}/w/api.php", f"{base}/api.php"])
    elif "title" in qs and qs["title"]:
        title = qs["title"][0]
        dir_prefix = path.rsplit("/", 1)[0]
        api_candidates.extend([f"{origin}{dir_prefix}/api.php", f"{origin}/api.php"])
    elif is_known and path.strip("/"):
        segs = [s for s in path.strip("/").split("/") if s]
        if host.endswith("wiki.biligame.com") and len(segs) >= 2:
            sub = segs[0]
            title = unquote("/".join(segs[1:]))
            api_candidates.append(f"{origin}/{sub}/api.php")
        elif segs:
            title = unquote("/".join(segs))
            api_candidates.extend([f"{origin}/w/api.php", f"{origin}/api.php"])

    dedup_apis = list(dict.fromkeys(api_candidates))
    return bool((is_known or "/wiki/" in path) and title and dedup_apis), dedup_apis, title


def _is_wiki_landing_redirect(orig_url: str, landed_url: str) -> bool:
    """检测 MediaWiki 短链在浏览器跳转后是否被 301 重定向到了站点首页（如 /wiki/IOP_Wiki）。"""
    is_mw, _apis, orig_title = _is_mediawiki_candidate(orig_url)
    if not is_mw or not orig_title:
        return False
    norm_orig = orig_title.strip("/").lower().replace(" ", "_")
    home_slugs = {"iop_wiki", "main_page", "首页", "主页"}
    if norm_orig in home_slugs:
        return False
    landed_path = (urlparse(landed_url).path or "").rstrip("/").lower()
    return landed_path == "" or any(landed_path.endswith("/" + hs) for hs in home_slugs)


def _strip_nga_rand(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.query:
        return url
    pairs = [
        (k, v)
        for k, v in parse_qs(parsed.query, keep_blank_values=True).items()
        if k.lower() != "rand"
    ]
    flat: list[tuple[str, str]] = []
    for k, vals in pairs:
        for v in vals:
            flat.append((k, v))
    return urlunparse(parsed._replace(query=urlencode(flat)))


def _extract_ptt_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    main = soup.select_one("#main-content, .e7-main-content, .article-content, article, main")
    if main is None:
        return _html_fragment_to_text(html)
    for tag in main.find_all(["script", "style"]):
        tag.decompose()
    return title, _clean_whitespace(main.get_text("\n", strip=False))


def _extract_nga_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    subj = soup.select_one("#postsubject0, h3")
    if subj and subj.get_text(strip=True):
        title = subj.get_text(" ", strip=True)

    posts = soup.select("[id^='postcontent'], .postcontent")
    if posts:
        parts: list[str] = []
        if title:
            parts.append(f"# {title}")
        for idx, p in enumerate(posts, start=1):
            for tag in p.find_all(["script", "style"]):
                tag.decompose()
            body = _clean_whitespace(p.get_text("\n", strip=False))
            if body:
                parts.append(f"[{idx}L]\n{body}")
        if parts:
            return title, "\n\n".join(parts)
    return _html_fragment_to_text(html)


def _extract_zhihu_text(html: str) -> tuple[str, str]:
    return _html_fragment_to_text(
        html,
        keep_selectors=(
            ".Post-RichTextContainer",
            ".RichContent-inner",
            ".Question-main",
            "article",
        ),
    )


def _extract_gf2_bbs_text(html: str) -> tuple[str, str]:
    return _html_fragment_to_text(
        html,
        keep_selectors=(
            ".article-content",
            ".post-content",
            ".ql-editor",
            ".rich-text",
            "article",
            "main",
        ),
    )


def _extract_bilibili_initial_state(html: str) -> tuple[str, str] | None:
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{)", html)
    if not m:
        return None
    start = m.start(1)
    try:
        state, _ = json.JSONDecoder().raw_decode(html[start:])
    except json.JSONDecodeError:
        return None
    if not isinstance(state, dict):
        return None

    read_info = state.get("readInfo")
    if isinstance(read_info, dict) and read_info.get("content"):
        title = str(read_info.get("title") or "").strip()
        _, body = _html_fragment_to_text(str(read_info["content"]))
        if body:
            return title, (f"# {title}\n\n{body}" if title else body)

    detail = state.get("detail")
    if isinstance(detail, dict):
        modules = detail.get("modules") or []
        parts: list[str] = []
        title = ""
        if isinstance(modules, list):
            for mod in modules:
                if not isinstance(mod, dict):
                    continue
                if isinstance(mod.get("module_title"), dict):
                    t_txt = str(mod["module_title"].get("text") or "").strip()
                    if t_txt:
                        title = title or t_txt
                        parts.append(f"# {t_txt}")
                mc = mod.get("module_content")
                if isinstance(mc, dict) and isinstance(mc.get("paragraphs"), list):
                    for para in mc["paragraphs"]:
                        if not isinstance(para, dict):
                            continue
                        text_obj = para.get("text") or {}
                        nodes = text_obj.get("nodes") if isinstance(text_obj, dict) else []
                        if isinstance(nodes, list):
                            line = "".join(
                                str((n.get("word") or {}).get("words") or "")
                                for n in nodes
                                if isinstance(n, dict)
                            ).strip()
                            if line:
                                parts.append(line)
        if parts:
            return title, _clean_whitespace("\n\n".join(parts))
    return None


def _http_get_with_ssrf_redirects(
    client: Any,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    use_curl_cffi: bool = False,
    proxy_checker: Callable[[str], bool] | None = None,
) -> tuple[int, str, bytes, dict[str, str]]:
    cur_url = validate_public_url(
        url, via_proxy=bool(proxy_checker(url)) if proxy_checker else False
    )
    for _ in range(MAX_REDIRECTS + 1):
        if use_curl_cffi:
            resp = client.get(
                cur_url, headers=headers, allow_redirects=False, timeout=TIER1_TIMEOUT_SEC
            )
        else:
            resp = client.get(cur_url, headers=headers, follow_redirects=False)
        status = int(resp.status_code)
        hdrs = {k.lower(): str(v) for k, v in resp.headers.items()}
        raw_bytes = bytes(resp.content)
        resp_url = str(resp.url)

        if status in {301, 302, 303, 307, 308}:
            loc = hdrs.get("location")
            if not loc:
                return status, resp_url, raw_bytes, hdrs
            next_url = urljoin(cur_url, loc)
            cur_url = validate_public_url(
                next_url, via_proxy=bool(proxy_checker(next_url)) if proxy_checker else False
            )
            continue
        return status, resp_url, raw_bytes, hdrs
    raise ValueError(f"重定向次数超过上限 ({MAX_REDIRECTS})")


def _should_escalate_to_browser(
    html: str,
    text: str,
    final_url: str,
    status_code: int,
    adapter: str = "",
) -> bool:
    clean_len = len(text.strip())
    if adapter == "bilibili_initial_state" and clean_len >= 30:
        return False
    low_html = html.lower()
    if _is_nga_url(final_url) and (
        "rand=" in final_url.lower()
        or "nga_guest" in low_html
        or "访客不能直接访问" in html
        or status_code == 403
    ):
        return True
    if _is_zhihu_url(final_url) and (status_code >= 400 or clean_len < 300):
        return True
    if status_code >= 400 and clean_len < 300:
        return True
    return bool(clean_len < 200 and any(marker in low_html for marker in _SPA_SHELL_MARKERS))


def _annotate_ruler_png(raw_png: bytes) -> bytes:
    if Image is None or ImageDraw is None or not raw_png:
        return raw_png
    try:
        with Image.open(BytesIO(raw_png)) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            for x in range(100, w, 100):
                draw.line([(x, 0), (x, h)], fill=(255, 80, 80, 95), width=1)
                draw.rectangle([(x + 2, 2), (x + 34, 15)], fill=(0, 0, 0, 150))
                draw.text((x + 4, 3), str(x), fill=(255, 230, 120, 230))
            for y in range(100, h, 100):
                draw.line([(0, y), (w, y)], fill=(80, 180, 255, 95), width=1)
                draw.rectangle([(2, y + 2), (34, y + 15)], fill=(0, 0, 0, 150))
                draw.text((4, y + 3), str(y), fill=(150, 235, 255, 230))
            merged = Image.alpha_composite(rgba, overlay)
            out = BytesIO()
            merged.convert("RGB").save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return raw_png


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    cap = max(200, int(max_chars))
    if len(text) <= cap:
        return text, False
    return text[:cap], True


# --- 拟人交互与自动过墙辅助 ---


def _bezier_points(
    x0: float, y0: float, x3: float, y3: float, steps: int
) -> list[tuple[float, float]]:
    dx, dy = x3 - x0, y3 - y0
    c1x = x0 + dx * random.uniform(0.2, 0.4) + random.uniform(-12, 12)
    c1y = y0 + dy * random.uniform(0.1, 0.4) + random.uniform(-10, 10)
    c2x = x0 + dx * random.uniform(0.6, 0.85) + random.uniform(-10, 10)
    c2y = y0 + dy * random.uniform(0.6, 0.9) + random.uniform(-8, 8)
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        u = i / steps
        t = 3 * u * u - 2 * u * u * u
        mt = 1.0 - t
        px = (mt**3) * x0 + 3 * (mt**2) * t * c1x + 3 * mt * (t**2) * c2x + (t**3) * x3
        py = (mt**3) * y0 + 3 * (mt**2) * t * c1y + 3 * mt * (t**2) * c2y + (t**3) * y3
        pts.append((px, py))
    return pts


def _human_click(page: Any, x: float, y: float) -> None:
    sx = max(5.0, x + random.uniform(-120, 120))
    sy = max(5.0, y + random.uniform(-80, 80))
    page.mouse.move(sx, sy)
    for px, py in _bezier_points(sx, sy, x, y, steps=random.randint(12, 20)):
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.008, 0.022))
    page.mouse.down()
    time.sleep(random.uniform(0.04, 0.11))
    page.mouse.up()


def _human_drag(page: Any, x1: float, y1: float, x2: float, y2: float) -> None:
    page.mouse.move(x1, y1)
    time.sleep(random.uniform(0.08, 0.16))
    page.mouse.down()
    time.sleep(random.uniform(0.05, 0.12))
    overshoot = random.uniform(3.0, 7.0) if x2 > x1 else -random.uniform(3.0, 7.0)
    steps = max(18, min(42, int(abs(x2 - x1) / 8)))
    for px, py in _bezier_points(x1, y1, x2 + overshoot, y2, steps=steps):
        page.mouse.move(px, py + random.uniform(-1.5, 1.5))
        time.sleep(random.uniform(0.008, 0.024))
    for px, py in _bezier_points(x2 + overshoot, y2, x2, y2, steps=6):
        page.mouse.move(px, py)
        time.sleep(random.uniform(0.015, 0.032))
    time.sleep(random.uniform(0.06, 0.14))
    page.mouse.up()


def _estimate_slider_gap_px(bg_png: bytes, slider_width: float) -> int | None:
    if Image is None or not bg_png:
        return None
    try:
        with Image.open(BytesIO(bg_png)) as im:
            gray = im.convert("L")
            w, h = gray.size
            if w < 120 or h < 60:
                return None
            pix = gray.load()
            start_x = max(int(slider_width) + 12, int(w * 0.22))
            end_x = int(w * 0.90)
            y0, y1 = int(h * 0.15), int(h * 0.85)
            best_x, best_score = None, -1.0
            for x in range(start_x, end_x):
                score = 0.0
                for y in range(y0, y1, 2):
                    score += abs(int(pix[x, y]) - int(pix[x - 2, y]))
                if score > best_score:
                    best_score = score
                    best_x = x
            return best_x
    except Exception:
        return None


def _safe_page_snapshot(
    page: Any,
    retries: int = 8,
    wait_ms: int = 600,
) -> tuple[str, str, str]:
    """导航期安全快照：容忍跳转途中 page.content()/title() 抛 navigating 异常。"""
    with contextlib.suppress(Exception):
        page.wait_for_load_state("domcontentloaded", timeout=5000)

    attempts = max(1, retries)
    for idx in range(attempts):
        try:
            cur_url = str(getattr(page, "url", "") or "")
            title = str(page.title() or "")
            html = str(page.content() or "")
            return cur_url, title, html
        except Exception as exc:
            msg = str(exc).lower()
            is_nav = (
                "navigating" in msg
                or "execution context was destroyed" in msg
                or "navigation" in msg
            )
            if idx + 1 < attempts:
                with contextlib.suppress(Exception):
                    page.wait_for_timeout(wait_ms)
                if is_nav:
                    with contextlib.suppress(Exception):
                        page.wait_for_load_state("domcontentloaded", timeout=5000)
                continue

    cur_url = str(getattr(page, "url", "") or "")
    title = ""
    html = ""
    with contextlib.suppress(Exception):
        title = str(page.title() or "")
    with contextlib.suppress(Exception):
        html = str(page.content() or "")
    return cur_url, title, html


def _build_nga_mirror_url(url: str) -> str | None:
    cleaned = _strip_nga_rand(url)
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host not in {"bbs.nga.cn", "nga.178.com"}:
        return None
    netloc = f"ngabbs.com:{parsed.port}" if parsed.port else "ngabbs.com"
    return urlunparse(parsed._replace(netloc=netloc))


def _safe_stop_and_goto(page: Any, dest_url: str, *, wait_ms: int = 1800) -> str:
    with contextlib.suppress(Exception):
        page.evaluate("window.stop()")
    with contextlib.suppress(Exception):
        page.goto(dest_url, wait_until="domcontentloaded", timeout=TIER2_TIMEOUT_MS)
        page.wait_for_timeout(wait_ms)
    return str(getattr(page, "url", "") or dest_url)


def _click_nga_guest_link(page: Any) -> bool:
    selectors = (
        "a[onclick*='g()']",
        "a:has-text('可点此链接')",
        "a:has-text('点击这里')",
        "a:has-text('继续访问')",
        "a:has-text('访客')",
        "a[style*='color:blue'], a[style*='color:#00']",
        "a[href*='read.php']",
        "a[href*='thread.php']",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                box = loc.bounding_box()
                if box:
                    _human_click(
                        page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    )
                else:
                    loc.click(timeout=2000)
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("domcontentloaded", timeout=6000)
                page.wait_for_timeout(1800)
                return True
        except Exception:
            continue
    return False


def _has_nga_guest_prompt(html: str, cur_url: str) -> bool:
    return (
        "访客不能直接访问" in html
        or bool(re.search(r"error\s*:\s*15\b", html, flags=re.IGNORECASE))
        or bool(re.search(r"可能需要\s*\[?登录\]?\s*后访问", html))
        or "guestJs" in html
        or "rand=" in cur_url.lower()
    )


def _is_nga_hard_restricted_html(html: str) -> bool:
    return "postcontent" not in html and any(
        pat in html for pat in _NGA_HARD_RESTRICTED_PATTERNS
    )


def _try_nga_guest_flow(page: Any, cur_url: str, *, clean_url: str | None = None) -> str:
    if not _is_nga_url(cur_url):
        return cur_url
    snap_url, _, html = _safe_page_snapshot(page)
    cur_url = snap_url or cur_url
    if not html or _is_nga_hard_restricted_html(html) or not _has_nga_guest_prompt(html, cur_url):
        return cur_url

    target_clean = clean_url or _strip_nga_rand(cur_url)
    if _click_nga_guest_link(page):
        new_url, _, new_html = _safe_page_snapshot(page)
        if "postcontent" in new_html:
            return new_url or cur_url
        if (new_url or str(getattr(page, "url", "") or "")) != target_clean:
            _safe_stop_and_goto(page, target_clean, wait_ms=1500)
            recheck_url, _, new_html = _safe_page_snapshot(page)
            if "postcontent" in new_html or _is_nga_hard_restricted_html(new_html):
                return recheck_url or target_clean
    else:
        with contextlib.suppress(Exception):
            page.wait_for_timeout(1800)
            if target_clean != cur_url:
                _safe_stop_and_goto(page, target_clean, wait_ms=1200)
            else:
                page.reload(wait_until="domcontentloaded", timeout=10000)
                page.wait_for_timeout(1200)
        recheck_url, _, new_html = _safe_page_snapshot(page)
        if "postcontent" in new_html or _is_nga_hard_restricted_html(new_html):
            return recheck_url or target_clean

    mirror_url = _build_nga_mirror_url(target_clean)
    if mirror_url:
        _safe_stop_and_goto(page, mirror_url, wait_ms=1800)
        m_url, _, mirror_html = _safe_page_snapshot(page)
        if "postcontent" in mirror_html or _is_nga_hard_restricted_html(mirror_html):
            return m_url or mirror_url
        if _has_nga_guest_prompt(mirror_html, mirror_url) and _click_nga_guest_link(page):
            after_url, _, after_html = _safe_page_snapshot(page)
            if (
                "postcontent" not in after_html
                and (after_url or str(getattr(page, "url", "") or "")) != mirror_url
            ):
                _safe_stop_and_goto(page, mirror_url, wait_ms=1500)
                after_url, _, _ = _safe_page_snapshot(page)
            return after_url or mirror_url
        return m_url or mirror_url

    return str(getattr(page, "url", "") or target_clean)


def _try_dismiss_overlays(page: Any, url: str) -> None:
    for sel in _OVERLAY_CLOSE_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=800)
                page.wait_for_timeout(250)
        except Exception:
            continue

    if _is_zhihu_url(url):
        with contextlib.suppress(Exception):
            page.evaluate(
                """() => {
                    document.querySelectorAll('.Modal-wrapper, .SignFlowModal, .Modal-backdrop')
                        .forEach(el => el.remove());
                    document.documentElement.style.overflow = 'auto';
                    if (document.body) document.body.style.overflow = 'auto';
                }"""
            )
            page.wait_for_timeout(300)


def _is_cf_challenge_page(title: str, html: str) -> bool:
    title_low = title.lower()
    html_low = html[:30000].lower()
    if any(m in title_low for m in _CF_CHALLENGE_TITLE_MARKERS):
        return True
    if (
        "challenges.cloudflare.com" in html_low
        or "cf-turnstile" in html_low
        or "/cdn-cgi/challenge-platform" in html_low
        or "正在进行安全验证" in html_low
        or "正在验证您是否是真人" in html_low
    ):
        _, body = _html_fragment_to_text(html)
        if (
            len(body.strip()) < 400
            or "challenges.cloudflare.com" in html_low
            or "cf-turnstile" in html_low
        ):
            return True
    return bool(
        any(m in html_low for m in _CF_TRANSITION_BODY_MARKERS)
        and len(_html_fragment_to_text(html)[1].strip()) < 400
    )


def _is_cf_passing_transition(title: str, html: str) -> bool:
    combined = f"{title}\n{html[:30000]}".lower()
    return any(m in combined for m in _CF_PASSING_MARKERS)


def _wait_for_cf_redirect(page: Any, *, max_wait_ms: int = 15000, poll_ms: int = 500) -> bool:
    waited = 0
    while waited < max_wait_ms:
        with contextlib.suppress(Exception):
            page.wait_for_timeout(poll_ms)
        waited += poll_ms
        _cur_url, cur_title, cur_html = _safe_page_snapshot(page, retries=2, wait_ms=250)
        if not cur_html.strip():
            continue
        if _is_cf_soft_hang(cur_html):
            return False
        if not _is_cf_challenge_page(cur_title, cur_html):
            return True
    return False


def _try_cloudflare_turnstile(page: Any, *, click_wait_ms: int = 7000) -> bool:
    _, title, html = _safe_page_snapshot(page)
    if not html or not _is_cf_challenge_page(title, html):
        return False

    if _is_cf_passing_transition(title, html):
        return _wait_for_cf_redirect(page, max_wait_ms=10000, poll_ms=500)

    with contextlib.suppress(Exception):
        page.wait_for_timeout(2000)
    _, title_after, html_after = _safe_page_snapshot(page)
    if html_after and not _is_cf_challenge_page(title_after, html_after):
        return True
    if _is_cf_passing_transition(title_after, html_after):
        return _wait_for_cf_redirect(page, max_wait_ms=10000, poll_ms=500)

    for _ in range(2):
        _, cur_title, cur_html = _safe_page_snapshot(page)
        if cur_html and not _is_cf_challenge_page(cur_title, cur_html):
            return True
        if _is_cf_passing_transition(cur_title, cur_html):
            return _wait_for_cf_redirect(page, max_wait_ms=10000, poll_ms=500)

        clicked = False
        iframe_selectors = (
            "iframe[src*='challenges.cloudflare.com']",
            "iframe[src*='turnstile']",
            ".cf-turnstile iframe",
            "div.cf-turnstile",
        )
        for sel in iframe_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    box = loc.bounding_box()
                    if box and box["width"] > 20 and box["height"] > 20:
                        cx = box["x"] + min(30.0, box["width"] * 0.16) + random.uniform(-3, 3)
                        cy = box["y"] + box["height"] * 0.5 + random.uniform(-3, 3)
                        _human_click(page, cx, cy)
                        clicked = True
                        break
            except Exception:
                continue

        if not clicked:
            for frame in getattr(page, "frames", []):
                f_url = str(getattr(frame, "url", "") or "").lower()
                if "challenges.cloudflare.com" in f_url or "turnstile" in f_url:
                    try:
                        cb = frame.locator("input[type='checkbox'], .cb-i, label").first
                        if cb.count() > 0:
                            box = cb.bounding_box()
                            if box:
                                _human_click(
                                    page,
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                clicked = True
                                break
                    except Exception:
                        continue

        if _wait_for_cf_redirect(page, max_wait_ms=click_wait_ms, poll_ms=500):
            return True
        if not clicked:
            break

    _, final_title, final_html = _safe_page_snapshot(page)
    if _is_cf_passing_transition(final_title, final_html):
        return _wait_for_cf_redirect(page, max_wait_ms=8000, poll_ms=500)
    return bool(final_html and not _is_cf_challenge_page(final_title, final_html))


def _try_dom_or_slider_challenge(page: Any) -> bool:
    with contextlib.suppress(Exception):
        code_el = page.locator("[data-captcha], [data-code], #captcha_code, .captcha-code").first
        inp_el = page.locator("input[name*='captcha'], input[placeholder*='验证码']").first
        if code_el.count() > 0 and inp_el.count() > 0 and inp_el.is_visible():
            code = (
                code_el.get_attribute("data-captcha")
                or code_el.get_attribute("data-code")
                or code_el.inner_text()
            )
            code = str(code or "").strip()
            if 3 <= len(code) <= 8:
                inp_el.fill(code)
                inp_el.press("Enter")
                page.wait_for_timeout(1500)
                return True

    slider_selectors = (
        ".nc_iconfont.btn_slide",
        ".geetest_slider_button",
        ".yidun_slider",
        "[class*='slider-btn']",
        "[class*='slide-btn']",
    )
    for sel in slider_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible():
                continue
            box = btn.bounding_box()
            if not box:
                continue
            sx = box["x"] + box["width"] / 2
            sy = box["y"] + box["height"] / 2

            if "nc_iconfont" in sel:
                track = page.locator("#nc_1_n1t, .nc_scale").first
                tbox = track.bounding_box() if track.count() > 0 else None
                dist = (tbox["width"] - box["width"]) if tbox else 260.0
                _human_drag(page, sx, sy, sx + dist, sy)
                page.wait_for_timeout(1800)
                return True

            canvas = page.locator(
                ".geetest_canvas_bg, .yidun_bg-img, canvas[class*='captcha'], img[class*='bg']"
            ).first
            if canvas.count() > 0 and canvas.is_visible():
                bg_png = bytes(canvas.screenshot(type="png"))
                gap_x = _estimate_slider_gap_px(bg_png, box["width"])
                if gap_x:
                    _human_drag(page, sx, sy, sx + float(gap_x), sy)
                    page.wait_for_timeout(1800)
                    return True
        except Exception:
            continue
    return False


def _launch_cf_headed_clearance_browser(
    repo_root: Path,
    url: str,
    *,
    proxy: dict[str, str] | None = None,
    extract_fn: Callable[[str, str], tuple[str, str, str]],
) -> dict[str, Any] | None:
    """用屏外有头 Chrome 静默拿取 cf_clearance 及匹配 UA 并提取当前页正文。"""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        from playwright.sync_api import sync_playwright  # type: ignore[no-redef]

    tmp_profile = Path(tempfile.mkdtemp(prefix="gfl_cf_headed_"))
    pw = sync_playwright().start()
    ctx: Any = None
    try:
        base_kwargs: dict[str, Any] = {
            "headless": False,
            "no_viewport": True,
            "args": ["--window-position=-2400,-2400", "--window-size=1280,800"],
        }
        if proxy:
            base_kwargs["proxy"] = proxy
        try:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(tmp_profile),
                channel="chrome",
                **base_kwargs,
            )
        except Exception:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(tmp_profile),
                **base_kwargs,
            )

        page = ctx.new_page()
        real_ua = ""
        with contextlib.suppress(Exception):
            real_ua = str(page.evaluate("() => navigator.userAgent") or "").strip()

        page.goto(url, wait_until="domcontentloaded", timeout=TIER2_TIMEOUT_MS)
        with contextlib.suppress(Exception):
            page.wait_for_timeout(2000)

        _try_cloudflare_turnstile(page, click_wait_ms=10000)
        _try_dismiss_overlays(page, str(getattr(page, "url", "") or url))
        snap_url, title, html = _safe_page_snapshot(page)
        cur_url = snap_url or url
        adapter, ext_title, ext_text = extract_fn(cur_url, html)
        if not ext_text.strip():
            with contextlib.suppress(Exception):
                ext_text = _clean_whitespace(str(page.inner_text("body") or ""))
        final_title = ext_title or title
        still_blocked, _ = detect_captcha_or_block(cur_url, final_title, html, ext_text)
        if still_blocked or not ext_text.strip():
            return None

        raw_cookies = list(ctx.cookies())
        cur_host = urlparse(cur_url).hostname or urlparse(url).hostname or ""
        return {
            "url": cur_url,
            "adapter": adapter,
            "title": final_title,
            "text": ext_text,
            "cookies": raw_cookies,
            "host": cur_host,
            "user_agent": real_ua,
        }
    except Exception:
        return None
    finally:
        if ctx is not None:
            with contextlib.suppress(Exception):
                ctx.close()
        with contextlib.suppress(Exception):
            pw.stop()
        if tmp_profile is not None:
            shutil.rmtree(tmp_profile, ignore_errors=True)


_ORIGINAL_LAUNCH_CF_HEADED = _launch_cf_headed_clearance_browser


def _get_playwright_context(
    repo_root: Path,
    proxy: dict[str, str] | None = None,
) -> tuple[Any, Any]:
    """启动持久化浏览器上下文（优先 patchright 反检测内核，优雅退回 playwright）。"""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        from playwright.sync_api import sync_playwright  # type: ignore[no-redef]

    profile_dir = repo_root / ".cache" / "web_browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    headless = os.environ.get("GFL_WEB_HEADLESS", "1").strip() != "0"
    if not headless and not _has_desktop_display():
        warnings.warn(
            "当前无图形桌面环境（DISPLAY/WAYLAND_DISPLAY 未设置），已自动回退为 headless 模式。",
            RuntimeWarning,
            stacklevel=2,
        )
        headless = True

    pw = sync_playwright().start()
    launch_args: list[str] = []
    if headless:
        launch_args.extend(["--headless=new", "--window-size=1280,800"])
    if _is_linux_root_or_container():
        launch_args.extend(["--no-sandbox", "--disable-dev-shm-usage"])

    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "no_viewport": True,
    }
    if launch_args:
        launch_kwargs["args"] = launch_args
    if proxy:
        launch_kwargs["proxy"] = proxy

    if _has_system_chrome():
        try:
            ctx = pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
            return pw, ctx
        except Exception:
            pass
    try:
        ctx = pw.chromium.launch_persistent_context(**launch_kwargs)
    except Exception:
        fallback_kwargs = {k: v for k, v in launch_kwargs.items() if k != "args"}
        ctx = pw.chromium.launch_persistent_context(**fallback_kwargs)
    return pw, ctx


@dataclass
class _BrowserSession:
    session_id: str
    page: Any
    url: str
    created_at: float
    last_used_at: float


class WebPageSessionManager:
    """线程安全的 Tier 1/2/3 网页抓取、交互与本地登录抓证管理器。"""

    def __init__(
        self,
        *,
        repo_root: Path,
        max_sessions: int = MAX_SESSIONS,
        session_ttl_sec: float = SESSION_TTL_SEC,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.max_sessions = max(1, int(max_sessions))
        self.session_ttl_sec = max(1.0, float(session_ttl_sec))
        self.http_transport = http_transport

        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gfl-web-pw")
        self._pw: Any = None
        self._context: Any = None
        self._context_proxy_sig: tuple[str, str] | None = None
        self._sessions: OrderedDict[str, _BrowserSession] = OrderedDict()

    def _run_on_pw_thread(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return self._executor.submit(fn, *args, **kwargs).result()

    def _ensure_context_on_pw_thread(self) -> Any:
        browser_proxy = None if self.http_transport is not None else _resolve_browser_proxy()
        cur_sig = (
            (browser_proxy.get("server", ""), browser_proxy.get("bypass", ""))
            if browser_proxy
            else None
        )
        if self._context is not None:
            if cur_sig == self._context_proxy_sig:
                return self._context
            self._release_context_on_pw_thread()

        sig = inspect.signature(_get_playwright_context)
        if "proxy" in sig.parameters:
            pw, ctx = _get_playwright_context(self.repo_root, proxy=browser_proxy)
        else:
            pw, ctx = _get_playwright_context(self.repo_root)
        self._pw = pw
        self._context = ctx
        self._context_proxy_sig = cur_sig
        return ctx

    def _release_context_on_pw_thread(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for sess in items:
            self._close_session_obj_on_pw_thread(sess)
        if self._context is not None:
            with contextlib.suppress(Exception):
                self._context.close()
            self._context = None
        if self._pw is not None:
            with contextlib.suppress(Exception):
                self._pw.stop()
            self._pw = None
        self._context_proxy_sig = None

    def _sync_clearance_cookies_on_pw_thread(
        self,
        host: str,
        user_agent: str | None = None,
    ) -> None:
        """将浏览器刚通过的通行证 Cookie（如 cf_clearance/guestJs）反哺给本地配置。"""
        if self._context is None or not host:
            return
        with contextlib.suppress(Exception):
            raw_cookies = self._context.cookies()
            grouped = _filter_cookies_for_hosts(
                list(raw_cookies), {host}, only_whitelist_names=True
            )
            meta_update: dict[str, Any] | None = None
            clean_ua = str(user_agent or "").strip()
            if clean_ua:
                meta_update = {
                    f"ua:{_root_domain(host)}": clean_ua,
                    "browser_ua": clean_ua,
                }
            if grouped or meta_update:
                save_local_cookies(self.repo_root, grouped, meta_update=meta_update)

    def _close_session_obj_on_pw_thread(self, sess: _BrowserSession) -> None:
        with contextlib.suppress(Exception):
            sess.page.close()

    def _reap_expired_on_pw_thread(self, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        expired_objs: list[_BrowserSession] = []
        with self._lock:
            to_del = [
                sid
                for sid, sess in self._sessions.items()
                if (cur - sess.last_used_at) > self.session_ttl_sec
            ]
            for sid in to_del:
                expired_objs.append(self._sessions.pop(sid))
        for sess in expired_objs:
            self._close_session_obj_on_pw_thread(sess)

    def _register_session_on_pw_thread(self, page: Any, url: str) -> str:
        self._reap_expired_on_pw_thread()
        evicted: list[_BrowserSession] = []
        sid = uuid.uuid4().hex[:12]
        now = time.monotonic()
        with self._lock:
            while len(self._sessions) >= self.max_sessions:
                _, old_sess = self._sessions.popitem(last=False)
                evicted.append(old_sess)
            self._sessions[sid] = _BrowserSession(
                session_id=sid,
                page=page,
                url=url,
                created_at=now,
                last_used_at=now,
            )
        for old_sess in evicted:
            self._close_session_obj_on_pw_thread(old_sess)
        return sid

    def active_session_ids(self) -> list[str]:
        self._run_on_pw_thread(self._reap_expired_on_pw_thread)
        with self._lock:
            return list(self._sessions.keys())

    def login_and_capture_cookies(self, url: str, *, timeout_sec: int = 180) -> dict[str, Any]:
        """释放当前无头浏览器锁并弹出可见登录窗，用户登录关窗后自动收割 Cookie。"""

        def _do_login() -> dict[str, Any]:
            self._release_context_on_pw_thread()
            return capture_site_auth(
                self.repo_root,
                url,
                timeout_sec=timeout_sec,
                use_persistent_profile=True,
            )

        return self._run_on_pw_thread(_do_login)

    def close_all(self) -> None:
        with contextlib.suppress(Exception):
            self._run_on_pw_thread(self._release_context_on_pw_thread)
        self._executor.shutdown(wait=False)

    def _extract_by_site(self, url: str, html: str) -> tuple[str, str, str]:
        if _is_ptt_url(url):
            title, text = _extract_ptt_text(html)
            return "ptt", title, text
        if _is_bilibili_url(url):
            bili = _extract_bilibili_initial_state(html)
            if bili is not None:
                return "bilibili_initial_state", bili[0], bili[1]
        if _is_nga_url(url):
            title, text = _extract_nga_text(html)
            return "nga", title, text
        if _is_zhihu_url(url):
            title, text = _extract_zhihu_text(html)
            return "zhihu", title, text
        if _is_gf2_bbs_url(url):
            title, text = _extract_gf2_bbs_text(html)
            return "gf2_official_bbs", title, text
        title, text = _html_fragment_to_text(html, use_trafilatura=True)
        return "generic_html", title, text

    def _try_mediawiki_api(
        self,
        client: Any,
        url: str,
        *,
        use_curl_cffi: bool,
        via_proxy: bool = False,
        user_agent: str = USER_AGENT,
    ) -> dict[str, Any] | None:
        is_mw, api_urls, page_title = _is_mediawiki_candidate(url)
        if not is_mw or not page_title:
            return None
        headers = {"User-Agent": user_agent or USER_AGENT, "Accept": "application/json"}
        params = {
            "action": "parse",
            "page": page_title,
            "prop": "text|displaytitle",
            "format": "json",
            "redirects": 1,
        }
        for api_url in api_urls:
            try:
                validate_public_url(api_url, via_proxy=via_proxy)
                if use_curl_cffi:
                    resp = client.get(
                        api_url,
                        params=params,
                        headers=headers,
                        allow_redirects=False,
                        timeout=TIER1_TIMEOUT_SEC,
                    )
                else:
                    resp = client.get(
                        api_url, params=params, headers=headers, follow_redirects=False
                    )
                if int(resp.status_code) != 200:
                    continue
                payload = resp.json()
                parse_obj = payload.get("parse") if isinstance(payload, dict) else None
                if not isinstance(parse_obj, dict):
                    continue
                frag = (parse_obj.get("text") or {}).get("*")
                if not frag:
                    continue
                raw_title = str(
                    parse_obj.get("displaytitle") or parse_obj.get("title") or page_title
                )
                clean_title = BeautifulSoup(raw_title, "html.parser").get_text(" ", strip=True)
                _, body = _html_fragment_to_text(str(frag))
                if len(body.strip()) >= 80:
                    return {
                        "adapter": "mediawiki_api",
                        "title": clean_title,
                        "text": f"# {clean_title}\n\n{body}" if clean_title else body,
                        "status_code": 200,
                        "final_url": url,
                    }
            except Exception:
                continue
        return None

    def _fetch_tier1(self, url: str) -> dict[str, Any]:
        target_url = _strip_nga_rand(url) if _is_nga_url(url) else url
        host = urlparse(target_url).hostname or ""
        cookies = load_local_cookies(self.repo_root, host)
        if _is_ptt_url(target_url):
            cookies.setdefault("over18", "1")
        effective_ua = _load_saved_user_agent(self.repo_root, host)

        headers = {
            "User-Agent": effective_ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

        use_mock_transport = self.http_transport is not None
        proxy_info = None if use_mock_transport else detect_system_proxy()
        proxy_url = (
            None
            if use_mock_transport
            else _resolve_proxy_for_url(target_url, for_browser=False, proxy_info=proxy_info)
        )

        use_curl = curl_requests is not None and not use_mock_transport
        if use_curl:
            curl_kwargs: dict[str, Any] = {"impersonate": "chrome131", "trust_env": False}
            if proxy_url:
                curl_kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
            client_cm: Any = curl_requests.Session(**curl_kwargs)
            for k, v in cookies.items():
                client_cm.cookies.set(k, v)
        else:
            client_kwargs: dict[str, Any] = {
                "timeout": TIER1_TIMEOUT_SEC,
                "cookies": cookies,
                "trust_env": False,
            }
            if use_mock_transport:
                client_kwargs["transport"] = self.http_transport
            elif proxy_url:
                client_kwargs["proxy"] = proxy_url
            client_cm = httpx.Client(**client_kwargs)

        def _proxy_checker(cand_url: str) -> bool:
            if use_mock_transport:
                return False
            return bool(
                _resolve_proxy_for_url(cand_url, for_browser=False, proxy_info=proxy_info)
            )

        with client_cm as client:
            mw = self._try_mediawiki_api(
                client,
                target_url,
                use_curl_cffi=use_curl,
                via_proxy=bool(proxy_url),
                user_agent=effective_ua,
            )
            if mw is not None:
                return {
                    "ok": True,
                    "tier": "tier1_http",
                    "adapter": mw["adapter"],
                    "url": mw["final_url"],
                    "title": mw["title"],
                    "text": mw["text"],
                    "html": "",
                    "status_code": mw["status_code"],
                    "needs_js": False,
                    "blocked": False,
                    "reason": "",
                }

            status, final_url, raw_bytes, resp_hdrs = _http_get_with_ssrf_redirects(
                client,
                target_url,
                headers=headers,
                use_curl_cffi=use_curl,
                proxy_checker=_proxy_checker,
            )
            html = _decode_html_bytes(raw_bytes, resp_hdrs.get("content-type"), final_url)

            if _is_nga_url(final_url) and "postcontent" not in html:
                m_guest = re.search(r"guestJs=([^;'\"\s]+)", html)
                if m_guest:
                    guest_js_val = m_guest.group(1).strip()
                    client.cookies.set("guestJs", guest_js_val)
                    with contextlib.suppress(Exception):
                        client.cookies.delete("lastpath")
                    if not use_mock_transport:
                        time.sleep(0.5)
                    base_clean = _strip_nga_rand(final_url)
                    sep = "&" if "?" in base_clean else "?"
                    rand_url = f"{base_clean}{sep}rand={random.randint(100, 999)}"
                    retry_headers = {**headers, "Referer": final_url}
                    status2, final_url2, raw_bytes2, resp_hdrs2 = _http_get_with_ssrf_redirects(
                        client,
                        rand_url,
                        headers=retry_headers,
                        use_curl_cffi=use_curl,
                        proxy_checker=_proxy_checker,
                    )
                    html2 = _decode_html_bytes(
                        raw_bytes2, resp_hdrs2.get("content-type"), final_url2
                    )
                    if status2 < 400 and "postcontent" in html2:
                        status = status2
                        final_url = _strip_nga_rand(final_url2)
                        html = html2

            adapter, title, text = self._extract_by_site(final_url, html)
            blocked, reason = detect_captcha_or_block(
                final_url, title, html, text, status_code=status
            )
            needs_js = blocked or _should_escalate_to_browser(
                html, text, final_url, status, adapter=adapter
            )
            return {
                "ok": (not blocked) and status < 400,
                "tier": "tier1_http",
                "adapter": adapter,
                "url": final_url,
                "title": title,
                "text": text,
                "html": html,
                "status_code": status,
                "needs_js": needs_js,
                "blocked": blocked,
                "reason": reason,
            }

    def _fetch_tier2_on_pw_thread(
        self,
        url: str,
        max_chars: int,
    ) -> tuple[dict[str, Any], bytes | None]:
        clean_url = _strip_nga_rand(url) if _is_nga_url(url) else url
        use_mock_transport = self.http_transport is not None

        def _via_browser_proxy(target: str) -> bool:
            if use_mock_transport:
                return False
            return bool(_resolve_proxy_for_url(target, for_browser=True))

        validate_public_url(clean_url, via_proxy=_via_browser_proxy(clean_url))
        ctx = self._ensure_context_on_pw_thread()
        host = urlparse(clean_url).hostname or ""
        local_cookies = load_local_cookies(self.repo_root, host)
        if _is_ptt_url(clean_url):
            local_cookies.setdefault("over18", "1")
        if local_cookies:
            cookie_objs = [
                {"name": k, "value": v, "url": clean_url} for k, v in local_cookies.items()
            ]
            with contextlib.suppress(Exception):
                ctx.add_cookies(cookie_objs)

        page = ctx.new_page()
        try:
            resp = page.goto(clean_url, wait_until="domcontentloaded", timeout=TIER2_TIMEOUT_MS)
            status_code = resp.status if resp is not None else 200
            with contextlib.suppress(Exception):
                page.wait_for_timeout(1000)

            cur_url = str(page.url or clean_url)
            validate_public_url(cur_url, via_proxy=_via_browser_proxy(cur_url))

            cur_url = _try_nga_guest_flow(page, cur_url, clean_url=clean_url)
            _try_dismiss_overlays(page, cur_url)
            _try_cloudflare_turnstile(page)
            _try_dom_or_slider_challenge(page)
            _try_dismiss_overlays(page, cur_url)

            snap_url, title, html = _safe_page_snapshot(page)
            cur_url = snap_url or str(page.url or cur_url)
            validate_public_url(cur_url, via_proxy=_via_browser_proxy(cur_url))
            adapter, ext_title, ext_text = self._extract_by_site(cur_url, html)
            if not ext_text.strip():
                with contextlib.suppress(Exception):
                    ext_text = _clean_whitespace(str(page.inner_text("body") or ""))
            final_title = ext_title or title

            eff_status = 200 if len(ext_text.strip()) >= 300 else status_code
            still_blocked, reason = detect_captcha_or_block(
                cur_url, final_title, html, ext_text, status_code=eff_status
            )
            if still_blocked and (
                _is_cf_soft_hang(html, ext_text)
                or (
                    reason == "captcha_or_anti_bot_gate"
                    and _is_cf_passing_transition(final_title, f"{html}\n{ext_text}")
                )
            ):
                reason = "cloudflare_soft_hang"

            clipped_text, truncated = _truncate_text(ext_text, max_chars)

            # Cloudflare Soft-Hang（假通过真卡死）、纯网关限流或 NGA 硬权限，绝不诱导模型无效交互
            if still_blocked and reason in {
                "cloudflare_soft_hang",
                "ip_or_account_rate_limited_40362",
                "nga_hard_restricted",
            }:
                with contextlib.suppress(Exception):
                    page.close()
                if reason == "cloudflare_soft_hang":
                    return (
                        {
                            "ok": False,
                            "tier": "tier2_browser",
                            "adapter": adapter,
                            "url": cur_url,
                            "title": final_title,
                            "text": clipped_text,
                            "char_count": len(clipped_text),
                            "truncated": truncated,
                            "blocked": True,
                            "needs_interaction": False,
                            "reason": "cloudflare_soft_hang",
                            "session_id": None,
                        },
                        None,
                    )
                login_cmd_url = (
                    "https://bbs.nga.cn" if reason == "nga_hard_restricted" else cur_url
                )
                return (
                    {
                        "ok": False,
                        "tier": "tier2_browser",
                        "adapter": adapter,
                        "url": cur_url,
                        "title": final_title,
                        "text": clipped_text,
                        "char_count": len(clipped_text),
                        "truncated": truncated,
                        "blocked": True,
                        "needs_interaction": False,
                        "reason": reason,
                        "session_id": None,
                        "next_action": (
                            "禁止就此停手或继续等待本页：请立即切换检索词、排除当前受阻域名，"
                            "转向 IOP Wiki / GF Wiki / PTT 镜像 / 官方社区 / B站专栏"
                            "继续完成至少 2 轮交叉追搜。"
                        ),
                        "login_hint": (
                            f"该站点触发访问权限/风控 ({reason})。可由用户在本地运行 "
                            f"`python -m gfl_mcp.web_fetcher login {login_cmd_url}` "
                            "弹窗登录后保存 Cookie，或改用其他公开镜像源。"
                        ),
                    },
                    None,
                )

            raw_png = bytes(page.screenshot(type="png", full_page=False))
            annotated_png = _annotate_ruler_png(raw_png)
            sid = self._register_session_on_pw_thread(page, cur_url)

            if still_blocked:
                if reason == "nga_login_required_error15":
                    hint = (
                        "NGA 当前仍停留在访客/登录引导界面（已保留活跃会话并附上 100px 标尺"
                        "截图）。请看图调用 interact_web_page(session_id, ...) 继续点击或排查，"
                        "也可切换检索词改用 IOP Wiki / GF Wiki / PTT 镜像 / 官方社区 / "
                        "B站专栏；如需登录可由用户在本地运行 "
                        "`python -m gfl_mcp.web_fetcher login https://bbs.nga.cn`。"
                    )
                else:
                    hint = (
                        "页面停留在验证或交互拦截界面，已保活会话并附上 100px 标尺截图。"
                        "请看图后调用 interact_web_page(session_id, ...) 解锁正文，"
                        "若需账号登录可提示用户运行 "
                        "`python -m gfl_mcp.web_fetcher login <url>`。"
                    )
                return (
                    {
                        "ok": False,
                        "tier": "tier2_browser",
                        "adapter": adapter,
                        "url": cur_url,
                        "title": final_title,
                        "text": clipped_text,
                        "char_count": len(clipped_text),
                        "truncated": truncated,
                        "blocked": True,
                        "needs_interaction": True,
                        "reason": reason,
                        "session_id": sid,
                        "hint": hint,
                    },
                    annotated_png,
                )

            # 通行成功后顺手把 cf_clearance/guestJs 及真实 UA 同步回本地配置
            browser_ua: str | None = None
            with contextlib.suppress(Exception):
                browser_ua = str(page.evaluate("() => navigator.userAgent") or "").strip() or None
            self._sync_clearance_cookies_on_pw_thread(
                urlparse(cur_url).hostname or host,
                user_agent=browser_ua,
            )
            return (
                {
                    "ok": True,
                    "tier": "tier2_browser",
                    "adapter": adapter,
                    "url": cur_url,
                    "title": final_title,
                    "text": clipped_text,
                    "char_count": len(clipped_text),
                    "truncated": truncated,
                    "blocked": False,
                    "needs_interaction": False,
                    "reason": "",
                    "session_id": sid,
                },
                annotated_png,
            )
        except Exception as exc:
            with contextlib.suppress(Exception):
                page.close()
            raise exc

    def _close_session_by_id_on_pw_thread(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is not None:
            self._close_session_obj_on_pw_thread(sess)

    def _try_cf_headed_clearance(self, url: str, max_chars: int) -> dict[str, Any] | None:
        if not _has_desktop_display():
            return None
        use_mock = self.http_transport is not None
        if use_mock and _launch_cf_headed_clearance_browser is _ORIGINAL_LAUNCH_CF_HEADED:
            return None
        browser_proxy = None if use_mock else _resolve_browser_proxy()
        clean_url = validate_public_url(url, via_proxy=bool(browser_proxy))

        def _run_headed_on_pw() -> dict[str, Any] | None:
            self._release_context_on_pw_thread()
            return _launch_cf_headed_clearance_browser(
                self.repo_root,
                clean_url,
                proxy=browser_proxy,
                extract_fn=self._extract_by_site,
            )

        res = self._run_on_pw_thread(_run_headed_on_pw)
        if not res:
            return None

        cur_url = str(res.get("url") or clean_url)
        host = str(res.get("host") or urlparse(cur_url).hostname or "")
        raw_cookies = list(res.get("cookies") or [])
        ua = str(res.get("user_agent") or "").strip()
        grouped = _filter_cookies_for_hosts(raw_cookies, {host}, only_whitelist_names=True)
        meta_update: dict[str, Any] | None = None
        if ua:
            meta_update = {f"ua:{_root_domain(host)}": ua, "browser_ua": ua}
        if grouped or meta_update:
            save_local_cookies(self.repo_root, grouped, meta_update=meta_update)

        if _is_wiki_landing_redirect(clean_url, cur_url):
            with contextlib.suppress(Exception):
                t1_retry = self._fetch_tier1(clean_url)
                if (
                    t1_retry.get("ok")
                    and not t1_retry.get("blocked")
                    and str(t1_retry.get("text") or "").strip()
                ):
                    clipped_r, trunc_r = _truncate_text(str(t1_retry["text"]), max_chars)
                    return {
                        "ok": True,
                        "tier": "tier2_browser_headed_clearance",
                        "adapter": str(t1_retry.get("adapter") or "mediawiki_api"),
                        "url": str(t1_retry.get("url") or clean_url),
                        "title": str(t1_retry.get("title") or ""),
                        "text": clipped_r,
                        "char_count": len(clipped_r),
                        "truncated": trunc_r,
                        "blocked": False,
                        "reason": "",
                        "session_id": None,
                    }

        clipped, truncated = _truncate_text(str(res.get("text") or ""), max_chars)
        return {
            "ok": True,
            "tier": "tier2_browser_headed_clearance",
            "adapter": str(res.get("adapter") or "generic_html"),
            "url": cur_url,
            "title": str(res.get("title") or ""),
            "text": clipped,
            "char_count": len(clipped),
            "truncated": truncated,
            "blocked": False,
            "reason": "",
            "session_id": None,
        }

    def _try_wayback_mirror_fallback(self, url: str, max_chars: int) -> dict[str, Any] | None:
        api_url = f"https://archive.org/wayback/available?{urlencode({'url': url})}"
        use_mock = self.http_transport is not None
        proxy_info = None if use_mock else detect_system_proxy()
        proxy_url = (
            None
            if use_mock
            else _resolve_proxy_for_url(api_url, for_browser=False, proxy_info=proxy_info)
        )
        with contextlib.suppress(Exception):
            validate_public_url(api_url, via_proxy=bool(proxy_url))
            headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
            use_curl = curl_requests is not None and not use_mock
            if use_curl:
                ckw: dict[str, Any] = {"impersonate": "chrome131", "trust_env": False}
                if proxy_url:
                    ckw["proxies"] = {"http": proxy_url, "https": proxy_url}
                cm: Any = curl_requests.Session(**ckw)
            else:
                hkw: dict[str, Any] = {"timeout": TIER1_TIMEOUT_SEC, "trust_env": False}
                if use_mock:
                    hkw["transport"] = self.http_transport
                elif proxy_url:
                    hkw["proxy"] = proxy_url
                cm = httpx.Client(**hkw)

            with cm as client:
                if use_curl:
                    resp = client.get(api_url, headers=headers, timeout=TIER1_TIMEOUT_SEC)
                else:
                    resp = client.get(api_url, headers=headers, follow_redirects=True)
                if int(resp.status_code) != 200:
                    return None
                payload = resp.json()
            closest = (
                (payload.get("archived_snapshots") or {}).get("closest")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(closest, dict) or not closest.get("available"):
                return None
            snap_url = str(closest.get("url") or "").strip()
            if not snap_url:
                return None
            snap_proxy = (
                False
                if use_mock
                else bool(
                    _resolve_proxy_for_url(snap_url, for_browser=False, proxy_info=proxy_info)
                )
            )
            validate_public_url(snap_url, via_proxy=snap_proxy)
            m_t1 = self._fetch_tier1(snap_url)
            if m_t1["ok"] and not m_t1["blocked"] and len(m_t1["text"].strip()) >= 80:
                clipped, truncated = _truncate_text(m_t1["text"], max_chars)
                return {
                    "ok": True,
                    "tier": "tier1_http",
                    "adapter": m_t1["adapter"],
                    "url": m_t1["url"],
                    "title": m_t1["title"],
                    "text": clipped,
                    "char_count": len(clipped),
                    "truncated": truncated,
                    "blocked": False,
                    "reason": "",
                    "session_id": None,
                    "fetched_via_mirror": True,
                    "mirror_url": snap_url,
                }
        return None

    def _try_ptt_mirror_fallback(self, url: str, max_chars: int) -> dict[str, Any] | None:
        mirror_url = _build_ptt_mirror_url(url)
        if not mirror_url:
            return None
        with contextlib.suppress(Exception):
            m_t1 = self._fetch_tier1(mirror_url)
            if m_t1["ok"] and not m_t1["blocked"] and len(m_t1["text"].strip()) >= 80:
                clipped, truncated = _truncate_text(m_t1["text"], max_chars)
                return {
                    "ok": True,
                    "tier": "tier1_http",
                    "adapter": m_t1["adapter"],
                    "url": m_t1["url"],
                    "title": m_t1["title"],
                    "text": clipped,
                    "char_count": len(clipped),
                    "truncated": truncated,
                    "blocked": False,
                    "reason": "",
                    "session_id": None,
                    "fetched_via_mirror": True,
                    "mirror_url": mirror_url,
                }
        return None

    def fetch_page(
        self,
        url: str,
        *,
        max_chars: int = 12000,
        render_js: Literal["auto", "always", "never"] = "auto",
    ) -> tuple[dict[str, Any], bytes | None]:
        """抓取公网网页正文：Tier 1 遇阻或 SPA 空壳时自动升级到 Tier 2 浏览器过墙。"""
        if _is_grounding_redirect_url(url):
            return _build_search_redirect_proxy_error(url, tier="validation"), None

        via_proxy = False
        if self.http_transport is None:
            via_proxy = bool(_resolve_proxy_for_url(url, for_browser=(render_js == "always")))
        validate_public_url(url, via_proxy=via_proxy)

        is_redirect_proxy = _is_search_redirect_proxy_url(url)
        ptt_mirror_tried = False
        if render_js != "always":
            try:
                t1 = self._fetch_tier1(url)
            except Exception:
                if is_redirect_proxy:
                    return _build_search_redirect_proxy_error(url, tier="tier1_http"), None
                raise
            if is_redirect_proxy and (
                not t1["ok"]
                or t1["blocked"]
                or int(t1.get("status_code") or 0) >= 400
                or _is_search_redirect_proxy_url(str(t1.get("url") or ""))
            ):
                sc = int(t1.get("status_code") or 0) or None
                return (
                    _build_search_redirect_proxy_error(url, status_code=sc, tier="tier1_http"),
                    None,
                )
            if render_js == "never":
                if t1["blocked"]:
                    mirror_meta = self._try_ptt_mirror_fallback(url, max_chars)
                    if mirror_meta is not None:
                        return mirror_meta, None
                    return (
                        {
                            "ok": False,
                            "tier": "tier1_http",
                            "adapter": t1["adapter"],
                            "url": t1["url"],
                            "title": t1["title"],
                            "text": "",
                            "char_count": 0,
                            "truncated": False,
                            "blocked": True,
                            "reason": t1["reason"],
                            "suggested_next": "retry_with_render_js_auto_or_switch_source",
                            "session_id": None,
                        },
                        None,
                    )
                clipped, truncated = _truncate_text(t1["text"], max_chars)
                out: dict[str, Any] = {
                    "ok": bool(t1["ok"]),
                    "tier": "tier1_http",
                    "adapter": t1["adapter"],
                    "url": t1["url"],
                    "title": t1["title"],
                    "text": clipped,
                    "char_count": len(clipped),
                    "truncated": truncated,
                    "blocked": False,
                    "reason": "",
                    "session_id": None,
                }
                if t1["needs_js"]:
                    out["warning"] = "spa_shell_detected_render_js_disabled"
                return out, None

            if not t1["blocked"] and not t1["needs_js"]:
                clipped, truncated = _truncate_text(t1["text"], max_chars)
                return (
                    {
                        "ok": bool(t1["ok"]),
                        "tier": "tier1_http",
                        "adapter": t1["adapter"],
                        "url": t1["url"],
                        "title": t1["title"],
                        "text": clipped,
                        "char_count": len(clipped),
                        "truncated": truncated,
                        "blocked": False,
                        "reason": "",
                        "session_id": None,
                    },
                    None,
                )

            if _build_ptt_mirror_url(url):
                ptt_mirror_tried = True
                mirror_meta = self._try_ptt_mirror_fallback(url, max_chars)
                if mirror_meta is not None:
                    return mirror_meta, None

        try:
            meta, png = self._run_on_pw_thread(self._fetch_tier2_on_pw_thread, url, max_chars)
            if is_redirect_proxy and (
                not meta.get("ok")
                or meta.get("blocked")
                or _is_search_redirect_proxy_url(str(meta.get("url") or ""))
            ):
                self._run_on_pw_thread(
                    self._close_session_by_id_on_pw_thread,
                    meta.get("session_id"),
                )
                return _build_search_redirect_proxy_error(url, tier="tier2_browser"), None
            if meta.get("ok") and _is_wiki_landing_redirect(url, str(meta.get("url") or "")):
                with contextlib.suppress(Exception):
                    t1_retry = self._fetch_tier1(url)
                    if (
                        t1_retry.get("ok")
                        and not t1_retry.get("blocked")
                        and str(t1_retry.get("text") or "").strip()
                    ):
                        self._run_on_pw_thread(
                            self._close_session_by_id_on_pw_thread,
                            meta.get("session_id"),
                        )
                        clipped_r, trunc_r = _truncate_text(str(t1_retry["text"]), max_chars)
                        return (
                            {
                                "ok": True,
                                "tier": "tier2_browser",
                                "adapter": str(t1_retry.get("adapter") or "mediawiki_api"),
                                "url": str(t1_retry.get("url") or url),
                                "title": str(t1_retry.get("title") or ""),
                                "text": clipped_r,
                                "char_count": len(clipped_r),
                                "truncated": trunc_r,
                                "blocked": False,
                                "needs_interaction": False,
                                "reason": "",
                                "session_id": None,
                            },
                            None,
                        )
            if not ptt_mirror_tried and meta.get("blocked") and _build_ptt_mirror_url(url):
                mirror_meta = self._try_ptt_mirror_fallback(url, max_chars)
                if mirror_meta is not None:
                    self._run_on_pw_thread(
                        self._close_session_by_id_on_pw_thread,
                        meta.get("session_id"),
                    )
                    return mirror_meta, None
            if meta.get("blocked") and meta.get("reason") == "cloudflare_soft_hang":
                headed_meta = self._try_cf_headed_clearance(url, max_chars)
                if headed_meta is not None:
                    return headed_meta, None
                wb_meta = self._try_wayback_mirror_fallback(url, max_chars)
                if wb_meta is not None:
                    return wb_meta, None
            elif meta.get("blocked") and meta.get("reason") == "captcha_or_anti_bot_gate":
                title_s = str(meta.get("title") or "")
                text_s = str(meta.get("text") or "")
                text_low = text_s.lower()
                is_cf_gate = (
                    _is_cf_challenge_page(title_s, text_s)
                    or "verifying you are human" in text_low
                    or "cloudflare" in text_low
                )
                if is_cf_gate and (
                    self.http_transport is None
                    or _launch_cf_headed_clearance_browser is not _ORIGINAL_LAUNCH_CF_HEADED
                ):
                    headed_meta = self._try_cf_headed_clearance(url, max_chars)
                    if headed_meta is not None:
                        self._run_on_pw_thread(
                            self._close_session_by_id_on_pw_thread,
                            meta.get("session_id"),
                        )
                        return headed_meta, None
                    wb_meta = self._try_wayback_mirror_fallback(url, max_chars)
                    if wb_meta is not None:
                        self._run_on_pw_thread(
                            self._close_session_by_id_on_pw_thread,
                            meta.get("session_id"),
                        )
                        return wb_meta, None
                if not meta.get("needs_interaction"):
                    wb_meta = self._try_wayback_mirror_fallback(url, max_chars)
                    if wb_meta is not None:
                        return wb_meta, None
            return meta, png
        except ImportError as exc:
            return (
                {
                    "ok": False,
                    "tier": "tier2_unavailable",
                    "url": url,
                    "title": "",
                    "text": "",
                    "char_count": 0,
                    "truncated": False,
                    "blocked": False,
                    "reason": "browser_not_installed",
                    "error": (
                        f"浏览器引擎未安装 ({exc})，"
                        "请执行 uv add patchright && uv run patchright install chromium"
                    ),
                    "session_id": None,
                },
                None,
            )
        except Exception as exc:
            return (
                {
                    "ok": False,
                    "tier": "tier2_browser_error",
                    "url": url,
                    "title": "",
                    "text": "",
                    "char_count": 0,
                    "truncated": False,
                    "blocked": False,
                    "reason": "browser_render_failed",
                    "error": str(exc),
                    "session_id": None,
                },
                None,
            )

    def _interact_on_pw_thread(
        self,
        session_id: str,
        action: Literal["click", "type", "drag", "scroll"],
        text: str | None,
        points: list[list[int]] | None,
        max_chars: int,
    ) -> tuple[dict[str, Any], bytes | None]:
        self._reap_expired_on_pw_thread()
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return (
                    {
                        "ok": False,
                        "tier": "tier3_interact",
                        "session_id": session_id,
                        "error": "session_not_found_or_expired",
                        "blocked": False,
                    },
                    None,
                )
            self._sessions.move_to_end(session_id)

        page = sess.page
        pts = points or []
        if action == "click":
            if not pts or len(pts[0]) < 2:
                return (
                    {"ok": False, "session_id": session_id, "error": "click 需要 points=[[x, y]]"},
                    None,
                )
            for pt in pts:
                if len(pt) >= 2:
                    _human_click(page, float(pt[0]), float(pt[1]))
                    page.wait_for_timeout(random.randint(180, 360))
        elif action == "type":
            if text is None:
                return (
                    {"ok": False, "session_id": session_id, "error": "type 需要 text 参数"},
                    None,
                )
            if pts and len(pts[0]) >= 2:
                _human_click(page, float(pts[0][0]), float(pts[0][1]))
                page.wait_for_timeout(150)
            page.keyboard.type(str(text), delay=random.randint(45, 110))
            page.keyboard.press("Enter")
        elif action == "drag":
            if len(pts) < 2 or len(pts[0]) < 2 or len(pts[1]) < 2:
                return (
                    {
                        "ok": False,
                        "session_id": session_id,
                        "error": "drag 需要 [[x1, y1], [x2, y2]]",
                    },
                    None,
                )
            _human_drag(
                page, float(pts[0][0]), float(pts[0][1]), float(pts[1][0]), float(pts[1][1])
            )
        elif action == "scroll":
            dx, dy = 0, -600 if (text or "").strip().lower() == "up" else 600
            if pts and len(pts[0]) >= 2:
                dx, dy = int(pts[0][0]), int(pts[0][1])
            page.mouse.wheel(dx, dy)
        else:
            return (
                {"ok": False, "session_id": session_id, "error": f"不支持的动作: {action}"},
                None,
            )

        with contextlib.suppress(Exception):
            page.wait_for_timeout(1500)

        snap_url, title_after, html_after = _safe_page_snapshot(page)
        after_url = snap_url or str(page.url or sess.url)
        via_proxy = False
        if self.http_transport is None:
            via_proxy = bool(_resolve_proxy_for_url(after_url, for_browser=True))
        validate_public_url(after_url, via_proxy=via_proxy)
        _try_dismiss_overlays(page, after_url)
        if _is_cf_challenge_page(title_after, html_after):
            _try_cloudflare_turnstile(page)
            snap_url2, title_after, html_after = _safe_page_snapshot(page)
            after_url = snap_url2 or after_url
            validate_public_url(after_url, via_proxy=via_proxy)
        adapter, ext_title, ext_text = self._extract_by_site(after_url, html_after)
        if not ext_text.strip():
            with contextlib.suppress(Exception):
                ext_text = _clean_whitespace(str(page.inner_text("body") or ""))
        final_title = ext_title or title_after

        still_blocked, reason_post = detect_captcha_or_block(
            after_url, final_title, html_after, ext_text
        )
        if not still_blocked:
            self._sync_clearance_cookies_on_pw_thread(urlparse(after_url).hostname or "")

        raw_png = bytes(page.screenshot(type="png", full_page=False))
        annotated_png = _annotate_ruler_png(raw_png)
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id].last_used_at = time.monotonic()
                self._sessions[session_id].url = after_url

        clipped, truncated = _truncate_text(ext_text, max_chars)
        return (
            {
                "ok": not still_blocked,
                "tier": "tier3_interact",
                "adapter": adapter,
                "session_id": session_id,
                "action": action,
                "url": after_url,
                "title": final_title,
                "text": clipped,
                "char_count": len(clipped),
                "truncated": truncated,
                "blocked": still_blocked,
                "needs_interaction": still_blocked,
                "reason": reason_post if still_blocked else "",
            },
            annotated_png,
        )

    def interact(
        self,
        session_id: str,
        action: Literal["click", "type", "drag", "scroll"],
        *,
        text: str | None = None,
        points: list[list[int]] | None = None,
        max_chars: int = 12000,
    ) -> tuple[dict[str, Any], bytes | None]:
        """在活跃网页会话上执行拟人 UI 交互并回传最新文本与带标尺截图。"""
        return self._run_on_pw_thread(
            self._interact_on_pw_thread,
            session_id,
            action,
            text,
            points,
            max_chars,
        )


def is_private_env_disabled() -> bool:
    return bool(os.environ.get("GFL_WEB_DISABLE_TEST_FLAG", "").strip() == "never")


def _default_repo_root() -> Path:
    # packages/mcp_server/src/gfl_mcp/web_fetcher.py -> 向上 4 层即仓库根目录
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "config").is_dir() and (parent / "packages").is_dir():
            return parent
    return Path.cwd()


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gfl_mcp.web_fetcher",
        description="GFL 考据网页验证与 Cookie 本地管理工具",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_default_repo_root(),
        help="项目根目录（默认自动检测）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="弹出浏览器窗口手动登录并在关窗后自动保存 Cookie")
    p_login.add_argument("url", help="目标登录页或帖子 URL（如 https://www.zhihu.com）")
    p_login.add_argument("--timeout", type=int, default=180, help="最长等待秒数（默认 180）")

    p_imp = sub.add_parser("import-cookie", help="直接从原始 Cookie 请求头字符串导入")
    p_imp.add_argument("domain", help="域名或 URL（如 zhihu.com / ngabbs.com）")
    p_imp.add_argument("header", help="从 DevTools 复制的 Cookie 字符串")

    sub.add_parser("list-cookies", help="查看已保存的站点与 Cookie 键名（值脱敏）")

    args = parser.parse_args(argv)
    if args.cmd == "login":
        print(f"正在打开登录窗口: {args.url}")
        print("请在弹出的浏览器中完成登录或人机验证，确认已进入正常页面后直接关闭浏览器窗口即可...")
        res = capture_site_auth(args.repo_root, args.url, timeout_sec=args.timeout)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "import-cookie":
        res = import_cookie_header(args.repo_root, args.domain, args.header)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "list-cookies":
        print(json.dumps(list_saved_cookie_domains(args.repo_root), ensure_ascii=False, indent=2))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())