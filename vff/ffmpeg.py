# -*- coding: utf-8 -*-
"""ffmpeg / ffprobe 的定位、命令构造与输出解析。

设计约定（和 LosslessCut 学到的那条）：
  * 命令构造一律返回「参数列表」，不拼字符串；只有 format_command() 负责给人看。
  * 参数构造与输出解析都是纯函数，不依赖 Qt，可直接单测。
  * 所有子进程都从这里出去（UI 走 jobs.Job，CLI 走 run_hidden / stream_progress）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from collections import deque
from pathlib import Path

from .config import (CREATE_NO_WINDOW, app_dir, bundle_dir, ffmpeg_ini,
                     read_ffmpeg_dir_from_ini)
from .media import MediaInfo, parse_probe_json

FFMPEG_ENV = "PURER_FFMPEG_DIR"
_SENTINEL = object()


# --------------------------------------------------------------------------- #
# 定位
# --------------------------------------------------------------------------- #
def _candidate_dirs() -> list[tuple[Path, str]]:
    """按优先级返回 (目录, 来源说明)。"""
    out: list[tuple[Path, str]] = []
    env = os.environ.get(FFMPEG_ENV)
    if env:
        out.append((Path(env), f"环境变量 {FFMPEG_ENV}"))
    ini = read_ffmpeg_dir_from_ini()
    if ini is not None:
        out.append((ini, "ffmpeg.ini"))
    here = app_dir()
    out += [(here, "程序目录"), (here / "bin", "程序目录\\bin"),
            (here / "ffmpeg", "程序目录\\ffmpeg"),
            (here / "ffmpeg" / "bin", "程序目录\\ffmpeg\\bin")]
    bundle = bundle_dir()
    if bundle is not None:
        out += [(bundle, "打包资源"), (bundle / "bin", "打包资源\\bin")]
    return out


def _exe_name(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def known_dirs() -> list[tuple[Path, str]]:
    """常见「装完就有了」的位置（包管理器 / 便携解压的常见落点）。"""
    home = Path.home()
    local = os.environ.get("LOCALAPPDATA")
    progdata = os.environ.get("ProgramData")
    out: list[tuple[Path, str]] = []
    if local:
        out.append((Path(local) / "Microsoft" / "WinGet" / "Links", "WinGet"))
    if progdata:
        out.append((Path(progdata) / "chocolatey" / "bin", "Chocolatey"))
    out += [
        (home / "scoop" / "shims", "Scoop"),
        (home / "ffmpeg" / "bin", "用户目录\\ffmpeg\\bin"),
        (home / "ffmpeg", "用户目录\\ffmpeg"),
        (Path("C:/ffmpeg"), "C:\\ffmpeg"),
        (Path("C:/ffmpeg/bin"), "C:\\ffmpeg\\bin"),
        (Path("C:/Program Files/ffmpeg"), "C:\\Program Files\\ffmpeg"),
        (Path("C:/Program Files/ffmpeg/bin"), "C:\\Program Files\\ffmpeg\\bin"),
    ]
    return out


def find_tool(name: str, exe_name: str | None = None) -> tuple[Path | None, str]:
    """找 ffmpeg/ffprobe：环境变量 -> ffmpeg.ini -> 程序目录 -> PATH -> 常见位置。"""
    exe = exe_name or _exe_name(name)
    for root, source in _candidate_dirs():
        try:
            candidate = root / exe
            if candidate.is_file():
                return candidate, source
        except OSError:
            continue
    found = shutil.which(name)
    if found:
        return Path(found), "PATH"
    for root, source in known_dirs():
        try:
            if (root / exe).is_file():
                return root / exe, source
        except OSError:
            continue
    # 便携解压型：<base>/<ffmpeg-版本>/bin/ffmpeg.exe
    for base in (Path("C:/ffmpeg"), Path("C:/Program Files/ffmpeg"),
                 Path.home() / "ffmpeg", Path.home() / "Downloads"):
        try:
            if not base.is_dir():
                continue
            for candidate in sorted(base.glob(f"*/bin/{exe}")):
                if candidate.is_file():
                    return candidate, str(base)
        except OSError:
            continue
    return None, "未找到"


# 兜底搜索时整棵跳过的目录（系统/缓存/巨量且几乎不会有 ffmpeg）
_SKIP_DIRS = {
    "windows", "winsxs", "system32", "syswow64", "$recycle.bin",
    "system volume information", "recovery", "perflogs", "msocache",
    "config.msi", "installer", "node_modules", "__pycache__", ".git",
    "appdata", "programdata", "application data", "windowsapps",
    "temp", "tmp", "cache", "caches", ".cache", ".venv", "venv",
    "site-packages", "dist-info", "microsoft", "packages",
}


def drive_roots() -> list[Path]:
    """当前存在的盘符根目录（C:–H:）。"""
    roots: list[Path] = []
    for letter in "CDEFGH":
        path = Path(f"{letter}:\\")
        try:
            if path.is_dir():
                roots.append(path)
        except OSError:
            continue
    return roots


def scan_for_ffmpeg(roots: list[Path] | None = None, exe: str | None = None,
                    max_depth: int = 4, budget: float = 3.0,
                    max_dirs: int = 4000) -> Path | None:
    """标准位置都没找到时的兜底：广度优先扫盘，限深 / 限时 / 限目录数。

    只认「同一个目录里 **同时**有 ffmpeg 和 ffprobe」的位置 ——
    光有 ffmpeg.exe 的地方很多（播放器、下载工具都会塞一个），拿错了反而更难查。
    返回该目录（可直接写进 ffmpeg.ini），找不到返回 None。
    """
    want = {(exe or _exe_name("ffmpeg")).lower(), _exe_name("ffprobe").lower()}
    if roots is None:
        home = Path.home()
        roots = drive_roots() + [home / "Downloads", home / "Desktop",
                                 home / "Documents"]
    started = time.monotonic()
    visited = 0
    queue: deque[tuple[Path, int]] = deque((Path(r), 0) for r in roots)
    while queue:
        if time.monotonic() - started > budget or visited >= max_dirs:
            break
        directory, depth = queue.popleft()
        visited += 1
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        files: set[str] = set()
        dirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(Path(entry.path))
                elif entry.is_file():
                    files.add(entry.name.lower())
            except OSError:
                continue
        if want <= files:
            return directory
        if depth >= max_depth:
            continue
        for path in dirs:
            name = path.name.lower()
            if name in _SKIP_DIRS or name.startswith("."):
                continue
            queue.append((path, depth + 1))
    return None


def refresh_path() -> str:
    """把注册表里最新的 PATH 合并进当前进程。

    刚用 winget / 安装器装好 ffmpeg 时，本进程的 PATH 还是启动时的旧值；
    重新读一遍注册表就能立刻找到，不必重启程序。
    """
    if os.name != "nt":
        return os.environ.get("PATH", "")
    chunks: list[str] = []
    try:
        import winreg
    except ImportError:
        winreg = None  # noqa: N806
    if winreg is not None:
        for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                          (winreg.HKEY_LOCAL_MACHINE,
                           r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    value, _ = winreg.QueryValueEx(handle, "Path")
                    if isinstance(value, str) and value:
                        chunks.append(os.path.expandvars(value))
            except OSError:
                continue
    chunks.append(os.environ.get("PATH", ""))
    merged: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for item in chunk.split(os.pathsep):
            item = item.strip().strip('"')
            if not item:
                continue
            key = item.lower().rstrip("\\")
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    text = os.pathsep.join(merged)
    os.environ["PATH"] = text
    return text


def write_ffmpeg_ini(directory: Path) -> Path:
    """把 ffmpeg 目录写进程序同目录的 ffmpeg.ini（下次启动直接命中）。"""
    ini = ffmpeg_ini()
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text(f"[ffmpeg]\ndir={Path(directory)}\n", encoding="utf-8")
    return ini


def check_tool_dir(directory: Path) -> Path | None:
    """用户选的目录是否真的有 ffmpeg.exe：认 `<dir>`、`<dir>/bin`、`<dir>/*/bin`。"""
    directory = Path(directory)
    for candidate in (directory, directory / "bin"):
        try:
            if (candidate / _exe_name("ffmpeg")).is_file():
                return candidate
        except OSError:
            continue
    try:
        for candidate in sorted(directory.glob(f"*/bin/{_exe_name('ffmpeg')}")):
            if candidate.is_file():
                return candidate.parent
    except OSError:
        pass
    return None


class Tools:
    """全局工具定位结果（启动时 locate() 一次）。"""

    ffmpeg: Path | None = None
    ffprobe: Path | None = None
    ffplay: Path | None = None
    ffmpeg_source: str = ""
    ffprobe_source: str = ""
    ffplay_source: str = ""
    scanned: Path | None = None      # 兜底搜索命中的目录（None = 没扫过 / 没找到）

    @classmethod
    def locate(cls, deep: bool = False) -> bool:
        """deep=True：标准位置都没命中时，再扫一遍盘（限时 3 秒）。

        用户把 ffmpeg 解压到任意目录、又没加 PATH 时，靠这一步就能直接用。
        PURER_NO_SCAN=1 可关掉扫盘（磁盘特别大 / 只想手动指定时）。
        """
        cls.ffmpeg, cls.ffmpeg_source = find_tool("ffmpeg")
        cls.ffprobe, cls.ffprobe_source = find_tool("ffprobe")
        cls.ffplay, cls.ffplay_source = find_tool("ffplay")
        if deep and os.environ.get("PURER_NO_SCAN") != "1" \
                and (cls.ffmpeg is None or cls.ffprobe is None):
            folder = scan_for_ffmpeg()
            cls.scanned = folder
            if folder is not None:
                for name in ("ffmpeg", "ffprobe", "ffplay"):
                    exe = folder / _exe_name(name)
                    try:
                        if exe.is_file():
                            setattr(cls, name, exe)
                            setattr(cls, name + "_source", f"自动搜索 {folder}")
                    except OSError:
                        continue
        return cls.ffmpeg is not None and cls.ffprobe is not None

    @classmethod
    def describe(cls) -> str:
        text = (f"ffmpeg : {cls.ffmpeg}  （{cls.ffmpeg_source}）\n"
                f"ffprobe: {cls.ffprobe}  （{cls.ffprobe_source}）")
        if cls.ffplay is not None:
            text += f"\nffplay : {cls.ffplay}  （{cls.ffplay_source}）"
        return text


# --------------------------------------------------------------------------- #
# 显示 / 复制命令（Windows 命令行风格；QProcess 不需要它，仅给人看）
# --------------------------------------------------------------------------- #
_NEEDS_QUOTE = re.compile(r'[\s"&<>^|]')


def quote_arg(arg: str) -> str:
    if not _NEEDS_QUOTE.search(arg):
        return arg
    if os.name == "nt":
        return '"' + arg.replace('"', '""') + '"'
    return "'" + arg.replace("'", "'\\''") + "'"


def format_command(args, program: str = "ffmpeg") -> str:
    return " ".join([quote_arg(str(program))] + [quote_arg(str(a)) for a in args])


# --------------------------------------------------------------------------- #
# 执行
# --------------------------------------------------------------------------- #
def run_hidden(cmd, timeout: float = 40):
    return subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW,
                          timeout=timeout)


def parse_tool_version(text: str) -> str:
    """从 ``ffmpeg -version`` 的第一行里取版本号（纯函数，便于单测）。

    ``ffmpeg version 8.1.3-full_build-www.gyan.dev`` -> ``8.1.3-full_build-www.gyan.dev``
    """
    first = next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")
    if not first:
        return ""
    match = re.search(r"version\s+(\S+)", first)
    return match.group(1) if match else first[:80]


_VERSION_CACHE: dict[str, str] = {}


def tool_version(tool) -> str:
    """ffmpeg / ffprobe 的版本号（进程内缓存；找不到 / 跑不动就返回空串）。"""
    if tool is None:
        return ""
    key = str(tool)
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    version = ""
    try:
        result = run_hidden([key, "-version"], timeout=10)
        version = parse_tool_version(
            (result.stdout or b"").decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError, ValueError):
        version = ""
    _VERSION_CACHE[key] = version
    return version


def stream_progress(args, on_progress=None, on_line=None, timeout: float | None = None,
                    duration: float | None = None):
    """同步跑 ffmpeg，边跑边回调（CLI 用；UI 用 jobs.Job）。

    on_progress(pct: float)  0~1；on_line(str)  每条 stderr。
    返回 (returncode, stderr_text)。
    """
    if Tools.ffmpeg is None:
        raise RuntimeError("找不到 ffmpeg")
    proc = subprocess.Popen([str(Tools.ffmpeg)] + [str(a) for a in args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=CREATE_NO_WINDOW)
    stderr_chunks: list[bytes] = []

    # stderr 在另一条线程读，避免管道写满互锁
    import threading

    def _drain():
        for raw in iter(proc.stderr.readline, b""):
            stderr_chunks.append(raw)
            if on_line is not None:
                try:
                    on_line(raw.decode("utf-8", "replace").rstrip())
                except Exception:  # noqa: BLE001
                    pass

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            parsed = with_pct(parse_progress_line(line), duration)
            if parsed and on_progress is not None:
                if parsed["type"] == "time" and parsed.get("pct") is not None:
                    on_progress(parsed["pct"])
        proc.wait(timeout=timeout)
    finally:
        reader.join(timeout=2)
        if proc.poll() is None:
            proc.kill()
    return proc.returncode, b"".join(stderr_chunks).decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# 输出解析（纯函数）
# --------------------------------------------------------------------------- #
def parse_progress_line(line: str) -> dict | None:
    """解析 `-progress pipe:1` 的一行。

    返回 {"type": "time", "t": 秒, "pct": None} / {"type": "speed", "speed": "2.5x"}
         / {"type": "end"} / None
    """
    line = line.strip()
    if not line:
        return None
    if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
        # 注意：out_time_ms 在很多构建里其实也是微秒，两者都按微秒处理
        raw = line.split("=", 1)[1].strip()
        try:
            return {"type": "time", "t": int(raw) / 1e6, "pct": None}
        except ValueError:
            return None
    if line.startswith("out_time="):
        value = line.split("=", 1)[1].strip()
        match = re.match(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$", value)
        if not match:
            return None
        t = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
        return {"type": "time", "t": t, "pct": None}
    if line.startswith("speed="):
        speed = line.split("=", 1)[1].strip()
        return {"type": "speed", "speed": speed} if speed else None
    if line == "progress=end":
        return {"type": "end"}
    return None


def with_pct(parsed: dict | None, duration: float | None) -> dict | None:
    """给 time 事件补上百分比（duration 未知时为 None）。"""
    if not parsed or parsed.get("type") != "time":
        return parsed
    if not duration or duration <= 0:
        return parsed
    parsed["pct"] = max(0.0, min(1.0, parsed["t"] / duration))
    return parsed


def parse_pts_json(text: str, key: str = "frames") -> list[dict]:
    """解析 ffprobe 的 frames/packets 列表，返回 [{t, keyframe}]（按时间排序）。"""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return []
    items = data.get(key) or []
    out = []
    for item in items:
        try:
            t = float(item.get("pts_time"))
        except (TypeError, ValueError):
            continue
        flags = str(item.get("flags") or "")
        out.append({"t": t, "keyframe": flags.startswith("K")})
    out.sort(key=lambda x: x["t"])
    return out


def snap_before(keyframe_times, t: float, eps: float = 1e-3):
    """返回 <= t 的最后一个关键帧；没有则 None。"""
    best = None
    for k in keyframe_times:
        if k <= t + eps:
            best = k
        else:
            break
    return best


def snap_after(keyframe_times, t: float, eps: float = 1e-3):
    """返回 >= t 的第一个关键帧；没有则 None（智能切割用它当"头段终点"）。"""
    for k in keyframe_times:
        if k >= t - eps:
            return k
    return None


def closest(points, t: float):
    if not points:
        return None
    return min(points, key=lambda p: abs(p["t"] - t))


# --------------------------------------------------------------------------- #
# 参数构造（纯函数）
# --------------------------------------------------------------------------- #
def threads_for(cpu_count: int | None = None) -> int:
    """只占一半线程：ffmpeg 满核会把界面挤卡。"""
    cores = cpu_count or os.cpu_count() or 4
    return max(2, min(8, cores // 2))


def build_probe_args(path: Path) -> list[str]:
    return ["-v", "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,avg_frame_rate,"
            "r_frame_rate,nb_frames,duration,start_time,pix_fmt,has_b_frames,"
            "profile,level,bit_rate,sample_rate,channels:format=duration,start_time",
            "-of", "json", str(path)]


# --------------------------------------------------------------------------- #
# filter 过滤链的写法（跨 ffmpeg 构建兼容）
# --------------------------------------------------------------------------- #
# 同一条 `select` 过滤链在不同 ffmpeg 构建里**解析规则并不一致**：
#   * "quote"：select='not(mod(n,24))'   —— 逗号靠单引号保护（推荐：没有任何转义字符）
#   * "comma"：select='not(mod(n\,24))'  —— 逗号靠反斜杠转义（早期写法）
# 2026-11-11 实测（某电脑上格式工厂自带的 ffmpeg）：反斜杠原样留在了表达式里 →
#   [Eval] Missing ')' or too many args in 'mod(n\,24))'
#   [AVFilterGraph] Error initializing filters → 抽帧全失败。
# 所以默认一律出 "quote"，其余写法留进 variants，由调用方在「命令被拒绝」时依次重试。
SELECT_DIALECTS = ("quote", "comma", "fps")
# -fps_mode 是 ffmpeg 5.1 才有的；更老的构建要用 -vsync 0
FPS_FLAGS = ("fps_mode", "vsync")

# 这些错误说明「这条命令这个 ffmpeg 不认」，换一种写法才可能过；
# 解码失败 / 磁盘满 / 文件损坏不在此列（重试没有意义，只会白等）。
_REJECT_HINTS = (
    "error while parsing expression",
    "error initializing filters",
    "error reinitializing filters",
    "no such filter",
    "unrecognized option",
    "option not found",
    "error setting option",
)


def command_rejected(stderr: str) -> bool:
    """ffmpeg 是否「拒绝这条命令」（语法/版本差异），而不是文件本身有问题。"""
    text = (stderr or "").lower()
    return any(hint in text for hint in _REJECT_HINTS)


def select_expr(stride: int, dialect: str = "quote") -> str:
    stride = max(1, int(stride))
    if dialect == "comma":
        return f"select='not(mod(n\\,{stride}))'"
    return f"select='not(mod(n,{stride}))'"


def fps_flag_args(flag: str = "fps_mode") -> list[str]:
    return ["-vsync", "0"] if flag == "vsync" else ["-fps_mode", "passthrough"]


def extract_vf(step: float, tw: int, th: int, src_fps: float | None = None,
               dialect: str = "quote") -> str:
    """抽帧的 -vf 表达式（step 为小数时按时间取，见 build_extract_args）。"""
    step = float(step)
    whole = int(round(step))
    scale = f"scale={tw}:{th}:force_original_aspect_ratio=decrease"
    if abs(step - whole) < 1e-6 and dialect != "fps":
        return f"{select_expr(whole, dialect)},{scale}"
    fps_in = float(src_fps) if src_fps and src_fps > 0 else 25.0
    out_fps = max(0.01, fps_in / step)
    return f"fps={out_fps:.6f},{scale}"


def _dedup_args(variants: list[list[str]]) -> list[list[str]]:
    seen: set[tuple[str, ...]] = set()
    out: list[list[str]] = []
    for args in variants:
        key = tuple(args)
        if key in seen:
            continue
        seen.add(key)
        out.append(args)
    return out


def build_extract_args(path: Path, step: float, tw: int, th: int, outdir: Path,
                       threads: int | None = None,
                       src_fps: float | None = None,
                       dialect: str = "quote",
                       fps_flag: str = "fps_mode") -> list[str]:
    """每 step 帧取一帧；缩略图按视频自身比例输出（不补黑边）。

    step 允许小数（如 23.98 = 23.98fps 视频的 1 秒）：
      * 整数 -> `select='not(mod(n,N))'`，按帧号精确取（原路径，字节不变）；
      * 小数 -> `fps=源fps/step`，按**时间**均匀取（帧号无法整除，只能这样做）。
    """
    return ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-threads", str(threads if threads is not None else threads_for()),
            "-i", str(path), "-map", "0:v:0",
            "-vf", extract_vf(step, tw, th, src_fps, dialect),
            *fps_flag_args(fps_flag),
            "-q:v", "3", "-start_number", "1", "-y",
            str(outdir / "f_%06d.jpg")]


def build_extract_variants(path: Path, step: float, tw: int, th: int, outdir: Path,
                           threads: int | None = None,
                           src_fps: float | None = None) -> list[list[str]]:
    """抽帧命令的备选写法（**第一个是首选**，其余按顺序兜底）。

    只在 command_rejected() 成立时才值得往下试：
      1. 单引号保护逗号（默认）；
      2. 反斜杠转义逗号（早期写法，个别构建能过）；
      3. `fps=` 兜底 —— 整条链里**没有任何逗号/转义**，CFR 源取到的帧与 1 等价，
         至少能保证缩略图出得来。
    每种写法先配 `-fps_mode passthrough`，老 ffmpeg（<5.1）不认时再退到 `-vsync 0`。
    """
    variants: list[list[str]] = []
    for fps_flag in FPS_FLAGS:
        for dialect in SELECT_DIALECTS:
            variants.append(build_extract_args(path, step, tw, th, outdir,
                                               threads=threads, src_fps=src_fps,
                                               dialect=dialect, fps_flag=fps_flag))
    return _dedup_args(variants)


def frame_select_vf(frames, tw: int, th: int, dialect: str = "quote") -> str:
    """按**帧号清单**抽帧（分析阶段已经知道每个镜头的首帧了，不用再猜）。"""
    numbers = [str(int(f)) for f in frames if int(f) >= 0]
    if not numbers:
        numbers = ["0"]
    scale = f"scale={tw}:{th}:force_original_aspect_ratio=decrease"
    comma = "\\," if dialect == "comma" else ","
    terms = "+".join(f"eq(n{comma}{n})" for n in numbers)
    return f"select='{terms}',{scale}"


def build_frames_extract_args(path: Path, frames, tw: int, th: int, outdir: Path,
                              threads: int | None = None,
                              dialect: str = "quote",
                              fps_flag: str = "fps_mode") -> list[str]:
    return ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-threads", str(threads if threads is not None else threads_for()),
            "-i", str(path), "-map", "0:v:0",
            "-vf", frame_select_vf(frames, tw, th, dialect),
            *fps_flag_args(fps_flag),
            "-q:v", "3", "-start_number", "1", "-y",
            str(outdir / "f_%06d.jpg")]


def build_frames_extract_variants(path: Path, frames, tw: int, th: int,
                                  outdir: Path,
                                  threads: int | None = None) -> list[list[str]]:
    variants: list[list[str]] = []
    for fps_flag in FPS_FLAGS:
        for dialect in SELECT_DIALECTS:
            variants.append(build_frames_extract_args(
                path, frames, tw, th, outdir, threads=threads,
                dialect=dialect, fps_flag=fps_flag))
    return _dedup_args(variants)


def build_preview_args(path: Path, t_abs: float, out: Path, max_width: int = 1280) -> list[str]:
    return ["-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, t_abs):.3f}",
            "-i", str(path), "-frames:v", "1",
            "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "2", "-y", str(out)]


def build_export_args(src: Path, start_rel: float, duration: float, out: Path,
                      copy_streams: bool = True) -> list[str]:
    """无损导出：只切不重编码。

    - `-ss` 在 `-i` 前：关键帧快速定位 + 关键帧切割。
      **`start_rel` 是"从文件起点算的秒数"**，不是文件内部的绝对 pts
      （ffmpeg 的 -ss 默认会自己加 start_time，传绝对值会二次偏移）。
    - `-t` 在 `-i` 后，表示从定位点起的时长
    - 只保留视频/音频（`-map 0:v? -map 0:a?`），避免 data/attachment 流把 mux 搞挂
    """
    args = ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-ss", f"{max(0.0, start_rel):.6f}",
            "-i", str(src),
            "-t", f"{max(0.001, duration):.6f}",
            "-map", "0:v?", "-map", "0:a?"]
    if copy_streams:
        # 注意：这里**不要**加 -avoid_negative_ts make_zero。
        # 实测它会按源 start_time 整体平移输出时间戳，导致 -t 被放大
        # （0.5 秒变成 1.566 秒），拼接后整段变成两倍长。
        args += ["-c", "copy"]
    else:  # P3 预留：切点重编码
        args += ["-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
                 "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    args += ["-y", str(out)]
    return args


def build_copy_args(src: Path, info: MediaInfo, start_rel: float, end_rel: float,
                    seek_rel: float, out: Path) -> list[str]:
    """无损复制 ``[start_rel, end_rel)``，起点用**实测出来的**落点。

    `-ss` 放在 `-i` 前时，ffmpeg 对"复制"不会丢掉定位点到目标之间的那段
    （文档原话：stream copy 时这段会被保留）。mkv 这类容器还会再退到**上一个**
    关键帧。于是 `-ss 3.0` 可能从 1.5s 就开始写，导出片头多出一段本不该有的画面。

    这里改成：
      * `-ss seek_rel` 只是"请 ffmpeg 从这里附近开始读"（实测落点 = start_rel）；
      * `-copyts` 保留源时间戳，`-to`（绝对 pts）按源时间戳停；
      * `-output_ts_offset -start_abs` 把起点拉回 0，拼接时才不会错位。
    """
    end_abs = info.absolute_time(end_rel)
    start_abs = info.absolute_time(start_rel)
    return ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-ss", f"{max(0.0, seek_rel):.6f}", "-copyts",
            "-i", str(src),
            "-to", f"{max(0.0, end_abs):.6f}",
            "-map", "0:v?", "-map", "0:a?",
            "-c", "copy",
            "-output_ts_offset", f"{-start_abs:.6f}",
            "-y", str(out)]


def build_seek_probe_args(path: Path, t: float) -> list[str]:
    """实测「`-ss` + 复制」到底从哪一帧开始：只读一个包，很便宜。"""
    return ["-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, t):.6f}", "-copyts",
            "-i", str(path), "-map", "0:v:0", "-c", "copy",
            "-frames:v", "1", "-f", "framemd5", "-"]


def parse_framemd5_pts(text: str) -> float | None:
    """取 framemd5 第一行数据的 pts（按文件头的 ``#tb`` 换算成秒）。"""
    scale = None
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("#tb "):
            try:
                num, den = line.split(":", 1)[1].strip().split("/")
                scale = float(num) / float(den)
            except (ValueError, ZeroDivisionError):
                scale = None
            continue
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3 or not scale:
            return None
        try:
            return int(parts[2]) * scale
        except ValueError:
            return None
    return None


def copy_seek_start(path: Path, t: float, timeout: float = 30) -> float | None:
    """复制模式实测落点（源时间轴上的 pts，秒）；探测不了返回 None。

    mp4 这类带精确索引的容器就是 `t` 本身；mkv 往往退回上一个关键帧。
    （导出前都会先把 start_time != 0 的素材转封装，所以这里相对/绝对一致。）
    """
    if Tools.ffmpeg is None:
        return None
    try:
        result = run_hidden([str(Tools.ffmpeg)] + build_seek_probe_args(path, t),
                            timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_framemd5_pts(result.stdout.decode("utf-8", "replace"))


# --------------------------------------------------------------------------- #
# 智能切割（只重编码"起点 → 下一个关键帧"）
# --------------------------------------------------------------------------- #
ENCODER_MAP = {
    "h264": "libx264",
    "hevc": "libx265",
    "h265": "libx265",
    "av1": "libsvtav1",
    "vp9": "libvpx-vp9",
    "vp8": "libvpx",
    "mpeg4": "mpeg4",
    "prores": "prores_ks",
    "mjpeg": "mjpeg",
}

# 这些容器能当"拼接零件"（也是最终输出的白名单）
SPLIT_CONTAINERS = {".mp4", ".mov", ".m4v", ".mkv", ".ts", ".webm"}


def available_encoders() -> set[str]:
    """当前 ffmpeg 里真实存在的编码器（只查一次）。"""
    global _ENCODERS_CACHE
    if _ENCODERS_CACHE is not None:
        return _ENCODERS_CACHE
    found: set[str] = set()
    if Tools.ffmpeg is not None:
        try:
            result = run_hidden([str(Tools.ffmpeg), "-hide_banner", "-encoders"],
                                timeout=20)
            for line in result.stdout.decode("utf-8", "replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and len(parts[0]) == 6:
                    found.add(parts[1])
        except (OSError, subprocess.SubprocessError):
            pass
    _ENCODERS_CACHE = found
    return found


_ENCODERS_CACHE: set[str] | None = None


def encoder_for(codec: str) -> str | None:
    name = ENCODER_MAP.get((codec or "").lower())
    if not name:
        return None
    encoders = available_encoders()
    if encoders and name not in encoders:
        return None
    return name


def estimate_video_bitrate(info: MediaInfo) -> int | None:
    """源视频码率 × 1.2（重编码块留点余量，别糊）。"""
    bitrate = info.video_bitrate
    if not bitrate:
        try:
            size = Path(info.path).stat().st_size
        except OSError:
            size = 0
        if size > 0 and info.duration > 0:
            bitrate = int(size * 8 / info.duration)
    if not bitrate or bitrate <= 0:
        return None
    return int(bitrate * 1.2)


def build_smart_head_args(src: Path, start_rel: float, duration: float, out: Path,
                          info: MediaInfo, video_bitrate: int,
                          encoder: str) -> list[str]:
    """把 [start, 下一个关键帧) 用同 codec 重编码，其余参数尽量与源一致。

    参考 LosslessCut 的实作，三个细节很关键：
      * `-ss` 放 -i 前（长文件寻址快）；
      * `-i` 后再来一个 `-ss 0`，否则拼接后开头会多一段黑帧；
      * 码率按源码率给，不要用 crf（和后面 copy 的段落画质/体积才接近）。
    """
    args = ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            # 必须和复制段保持同一像素方向：带旋转元数据的手机视频如果让
            # ffmpeg 自动旋转，头段会被转成竖屏、尾段还是原始横屏，拼接后
            # 分辨率会在中段突变（开头一段和后面方向不一致）。
            "-noautorotate",
            # -t 必须放 -i 前面（作为"只读这么多"的输入限制）：
            # 放到后面时，遇到时间戳不是从 0 开始的容器（.ts/.mts），
            # ffmpeg 会按输出时间戳判断，结果一帧都写不出来（空文件）。
            "-ss", f"{max(0.0, start_rel):.6f}",
            "-t", f"{max(0.001, duration):.6f}",
            "-i", str(src),
            "-ss", "0",
            "-map", "0:v:0", "-map", "0:a?",
            "-ignore_unknown",
            "-c:v", encoder, "-b:v", str(video_bitrate),
            "-preset", "veryfast", "-threads", str(threads_for())]
    if info.pix_fmt:
        args += ["-pix_fmt", info.pix_fmt]
    if info.bframes > 0:
        args += ["-bf", str(info.bframes)]
    args += ["-c:a", "copy", "-y", str(out)]
    return args


def build_concat_args(list_path: Path, out: Path) -> list[str]:
    # 各零件都是从 0 开始的，不需要（也不应该）再平移时间戳
    return ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-map", "0", "-c", "copy",
            "-y", str(out)]


def build_play_cache_args(src: Path, t_start: float, count: int, stride: int,
                          outdir: Path, dialect: str = "quote",
                          fps_flag: str = "fps_mode",
                          renumber: bool = True) -> list[str]:
    """为「选区回放」一次抽出整段（按 stride 抽稀），播放时只读图片。

    低配机上实时解码会卡，所以播放不碰解码器；抽 8fps 的图，一秒钟只要 8 张。

    ``renumber``（v1.1.8 起默认开）：在过滤链末尾加 ``setpts=N``，把输出时间戳
    强制重编成 0,1,2…。实测（2026-11-12，1080p HEVC 的 .mkv，选区落在片尾）：
    不加时 jpeg 的 image2 封装会报
    ``Application provided invalid, non monotonically increasing dts to muxer``
    并**当场中止**（只出十几张、退出码 -1）→ 界面报「回放缓存生成失败」；
    加上之后同一段连跑 3 次都是满张、rc=0。
    """
    vf = f"{select_expr(stride, dialect)},scale='min(960,iw)':-2"
    if renumber:
        vf += ",setpts=N"
    return ["-hide_banner", "-nostats", "-loglevel", "error",
            "-ss", f"{max(0.0, t_start):.6f}",
            "-i", str(src),
            "-vf", vf, *fps_flag_args(fps_flag),
            "-frames:v", str(max(1, count)),
            "-q:v", "4", "-start_number", "0", "-y",
            str(outdir / "p_%05d.jpg")]


def build_play_cache_variants(src: Path, t_start: float, count: int, stride: int,
                              outdir: Path) -> list[list[str]]:
    """回放缓存命令的备选写法（同 build_extract_variants，但没有 fps 兜底）。

    首选「``setpts=N`` + 单引号 + ``-fps_mode``」；万一某个 ffmpeg 构建不认
    ``setpts``（会报 no such filter），再退回不带 ``setpts`` 的老写法。
    """
    variants: list[list[str]] = []
    for renumber in (True, False):
        for fps_flag in FPS_FLAGS:
            for dialect in ("quote", "comma"):
                variants.append(build_play_cache_args(
                    src, t_start, count, stride, outdir, dialect=dialect,
                    fps_flag=fps_flag, renumber=renumber))
    return _dedup_args(variants)


def build_normalize_args(src: Path, out: Path) -> list[str]:
    """把时间戳不规范/寻址不可靠的源无损转封装一次（不重编码）。

    实测：.ts 直接 `-ss` 会落到错误的关键帧（甚至落空），转成 mkv 后
    就和不带偏移的 mp4 一样可靠。
    """
    return ["-hide_banner", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a?",
            "-c", "copy", "-avoid_negative_ts", "make_zero",
            # 不要加 -fflags +genpts：实测会让后续 -ss 落错关键帧（早一个 GOP）
            "-y", str(out)]


def write_concat_list(paths: list[Path], list_path: Path) -> None:
    lines = []
    for p in paths:
        escaped = str(p.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_keyframes_args(path: Path, from_s: float, to_s: float) -> list[str]:
    """只读窗口内的关键帧（不扫全片）。"""
    return ["-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
            "-read_intervals", f"{max(0.0, from_s):.3f}%{max(0.0, to_s):.3f}",
            "-show_entries", "frame=pts_time,flags", "-of", "json", "-i", str(path)]


def build_packets_args(path: Path, from_s: float, to_s: float) -> list[str]:
    """只读窗口内的视频包（用于取"选中那一帧"的精确 pts）。"""
    return ["-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"{max(0.0, from_s):.3f}%{max(0.0, to_s):.3f}",
            "-show_entries", "packet=pts_time,flags", "-of", "json", "-i", str(path)]


# --------------------------------------------------------------------------- #
# 高层查询（要跑子进程；纯逻辑已抽到上面）
# --------------------------------------------------------------------------- #
def probe(path: Path) -> MediaInfo:
    if Tools.ffprobe is None:
        raise RuntimeError("找不到 ffprobe")
    result = run_hidden([str(Tools.ffprobe)] + build_probe_args(path), timeout=40)
    if result.returncode != 0:
        tail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"ffprobe 退出码 {result.returncode}")
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise RuntimeError("ffprobe 输出无法解析") from exc
    try:
        return parse_probe_json(data, path)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc


def read_keyframes(path: Path, from_s: float, to_s: float) -> list[float]:
    if Tools.ffprobe is None:
        return []
    result = run_hidden([str(Tools.ffprobe)] + build_keyframes_args(path, from_s, to_s),
                        timeout=60)
    if result.returncode != 0:
        return []
    frames = parse_pts_json(result.stdout.decode("utf-8", "replace"), "frames")
    # 已经用 -skip_frame nokey 过滤过：这里的每一帧都是关键帧，
    # 不要再依赖 flags 字段（部分 ffprobe 构建不返回它）。
    return [f["t"] for f in frames]


def read_packets(path: Path, from_s: float, to_s: float) -> list[dict]:
    if Tools.ffprobe is None:
        return []
    result = run_hidden([str(Tools.ffprobe)] + build_packets_args(path, from_s, to_s),
                        timeout=60)
    if result.returncode != 0:
        return []
    return parse_pts_json(result.stdout.decode("utf-8", "replace"), "packets")


def export_clip(src: Path, start_rel: float, duration: float, out: Path,
                on_progress=None) -> tuple[bool, str]:
    args = build_export_args(src, start_rel, duration, out)
    code, stderr = stream_progress(args, on_progress=on_progress, timeout=None,
                                   duration=duration)
    if code != 0:
        tail = [ln for ln in stderr.strip().splitlines() if ln.strip()]
        return False, (tail[-1] if tail else f"ffmpeg 退出码 {code}")
    return True, ""
