# 国家队宽基 ETF 盘中监测

## Docker Compose 部署（推荐）

在项目目录执行以下命令。默认访问 http://127.0.0.1:8765 。服务无登录保护，请保持本机绑定，勿直接开放至公网。

**已有实例运行时，请勿直接执行默认启动命令。** Compose 挂载 `./data:/app/data`，会沿用 SQLite 库及历史缓存。升级会自动为旧预警表补列，原记录的脉冲倍数为空。并行试用时请使用下方独立端口和目录的 `docker run` 示例，避免两个进程同时写入同一目录。

```sh
docker compose up -d --build
docker compose logs -f
# 按 Ctrl+C 退出日志跟踪。需要停止并删除容器时执行，宿主机数据保留
docker compose down
```

可在项目目录的 `.env` 中设置以下变量，然后重新执行启动命令。Compose 的 `MONITOR_PORT` 只改变宿主机映射，容器内仍监听 8765。刷新间隔单位为秒。

```dotenv
MONITOR_BIND_HOST=127.0.0.1
MONITOR_PORT=18765
MONITOR_INTERVAL=15
```

### 直接使用 Docker

```sh
docker build -t nt-etf-intraday-mvp:latest .
mkdir -p ./data-demo
docker run -d --name nt-etf-demo --stop-timeout 15 \
  -p 127.0.0.1:18765:8765 -e MONITOR_INTERVAL=15 \
  -v "$PWD/data-demo:/app/data" nt-etf-intraday-mvp:latest
curl http://127.0.0.1:18765/healthz
docker stop nt-etf-demo
docker rm nt-etf-demo
```

## 本地 Python

仅需 Python 标准库，建议 Python 3.10 以上。`python3 server.py` 默认打开浏览器，按 Ctrl+C 退出。命令行参数优先于环境变量。默认值为 `MONITOR_HOST=127.0.0.1`、`MONITOR_PORT=8765`、`MONITOR_INTERVAL=15`、`MONITOR_DATA_DIR=./data`。端口和间隔须为正整数。设置 `MONITOR_NO_BROWSER=1`、`true` 或 `yes` 可禁用自动打开，大小写不限。镜像内默认监听 `0.0.0.0` 并禁用浏览器。

```sh
python3 server.py --host 127.0.0.1 --port 8765 --interval 15 --no-browser
python3 -m unittest discover -s tests -v
```

首次打开后台并发取数，页面每 2 秒检查加载进度。前端无外部依赖，实时行情需要网络。点击宽基、表格行或预警切换图表，悬停查看累计额和窗口增量，二者均为亿元。状态灯显示实际覆盖数，横线代表缺失。重建基准与刷新均异步执行，刷新按钮冷却 3 秒。

## 异常告警弹窗

- 仅处理有更新时间且未过期的快照。首份有效快照只记录已有预警和脉冲，后续轮询提醒新增方向性预警，以及可参与判定、未滞后的指数或核心 ETF 的 5 分钟脉冲达到阈值（默认 2.5 倍）的情况。
- 同一标的同轮命中两类信号时合并显示。脉冲按标的类型、代码、交易日和行情的 5 分钟窗口去重，跨窗持续异常可再次提醒。弹窗最多保留最近 4 条，点击「查看分时」跳转到对应图表，按 Escape 全部关闭。
- 在「异动预警流水」中切换「弹窗：开 / 关」。默认开启，偏好保存在当前浏览器。关闭期间继续记录已见信号，重新开启不补发。盘后可点「测试弹窗」查看标明「模拟演练」的示例，不写入预警流水。

## 每日收盘总结

- 15:00 收盘后收到当日正式收盘行情时，自动按纯本地规则引擎生成当日收盘复盘并持久化至 `daily_summaries` 表（重启不丢失，收盘后冷启动若 12 只核心 ETF 满 48 柱亦会自动补算）。
- 总结涵盖：一句话定性结论与 4 项全天 KPI、早盘/午盘前/午后/尾盘四时段资金节奏拆解、六大宽基全天复盘与 48 柱脉冲峰值时刻、超额/脉冲个基 Top 3 与对照组参考、关键异动时间线，以及次日上交所 T+1 官方份额自动回填核验（一致 / 背离 / 中性参考）。
- 当日终版收盘总结首次生成时，顶栏「收盘总结」按钮亮起提示圆点，并在弹窗开启状态下于右上角弹出轻提醒；盘中点击按钮可随时查看「当前盘中预览」并一键复制或下载 Markdown 日报。

## 数据与时间

- 按北京时间及行情时间戳工作，无交易所节假日日历。市场阶段按工作日时钟估计，节假日以行情日期为准。盘前或周末可查看上个交易日。断流保留上次快照并提示，冷启动自动从 `data/monitor.db` 的 `closed_bars_5m` 表加载最近 24 个交易日已收完 5 分钟柱（首次升级时自动导入旧版 `data/history.json` 并重命名为 `history.json.migrated`）。免费接口可能限流、滞后或变更。
- 东财 5 分钟线按交易日排除当前行情日，只取最近最多 20 个拥有全部 48 槽的日期。首次取 1000 根，不足时补拉，随后每 5 分钟更新。基准显示全池最少有效天数。历史累计额与单柱额分别取中位数，指数基准是成分基准之和。
- 东财批量行情优先，腾讯补盘口及价格和成交额。IOPV 缺失时折溢价留空，方向分重分权重。IOPV 只能从服务首次运行后积累，无法从历史价格推算。午休映射到第 120 分钟，开盘第一分钟分母按 1 分钟计算。脉冲以实时累计减去完整柱之和，除以当窗已过比例对应的单柱基准。缺柱时留空。
- 在 config.py 调整标的及阈值，重启生效。2025 年报比例来自给定清单，单位为百分数，仅作背景。方向四项按 40/25/15/20 加权，价格项含区间位置、相对开盘强弱及逆势回拉或冲高回落。指数方向与折溢价用有效成交额加权。剪刀差为倍量比值。对照组不计入核心汇总和预警。同对象同类预警在 5 分钟内去重，持续异常可再触发。
- 上交所异步回查今天以前最近两期，按万份乘 10000 转份。变动乘昨收仅作粗估。份额是全市场申赎结果，二级成交无法验证持有人身份，信号仅供研究。
- `data/monitor.db` 使用 SQLite WAL，由 `db.MonitorStore` 统一管理已收完 5m 柱、基准、快照、预警、份额与收盘总结（磁盘全量留存，工作集按最近 24 个交易日加载）。无自动清理，长期运行需留意磁盘占用。

## HTTP

- `GET /healthz` 返回 HTTP 200 和 `{"status":"ok"}`，供 Docker 检查 HTTP 服务是否可用。该接口不刷新行情，行情时效请看快照的 `updated_at` 和 `stale`。
- GET /api/snapshot 返回行情、基准覆盖、来源健康、六组汇总、15 只明细、最近 30 条预警、可空的 t1_summary 及最近一期收盘总结元数据 `latest_summary`。
- GET /api/curve?target=index:CSI300 或 GET /api/curve?target=510300 返回 points，金额为元，折溢价为百分数。minute 为交易分钟，slot_mm 为所属窗口结束分钟。进行中窗口额外插入实时点，未来的真实值为 null。
- `GET /api/summaries` 返回最近 30 个交易日的收盘总结目录（日期、一句话结论、完整度及 T+1 复核状态）。
- `GET /api/summary` 支持 `?date=YYYY-MM-DD`、`?live=1`（实时盘中预览）、`?format=md`（返回纯 Markdown 日报）及 `?download=1`（附加下载文件名）。
- `POST /api/summary/generate` 收盘后重算并落库当日终版总结，盘中则返回不落库的实时预览总结。
- POST /api/refresh 和 POST /api/rebuild-baseline 异步返回 202，刷新冷却期间返回 429。
