"""shell 命令的实时进度（12-22 issue：让 Orbit 下载文件、clone 仓库时看不到进度）。

三种来源：
- 命令自己打印的进度：git（`Receiving objects:  45% (450/1000), 12.30 MiB | 2.10 MiB/s`）、curl 的进度表，
  以及别的工具打印的 `45%`（tqdm、构建工具）；
- git 只在终端里才显示进度，管道里默认不打：`with_git_progress` 给 clone / fetch / pull 补上 `--progress`（只影响显示）；
- PowerShell 的 Invoke-WebRequest 在管道里什么都不打，但会边下边写 -OutFile：按文件大小报“已下载 …”。

进度只给人看（事件 tool_progress → 渠道），不进会话日志、不进模型上下文。
"""
import contextvars
import re
import time
from pathlib import Path

# Agent.execute 在工具运行期间设好：callable(text=, percent=)。工具里直接调 report_progress，不用知道自己在哪个 agent 里
PROGRESS = contextvars.ContextVar("tool_progress", default=None)

MIN_INTERVAL = 0.2          # 秒：git 一秒能刷几十次，没必要全转发
GIT_STAGES = {"Counting objects": "清点对象", "Compressing objects": "压缩对象", "Receiving objects": "接收对象",
              "Resolving deltas": "处理增量", "Updating files": "检出文件", "Writing objects": "写入对象",
              "Unpacking objects": "解包对象", "Enumerating objects": "枚举对象", "Filtering content": "下载 LFS 文件"}
_GIT = re.compile(r"(" + "|".join(GIT_STAGES) + r"):\s+(\d{1,3})%\s+\(\d+/\d+\)(?:,\s*([\d.]+ \w+)(?:\s*\|\s*([\d.]+ \w+/s))?)?")
_SIZE = r"([\d.]+[kKMGTP]?)"
# % 总量  % 已收  % 已发  下载速度 上传速度 …（8.x 前后两种列宽都符合）
_CURL = re.compile(rf"^\s*(\d{{1,3}})\s+{_SIZE}\s+(\d{{1,3}})\s+{_SIZE}\s+\d{{1,3}}\s+{_SIZE}\s+{_SIZE}\s+{_SIZE}\s+\S*:\S*")
_PERCENT = re.compile(r"(?<![\d.])(\d{1,3})(?:\.\d+)?\s?%")
_OUTFILE = re.compile(r"-OutFile[\s:]+(\"[^\"]+\"|'[^']+'|[^\s;|]+)", re.I)
_GIT_CMD = re.compile(r"git(?:\.exe)?(?:\s+-(?:C|c)\s+(?:\"[^\"]*\"|'[^']*'|\S+)|\s+--?[\w-]+(?:=\S+)?)*\s+(?:clone|fetch|pull)(?=\s|$)")


def report_progress(text: str, percent: int | None = None):
    fn = PROGRESS.get()
    if fn is not None:
        fn(text=text, percent=percent)


def with_git_progress(command: str) -> str:
    """只改处在“命令位置”的 git clone / fetch / pull（开头，或 ; & | ( { 换行之后，不在引号里），
    否则 `git commit -m "修 git clone"` 这种提交信息会被改掉。已经写了 --progress / --quiet 的不动。"""
    out, i, quote, at_start = [], 0, None, True
    while i < len(command):
        ch = command[i]
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote, at_start = ch, False
        elif ch in ";&|({\n":
            at_start = True
        elif not ch.isspace():
            m = _GIT_CMD.match(command, i) if at_start else None
            if m:
                rest = re.split(r"[;&|\n]", command[m.end():], maxsplit=1)[0]
                flags = "" if re.search(r"(^|\s)(--progress|--no-progress|--quiet|-q)(\s|$)", rest) else " --progress"
                out.append(m.group(0) + flags)
                i, at_start = m.end(), False
                continue
            at_start = False
        out.append(ch)
        i += 1
    return "".join(out)


def collapse_cr(text: str) -> str:
    """进度条靠 \\r 原地刷新：每行只留最后一次刷新的内容（和终端上最终看到的一样）。
    不收拢的话，一次 clone 会给模型塞进几百行进度。"""
    if "\r" not in text:
        return text
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


def _bytes(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def parse_progress(line: str) -> tuple[str, int | None] | None:
    """一行输出 → (说明, 百分比)；不是进度返回 None。"""
    m = _GIT.search(line)
    if m:
        extra = " · ".join(x for x in m.group(3, 4) if x)
        return GIT_STAGES[m.group(1)] + (f" · {extra}" if extra else ""), min(100, int(m.group(2)))
    m = _CURL.match(line)
    if m:
        total, recv_pct, got, speed = m.group(2), int(m.group(3)), m.group(4), m.group(6)
        # 服务器没给总大小：curl 把“总量”写成已收的量、第一列写 100%，但“% 已收”是 0——不能当成下完了
        if total == "0" or (total == got and recv_pct == 0):
            return (f"已下载 {got} · {speed}/s", None) if got != "0" else None
        return f"已下载 {got} / {total} · {speed}/s", min(100, int(m.group(1)))
    m = _PERCENT.search(line)
    if m and int(m.group(1)) <= 100:
        return line.strip()[:80], int(m.group(1))
    return None


class ProgressWatcher:
    """一条 shell 命令的进度：feed() 吃输出，poll() 看下载文件长了多少。"""

    def __init__(self, command: str, cwd: Path, clock=time.monotonic):
        self.clock = clock
        self.last_advance = float("-inf")   # 最后一次真的有进展的时刻：shell 据此判断下载还活着，不按 timeout 杀掉
        self.tail: dict[str, str] = {}      # 每个流各自的半行
        self._shown = None
        self._shown_at = float("-inf")
        self._parsed = False                # 命令自己会报进度时就不看文件大小
        m = _OUTFILE.search(command)
        target = m.group(1).strip("\"'") if m else ""
        self.file = (Path(cwd) / target) if target and "$" not in target else None
        self._size0 = self._size = self._stat()
        self._t0 = clock()

    def _stat(self) -> int:
        try:
            return self.file.stat().st_size if self.file is not None else 0
        except OSError:
            return 0

    def _show(self, text: str, percent: int | None):
        if (text, percent) == self._shown:
            return
        now = self.clock()
        self.last_advance = now
        if now - self._shown_at < MIN_INTERVAL and percent != 100:
            return
        self._shown, self._shown_at = (text, percent), now
        report_progress(text, percent)

    def feed(self, chunk: bytes, stream: str = "out"):
        text = self.tail.get(stream, "") + chunk.decode("utf-8", errors="replace")
        parts = re.split(r"[\r\n]", text)
        self.tail[stream] = parts[-1][-400:]
        found = None
        for line in parts:                  # 最后半行也看：curl 每次刷新以 \r 开头，行尾没有分隔符
            found = parse_progress(line) or found
        if found:
            self._parsed = True
            self._show(*found)

    def poll(self):
        if self.file is None or self._parsed:
            return
        size = self._stat()
        if size == self._size:
            return
        self._size = size
        if size < self._size0:              # 覆盖旧文件：从头写起
            self._size0 = 0
        speed = max(0, size - self._size0) / max(0.1, self.clock() - self._t0)
        self._show(f"已下载 {_bytes(size)} · {_bytes(speed)}/s", None)
