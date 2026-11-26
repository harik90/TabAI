import asyncio
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import Any, AsyncGenerator, Dict, List, Optional
import urllib.parse
import urllib.request

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from playwright.async_api import Browser, ElementHandle, Page, Playwright, async_playwright
import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("cdp-proxy")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
KEYS_PATH = os.path.join(BASE_DIR, "api_keys.json")
TUNNEL_CONFIG_PATH = os.path.join(BASE_DIR, "tunnel_config.json")
STATIC_DIR = os.path.join(BASE_DIR, "static")

DOM_TO_MARKDOWN_FN = """function domToMarkdown(el, isStreaming) {
  if (!el) return '';
  const BLOCK_TAGS = new Set(['P', 'DIV', 'SECTION', 'ARTICLE', 'HEADER', 'FOOTER', 'LI', 'TR']);
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'BUTTON', 'TEXTAREA', 'INPUT', 'SELECT']);

  function isHiddenUi(node) {
    if (node.nodeType !== Node.ELEMENT_NODE) return false;
    if (SKIP_TAGS.has(node.tagName)) return true;
    if (node.getAttribute('aria-hidden') === 'true') return true;
    if (node.classList && (node.classList.contains('sr-only') || node.classList.contains('copy-code-btn'))) return true;
    return false;
  }

  function cleanCodeText(pre, isTrailing) {
    const code = pre.querySelector('code');
    const target = code || pre;
    const clone = target.cloneNode(true);
    clone.querySelectorAll('button, [role="button"], .sr-only').forEach(n => n.remove());
    let text = (clone.innerText || clone.textContent || '').replace(/\\r\\n/g, '\\n');
    text = text.replace(/^\\n+|\\n+$/g, '');
    let lang = '';
    if (code) {
      const cls = code.className || '';
      const m = cls.match(/(?:language-|lang-)([a-zA-Z0-9_+#.-]+)/);
      if (m) lang = m[1].toLowerCase();
    }
    if (!lang) {
      const header = pre.querySelector('[class*="lang"], [data-language]');
      if (header) {
        const candidate = (header.getAttribute('data-language') || header.textContent || '').trim().toLowerCase();
        if (/^[a-z0-9_+#.-]{1,20}$/.test(candidate) && candidate !== 'copy') lang = candidate;
      }
    }
    const fence = text.includes('```') ? '````' : '```';
    const closing = (isStreaming && isTrailing) ? '' : '\\n' + fence + '\\n\\n';
    return '\\n' + fence + lang + '\\n' + text + closing;
  }

  function renderTable(table) {
    const rows = Array.from(table.querySelectorAll('tr'));
    if (!rows.length) return '';
    const matrix = rows.map(tr =>
      Array.from(tr.children).map(cell => walkChildren(cell, { inLine: true }, false).replace(/\\n+/g, ' ').replace(/\\|/g, '\\\\|').trim())
    );
    if (!matrix[0].length) return '';
    const cols = Math.max(...matrix.map(r => r.length));
    const norm = matrix.map(r => {
      const padded = r.slice();
      while (padded.length < cols) padded.push('');
      return '| ' + padded.join(' | ') + ' |';
    });
    const sep = '| ' + Array(cols).fill('---').join(' | ') + ' |';
    return '\\n' + [norm[0], sep, ...norm.slice(1)].join('\\n') + '\\n\\n';
  }

  function renderList(listEl, depth, isTrailing) {
    const ordered = listEl.tagName === 'OL';
    let idx = parseInt(listEl.getAttribute('start') || '1', 10) || 1;
    let out = '';
    const items = Array.from(listEl.children).filter(c => c.tagName === 'LI');
    items.forEach((child, i) => {
      const childTrailing = isTrailing && (i === items.length - 1);
      const indent = '  '.repeat(depth);
      const marker = ordered ? (idx++ + '. ') : '- ';
      let itemText = '';
      let subLists = '';
      const nodes = Array.from(child.childNodes);
      nodes.forEach((n, ni) => {
        const nTrailing = childTrailing && (ni === nodes.length - 1);
        if (n.nodeType === Node.ELEMENT_NODE && (n.tagName === 'UL' || n.tagName === 'OL')) {
          subLists += renderList(n, depth + 1, nTrailing);
        } else {
          itemText += walk(n, { depth }, nTrailing);
        }
      });
      const trimmed = itemText.trim().replace(/\\n{2,}/g, '\\n' + indent + '  ');
      if (trimmed) out += indent + marker + trimmed + '\\n';
      if (subLists) out += subLists;
    });
    return depth === 0 ? out + '\\n' : out;
  }

  function hasMeaningfulAfter(nodes, startIdx) {
    for (let i = startIdx + 1; i < nodes.length; i++) {
      const n = nodes[i];
      if (n.nodeType === Node.TEXT_NODE && (n.nodeValue || '').trim()) return true;
      if (n.nodeType === Node.ELEMENT_NODE && !isHiddenUi(n)) return true;
    }
    return false;
  }

  function walkChildren(node, ctx, isTrailing) {
    let res = '';
    const children = Array.from(node.childNodes);
    children.forEach((child, idx) => {
      const childTrailing = isTrailing && !hasMeaningfulAfter(children, idx);
      res += walk(child, ctx, childTrailing);
    });
    return res;
  }

  function wrapInline(open, inner, close, isTrailing) {
    if (!inner) return '';
    return (isStreaming && isTrailing) ? open + inner : open + inner + close;
  }

  function walk(node, ctx = {}, isTrailing = false) {
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE || isHiddenUi(node)) {
      return '';
    }
    const tag = node.tagName;
    if (tag === 'BR') return '\\n';
    if (tag === 'HR') return '\\n---\\n\\n';
    if (tag === 'PRE') return cleanCodeText(node, isTrailing);
    if (tag === 'TABLE') return renderTable(node);
    if (tag === 'UL' || tag === 'OL') return renderList(node, ctx.depth || 0, isTrailing);

    if (tag === 'CODE') {
      const inner = (node.innerText || node.textContent || '').replace(/\\n+/g, ' ').trim();
      if (!inner) return '';
      const delim = inner.includes('`') ? '``' : '`';
      const pad = inner.includes('`') ? ' ' : '';
      return wrapInline(delim + pad, inner, pad + delim, isTrailing);
    }
    if (/^H[1-6]$/.test(tag)) {
      const level = '#'.repeat(parseInt(tag[1], 10));
      const inner = walkChildren(node, { ...ctx, inLine: true }, isTrailing).trim();
      return inner ? level + ' ' + inner + (isStreaming && isTrailing ? '' : '\\n\\n') : '';
    }
    if (tag === 'STRONG' || tag === 'B') {
      const inner = walkChildren(node, ctx, isTrailing).trim();
      return wrapInline('**', inner, '**', isTrailing);
    }
    if (tag === 'EM' || tag === 'I') {
      const inner = walkChildren(node, ctx, isTrailing).trim();
      return wrapInline('*', inner, '*', isTrailing);
    }
    if (tag === 'DEL' || tag === 'S') {
      const inner = walkChildren(node, ctx, isTrailing).trim();
      return wrapInline('~~', inner, '~~', isTrailing);
    }
    if (tag === 'A') {
      const inner = walkChildren(node, { ...ctx, inLine: true }, isTrailing).trim();
      const href = (node.getAttribute('href') || '').trim();
      if (href && /^(https?:|mailto:|\\/)/i.test(href)) {
        return wrapInline('[', inner || href, '](' + href + ')', isTrailing);
      }
      return inner;
    }
    if (tag === 'BLOCKQUOTE') {
      const inner = walkChildren(node, ctx, isTrailing).trim();
      if (!inner) return '';
      return inner.split('\\n').map(l => '> ' + l).join('\\n') + (isStreaming && isTrailing ? '' : '\\n\\n');
    }

    const inner = walkChildren(node, ctx, isTrailing);
    if (tag === 'P') {
      const t = inner.trim();
      return t ? t + (isStreaming && isTrailing ? '' : '\\n\\n') : '';
    }
    if (BLOCK_TAGS.has(tag) && !ctx.inLine) {
      const t = inner.trim();
      return t ? t + (isStreaming && isTrailing ? '' : '\\n\\n') : '';
    }
    return inner;
  }

  const md = walk(el, {}, true).replace(/\\n{3,}/g, '\\n\\n');
  const finalMd = isStreaming ? md.replace(/^\\n+/, '') : md.trim();
  if (finalMd) return finalMd;
  return (el.innerText || el.textContent || '').trim();
}"""

QUERY_COMPAT_FN = """function queryAllCompat(sel) {
  if (!sel) return [];
  const results = [];
  const seen = new Set();
  for (const rawPart of sel.split(',')) {
    const part = rawPart.trim();
    if (!part) continue;
    const ht = part.match(/^(.*):has-text\\((['"])(.*?)\\2\\)(.*)$/);
    try {
      if (ht) {
        const base = (ht[1] + ht[4]).trim() || '*';
        const needle = ht[3].toLowerCase();
        for (const el of document.querySelectorAll(base)) {
          if ((el.innerText || el.textContent || '').toLowerCase().includes(needle) && !seen.has(el)) {
            seen.add(el);
            results.push(el);
          }
        }
      } else {
        for (const el of document.querySelectorAll(part)) {
          if (!seen.has(el)) {
            seen.add(el);
            results.push(el);
          }
        }
      }
    } catch (_) {}
  }
  return results;
}"""

POLL_PAGE_JS = f"""(params) => {{
  {QUERY_COMPAT_FN}
  {DOM_TO_MARKDOWN_FN}

  function isVisible(e) {{
    return !!(e && (e.offsetParent !== null || e.getClientRects().length > 0));
  }}

  function anyVisible(sel) {{
    for (const e of queryAllCompat(sel)) {{
      if (isVisible(e)) return true;
    }}
    return false;
  }}

  let currentThink = '';
  if (params.thinkSel) {{
    const thinkEls = queryAllCompat(params.thinkSel);
    if (thinkEls.length > params.baseThinkCount) {{
      currentThink = domToMarkdown(thinkEls[thinkEls.length - 1], params.isStreaming);
    }}
  }}

  let currentAnswer = '';
  let turnBusy = null;
  if (params.respSel) {{
    const answerEls = queryAllCompat(params.respSel);
    const newEls = answerEls.slice(params.baseRespCount);
    let pickedEl = null;

    for (let i = newEls.length - 1; i >= 0; i--) {{
      const el = newEls[i];
      const parentCls = el.parentElement ? String(el.parentElement.className || '') : '';
      if (params.thinkSel && parentCls.includes('ds-think-content')) continue;
      const candidate = domToMarkdown(el, params.isStreaming);
      if (candidate) {{
        currentAnswer = candidate;
        pickedEl = el;
        break;
      }}
    }}

    if (!pickedEl && answerEls.length > 0 && params.baseRespCount > 0) {{
      const lastEl = answerEls[answerEls.length - 1];
      const candidate = domToMarkdown(lastEl, params.isStreaming);
      if (candidate && candidate !== params.baseLastText) {{
        currentAnswer = candidate;
        pickedEl = lastEl;
      }}
    }}

    if (pickedEl) {{
      const busyHost = pickedEl.closest('[aria-busy], [data-is-streaming]');
      if (busyHost) {{
        const ab = busyHost.getAttribute('aria-busy');
        const ds = busyHost.getAttribute('data-is-streaming');
        if (ab !== null) turnBusy = (ab === 'true');
        else if (ds !== null) turnBusy = (ds === 'true');
      }}
    }}
  }}

  const stopVisible = anyVisible(params.stopSel);
  const busyVisible = anyVisible(params.busySel);
  const isGenerating = stopVisible || busyVisible || (turnBusy === true);

  let hasNewDone = false;
  if (params.doneSel) {{
    hasNewDone = queryAllCompat(params.doneSel).length > params.baseDoneCount;
  }}
  if (turnBusy === false) {{
    hasNewDone = true;
  }}

  return {{
    currentThink,
    currentAnswer,
    isGenerating,
    hasNewDone
  }};
}}"""


def load_json_file(path: str, default: Dict[str, Any]) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning("Failed reading %s: %s", path, e)
    return dict(default)


def save_json_file(path: str, data: Dict[str, Any]) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


config = load_json_file(
    CONFIG_PATH,
    {
        "chrome_cdp_url": "http://127.0.0.1:9222",
        "server": {"host": "127.0.0.1", "port": 8008},
        "target_url_substring": "chatgpt.com",
        "active_preset": "chatgpt",
        "timeout_seconds": 120,
        "presets": {},
    },
)


class ApiKeyStore:
    """Manages SHA-256 hashed local API keys and request usage accounting."""

    def __init__(self, path: str = KEYS_PATH):
        self.path = path
        self.lock = asyncio.Lock()
        self.data = load_json_file(path, {"auth_enabled": False, "keys": []})
        if "keys" not in self.data or not isinstance(self.data["keys"], list):
            self.data["keys"] = []
        if "auth_enabled" not in self.data:
            self.data["auth_enabled"] = False

    @staticmethod
    def _hash_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    @staticmethod
    def _mask_key(raw_key: str) -> str:
        if len(raw_key) <= 12:
            return raw_key[:4] + "..."
        return f"{raw_key[:7]}...{raw_key[-4:]}"

    def _save(self) -> None:
        save_json_file(self.path, self.data)

    def public_summary(self) -> Dict[str, Any]:
        items = [
            {
                "id": k["id"],
                "name": k["name"],
                "prefix": k["prefix"],
                "created_at": k["created_at"],
                "last_used_at": k.get("last_used_at"),
                "request_count": k.get("request_count", 0),
            }
            for k in self.data["keys"]
        ]
        return {"auth_enabled": bool(self.data.get("auth_enabled", False)), "keys": items}

    async def create_key(self, name: str) -> Dict[str, Any]:
        clean_name = (name or "").strip()[:64] or f"Key {len(self.data['keys']) + 1}"
        raw_key = f"tai_{secrets.token_urlsafe(28)}"
        key_hash = self._hash_key(raw_key)
        entry = {
            "id": secrets.token_hex(6),
            "name": clean_name,
            "prefix": self._mask_key(raw_key),
            "hash": key_hash,
            "created_at": int(time.time()),
            "last_used_at": None,
            "request_count": 0,
        }
        async with self.lock:
            self.data["keys"].insert(0, entry)
            self._save()
        return {
            "key": raw_key,
            "item": {k: v for k, v in entry.items() if k != "hash"},
        }

    async def revoke_key(self, key_id: str) -> bool:
        async with self.lock:
            before = len(self.data["keys"])
            self.data["keys"] = [k for k in self.data["keys"] if k.get("id") != key_id]
            changed = len(self.data["keys"]) < before
            if changed:
                self._save()
            return changed

    async def set_auth_enabled(self, enabled: bool) -> bool:
        async with self.lock:
            self.data["auth_enabled"] = bool(enabled)
            self._save()
            return self.data["auth_enabled"]

    async def verify_key(self, raw_key: str, record_usage: bool = True) -> Optional[Dict[str, Any]]:
        if not raw_key or not raw_key.startswith(("tai_", "or_")):
            return None
        candidate_hash = self._hash_key(raw_key)
        async with self.lock:
            for item in self.data["keys"]:
                stored = item.get("hash", "")
                if stored and hmac.compare_digest(stored, candidate_hash):
                    if record_usage:
                        item["last_used_at"] = int(time.time())
                        item["request_count"] = int(item.get("request_count", 0)) + 1
                        self._save()
                    return {k: v for k, v in item.items() if k != "hash"}
        return None


key_store = ApiKeyStore()


class TunnelManager:
    """Manages Cloudflare Quick (trycloudflare.com) and Fixed Named Tunnels."""

    TRY_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)

    def __init__(self, path: str = TUNNEL_CONFIG_PATH):
        self.path = path
        self.lock = asyncio.Lock()
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.reader_tasks: List[asyncio.Task] = []
        self.active_quick_url: str = ""
        self.last_error: str = ""
        self.url_event = asyncio.Event()
        raw_cfg = load_json_file(
            path,
            {
                "mode": "quick",
                "named_domain": "",
                "tunnel_token": "",
                "auto_start": True,
            },
        )
        if raw_cfg.get("mode") not in ("quick", "named"):
            raw_cfg["mode"] = "quick"
        self.cfg = {
            "mode": raw_cfg.get("mode", "quick"),
            "named_domain": raw_cfg.get("named_domain", ""),
            "tunnel_token": raw_cfg.get("tunnel_token", ""),
            "auto_start": bool(raw_cfg.get("auto_start", True)),
        }

    @staticmethod
    def find_binary() -> Optional[str]:
        found = shutil.which("cloudflared")
        if found:
            return found
        candidates = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "TabAI", "cloudflared.exe"),
            os.path.join(BASE_DIR, "bin", "cloudflared.exe"),
            r"C:\Program Files\cloudflared\cloudflared.exe",
            r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
            "/usr/local/bin/cloudflared",
            "/usr/bin/cloudflared",
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return None

    async def ensure_binary(self) -> Optional[str]:
        found = self.find_binary()
        if found:
            return found
        if os.name == "nt":
            target_dir = os.path.join(os.environ.get("LOCALAPPDATA", ""), "TabAI")
            target_path = os.path.join(target_dir, "cloudflared.exe")
            try:
                os.makedirs(target_dir, exist_ok=True)
                url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
                logger.info("Downloading cloudflared binary for first-time setup...")
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                def _dl():
                    with urllib.request.urlopen(req, timeout=45) as resp, open(target_path, "wb") as out:
                        shutil.copyfileobj(resp, out)
                await asyncio.to_thread(_dl)
                if os.path.isfile(target_path):
                    logger.info("cloudflared installed to %s", target_path)
                    return target_path
            except Exception as e:
                logger.warning("Auto-download for cloudflared skipped: %s", e)
        return None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def current_public_url(self) -> str:
        if not self.is_running():
            return ""
        if self.cfg.get("mode") == "named":
            domain = (self.cfg.get("named_domain") or "").strip().rstrip("/")
            if domain and not domain.startswith(("http://", "https://")):
                domain = f"https://{domain}"
            return domain
        return self.active_quick_url

    def get_status(self) -> Dict[str, Any]:
        mode = self.cfg.get("mode", "quick")
        cf_bin = self.find_binary()
        running = self.is_running()
        public_url = self.current_public_url()
        return {
            "installed": cf_bin is not None,
            "cloudflared_installed": cf_bin is not None,
            "binary_path": cf_bin or "",
            "running": running,
            "mode": mode,
            "public_url": public_url,
            "api_base_url": f"{public_url}/v1" if public_url else "",
            "named_domain": self.cfg.get("named_domain", ""),
            "has_token": bool(self.cfg.get("tunnel_token")),
            "auto_start": bool(self.cfg.get("auto_start", True)),
            "error": self.last_error,
        }

    def update_config(
        self,
        mode: Optional[str] = None,
        named_domain: Optional[str] = None,
        tunnel_token: Optional[str] = None,
        auto_start: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if mode in ("quick", "named"):
            self.cfg["mode"] = mode
        if named_domain is not None:
            clean_domain = named_domain.strip().rstrip("/")
            if clean_domain and not clean_domain.startswith(("http://", "https://")):
                clean_domain = f"https://{clean_domain}"
            self.cfg["named_domain"] = clean_domain
        if tunnel_token is not None and tunnel_token.strip():
            self.cfg["tunnel_token"] = tunnel_token.strip()
        if auto_start is not None:
            self.cfg["auto_start"] = bool(auto_start)
        save_json_file(self.path, self.cfg)
        return self.get_status()

    async def _consume_stream(self, stream: Optional[asyncio.StreamReader]):
        if not stream:
            return
        while True:
            try:
                line_bytes = await stream.readline()
            except Exception:
                break
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", errors="ignore").strip()
            if not line:
                continue
            m = self.TRY_RE.search(line)
            if m:
                self.active_quick_url = m.group(0)
                self.last_error = ""
                self.url_event.set()
                logger.info("Cloudflare Quick Tunnel active: %s", self.active_quick_url)
            elif "ERR " in line or "failed" in line.lower():
                if not self.active_quick_url and self.cfg.get("mode") == "quick":
                    self.last_error = line[-180:]
                elif self.cfg.get("mode") == "named" and "registered tunnel connection" not in line.lower():
                    self.last_error = line[-180:]
            elif "registered tunnel connection" in line.lower():
                self.last_error = ""
                self.url_event.set()
                if self.cfg.get("mode") == "named":
                    logger.info("Cloudflare Named Tunnel active: %s", self.current_public_url())

    async def start(self, local_port: int) -> Dict[str, Any]:
        async with self.lock:
            if self.is_running():
                return self.get_status()

            self.active_quick_url = ""
            self.last_error = ""
            self.url_event.clear()

            binary = await self.ensure_binary()
            if not binary:
                self.last_error = "cloudflared binary not found. Install via 'winget install Cloudflare.cloudflared' or run locally."
                raise RuntimeError(self.last_error)

            mode = self.cfg.get("mode", "quick")
            env = os.environ.copy()
            if mode == "named":
                token = (self.cfg.get("tunnel_token") or "").strip()
                domain = (self.cfg.get("named_domain") or "").strip()
                if not token:
                    self.last_error = "Cloudflare Tunnel Token is required for a fixed Named Tunnel."
                    raise RuntimeError(self.last_error)
                if not domain:
                    self.last_error = "Public domain URL (e.g. https://tabai.yourdomain.com) is required for Named Tunnel."
                    raise RuntimeError(self.last_error)
                env["TUNNEL_TOKEN"] = token
                args = [binary, "tunnel", "--no-autoupdate", "run"]
            else:
                args = [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{local_port}"]

            self.proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            self.reader_tasks = [
                asyncio.create_task(self._consume_stream(self.proc.stdout)),
                asyncio.create_task(self._consume_stream(self.proc.stderr)),
            ]

        try:
            await asyncio.wait_for(self.url_event.wait(), timeout=12.0)
        except asyncio.TimeoutError:
            if self.proc and self.proc.returncode is not None and not self.last_error:
                self.last_error = f"cloudflared exited with code {self.proc.returncode}."

        return self.get_status()

    async def stop(self) -> Dict[str, Any]:
        async with self.lock:
            if self.proc and self.proc.returncode is None:
                self.proc.terminate()
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    self.proc.kill()
            self.proc = None
            for task in self.reader_tasks:
                task.cancel()
            self.reader_tasks.clear()
            self.active_quick_url = ""
            self.url_event.clear()
        return self.get_status()


tunnel_manager = TunnelManager()


class CDPSession:
    """Persistent CDP connection manager for Chrome tab lookup and recovery."""

    def __init__(self):
        self.playwright: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.last_page: Optional[Page] = None
        self.lock = asyncio.Lock()

    async def _reset_playwright(self):
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
            self.browser = None
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        self.last_page = None

    def _pick_page(self, target_sub: str) -> Optional[Page]:
        if not self.browser:
            return None
        all_pages: List[Page] = []
        for ctx in self.browser.contexts:
            for pg in ctx.pages:
                if pg.is_closed():
                    continue
                all_pages.append(pg)
                if target_sub and target_sub in pg.url.lower():
                    self.last_page = pg
                    return pg

        if self.last_page and not self.last_page.is_closed():
            if not target_sub or target_sub in self.last_page.url.lower():
                return self.last_page

        for pg in all_pages:
            u = pg.url.lower()
            if not u.startswith("chrome://") and not u.startswith("about:blank"):
                self.last_page = pg
                return pg

        if all_pages:
            self.last_page = all_pages[0]
            return all_pages[0]
        return None

    async def get_page(self) -> Page:
        async with self.lock:
            cdp_url = config.get("chrome_cdp_url", "http://127.0.0.1:9222")
            target_sub = config.get("target_url_substring", "").strip().lower()

            if self.browser and self.browser.is_connected():
                try:
                    picked = self._pick_page(target_sub)
                    if picked:
                        return picked
                except Exception:
                    pass

            if not self.playwright:
                self.playwright = await async_playwright().start()

            try:
                self.browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
            except AttributeError:
                await self._reset_playwright()
                self.playwright = await async_playwright().start()
                try:
                    self.browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
                except Exception as e:
                    raise RuntimeError(
                        f"Cannot connect to Chrome at {cdp_url}. Ensure Chrome is running with '--remote-debugging-port=9222'."
                    ) from e
            except Exception as e:
                raise RuntimeError(
                    f"Cannot connect to Chrome at {cdp_url}. Ensure Chrome is running with '--remote-debugging-port=9222'."
                ) from e

            picked = self._pick_page(target_sub)
            if picked:
                return picked
            raise RuntimeError("No open tabs found in connected Chrome browser.")

    async def get_status(self) -> Dict[str, Any]:
        try:
            pg = await self.get_page()
            return {
                "connected": True,
                "url": pg.url,
                "title": await pg.title(),
                "active_preset": config.get("active_preset", "auto"),
            }
        except Exception as e:
            return {
                "connected": False,
                "error": str(e),
                "active_preset": config.get("active_preset", "auto"),
            }


cdp_session = CDPSession()


def find_chrome_binary() -> Optional[str]:
    candidates = [
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def get_active_launch_url() -> str:
    presets = config.get("presets", {})
    active = config.get("active_preset", "chatgpt")
    if active in presets and presets[active].get("launch_url"):
        return presets[active]["launch_url"]
    return "https://chatgpt.com/"


def _cdp_http_json(cdp_url: str, path: str, method: str = "GET", timeout: float = 1.0) -> Any:
    url = f"{cdp_url.rstrip('/')}{path}"
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


async def ensure_chrome_running(open_preset_tab: bool = True) -> Dict[str, Any]:
    cdp_url = config.get("chrome_cdp_url", "http://127.0.0.1:9222")
    parsed = urllib.parse.urlparse(cdp_url)
    cdp_port = parsed.port or 9222
    user_data_dir = config.get("chrome_user_data_dir", "")
    if not user_data_dir:
        user_data_dir = r"C:\chrome-debug" if os.name == "nt" else os.path.expanduser("~/.tabai-chrome")
    launch_url = get_active_launch_url()
    target_sub = (config.get("target_url_substring") or "").strip().lower()

    already_up = False
    try:
        await asyncio.to_thread(_cdp_http_json, cdp_url, "/json/version", "GET", 0.9)
        already_up = True
    except Exception:
        already_up = False

    if not already_up:
        chrome_bin = find_chrome_binary()
        if not chrome_bin:
            raise RuntimeError("Google Chrome executable not found on this machine.")

        try:
            os.makedirs(user_data_dir, exist_ok=True)
        except Exception:
            user_data_dir = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "TabAI", "chrome-debug")
            os.makedirs(user_data_dir, exist_ok=True)
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [
                chrome_bin,
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                launch_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        for _ in range(32):
            await asyncio.sleep(0.25)
            try:
                await asyncio.to_thread(_cdp_http_json, cdp_url, "/json/version", "GET", 0.8)
                logger.info("Chrome CDP started on port %s (%s)", cdp_port, launch_url)
                return {"ok": True, "launched": True, "url": launch_url}
            except Exception:
                pass
        raise RuntimeError(f"Launched Chrome, but CDP port {cdp_port} did not respond in time.")

    if open_preset_tab and launch_url != "about:blank":
        try:
            tabs = await asyncio.to_thread(_cdp_http_json, cdp_url, "/json/list", "GET", 1.2)
            has_match = any(
                t.get("type") == "page" and (not target_sub or target_sub in (t.get("url") or "").lower())
                for t in tabs
            )
            if not has_match:
                encoded = urllib.parse.quote(launch_url, safe=":/?=&")
                await asyncio.to_thread(_cdp_http_json, cdp_url, f"/json/new?{encoded}", "PUT", 2.0)
                logger.info("Opened Chrome tab: %s", launch_url)
        except Exception as e:
            logger.debug("Tab open check skipped: %s", e)

    return {"ok": True, "launched": False, "url": launch_url}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    startup_tasks: List[asyncio.Task] = []
    skip_tunnel = os.environ.get("TABAI_SKIP_TUNNEL_AUTOSTART") == "1"
    skip_chrome = os.environ.get("TABAI_SKIP_CHROME_AUTOSTART") == "1"

    if not skip_chrome:
        async def _auto_start_chrome():
            try:
                await ensure_chrome_running(open_preset_tab=True)
            except Exception as e:
                logger.warning("Chrome auto-start skipped: %s", e)

        startup_tasks.append(asyncio.create_task(_auto_start_chrome()))

    if not skip_tunnel and tunnel_manager.cfg.get("auto_start", True):
        async def _auto_start_tunnel():
            try:
                port = int(config.get("server", {}).get("port", 8008))
                st = await tunnel_manager.start(port)
                if st.get("public_url"):
                    logger.info("Public Frontend URL ready: %s", st["public_url"])
            except Exception as e:
                logger.warning("Tunnel auto-start skipped: %s", e)

        startup_tasks.append(asyncio.create_task(_auto_start_tunnel()))
    yield
    for t in startup_tasks:
        if not t.done():
            t.cancel()
    await tunnel_manager.stop()
    await cdp_session._reset_playwright()


app = FastAPI(title="TabAI CDP Proxy", version="3.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

chat_lock = asyncio.Lock()
cancel_event = asyncio.Event()


def is_remote_request(request: Request) -> bool:
    headers = request.headers
    if headers.get("cf-connecting-ip") or headers.get("cf-ray") or headers.get("x-forwarded-for"):
        return True
    host = (headers.get("host") or "").split(":")[0].strip().lower()
    if host and host not in ("127.0.0.1", "localhost", "::1"):
        return True
    client_host = request.client.host if request.client else ""
    if client_host and client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    return False


def extract_bearer_or_header_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for hdr in ("x-api-key", "x-tabai-key"):
        val = request.headers.get(hdr, "").strip()
        if val:
            return val
    return ""


async def authorize_api_request(request: Request, allow_local_ui: bool = True) -> None:
    remote = is_remote_request(request)
    is_local_ui = (not remote) and allow_local_ui and (request.headers.get("x-tabai-ui") == "1")
    if is_local_ui:
        return

    if not bool(key_store.data.get("auth_enabled", False)):
        return

    token = extract_bearer_or_header_key(request)
    verified = await key_store.verify_key(token, record_usage=True)
    if not verified:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: provide a valid API key (Authorization: Bearer tai_...).",
        )


async def authorize_admin_request(request: Request) -> None:
    if not is_remote_request(request):
        return
    token = extract_bearer_or_header_key(request)
    verified = await key_store.verify_key(token, record_usage=False)
    if not verified:
        raise HTTPException(
            status_code=401,
            detail="Host settings can only be changed from localhost (127.0.0.1) or with a valid API key.",
        )


def resolve_preset(page_url: str) -> Dict[str, str]:
    presets = config.get("presets", {})
    active = config.get("active_preset", "auto")

    if active != "auto" and active in presets:
        return presets[active]

    url_lower = page_url.lower()
    for p in presets.values():
        sub = p.get("url_substring", "").strip().lower()
        if sub and sub in url_lower:
            return p

    return presets.get("generic") or presets.get("chatgpt") or {
        "input_selector": "#prompt-textarea, textarea, div[contenteditable='true']",
        "send_button_selector": "button[data-testid*='send'], button[aria-label*='Send'], button[type='submit']",
        "stop_button_selector": "button[data-testid*='stop'], button[aria-label*='Stop']",
        "response_selector": "[data-message-author-role='assistant'] .markdown, [data-message-author-role='assistant'], section[aria-label='DIL content'], .ds-markdown, .markdown",
    }


def extract_prompt_from_messages(messages: List[Any]) -> str:
    if not isinstance(messages, list) or not messages:
        return ""

    def content_to_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                p.get("text", "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
            ]
            return " ".join(parts)
        return ""

    last_msg = messages[-1] if isinstance(messages[-1], dict) else {}
    user_text = content_to_text(last_msg.get("content")).strip()
    if not user_text:
        return ""

    has_assistant = any(isinstance(m, dict) and m.get("role") == "assistant" for m in messages[:-1])
    if not has_assistant:
        system_parts = [
            content_to_text(m.get("content")).strip()
            for m in messages[:-1]
            if isinstance(m, dict) and m.get("role") == "system"
        ]
        system_text = "\n\n".join(s for s in system_parts if s)
        if system_text:
            return f"{system_text}\n\n{user_text}"

    return user_text


async def read_input_text(el: ElementHandle) -> str:
    try:
        return await el.evaluate(
            "e => ('value' in e && typeof e.value === 'string') ? e.value : (e.innerText || e.textContent || '')"
        )
    except Exception:
        return ""


async def click_visible_button(page: Page, selector: str) -> bool:
    if not selector:
        return False
    try:
        btns = await page.query_selector_all(selector)
        for btn in reversed(btns):
            is_ready = await btn.evaluate(
                "b => !b.disabled && b.getAttribute('aria-disabled') !== 'true' && (b.offsetParent !== null || b.getClientRects().length > 0)"
            )
            if is_ready:
                await btn.click()
                return True
    except Exception:
        pass
    return False


async def snapshot_page_state(page: Page, preset: Dict[str, str]) -> Dict[str, Any]:
    resp_sel = preset.get("response_selector", ".markdown")
    think_sel = preset.get("think_selector", ".ds-think-content")
    done_sel = preset.get("done_selector", "")
    return await page.evaluate(
        f"""(p) => {{
          {QUERY_COMPAT_FN}
          {DOM_TO_MARKDOWN_FN}
          const respEls = queryAllCompat(p.respSel);
          const thinkEls = queryAllCompat(p.thinkSel);
          const doneEls = queryAllCompat(p.doneSel);
          const lastResp = respEls.length ? domToMarkdown(respEls[respEls.length - 1], false) : '';
          return {{
            response_count: respEls.length,
            think_count: thinkEls.length,
            done_count: doneEls.length,
            last_response_text: lastResp
          }};
        }}""",
        {"respSel": resp_sel, "thinkSel": think_sel, "doneSel": done_sel},
    )


async def inject_prompt(page: Page, prompt: str, preset: Dict[str, str]):
    input_sel = preset.get("input_selector", "#prompt-textarea, textarea, div[contenteditable='true']")
    input_el = await page.wait_for_selector(input_sel, state="visible", timeout=8000)
    if not input_el:
        raise RuntimeError(f"Could not locate chat input: {input_sel}")

    await input_el.click()
    await input_el.focus()
    await page.wait_for_timeout(30)

    await page.keyboard.press("Control+A")
    await page.keyboard.press("Backspace")

    lines = prompt.split("\n")
    for idx, line in enumerate(lines):
        if line:
            await page.keyboard.insert_text(line)
        if idx < len(lines) - 1:
            await page.keyboard.press("Shift+Enter")

    await page.wait_for_timeout(40)
    await page.keyboard.press("Enter")

    for _ in range(5):
        await page.wait_for_timeout(30)
        if not (await read_input_text(input_el)).strip():
            return

    clicked = await click_visible_button(page, preset.get("send_button_selector", ""))
    if not clicked:
        await page.keyboard.press("Enter")
    await page.wait_for_timeout(50)


def compute_delta(prev_text: str, curr_text: str) -> str:
    if not curr_text or curr_text == prev_text:
        return ""
    if curr_text.startswith(prev_text):
        return curr_text[len(prev_text):]
    prefix_len = 0
    limit = min(len(prev_text), len(curr_text))
    while prefix_len < limit and prev_text[prefix_len] == curr_text[prefix_len]:
        prefix_len += 1
    if len(curr_text) > len(prev_text):
        min_k = 2 if prefix_len >= len(prev_text) // 2 else 4
        win_start = max(0, min(prefix_len - 2, len(prev_text) - 12)) if min_k == 4 else max(0, prefix_len - 2)
        win_end = min(len(curr_text), len(prev_text) + 24)
        window = curr_text[win_start:win_end]
        for k in (24, 16, 10, 6, 4, 2):
            if k >= min_k and len(prev_text) >= k:
                tail = prev_text[-k:]
                idx = window.find(tail)
                if idx != -1:
                    cut = win_start + idx + k
                    if cut <= len(curr_text):
                        return curr_text[cut:]
        if prefix_len >= len(prev_text) // 2:
            return curr_text[len(prev_text):]
    return ""


async def abort_page_generation(page: Page, preset: Dict[str, str]):
    stop_sel = preset.get("stop_button_selector", "")
    if stop_sel:
        await click_visible_button(page, stop_sel)


async def stream_response_from_page(
    page: Page,
    preset: Dict[str, str],
    timeout_secs: int,
    baseline: Optional[Dict[str, Any]] = None,
    request: Optional[Request] = None,
) -> AsyncGenerator[str, None]:
    start_time = time.time()
    base_resp_count = baseline.get("response_count", 0) if baseline else 0
    base_think_count = baseline.get("think_count", 0) if baseline else 0
    base_done_count = baseline.get("done_count", 0) if baseline else 0
    base_last_text = baseline.get("last_response_text", "") if baseline else ""

    resp_sel = preset.get("response_selector", ".markdown")
    think_sel = preset.get("think_selector", ".ds-think-content")
    stop_sel = preset.get("stop_button_selector", "")
    busy_sel = preset.get("busy_selector", "")
    done_sel = preset.get("done_selector", "")

    last_think = ""
    last_answer = ""
    stable_count = 0
    in_think_block = False

    def build_params(is_streaming: bool) -> Dict[str, Any]:
        return {
            "respSel": resp_sel,
            "thinkSel": think_sel,
            "stopSel": stop_sel,
            "busySel": busy_sel,
            "doneSel": done_sel,
            "baseRespCount": base_resp_count,
            "baseThinkCount": base_think_count,
            "baseDoneCount": base_done_count,
            "baseLastText": base_last_text,
            "isStreaming": is_streaming,
        }

    await asyncio.sleep(0.05)

    while (time.time() - start_time) < timeout_secs:
        if cancel_event.is_set() or (request is not None and await request.is_disconnected()):
            await abort_page_generation(page, preset)
            break

        snap = await page.evaluate(POLL_PAGE_JS, build_params(True))
        current_think = snap.get("currentThink", "")
        current_answer = snap.get("currentAnswer", "")
        is_generating = bool(snap.get("isGenerating"))
        has_new_done = bool(snap.get("hasNewDone"))

        if len(current_think) > len(last_think):
            delta = compute_delta(last_think, current_think)
            if delta:
                if not in_think_block:
                    in_think_block = True
                    yield "<think>\n"
                yield delta
            last_think = current_think
            stable_count = 0

        if len(current_answer) > len(last_answer):
            delta = compute_delta(last_answer, current_answer)
            if delta:
                if in_think_block:
                    final_snap = await page.evaluate(POLL_PAGE_JS, build_params(False))
                    think_tail = compute_delta(last_think, final_snap.get("currentThink", ""))
                    if think_tail:
                        yield think_tail
                    in_think_block = False
                    yield "\n</think>\n\n"
                yield delta
            last_answer = current_answer
            stable_count = 0
        elif current_answer and current_answer == last_answer:
            stable_count += 1

        if is_generating:
            stable_count = 0
        else:
            required_stable = 2 if has_new_done else 5
            if last_answer and stable_count >= required_stable:
                if in_think_block:
                    yield "\n</think>\n\n"
                    in_think_block = False
                final_snap = await page.evaluate(POLL_PAGE_JS, build_params(False))
                final_tail = compute_delta(last_answer, final_snap.get("currentAnswer", ""))
                if final_tail:
                    yield final_tail
                break

        await asyncio.sleep(0.05)

    if in_think_block:
        yield "\n</think>\n\n"

    if (
        not cancel_event.is_set()
        and not last_answer
        and not last_think
        and (time.time() - start_time) >= timeout_secs
    ):
        yield "\n[Error: Generation timed out waiting for a response from the browser tab]"


@app.get("/", response_class=HTMLResponse)
async def serve_ui():
    """Serves the TabAI web studio UI."""
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        with open(index_file, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse("<h1>TabAI Proxy Active</h1><p>Visit /v1/models</p>")


@app.get("/api/auth/status")
async def auth_status(request: Request):
    remote = is_remote_request(request)
    token = extract_bearer_or_header_key(request)
    verified = await key_store.verify_key(token, record_usage=False) if token else None
    return {
        "is_remote": remote,
        "auth_enabled": bool(key_store.data.get("auth_enabled", False)),
        "host_unlocked": (not remote) or (verified is not None),
        "keys_count": len(key_store.data.get("keys", [])),
    }


@app.post("/api/auth/verify")
async def auth_verify(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    raw_key = str((body or {}).get("key", "")).strip() or extract_bearer_or_header_key(request)
    verified = await key_store.verify_key(raw_key, record_usage=False)
    if not verified:
        raise HTTPException(status_code=401, detail="Invalid API key.")
    return {"ok": True, "key_name": verified["name"], "prefix": verified["prefix"]}


@app.get("/health")
async def health_check():
    """Health endpoint for clients and the public Web UI."""
    status = await cdp_session.get_status()
    t_status = tunnel_manager.get_status()
    return {
        "status": "ok",
        "cdp_connected": status.get("connected", False),
        "active_tab_url": status.get("url"),
        "active_tab_title": status.get("title"),
        "active_preset": config.get("active_preset", "auto"),
        "tunnel_running": t_status["running"],
        "public_url": t_status["public_url"],
    }


@app.get("/api/status")
async def api_status(request: Request):
    await authorize_admin_request(request)
    return await cdp_session.get_status()


@app.post("/api/chat/cancel")
async def cancel_chat():
    """Cancels an in-flight generation and clicks Stop in the active browser tab."""
    cancel_event.set()
    try:
        page = await cdp_session.get_page()
        preset = resolve_preset(page.url)
        await abort_page_generation(page, preset)
    except Exception:
        pass
    return {"ok": True}


@app.get("/api/presets")
async def get_presets():
    available = list(config.get("presets", {}).keys()) + ["auto"]
    return {
        "active": config.get("active_preset", "auto"),
        "available": available,
        "target_url": config.get("target_url_substring", ""),
    }


@app.post("/api/presets/select")
async def set_preset(req: Request):
    await authorize_admin_request(req)
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    name = str(data.get("preset", "")).strip().lower()
    presets = config.get("presets", {})
    if name == "auto":
        config["active_preset"] = "auto"
        config["target_url_substring"] = ""
    elif name in presets:
        config["active_preset"] = name
        config["target_url_substring"] = presets[name].get("url_substring", "")
    else:
        return {"ok": False, "error": f"Unknown preset: {name}"}

    try:
        save_json_file(CONFIG_PATH, config)
    except Exception:
        pass
    return {"ok": True, "active": name, "target_url": config["target_url_substring"]}


@app.get("/api/keys")
async def list_keys(request: Request):
    await authorize_admin_request(request)
    return key_store.public_summary()


@app.post("/api/keys")
async def create_key(request: Request):
    await authorize_admin_request(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    created = await key_store.create_key(str(body.get("name", "")))
    return {"ok": True, **created}


@app.delete("/api/keys/{key_id}")
async def delete_key(key_id: str, request: Request):
    await authorize_admin_request(request)
    removed = await key_store.revoke_key(key_id)
    if not removed:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"ok": True}


@app.post("/api/keys/settings")
async def update_key_settings(request: Request):
    await authorize_admin_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(body, dict) or "auth_enabled" not in body:
        raise HTTPException(status_code=400, detail="Missing auth_enabled boolean")
    enabled = await key_store.set_auth_enabled(bool(body["auth_enabled"]))
    return {"ok": True, "auth_enabled": enabled}


@app.post("/api/chrome/launch")
async def launch_chrome_endpoint(request: Request):
    await authorize_admin_request(request)
    try:
        res = await ensure_chrome_running(open_preset_tab=True)
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tunnel/status")
async def get_tunnel_status(request: Request):
    await authorize_admin_request(request)
    return tunnel_manager.get_status()


@app.post("/api/tunnel/config")
async def update_tunnel_config(request: Request):
    await authorize_admin_request(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    status = tunnel_manager.update_config(
        mode=body.get("mode"),
        named_domain=body.get("named_domain"),
        tunnel_token=body.get("tunnel_token"),
        auto_start=body.get("auto_start"),
    )
    return {"ok": True, **status}


@app.post("/api/tunnel/start")
async def start_tunnel(request: Request):
    await authorize_admin_request(request)
    port = int(config.get("server", {}).get("port", 8008))
    try:
        status = await tunnel_manager.start(port)
        return {"ok": True, **status}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/tunnel/stop")
async def stop_tunnel(request: Request):
    await authorize_admin_request(request)
    status = await tunnel_manager.stop()
    return {"ok": True, **status}


@app.get("/v1/models")
async def list_models(request: Request):
    await authorize_api_request(request, allow_local_ui=True)
    now = int(time.time())
    models = [
        {"id": "browser-proxy", "object": "model", "created": now, "owned_by": "chrome-cdp"},
        {"id": "deepseek-chat", "object": "model", "created": now, "owned_by": "chrome-cdp"},
        {"id": "claude-3-7-sonnet", "object": "model", "created": now, "owned_by": "chrome-cdp"},
        {"id": "chatgpt-4o", "object": "model", "created": now, "owned_by": "chrome-cdp"},
    ]
    return {"object": "list", "data": models}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    await authorize_api_request(request, allow_local_ui=True)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    messages = body.get("messages", [])
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="No messages in request")

    prompt = extract_prompt_from_messages(messages)
    if not prompt:
        raise HTTPException(status_code=400, detail="Last message has no text content")

    is_stream = bool(body.get("stream", False))
    req_id = f"chatcmpl-{int(time.time() * 1000)}"
    created_ts = int(time.time())
    model_name = body.get("model", "browser-proxy")

    logger.info(
        "[Request] Stream: %s | Model: %s | Prompt: %s...",
        is_stream,
        model_name,
        prompt[:60].replace("\n", " "),
    )

    timeout = config.get("timeout_seconds", 120)

    if not is_stream:
        async with chat_lock:
            cancel_event.clear()
            try:
                page = await cdp_session.get_page()
                preset = resolve_preset(page.url)
                logger.info("Target Tab: %s", page.url)

                baseline = await snapshot_page_state(page, preset)
                await inject_prompt(page, prompt, preset)

                chunks = []
                async for chunk in stream_response_from_page(page, preset, timeout, baseline, request):
                    chunks.append(chunk)
                full_text = "".join(chunks)

                logger.info("[Response] %d characters generated", len(full_text))
                return JSONResponse({
                    "id": req_id,
                    "object": "chat.completion",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": full_text},
                        "finish_reason": "stop",
                    }],
                    "usage": {
                        "prompt_tokens": len(prompt.split()),
                        "completion_tokens": len(full_text.split()),
                        "total_tokens": len(prompt.split()) + len(full_text.split()),
                    },
                })
            except Exception as e:
                logger.error("Chat completion error: %s", e)
                raise HTTPException(status_code=500, detail=str(e))

    await chat_lock.acquire()
    cancel_event.clear()
    try:
        page = await cdp_session.get_page()
        preset = resolve_preset(page.url)
        logger.info("Target Tab: %s", page.url)

        baseline = await snapshot_page_state(page, preset)
        await inject_prompt(page, prompt, preset)
    except Exception as e:
        chat_lock.release()
        logger.error("Chat completion error: %s", e)
        raise HTTPException(status_code=500, detail=str(e))

    async def sse_generator():
        try:
            async for chunk in stream_response_from_page(page, preset, timeout, baseline, request):
                data = {
                    "id": req_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_name,
                    "choices": [{
                        "index": 0,
                        "delta": {"content": chunk},
                        "finish_reason": None,
                    }],
                }
                yield f"data: {json.dumps(data)}\n\n"

            done_chunk = {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "delta": {},
                    "finish_reason": "stop",
                }],
            }
            yield f"data: {json.dumps(done_chunk)}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:
            logger.error("Streaming error: %s", e)
            err_data = {"error": {"message": str(e), "type": "stream_error"}}
            yield f"data: {json.dumps(err_data)}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            cancel_event.clear()
            if chat_lock.locked():
                chat_lock.release()

    return StreamingResponse(sse_generator(), media_type="text/event-stream")


if __name__ == "__main__":
    host = config.get("server", {}).get("host", "127.0.0.1")
    port = config.get("server", {}).get("port", 8008)
    logger.info("TabAI Proxy running on http://%s:%s", host, port)
    uvicorn.run(app, host=host, port=port)
