# plugins/desktop/targets.py
# ========================================================================
# 目标解析：先把“本机到底有什么”读出来，再做名字归一化和模糊匹配。
#
# 解决两类底层问题：
# - 任务名和真实图标/程序名不一样（例如“游戏《魔女审判》” vs
#   “魔法少女的魔女审判”）；
# - 没读目标清单就直接 launch，失败后只会反复猜。
#
# 数据源：桌面 .lnk/.url、桌面 UIA 图标、Steam 库清单、已打开窗口、
# 内置程序表。解析结果带置信度和候选列表，调用方可以先读后做。
# ========================================================================

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from . import uia

_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_SKIP_TITLES = {"Program Manager", "Windows 输入体验"}

_STRIP_PREFIX_RE = re.compile(
    r"^(?:(?:请|帮我|麻烦|给我|我想|我要|想要|能不能|可以|麻烦你)\s*)?"
    r"(?:双击|点击|点开|打开|启动|运行|进入|找到|找一下|找|搜索|搜)\s*"
)
_STRIP_GENERIC_RE = re.compile(r"^(?:游戏|程序|软件|应用|桌面上的|桌面里的)\s*")
_STRIP_SUFFIX_RE = re.compile(r"\s*(?:图标|快捷方式|程序|软件|应用)$")


def normalize_name(text: str) -> str:
    """把“打开游戏《魔女审判》图标”归一成“魔女审判”。"""
    value = str(text or "").strip()
    for _ in range(4):
        before = value
        value = _STRIP_PREFIX_RE.sub("", value)
        value = _STRIP_GENERIC_RE.sub("", value)
        value = _STRIP_SUFFIX_RE.sub("", value)
        value = value.strip(" \t\r\n「」『』“”\"'《》〈〉<>【】[]()（）")
        if value == before:
            break
    value = re.sub(r"\s+", "", value)
    return value


def _aliases(text: str) -> set:
    raw = str(text or "").strip()
    norm = normalize_name(raw)
    compact = re.sub(r"[\s《》〈〉“”\"'「」『』【】()（）\[\]_-]+", "", raw)
    return {item.lower() for item in (raw, norm, compact) if item}


def _bigrams(text: str) -> set:
    text = re.sub(r"\s+", "", str(text or "").lower())
    return {text[index:index + 2] for index in range(len(text) - 1)} or {text}


@dataclass
class Target:
    kind: str                 # desktop / steam / window / app / desktop_icon
    name: str
    score: float = 0.0
    path: str = ""
    url: str = ""
    appid: int = 0
    hwnd: int = 0
    ref: str = ""
    detail: str = ""
    extra: dict = field(default_factory=dict)

    def public(self) -> dict:
        return {
            "kind": self.kind,
            "name": self.name,
            "score": round(self.score, 1),
            "path": self.path,
            "url": self.url,
            "appid": self.appid,
            "hwnd": self.hwnd,
            "ref": self.ref,
            "detail": self.detail,
        }


def _runtime():
    # 延迟导入，避免 desktop_runtime ↔ targets 的循环。
    from . import desktop_runtime as runtime

    return runtime


def _desktop_shortcuts() -> list:
    runtime = _runtime()
    targets = []
    seen = set()
    for folder in runtime._desktop_dirs():
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            suffix = path.suffix.lower()
            if suffix not in (".lnk", ".url"):
                continue
            key = str(path).lower()
            if key in seen:
                continue
            seen.add(key)
            url = ""
            appid = 0
            if suffix == ".url":
                try:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    match = re.search(r"(?im)^URL=(.+)$", text)
                    url = match.group(1).strip() if match else ""
                    steam = re.search(r"(?i)steam://rungameid/(\d+)", url)
                    if steam:
                        appid = int(steam.group(1))
                except OSError:
                    pass
            targets.append(Target(
                kind="desktop", name=path.stem, path=str(path), url=url,
                appid=appid, detail="桌面快捷方式",
            ))
    return targets


def _steam_apps() -> list:
    runtime = _runtime()
    targets = []
    seen = set()
    for library in runtime._steam_libraries():
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            try:
                text = manifest.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            appid_match = re.search(r'"appid"\s+"(\d+)"', text)
            name_match = re.search(r'"name"\s+"([^"]+)"', text)
            if not appid_match or not name_match:
                continue
            appid = int(appid_match.group(1))
            if appid in seen:
                continue
            seen.add(appid)
            installdir_match = re.search(r'"installdir"\s+"([^"]+)"', text)
            installdir = installdir_match.group(1) if installdir_match else ""
            targets.append(Target(
                kind="steam", name=name_match.group(1), appid=appid,
                url=f"steam://rungameid/{appid}", detail="Steam 库",
                extra={"installdir": installdir} if installdir else {},
            ))
    return targets


def _desktop_icons() -> list:
    targets = []
    try:
        for item in uia.desktop_icons(limit=200):
            targets.append(Target(
                kind="desktop_icon", name=str(item.get("name") or ""),
                ref=str(item.get("ref") or ""), detail="桌面图标",
            ))
    except Exception:
        pass
    return targets


def _windows(appid_names: dict = None, steam_apps: list = None) -> list:
    targets = []
    appid_names = appid_names or {}
    steam_apps = steam_apps or []
    try:
        items = uia.list_windows(only_titled=True)
    except Exception:
        items = []
    for item in items:
        hwnd = int(item.get("hwnd") or 0)
        title = str(item.get("title") or "").strip()
        cls = str(item.get("class") or "")
        if not hwnd or not title or cls in _SHELL_CLASSES or title in _SKIP_TITLES:
            continue
        if not item.get("visible"):
            continue
        process = ""
        try:
            process = str(uia.process_image(int(item.get("pid") or 0)) or "")
        except Exception:
            process = ""
        lowered = process.lower()
        appid = 0
        aliases = []
        for app in steam_apps:
            installdir = str((app.extra or {}).get("installdir") or "")
            if installdir and installdir.lower() in lowered:
                appid = int(app.appid or 0)
                aliases.extend(appid_names.get(appid, []))
                aliases.append(app.name)
                aliases.append(installdir)
                break
        exe_stem = Path(process).stem if process else ""
        if exe_stem:
            aliases.append(exe_stem)
        aliases = list(dict.fromkeys(name for name in aliases if name))
        targets.append(Target(
            kind="window", name=title, hwnd=hwnd, appid=appid,
            detail="已打开窗口", extra={"aliases": aliases} if aliases else {},
        ))
    return targets


def _builtin_apps() -> list:
    targets = []
    try:
        for name, spec in uia.backend().apps().items():
            path = str(spec.get("path") if isinstance(spec, dict) else spec)
            if not name:
                continue
            targets.append(Target(
                kind="app", name=str(name), path=path, detail="内置程序表",
            ))
    except Exception:
        pass
    return targets


def read_targets(plugin=None, include_windows: bool = True) -> list:
    """读取本机可启动/可操作目标；桌面和 Steam 清单是主要来源。"""
    targets = []
    desktop = _desktop_shortcuts()
    steam = _steam_apps()
    targets.extend(desktop)
    targets.extend(steam)
    targets.extend(_desktop_icons())
    targets.extend(_builtin_apps())
    appid_names = {}
    for target in desktop + steam:
        if target.appid:
            appid_names.setdefault(int(target.appid), []).append(target.name)
    if include_windows:
        targets.extend(_windows(appid_names, steam))
    return targets


def _score_name(query: str, name: str) -> float:
    qn = normalize_name(query)
    cn = normalize_name(name)
    if not qn or not cn:
        return 0.0
    q_aliases = _aliases(query)
    c_aliases = _aliases(name)
    if q_aliases & c_aliases:
        return 100.0

    score = 0.0
    if qn in cn or cn in qn:
        score = 82.0 + 12.0 * min(len(qn), len(cn)) / max(len(qn), len(cn))
    else:
        score = max(score, SequenceMatcher(None, qn, cn).ratio() * 65.0)
        q_bigrams = _bigrams(qn)
        c_bigrams = _bigrams(cn)
        if q_bigrams and c_bigrams:
            overlap = len(q_bigrams & c_bigrams) / max(1, len(q_bigrams | c_bigrams))
            score = max(score, overlap * 58.0)
        q_words = set(re.findall(r"[a-z0-9][a-z0-9._-]+", str(query).lower()))
        c_words = set(re.findall(r"[a-z0-9][a-z0-9._-]+", str(name).lower()))
        if q_words and c_words:
            score = max(
                score,
                len(q_words & c_words) / max(1, len(q_words | c_words)) * 52.0,
            )
    return score


def _score(query: str, target: Target) -> float:
    names = [target.name] + list((target.extra or {}).get("aliases") or [])
    score = max((_score_name(query, name) for name in names), default=0.0)
    if score <= 0:
        return 0.0

    if target.kind == "window":
        score += 6.0          # 已经打开的窗口优先复用
    elif target.kind == "desktop":
        score += 4.0
    elif target.kind == "steam":
        score += 3.0
    elif target.kind == "app":
        score += 2.0
    if target.appid and "steam" in str(query).lower():
        score += 5.0
    return score


def resolve_target(name: str, plugin=None, include_windows: bool = True,
                   threshold: float = 48.0) -> dict:
    """先读目标清单，再按归一化/包含/相似度选最佳目标。"""
    query = str(name or "").strip()
    if not query:
        return {"ok": False, "normalized": "", "candidates": [], "ambiguous": False}
    scored = []
    for target in read_targets(plugin=plugin, include_windows=include_windows):
        score = _score(query, target)
        if score >= threshold:
            target.score = score
            scored.append(target)
    scored.sort(key=lambda item: item.score, reverse=True)

    # 同名/同别名目标只保留最可执行的一项（窗口 > 桌面快捷方式 > Steam > app > 图标）。
    def keys_of(item: Target) -> set:
        names = [item.name] + list((item.extra or {}).get("aliases") or [])
        return {
            key for key in (normalize_name(value).lower() for value in names) if key
        }

    unique = []
    seen_keys = set()
    key_sets = {}
    seen_appids = set()
    for target in scored:
        keys = keys_of(target)
        duplicate = None
        if keys & seen_keys:
            duplicate = next(
                (item for item in unique if key_sets[id(item)] & keys), None
            )
        elif target.appid and int(target.appid) in seen_appids:
            duplicate = next(
                (item for item in unique
                 if item.appid and int(item.appid) == int(target.appid)),
                None,
            )
        if duplicate is not None:
            # 把重复目标的真实名字合并成窗口/快捷方式的别名。
            aliases = duplicate.extra.setdefault("aliases", [])
            for value in [target.name] + list((target.extra or {}).get("aliases") or []):
                if value and value != duplicate.name and value not in aliases:
                    aliases.append(value)
            if target.appid and not duplicate.appid:
                duplicate.appid = int(target.appid)
            merged = key_sets[id(duplicate)] | keys
            key_sets[id(duplicate)] = merged
            seen_keys |= merged
            continue
        unique.append(target)
        key_sets[id(target)] = keys
        seen_keys |= keys
        if target.appid:
            seen_appids.add(int(target.appid))
    if not unique:
        return {
            "ok": False, "normalized": normalize_name(query),
            "candidates": [], "ambiguous": False,
        }
    best = unique[0]
    ambiguous = False
    if len(unique) > 1:
        second = unique[1]
        # 两个完全不同的名字分数很接近时，不替用户猜。
        if (best.score < 96 and second.score >= best.score - 6
                and SequenceMatcher(
                    None, normalize_name(best.name), normalize_name(second.name)
                ).ratio() < 0.7):
            ambiguous = True
    return {
        "ok": not ambiguous,
        "normalized": normalize_name(query),
        "target": best,
        "candidates": [item.public() for item in unique[:6]],
        "ambiguous": ambiguous,
    }


def suggest_names(plugin=None, limit: int = 40, include_windows: bool = False) -> list:
    """给提示词用的紧凑目标清单（去重、截断）。"""
    names = []
    seen = set()
    for target in read_targets(plugin=plugin, include_windows=include_windows):
        key = normalize_name(target.name).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        names.append(target.name)
        if len(names) >= max(1, int(limit)):
            break
    return names


def _is_launcher_title(title: str) -> bool:
    lowered = str(title or "").strip().lower()
    return any(
        key in lowered for key in (
            "启动中", "正在启动", "launching", "loading", "更新中",
            "updating", "请稍候",
        )
    ) or lowered in ("steam", "program manager", "windows 输入体验")


def _title_matches(target: Target, title: str) -> bool:
    title_norm = normalize_name(title)
    if not title_norm or _is_launcher_title(title):
        return False
    aliases = [target.name] + list(target.extra.get("aliases") or [])
    for alias in aliases:
        alias_norm = normalize_name(alias)
        if not alias_norm:
            continue
        if alias_norm in title_norm or title_norm in alias_norm:
            return True
        if SequenceMatcher(None, alias_norm, title_norm).ratio() >= 0.62:
            return True
    return False


def _focus(hwnd: int) -> None:
    try:
        from . import input as desktop_input

        desktop_input.focus_window(int(hwnd))
    except Exception:
        pass


def _wait_target_window(target: Target, before, timeout: float = 15.0) -> dict:
    """等到真正的目标窗口，而不是把“启动中...”当成成功。"""
    deadline = time.time() + max(1.0, float(timeout))
    launcher_hwnd = 0
    launcher_title = ""
    while time.time() < deadline:
        try:
            items = uia.list_windows(only_titled=True)
        except Exception:
            items = []
        for item in items:
            hwnd = int(item.get("hwnd") or 0)
            title = str(item.get("title") or "").strip()
            if not hwnd or not title or not item.get("visible"):
                continue
            if _is_launcher_title(title):
                if hwnd not in before:
                    launcher_hwnd = hwnd
                    launcher_title = title
                continue
            if _title_matches(target, title):
                return {"hwnd": hwnd, "title": title}
        time.sleep(0.4)
    return {
        "hwnd": launcher_hwnd,
        "title": launcher_title,
        "launcher": bool(launcher_hwnd),
    }


def launch_target(target: Target, plugin=None) -> dict:
    """执行已经解析/确认过的目标；不在这里猜测名字。"""
    runtime = _runtime()
    name = target.name
    if target.kind == "window":
        _focus(target.hwnd)
        return {
            "ok": True, "hwnd": int(target.hwnd),
            "summary": f"{name} 已经打开，我直接切到它",
            "matched": target.public(),
        }

    before = {int(item["hwnd"]) for item in uia.list_windows(only_titled=True)}
    if target.kind == "desktop":
        launched = runtime._launch_desktop_shortcut(Path(target.path))
        if not launched.get("ok"):
            return {"ok": False, "error": launched.get("error") or "快捷方式执行失败"}
    elif target.kind == "steam":
        launched = runtime._launch_steam_app(target.appid)
        if not launched.get("ok"):
            return {"ok": False, "error": launched.get("error") or "Steam 启动失败"}
    elif target.kind == "app":
        launched = uia.backend().launch_app(target.path or name)
        if not launched.get("ok"):
            return {"ok": False, "error": launched.get("error") or "启动失败"}
    elif target.kind == "desktop_icon":
        launched = uia.backend().click(target.ref)
        if not launched.get("ok"):
            return {"ok": False, "error": launched.get("error") or "图标点击失败"}
    else:
        return {"ok": False, "error": f"不支持的目标类型：{target.kind}"}

    found = _wait_target_window(target, before, timeout=15.0)
    if found.get("hwnd") and not found.get("launcher"):
        _focus(int(found["hwnd"]))
        return {
            "ok": True, "hwnd": int(found["hwnd"]),
            "title": found.get("title") or "",
            "summary": f"已打开{name}",
            "matched": target.public(),
        }
    if plugin is not None:
        existing = int(runtime._find_window(plugin, name, name) or 0)
        if existing:
            _focus(existing)
            return {
                "ok": True, "hwnd": existing,
                "summary": f"{name} 已经打开，我直接切到它",
                "matched": target.public(),
            }
    if found.get("launcher"):
        return {
            "ok": False, "pending": True, "still_trying": True,
            "hwnd": int(found.get("hwnd") or 0),
            "launcher_title": found.get("title") or "",
            "summary": (
                f"{name}正在启动（{found.get('title') or '启动中'}），"
                "真正的游戏窗口还没出现；可以继续等或停止。"
            ),
            "matched": target.public(),
        }
    return {
        "ok": False, "pending": True, "still_trying": True,
        "summary": f"已经让{name}启动，但窗口还没出来；可以继续等或停止。",
        "matched": target.public(),
    }


__all__ = [
    "Target", "normalize_name", "read_targets", "resolve_target",
    "launch_target", "suggest_names",
]
