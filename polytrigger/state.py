"""记录每条规则触发过几次，重启后不会对同一条规则重复下单。

触发时先落盘"已触发、下单中"，再去下单，最后补上下单结果。这样即使程序在下单途中
崩溃，重启后也只会提示"上次结果未知"，而不会再下一遍。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

_KEEP_HISTORY = 50


class StateStore:
    def __init__(self, path: Optional[str]) -> None:
        """path=None 时只存在内存里（模拟模式用，不影响实盘的触发记录）。"""
        self.path = path
        self.data: Dict[str, Any] = {"version": 1, "rules": {}}
        if path and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
            except (OSError, ValueError) as exc:
                raise RuntimeError(
                    "状态文件 %s 损坏，无法判断哪些规则已经触发过。请检查后修复或删除该文件: %s" % (path, exc)
                )
            if not isinstance(loaded, dict) or not isinstance(loaded.get("rules"), dict):
                raise RuntimeError("状态文件 %s 格式不对，请检查后修复或删除该文件" % path)
            self.data = loaded

    def _rule(self, name: str) -> Dict[str, Any]:
        rule = self.data["rules"].setdefault(name, {})
        rule.setdefault("fired_count", 0)
        rule.setdefault("last_fired_at", None)
        rule.setdefault("history", [])
        return rule

    def fired_count(self, name: str) -> int:
        return int(self._rule(name)["fired_count"])

    def last_fired_at(self, name: str) -> Optional[float]:
        value = self._rule(name)["last_fired_at"]
        return float(value) if value is not None else None

    def unfinished(self, name: str) -> List[Dict[str, Any]]:
        """上次触发后没来得及写入下单结果的记录（说明程序在下单途中退出了）。"""
        return [h for h in self._rule(name)["history"] if h.get("status") == "pending"]

    def begin_fire(self, name: str, info: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
        rule = self._rule(name)
        now = time.time() if now is None else now
        entry = dict(info)
        entry.update({"status": "pending", "at": now, "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))})
        rule["fired_count"] = int(rule["fired_count"]) + 1
        rule["last_fired_at"] = now
        rule["history"].append(entry)
        del rule["history"][:-_KEEP_HISTORY]
        self.save()
        return entry

    def finish_fire(self, entry: Dict[str, Any], orders: List[Dict[str, Any]]) -> None:
        entry["orders"] = orders
        entry["status"] = "done"
        self.save()

    def mark_unknown(self, entry: Dict[str, Any]) -> None:
        """提醒过一次之后改标记，免得每次启动都重复提醒。"""
        entry["status"] = "unknown"
        self.save()

    def reset(self, name: Optional[str] = None) -> List[str]:
        """清除触发记录。返回被清除的规则名。"""
        if name is None:
            cleared = list(self.data["rules"].keys())
            self.data["rules"] = {}
        else:
            cleared = [name] if name in self.data["rules"] else []
            self.data["rules"].pop(name, None)
        self.save()
        return cleared

    def save(self) -> None:
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
