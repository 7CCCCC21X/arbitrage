"""触发判断：概率是不是"突然"朝某个方向走了足够多的点。

以"上涨 20 点"为例，三个条件同时满足才算触发：

  1. 突然：现价比最近 window 秒内亲眼看到过的显示概率最低点高出 ≥ 20 点；
  2. 不是反弹：现价比最近 normal_window 秒的常态价（按时间加权的中位数）高出 ≥ normal 点。
     薄盘口常见"被一笔单砸下去、几分钟后又拉回原位"，只看条件 1 会把这种拉回误判成暴涨；
  3. 站得住：以上条件持续满足 confirm 秒。

下跌方向是完全对称的，实现上把价格取负后复用同一套"上涨"逻辑。

行情中断（接口故障、电脑休眠）时的处理：
  - 基准价只认"最近 window 秒内亲眼看到过"的价格。中断比 window 短，中断前的价格仍然算数
    （涨幅确实发生在 window 秒之内）；中断比 window 长，旧价格自动作废，不会追过期的行情。
  - 中断超过 max_gap 秒时，正在确认中的信号作废、重新确认。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Iterable, List, Optional, Tuple

EPS = 1e-9
TIME_EPS = 0.05  # 轮询间隔有抖动，确认时间允许 50 毫秒误差


class StepSeries:
    """阶梯价格序列：每个点表示"从 start 起价格是 price"，直到下一个点出现。

    另外记下每个价格最后一次被亲眼看到的时刻 seen：行情中断期间并不知道价格是多少，
    判断"突然"时只能认 seen 之前的那一段。连续相同的价格只存一个点，内存占用只和价格变动次数有关。
    """

    def __init__(self) -> None:
        self._points: Deque[List[float]] = deque()  # [start, seen, price]

    def __len__(self) -> int:
        return len(self._points)

    def add(self, ts: float, price: float) -> None:
        if self._points:
            last = self._points[-1]
            if abs(last[2] - price) < EPS:
                last[1] = max(last[1], ts)
                return
            if ts <= last[0]:  # 同一时刻的新价格：以后来的为准
                last[1], last[2] = ts, price
                return
        self._points.append([ts, ts, price])

    def prune(self, start: float) -> None:
        """丢掉 start 之前的点，但保留 start 那一刻仍然生效的那个价格（算中位数用）。"""
        while len(self._points) >= 2 and self._points[1][0] <= start:
            self._points.popleft()

    def expire(self, since: float) -> None:
        """丢掉 since 之后再没被看到过的价格（判断"突然"用）。"""
        while self._points and self._points[0][1] < since:
            self._points.popleft()

    def clear(self) -> None:
        self._points.clear()

    def low(self) -> Optional[float]:
        return min(p[2] for p in self._points) if self._points else None

    def median(self, start: float, now: float) -> Optional[float]:
        """[start, now] 区间内按持续时间加权的中位价。"""
        if not self._points:
            return None
        points = list(self._points)
        segments: List[Tuple[float, float]] = []
        for i, (ts, _, price) in enumerate(points):
            seg_end = points[i + 1][0] if i + 1 < len(points) else now
            weight = seg_end - max(ts, start)
            if weight > 0:
                segments.append((price, weight))
        if not segments:
            return points[-1][2]
        segments.sort()
        half = sum(w for _, w in segments) / 2.0
        acc = 0.0
        for price, weight in segments:
            acc += weight
            if acc >= half - EPS:
                return price
        return segments[-1][0]


@dataclass
class Signal:
    """一次观察的评估结果。价格都是原始方向（未取负）的 0~1 概率。"""

    current: Optional[float] = None  # 用来判断的现价
    display: Optional[float] = None  # 网页显示概率
    extreme: Optional[float] = None  # 窗口内看到过的显示概率最低点（上涨规则）/ 最高点（下跌规则）
    move: Optional[float] = None  # 朝触发方向已经走了多少（0.20 = 20 点）
    normal: Optional[float] = None  # 常态价
    level: Optional[float] = None  # 现价相对常态价朝触发方向偏离了多少
    pending_for: Optional[float] = None  # 条件已持续满足多少秒；None = 现在不满足
    started: bool = False  # 这次观察刚开始满足条件
    cancelled: bool = False  # 这次观察条件消失了
    fired: bool = False
    gap: Optional[float] = None  # 距上一次观察隔了多少秒（只在超过 max_gap 时给出）


@dataclass
class _Pending:
    since: float
    low: float  # 条件成立那一刻锁定的基准（已按方向取负）
    normal: float


class Detector:
    def __init__(
        self,
        direction: str,
        threshold: float,
        window: float,
        confirm: float = 0.0,
        normal_window: float = 3600.0,
        normal_threshold: float = 0.0,
        max_gap: float = 30.0,
    ) -> None:
        if direction not in ("up", "down"):
            raise ValueError("direction 只能是 up 或 down")
        self._sign = 1.0 if direction == "up" else -1.0
        self.threshold = threshold
        self.window = window
        self.confirm = confirm
        self.normal_window = max(normal_window, window)
        self.normal_threshold = normal_threshold
        self.max_gap = max_gap
        self._fast = StepSeries()  # 只含程序运行期间实时看到的价格，用来判断"突然"
        self._normal = StepSeries()  # 另外包含启动时回填的历史，用来估计"常态价"
        self._pending: Optional[_Pending] = None
        self._last_ts: Optional[float] = None

    def backfill(self, points: Iterable[Tuple[float, float]]) -> None:
        """用历史价格预热"常态价"。不会影响"突然"的判断，所以不会对着启动前的行情触发。"""
        for ts, price in points:
            self._normal.add(ts, self._sign * price)

    def reset(self) -> None:
        """触发之后调用：以当前价位为新起点，同一段行情不会重复触发。"""
        self._fast.clear()
        self._pending = None

    def _meets(self, current: float, low: float, normal: float) -> bool:
        if current - low < self.threshold - EPS:
            return False
        return self.normal_threshold <= 0 or current - normal >= self.normal_threshold - EPS

    def observe(self, ts: float, current: Optional[float], display: Optional[float]) -> Signal:
        """喂入一次观察。

        current: 用来判断是否触发的现价（strict 模式是买一/卖一，display 模式是显示概率）
        display: 网页显示概率，用来积累基准
        """
        sign = self._sign
        signal = Signal(current=current, display=display)

        if self._last_ts is not None and ts - self._last_ts > self.max_gap:
            # 中断期间没法确认条件一直成立：正在确认的信号作废，下面按当前情况重新判断
            signal.gap = ts - self._last_ts
            signal.cancelled = self._pending is not None
            self._pending = None
        self._last_ts = ts

        if display is not None:
            self._fast.add(ts, sign * display)
            self._normal.add(ts, sign * display)
        self._fast.expire(ts - self.window)  # 超过 window 秒没再见到过的价格不能当基准
        self._normal.prune(ts - self.normal_window)

        low = self._fast.low()
        normal = self._normal.median(ts - self.normal_window, ts)
        if low is not None:
            signal.extreme = sign * low
        if normal is not None:
            signal.normal = sign * normal

        if current is None or low is None or normal is None:
            if self._pending is not None:
                signal.cancelled = True
                self._pending = None
            return signal

        cur = sign * current
        signal.move = cur - low
        signal.level = cur - normal

        if self._pending is not None and not self._meets(cur, self._pending.low, self._pending.normal):
            self._pending = None
            signal.cancelled = True
        if self._pending is None and self._meets(cur, low, normal):
            self._pending = _Pending(since=ts, low=low, normal=normal)
            signal.started = True
            signal.cancelled = False

        if self._pending is not None:
            pending = self._pending
            signal.pending_for = ts - pending.since
            signal.extreme = sign * pending.low
            signal.normal = sign * pending.normal
            signal.move = cur - pending.low
            signal.level = cur - pending.normal
            if signal.pending_for >= self.confirm - TIME_EPS:
                signal.fired = True
        return signal
