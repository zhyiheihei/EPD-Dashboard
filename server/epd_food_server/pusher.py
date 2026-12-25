"""推送编排：Top4 选择、跨进程文件锁、状态落盘、变更防抖。"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import protocol, render
from .ble import DeviceError, EpdSession
from .config import DRINK_CATEGORY, Config
from .db import Database
from .protocol import FoodRecord, ProtocolError, ScheduleRecord

log = logging.getLogger(__name__)

LOCK_WAIT_TIMEOUT = 90.0

# push-history.jsonl 保留的最近推送条数；journal 可能被冲掉，状态文件只存最后一次，
# 历史落盘在 state_dir 才能事后查「哪次失败、为什么失败」
PUSH_HISTORY_KEEP = 100

WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
# 跨天日程的回看窗口：CalDAV time-range 只返回与窗口有交集的事件，起点取
# now 会把几天前开始、现在仍在进行的日程整条漏掉。
SCHEDULE_LOOKBACK_DAYS = 60


@dataclass
class PushStatus:
    ok: bool | None = None
    reason: str = ""
    error: str | None = None
    stage: str | None = None  # 失败发生的阶段（begin/bitmap/commit/prepare 等）
    device: str | None = None
    items: list[str] = field(default_factory=list)
    device_status: dict | None = None  # 设备诊断状态块（boot 计数/复位原因等，v0x28+）
    started_at: str | None = None
    finished_at: str | None = None
    duration_s: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Pusher:
    def __init__(self, cfg: Config, db: Database):
        self._cfg = cfg
        self._db = db
        self._font = render.find_font(cfg.font_path)
        self._busy = asyncio.Lock()
        self._debounce_task: asyncio.Task | None = None
        self._in_progress = False
        self._pending_change = False
        self._last_device_status: dict | None = None  # 最近一次会话读到的设备诊断状态

    @property
    def in_progress(self) -> bool:
        return self._in_progress

    # ---------- 状态 ----------

    @property
    def _last_full_refresh_path(self) -> Path:
        return self._cfg.state_dir / "last-full-refresh.txt"

    def _daily_full_refresh_pending(self) -> bool:
        """今天的全刷尚未完成则 True（只读，不落盘）。

        更新逻辑（2026-10 重定义）：固件 v24 起不自动全刷，日期/倒计时更新、
        日程上屏、残影清理全部由服务端负责。每天 0 点的定时推送是当天首次
        推送，自然承担全刷；若 0 点推送失败或错过（服务停机），当天后续
        第一次成功推送补做全刷，保证日期不陈旧。落盘在推送成功之后进行。
        """
        today = datetime.now(timezone.utc).astimezone().date().isoformat()
        try:
            last = self._last_full_refresh_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return True
        except Exception as exc:
            log.warning("上次全刷日期读取失败: %s", exc)
            return True
        return last != today

    def _mark_daily_full_refresh_done(self) -> None:
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            today = datetime.now(timezone.utc).astimezone().date().isoformat()
            self._last_full_refresh_path.write_text(today, encoding="utf-8")
        except Exception as exc:
            log.warning("上次全刷日期写入失败: %s", exc)

    def _commit_flags(self, caps: protocol.CapsInfo, force_full: bool) -> int:
        """全刷与否由调用方在发起推送前决定（每日首推/日程变化），此处只翻标志。"""
        flags = protocol.COMMIT_DEFAULT
        if not self._cfg.commit_sleep:
            flags &= ~protocol.COMMIT_SLEEP_AFTER
        if not (caps.features & protocol.FEATURE_PARTIAL_REFRESH) or force_full:
            return flags
        return flags | protocol.COMMIT_PARTIAL

    # ---------- 传输失败后的自动重试（自愈） ----------

    @property
    def _retry_path(self) -> Path:
        return self._cfg.state_dir / "push-retry.json"

    @property
    def _legacy_paused_path(self) -> Path:
        return self._cfg.state_dir / "push-paused.json"

    @property
    def _failure_path(self) -> Path:
        return self._cfg.state_dir / "last-failure.json"

    @property
    def _last_success_path(self) -> Path:
        return self._cfg.state_dir / "last-success.json"

    def _read_retry(self) -> dict | None:
        try:
            return json.loads(self._retry_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("推送重试状态读取失败: %s", exc)
            return None
        return self._migrate_legacy_pause()

    def _migrate_legacy_pause(self) -> dict | None:
        """旧版「暂停等人工推送」状态 → 立即到点的重试记录（升级后自愈，不靠人）。"""
        try:
            legacy = json.loads(self._legacy_paused_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception as exc:
            log.warning("旧版推送暂停状态读取失败: %s", exc)
            return None
        retry = {
            "failures": 1,
            "at": legacy.get("at") or _iso_now(),
            "next_attempt_at": _iso_now(),
            "retry_after_s": 0.0,
            "reason": legacy.get("reason"),
            "error": legacy.get("error"),
            "stage": legacy.get("stage"),
            "device": legacy.get("device"),
        }
        log.info("检测到旧版推送暂停状态（%s），转为自动重试", legacy.get("error"))
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self._retry_path, retry)
            self._legacy_paused_path.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("旧版暂停状态迁移失败: %s", exc)
            return None
        return retry

    def _retry_delay(self, failures: int) -> float:
        base = max(1.0, self._cfg.retry_base_seconds)
        ceiling = max(base, self._cfg.retry_max_seconds)
        return min(ceiling, base * (2 ** max(0, failures - 1)))

    def _retry_due(self, retry: dict) -> bool:
        next_at = _parse_iso(retry.get("next_attempt_at"))
        return next_at is None or next_at <= datetime.now(timezone.utc).astimezone()

    def _schedule_retry(self, status: PushStatus) -> None:
        """传输失败 → 按指数退避排下一次自动重试，失败详情落盘供事后查。

        旧版是一次传输失败就永久暂停、等人工推送恢复；2026-10-12 一次连接
        超时因此静默了 15 天，这里改成自己退避重试。
        """
        previous = self._read_retry() or {}
        failures = int(previous.get("failures") or 0) + 1
        delay = self._retry_delay(failures)
        next_at = datetime.now(timezone.utc).astimezone() + timedelta(seconds=delay)
        payload = {
            "failures": failures,
            "at": _iso_now(),
            "next_attempt_at": next_at.isoformat(timespec="seconds"),
            "retry_after_s": round(delay, 1),
            "reason": status.reason,
            "error": status.error,
            "stage": status.stage,
            "device": status.device,
        }
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self._retry_path, payload)
            _atomic_write_json(self._failure_path, status.to_dict())
        except Exception as exc:
            log.warning("推送重试状态写入失败: %s", exc)
        log.error(
            "传输失败（stage=%s error=%s），第 %s 次失败，%ss 后自动重试",
            status.stage, status.error, failures, int(delay),
        )
        self._write_metrics()

    def _clear_retry(self, status: PushStatus | None = None) -> None:
        for path in (self._retry_path, self._failure_path, self._legacy_paused_path):
            try:
                path.unlink(missing_ok=True)
            except Exception as exc:
                log.warning("推送重试状态清理失败: %s", exc)
        if status is not None and status.ok:
            try:
                _atomic_write_json(
                    self._last_success_path,
                    {
                        "at": status.finished_at or _iso_now(),
                        "device": status.device,
                        "items": status.items,
                    },
                )
            except Exception as exc:
                log.warning("上次成功推送记录写入失败: %s", exc)
        self._write_metrics()

    # ---------- 设备重启检测（面板内容只在 RAM） ----------

    @property
    def _panel_state_path(self) -> Path:
        return self._cfg.state_dir / "panel-state.json"

    def recorded_boot_count(self) -> int | None:
        """上次成功推送时设备的 boot_count（重启检测的基准之一）。"""
        try:
            data = json.loads(self._panel_state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception as exc:
            log.warning("面板状态文件读取失败: %s", exc)
            return None
        value = data.get("boot_count")
        return int(value) if isinstance(value, int) else None

    def recorded_push_time(self) -> float | None:
        """上次成功推送的 Unix 时间（与 uptime 比对可发现重启）。"""
        try:
            data = json.loads(self._last_success_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception as exc:
            log.warning("上次成功推送记录读取失败: %s", exc)
            return None
        parsed = _parse_iso(data.get("at"))
        return parsed.timestamp() if parsed else None

    def _record_boot_count(self, device_status: dict | None) -> None:
        if not device_status or device_status.get("boot_count") is None:
            return
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            # 合并写：同一文件还存着 watch 的探测结果，不能整个覆盖掉
            current = {}
            try:
                current = json.loads(self._panel_state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
            current.update(
                {
                    "boot_count": int(device_status["boot_count"]),
                    "device": device_status.get("device"),
                    "at": _iso_now(),
                }
            )
            _atomic_write_json(self._panel_state_path, current)
        except Exception as exc:
            log.warning("面板状态文件写入失败: %s", exc)

    def record_device_probe(self, probe: dict) -> None:
        """记下定时探测到的设备状态，供状态接口与指标展示（也当健康检查）。"""
        payload = {"probe": {**probe, "at": _iso_now()}}
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            current = {}
            try:
                current = json.loads(self._panel_state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
            current.update(payload)
            _atomic_write_json(self._panel_state_path, current)
        except Exception as exc:
            log.warning("设备探测状态写入失败: %s", exc)
        self._write_metrics()

    def _device_probe(self) -> dict | None:
        try:
            data = json.loads(self._panel_state_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        probe = data.get("probe")
        return probe if isinstance(probe, dict) else None

    def _last_success_at(self) -> str | None:
        try:
            return json.loads(self._last_success_path.read_text(encoding="utf-8")).get("at")
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("上次成功推送记录读取失败: %s", exc)
        # 升级前没有 last-success.json：若旧状态是成功推送，就用它的时间
        try:
            status = json.loads(self._cfg.status_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return status.get("finished_at") if status.get("ok") is True else None

    def _write_metrics(self) -> None:
        """导出 Prometheus textfile 指标：停摆靠它告警，不再靠人发现面板陈旧。"""
        path = self._cfg.textfile_path
        if path is None:
            return
        last_success = _parse_iso(self._last_success_at())
        retry = self._read_retry()
        next_at = _parse_iso(retry.get("next_attempt_at")) if retry else None
        lines = [
            "# HELP epd_food_last_success_timestamp_seconds Unix time of the last successful panel push.",
            "# TYPE epd_food_last_success_timestamp_seconds gauge",
            f"epd_food_last_success_timestamp_seconds {last_success.timestamp() if last_success else 0.0:.0f}",
            "# HELP epd_food_push_failures Consecutive transfer failures waiting for retry.",
            "# TYPE epd_food_push_failures gauge",
            f"epd_food_push_failures {int(retry.get('failures') or 0) if retry else 0}",
            "# HELP epd_food_push_retry_pending 1 while automated pushes are in retry backoff.",
            "# TYPE epd_food_push_retry_pending gauge",
            f"epd_food_push_retry_pending {1 if retry else 0}",
            "# HELP epd_food_push_retry_timestamp_seconds Unix time of the next scheduled retry.",
            "# TYPE epd_food_push_retry_timestamp_seconds gauge",
            f"epd_food_push_retry_timestamp_seconds {next_at.timestamp() if next_at else 0.0:.0f}",
        ]
        # 设备状态（定时探测带来，兼作硬件健康检查）
        probe = self._device_probe() or {}
        probe_at = _parse_iso(probe.get("at"))
        lines += [
            "# HELP epd_food_probe_timestamp_seconds Unix time of the last device status probe.",
            "# TYPE epd_food_probe_timestamp_seconds gauge",
            f"epd_food_probe_timestamp_seconds {probe_at.timestamp() if probe_at else 0.0:.0f}",
            "# HELP epd_food_device_uptime_seconds Device uptime reported by the last probe.",
            "# TYPE epd_food_device_uptime_seconds gauge",
            f"epd_food_device_uptime_seconds {int(probe.get('uptime_s') or 0)}",
            "# HELP epd_food_device_boot_count Device boot counter from the last probe.",
            "# TYPE epd_food_device_boot_count gauge",
            f"epd_food_device_boot_count {int(probe.get('boot_count') or 0)}",
            "# HELP epd_food_device_connect_count Device BLE connection counter from the last probe.",
            "# TYPE epd_food_device_connect_count gauge",
            f"epd_food_device_connect_count {int(probe.get('connect_count') or 0)}",
        ]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except Exception as exc:
            log.warning("推送指标写入失败: %s", exc)

    def read_status(self) -> dict:
        """合并文件中的最近一次结果与内存中的进行中标记。"""
        status: dict = {}
        try:
            status = json.loads(self._cfg.status_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("推送状态文件读取失败: %s", exc)
        retry = self._read_retry()
        status["in_progress"] = self._in_progress
        status["retry"] = retry
        # 旧字段：客户端还在读 paused，语义已改成「待自动重试」
        status["paused"] = retry
        status["last_success"] = self._last_success_at()
        status["device_probe"] = self._device_probe()
        return status

    def _write_status(self, status: PushStatus, history: bool = True) -> None:
        try:
            self._cfg.status_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self._cfg.status_path, status.to_dict())
        except Exception as exc:
            log.warning("推送状态文件写入失败: %s", exc)
        if history:
            self._append_history(status)

    def _append_history(self, status: PushStatus) -> None:
        path = self._cfg.state_dir / "push-history.jsonl"
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(status.to_dict(), ensure_ascii=False) + "\n")
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > PUSH_HISTORY_KEEP:
                tmp = path.with_suffix(".tmp")
                tmp.write_text("\n".join(lines[-PUSH_HISTORY_KEEP:]) + "\n", encoding="utf-8")
                os.replace(tmp, path)
        except Exception as exc:
            log.warning("推送历史写入失败: %s", exc)

    # ---------- 防抖（serve 模式） ----------

    def request_change_push(self) -> bool:
        """数据变更后调用：防抖合并连续写入 + 节流限制推送频率。

        距上次成功推送不足 change_min_interval 秒则不推（墨水屏刷新寿命有限），
        变更会记为 pending，在 0 点定时推送或下次节流到期后的变更时一并上屏。
        """
        if not self._cfg.push_on_change:
            return False
        if self._recently_pushed():
            self._pending_change = True
            log.info("距上次推送不足 %s 分钟，变更留待下次推送", self._cfg.change_min_interval / 60)
            return False
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._debounce_task = asyncio.create_task(self._debounced_push(self._cfg.push_debounce))
        return True

    def _recently_pushed(self) -> bool:
        try:
            mtime = self._cfg.status_path.stat().st_mtime
        except OSError:
            return False
        ok = False
        try:
            ok = json.loads(self._cfg.status_path.read_text(encoding="utf-8")).get("ok") is True
        except Exception:
            pass
        return ok and (time.time() - mtime) < self._cfg.change_min_interval

    async def _debounced_push(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            if self._busy.locked():
                # 已有推送进行中：数据会在那次推送里带上（DB 已是最新），
                # 或留待下次变更触发，不排队白等锁
                log.info("推送进行中，防抖推送跳过（数据已含最新变更）")
                return
            log.info("数据变更防抖到期，自动推送")
            await self.push(reason="change")
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("变更推送失败")

    # ---------- 主流程 ----------

    async def push(self, reason: str, force_full: bool = False) -> PushStatus:
        """执行一次完整推送。API 与 0 点 timer 通过文件锁互斥。

        传输失败后按指数退避自动重试（reason=retry 的 15 分钟定时器负责），
        冷却期内的自动推送（timer/change/serve）让位给重试、不碰设备；
        reason=manual 不受退避限制，成功时清除重试状态。

        force_full=True 跳过每日全刷/日程变化判断强制全刷（服务启动时的
        serve 推送用）：面板 RAM 不随 MCU 复位保留，服务重启后首次推送
        必须全刷才能整个上屏。
        """
        if self._busy.locked():
            return PushStatus(ok=None, reason=reason, error="已有推送在进行中")
        retry = self._read_retry()
        if reason != "manual":
            if reason == "retry" and retry is None:
                log.debug("没有待重试的推送失败，跳过自动重试")
                return PushStatus(ok=None, reason=reason, error="没有待重试的推送失败")
            if retry is not None and not self._retry_due(retry):
                deferred = PushStatus(
                    ok=None,
                    reason=reason,
                    error=(
                        f"等待自动重试（{retry.get('next_attempt_at')}，已失败 "
                        f"{retry.get('failures')} 次: {retry.get('error')}）"
                    ),
                    stage=retry.get("stage"),
                )
                log.info("%s 推送让位于自动重试：%s", reason, deferred.error)
                if reason != "retry":
                    self._write_status(deferred, history=False)
                return deferred
        self._write_metrics()
        async with self._busy:
            status = await asyncio.to_thread(self._push_blocking, reason, force_full)
        if status.ok:
            self._clear_retry(status)
        elif status.ok is False and status.stage not in (None, "prepare", "lock"):
            # 只有传输链路（扫描/连接/协议事务）失败才退避重试；数据库/渲染等
            # 准备阶段错误不代表设备不可达，不阻断后续自动推送
            self._schedule_retry(status)
        else:
            self._write_metrics()
        return status

    def _device_rebooted_since_last_push(self, device_status: dict | None) -> bool:
        """设备在上次成功推送之后是否重启过（面板 RAM 因此为空）。"""
        if not device_status:
            return False
        previous_boot = self.recorded_boot_count()
        boot = device_status.get("boot_count")
        if previous_boot is not None and boot is not None and int(boot) < int(previous_boot):
            return True
        uptime = device_status.get("uptime_s")
        last = self.recorded_push_time()
        if uptime is None or last is None:
            return False
        # 设备上电时长比「距上次推送的间隔」短 → 中途重启过；30s 容时钟抖动
        return (time.time() - last) - float(uptime) > 30

    def _push_blocking(self, reason: str, force_full: bool = False) -> PushStatus:
        self._in_progress = True
        started = time.monotonic()
        status = PushStatus(reason=reason, started_at=_iso_now())
        lock_fd = self._acquire_lock()
        if lock_fd is None:
            status.error = f"等待推送锁超时（{LOCK_WAIT_TIMEOUT:.0f}s）"
            status.stage = "lock"
            status.finished_at = _iso_now()
            status.duration_s = round(time.monotonic() - started, 1)
            self._write_status(status)
            self._in_progress = False
            return status
        try:
            rows = self._db.top_for_display(limit=protocol.MAX_FOODS)
            status.items = [row["name"] for row in rows]
            records, bitmaps = self._build_entries(rows)
            schedules, schedule_bitmaps = self._fetch_schedules()
            # 全刷决策在尝试前定死：失败重试沿用同一决策，成功后才落盘指纹，
            # 否则失败过的日程变化/每日全刷会被静默跳过
            schedule_changed = self._schedules_fingerprint_changed(schedule_bitmaps)
            need_full = force_full or self._daily_full_refresh_pending() or schedule_changed
            if force_full:
                log.info("全刷由调用方强制（%s 推送），本次上屏完整内容", reason)
            elif schedule_changed:
                log.info("日程内容变化，本次全刷上屏")
            elif need_full:
                log.info("今日全刷尚未完成，本次全刷更新日期/倒计时与日程")
            attempts = 1 + max(0, self._cfg.push_retries)
            last_error: Exception | None = None
            for attempt in range(1, attempts + 1):
                try:
                    status.device, status.device_status = self._run_session(
                        records, bitmaps, schedules, schedule_bitmaps, need_full
                    )
                    status.ok = True
                    # 面板内容已落屏：记下这只设备当前的 boot_count，
                    # watch 定时探测靠它发现「设备重启过、面板是空的」
                    self._record_boot_count(status.device_status)
                    last_error = None
                    break
                except (DeviceError, ProtocolError) as exc:
                    last_error = exc
                    status.device_status = self._last_device_status
                    log.warning("第 %s/%s 次推送失败: %s", attempt, attempts, exc)
                    if attempt < attempts:
                        time.sleep(self._cfg.retry_backoff * attempt)
            if last_error is not None:
                status.ok = False
                status.error = str(last_error)
                status.stage = getattr(last_error, "stage", None)
                log.error(
                    "推送最终失败（共 %s 次尝试，device=%s stage=%s）: %s",
                    attempts, status.device, status.stage, status.error,
                )
            else:
                if need_full:
                    self._mark_daily_full_refresh_done()
                self._save_schedules_fingerprint(schedule_bitmaps)
        except Exception as exc:  # DB/渲染等非 BLE 错误
            log.exception("推送准备阶段失败")
            status.ok = False
            status.error = str(exc)
            status.stage = "prepare"
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)  # os.open 返回 int fd
            self._settle()
            status.duration_s = round(time.monotonic() - started, 1)
            status.finished_at = _iso_now()
            self._in_progress = False
            self._write_status(status)
        return status

    def _acquire_lock(self):
        """flock 非阻塞重试，直至超时；返回持锁 fd 或 None。"""
        self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_WAIT_TIMEOUT
        while True:
            fd = os.open(self._cfg.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                os.close(fd)
                if time.monotonic() >= deadline:
                    return None
                time.sleep(1.0)

    def _settle(self, seconds: float | None = None) -> None:
        """COMMIT OK 在物理刷新前发出，留出屏幕刷新时间再释放锁。"""
        seconds = self._cfg.settle_seconds if seconds is None else seconds
        if seconds > 0:
            time.sleep(seconds)

    def _build_entries(self, rows: list[dict]) -> tuple[list[FoodRecord], list[bytes]]:
        zone = ZoneInfo(self._cfg.timezone)
        records: list[FoodRecord] = []
        bitmaps: list[bytes] = []
        for index, row in enumerate(rows):
            expiry_local = datetime.combine(row["expiry_date"], dtime(23, 59, 59), tzinfo=zone)
            records.append(
                FoodRecord(
                    slot=index,
                    type=protocol.FOOD_TYPE_DRINK
                    if row["category"] == DRINK_CATEGORY
                    else protocol.FOOD_TYPE_FOOD,
                    expiry_utc=int(expiry_local.timestamp()),
                )
            )
            bitmaps.append(
                render.render_text_1bit(
                    row["name"],
                    protocol.FOOD_BITMAP_WIDTH,
                    protocol.FOOD_BITMAP_HEIGHT,
                    self._font,
                )
            )
        return records, bitmaps

    # ---------- 日程栏（CalDAV 只读） ----------

    @property
    def _schedule_cache_path(self) -> Path:
        return self._cfg.state_dir / "schedules-cache.json"

    def _save_schedule_cache(
        self,
        schedules: list[ScheduleRecord],
        bitmaps: list[bytes],
        ends: list[int] | None = None,
    ) -> None:
        """成功拉取后落盘，供下次拉取失败时沿用（避免食品变更推送擦掉日程栏）。"""
        ends = ends or []
        payload = [
            {
                "start_utc": s.start_utc,
                "end_utc": ends[index] if index < len(ends) else s.start_utc,
                "bitmap": bitmap.hex(),
            }
            for index, (s, bitmap) in enumerate(zip(schedules, bitmaps))
        ]
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(self._schedule_cache_path, {"schedules": payload})
        except Exception as exc:
            log.warning("日程缓存写入失败: %s", exc)

    def _load_schedule_cache(self) -> tuple[list[ScheduleRecord], list[bytes]]:
        try:
            data = json.loads(self._schedule_cache_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], []
        except Exception as exc:
            log.warning("日程缓存读取失败: %s", exc)
            return [], []
        schedules: list[ScheduleRecord] = []
        bitmaps: list[bytes] = []
        now = int(time.time())
        try:
            for item in data.get("schedules", []):
                # 拉取失败沿用缓存，但过期条目（已结束）不再上屏
                if int(item.get("end_utc", item["start_utc"])) < now:
                    continue
                schedules.append(
                    ScheduleRecord(
                        slot=len(schedules),
                        start_utc=int(item["start_utc"]),
                        end_utc=int(item.get("end_utc", item["start_utc"])),
                    )
                )
                bitmaps.append(bytes.fromhex(item["bitmap"]))
        except Exception as exc:
            log.warning("日程缓存格式异常，忽略: %s", exc)
            return [], []
        return schedules, bitmaps

    def _fetch_schedules(
        self,
    ) -> tuple[list[protocol.ScheduleRecord], list[bytes]]:
        """拉取 CalDAV 日程并渲染标题位图（槽 0x00–0x02，320×20）。

        展示策略是「最近 N 条」而非「最近 N 天内」：拉取窗口向前回看
        SCHEDULE_LOOKBACK_DAYS（跨天日程可能几天前已开始）、向后放到
        schedule_horizon_days 兜底，按开始时间排序取最近的几条，
        数月后的长期日程同样能上屏。
        拉取或解析失败降级沿用上次成功的日程（state_dir 缓存），
        没有缓存才退化为无日程——避免食品变更推送恰好赶上网络抖动
        时把屏幕上的日程栏擦掉。
        未配置 CalDAV 也返回空。
        """
        if not self._cfg.caldav_enabled:
            return [], []
        from .caldav import CalDavClient, CalDavConfig

        zone = ZoneInfo(self._cfg.timezone)
        now = datetime.now(timezone.utc)
        # 回看窗口：跨天日程可能几天前就开始了，CalDAV 的 time-range 只看
        # 与窗口有交集的事件，起点取 now 会把这些进行中的日程整条漏掉。
        window_start = now - timedelta(days=SCHEDULE_LOOKBACK_DAYS)
        window_end = now + timedelta(days=self._cfg.schedule_horizon_days)
        try:
            client = CalDavClient(
                CalDavConfig(
                    url=self._cfg.caldav_url,
                    user=self._cfg.caldav_user,
                    password=self._cfg.caldav_password,
                    calendar=self._cfg.caldav_calendar,
                )
            )
            events = client.fetch_events(window_start, window_end, zone)
            # 只上面向未来的日程：已结束的不显示（进行中的仍算，按结束时间判断）
            upcoming = [e for e in events if (e.end_utc or e.start_utc) >= now]
            upcoming.sort(key=lambda e: e.start_utc)
        except Exception as exc:
            cached = self._load_schedule_cache()
            if cached:
                log.warning("CalDAV 日程拉取失败，沿用上次日程: %s", exc)
                return cached
            log.warning("CalDAV 日程拉取失败，本次推送无日程: %s", exc)
            return [], []

        schedules: list[protocol.ScheduleRecord] = []
        bitmaps: list[bytes] = []
        ends: list[int] = []
        for index, event in enumerate(upcoming[: protocol.MAX_SCHEDULES]):
            ends.append(int((event.end_utc or event.start_utc).timestamp()))
            schedules.append(
                protocol.ScheduleRecord(
                    slot=index,
                    start_utc=int(event.start_utc.timestamp()),
                    end_utc=ends[-1],
                )
            )
            # 标题带上开始时间（如 “周五 周会”），纯标题无法区分远近日程
            local_start = event.start_utc.astimezone(zone)
            label = f"{WEEKDAY_CN[local_start.weekday()]} {event.summary}"
            bitmaps.append(
                render.render_text_1bit(
                    label,
                    protocol.SCHEDULE_BITMAP_WIDTH,
                    protocol.SCHEDULE_BITMAP_HEIGHT,
                    self._font,
                )
            )
        self._save_schedule_cache(schedules, bitmaps, ends)
        return schedules, bitmaps

    def _schedules_fingerprint_path(self) -> Path:
        return self._cfg.state_dir / "last-schedules.txt"

    def _schedules_fingerprint(self, bitmaps: list[bytes]) -> str:
        return hashlib.sha256(b"".join(bitmaps)).hexdigest()[:16]

    def _schedules_fingerprint_changed(self, bitmaps: list[bytes]) -> bool:
        """日程位图指纹与上次不同返回 True（日程变化需要全刷才能上屏）。

        只读不落盘：指纹在推送成功后才由 _save_schedules_fingerprint 写入，
        推送失败时下次推送仍能检测到变化并重试全刷。
        """
        fingerprint = self._schedules_fingerprint(bitmaps)
        try:
            last = self._schedules_fingerprint_path().read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return True
        except Exception as exc:
            log.warning("日程指纹读取失败: %s", exc)
            return True
        return last != fingerprint

    def _save_schedules_fingerprint(self, bitmaps: list[bytes]) -> None:
        try:
            self._cfg.state_dir.mkdir(parents=True, exist_ok=True)
            self._schedules_fingerprint_path().write_text(
                self._schedules_fingerprint(bitmaps), encoding="utf-8"
            )
        except Exception as exc:
            log.warning("日程指纹写入失败: %s", exc)

    def _run_session(
        self,
        foods: list[FoodRecord],
        bitmaps: list[bytes],
        schedules: list[ScheduleRecord],
        schedule_bitmaps: list[bytes],
        force_full_refresh: bool,
    ) -> str:
        zone = ZoneInfo(self._cfg.timezone)
        now_utc = int(time.time())
        tz_minutes = int(datetime.now(zone).utcoffset().total_seconds() // 60)

        async def run() -> tuple[str, dict | None]:
            nonlocal force_full_refresh
            async with EpdSession(self._cfg) as session:
                caps = await session.handshake()
                # MTU 协商后再读诊断状态块（v28 设备 16B 应答帧在默认 23B
                # MTU 下会被截断）
                self._last_device_status = await session.read_device_status()
                if not force_full_refresh and self._device_rebooted_since_last_push(self._last_device_status):
                    # 面板内容只在设备 RAM 里：重启（含 OTA）后局部刷新等于把空 RAM
                    # 写进窗口，屏幕上就是一块黑。这里补上全刷
                    log.info("设备重启过，本次强制全刷（面板 RAM 已清空）")
                    force_full_refresh = True
                if caps.max_foods < len(foods):
                    log.warning("设备食品上限 %s 少于待发送 %s 条", caps.max_foods, len(foods))
                # 截断必须成对：schedules 与 bitmaps 数量不等会让整次推送在准备阶段就报错
                schedule_limit = min(len(schedules), protocol.MAX_SCHEDULES, caps.max_schedules)
                if schedule_limit < len(schedules):
                    log.warning("设备日程上限 %s 少于待发送 %s 条", caps.max_schedules, len(schedules))
                flags = self._commit_flags(caps, force_full_refresh)
                log.info(
                    "本次推送：%s（device=%s）",
                    "全刷" if not (flags & protocol.COMMIT_PARTIAL) else "局部刷新",
                    session.device_name,
                )
                await session.push_foods(
                    foods[: caps.max_foods],
                    bitmaps[: caps.max_foods],
                    now_utc,
                    tz_minutes,
                    schedules=schedules[:schedule_limit],
                    schedule_bitmaps=schedule_bitmaps[:schedule_limit],
                    commit_flags=flags,
                )
                device = session.device_name or "unknown"
                device_status = session.device_status
            # COMMIT OK 已到达，事务一结束就断开 BLE 链路；屏幕物理刷新
            # 由设备自己走完，不需要保持连接（无任务时不占用设备）
            log.info("推送事务完成，已断开 %s", device)
            # 局部刷新仅刷新 ~1-2s，无需等全刷的 16s
            self._settle(3.0 if flags & protocol.COMMIT_PARTIAL else None)
            return device, device_status

        return asyncio.run(run())
