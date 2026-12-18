# CANoe IO 吞吐量自动化测试 —— CM SOME/IP over TCP

| 方向 | 发送端 | 接收端 | CANoe 节点脚本 | ECU 程序 |
|---|---|---|---|---|
| c2e | CANoe (Provider) | ECU | `capl/IO_TCP_Server_Auto.can` | `myClient <data_size> <timeout_ms>` |
| e2c | ECU | CANoe (Consumer) | `capl/IO_TCP_Client_Auto.can` | `myServer <delay_time> <chunk> <data_size> <timeout_ms>` |

## 用例表 `test_cases.csv`

每行是一个 Test Case ID，对应一个方向、一个数据大小和一个周期。可以直接用 Excel 编辑，保存时选 CSV UTF-8。

| 列 | 说明 | 示例 |
|---|---|---|
| `TestCaseID` | 用例 ID，不能重复；用在日志、报告和 ECU 参数文件里 | `VF05_ETS_003` |
| `Enable` | `1` 执行，`0` 跳过 | `1` |
| `Direction` | `c2e`（CANoe→ECU）或 `e2c`（ECU→CANoe） | `c2e` |
| `PayloadSize` | 数据大小，K/M 按 1024 计，最大 10MB | `1B` / `10KB` / `1MB` |
| `Cycle` | 发送周期 | `500us` / `100ms` / `1s` |
| `DurationS` | 发送时长（s）；留空时使用 `--duration` | `30` |
| `Description` | 说明，会显示在报告里 | |

预置了 24 条用例 `VF05_ETS_001`～`VF05_ETS_024`：001～012 是 c2e，013～024 是 e2c。每个方向按 1B / 10KB / 100KB / 1MB / 5MB / 10MB 排列，每种大小分别对应 500us 和 100ms 两个周期。**编号是按顺序生成的，请按正式测试规格的 ID 修改。** 要增加新的周期，直接加一行并给它一个新 ID。

## 一次性准备

1. **Python 依赖**：`pip install pywin32`（用于 CANoe COM）；同时启用 Windows 内置 OpenSSH 客户端。
2. **CANoe 配置**（`Ethernet_ApplicationObjects_0714-TCP.cfg`）：
   - 把节点 `TCP` 的 CAPL 换成 `capl/IO_TCP_Server_Auto.can`，CANoe 客户端节点的 CAPL 换成 `capl/IO_TCP_Client_Auto.can`。两个节点都保持 Active：它们按系统变量 `IOTest::Direction` 决定由谁工作，所以不用再手动切换。
   - 系统变量 `IOTest::*`：脚本启动时如果发现缺失，会通过 COM 自动创建；也可以先手动导入 `capl/IOTest.vsysvar`，再保存配置。
   - 不需要再手动修改 `kEventPayloadLength` / `cycle_time`，也不需要重新编译：大小和周期都由 Python 在运行时下发。
3. **ECU 侧**：脚本默认会把 `..\..\ECU_bin\myClient`、`myServer` 拷到 ECU 上的 `ECU_OPT_DIR`，然后 kill 掉 `neusomeipd` 并重新拉起（对应规格的 Pre-condition 6、9~11）。

## 运行

```powershell
python run_io_throughput.py --cfg "C:\NSR-Ltj\T04C0-Test\CANoe-SOC_Test\Ethernet_ApplicationObjects_0701\Ethernet_ApplicationObjects_0701\Ethernet_ApplicationObjects_0714-TCP.cfg"
```

常用参数：

| 参数 | 说明 |
|---|---|
| `--ids VF05_ETS_003,VF05_ETS_004` | 只执行指定的 ID（这时忽略 Enable 列） |
| `--cases other.csv` | 使用其他用例表 |
| `--duration 30` | 用例表里 DurationS 为空时使用的时长（s） |
| `--no-deploy` / `--skip-neusomeipd-restart` | 跳过拷贝程序 / 跳过重启 neusomeipd |
| `--enable-nodes TCP --disable-nodes UDP` | 对应规格里的 Block Active 操作（传空字符串表示不改） |
| `--dry-run` | 只列出用例和 ECU 命令，不连接 CANoe 或 ECU |

## 每个用例的自动化步骤

1. 通过 SSH 把本用例的 `CASE_ID / DIRECTION / PAYLOAD_SIZE / CYCLE_US / DURATION_MS` 写入 ECU 上的 `<ECU_OPT_DIR>/iotest_current_case.env`，同时以命令行参数和环境变量 `IOTEST_*` 传给 ECU 程序。
2. CANoe 启动 Measurement，写入 `IOTest::PayloadSize / CycleUs / DurationMs / Direction`，然后置 `Cmd=1`（打开端点，执行 Offer 或创建 Consumer）。
3. c2e：通过 SSH 启动 `myClient`，等待订阅完成（`--sub-wait`），再置 `Cmd=2` 开始周期发送，到时长后 CANoe 自动停止并输出 `>>> Throughput: xxx Gbps in xxx seconds`。
   e2c：先置 `Cmd=2` 开始统计，再通过 SSH 启动 `myServer`，程序结束后置 `Cmd=3` 输出结果。
4. 停止 Measurement，结束 ECU 进程，解析 ECU 输出 `receive/send pkt xxx in xxx milliseconds. throughput is xxx Gbps.`。
5. 两端都输出吞吐量即判 PASS（与规格的 Pass Criteria 一致）。

## 输出

`reports/<时间戳>/` 目录下：
- `report.html`：按方向分组的报告，包含理论负载、两端帧数和吞吐量、丢包率、判定结果
- `results.csv` / `results.json`
- `cases/<TestCaseID>_canoe_write.txt`、`cases/<TestCaseID>_ecu_<app>.txt`：每个用例的原始日志
- `run.log`

每跑完一个用例就刷新一次报告，中途中断也能保留已完成的结果。

## 需要按实际环境确认的配置（`run_io_throughput.py` 顶部）

- `NEUSOMEIPD_START_CMD`：规格截图在第 11 步之后被截断，目前推定为在 `ECU_PLATFORM_DIR` 下执行 `nohup ./bin/neusomeipd &`。
- `MYSERVER_ARGS`：`myServer` 参数 `delay_time` / `chunk` 的单位和含义。默认 `delay_time` = 周期（us），`chunk` = 1。
- `ECU_OPT_DIR` / `ECU_PLATFORM_DIR` / `ECU_ENV`：ECU 上的目录和环境变量，请以实际 ECU 为准。
