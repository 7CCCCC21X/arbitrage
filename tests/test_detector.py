"""触发判断的测试：什么算"突然涨了 20 个点"，什么不算。"""
import pytest

from polytrigger.detector import Detector, StepSeries

from .conftest import load_fixture


def make(direction="up", points=20, window=300, confirm=2, normal_points=10, normal_window=3600, max_gap=30):
    return Detector(
        direction=direction, threshold=points / 100.0, window=window, confirm=confirm,
        normal_window=normal_window, normal_threshold=normal_points / 100.0, max_gap=max_gap,
    )


def hold(det, start, seconds, price, current=None, step=1.0):
    """从 start 开始每 step 秒喂一次同样的价格，返回 (结束时间, 这段时间里的所有信号)。"""
    signals = []
    t = start
    while t < start + seconds - 1e-9:
        signals.append(det.observe(t, price if current is None else current, price))
        t += step
    return t, signals


def fired(signals):
    return any(s.fired for s in signals)


# ---------------------------------------------------------------- 该触发的情况


def test_sudden_jump_fires_after_confirm_seconds():
    det = make(confirm=2)
    t, calm = hold(det, 0, 60, 0.28)
    assert not fired(calm)

    first = det.observe(t, 0.50, 0.50)
    assert first.started and not first.fired
    assert first.extreme == pytest.approx(0.28) and first.move == pytest.approx(0.22)

    second = det.observe(t + 1, 0.50, 0.50)
    assert not second.fired and second.pending_for == pytest.approx(1.0)

    third = det.observe(t + 2, 0.50, 0.50)
    assert third.fired
    assert third.extreme == pytest.approx(0.28)  # 报告的是条件成立那一刻锁定的低点
    assert third.move == pytest.approx(0.22)


def test_exactly_twenty_points_counts():
    det = make(confirm=0)
    t, _ = hold(det, 0, 30, 0.28)
    assert det.observe(t, 0.48, 0.48).fired  # 0.48 - 0.28 在浮点数里略小于 0.20，不能因此漏掉


def test_nineteen_points_does_not_fire():
    det = make(confirm=0)
    t, _ = hold(det, 0, 30, 0.28)
    _, after = hold(det, t, 600, 0.47)
    assert not fired(after)


def test_confirm_zero_fires_on_first_observation():
    det = make(confirm=0)
    t, _ = hold(det, 0, 10, 0.28)
    signal = det.observe(t, 0.55, 0.55)
    assert signal.fired and signal.started


def test_climb_spread_over_several_polls_still_fires():
    det = make(confirm=0)
    t, _ = hold(det, 0, 60, 0.30)
    signals = [det.observe(t + i, 0.30 + 0.03 * (i + 1), 0.30 + 0.03 * (i + 1)) for i in range(8)]
    assert fired(signals)
    first = next(s for s in signals if s.fired)
    assert first.current == pytest.approx(0.51)  # 第 7 步 0.30 -> 0.51 才够 20 点


def test_down_direction_is_symmetric():
    det = make(direction="down", confirm=1)
    t, calm = hold(det, 0, 60, 0.70)
    assert not fired(calm)
    first = det.observe(t, 0.48, 0.48)
    assert first.started and not first.fired
    assert first.extreme == pytest.approx(0.70)  # 下跌规则报告的是窗口内最高点
    assert first.move == pytest.approx(0.22)
    assert det.observe(t + 1, 0.48, 0.48).fired


def test_down_rule_ignores_rises_and_up_rule_ignores_falls():
    down = make(direction="down", confirm=0)
    t, _ = hold(down, 0, 30, 0.30)
    assert not fired(hold(down, t, 30, 0.60)[1])

    up = make(direction="up", confirm=0)
    t, _ = hold(up, 0, 30, 0.60)
    assert not fired(hold(up, t, 30, 0.30)[1])


# ---------------------------------------------------------------- 不该触发的情况


def test_slow_drift_is_not_sudden():
    """700 秒里慢慢涨了 20 点：任何 300 秒窗口内都不到 20 点，不算突然。"""
    det = make(window=300, confirm=0)
    signals = []
    for i in range(701):
        price = 0.28 + 0.20 * i / 700
        signals.append(det.observe(float(i), price, price))
    assert not fired(signals)


def test_dump_and_recover_is_not_a_spike():
    """先被砸下去、几分钟后拉回原位：比低点"涨"了 22 点，但只是回到常态，不能触发。"""
    det = make(window=300, confirm=0, normal_points=10)
    t, _ = hold(det, 0, 1200, 0.53)
    t, _ = hold(det, t, 120, 0.30)
    _, after = hold(det, t, 300, 0.52)
    assert not fired(after)


def test_same_dump_and_recover_fires_without_the_normal_filter():
    """对照组：关掉常态价过滤，同样的行情就会误触发——这正是这项过滤存在的原因。"""
    det = make(window=300, confirm=0, normal_points=0)
    t, _ = hold(det, 0, 1200, 0.53)
    t, _ = hold(det, t, 120, 0.30)
    _, after = hold(det, t, 300, 0.52)
    assert fired(after)


def test_recovery_that_clearly_overshoots_normal_does_fire():
    det = make(window=300, confirm=0, normal_points=10)
    t, _ = hold(det, 0, 1200, 0.53)
    t, _ = hold(det, t, 120, 0.30)
    _, after = hold(det, t, 60, 0.64)  # 比低点高 34 点，也比常态价高 11 点
    assert fired(after)


def test_blip_shorter_than_confirm_is_cancelled():
    det = make(confirm=2)
    t, _ = hold(det, 0, 60, 0.28)
    assert det.observe(t, 0.50, 0.50).started
    back = det.observe(t + 1, 0.29, 0.29)
    assert back.cancelled and not back.fired
    _, after = hold(det, t + 2, 30, 0.29)
    assert not fired(after)


def test_losing_the_current_price_cancels_a_pending_signal():
    det = make(confirm=3)
    t, _ = hold(det, 0, 60, 0.28)
    assert det.observe(t, 0.50, 0.50).started
    gone = det.observe(t + 1, None, 0.50)  # 例如买盘突然被撤光
    assert gone.cancelled and not gone.fired
    again = det.observe(t + 2, 0.50, 0.50)
    assert again.started and not again.fired  # 确认时间重新计


def test_strict_mode_ignores_a_jump_in_display_price_alone():
    """卖盘被小单扫光：网页显示概率（最新成交价）跳了，但买一价没动，不触发。"""
    det = make(confirm=0)
    t, _ = hold(det, 0, 60, 0.28, current=0.26)
    _, swept = hold(det, t, 60, 0.55, current=0.26)
    assert not fired(swept)


def test_strict_mode_fires_once_bids_follow():
    det = make(confirm=0)
    t, _ = hold(det, 0, 60, 0.28, current=0.26)
    t, swept = hold(det, t, 5, 0.55, current=0.26)
    assert not fired(swept)
    signal = det.observe(t, 0.50, 0.55)  # 买盘跟上来了
    assert signal.fired and signal.extreme == pytest.approx(0.28)


# ---------------------------------------------------------------- 行情中断


def test_gap_shorter_than_window_keeps_baseline():
    """行情断了 2 分钟，回来时已经高了 22 点：28% 是 2 分钟前亲眼看到的，涨幅确实发生在 5 分钟之内。"""
    det = make(confirm=0, window=300, max_gap=30)
    t, _ = hold(det, 0, 60, 0.28)
    back = det.observe(t + 120, 0.50, 0.50)
    assert back.gap == pytest.approx(121) and back.fired
    assert back.extreme == pytest.approx(0.28)


def test_gap_longer_than_window_expires_baseline():
    """行情断了 6 分钟：28% 已经是 6 分钟前的事，不能说是"5 分钟内涨的"，不追。"""
    det = make(confirm=0, window=300, max_gap=30)
    t, _ = hold(det, 0, 60, 0.28)
    back = det.observe(t + 360, 0.50, 0.50)
    assert back.gap and not back.fired
    assert back.extreme == pytest.approx(0.50)  # 基准从现在的价格重新开始
    _, after = hold(det, t + 361, 600, 0.50)
    assert not fired(after)


def test_baseline_expires_window_seconds_after_it_was_last_seen():
    def run(later):
        det = make(confirm=0, window=300, max_gap=10_000)
        det.observe(0, 0.28, 0.28)
        det.observe(100, 0.28, 0.28)  # 28% 最后一次被看到是第 100 秒
        return det.observe(later, 0.50, 0.50).fired

    assert run(400) is True  # 正好 300 秒前见过：算
    assert run(401) is False  # 超过 300 秒：不算


def test_short_data_gap_changes_nothing():
    det = make(confirm=0, max_gap=30)
    t, _ = hold(det, 0, 60, 0.28)
    back = det.observe(t + 10, 0.50, 0.50)
    assert back.fired and back.gap is None


def test_gap_restarts_confirmation():
    """确认到一半行情断了：中断期间没法证明条件一直成立，恢复后重新确认。"""
    det = make(confirm=5, max_gap=30)
    t, _ = hold(det, 0, 600, 0.28)
    assert det.observe(t, 0.50, 0.50).started
    back = det.observe(t + 100, 0.50, 0.50)
    assert back.gap and back.started and not back.fired and back.pending_for == 0
    assert not det.observe(t + 103, 0.50, 0.50).fired
    assert det.observe(t + 105, 0.50, 0.50).fired


def test_gap_during_confirmation_with_price_back_down_cancels():
    det = make(confirm=5, max_gap=30)
    t, _ = hold(det, 0, 60, 0.28)
    assert det.observe(t, 0.50, 0.50).started
    back = det.observe(t + 100, 0.29, 0.29)
    assert back.cancelled and not back.started and not back.fired


# ---------------------------------------------------------------- 触发之后 / 启动回填


def test_reset_needs_a_fresh_move_to_fire_again():
    det = make(confirm=0)
    t, _ = hold(det, 0, 60, 0.28)
    assert det.observe(t, 0.50, 0.50).fired
    det.reset()
    t, after = hold(det, t + 1, 120, 0.50)
    assert not fired(after)  # 还是那段行情，不重复触发
    assert det.observe(t, 0.71, 0.71).fired  # 在新价位上再涨 21 点才算下一次


def test_backfill_never_triggers_on_moves_before_startup():
    """启动前一小时都在 28%，启动时已经是 50%：那是启动前的行情，不触发。"""
    det = make(confirm=0)
    det.backfill((-3600 + 60 * i, 0.28) for i in range(60))
    _, signals = hold(det, 0, 120, 0.50)
    assert not fired(signals)


def test_backfill_recognises_rebound_right_after_startup():
    """程序恰好在砸盘期间启动：靠回填的历史知道常态价是 53%，拉回时不触发。"""
    def run(with_backfill):
        det = make(confirm=0, normal_points=10)
        if with_backfill:
            det.backfill((-3600 + 60 * i, 0.53) for i in range(58))
        t, _ = hold(det, 0, 20, 0.30)
        return fired(hold(det, t, 120, 0.52)[1])

    assert run(with_backfill=True) is False
    assert run(with_backfill=False) is True  # 没有历史就认不出来


# ---------------------------------------------------------------- 真实行情回放


def replay(history, **kwargs):
    det = make(max_gap=3600, **kwargs)
    return [(p["t"], det.observe(float(p["t"]), p["p"], p["p"])) for p in history]


def test_real_glitch_on_2026_11_21_does_not_fire():
    """12月15日市场在 2026-11-21 01:32 UTC 被砸到 32.5%，6 分钟内拉回 52.5%（同期 12月31日市场没动）。"""
    history = load_fixture("history_dec15_glitch.json")["history"]
    prices = [p["p"] for p in history]
    assert min(prices) == pytest.approx(0.325) and max(prices) == pytest.approx(0.55)
    for window in (300, 900, 1800):
        assert not any(s.fired for _, s in replay(history, window=window, confirm=0, normal_points=10))


def test_real_glitch_would_fire_without_the_normal_filter():
    history = load_fixture("history_dec15_glitch.json")["history"]
    hits = [(t, s) for t, s in replay(history, window=900, confirm=0, normal_points=0) if s.fired]
    assert hits, "对照组：只看'比低点涨了 20 点'的话，这次拉回会被当成暴涨"
    assert hits[0][1].extreme == pytest.approx(0.325)


# ---------------------------------------------------------------- StepSeries


def test_step_series_median_is_weighted_by_time():
    series = StepSeries()
    series.add(0, 0.50)
    series.add(90, 0.30)  # 0.50 持续 90 秒，0.30 持续 10 秒
    assert series.median(0, 100) == pytest.approx(0.50)
    series.add(100, 0.70)
    assert series.median(0, 300) == pytest.approx(0.70)  # 之后 0.70 持续了 200 秒


def test_step_series_prune_keeps_price_in_effect_at_window_start():
    series = StepSeries()
    series.add(0, 0.20)
    series.add(100, 0.40)
    series.prune(150)
    assert series.low() == pytest.approx(0.40)  # 0.20 在 100 秒时就结束了
    series.prune(50)
    assert len(series) == 1

    other = StepSeries()
    other.add(0, 0.20)
    other.add(100, 0.40)
    other.prune(50)
    assert other.low() == pytest.approx(0.20)  # 50 秒那一刻价格还是 0.20，仍算在窗口里


def test_step_series_expire_goes_by_last_sighting():
    series = StepSeries()
    series.add(0, 0.20)
    series.add(50, 0.20)  # 0.20 最后一次被看到是第 50 秒
    series.add(100, 0.40)
    series.expire(50)
    assert series.low() == pytest.approx(0.20)
    series.expire(51)
    assert series.low() == pytest.approx(0.40)
    series.expire(1000)
    assert series.low() is None and len(series) == 0


def test_step_series_collapses_repeats():
    series = StepSeries()
    for t in range(1000):
        series.add(float(t), 0.33)
    assert len(series) == 1
    assert series.median(0, 1000) == pytest.approx(0.33)
    assert StepSeries().median(0, 10) is None and StepSeries().low() is None
