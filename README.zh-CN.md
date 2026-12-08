# plcgate

**给 AI Agent 和工业 Modbus 设备之间加一道闸门。**

[开源协议 MIT](LICENSE) · 运行时零依赖 · Python 3.10+ · 224 个测试，85% 行覆盖率

大模型能直接写 PLC 这件事，真正难的从来不是"能不能写"，而是三件事：它能碰哪些点位、在什么条件下才能碰、上一次写是谁批准的。plcgate 就是回答这三个问题的那一层。它支持 Modbus TCP 和 RTU，对外提供 9 个 MCP 工具，写入必须过工程师写的策略，危险操作要二次确认，全过程进哈希链审计日志。

仓库里还带了两个能让人信它的工具：一个能注入故障的 PLC 仿真器，一个 18 项的 Modbus 一致性测试。

```console
$ plcgate demo
[2/9] conformance over TCP
      18 passed, 0 failed, 0 skipped in 0.029s
[5/9] start the pump while the valve is closed
      REFUSED (interlock_failed): valve_open is False, expected equals True:
      open the discharge valve before starting the pump
[6/9] open the valve: confirmation required, then executed
      valve_open = True (was False) [coil[1] raw [1]] verified
done: 18/18 conformance checks, 149 Modbus requests, 6 audit entries, 0 failure(s)
```

这段输出不是截图，是 `plcgate demo` 当场跑出来的：真的在临时端口起 Modbus TCP 服务，真的用 socket 跑完一致性测试，再把 MCP 桥走一遍联锁拒绝、二次确认写入、审计校验。完整输出见 [docs/demo-output.txt](docs/demo-output.txt)。

## 为什么做这个

把 Modbus 寄存器暴露成大模型工具的项目不少，但很少有人回答下一个问题：**谁来拦住它。**

Modbus 协议本身没有认证、没有权限、没有审计。一个把 `write_register` 直接映射到 FC06 的 MCP 服务，等于给现场装了一个带聊天框的遥控器。plcgate 补的就是这一层：

| 风险 | 处理方式 |
| --- | --- |
| Agent 写错点位 | 写入按点名白名单放行，没写进白名单的一律拒绝 |
| Agent 写危险值 | 每个点位的上下限、枚举值，在编码前就校验 |
| 阀门没开就启泵 | 联锁读取实时点位，读不到也按不满足处理 |
| 一秒钟写十次 | 按点位做滑动窗口限流 |
| 写得像模像样但是错的 | 两阶段确认，工具返回短时令牌，必须由人批准 |
| 事后没人知道发生了什么 | 允许和拒绝都进 SHA-256 哈希链审计日志 |
| 想把日志改了 | `plcgate audit verify` 报出第一个被改的条目 |

## 里面有什么

| 模块 | 作用 |
| --- | --- |
| Modbus 协议栈 | MBAP 与 RTU 成帧，FC 01/02/03/04/05/06/15/16，正确的异常码，处理 TCP 粘包与流水线，CRC-16，RTU over TCP，可选真实串口 |
| 策略引擎 | 白名单/黑名单通配符、数值上下限、联锁、限流、按单元和区限定、三种模式（enforce、dry-run、monitor） |
| 两阶段确认 | HMAC 令牌绑定设备、点位、数值、操作者和过期时间 |
| 审计日志 | JSON Lines 哈希链，重启后接着记，支持篡改检测 |
| 仿真器 | 多单元 Modbus TCP/RTU 服务端、寄存器映射、信号波形、可复现的故障注入 |
| 一致性测试 | 18 项协议检查，可打仿真器也可打真机，输出 JSON 报告给 CI |
| MCP 桥 | 9 个工具、4 类资源、stdio JSON-RPC，不依赖第三方 SDK |
| 命令行 | `serve`、`mcp`、`read`、`write`、`scan`、`conformance`、`tags`、`audit`、`lockout`、`doctor`、`demo` |

运行时零依赖是刻意的。工业现场的网络经常不能上外网，一台装了 CPython 的笔记本拷一个目录就能跑，这比什么架构都实在。

## 安装

Python 3.10 以上，不需要别的：

```bash
git clone https://github.com/249384428-cpu/plcgate.git
cd plcgate
python -m venv .venv
.venv/Scripts/python -m pip install -e .        # Windows
# .venv/bin/python -m pip install -e .          # Linux / macOS
```

可选依赖：

```bash
pip install -e ".[serial]"   # 真实 RS-485 适配器，需要 pyserial
pip install -e ".[yaml]"     # 用 YAML 写寄存器映射
pip install -e ".[dev]"      # pytest、coverage、ruff
```

## 五分钟跑起来

终端一，在本机起一个水厂：

```bash
plcgate serve --config examples/water_plant.json --port 15020 \
              --dynamics --faults examples/faults.json
```

终端二，把 MCP 桥挡在前面：

```bash
plcgate mcp --config examples/water_plant.json \
            --target tcp://127.0.0.1:15020 \
            --policy examples/water_plant.policy.json \
            --audit audit.jsonl \
            --lockout-file lockout.flag
```

没有硬件也能玩，寄存器直接放在桥的进程里：

```bash
plcgate mcp --config examples/water_plant.json --simulate --dynamics \
            --policy examples/water_plant.policy.json --audit audit.jsonl
```

接 Claude Desktop、DSH 或别的 MCP 客户端的配置见 [docs/mcp-setup.md](docs/mcp-setup.md)。

## 策略长什么样

```json
{
  "mode": "enforce",
  "lockout_file": "lockout.flag",
  "devices": {
    "water-plant": {
      "units": [1, 2],
      "read": { "areas": ["coil", "discrete", "holding", "input"], "max_count": 125 },
      "write": {
        "allow": ["pump1_run", "inlet_valve", "level_setpoint", "dose_setpoint"],
        "deny": ["*_reset"],
        "require_confirm": true,
        "rate_limit": { "count": 5, "per_seconds": 30 },
        "limits": {
          "level_setpoint": { "min": 0.5, "max": 6.0 },
          "dose_mode": { "values": [0, 1, 2] }
        }
      },
      "interlocks": [
        { "writing": ["pump1_run"], "require_tag": "inlet_valve",
          "op": "equals", "value": true,
          "message": "open the inlet valve before starting a pump" }
      ]
    }
  }
}
```

每次写入都按固定顺序检查，撞到第一条不满足就停，拒绝结果里带着是哪一条没过，Agent 能解释原因，不会闷头重试。

## 审计

```console
$ plcgate audit verify --path audit.jsonl
6 entries verified
$ plcgate audit verify --path tampered.jsonl
entry 4: hash mismatch, content changed
```

每行包含 `seq`、`ts`、`prev_hash`、`hash`，还有决策、原因、写下去的原始字、写前写后的工程值、操作者。删一行、改一个值、调换顺序，链都会断。

## 安全边界，说实话

plcgate 是纵深防御的一层，不是安全仪表。

| 这一层 | 能挡 | 挡不住 |
| --- | --- | --- |
| 白名单 | 写错点位、模型瞎编的寄存器 | 能直连 PLC 的人绕过 plcgate |
| 数值限制和联锁 | 超范围设定值、干转启泵 | 工程师自己写错的限值 |
| 确认令牌 | 无人值守的写入 | 不看内容就点批准的人 |
| 审计链 | 事后改日志 | 把整个日志文件删掉 |
| 锁止开关 | 所有写入，直到运维清除 | 直接删掉锁止文件的人 |

没有 TLS，也没有用户体系。请部署在管理 VLAN 里，或者套隧道，审计文件按生产数据对待。真要接到水泵、燃气、配电上，先读 [docs/threat-model.md](docs/threat-model.md)。它没有 SIL/PL 认证，不能进急停回路。

## 一致性测试

`plcgate conformance` 盯的是真正会坏事的那几类问题：不支持的功能码是不是回 `0x01`、越界地址是不是回 `0x02`、数量超限是不是回 `0x03`、FC05 是不是只认 `0xFF00` 和 `0x0000`、字节数和数量对不上会不会拒绝、收到畸形帧之后服务端还活着吗、连续 100 次读会不会漂。

打真机时用 `--address` 指一个允许写的备用寄存器地址。18 项检查的细节和适用边界见 [docs/conformance.md](docs/conformance.md)。

## 实测数据

2026-12-08，CPython 3.13.14，Windows 11：

| 指标 | 结果 |
| --- | --- |
| 测试 | 224 个通过，0 失败，unittest 3 秒内，pytest 5 秒内 |
| Python 版本 | 3.10.22、3.12.3、3.13.14 都是 224 个全过 |
| 覆盖率 | 85% 分支覆盖，3339 条语句 |
| 一致性 | 自带仿真器上 18/18 通过 |
| 静态检查 | `ruff check src tests` 无告警 |
| 运行时依赖 | 0 |

复现：

```bash
python -m unittest discover -s tests
python -m coverage run -m pytest && python -m coverage report
plcgate conformance --host 127.0.0.1 --port 15020
```

## 已知限制

- Modbus 没有认证。能连到 PLC 的人可以绕过 plcgate，它是给 Agent 用的授权层，不是网络管控设备。
- 没做功能安全认证，不能用于急停。
- 一个 plcgate 进程独占一份审计文件。两个桥写同一个文件会串行化失败，一个部署一份。
- 策略在启动时加载，改策略要重启桥。
- 真实串口这条路径（`--target serial://COM3`）实现了，成帧层有单元测试，但这一版没有接真实 RS-485 硬件验证，上现场前先台架试。
- 只支持 01 到 06、15、16 这些功能码。其他的按协议回 `ILLEGAL_FUNCTION`，所以它不是完整 Modbus 协议栈。

## 文档

- [策略参考](docs/policy.md)
- [寄存器映射与工程值换算](docs/register-maps.md)
- [MCP 客户端接入](docs/mcp-setup.md)
- [架构与设计取舍](docs/architecture.md)
- [一致性测试](docs/conformance.md)
- [威胁模型](docs/threat-model.md)

英文 README 见 [README.md](README.md)。

## 许可

MIT，见 [LICENSE](LICENSE)。

## 参与

提 issue、提 PR 都欢迎，动手前先看 [CONTRIBUTING.md](CONTRIBUTING.md)。安全问题按 [SECURITY.md](SECURITY.md) 私下报。
