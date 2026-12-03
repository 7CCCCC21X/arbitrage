# polytrigger

监控 Polymarket 上某个市场的概率，一旦出现「突然涨 / 跌了 N 个点」，就在币安 U 本位合约上自动开仓（做空或做多）。

仓库里自带的规则是：

> Polymarket 事件 [Will Predict.fun launch a token by…?](https://polymarket.com/zh/event/will-predictfun-launch-a-token-by)
> 的「2026年12月15日」和「2026年12月31日」两个子市场，**任意一个**的 YES 概率在 5 分钟内上涨 ≥ 20 个点
> → 在币安合约市价做空 `PREDICTUSDT`。

监控哪个市场、涨还是跌、多少个点、做空还是做多、做哪个币，都在 `config.yaml` 里改，可以同时配多条规则。

**默认是模拟模式**：只监控、打印「本应下什么单」，不会真的下单。确认没问题后再手动切到实盘。

---

## 快速开始

需要 Python 3.8 及以上（在 3.11 / 3.13 上测试过）。

```bash
pip install -r requirements.txt

python -m polytrigger check      # 检查配置，看一眼当前行情和触发线（只读，不下单）
python -m polytrigger run        # 开始监控（默认模拟模式，Ctrl+C 停止）
```

`check` 的输出大致是这样，能看到每个市场现在的概率、涨到多少会触发：

```
规则 predict-tge：300 秒内上涨 ≥ 20 点 → 做空 PREDICTUSDT 名义 100 USDT（2x）
    December 15, 2026 [Yes]  买一 27.0% 卖一 29.0% 显示概率 28.0% | 触发线 48.0%（300秒内最低 28.0% + 20 点），还差 21.0 点 | 常态价 28.0%
    December 31, 2026 [Yes]  买一 64.6% 卖一 66.1% 显示概率 65.3% | 触发线 85.3%（300秒内最低 65.3% + 20 点），还差 20.7 点 | 常态价 65.5%
```

### 切换到实盘

1. 在币安创建 API 密钥：只勾选「允许合约交易」，**不要开提现权限**，建议绑定运行机器的 IP 白名单。
2. 把 `.env.example` 复制成 `.env`，填入密钥（`.env` 已在 `.gitignore` 里，不会被提交）：
   ```
   BINANCE_API_KEY=你的key
   BINANCE_API_SECRET=你的secret
   ```
3. 打开 `config.yaml`，把 `orders` 里的 **`usdt`（开仓金额）和 `leverage`（杠杆）改成你自己要的数**
   ——仓库里的 `usdt: 100`、`leverage: 2` 只是占位的示例值；再把 `settings.dry_run` 改成 `false`。
4. 验证密钥和下单参数（发的是币安的「测试订单」，只校验、不成交）：
   ```bash
   python -m polytrigger check --test-order
   ```
5. 启动：`python -m polytrigger run`。启动时会把杠杆设置到币安账户，之后一直监控，触发时下单。

> 第一次实盘建议先用很小的金额跑通一次（见文末「验证情况」）。

---

## 什么才算「突然涨了 20 个点」

程序每秒查一次 Polymarket 的盘口。以自带规则（上涨 20 点）为例，**三个条件同时满足**才下单：

| | 条件 | 对应配置 | 为什么要有 |
|---|---|---|---|
| 1 | **突然**：现价比最近 5 分钟内看到过的最低显示概率高出 ≥ 20 点 | `points` `window_seconds` | 一小时慢慢涨 20 点不算「突然」 |
| 2 | **不是反弹**：现价还要比最近 1 小时的常态价（中位数）高出 ≥ 10 点 | `normal_points` `normal_seconds` | 薄盘口常被一笔单砸下去、几分钟后又拉回原位，只看条件 1 会把「拉回」当成暴涨 |
| 3 | **站得住**：以上条件持续满足 2 秒 | `confirm_seconds` | 过滤一闪而过的报价 |

条件 2 不是凭空加的：2026-11-21 01:32（UTC），12月15日这个市场被从 53% 砸到 32.5%，6 分钟内又回到 52.5%，
而同一时间 12月31日市场纹丝不动——那不是任何消息，只是盘口薄。没有条件 2，那次拉回就会触发一笔做空。
（这段真实行情已经做成了测试用例。）

**「现价」看的是什么**（`price_mode`）：

- `strict`（默认，稳健）：上涨规则看**买一价**，而且要求有至少 50 美元的挂单撑着（`min_depth_usd`）。
  也就是必须真的有人愿意按高价买入才算涨了；卖盘被小单扫光导致网页数字跳一下、或者有人挂个几美元的高价买单，都不算。
  代价是比网页显示的数字略保守：通常要网页显示的数字涨到 21～23 点左右才触发（取决于买卖价差）。
- `display`：直接用网页上显示的概率（价差 ≤ 10 美分取买卖中间价，否则取最新成交价）。更灵敏，但薄盘口容易误触发。

真有大消息（比如官宣发币）时，概率会在几秒到几十秒内跳几十个点、买盘立刻跟上，两种模式几乎同时触发；
区别只在于「假动作」时 `strict` 不会上当。

**行情中断时**（Polymarket 接口故障、电脑休眠）：

- 基准价只认「最近 `window_seconds` 秒内亲眼看到过」的价格。接口断了 1 分钟、恢复时已经涨了 20 点——照常触发（确实是 5 分钟内的事）；
  断了 10 分钟或者电脑休眠了一夜——旧价格作废，不会追着过期的行情下单。
- 程序启动时不会对「启动前已经发生」的涨跌做出反应。

---

## 配置（config.yaml）

`config.yaml` 里每一项都有中文注释，下面是完整清单。配置写错（拼错项名、缺项、数值不合理）会在启动时直接报错并指出位置，不会带着错误配置运行。

### 加一条自己的规则

每条规则 = **监控哪些市场** + **什么情况算触发** + **触发后下什么单**。在 `rules:` 下面再加一段即可，例如
「某市场 YES 概率 10 分钟内下跌 15 点 → 做多 BTC」：

```yaml
rules:
  - name: predict-tge
    # ……自带的那条规则……

  - name: my-rule
    markets:
      - url: https://polymarket.com/event/某个事件的链接
        match: ["子市场标题"]        # 事件只有一个市场时可以不写
        outcome: "Yes"               # 也可以是 "No"，或多选市场里的某个选项名
    trigger:
      direction: down                # down = 概率下跌时触发
      points: 15
      window_seconds: 600
    orders:
      - symbol: BTCUSDT
        side: long                   # long = 做多，short = 做空
        usdt: 200
        leverage: 3
```

不知道子市场标题怎么写，用 `python -m polytrigger markets <事件链接>` 列出来：

```
[交易中] "December 15, 2026"   Yes 28.0% / No 72.0%
[交易中] "December 31, 2026"   Yes 65.3% / No 34.7%
[交易中] "March 31, 2027"   Yes 88.8% / No 11.2%
...
```

### 规则里的每一项

| 配置项 | 默认 | 说明 |
|---|---|---|
| `name` | 必填 | 规则名，唯一；只能用字母、数字、`-` `_` `.` |
| `enabled` | `true` | `false` = 暂时停用 |
| `markets[].url` | 必填 | Polymarket 事件链接（带不带 `/zh` 都行），也可以是单个市场的链接 |
| `markets[].match` | 全部子市场 | 用子市场标题挑选要监控的；列出多个时**任意一个**满足条件就触发 |
| `markets[].outcome` | `"Yes"` | 监控哪个结果的概率 |
| `trigger.direction` | `up` | `up` 上涨触发 / `down` 下跌触发 |
| `trigger.points` | 必填 | 涨跌多少个点（1 点 = 1% 概率） |
| `trigger.window_seconds` | `300` | 必须在多少秒内完成这段涨跌才算「突然」 |
| `trigger.confirm_seconds` | `2` | 条件要持续多少秒才下单；`0` = 立刻 |
| `trigger.price_mode` | `strict` | `strict` / `display`，见上一节 |
| `trigger.normal_points` | `points` 的一半 | 现价要比常态价高（低）出多少点；`0` = 关闭这项过滤 |
| `trigger.normal_seconds` | `3600` | 常态价取最近多少秒的中位数 |
| `trigger.min_depth_usd` | `50` | `strict` 模式下，买（卖）价至少要有多少美元挂单支撑 |
| `orders[].symbol` | 必填 | 币安 U 本位合约代码，如 `PREDICTUSDT`、`BTCUSDT` |
| `orders[].side` | 必填 | `short` 做空 / `long` 做多 |
| `orders[].usdt` | 二选一 | 开仓名义价值（USDT）。数量 = `usdt` ÷ 现价，按合约最小步长向下取整；占用保证金 ≈ `usdt` ÷ 杠杆 |
| `orders[].quantity` | 二选一 | 直接指定币的数量 |
| `orders[].leverage` | 不改动 | 杠杆倍数，启动时设置到币安账户。`PREDICTUSDT` 目前是盘前合约，最高 5 倍（以币安实际显示为准） |
| `orders[].margin_type` | 不改动 | `isolated` 逐仓 / `crossed` 全仓 |
| `max_triggers` | `1` | 这条规则最多触发几次，用完就不再监控 |
| `cooldown_seconds` | `3600` | `max_triggers` 大于 1 时，两次触发至少间隔多少秒 |

一条规则可以写多笔 `orders`（比如同时做空 A、做多 B），会依次下单。

### 全局设置

| 配置项 | 默认 | 说明 |
|---|---|---|
| `settings.dry_run` | `true` | `true` 模拟 / `false` 实盘 |
| `settings.poll_interval` | `1.0` | 每隔多少秒查一次盘口（最小 0.2） |
| `settings.proxy` | 空 | 代理地址，如 `http://127.0.0.1:7890`，Polymarket 和币安都走它；留空则使用系统环境变量 `HTTPS_PROXY`。用 `socks5://` 代理需要另外 `pip install "requests[socks]"` |
| `settings.heartbeat_seconds` | `60` | 每隔多少秒打印一行当前状态；`0` = 不打印 |
| `settings.log_file` | `logs/bot.log` | 日志文件（自动按 10MB 滚动） |
| `settings.state_file` | `state.json` | 触发记录 |
| `settings.refresh_seconds` | `300` | 每隔多少秒确认一次市场是否已关闭 |
| `settings.max_data_gap_seconds` | `30` | 行情中断超过这么久，正在确认中的信号作废、重新确认 |
| `binance.testnet` | `false` | `true` = 使用币安合约模拟盘（`demo-fapi.binance.com`，需要模拟盘自己的密钥；模拟盘上不一定有你要的合约） |
| `binance.recv_window` | `5000` | 币安签名请求的有效时间（毫秒） |

API 密钥**只能**放在 `.env` 或环境变量里，写进 `config.yaml` 会被拒绝。

---

## 命令

```bash
python -m polytrigger run                 # 启动监控
python -m polytrigger run --dry-run       # 强制模拟模式（即使配置里是实盘）
python -m polytrigger check               # 检查配置、看当前行情和触发线；只读，不下单、不改账户设置
python -m polytrigger check --test-order  # 再向币安发测试订单，校验密钥和下单参数（不成交）
python -m polytrigger markets <事件链接>  # 列出某个事件下的子市场和当前概率
python -m polytrigger reset [规则名]      # 清除触发记录，让规则可以再次触发（不填规则名 = 全部）
```

都可以加 `-c 路径` 指定别的配置文件、`-v` 输出调试信息。

---

## 触发后具体会发生什么

1. 先把「这条规则已触发」写进 `state.json`，**然后**才下单。所以哪怕程序在下单途中崩溃、断电，重启后也不会再下一遍
   （会提示你上次结果未知，去币安确认持仓）。
2. 按 `orders` 逐笔下**市价单**。自动识别账户是单向持仓还是双向（对冲）持仓并带上正确的参数。
3. 网络出问题时的处理原则是**宁可不下，不能下两遍**：
   - 请求发出去却没收到回应时，先按自定义订单号向币安查这笔单在不在，确认不在才重发；
   - 查也查不清楚时不重发，直接报错让你去币安确认；
   - 一笔单最多折腾 15 秒，超过就放弃。
4. 规则达到 `max_triggers` 后不再监控；所有规则都用完，程序自己退出。

需要知道的几点：

- **只负责开仓。** 不会设置止损 / 止盈，也不会帮你平仓——开仓之后的事情需要你自己处理。
- **下单失败也算触发了一次**（比如保证金不足被币安拒绝）。信号已经过去，反复重试只会在更差的价位开仓。
  处理好问题后用 `reset` 重新启用规则。实盘模式启动时会预先检查密钥是否有效、合约是否存在、金额是否满足最小下单量、杠杆是否超限（有问题直接拒绝启动），余额不够时会给出提醒，尽量把问题挡在启动阶段。
- 模拟模式的触发记录只在内存里，不写 `state.json`，不占用实盘的触发次数。
- 12月15日的市场到期结算后会自动停止监控，程序继续盯剩下的市场，不用改配置。
- 实盘模式下每 30 秒会检查一次到币安的连接；连不上会在日志里告警（那时即使触发也下不了单）。

---

## 长期运行

这类行情可能要等很多天，建议放在不关机的机器或云服务器上跑：

```bash
# Linux / macOS：后台运行，输出看 logs/bot.log
nohup python -m polytrigger run > /dev/null 2>&1 &
tail -f logs/bot.log

# 或者用 tmux / screen 开一个会话直接跑
```

电脑休眠期间自然无法监控（醒来后程序会识别出休眠，不会误触发，但休眠时发生的行情就错过了）。

---

## 常见问题

**连不上 Polymarket 或币安？**
在 `settings.proxy` 里填代理地址。币安对部分国家 / 地区的 IP 直接拒绝访问（返回 HTTP 451），
程序会明确提示；这种情况需要把程序放到币安允许访问的地区运行。模拟模式下连不上币安也能照常监控，只是无法估算下单数量。

**触发过一次之后想重新启用？**
`python -m polytrigger reset predict-tge`，然后重新 `run`。

**想要更灵敏 / 更保守？**
更灵敏：`price_mode: display`、`confirm_seconds: 0`、调大 `window_seconds`、调小 `normal_points`。
更保守：调大 `confirm_seconds`、`min_depth_usd`，或调小 `window_seconds`。
改完用 `check` 看一眼触发线在哪。

**`check` 提示「这个市场眼下不可能触发」？**
当前概率加上 `points` 已经超过 100%（比如现在 90%，不可能再涨 20 点）。把 `points` 调小，或换一个市场。

**币安账户是统一账户（Portfolio Margin）？**
不支持，统一账户的合约下单走的是另一套接口。

---

## 验证情况与风险提示

- **Polymarket 部分**用真实接口验证过：市场解析、盘口、历史价格、长时间监控都是对着线上数据跑的。
- **币安部分没能对着真实的币安验证**：开发环境所在地区被币安拒绝访问（HTTP 451）。
  下单请求是按币安官方文档和官方 SDK 的格式实现的（签名与文档里的示例逐字节一致），
  并用一个按文档校验签名、时间戳、数量精度、最小名义价值、持仓模式的模拟币安做了完整测试，
  但「模拟的币安」不等于「真的币安」。**第一次实盘前请务必：**
  1. 运行 `python -m polytrigger check --test-order`，确认密钥、合约、下单参数被真实的币安接受；
  2. 先用很小的金额跑一次真实触发（例如临时加一条 `points` 很小的规则），确认能正常成交。
- 这是会自动用真金白银开仓的程序。预测市场的概率跳变不保证代币价格会按你预期的方向走；
  盘前合约波动大、流动性差，市价单可能有明显滑点。请只用你亏得起的金额，并自己负责止损和平仓。

## 开发

```bash
pip install -r requirements-dev.txt
python -m pytest
```

代码结构：

| 文件 | 作用 |
|---|---|
| `polytrigger/config.py` | 读取、校验 `config.yaml` |
| `polytrigger/polymarket.py` | Polymarket 行情（只用公开只读接口，不需要密钥） |
| `polytrigger/detector.py` | 触发判断（纯逻辑，不碰网络） |
| `polytrigger/binance.py` | 币安合约下单 |
| `polytrigger/state.py` | 触发记录（`state.json`） |
| `polytrigger/engine.py` | 主循环 |
| `polytrigger/cli.py` | 命令行 |
| `tests/` | 测试；`tests/fakes.py` 是假 Polymarket 和假币安，`tests/fixtures/` 是从线上抓的真实数据 |
