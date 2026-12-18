# plugins/desktop/operator.py
# ========================================================================
# 电脑操作手：一步一个 JSON 动作，先看树、再按引用动手。
#
# 和核心动作层的区别：
#   - 核心动作层决定“要不要让电脑做事”（app_do）；
#   - 这里只负责把一件事拆成若干步并在电脑上执行，不决定说话。
#
# 感知永远是 UIA 文本树；截图只在动作是 screenshot 时发生（默认提示词不鼓励）。
# ========================================================================

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from config.api_config import config
from core.llm_interface import call_api_thinking
from core.action_valve import ACTION_VALVE, ActionIntent, state_token
from .perception import ElementRegistry, build_digest, classify_error
from .planner import plan_task
from .task_memory import remember_plan
from .trace import TRACE
from .verifier import verify_action, verify_done
from utils.monitor import append_log
from . import input as desktop_input
from . import uia

_JSON_RE = re.compile(r"\{[\s\S]*\}")

_SYSTEM = """你是辉夜在电脑上的操作手，只负责动手，不负责说话。每次只输出一个 JSON 动作，不要解释。

可用动作：
{"action":"launch","name":"程序名、exe 路径或快捷方式路径"}
{"action":"snapshot"}
{"action":"screenshot","reason":"界面读不到，想看当前窗口画面"}
{"action":"click","id":"e12"}
{"action":"set_value","id":"e12","text":"要写入的完整文本"}
{"action":"type_text","text":"要输入的文字"}
{"action":"key","keys":"ctrl+a"}
{"action":"copy","id":"e12"}
{"action":"copy_url"}
{"action":"paste","id":"e12"}
{"action":"clipboard_get"}
{"action":"clipboard_set","text":"要放进剪贴板的文字"}
{"action":"focus","id":"e12"}
{"action":"scroll","direction":"down","pages":1,"id":"e12"}
{"action":"click_at","x":640,"y":360,"button":"left","clicks":1}
{"action":"type_at","x":640,"y":360,"text":"要键入的内容"}
{"action":"drag","from":[500,400],"to":[800,400]}
{"action":"scroll_at","x":640,"y":400,"direction":"down","pages":1}
{"action":"move","x":640,"y":400}
{"action":"open_url","url":"https://example.com/"}
{"action":"close_window"}
{"action":"close_app","name":"浏览器名（可选）"}
{"action":"links","limit":20}
{"action":"url"}
{"action":"done","summary":"做完了什么"}
{"action":"fail","summary":"为什么做不到"}

规则：
1. 只输出 JSON；禁止输出解释、对话、自然语言段落——你不负责组织语言。
2. 只能使用【界面摘要】里出现过的 id；id 失效就先用 snapshot 重新拿。
3. 能用 set_value / click(id) 就不要用坐标；坐标只在语义动作失败时使用。
4. 需要坐标时，只能用【界面】里 @l,t,r,b 给出的屏幕坐标或任务里明确给的坐标，禁止猜；点击一般取矩形内靠近中心的位置。
5. 一次只走一步，动作后我会把界面变化给你。
6. 任务完成用 done，确认做不到用 fail；summary 只写事实，不写对话。
7. 如果上一步已经成功点击/聚焦同一处而界面没有变化，不要重复同一个动作，继续下一步（例如键入文字）。
8. 看到账号、登录、确认、发送等明确按钮/列表项时，直接 click；不要用连续 snapshot 一层层钻树。
9. 同一窗口最多连续观察 2 次；第 3 次必须执行点击/输入/按键，或者 done/fail。
10. 如果摘要里只有空 Pane/Document，不要自己找深层 id；系统会深取一次树，等下一轮结果。
11. 同一程序在一个任务里最多 launch 一次；已经打开就直接操作现有窗口，不要为了“刷新”反复启动。
12. 浏览器页面内容在深树里；如果摘要只有地址栏和工具栏，先执行 {"action":"links"}，不要用坐标猜页面内容。
13. 任务是找视频、网页或链接时，links 返回的“标题 + URL”就是页面上的结果；能直接回答就直接 done，summary 写“标题 + URL”，不要为了确认反复滚动或点开。
14. 只有需要进入某个结果页时才 click 对应的 Hyperlink；不要重复 launch 浏览器，也不要把空白标签页当成任务页面。
15. 任务点名网站（例如 B站/哔哩哔哩）时，用 open_url 直接打开该站点的搜索页（B站：https://search.bilibili.com/all?keyword=关键词），不要依赖浏览器默认搜索引擎。
16. 页面正在跳转时 UIA 可能短暂报错；系统会自动重试，不要因为一次读取失败就放弃。
17. 任何窗口和程序都可以操作，包括 ZCode、辉夜网页控制面板、系统设置；不要因为名字特殊就跳过。只有确实没有权限或控件不可用时才 fail。
18. “控制面板”默认指辉夜自己的网页控制面板（窗口标题含 Nascence/辉夜，地址见任务里的 panel_url），不是 Windows 的 control.exe；需要打开时用 open_url，不要 launch control。
19. 复制地址栏/输入框内容用 copy(id)，它会回读剪贴板并返回真实文本；只按 ctrl+c 不算复制成功。
20. 粘贴用 paste(id)，会返回剪贴板里实际粘贴的文本；任务提到“剪贴板里的链接”时先用 clipboard_get 确认内容，不要凭空说“已经复制好了”。
21. 复制当前网页地址栏链接用 copy_url；copy 只能用于 Edit 输入框/地址栏，不要用 copy 复制页面文字，否则会把剪贴板覆盖成非链接内容。
22. 关闭当前窗口用 close_window；关闭整个浏览器/程序用 close_app。不要用 win+d、win+e 或点击聊天项来代替关闭窗口。
23. 关闭时出现标题含“确认关闭/确认”的弹窗，不要忽略；先看弹窗内容，任务确实要关就点“确定”，只是试探/不能关就点“取消”。选择要由当前任务决定。
24. 只有【任务】明确要求“再做一次/再点一下/再翻一页/再发一次”时，才在该动作 JSON 里加 `"repeat_override": true`；其它情况不要加，重复动作会被动作阀拦下。
25. 【上一步结果】里有 error_class 时按类型处理：stale_ref 先 snapshot；element_not_found/window_not_found 重新确认窗口；disabled 换控件或等待；timeout 等待后再看；dialog_open 先看弹窗内容再点确定/取消/不保存；permission_denied 直接 fail。
26. 界面摘要显示“0 个可操作”或只有窗口标题时（Steam、游戏、自绘界面、CEF 空树），不要反复 snapshot 或盲点；用 {"action":"screenshot"} 获取当前窗口的网格截图和可点击元素。显式 screenshot 每个任务最多 3 次；UIA 空树时系统会自动补画面。
27. 桌面图标优先用 click(id)（ListItem 支持 invoke）；不要用 click_at 猜图标坐标。桌面被全屏游戏挡住时，坐标点击会打到前台游戏。
28. 动作后如果结果里出现“new_window/新窗口”，下一步先看新窗口摘要，不要继续点旧窗口；Steam 启动游戏可能慢，等窗口出现再操作。
29. 打开 Steam 游戏时，优先直接 launch 桌面快捷方式或 steam:// 地址；任务说“打开/双击桌面上的 X”时系统会先尝试快捷方式，不要自己反复点图标。
30. 启动前先看【本机目标清单】；任务名和清单名不完全一样也可以直接把任务里的名字交给 launch，系统会读取桌面/Steam/窗口清单做归一化和模糊匹配，不会直接按字面当程序名。
31. launch 返回 pending/“启动中...”时不要 done；先 snapshot 或等待，等真正的目标窗口出现再继续。系统不会把“启动中...”当成成功。
32. screenshot 返回 elements 时，每个元素已经带屏幕坐标 x/y 和网格 cell；直接 click_at 对应的 x/y，不要连续 screenshot。没有 elements 才按描述方位或键盘操作。
33. 游戏标题/菜单无法点击时，可先 focus 窗口，再用 key 方向键/enter 选择；key 动作会先把目标窗口置前。
34. 任务里的“这个/当前/它”指【当前窗口】；当前窗口已经打开时，不要 launch 其他程序，直接操作它。
35. screenshot 即使没有点名按钮，也会返回一个“下一步最该点击”的元素；看到 elements 就直接 click_at，不要再返回 screenshot/snapshot。
36. 连续两次 snapshot 没有新增控件时，必须改用 screenshot；screenshot 已经给出可点元素后，下一步必须是 click_at。
37. 截图没有 elements、但描述里有对话/菜单/画面主体时，可以点击窗口中心或描述所指区域一次，再根据结果继续；不要无限观察。
38. 【画面摘要】已经显示目标界面或目标内容（例如已进入游戏开场/对话）时，直接 done，不要为了“确认”再 screenshot。
"""


def _cfg_int(key: str, default: int) -> int:
    try:
        return int(config.get(key, default))
    except (TypeError, ValueError):
        return default


def _run_coro_sync(coro):
    """在操作手线程里同步等待视觉模型；操作手线程没有运行中的事件循环。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(target=runner, name="DesktopVision", daemon=True)
    thread.start()
    thread.join()
    if box.get("error") is not None:
        raise box["error"]
    return box.get("value")


def _vision_for_window(hwnd: int, task: str = "", title: str = "") -> str:
    """对目标窗口截图并让视觉模型转成文字；UIA 全空时用它恢复“看得见”。

    截图不是每一步都做：只在界面摘要没有可操作控件、或模型显式要 screenshot 时调用。
    """
    hwnd = int(hwnd or 0)
    if not hwnd or not uia.window_exists(hwnd):
        return ""
    path = ""
    try:
        # 最小化/被遮挡时先还原并置前，避免截到前台别的全屏窗口。
        try:
            from . import input as desktop_input

            desktop_input.focus_window(hwnd)
            time.sleep(0.25)
        except Exception:
            pass
        image = uia.capture_window_visible(hwnd)
        if image is None or uia.image_blank(image):
            temp = Path(tempfile.gettempdir()) / f"nhy_desktop_{os.getpid()}_{int(time.time())}.png"
            shot = uia.screenshot(hwnd, str(temp))
            if not shot.get("ok"):
                return ""
            path = str(temp)
        else:
            temp = Path(tempfile.gettempdir()) / f"nhy_desktop_{os.getpid()}_{int(time.time())}.png"
            image.save(temp)
            path = str(temp)

        from core.llm_interface import describe_image_from_path

        prompt = (
            f"这是电脑任务「{task}」的当前窗口截图（{title or '目标窗口'}）。"
            "请用中文简短描述界面上看到的内容，重点是：与任务有关的按钮、菜单、列表项、"
            "文字，以及它们大致在窗口的左侧/中间/右侧、上/中/下部。"
            "只写看到的，不要猜测，不要输出额外解释。"
        )
        text = _run_coro_sync(
            describe_image_from_path(
                path, prompt=prompt, max_chars=1200, max_tokens=1500, timeout=90.0
            )
        )
        text = str(text or "").strip()
        if text.startswith("[图片识别失败") or text.startswith("[图片文件不存在"):
            append_log(text)
            return ""
        return text
    except Exception as exc:
        append_log(f"[电脑] 截图识别失败：{exc}")
        return ""
    finally:
        if path:
            try:
                Path(path).unlink()
            except OSError:
                pass


_STRONG_BUTTON_HINTS = (
    "New Game", "Load Game", "Start Game", "Options", "Settings", "Gallery",
    "Exit", "开始游戏",
)
_WEAK_BUTTON_HINTS = (
    "Continue", "Play", "继续", "设置", "退出", "确定", "取消",
)
_CLICK_VERB_RE = re.compile(r"(?:点击|点一下|点开|点|按下|按|选择|选|进入)\s*$")


def _button_hint(text: str) -> str:
    raw = str(text or "")
    quoted = re.search(
        r"(?:点击|点一下|点开|点|按下|按|选择|选|进入)\s*"
        r"[「“\"']([^」”\"']{2,30})[」”\"']",
        raw,
    )
    if quoted:
        return quoted.group(1).strip()
    lowered = raw.lower()
    for name in sorted(_STRONG_BUTTON_HINTS, key=len, reverse=True):
        if name.lower() in lowered:
            return name
    for name in sorted(_WEAK_BUTTON_HINTS, key=len, reverse=True):
        index = lowered.find(name.lower())
        if index < 0:
            continue
        # “继续玩”“设置一下”是普通动词，不是按钮；只有前面紧挨点击动词才算。
        if _CLICK_VERB_RE.search(raw[max(0, index - 10):index]):
            return name
    return ""


_DEICTIC_RE = re.compile(
    r"(这个|该|当前|它|此|这款|本游戏|\b(?:this|current|it)\b)", re.IGNORECASE
)
_GAME_CLASS_HINTS = (
    "unitywndclass", "sdl_app", "unrealwindow", "glfw", "windows_window",
    "cryengine", "valve001", "launchunrealuwindowsclient",
)
_SHELL_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
}


def _is_deictic_task(text: str) -> bool:
    """任务是否用“这个/当前/它”指代已经打开的目标。"""
    return bool(_DEICTIC_RE.search(str(text or "")))


def _is_game_window(item: dict) -> bool:
    """通用判断：游戏引擎窗口类，或可执行文件位于 Steam 游戏目录。"""
    cls = str(item.get("class") or "").strip().lower()
    if cls in _GAME_CLASS_HINTS:
        return True
    try:
        path = uia.process_image(int(item.get("pid") or 0)).lower()
    except Exception:
        path = ""
    return "\\steamapps\\common\\" in path or "/steamapps/common/" in path


def _best_game_window() -> int:
    """找当前最可能是“正在玩的游戏”的窗口：前台优先，其次面积最大。"""
    try:
        items = uia.list_windows(only_titled=True)
    except Exception:
        return 0
    candidates = [
        item for item in items
        if item.get("visible")
        and item.get("title")
        and str(item.get("class") or "") not in _SHELL_CLASSES
        and _is_game_window(item)
    ]
    if not candidates:
        return 0
    foreground = int(uia.foreground_window() or 0)
    for item in candidates:
        if int(item.get("hwnd") or 0) == foreground:
            return foreground
    candidates.sort(
        key=lambda item: (
            max(0, int((item.get("rect") or [0, 0, 0, 0])[2])
                - int((item.get("rect") or [0, 0, 0, 0])[0]))
            * max(0, int((item.get("rect") or [0, 0, 0, 0])[3])
                  - int((item.get("rect") or [0, 0, 0, 0])[1]))
        ),
        reverse=True,
    )
    return int(candidates[0].get("hwnd") or 0)


def _initial_task_window(task: str, context: str = "") -> int:
    """任务开始时的目标窗口：点名窗口优先；“这个游戏/继续玩”绑定到已打开游戏。"""
    hwnd = _task_window(task, context)
    if hwnd:
        return int(hwnd)
    blob = f"{task} {context}".lower()
    game_intent = any(key in blob for key in ("游戏", "玩"))
    if _is_deictic_task(task) or game_intent:
        game = _best_game_window()
        if game:
            return game
        # 说的是游戏但当前没有游戏窗口：不要回退到前台（可能正是终端或 ZCode），
        # 交给动作层先去启动/确认目标。
        if game_intent:
            return 0
    if _is_deictic_task(task):
        foreground = int(uia.foreground_window() or 0)
        if foreground:
            try:
                item = next(
                    (
                        row for row in uia.list_windows(only_titled=True)
                        if int(row.get("hwnd") or 0) == foreground
                    ),
                    {},
                )
                cls = str(item.get("class") or "")
                title = str(item.get("title") or "")
            except Exception:
                cls, title = "", ""
            if title and cls not in _SHELL_CLASSES:
                return foreground
    return 0


def _explicit_repeat_task(task: str) -> bool:
    """任务本身是否明确要求重复；模型不能自己给 repeat_override 开口子。"""
    return bool(re.search(
        r"(再|重新|继续|又|强制).{0,8}(打开|启动|试|做|发|点|翻|来|看|玩)"
        r"|再来一次|再试一次|重新来|继续点|继续玩|接着玩",
        str(task or ""),
    ))


def _visual_mode_needed(snap: dict, prompt_text: str, hwnd: int) -> bool:
    """何时进入“每步截图回传”：非桌面/任务栏，且 UIA 可操作项为 0 或文本过少。"""
    if not hwnd:
        return False
    try:
        item = next(
            (
                row for row in uia.list_windows(only_titled=True)
                if int(row.get("hwnd") or 0) == int(hwnd)
            ),
            {},
        )
        if not item or not item.get("visible"):
            return False
        if str(item.get("class") or "") in _SHELL_CLASSES:
            return False
        rect = item.get("rect") or [0, 0, 0, 0]
        if int(rect[2]) - int(rect[0]) < 200 or int(rect[3]) - int(rect[1]) < 150:
            return False
    except Exception:
        pass
    if "[控件] 0 个可操作" in str(prompt_text or ""):
        return True
    try:
        elements = snap.get("elements") or []
        text = str(snap.get("text") or "").strip()
    except Exception:
        return False
    threshold = max(20, _cfg_int("desktop_visual_text_threshold", 120))
    return not elements and len(text) < threshold


def _should_skip_deictic_launch(task: str, name: str, window: int) -> bool:
    """当前窗口已经代表“这个/当前”时，不允许再启动别的程序。"""
    if not window or not _is_deictic_task(task):
        return False
    explicit = str(name or "").strip().lower()
    if explicit in ("这个", "这个游戏", "当前", "当前游戏", "它", "this", "it"):
        return True
    if explicit and explicit in str(task or "").lower():
        return False
    return True


_CELL_RE = re.compile(r"([A-L])\s*([1-8])", re.IGNORECASE)
_PIXEL_RE = re.compile(r"(\d{1,4})\s*[,，]\s*(\d{1,4})")
_LIST_INTENT_RE = re.compile(
    r"(?:有哪些|列出|列一下|看看|查看|识别).{0,10}"
    r"(?:按钮|选项|菜单|控件|图标)"
    r"|(?:按钮|选项|菜单|控件|图标).{0,6}(?:有哪些|列表)"
)


def _cells_in_text(text: str) -> list:
    cells = []
    for match in _CELL_RE.finditer(str(text or "")):
        cell = match.group(1).upper() + match.group(2)
        if cell not in cells:
            cells.append(cell)
    return cells


def _pixel_in_text(text: str, width: int, height: int):
    for match in _PIXEL_RE.finditer(str(text or "")):
        try:
            x, y = int(match.group(1)), int(match.group(2))
        except ValueError:
            continue
        if 0 <= x < int(width) and 0 <= y < int(height):
            return x, y
    return None


def _point_label(text: str) -> str:
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip(" \t-•*·>\"'“”")
        if not line or line.upper() == "NONE":
            continue
        cleaned = _PIXEL_RE.sub(" ", line)
        cleaned = _CELL_RE.sub(" ", cleaned)
        cleaned = cleaned.strip(" \t-•*·>|｜:：,，\"'“”")
        if 1 < len(cleaned) <= 40:
            return cleaned
    return ""


_VISUAL_MARKER_RE = re.compile(
    r"^\s*(POINT|CELL|LABEL|TEXT|SUMMARY)\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)


def _visual_markers(text: str) -> dict:
    """解析 POINT/CELL/LABEL/TEXT/SUMMARY 结构化回传；兼容多行正文。"""
    values = {}
    current = ""
    for raw_line in str(text or "").splitlines():
        match = _VISUAL_MARKER_RE.match(raw_line)
        if match:
            current = match.group(1).upper()
            values[current] = match.group(2).strip()
            continue
        if current and raw_line.strip():
            values[current] = (
                str(values.get(current) or "") + "\n" + raw_line.strip()
            ).strip()
    return values


def _clean_reading(text: str) -> str:
    value = str(text or "").strip()
    if value.upper() in ("NONE", "无", "（无）", "没有"):
        return ""
    return value[:800]


def _combined_lines(text: str) -> list:
    """去掉“第一行/POINT:”等前缀，保留模型按行返回的字段。"""
    lines = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(
            r"^(第[一二三四五六七八]行|POINT|CELL|LABEL|TEXT|SUMMARY)"
            r"\s*[:：]\s*",
            "", line, flags=re.IGNORECASE,
        )
        line = re.sub(r"^\d+[.、)]\s*", "", line)
        if line:
            lines.append(line.strip())
    return lines


def _reading_from_reply(text: str, hint: str = "") -> dict:
    markers = _visual_markers(text)
    reading = _clean_reading(markers.get("TEXT", ""))
    summary = str(markers.get("SUMMARY") or "").strip()
    if reading or summary:
        return {"reading_text": reading, "scene_summary": summary}
    lines = _combined_lines(text)
    offset = 2 if hint else 3
    if len(lines) > offset:
        reading = _clean_reading(lines[offset])
    if len(lines) > offset + 1:
        summary = lines[offset + 1].strip()
    elif not summary and len(lines) > offset:
        summary = lines[offset].strip()
    if not reading and not summary:
        # 模型经常把字段压成一行；把坐标/格子描述去掉，剩余部分当页面文字。
        cleaned = _PIXEL_RE.sub(" ", text)
        cleaned = re.sub(
            r"第?\s*\d+\s*列\s*第?\s*\d+\s*行"
            r"(?:\s*[（(][^）)]*[）)])?",
            " ", cleaned,
        )
        cleaned = _CELL_RE.sub(" ", cleaned)
        cleaned = cleaned.strip(" \t-•*·>|｜:：,，\"'“”")
        if len(cleaned) > 1:
            reading = _clean_reading(cleaned)
            summary = cleaned[:120]
    return {"reading_text": reading, "scene_summary": summary}


def _description_from_text(text: str) -> str:
    match = re.search(r"\{[\s\S]*\}", str(text or ""))
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict) and str(data.get("description") or "").strip():
                return str(data["description"]).strip()
        except (TypeError, ValueError):
            pass
    return str(text or "").strip()


def _elements_from_text(text: str) -> list:
    """兼容视觉模型主动返回 JSON 或“名称 | 格子”的旧格式。"""
    elements = []
    match = re.search(r"\{[\s\S]*\}", str(text or ""))
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict) and isinstance(data.get("elements"), list):
                elements = [item for item in data["elements"] if isinstance(item, dict)]
                if elements:
                    return elements
        except (TypeError, ValueError):
            pass
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip(" \t-•*·>")
        if not line:
            continue
        if re.match(r"^(POINT|CELL|LABEL|TEXT|SUMMARY)\s*[:：]", line, re.I):
            continue
        named = list(re.finditer(
            r"([^|｜:：]{1,60})[|｜:：]\s*([A-L])\s*([1-8])", line
        ))
        if not named:
            named = list(re.finditer(
                r"([A-Za-z0-9\u4e00-\u9fff][^\n|｜:：]{1,50}?)"
                r"\s*(?:在|位于|格子|cell)\s*([A-L])\s*([1-8])",
                line, re.IGNORECASE,
            ))
        for item_match in named:
            name = item_match.group(1).strip(" \t-•*·>\"'“”")
            if not name or len(name) > 40:
                continue
            cell = item_match.group(2) + item_match.group(3)
            if any(
                existing.get("name") == name and existing.get("cell") == cell
                for existing in elements
            ):
                continue
            elements.append({"name": name, "cell": cell})
    return elements


def _cell_relative(cell: str, cols: int = 12, rows: int = 8):
    match = re.match(r"([A-L])\s*([1-8])", str(cell or "").upper())
    if not match:
        return None
    column = ord(match.group(1)) - 65
    row = int(match.group(2)) - 1
    return (column + 0.5) / cols, (row + 0.5) / rows


def _refine_in_cells(image, cells: list, hint: str, task: str,
                     cols: int = 12, rows: int = 8):
    """格内再截图：第一轮只给出格子时，裁出该区域再问一次精确中心。

    这是逼近按钮的下策：慢，但比直接用格子中心准，尤其按钮压在格线上时。
    返回裁剪图坐标系换算回的 (x, y) 像素坐标；失败返回 None。
    """
    indexes = []
    for cell in cells or []:
        match = re.match(r"([A-L])\s*([1-8])", str(cell or "").upper())
        if match:
            indexes.append((ord(match.group(1)) - 65, int(match.group(2)) - 1))
    if not indexes or image is None:
        return None
    width, height = image.size
    cell_w, cell_h = width / float(cols), height / float(rows)
    min_col = min(item[0] for item in indexes)
    max_col = max(item[0] for item in indexes)
    min_row = min(item[1] for item in indexes)
    max_row = max(item[1] for item in indexes)
    # 外扩半格：按钮中心在格线上时，两张格子各裁一部分，避免裁掉按钮。
    left = max(0, int((min_col - 0.5) * cell_w))
    top = max(0, int((min_row - 0.5) * cell_h))
    right = min(width, int((max_col + 1.5) * cell_w))
    bottom = min(height, int((max_row + 1.5) * cell_h))
    if right - left < 40 or bottom - top < 40:
        return None
    crop = image.crop((left, top, right, bottom))
    crop_w, crop_h = crop.size
    temp = Path(tempfile.gettempdir()) / (
        f"nhy_crop_{os.getpid()}_{time.time_ns()}.png"
    )
    try:
        crop.save(temp)
        from core.llm_interface import describe_image_from_path

        target = hint or "下一步应该点击的位置"
        prompt = (
            f"这是从窗口截图裁出的局部图（{crop_w}x{crop_h} 像素）。"
            f"任务：「{task}」。\n"
            f"要找的是「{target}」。\n"
            "第一行只输出它中心在这张局部图中的像素坐标，格式 x,y"
            "（例如 80,45）；第二行只输出 3x3 网格中的格子"
            "（列 A-C，行 1-3，例如 B2）。不要描述画面，不要解释。"
        )
        text = _run_coro_sync(
            describe_image_from_path(
                str(temp), prompt=prompt, max_tokens=1600,
                full=True, timeout=90.0,
            )
        )
        text = str(text or "").strip()
        point = _pixel_in_text(text, crop_w, crop_h)
        if point:
            return left + point[0], top + point[1]
        cell_match = re.search(r"([A-C])\s*([1-3])", text, re.IGNORECASE)
        if cell_match:
            column = ord(cell_match.group(1).upper()) - 65
            row = int(cell_match.group(2)) - 1
            return (
                left + int((column + 0.5) * crop_w / 3.0),
                top + int((row + 0.5) * crop_h / 3.0),
            )
    except Exception as exc:
        append_log(f"[电脑] 格内细分失败：{exc}")
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
    return None


def _screen_token(image) -> str:
    """画面指纹：UIA 空树时用来判断点击后画面到底有没有变化。"""
    try:
        small = image.convert("L").resize((32, 18))
        return hashlib.sha1(small.tobytes()).hexdigest()[:16]
    except Exception:
        return ""


def _publish_visual_reading(hwnd: int, info: dict) -> None:
    """把一步截图解读回传认知循环；动作层不等待、不读取返回。"""
    if not isinstance(info, dict):
        return
    text = str(info.get("reading_text") or "").strip()
    summary = str(info.get("scene_summary") or "").strip()
    if not text and not summary:
        return
    try:
        from core.apps import APP_CONTEXT

        title = uia.window_title(int(hwnd or 0)) or "可视窗口"
        APP_CONTEXT.remember_visual(title, text, summary)
        TRACE.event(
            "visual_reading", hwnd=int(hwnd or 0),
            chars=len(text), summary_chars=len(summary),
        )
    except Exception as exc:
        append_log(f"[电脑] 回传画面解读失败：{exc}")


def _read_visual_text(image, task: str, title: str) -> dict:
    """单独读画面文字：只抄录 + 一句摘要，不找坐标，避免拖慢点击。"""
    if image is None:
        return {"reading_text": "", "scene_summary": ""}
    temp = Path(tempfile.gettempdir()) / (
        f"nhy_read_{os.getpid()}_{time.time_ns()}.png"
    )
    try:
        image.save(temp)
        from core.llm_interface import describe_image_from_path

        prompt = (
            f"这是窗口截图（{title or '目标窗口'}），任务背景：「{task}」。\n"
            "请逐字抄录画面里所有可读文字（对白、字幕、按钮、菜单），"
            "保持原顺序，不要漏掉正文。\n"
            "最后单独一行写：SUMMARY: 一句话描述画面（谁、在哪里、发生了什么）。\n"
            "不要解释，不要输出坐标。"
        )
        text = _run_coro_sync(
            describe_image_from_path(
                str(temp), prompt=prompt, max_chars=800,
                max_tokens=800, timeout=25.0,
            )
        )
        text = str(text or "").strip()
        if not text or text.startswith(("[图片识别失败", "[图片文件不存在")):
            return {"reading_text": "", "scene_summary": ""}
        summary = ""
        match = re.search(
            r"(?is)\bSUMMARY\s*[:：]\s*(.+?)\s*$", text,
        )
        if match:
            summary = match.group(1).strip()
            text = text[:match.start()].strip()
        text = re.sub(r"(?im)^\s*TEXT\s*[:：]\s*", "", text).strip()
        return {
            "reading_text": _clean_reading(text),
            "scene_summary": summary[:300],
        }
    except Exception as exc:
        append_log(f"[电脑] 画面文字读取失败：{exc}")
        return {"reading_text": "", "scene_summary": ""}
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _vision_elements_for_window(hwnd: int, task: str = "", title: str = "",
                                 with_reading: bool = False) -> dict:
    """截图叠加网格，让视觉模型直接返回可点击元素和屏幕坐标。

    只返回文字描述时，动作模型知道“New Game 在左下”，但不知道点哪里；
    这里把 8x8 网格和元素单元格一起返回，动作层可以直接 click_at。
    """
    hwnd = int(hwnd or 0)
    screen_token = ""
    if not hwnd or not uia.window_exists(hwnd):
        return {
            "description": "", "elements": [], "screen_token": "",
            "reading_text": "", "scene_summary": "",
        }
    path = ""
    try:
        try:
            from . import input as desktop_input

            desktop_input.focus_window(hwnd)
            time.sleep(0.25)
        except Exception:
            pass
        image = uia.capture_window_visible(hwnd)
        if image is None or uia.image_blank(image):
            return {
                "description": "", "elements": [], "screen_token": "",
                "reading_text": "", "scene_summary": "",
            }

        from PIL import ImageDraw, ImageFont

        # 大屏截图先缩到 1280 宽：视觉模型响应更快，网格相对坐标不变。
        if image.width > 1280:
            image.thumbnail((1280, 1280))

        cols, rows = 12, 8
        width, height = image.size
        clean_image = image.copy()
        screen_token = _screen_token(clean_image)
        draw = ImageDraw.Draw(image)
        color = (0, 255, 255)
        try:
            font = ImageFont.truetype(
                "arial.ttf", max(16, int(height / 55))
            )
        except Exception:
            font = ImageFont.load_default()
        for index in range(cols + 1):
            x = int(width * index / cols)
            draw.line([(x, 0), (x, height)], fill=color, width=2)
        for index in range(rows + 1):
            y = int(height * index / rows)
            draw.line([(0, y), (width, y)], fill=color, width=2)
        for index in range(cols):
            x = int(width * index / cols) + 4
            draw.text((x, 4), chr(65 + index), fill=color, font=font)
        for index in range(rows):
            y = int(height * index / rows) + 4
            draw.text((4, y), str(index + 1), fill=color, font=font)

        temp = Path(tempfile.gettempdir()) / (
            f"nhy_grid_{os.getpid()}_{time.time_ns()}.png"
        )
        image.save(temp)
        path = str(temp)

        from core.llm_interface import describe_image_from_path

        hint = _button_hint(f"{task} {title}")
        data = {}
        raw_elements = []
        reading_text = ""
        scene_summary = ""
        if hint:
            # 只问坐标：游戏菜单上文字提取会让模型返回空，点击优先。
            prompt = (
                "这是窗口截图，图上叠加了 12x8 网格：列 A-L 从左到右，"
                "行 1-8 从上到下。\n"
                f"任务要找的按钮是「{hint}」。\n"
                "第一行只输出这个按钮中心在图片中的像素坐标，格式 x,y"
                "（例如 250,640）；第二行只输出它所在的格子（例如 C7）。"
                "如果按钮压在格线上，第二行可以写多个格子，例如 C7,C8。"
                "不要描述画面，不要解释。"
            )
            text = _run_coro_sync(
                describe_image_from_path(
                    path, prompt=prompt, max_tokens=1600,
                    full=True, timeout=90.0,
                )
            )
            text = str(text or "").strip()
            cells = _cells_in_text(text)
            point = _pixel_in_text(text, width, height)
            if point is None and cells:
                refined = _refine_in_cells(
                    clean_image, cells, hint, task, cols, rows,
                )
                if refined:
                    point = refined
            if point is not None:
                pixel_x, pixel_y = point
                column = min(cols - 1, max(0, int(pixel_x * cols / width)))
                row = min(rows - 1, max(0, int(pixel_y * rows / height)))
                cell = chr(65 + column) + str(row + 1)
                raw_elements = [{
                    "name": hint, "cell": cell,
                    "x": pixel_x / float(width),
                    "y": pixel_y / float(height),
                }]
                data = {"description": f"{hint} 在网格 {cell}"}
            elif cells:
                cell = cells[0]
                raw_elements = [{"name": hint, "cell": cell}]
                data = {"description": f"{hint} 在网格 {cell}"}
            else:
                data = {
                    "description": scene_summary
                    or f"{hint} 没有在画面中定位到"
                }
        else:
            # 没有明确按钮名时，默认只问“下一步最该点哪里”。
            # 但任务本身要求列按钮时，仍返回多个“名称 | 格子”，避免只给一个点。
            if _LIST_INTENT_RE.search(task):
                prompt = (
                    f"这是电脑任务「{task}」的当前窗口截图"
                    f"（{title or '目标窗口'}）。图上叠加了 12x8 网格："
                    "列 A-L 从左到右，行 1-8 从上到下。\n"
                    "请逐行列出画面里可以点击的按钮、菜单项、图标或选项，"
                    "格式为：\n名称 | 格子\n例如：New Game | C7\n"
                    "按钮压在格线上时可以写多个格子，例如 C7,C8。"
                    "只列看到的，不确定的不要列；不要输出 JSON，不要解释。"
                )
            else:
                prompt = (
                    f"这是当前窗口截图，任务：「{task}」。"
                    "图上叠加了 12x8 网格：列 A-L 从左到右，行 1-8 从上到下。\n"
                    "请找出下一步最该点击的一个按钮、选项或互动位置。\n"
                    "第一行只输出中心像素坐标，格式 x,y（例如 640,700）；"
                    "第二行只输出格子（例如 F8；压在格线上可以写 F8,F9）；"
                    "第三行只输出名称或作用（例如 推进对话）。\n"
                    "如果任务要求继续/推进/玩，优先选能推进流程的主区域"
                    "（对话、画面中央、下一步/继续），不要选设置、菜单或装饰性图标。\n"
                    "如果画面上没有可点击位置，第一行只输出 NONE。"
                    "不要描述整张图，不要解释。"
                )
            text = _run_coro_sync(
                describe_image_from_path(
                    path, prompt=prompt, max_tokens=1600,
                    full=True, timeout=90.0,
                )
            )
            text = str(text or "").strip()
            markers = _visual_markers(text)
            legacy_elements = _elements_from_text(text)
            if legacy_elements:
                raw_elements = legacy_elements
                if markers:
                    data = {
                        "description": scene_summary
                        or f"识别到 {len(legacy_elements)} 个可点击项"
                    }
                else:
                    data = {"description": _description_from_text(text)}
            else:
                points = (
                    _pixel_in_text(markers.get("POINT", ""), width, height)
                    or _pixel_in_text(text, width, height)
                )
                cells = _cells_in_text(markers.get("CELL", "")) or _cells_in_text(text)
                label = (
                    str(markers.get("LABEL") or "").strip()
                    or _point_label(text)
                )
                if points is None and cells:
                    refined = _refine_in_cells(
                        clean_image, cells, label, task, cols, rows,
                    )
                    if refined:
                        points = refined
                if points is not None:
                    pixel_x, pixel_y = points
                    column = min(cols - 1, max(0, int(pixel_x * cols / width)))
                    row = min(rows - 1, max(0, int(pixel_y * rows / height)))
                    cell = chr(65 + column) + str(row + 1)
                    name = label or "下一步"
                    raw_elements = [{
                        "name": name, "cell": cell,
                        "x": pixel_x / float(width),
                        "y": pixel_y / float(height),
                    }]
                    data = {"description": f"最该点击：{name} 在网格 {cell}"}
                elif cells:
                    name = label or "下一步"
                    raw_elements = [{"name": name, "cell": cells[0]}]
                    data = {"description": f"最该点击：{name} 在网格 {cells[0]}"}
                else:
                    data = {
                        "description": scene_summary
                        or label
                        or "已截图，但没有找到可点击位置"
                    }
        if not text or text.startswith(("[图片识别失败", "[图片文件不存在")):
            # 网格图偶尔会让视觉模型返回空；退回普通描述，
            # 至少让 screenshot 不是“失败”，动作模型还能用键盘兜底。
            fallback = _vision_for_window(hwnd, task, title)
            fallback = str(fallback or "").strip()
            return {
                "description": fallback,
                "elements": [],
                "screen_token": screen_token,
                "reading_text": "",
                "scene_summary": fallback,
            }

        match = re.search(r"\{[\s\S]*\}", text)
        if match and not raw_elements:
            try:
                data = json.loads(match.group(0))
            except (TypeError, ValueError):
                data = {}
        raw_elements = raw_elements or data.get("elements") or []
        if not raw_elements:
            # 兼容“名称 | C7”和“New Game 在 C7”两种自然语言输出。
            for line in text.splitlines():
                line = line.strip(" \t-•*·>")
                if not line:
                    continue
                item_match = re.search(
                    r"([^|｜:：]{1,60})[|｜:：]\s*([A-L])\s*([1-8])", line
                )
                if not item_match:
                    item_match = re.search(
                        r"([A-Za-z0-9\u4e00-\u9fff][^\n|｜:：]{1,50}?)"
                        r"\s*(?:在|位于|格子|cell)\s*([A-L])\s*([1-8])",
                        line, re.IGNORECASE,
                    )
                if not item_match:
                    continue
                name = item_match.group(1).strip(" \t-•*·>\"'“”")
                if not name or len(name) > 40:
                    continue
                raw_elements.append({
                    "name": name,
                    "cell": item_match.group(2) + item_match.group(3),
                })
        description = str(data.get("description") or text).strip()
        left, top, right, bottom = uia.window_rect(hwnd)
        elements = []
        for item in raw_elements:
            if not isinstance(item, dict):
                continue
            cell = str(item.get("cell") or "").strip().upper()
            cell_match = re.match(r"([A-L])\s*([1-8])", cell)
            relative_x = None
            relative_y = None
            try:
                if item.get("x") is not None and item.get("y") is not None:
                    relative_x = max(0.0, min(1.0, float(item.get("x"))))
                    relative_y = max(0.0, min(1.0, float(item.get("y"))))
            except (TypeError, ValueError):
                relative_x = None
                relative_y = None
            if cell_match and relative_x is None:
                column = ord(cell_match.group(1)) - 65
                row = int(cell_match.group(2)) - 1
                relative_x = (column + 0.5) / cols
                relative_y = (row + 0.5) / rows
            if relative_x is None or relative_y is None:
                continue
            if not cell:
                column = min(cols - 1, max(0, int(relative_x * cols)))
                row = min(rows - 1, max(0, int(relative_y * rows)))
                cell = chr(65 + column) + str(row + 1)
            elements.append({
                "name": str(item.get("name") or ""),
                "cell": cell,
                "x": int(left + relative_x * (right - left)),
                "y": int(top + relative_y * (bottom - top)),
            })
        if hint and elements:
            first = elements[0]
            grid = f"，格子 {first.get('cell')}" if first.get("cell") else ""
            description = (
                f"{hint} 在屏幕 ({first.get('x')},{first.get('y')}){grid}"
            )
        if with_reading:
            # 坐标请求完成后再读页面文字，串行执行，避免两个视觉请求抢接口。
            reading = _read_visual_text(clean_image, task, title)
            reading_text = reading.get("reading_text") or ""
            scene_summary = reading.get("scene_summary") or ""
        return {
            "description": description,
            "elements": elements,
            "screen_token": screen_token,
            "reading_text": reading_text,
            "scene_summary": scene_summary,
        }
    except Exception as exc:
        append_log(f"[电脑] 网格截图识别失败：{exc}")
        return {
            "description": "", "elements": [], "screen_token": screen_token,
            "reading_text": "", "scene_summary": "",
        }
    finally:
        if path:
            try:
                Path(path).unlink()
            except OSError:
                pass


def _new_window_after(before, prefer: str = "", old_window: int = 0) -> dict:
    """动作后新出现的顶层窗口；用于桌面图标启动游戏/弹出对话框后的自动切换。"""
    before = set(before or ())
    try:
        items = uia.list_windows(only_titled=True)
    except Exception:
        return {}
    terms = []
    for term in re.findall(r"[a-z0-9][a-z0-9._-]{2,}", str(prefer or "").lower()):
        terms.append(term)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", str(prefer or "")):
        terms.extend(run[index:index + 2] for index in range(len(run) - 1))
    candidates = []
    for item in items:
        hwnd = int(item.get("hwnd") or 0)
        title = str(item.get("title") or "").strip()
        cls = str(item.get("class") or "")
        if not hwnd or hwnd in before or hwnd == int(old_window or 0):
            continue
        if not item.get("visible") or not title:
            continue
        if cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            continue
        if title in ("Program Manager", "Windows 输入体验"):
            continue
        lowered = title.lower()
        score = sum(1 for term in terms if term and term in lowered)
        candidates.append((score, hwnd, title))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    score, hwnd, title = candidates[0]
    return {"hwnd": hwnd, "title": title, "score": score}


def _compact_tree(text: str) -> str:
    keep = []
    for line in (text or "").splitlines():
        if "[窗口 " in line:
            keep.append(line)
            continue
        if re.search(r'\b(Pane|Document|Group)\s+""', line) and "actions=" not in line and "value=" not in line:
            continue
        keep.append(line)
    return "\n".join(keep)


def _compact_browser_web(text: str) -> str:
    """浏览器树去掉工具栏/书签栏，只保留地址栏和网页 Document 之后的内容。

    Chromium 的网页内容前面有大量浏览器自身控件（书签、扩展、菜单），
    很容易把 9000 字预算吃光，导致“总览/插件/关闭面板”这些网页按钮
    根本没进入模型看到的树。
    """
    lines = (text or "").splitlines()
    if not lines:
        return ""
    doc_index = None
    for index, line in enumerate(lines):
        if not re.search(r"\bDocument\s+\"", line):
            continue
        if ('value="http://' in line or 'value="https://' in line
                or 'value="app://' in line):
            doc_index = index
            break
    if doc_index is None:
        return text
    header = [lines[0]] if lines[0].startswith("[窗口 ") else []
    address = [
        line for line in lines[:doc_index]
        if 'Edit "地址和搜索栏"' in line or 'Edit "Address' in line
    ]
    return "\n".join(header + address + lines[doc_index:])


def _has_interactive_nodes(text: str) -> bool:
    return bool(re.search(
        r'\b(Button|Edit|ListItem|MenuItem|TabItem|CheckBox|RadioButton|ComboBox)\s+"',
        text or "",
    ) or "actions=invoke" in (text or "") or "actions=select" in (text or ""))


_LINK_RE = re.compile(
    r'(\S+)\s+Hyperlink\s+"((?:[^"\\]|\\.)*)"\s+value="(https?://[^"]+)"'
)
_NAV_LINK_NAMES = {
    "首页", "番剧", "直播", "游戏中心", "会员购", "漫画", "赛事", "下载客户端",
    "投稿", "消息", "动态", "收藏", "历史", "创作中心", "专栏", "综合", "视频",
    "影视", "用户", "更多", "登录", "注册", "客户端下载", "首页首页",
}


def _extract_links(text: str, limit: int = 30) -> list:
    """从 UIA 树里取 Hyperlink 的标题、URL 和引用。"""
    by_url = {}
    order = []
    for line in str(text or "").splitlines():
        match = _LINK_RE.search(line)
        if not match:
            continue
        ref, name, url = match.group(1), match.group(2).strip(), match.group(3).strip()
        name = name.replace('\\"', '"').strip()
        if not name or name in _NAV_LINK_NAMES or len(name) < 2:
            continue
        if url.lower().startswith("javascript:"):
            continue
        if url not in by_url:
            by_url[url] = {"ref": ref, "title": name, "url": url}
            order.append(url)
        elif len(name) < len(by_url[url]["title"]):
            # 同一个结果通常有两个链接：一个带播放量/时长，一个干净标题。
            # 保留更干净、更短的那个标题。
            by_url[url]["ref"] = ref
            by_url[url]["title"] = name
    result = [by_url[url] for url in order]
    # 视频结果优先，广告/用户主页/导航排在后面。
    result.sort(key=lambda item: 0 if "/video/" in item["url"] else 1)
    return result[: max(1, int(limit))]


def _link_summary(text: str, limit: int = 10) -> str:
    links = _extract_links(text, limit=limit)
    if not links:
        return ""
    lines = ["【页面链接】（标题 + URL，可直接用于回答）"]
    for item in links:
        title = item["title"][:90]
        lines.append(f"- {title}  {item['url']}")
    return "\n".join(lines)


_CONTROL_RE = re.compile(
    r'(\S+)\s+(Button|Edit|ListItem|TabItem|CheckBox|RadioButton|ComboBox|MenuItem)\s+"([^"]*)"'
)
_CONTROL_SKIP = {
    "关闭", "关闭此视图", "新标签页", "标签页搜索", "打开新的标签页",
    "收起标签页", "标签页分组", "最小化", "最大化", "恢复",
}


def _control_summary(text: str, limit: int = 24) -> str:
    """把网页里的按钮/输入框/列表项单独列出来。

    视频页/控制面板的内容很长，播放按钮、配置按钮经常在 9000 字截断之外；
    单独列引用，模型就不需要靠猜坐标。
    """
    seen = set()
    items = []
    for line in str(text or "").splitlines():
        match = _CONTROL_RE.search(line)
        if not match:
            continue
        ref, role, name = match.group(1), match.group(2), match.group(3).strip()
        if not name or name in _CONTROL_SKIP:
            continue
        key = (role, name)
        if key in seen:
            continue
        seen.add(key)
        items.append((role, name, ref))
    if not items:
        return ""
    lines = ["【页面控件】（可 click 的引用）"]
    for role, name, ref in items[: max(1, int(limit))]:
        lines.append(f"- {role} \"{name[:70]}\" → {ref}")
    return "\n".join(lines)


def _has_page_content(text: str) -> bool:
    """浏览器树里是否已经露出网页内容（不仅仅是地址栏和工具栏）。"""
    if "Hyperlink" in (text or "") and 'value="http' in (text or ""):
        return True
    match = re.search(r'\bDocument\s+"([^"]*)"', text or "")
    return bool(match and match.group(1).strip())


def _snapshot(backend, window, **kwargs) -> dict:
    """页面跳转时 Chromium 的可访问性树会短暂不可用，重试几次再放弃。"""
    last = None
    for attempt in range(3):
        try:
            return backend.snapshot(window=window, **kwargs)
        except Exception as exc:
            last = exc
            time.sleep(0.6 * (attempt + 1))
    raise last if last else RuntimeError("读取界面失败")


def _is_browser_window(window: int) -> bool:
    if not window:
        return False
    try:
        image = uia.process_image(uia.window_pid(window))
        return os.path.basename(str(image or "")).lower() in {
            "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
        }
    except Exception:
        return False


def _launch_browser_url(backend, url: str, prefer: str = "") -> dict:
    """用一个独立的新窗口打开网址，避免把控制面板所在的标签页顶掉。"""
    name = "Cent Browser"
    table = {}
    try:
        table = backend.apps()
    except Exception:
        pass
    exe = ""
    for key, spec in table.items():
        if str(key).lower() == name.lower():
            exe = str(spec.get("path") if isinstance(spec, dict) else spec)
            break
    before = {int(item["hwnd"]) for item in uia.list_windows(only_titled=True)}
    try:
        result = backend.launch_app(name, args=["--new-window", url])
    except Exception as exc:
        return {"ok": False, "error": f"启动浏览器失败：{exc}"}
    if not result.get("ok"):
        return result
    hwnd = _find_new_window(
        int(result.get("pid") or 0), before, prefer=prefer, exe=exe
    )
    time.sleep(0.8)
    if not hwnd:
        return {"ok": False, "error": "浏览器窗口没有出现"}
    return {"ok": True, "hwnd": hwnd, "via": "open_url_launch", "url": url}


def _parse(raw: str) -> dict:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = text.removeprefix("```").removeprefix("json").removesuffix("```").strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    match = _JSON_RE.search(text)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    # 模型常在 summary 里直接写英文双引号（如视频标题），JSON 因此失效；
    # done/fail 是终止动作，不能因为一个引号就继续空转到 12 步。
    fallback = re.search(r'"action"\s*:\s*"(done|fail)"', text)
    if fallback:
        summary = ""
        summary_match = re.search(r'"summary"\s*:\s*"(.*)', text, re.S)
        if summary_match:
            summary = summary_match.group(1).strip()
            if summary.endswith("}"):
                summary = summary[:-1].rstrip()
            if summary.endswith('"'):
                summary = summary[:-1].rstrip()
        return {"action": fallback.group(1), "summary": summary}
    return {}


def _element_label(action: dict) -> str:
    return str(action.get("id") or action.get("sid") or action.get("ref") or "")


def _describe(action: dict) -> str:
    kind = str(action.get("action") or "")
    if kind == "launch":
        return f"启动 {action.get('name') or '程序'}"
    if kind == "click":
        return f"点击 {_element_label(action)}"
    if kind == "set_value":
        text = str(action.get("text") or "")
        return f"写入 {text[:20]}"
    if kind == "type_text":
        return f"输入 {str(action.get('text') or '')[:20]}"
    if kind == "key":
        return f"按键 {action.get('keys')}"
    if kind == "copy":
        return f"复制 {_element_label(action)}"
    if kind == "copy_url":
        return "复制当前网址"
    if kind == "paste":
        return f"粘贴到 {_element_label(action)}"
    if kind == "clipboard_get":
        return "读取剪贴板"
    if kind == "clipboard_set":
        return f"写入剪贴板 {str(action.get('text') or '')[:16]}"
    if kind == "focus":
        return f"聚焦 {_element_label(action)}"
    if kind == "scroll":
        return f"滚动 {action.get('direction') or 'down'}"
    if kind == "click_at":
        return f"点击坐标 ({action.get('x')},{action.get('y')})"
    if kind == "type_at":
        return f"在 ({action.get('x')},{action.get('y')}) 键入 {str(action.get('text') or '')[:16]}"
    if kind == "drag":
        return f"拖拽 {action.get('from')} → {action.get('to')}"
    if kind == "scroll_at":
        return f"在 ({action.get('x')},{action.get('y')}) 滚动 {action.get('direction') or 'down'}"
    if kind == "move":
        return f"移动鼠标 ({action.get('x')},{action.get('y')})"
    if kind == "links":
        return "读取页面链接"
    if kind == "url":
        return "读取地址栏"
    if kind == "open_url":
        return f"打开网址 {str(action.get('url') or '')[:60]}"
    if kind == "close_window":
        return "关闭当前窗口"
    if kind == "close_app":
        return f"关闭程序 {action.get('name') or ''}".strip()
    if kind == "snapshot":
        return "重新看界面"
    return kind or "未命名动作"


def _keys_allowed() -> bool:
    return bool(config.get("desktop_allow_synthetic_keys", True))


def _coordinate_allowed(plugin, window: int, x: int, y: int):
    """坐标输入开关 + 矩形围栏。"""
    if not bool(config.get("desktop_allow_coordinate_input", True)):
        return False, "坐标输入已在面板关闭"
    if not bool(config.get("desktop_coordinate_fence", True)):
        return True, ""
    rects = []
    try:
        if window:
            rects.append(uia.window_rect(window))
        host = int((plugin.worker_state() or {}).get("hwnd") or 0)
        if host:
            rects.append(uia.window_rect(host))
    except Exception:
        pass
    rects = [rect for rect in rects if rect and rect[2] > rect[0] and rect[3] > rect[1]]
    if not rects:
        return False, "没有可用的围栏目标窗口，坐标输入被拒绝"
    for left, top, right, bottom in rects:
        if left <= x <= right and top <= y <= bottom:
            return True, ""
    hint = "；".join(f"可用区域 {l},{t},{r},{b}" for l, t, r, b in rects)
    return False, f"坐标不在目标窗口/工作桌面内（{hint}）"


def _coord(action: dict, key: str) -> tuple:
    value = action.get(key)
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        return int(value[0]), int(value[1])
    return int(action.get("x") or 0), int(action.get("y") or 0)


def _existing_app_window(plugin, name: str, prefer: str = "") -> int:
    """已打开的程序窗口；不再排除控制面板等任何窗口。"""
    try:
        return int(plugin._find_app_window(name, prefer) or 0)
    except Exception:
        return 0


def _find_new_window(pid: int, before=None, prefer: str = "", timeout: float = 6.0,
                     exe: str = "") -> int:
    """找到启动后新出现的窗口。

    浏览器已经在运行时，启动的进程会退出、新窗口属于旧进程；所以不能只按
    启动进程的 pid 找，还要允许同 exe 的进程里“启动前不存在”的新窗口。
    """
    before = set(before or ())
    target_exe = os.path.normcase(os.path.abspath(exe)) if exe else ""
    deadline = time.time() + timeout
    best_hwnd = 0
    best_score = -10 ** 9
    while time.time() < deadline:
        for item in uia.list_windows(only_titled=True):
            hwnd = int(item["hwnd"])
            if hwnd in before:
                continue
            pid_match = bool(pid and item["pid"] == pid)
            exe_match = False
            if target_exe:
                image = uia.process_image(int(item["pid"]))
                exe_match = bool(
                    image and os.path.normcase(os.path.abspath(image)) == target_exe
                )
            if pid and not pid_match and not exe_match:
                continue
            title = str(item.get("title") or "")
            score = 0
            lowered = title.lower()
            for term in re.findall(r"[a-z0-9][a-z0-9._-]{2,}", prefer.lower()):
                if term in lowered:
                    score += 2
            for run in re.findall(r"[\u4e00-\u9fff]{2,}", prefer):
                for index in range(len(run) - 1):
                    if run[index:index + 2] in title:
                        score += 1
            if "新标签页" in title or "new tab" in lowered:
                score -= 5
            if score > best_score:
                best_score = score
                best_hwnd = hwnd
        if best_hwnd:
            return best_hwnd
        time.sleep(0.2)
    return best_hwnd


def _desktop_click_handoff(window: int, before: set, prefer: str = "") -> int:
    """点桌面图标后，把目标切到新打开/新聚焦的窗口。

    Progman 的图标 ListItem 只负责 Invoke，返回结果里没有新窗口句柄；
    如果继续用桌面当目标，下一步就看不到刚打开的软件。
    """
    if before is None:
        return 0
    new_hwnd = _find_new_window(0, before, prefer=prefer, timeout=1.5)
    if not new_hwnd:
        try:
            foreground = uia.foreground_window()
        except Exception:
            foreground = 0
        if foreground and int(foreground) != int(window):
            new_hwnd = int(foreground)
    return int(new_hwnd or 0)


def _execute(plugin, backend: uia.UiaBackend, action: dict, window: int = 0,
             prefer: str = "", registry=None, shot_state=None) -> dict:
    kind = str(action.get("action") or "").strip().lower()
    if registry is not None:
        sid = str(action.get("id") or action.get("sid") or "")
        if sid:
            record = registry.resolve(sid)
            if record is None:
                return {
                    "ok": False,
                    "error": "控件 ID 已失效，请先 snapshot 重新查看界面",
                    "error_class": "stale_ref",
                    "id": sid,
                }
            action = dict(action)
            action["ref"] = record.ref
    # 坐标动作必须先把目标窗口置前；否则全屏游戏/别的窗口会把点击吃掉。
    if kind in ("click_at", "type_at", "drag", "scroll_at", "move") and window:
        try:
            if int(uia.foreground_window() or 0) != int(window):
                desktop_input.focus_window(int(window))
                time.sleep(0.15)
        except Exception:
            pass
    if kind == "screenshot":
        if not bool(config.get("desktop_allow_screenshot", False)):
            return {
                "ok": False,
                "error": "截图未开启：请在电脑插件面板打开“允许显式截图”",
                "error_class": "permission_denied",
            }
        if shot_state is not None and int(shot_state.get("left", 0)) <= 0:
            return {
                "ok": False,
                "error": "本任务的截图次数已经用完，改用现有文字/坐标判断",
                "error_class": "permission_denied",
            }
        hwnd = int(window or 0)
        if not hwnd:
            prefer_text = str(prefer or "").lower()
            if _is_deictic_task(prefer_text) or any(
                key in prefer_text for key in ("游戏", "玩")
            ):
                hwnd = _best_game_window()
            hwnd = hwnd or int(uia.foreground_window() or 0)
        if not hwnd:
            return {"ok": False, "error": "没有可截图的窗口"}
        if shot_state is not None:
            shot_state["left"] = int(shot_state.get("left", 0)) - 1
        title = uia.window_title(hwnd)
        # reason 可能只是“看看界面”，不能让它盖掉任务里的按钮名；
        # 两段一起交给 _button_hint，自然语言里的 New Game / 开始游戏 才能触发定向提问。
        hint_text = f"{action.get('reason') or ''} {prefer or ''}".strip()
        info = _vision_elements_for_window(
            hwnd,
            hint_text or "当前任务",
            title,
            with_reading=False,
        )
        desc = str(info.get("description") or "")
        elements = info.get("elements") or []
        if not desc and not elements:
            return {
                "ok": False,
                "hwnd": hwnd,
                "error": "截图识别没有返回内容",
                "error_class": "vision_failed",
            }
        detail = desc
        if elements:
            detail += "；可点击元素：" + "、".join(
                f"{item.get('name')}({item.get('x')},{item.get('y')})"
                for item in elements[:8]
            )
        return {
            "ok": True,
            "hwnd": hwnd,
            "title": title,
            "description": desc,
            "elements": elements,
            "screen_token": info.get("screen_token") or "",
            "reading_text": info.get("reading_text") or "",
            "scene_summary": info.get("scene_summary") or "",
            "detail": detail[:1000],
            "via": "screenshot",
        }
    if kind == "launch":
        name = str(action.get("name") or "")
        worker = plugin.worker_state()
        if worker:
            # 工作桌面在跑：由它启动并归位，返回窗口句柄作为后续目标。
            result = plugin.worker_launch(name)
            hwnd = int(result.get("hwnd") or 0)
        else:
            raw_name = name.strip().strip('"')
            explicit_path = bool(
                os.path.isfile(raw_name)
                or re.search(r"[\\/]", raw_name)
                or raw_name.lower().endswith((".exe", ".lnk", ".url", ".bat", ".cmd"))
            )
            if not explicit_path:
                # 先读取桌面/Steam/窗口清单，再模糊匹配；名字不一致也能落到正确目标。
                try:
                    from . import targets

                    resolved = targets.resolve_target(
                        name, plugin=plugin, include_windows=True
                    )
                except Exception as exc:
                    append_log(f"[电脑] 目标解析失败：{exc}")
                    resolved = {}
                if resolved.get("ambiguous"):
                    return {
                        "ok": False,
                        "error": "找到多个可能的目标，请用更准确的名字",
                        "error_class": "ambiguous_target",
                        "candidates": resolved.get("candidates") or [],
                    }
                target = resolved.get("target")
                if target is not None:
                    launched_target = targets.launch_target(target, plugin)
                    if launched_target.get("pending"):
                        # 启动请求已发出，窗口可能稍后出现；这不是失败，
                        # 但也不能把“启动中...”当成目标窗口已出现。
                        launched_target["ok"] = True
                        launched_target["hwnd"] = 0
                        launched_target["detail"] = launched_target.get("summary") or ""
                    if launched_target.get("ok") or launched_target.get("pending"):
                        launched_target["matched"] = target.public()
                        return launched_target
            before = {int(item["hwnd"]) for item in uia.list_windows(only_titled=True)}
            exe = ""
            try:
                for key, spec in backend.apps().items():
                    if str(key).lower() == name.lower():
                        exe = str(spec.get("path") if isinstance(spec, dict) else spec)
                        break
            except Exception:
                exe = ""
            if not exe and os.path.isfile(name.strip().strip('"')):
                exe = os.path.abspath(name.strip().strip('"'))
            result = backend.launch_app(name)
            hwnd = _find_new_window(
                int(result.get("pid") or 0), before, prefer=prefer, exe=exe
            )
            time.sleep(0.8)
            if not hwnd:
                # 浏览器已经在运行时会复用旧进程，启动的进程没有自己的窗口；
                # 这时选标题最贴近任务的那个已有窗口，而不是枚举到的第一个。
                hwnd = _existing_app_window(plugin, name, prefer)
        if not result.get("ok"):
            return result
        return {**result, "hwnd": hwnd}
    if kind in ("close_window", "close_app"):
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}

        def find_prompt_dialog(pid: int, main_hwnd: int = 0):
            """找到“确认关闭/保存”这类对话框，交给模型看，不替它点。"""
            for item in uia.list_windows(only_titled=True):
                if pid and int(item["pid"]) != int(pid):
                    continue
                hwnd = int(item["hwnd"])
                if main_hwnd and hwnd == int(main_hwnd):
                    continue
                title = str(item.get("title") or "")
                cls = str(item.get("class") or "")
                lowered = title.lower()
                if (cls == "#32770"
                        or "确认关闭" in title or "confirm" in lowered
                        or "确认" in title or "warning" in lowered
                        or "保存" in title or "save" in lowered
                        or "不保存" in title or "discard" in lowered):
                    return item
            return None

        def close_one(hwnd: int):
            """尝试关闭一个窗口；若弹出确认框，返回弹窗而不是替模型点确定。"""
            pid = 0
            try:
                pid = uia.window_pid(hwnd)
            except Exception:
                pass
            prompt = find_prompt_dialog(pid, hwnd) if pid else None
            if prompt:
                return False, prompt
            try:
                backend.close_window(hwnd)
            except Exception:
                pass
            time.sleep(0.5)
            prompt = find_prompt_dialog(pid, hwnd) if pid else None
            if prompt:
                return False, prompt
            if not uia.window_exists(hwnd):
                return True, None
            try:
                desktop_input.focus_window(hwnd)
                desktop_input.press_key("alt+f4")
            except Exception:
                pass
            time.sleep(0.6)
            prompt = find_prompt_dialog(pid, hwnd) if pid else None
            if prompt:
                return False, prompt
            return not uia.window_exists(hwnd), None

        if kind == "close_window":
            hwnd = int(window)
            title = uia.window_title(hwnd)
            closed, prompt = close_one(hwnd)
            if prompt:
                return {
                    "ok": False,
                    "pending_dialog": True,
                    "hwnd": int(prompt["hwnd"]),
                    "dialog_title": str(prompt.get("title") or ""),
                    "error": "出现确认弹窗，已经切到弹窗；请先看弹窗内容，再决定点击“确定”还是“取消”。",
                }
            return {
                "ok": closed,
                "via": "close_window",
                "hwnd": hwnd,
                "title": title,
                "error": "" if closed else "窗口还在（可能有保存/确认提示）",
            }

        name = str(action.get("name") or "").strip()
        image = ""
        try:
            image = uia.process_image(uia.window_pid(int(window)))
        except Exception:
            pass
        targets = []
        for item in uia.list_windows(only_titled=True):
            hwnd = int(item["hwnd"])
            title = str(item.get("title") or "")
            if ("确认关闭" in title or "confirm" in title.lower()
                    or "确认" in title):
                continue
            same_title = bool(name and name.lower() in title.lower())
            same_exe = bool(image and uia.process_image(int(item["pid"])) == image)
            if same_title or same_exe:
                targets.append(hwnd)
        if not targets:
            targets = [int(window)]
        closed = []
        pending = None
        for hwnd in targets:
            ok, prompt = close_one(hwnd)
            if prompt:
                pending = prompt
                break
            if ok:
                closed.append(hwnd)
        if pending:
            return {
                "ok": False,
                "pending_dialog": True,
                "hwnd": int(pending["hwnd"]),
                "dialog_title": str(pending.get("title") or ""),
                "closed": len(closed),
                "error": "出现确认弹窗，已经切到弹窗；请先看弹窗内容，再决定点击“确定”还是“取消”。",
            }
        remaining = [hwnd for hwnd in targets if uia.window_exists(hwnd)]
        return {
            "ok": not remaining,
            "via": "close_app",
            "name": name,
            "closed": len(closed),
            "remaining": remaining,
            "error": "" if not remaining else f"还有 {len(remaining)} 个窗口没关掉",
        }
    if kind == "snapshot":
        return {"ok": True, "via": "snapshot"}
    if kind == "links":
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        snap = _snapshot(
            backend, window, depth=24, max_nodes=2500, chrome=True
        )
        links = _extract_links(
            snap.get("text") or "", limit=int(action.get("limit") or 20)
        )
        return {
            "ok": bool(links),
            "via": "links",
            "count": len(links),
            "links": links,
            "error": "" if links else "当前界面里没有可读的网页链接",
        }
    if kind == "url":
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        snap = _snapshot(
            backend, window, depth=24, max_nodes=1200, chrome=True
        )
        match = re.search(
            r'Edit "[^"]*(?:地址|Address|search)[^"]*"\s+value="([^"]*)"',
            snap.get("text") or "",
            re.IGNORECASE,
        )
        url = match.group(1) if match else ""
        return {
            "ok": bool(url),
            "via": "url",
            "url": url,
            "error": "" if url else "没有读到地址栏",
        }
    if kind == "open_url":
        url = str(action.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "没有给网址"}
        title = uia.window_title(window) if window else ""
        if (not window or not _is_browser_window(window)
                or "控制面板" in title):
            # 没有浏览器窗口，或当前窗口是控制面板：新开一个独立窗口，
            # 不要覆盖用户正在看的控制面板页面。
            return _launch_browser_url(backend, url, prefer)
        try:
            snap = _snapshot(backend, window, depth=24, max_nodes=1200, chrome=True)
            text = snap.get("text") or ""
            match = re.search(
                r'(\S+)\s+Edit "[^"]*(?:地址|Address|search)[^"]*"',
                text,
                re.IGNORECASE,
            )
            desktop_input.focus_window(window)
            if match:
                backend.set_value(match.group(1), url)
            else:
                desktop_input.press_key("ctrl+l")
                desktop_input.type_text(url)
            time.sleep(0.2)
            desktop_input.press_key("enter")
            time.sleep(0.6)
            return {"ok": True, "via": "open_url", "url": url, "hwnd": window}
        except Exception as exc:
            return {"ok": False, "error": f"打开网址失败：{exc}"}
    if kind == "click":
        ref = str(action.get("ref") or "")
        info = backend.element_info(ref)
        role = str(info.get("role") or "")
        # 聊天消息、群名片这类 Group/Text 经常没有可用的 Invoke；
        # Legacy default 有时返回成功但实际没打开。对它们直接用坐标点。
        if role in ("Group", "Text", "Image", "Pane"):
            rect = backend.element_rect(ref)
            if rect.get("ok"):
                allowed, why = _coordinate_allowed(plugin, window, rect["x"], rect["y"])
                if allowed:
                    if window:
                        desktop_input.focus_window(window)
                    fallback = desktop_input.click(rect["x"], rect["y"])
                    return {
                        "ok": bool(fallback.get("ok")),
                        "ref": ref,
                        "role": role,
                        "via": "click_at",
                        "fallback": fallback,
                        "error": "" if fallback.get("ok") else (
                            fallback.get("error") or "坐标点击失败"
                        ),
                    }
        # 点桌面图标前先记下现有窗口；点击后再把目标切到新窗口。
        desktop_hwnd = 0
        try:
            desktop_hwnd = uia.desktop_window()
        except Exception:
            desktop_hwnd = 0
        before = None
        if desktop_hwnd and int(window or 0) == int(desktop_hwnd):
            try:
                before = {int(item["hwnd"]) for item in uia.list_windows(only_titled=True)}
            except Exception:
                before = set()
        result = backend.click(ref)
        if result.get("ok"):
            new_hwnd = _desktop_click_handoff(window, before, prefer)
            if new_hwnd:
                result["hwnd"] = new_hwnd
                result["opened_from_desktop"] = True
            return result
        rect = backend.element_rect(ref)
        if not rect.get("ok"):
            return result
        allowed, why = _coordinate_allowed(plugin, window, rect["x"], rect["y"])
        if not allowed:
            return {**result, "fallback": "blocked", "detail": why}
        if window:
            desktop_input.focus_window(window)
        fallback = desktop_input.click(rect["x"], rect["y"])
        response = {
            **result,
            "ok": bool(fallback.get("ok")),
            "via": "click_at",
            "fallback": fallback,
            "error": "" if fallback.get("ok") else (
                fallback.get("error") or result.get("error") or "坐标点击失败"
            ),
        }
        if response.get("ok"):
            new_hwnd = _desktop_click_handoff(window, before, prefer)
            if new_hwnd:
                response["hwnd"] = new_hwnd
                response["opened_from_desktop"] = True
        return response
    if kind == "set_value":
        return backend.set_value(str(action.get("ref") or ""), str(action.get("text") or ""))
    if kind == "type_text":
        if not _keys_allowed():
            return {"ok": False, "error": "合成键入已在面板关闭，可改用 set_value"}
        ref = str(action.get("ref") or "")
        if not ref:
            if not window:
                return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
            desktop_input.focus_window(window)
        return backend.type_text(str(action.get("text") or ""), ref)
    if kind == "key":
        if not _keys_allowed():
            return {"ok": False, "error": "合成按键已在面板关闭"}
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        desktop_input.focus_window(window)
        return desktop_input.press_key(str(action.get("keys") or ""))
    if kind == "clipboard_get":
        return backend.clipboard_get()
    if kind == "clipboard_set":
        return backend.clipboard_set(str(action.get("text") or ""))
    if kind == "copy_url":
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        try:
            snap = _snapshot(backend, window, depth=24, max_nodes=1200, chrome=True)
            match = re.search(
                r'Edit "[^"]*(?:地址|Address|search)[^"]*"\s+value="([^"]*)"',
                snap.get("text") or "",
                re.IGNORECASE,
            )
            value = html.unescape(match.group(1)) if match else ""
            if not value:
                return {"ok": False, "error": "没有读到地址栏网址"}
            written = backend.clipboard_set(value)
            if not written.get("ok"):
                return written
            return {
                "ok": True,
                "via": "copy_url",
                "text": value,
                "chars": len(value),
            }
        except Exception as exc:
            return {"ok": False, "error": f"复制网址失败：{exc}"}
    if kind == "copy":
        if not _keys_allowed():
            return {"ok": False, "error": "合成按键已在面板关闭"}
        ref = str(action.get("ref") or "")
        if not ref:
            return {"ok": False, "error": "copy 需要 ref（地址栏/输入框）"}
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        info = backend.element_info(ref)
        if not info.get("ok"):
            return info
        role = str(info.get("role") or "")
        name = str(info.get("name") or "")
        if role != "Edit" and not any(key in name for key in ("地址", "搜索", "输入")):
            return {
                "ok": False,
                "error": "copy 只能用于 Edit/地址栏/输入框；复制网页链接请用 copy_url",
                "role": role,
                "name": name,
            }
        desktop_input.focus_window(window)
        focused = backend.focus(ref)
        if not focused.get("ok"):
            return focused
        time.sleep(0.1)
        desktop_input.press_key("ctrl+a")
        time.sleep(0.05)
        desktop_input.press_key("ctrl+c")
        time.sleep(0.3)
        clip = backend.clipboard_get()
        text = str(clip.get("text") or "")
        return {
            "ok": bool(clip.get("ok") and text),
            "via": "copy",
            "text": text,
            "chars": len(text),
            "error": "" if text else "复制后剪贴板是空的",
        }
    if kind == "paste":
        if not _keys_allowed():
            return {"ok": False, "error": "合成按键已在面板关闭"}
        ref = str(action.get("ref") or "")
        if not ref:
            return {"ok": False, "error": "paste 需要 ref（目标输入框）"}
        if not window:
            return {"ok": False, "error": "没有目标窗口，先 launch 或 snapshot"}
        clip = backend.clipboard_get()
        text = str(clip.get("text") or "")
        if not text:
            return {"ok": False, "error": "剪贴板为空，先 copy 或 clipboard_set"}
        desktop_input.focus_window(window)
        focused = backend.focus(ref)
        if not focused.get("ok"):
            return focused
        time.sleep(0.1)
        desktop_input.press_key("ctrl+v")
        time.sleep(0.2)
        return {"ok": True, "via": "paste", "text": text, "chars": len(text)}
    if kind == "focus":
        return backend.focus(str(action.get("ref") or ""))
    if kind == "scroll":
        return backend.scroll(
            str(action.get("direction") or "down"),
            float(action.get("pages") or 1),
            str(action.get("ref") or ""),
        )
    if kind in ("click_at", "type_at", "drag", "scroll_at", "move"):
        if kind == "drag":
            x1, y1 = _coord(action, "from")
            x2, y2 = _coord(action, "to")
            points = [(x1, y1), (x2, y2)]
        else:
            x1, y1 = _coord(action, "x")
            points = [(x1, y1)]
        for x, y in points:
            allowed, why = _coordinate_allowed(plugin, window, x, y)
            if not allowed:
                return {"ok": False, "error": why, "x": x, "y": y}
        if window:
            desktop_input.focus_window(window)
        if kind == "move":
            return desktop_input.move(x1, y1)
        if kind == "click_at":
            return desktop_input.click(
                x1, y1,
                button=str(action.get("button") or "left"),
                clicks=int(action.get("clicks") or 1),
                modifiers=action.get("modifiers") or [],
            )
        if kind == "type_at":
            if not _keys_allowed():
                return {"ok": False, "error": "合成键入已在面板关闭"}
            return desktop_input.type_at(x1, y1, str(action.get("text") or ""))
        if kind == "scroll_at":
            return desktop_input.scroll(
                x1, y1,
                direction=str(action.get("direction") or "down"),
                pages=float(action.get("pages") or 1),
            )
        return desktop_input.drag(x1, y1, x2, y2)
    return {"ok": False, "error": f"未知动作：{kind}"}


def _panel_url() -> str:
    try:
        port = int(config.get("panel_port", 32123))
    except (TypeError, ValueError):
        port = 32123
    return f"http://127.0.0.1:{port}/"


def _task_window(task: str, context: str = "") -> int:
    """任务点名了某个窗口时，先把它作为目标，避免模型去启动同名系统程序。"""
    blob = f"{task} {context}".lower()
    try:
        windows = uia.list_windows(only_titled=True)
    except Exception:
        windows = []

    # “点开播放页/网页/视频/链接”是网页任务：优先找浏览器窗口，
    # 不要因为 QQ 在前台就去点聊天窗口里的消息（QQ 消息通常没有 Hyperlink）。
    browser_intent = any(
        key in blob for key in (
            "播放页", "网页", "浏览器", "视频", "链接", "b站", "bilibili",
            "打开网页", "打开页面",
        )
    )
    chat_target = any(
        key in blob for key in (
            "qq里", "qq对", "发给qq", "发到qq", "对话框里", "聊天框",
            "聊天窗口", "微信里", "qq消息",
        )
    )
    if browser_intent and not chat_target:
        candidates = []
        for item in windows:
            title = str(item.get("title") or "")
            lowered = title.lower()
            if ("cent browser" in lowered or "chrome" in lowered
                    or "edge" in lowered or "firefox" in lowered
                    or "哔哩哔哩" in title or "bilibili" in lowered):
                candidates.append(item)
        if candidates:
            terms = [term for term in re.findall(r"[\u4e00-\u9fff]{2,}", blob)]
            best = max(
                candidates,
                key=lambda item: sum(
                    1 for term in terms if term in str(item.get("title") or "")
                ),
            )
            return int(best["hwnd"])

    # “桌面上的 QQ/回收站/此电脑”要先落到 Progman，否则会去读当前前台窗口。
    desktop_intent = any(
        key in blob for key in ("桌面图标", "桌面上的", "桌面上", "桌面里", "回收站", "此电脑")
    )
    if desktop_intent and not any(
        key in blob for key in ("浏览器", "网页", "知乎", "b站", "bilibili", "播放页")
    ):
        desktop_hwnd = uia.desktop_window()
        if desktop_hwnd:
            return desktop_hwnd

    needles = []
    if "控制面板" in blob:
        needles.append("控制面板")
    if "zcode" in blob:
        needles.append("zcode")
    if not needles:
        return 0
    best = 0
    best_score = -10 ** 9
    for item in windows:
        title = str(item.get("title") or "")
        lowered = title.lower()
        score = sum(3 for needle in needles if needle in lowered)
        if "控制面板" in title and ("辉夜" in title or "Nascence" in title):
            score += 5
        # 用户说“控制面板”时指的是辉夜网页面板，不是 Windows 控制面板。
        if ("控制面板" in title or "control panel" in lowered) and not (
            "辉夜" in title or "nascence" in lowered
        ):
            score -= 10
        if score > best_score:
            best_score = score
            best = int(item["hwnd"])
    return best if best_score > 0 else 0


def _is_arrange_task(task: str) -> bool:
    blob = str(task or "")
    if "窗口" not in blob:
        return False
    if not any(key in blob for key in ("整理", "归置", "排整齐", "排列", "摆整齐", "理一理")):
        return False
    # “看看窗口怎么排列/有哪些窗口”是只读问题，不能真的去挪。
    return not any(key in blob for key in ("哪些", "列出", "看看", "内容", "标题"))


def _valve_target(backend, action: dict, registry=None) -> str:
    """动作的稳定身份：优先 ACI 稳定 ID/角色+名字，避免临时 ref 换代认不出同一按钮。"""
    sid = str(action.get("id") or action.get("sid") or "")
    if sid and registry is not None:
        target = registry.target(sid)
        if target:
            return target
    ref = str(action.get("ref") or "")
    if ref:
        try:
            info = backend.element_info(ref)
            role = str(info.get("role") or "").strip()
            name = str(info.get("name") or "").strip()
            if name:
                return f"{role}:{name}"
        except Exception:
            pass
        return ref
    if action.get("x") is not None or action.get("y") is not None:
        try:
            return f"point:{int(action.get('x') or 0)},{int(action.get('y') or 0)}"
        except (TypeError, ValueError):
            return f"point:{action.get('x')},{action.get('y')}"
    if action.get("from") or action.get("to"):
        return f"drag:{action.get('from')}->{action.get('to')}"
    for key in ("name", "text", "url", "keys", "direction", "app_id", "id", "conversation"):
        value = action.get(key)
        if value:
            return str(value)
    return ""


def _valve_intent(backend, action: dict, kind: str, goal_id: str, step: int,
                  registry=None) -> ActionIntent:
    payload = (
        action.get("text") or action.get("url") or action.get("keys")
        or action.get("summary") or ""
    )
    return ActionIntent(
        action=kind,
        target=_valve_target(backend, action, registry),
        payload=str(payload or ""),
        goal_id=goal_id,
        step=step,
        user_override=bool(action.get("repeat_override")),
    )


def run_task(plugin, task: str, context: str = "", goal_id: str = "",
             cancel_event=None, goal=None, progress_cb=None) -> dict:
    """执行一个电脑任务；返回 {"ok", "summary", "lines"}。"""
    backend = uia.backend()
    registry = ElementRegistry()
    try:
        step_window = max(1, int(getattr(goal, "step_window", None) or config.get("desktop_step_window", 10)))
    except (TypeError, ValueError):
        step_window = 10
    try:
        safety_max_steps = max(step_window, int(config.get("desktop_safety_max_steps", 100)))
    except (TypeError, ValueError):
        safety_max_steps = max(step_window, 100)
    try:
        timeout = max(15.0, float(getattr(goal, "deadline", None) or config.get("desktop_task_timeout", 180)))
    except (TypeError, ValueError):
        timeout = 180.0
    goal_id = ACTION_VALVE.begin_goal(
        goal_id, text=task, deadline=timeout,
        max_actions=safety_max_steps, max_replans=2, max_no_progress=2,
    )
    profile = plugin.action_llm()
    started = time.time()
    shot_state = {
        "left": max(0, _cfg_int("desktop_screenshot_budget", 3)),
        # UIA 空树的可视窗口每步都要看画面；自动截图单独给预算，
        # 不占用模型显式 screenshot 的 3 次，否则游戏/Unity 走两步就瞎了。
        "auto_left": max(0, _cfg_int("desktop_auto_vision_budget", 8)),
    }
    auto_vision_at = {}
    vision_state = ""
    try:
        baseline_windows = {
            int(item["hwnd"]) for item in uia.list_windows(only_titled=True)
        }
    except Exception:
        baseline_windows = set()
    TRACE.event(
        "goal_start", goal_id=goal_id, task=task,
        step_window=step_window, safety_max_steps=safety_max_steps,
        timeout=timeout,
    )
    prefer = f"{task} {context}"

    # “桌面上开着哪些窗口”是全局枚举，不该让操作手盯着某一个窗口的树去猜。
    if (re.search(r"(哪些|列出|查看|看看|告诉我).{0,12}窗口", task)
            and not any(key in task for key in ("窗口里", "窗口内", "这个窗口", "当前窗口"))):
        titles = []
        for item in uia.list_windows(only_titled=True):
            title = str(item.get("title") or "").strip()
            if not title or title in ("Program Manager", "Windows 输入体验"):
                continue
            if title not in titles:
                titles.append(title)
        summary = "当前打开的窗口：" + ("、".join(titles) if titles else "没有可见窗口")
        return {"ok": True, "summary": summary, "lines": []}

    # “桌面上有哪些图标/快捷方式”同样是确定性读取，不交给操作手逐步猜。
    if ("桌面" in task
            and re.search(r"(图标|快捷方式|有什么|有哪些|列出|看看|看一下)", task)
            and "窗口" not in task
            and not re.search(r"(打开|双击|点击|启动|运行|删除|移动|重命名)", task)):
        icons = uia.desktop_icons(limit=80)
        if icons:
            names = "、".join(item["name"] for item in icons)
            return {
                "ok": True,
                "summary": f"桌面上的图标有：{names}",
                "lines": [],
            }
        return {"ok": False, "summary": "没有读到桌面图标；桌面窗口可能没有暴露 UIA 树", "lines": []}

    # 窗口整理是确定性的平铺动作，不该让操作手用 win+tab/snapshot 瞎试。
    if _is_arrange_task(task):
        arranged = uia.arrange_windows()
        if arranged.get("ok"):
            names = "、".join(
                str(item.get("title") or "") for item in arranged.get("moved") or []
            )
            return {
                "ok": True,
                "summary": f"已把 {arranged.get('count', 0)} 个窗口平铺整齐：{names}",
                "lines": [],
            }
        return {
            "ok": False,
            "summary": str(arranged.get("detail") or "没有可整理的可见窗口"),
            "lines": [],
        }

    worker = plugin.worker_state()
    window: Optional[int] = int(worker.get("last_hwnd") or 0) if worker else None
    if not window:
        window = int(_initial_task_window(task, context) or 0) or None
    if "控制面板" in f"{task} {context}" or "32123" in f"{task} {context}":
        panel_hint = (
            f"辉夜网页控制面板地址：{_panel_url()}；"
            "这是网页，不是 Windows 的 control.exe。需要打开时用 open_url。"
        )
        context = (context + "\n" if context else "") + panel_hint
    last_result = "刚刚开始，还没有动作。"
    lines = []
    llm_errors = 0
    launched_apps = set()
    snapshot_streak = 0
    blocked_sig = ""
    blocked_count = 0
    verification_failures = 0
    plan = None
    if bool(config.get("desktop_plan_enabled", True)):
        plan = plan_task(
            task, context, profile=profile,
            max_steps=max(1, _cfg_int("desktop_plan_max_steps", 6)),
        )
        if plan is not None:
            append_log(f"[电脑] 计划：{plan.prompt_text()[:300]}")
            TRACE.event("plan", goal_id=goal_id, task=task, steps=plan.summary())
    # 内置程序名给模型参考；它也可以直接给 exe/lnk 路径，不受白名单限制。
    try:
        seen_paths = set()
        launchable = []
        for name, spec in backend.apps().items():
            path = str(spec.get("path") if isinstance(spec, dict) else spec).lower()
            if path in seen_paths:
                continue
            seen_paths.add(path)
            launchable.append(str(name))
        apps_hint = "、".join(launchable[:16])
    except Exception:
        apps_hint = ""
    try:
        from . import targets as target_module

        target_names = target_module.suggest_names(plugin, limit=30, include_windows=False)
    except Exception:
        target_names = []
    targets_hint = "、".join(target_names)

    # 起步状态由插件 perform_task 的 detail 写入，这里不再重复一条。

    step = 0
    while step < safety_max_steps:
        step += 1
        step_started = time.time()
        if step > step_window:
            summary = (
                f"已经尝试 {step_window} 步还没完成，先暂停交回认知层；"
                "可以停止，也可以让我继续。"
            )
            if progress_cb is not None:
                try:
                    progress_cb(
                        step - 1, "window", {"ok": False},
                        still_trying=True, summary=summary,
                    )
                except Exception:
                    pass
            ACTION_VALVE.end_goal(goal_id)
            TRACE.event("goal_pause", goal_id=goal_id, step=step - 1, summary=summary)
            return {
                "ok": False,
                "pending": True,
                "still_trying": True,
                "summary": summary,
                "lines": lines,
            }
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "summary": "电脑任务已取消",
                "cancelled": True,
                "lines": lines,
            }
        if time.time() - started > timeout:
            return {"ok": False, "summary": f"这件事做太久了，我先停下（{task}）", "lines": lines}

        # 启动游戏/程序可能比单步慢：每一步开头看一眼有没有迟到的新窗口。
        if window:
            delayed = _new_window_after(baseline_windows, prefer, 0)
            if delayed and delayed.get("score", 0) > 0 and delayed["hwnd"] != window:
                window = int(delayed["hwnd"])
                append_log(f"[电脑] 发现新窗口，切换目标：{delayed['title']}")
        if window:
            baseline_windows.add(int(window))

        # 工作桌面在跑、但还没有软件窗口时，不读宿主窗口的树：
        # 直接提示模型先 launch，避免把空桌面当成界面。
        tree_text = ""
        if not window and worker:
            tree_text = "（工作桌面已打开，还没有软件窗口。先 launch 一个程序。）"
            snap = {}
        else:
            bounds = bool(config.get("desktop_snapshot_bounds", True))
            try:
                # 浏览器的网页内容是深树：Document 在第 13 层左右，
                # 浅树只能看到地址栏和工具栏，操作手会误以为页面是空的。
                snap = _snapshot(backend, window, diff=(step > 1), max_nodes=1200,
                                 depth=20, with_bounds=bounds)
            except Exception as exc:
                worker = plugin.worker_state()
                fallback = int(worker.get("last_hwnd") or 0) if worker else 0
                if not fallback:
                    # 真实桌面模式：QQ 登录后窗口句柄会换，任务里引用的旧 hwnd 失效。
                    # 按任务/上下文里的程序名重新找一次，找不到再用前台窗口。
                    blob = f"{task} {context}".lower()
                    try:
                        if "qq" in blob and hasattr(plugin, "_find_app_window"):
                            fallback = int(plugin._find_app_window("QQ", prefer) or 0)
                        elif "记事本" in blob and hasattr(plugin, "_find_app_window"):
                            fallback = int(plugin._find_app_window("记事本", prefer) or 0)
                        elif any(key in blob for key in ("浏览器", "b站", "bilibili", "网页", "搜索")):
                            for browser in ("Cent Browser",):
                                fallback = int(
                                    _existing_app_window(plugin, browser, prefer) or 0
                                )
                                if fallback:
                                    break
                        if not fallback:
                            fg = uia.foreground_window()
                            title = uia.window_title(fg).strip()
                            if fg and title:
                                fallback = int(fg)
                    except Exception:
                        fallback = 0
                if fallback and fallback != window:
                    window = fallback
                    try:
                        snap = _snapshot(backend, window, diff=False, max_nodes=1200,
                                         depth=20, with_bounds=bounds)
                    except Exception as exc2:
                        # 页面跳转/窗口切换时的短暂失败不要直接结束整件事；
                        # 把错误交给模型，下一步重新 snapshot 或 links。
                        snap = {}
                        tree_text = (
                            f"（这一轮读界面失败：{exc2}。下一轮请先 snapshot 或 links；"
                            "不要据此判断任务失败。）"
                        )
                else:
                    snap = {}
                    tree_text = (
                        f"（这一轮读界面失败：{exc}。下一轮请先 snapshot 或 links；"
                        "不要据此判断任务失败。）"
                    )
            if not window and snap.get("hwnd"):
                window = int(snap["hwnd"])
            if snap:
                tree_text = snap.get("text") or ""
            tree_text = tree_text or "（没有读到界面；下一轮先 snapshot 或 links。）"
            browser_shell = (
                "地址和搜索栏" in tree_text or "Chrome Legacy Window" in tree_text
            )
            if not _has_interactive_nodes(tree_text) or (
                browser_shell and not _has_page_content(tree_text)
            ):
                # QQ/Electron 的浅树可能全是空 Pane；浏览器在网页加载出来前
                # 也可能只有地址栏。自动深取一次，别让模型自己钻引用。
                try:
                    deep = _snapshot(
                        backend, window, diff=False, max_nodes=2500, depth=24,
                        chrome=True, with_bounds=bounds,
                    )
                    deep_text = deep.get("text") or ""
                    if (_has_interactive_nodes(deep_text) or _has_page_content(deep_text)
                            or len(deep_text) > len(tree_text)):
                        snap = deep
                        tree_text = _compact_tree(deep_text)
                        snap["changed"] = None
                except Exception:
                    pass
        # ACI 摘要：控件清单 + 稳定 ID + 文本摘要。原始树只用于状态指纹，
        # 不再整棵塞进提示词。
        raw_text = tree_text or "（没有读到界面；下一轮先 snapshot 或 links。）"
        digest_snap = dict(snap) if snap else {
            "hwnd": window or 0, "title": "", "nodes": 0, "text": raw_text,
        }
        if not digest_snap.get("elements"):
            digest_snap["text"] = _compact_browser_web(raw_text)
        prompt_text = build_digest(digest_snap, registry, max_chars=7000)
        window_note = ""
        if window:
            try:
                current_title = uia.window_title(int(window))
            except Exception:
                current_title = ""
            window_note = (
                f"【当前窗口】{current_title or '未命名'}（hwnd {int(window)}）。"
                "任务里的“这个/当前/它”指这个窗口；它已经打开时不要 launch 其他程序。"
            )
        # 可视模式：UIA 可操作项为 0 或文本过少时，每步自动抓图。
        # 点击位置给动作层推进；完整文字和画面描述另走 APP_CONTEXT 回认知层。
        if (
            window
            and _visual_mode_needed(snap, prompt_text, int(window))
            and int(auto_vision_at.get(int(window), -1)) < step
            and int(shot_state.get("auto_left", 0)) > 0
            and bool(config.get("desktop_allow_screenshot", False))
        ):
            info = _vision_elements_for_window(
                int(window), task, uia.window_title(int(window)),
                with_reading=True,
            )
            desc = str(info.get("description") or "")
            elements = info.get("elements") or []
            reading = str(info.get("reading_text") or "")
            summary = str(info.get("scene_summary") or "")
            if desc or elements or reading or summary:
                auto_vision_at[int(window)] = step
                vision_state = str(info.get("screen_token") or vision_state)
                shot_state["auto_left"] = int(shot_state.get("auto_left", 0)) - 1
                _publish_visual_reading(int(window), info)
                prompt_text += (
                    "\n\n【截图识别（UIA 没有可操作控件，自动补）】\n"
                    + (desc or "（已截图，但没有文字描述）")
                )
                if elements:
                    prompt_text += "\n可点击元素（可直接 click_at）：" + "、".join(
                        f"{item.get('name')}({item.get('x')},{item.get('y')})"
                        for item in elements[:10]
                    )
                if summary:
                    prompt_text += f"\n画面摘要：{summary[:200]}"
                TRACE.event(
                    "vision_auto", step=step, hwnd=int(window),
                    chars=len(desc), elements=len(elements),
                    reading_chars=len(reading), summary_chars=len(summary),
                )
        plan_text = (plan.prompt_text() + "\n") if plan is not None else ""
        current_state = state_token(snap.get("text") or raw_text, vision_state)
        messages = [
            {"role": "system", "content": _SYSTEM},
            {
                "role": "user",
                "content": (
                    f"【任务】{task}\n"
                    f"{window_note}\n"
                    f"{plan_text}"
                    f"【此刻的情况】{context or '没有额外背景'}\n"
                    f"【可启动的程序】{apps_hint or '（内置表为空）'}"
                    "（也可以直接给 exe/lnk 路径）\n"
                    f"【本机目标清单】{targets_hint or '（没有读到桌面/Steam 目标）'}\n"
                    "（launch 支持模糊名字；系统会先读桌面/Steam/窗口清单再匹配）\n"
                    f"【上一步结果】{last_result}\n"
                    f"【界面摘要】\n{prompt_text}\n\n"
                    f"这是第 {step} 步（软窗口 {step_window} 步；到窗口仍未完成会暂停，"
                    "交回认知层决定继续或停止）。请输出下一个动作 JSON。"
                ),
            },
        ]
        try:
            raw = call_api_thinking(messages, max_tokens=300, thinking=False, profile=profile)
        except Exception as exc:
            llm_errors += 1
            append_log(f"[电脑] 第{step}步模型调用失败 {traceback.format_exc()}")
            if llm_errors >= 2:
                return {
                    "ok": False,
                    "summary": f"电脑这边调用模型失败：{exc}",
                    "lines": lines,
                }
            last_result = f"上一次模型调用失败：{exc}；重新看界面后继续。"
            time.sleep(0.8)
            continue
        llm_errors = 0
        raw = str(raw or "")
        action = _parse(raw)
        if action.get("repeat_override") and not _explicit_repeat_task(task):
            action = dict(action)
            action.pop("repeat_override", None)
            append_log("[动作阀] 忽略模型自加的 repeat_override：任务没有明确要求重复")
        kind = str(action.get("action") or "").strip().lower()
        append_log(f"[电脑] 第{step}步 {raw[:120]}")
        TRACE.event(
            "step", goal_id=goal_id, step=step, action=kind,
            target=str(action.get("id") or action.get("sid") or action.get("ref") or ""),
            raw_chars=len(raw_text or ""), digest_chars=len(prompt_text or ""),
        )

        if kind == "done":
            summary = str(action.get("summary") or "做完了").strip()
            verdict = {"ok": True, "reason": ""}
            if bool(config.get("desktop_verify_done", True)):
                verdict = verify_done(task, summary, plugin, plan)
            if not verdict.get("ok"):
                verification_failures += 1
                TRACE.event(
                    "verify_done_failed", goal_id=goal_id, step=step,
                    reason=str(verdict.get("reason") or ""),
                )
                lines.append(f"验收未通过：{verdict.get('reason')}")
                if verification_failures > 2:
                    TRACE.event("goal_end", goal_id=goal_id, ok=False, summary=summary)
                    return {
                        "ok": False,
                        "summary": f"完成说明没有通过验收：{verdict.get('reason')}",
                        "lines": lines,
                    }
                last_result = (
                    f"验收未通过：{verdict.get('reason')}。"
                    "请继续操作或修正后，再用 done 汇报。"
                )
                continue
            if plan is not None:
                remember_plan(task, plan)
            if progress_cb is not None:
                try:
                    progress_cb(step, "done", {"ok": True, "verified": verdict.get("ok")},
                                summary=summary)
                except Exception:
                    pass
            TRACE.event("goal_end", goal_id=goal_id, ok=True, summary=summary)
            return {"ok": True, "summary": summary, "lines": lines}
        if kind == "fail":
            summary = str(action.get("summary") or "没做成").strip()
            if progress_cb is not None:
                try:
                    progress_cb(step, "fail", {"ok": False}, summary=summary)
                except Exception:
                    pass
            TRACE.event("goal_end", goal_id=goal_id, ok=False, summary=summary)
            return {"ok": False, "summary": summary, "lines": lines}
        if not kind:
            last_result = "上一轮输出不是合法 JSON，请只输出一个动作 JSON。"
            continue

        if kind == "snapshot":
            snapshot_streak += 1
            if snapshot_streak >= 4:
                return {
                    "ok": False,
                    "summary": f"连续 {snapshot_streak} 次只看界面没有动作，先停下（{task}）",
                    "lines": lines,
                }
            if snapshot_streak == 3:
                last_result = (
                    "你已经连续两次重新看界面，信息已经够判断了。"
                    "下一步必须 click/set_value/type_text/key/open_url，"
                    "或者直接用 done/fail；不能再 snapshot。"
                )
                lines.append("连续观察过多，已阻止第三次 snapshot")
                continue
        else:
            snapshot_streak = 0

        intent = _valve_intent(backend, action, kind, goal_id, step, registry)
        verdict = ACTION_VALVE.check(intent, current_state)
        if verdict.decision == "abort":
            return {
                "ok": False,
                "summary": f"动作阀终止：{verdict.reason}（{task}）",
                "lines": lines,
            }
        if verdict.decision == "block":
            append_log(f"[动作阀] 阻止 {_describe(action)}：{verdict.reason}")
            if verdict.signature == blocked_sig:
                blocked_count += 1
            else:
                blocked_sig = verdict.signature
                blocked_count = 1
            if blocked_count >= 2:
                return {
                    "ok": False,
                    "summary": f"同一个动作被反复阻止，先停下（{task}）",
                    "lines": lines,
                }
            last_result = f"这个动作被动作阀阻止：{verdict.reason}；换一个动作。"
            lines.append(f"阻止：{_describe(action)}（{verdict.reason}）")
            continue
        if verdict.decision == "replan":
            append_log(f"[动作阀] 要求换动作：{_describe(action)}（{verdict.reason}）")
            if not ACTION_VALVE.mark_replan(goal_id):
                return {
                    "ok": False,
                    "summary": f"同一动作反复没有进展，先停下（{task}）",
                    "lines": lines,
                }
            last_result = (
                f"动作阀认为这个动作没有进展（{verdict.reason}）。"
                "下一步必须换一个不同的动作，或 done/fail。"
            )
            lines.append(f"换动作：{_describe(action)}（{verdict.reason}）")
            continue
        if verdict.decision == "wait" and verdict.delay > 0:
            time.sleep(min(3.0, verdict.delay))

        plugin.on_progress(f"第 {step} 步：{_describe(action)}")
        launch_skip = None
        if kind == "launch":
            name = str(action.get("name") or "").strip()
            key = name.lower()
            if _should_skip_deictic_launch(task, name, int(window or 0)):
                # “继续玩这个游戏”里的“这个”已经绑定到当前窗口；
                # 模型再从目标清单挑一个 launch 会把任务带到别的程序上。
                try:
                    desktop_input.focus_window(int(window or 0))
                except Exception:
                    pass
                launch_skip = {
                    "ok": True,
                    "hwnd": int(window or 0),
                    "reused": True,
                    "detail": "任务说的是当前窗口，已聚焦，不再启动其他程序",
                }
                continue_launch = False
            else:
                continue_launch = True
            existing = (
                _existing_app_window(plugin, name, prefer)
                if continue_launch and name else 0
            )
            if not continue_launch:
                pass
            elif existing:
                desktop_input.focus_window(existing)
                launch_skip = {
                    "ok": True,
                    "hwnd": existing,
                    "reused": True,
                    "detail": f"{name} 已经打开，直接使用现有窗口",
                }
            elif key and key in launched_apps:
                launch_skip = {
                    "ok": False,
                    "error": f"{name} 在这个任务里已经启动过，不要反复 launch；先看现有窗口",
                }
            elif key:
                launched_apps.add(key)
        try:
            before_windows = {
                int(item["hwnd"]) for item in uia.list_windows(only_titled=True)
            }
        except Exception:
            before_windows = set()
        try:
            result = launch_skip if launch_skip is not None else _execute(
                plugin, backend, action, int(window or 0), prefer, registry,
                shot_state=shot_state,
            )
        except Exception as exc:
            # 单步异常不能带走整件事：记下原因，下一步让模型重新看界面。
            append_log(f"[电脑] 第{step}步异常 {traceback.format_exc()}")
            result = {"ok": False, "error": f"动作执行出错：{exc}"}
        if not isinstance(result, dict):
            result = {"ok": False, "error": "动作没有返回结果"}
        if result.get("screen_token"):
            vision_state = str(result["screen_token"])
        if not result.get("ok"):
            result.update(classify_error(result))
        verification = verify_action(action, result, backend, registry)
        result["verified"] = bool(verification.get("verified"))
        if result.get("ok") and not verification.get("ok", True):
            result["ok"] = False
            result.setdefault("error", verification.get("reason") or "验收未通过")
            result["error_class"] = verification.get("error_class") or "verification_failed"
        if (
            result.get("ok")
            and kind in ("click", "click_at", "key", "press_key", "type_text",
                         "type_at", "paste", "set_value", "open_url")
        ):
            new_window = _new_window_after(before_windows, prefer, int(window or 0))
            if new_window:
                result["new_window"] = new_window
                result["hwnd"] = int(new_window["hwnd"])
                result["detail"] = (
                    str(result.get("detail") or "")
                    + f"；出现新窗口：{new_window['title']}"
                ).strip("；")
        if int(result.get("hwnd") or 0):
            window = int(result["hwnd"])
        if kind == "screenshot" and result.get("ok"):
            _publish_visual_reading(int(window or 0), result)
        if plan is not None:
            plan.advance(kind, result, todo_done=bool(action.get("todo_done")))
        ACTION_VALVE.record(
            intent, current_state, ok=bool(result.get("ok")),
            detail=str(result.get("error") or result.get("detail") or "")[:200],
        )
        append_log(
            f"[电脑] 第{step}步完成，耗时 {int((time.time() - step_started) * 1000)}ms"
        )
        TRACE.event(
            "result", goal_id=goal_id, step=step, action=kind,
            ok=bool(result.get("ok")),
            verified=bool(result.get("verified")),
            error_class=str(result.get("error_class") or ""),
            elapsed_ms=int((time.time() - step_started) * 1000),
        )
        if progress_cb is not None:
            try:
                progress_cb(
                    step, kind, result,
                    summary=f"第 {step} 步 {kind}：{'成功' if result.get('ok') else result.get('error_class') or '失败'}",
                )
            except Exception:
                pass
        action_result = {
            key: value for key, value in result.items()
            if key not in ("reading_text", "scene_summary")
        }
        last_result = json.dumps(action_result, ensure_ascii=False)
        lines.append(f"{_describe(action)}：{'成功' if result.get('ok') else result.get('error')}")

    summary = f"电脑动作达到安全上限 {safety_max_steps} 步，先停下（{task}）"
    TRACE.event("goal_end", goal_id=goal_id, ok=False, summary=summary)
    return {
        "ok": False,
        "summary": summary,
        "lines": lines,
    }
