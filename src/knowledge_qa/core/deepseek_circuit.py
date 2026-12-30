"""每个应用一个 DeepSeek 熔断器。同步工作线程和异步智能体共用，锁内不做 I/O。"""

import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from email.utils import parsedate_to_datetime

import httpx

from .settings import Settings


class CircuitOpen(Exception):
    def __init__(self, retry_after: int, reason: str | None):
        self.retry_after = max(1, retry_after)
        if retry_after:
            cause = {
                "http_401": "请检查密钥",
                "http_402": "请检查账户余额",
                "http_403": "请检查访问权限",
            }.get(reason, "服务暂不可用")
            detail = f"DeepSeek 已熔断，{cause}，{retry_after} 秒后可再试。"
        else:
            detail = "DeepSeek 正在半开探测，请稍后再试。"
        super().__init__(detail)


def _retry_after(response: httpx.Response) -> float:
    """接受限流秒数和 HTTP 日期，只在解析绝对日期时使用系统时钟。"""
    raw = response.headers.get("Retry-After", "").strip()
    if not raw:
        return 0
    try:
        seconds = int(raw) if raw.isdecimal() else parsedate_to_datetime(raw).timestamp() - time.time()
        return min(3600, max(0, seconds))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


class DeepSeekCircuit:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic):
        self._limit = settings.deepseek_circuit_failures
        self._cooldown = settings.deepseek_circuit_cooldown
        self._target = settings.deepseek_circuit_successes
        self._clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._state = "closed"
        self._until = 0.0
        self._probe = False
        self._failures = self._successes = 0
        self._reason: str | None = None
        self._opened = self._blocked = self._failed = self._succeeded = 0

    def _refresh(self, now: float) -> None:
        if self._state == "open" and now >= self._until:
            self._state = "half_open"

    def _enter(self) -> int:
        with self._lock:
            now = self._clock()
            self._refresh(now)
            if self._state == "open" or self._probe:
                self._blocked += 1
                raise CircuitOpen(max(0, math.ceil(self._until - now)), self._reason)
            self._probe = self._state == "half_open"
            return self._generation

    def _finish(self, generation: int, outcome: str | None, *, immediate=False, delay=0.0) -> None:
        with self._lock:
            if outcome == "ok":
                self._succeeded += 1
            elif outcome is not None:
                self._failed += 1
            # 熔断前已发出的请求可能在恢复后才回来，不能让它们影响新一轮判断。
            if generation != self._generation:
                return
            self._probe = False
            if outcome is None:
                return
            if outcome == "ok":
                self._failures = 0
                if self._state == "half_open":
                    self._successes += 1
                    if self._successes < self._target:
                        return
                    self._generation += 1
                    self._state = "closed"
                    self._successes = 0
                self._reason = None
                return
            self._reason = outcome
            self._failures += 1
            if self._state == "half_open" or immediate or self._failures >= self._limit:
                self._generation += 1
                self._opened += 1
                self._state = "open"
                self._until = self._clock() + max(self._cooldown, delay)
                self._successes = 0

    @contextmanager
    def attempt(self) -> Iterator[int]:
        """只包住一次模型请求及其响应校验。取消或非上游异常只归还探测名额。"""
        generation = self._enter()
        outcome = None
        immediate = False
        delay = 0.0
        try:
            yield generation
            outcome = "ok"
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 402, 403, 408, 429) or 500 <= status < 600:
                outcome = f"http_{status}"
                if status in (429, 503):
                    delay = _retry_after(exc.response)
                immediate = status in (401, 402, 403) or delay > 0
            raise
        except (TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
            raise
        except httpx.RequestError:
            outcome = "transport"
            raise
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
            outcome = "invalid_response"
            raise
        finally:
            self._finish(generation, outcome, immediate=immediate, delay=delay)

    def can_retry(self, generation: int) -> bool:
        with self._lock:
            return self._state == "closed" and self._generation == generation

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            self._refresh(now)
            return {
                "state": self._state,
                "failure_threshold": self._limit,
                "cooldown_seconds": self._cooldown,
                "success_threshold": self._target,
                "consecutive_failures": self._failures,
                "probe_successes": self._successes,
                "probe_in_flight": self._probe,
                "retry_after_seconds": max(0, math.ceil(self._until - now)),
                "last_failure": self._reason,
                "opened_total": self._opened,
                "blocked_total": self._blocked,
                "failure_total": self._failed,
                "success_total": self._succeeded,
            }
