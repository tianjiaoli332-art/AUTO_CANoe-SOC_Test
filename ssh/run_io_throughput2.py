#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CANoe IO 吞吐量自动化测试 —— CM SOME/IP over TCP (Windows / Python 3.8+)

两个方向:
  c2e : CANoe(IO_TCP_Server_Auto.can) 周期发送 Event  -> ECU myClient 接收
  e2c : ECU myServer 周期发送 Event -> CANoe(IO_TCP_Client_Auto.can) 接收

依赖:
  * pywin32 (CANoe COM 接口):  pip install pywin32
  * Windows 内置 OpenSSH 客户端 (ssh.exe / scp.exe), 密码经 SSH_ASKPASS 自动输入
    (与 run_experiment.py 相同的方式)

每个用例的流程 (对应测试规格 VF05_ETS_001 的 Pre-conditions / Test Procedure):
  1. 把本用例的 数据大小 / 周期 / 方向 写入 ECU 上的参数文件 (ECU_CASE_FILE)
  2. CANoe 启动 Measurement, 经系统变量 IOTest::* 下发 payload/周期/时长
  3. Cmd=1: CANoe 开端点 (Offer 服务 或 创建 Consumer)
  4. 通过 SSH 按当前参数启动 ECU 端应用:
        c2e: cd <opt>/myClient && ./bin/myClient <data_size> <timeout_ms>
        e2c: cd <opt>/myServer && ./bin/myServer <delay_time> <chunk> <data_size> <timeout_ms>
  5. Cmd=2 开始发送/统计, 结束后 CANoe 写出 ">>> Throughput: xxx Gbps in xxx seconds"
     ECU 输出 "receive/send pkt xxx in xxx milliseconds. throughput is xxx Gbps."
  6. 停止 Measurement, 清理 ECU 进程, 收集结果
全部用例结束后生成 HTML / CSV / JSON 报告。

用例定义在 test_cases.csv: 每行一个 TestCaseID, 对应一个方向 / 数据大小 / 周期。

示例:
  python run_io_throughput.py --cfg "D:\\CANoe\\Ethernet_ApplicationObjects_0714-TCP.cfg"
  python run_io_throughput.py --cfg ... --ids VF05_ETS_003,VF05_ETS_004
  python run_io_throughput.py --dry-run          # 只打印用例和 ECU 命令, 不连 CANoe/ECU
"""

import argparse
import atexit
import csv
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# ============================== 配置 ==============================
SCRIPT_ROOT = Path(__file__).resolve().parent

# ---- ECU / SSH ----
REMOTE_IP = "192.168.0.17"
REMOTE_PORT = 22
REMOTE_USER = "root"
REMOTE_PASS = "root"
SSH_TIMEOUT = 10

# ---- ECU 目录 (取自测试规格; 若与实际 ECU 不同请在此修改) ----
ECU_OPT_DIR = "/astemo_ap/opt"
ECU_PLATFORM_DIR = ("/astemo_ap/var/lib/apd_ucm/install/"
                    "NeuSARPlatform/2111.1.1-alpha+001/usr")
ECU_CASE_FILE = ECU_OPT_DIR + "/iotest_current_case.env"
# 测试规格 Pre-condition 11 的环境变量
ECU_ENV = {
    "PATH": "/astemo_ap/neusar/usr/bin:/astemo_ap/neusar/usr/sbin:"
            "/astemo_ap/neusar/bin:/ifs/bin:/mnt/bin:/mnt/scripts:"
            "/bin:/usr/bin:/sbin:/usr/sbin:$PATH",
    "LD_LIBRARY_PATH": "/astemo_ap/neusar/usr/lib:/astemo_ap/neusar/lib:"
                       "$LD_LIBRARY_PATH",
    "NEUSAR_DEPLOYMENT_PATH": "/astemo_ap/",
    "NEUSAR_EM_LOG": "true",
    "NEUSAR_EXEC_GENERATE_FILE_PATH": "/astemo_ap/exec",
}
# Pre-condition 9~11: kill -9 neusomeipd 后, 在 ECU_PLATFORM_DIR 下以上述环境重新拉起。
# 截图中第 11 步之后的命令被截断, 以下为推定命令, 请按实际规格确认/修改。
# 设为 None 则只 kill 不重启。
NEUSOMEIPD_START_CMD = "nohup ./bin/neusomeipd > /tmp/neusomeipd_iotest.log 2>&1 &"

# ---- ECU 应用命令行模板 ----
# myClient 用法: myClient data_size timeout           (规格示例: ./bin/myClient 10240 30000)
# myServer 用法: myServer delay_time chunk data_size timeout
#   delay_time / chunk 的单位与含义请按 myServer 源码确认; 默认 delay_time = 周期(us), chunk = 1
MYCLIENT_ARGS = "{size} 30000"           # 最后一个参数 (timeout) 固定为 30000
MYSERVER_ARGS = "{cycle_us} {chunk} {size} {timeout_ms}"
MYSERVER_CHUNK = 1

LOCAL_ECU_BIN = SCRIPT_ROOT.parent.parent / "ECU_bin"     # ...\CANoe_IO\ECU_bin

# ---- CANoe ----
SYSVAR_NS = "IOTest"
SYSVARS_INT = ["Direction", "PayloadSize", "CycleUs", "DurationMs", "Cmd",
               "State", "Count", "ErrCount"]
SYSVARS_FLOAT = ["Bytes", "ElapsedMs", "ThroughputGbps"]

# ---- 用例表: 每行一个 TestCaseID (方向 + 数据大小 + 周期), 新增用例直接加行 ----
DEFAULT_CASES_FILE = SCRIPT_ROOT / "test_cases.csv"
DEFAULT_DURATION_S = 30
DEFAULT_SUB_WAIT_S = 10         # 启动 ECU 应用后等待服务发现/订阅完成的时间

DIR_INFO = {
    "c2e": (1, "CANoe -> ECU", "myClient"),
    "e2c": (2, "ECU -> CANoe", "myServer"),
}

LOG_FILE = None


# ============================== 通用 ==============================
def log(msg, level="INFO"):
    line = "[{}] [{}] {}".format(
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    print(line, flush=True)
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def fail(msg):
    log("ALARM: " + msg, "ERROR")
    sys.exit(1)


def parse_size(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMG]?)B?\s*", text.upper())
    if not m:
        raise argparse.ArgumentTypeError(f"bad size: {text}")
    mul = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[m.group(2)]
    return int(float(m.group(1)) * mul)


def parse_cycle_us(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(US|MS|S)?\s*", text.upper())
    if not m:
        raise argparse.ArgumentTypeError(f"bad cycle: {text}")
    mul = {"US": 1, "MS": 1000, "S": 1000000, None: 1000}[m.group(2)]
    return int(float(m.group(1)) * mul)


def size_label(n):
    for unit, div in (("MB", 1024 ** 2), ("KB", 1024)):
        if n >= div and n % div == 0:
            return f"{n // div}{unit}"
    return f"{n}B"


def cycle_label(us):
    if us >= 1000000 and us % 1000000 == 0:
        return f"{us // 1000000}s"
    if us >= 1000 and us % 1000 == 0:
        return f"{us // 1000}ms"
    return f"{us}us"


# ============================== SSH (同 run_experiment.py) ==============================
REMOTE_TARGET = f"{REMOTE_USER}@{REMOTE_IP}"
_SSH_COMMON_OPTS = ["-o", "StrictHostKeyChecking=no",
                    "-o", "UserKnownHostsFile=NUL",
                    "-o", f"ConnectTimeout={SSH_TIMEOUT}"]
SSH_OPTS = [*_SSH_COMMON_OPTS, "-p", str(REMOTE_PORT)]
SCP_OPTS = [*_SSH_COMMON_OPTS, "-P", str(REMOTE_PORT)]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_askpass_bat = None


def _get_askpass():
    global _askpass_bat
    if _askpass_bat is None:
        ask_dir = Path(tempfile.mkdtemp(prefix="io_askpass_"))
        _askpass_bat = ask_dir / "askpass.bat"
        _askpass_bat.write_text("@echo off\r\necho " + REMOTE_PASS + "\r\n",
                                encoding="ascii")
        atexit.register(shutil.rmtree, str(ask_dir), True)
    return str(_askpass_bat)


def _ssh_env():
    env = os.environ.copy()
    env["SSH_ASKPASS"] = _get_askpass()
    env["SSH_ASKPASS_REQUIRE"] = "force"
    env["DISPLAY"] = "localhost:0"
    return env


def env_prefix(extra=None):
    items = dict(ECU_ENV)
    if extra:
        items.update(extra)
    return " ".join(f'export {k}="{v}";' for k, v in items.items()) + " "


def ssh_run(cmd, timeout=120, check=True):
    proc = subprocess.run(
        ["ssh", *SSH_OPTS, REMOTE_TARGET, env_prefix() + cmd],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_ssh_env(), stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"ssh failed (exit={proc.returncode}): {cmd}\n"
                           f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}")
    return proc.stdout


def ssh_popen(cmd, out_path):
    """后台执行远端命令 (-tt 使远端行缓冲, 且本地 ssh 结束时远端进程收到 SIGHUP)。"""
    fh = open(out_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        ["ssh", "-tt", *SSH_OPTS, REMOTE_TARGET, cmd],
        stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        env=_ssh_env(), creationflags=CREATE_NO_WINDOW)
    proc._io_fh = fh
    return proc


def scp_to_remote(local_paths, remote_dir):
    proc = subprocess.run(
        ["scp", *SCP_OPTS, "-r", "-q", *[str(p) for p in local_paths],
         f"{REMOTE_TARGET}:{remote_dir}/"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_ssh_env(), stdin=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"scp failed: {local_paths} -> {remote_dir}\n{proc.stderr.strip()}")


def remote_online():
    ping = subprocess.run(["ping", "-n", "1", "-w", "2000", REMOTE_IP],
                          capture_output=True, text=True, errors="replace")
    if ping.returncode != 0 or "TTL=" not in ping.stdout.upper():
        return False
    try:
        return "ok" in ssh_run("echo ok", timeout=20, check=False)
    except subprocess.TimeoutExpired:
        return False


def ecu_kill(name):
    """按进程名 kill -9 (QNX: pidin -F "%a %n")。"""
    out = ssh_run('pidin -F "%a %n"', check=False)
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[-1].split("/")[-1] == name:
            pids.append(parts[0])
    if pids:
        ssh_run("kill -9 " + " ".join(pids), check=False)
        log(f"  ECU: kill -9 {name} (pid {', '.join(pids)})")
    return pids


# ============================== ECU 端步骤 ==============================
def ecu_setup(args):
    log("[ECU] 检查连通性 ...", "STEP")
    if not remote_online():
        fail(f"ECU {REMOTE_IP} 不可达 (ping/ssh 失败)")
    log(f"[ECU] {REMOTE_IP} 可达")

    if not args.no_deploy:
        log(f"[ECU] 部署 myClient / myServer -> {ECU_OPT_DIR}/ (Pre-condition 6)", "STEP")
        apps = [LOCAL_ECU_BIN / a for a in ("myClient", "myServer")]
        for a in apps:
            if not a.is_dir():
                fail(f"本地目录不存在: {a}")
        ssh_run(f"mkdir -p {ECU_OPT_DIR}")
        for a in ("myClient", "myServer"):
            ecu_kill(a)
        scp_to_remote(apps, ECU_OPT_DIR)
        ssh_run(f"chmod +x {ECU_OPT_DIR}/myClient/bin/myClient "
                f"{ECU_OPT_DIR}/myServer/bin/myServer; sync")

    if args.restart_neusomeipd and not args.skip_neusomeipd_restart:
        log("[ECU] 重启 neusomeipd (Pre-condition 9~11)", "STEP")
        ecu_kill("neusomeipd")
        if NEUSOMEIPD_START_CMD:
            ssh_run(f"cd {ECU_PLATFORM_DIR} && {NEUSOMEIPD_START_CMD}", timeout=30)
            time.sleep(3)
            out = ssh_run('pidin -F "%a %n" | grep neusomeipd', check=False)
            if "neusomeipd" not in out:
                log("neusomeipd 似乎未成功启动, 请检查 NEUSOMEIPD_START_CMD "
                    "和 /tmp/neusomeipd_iotest.log", "WARN")
            else:
                log("  neusomeipd 已运行")


def ecu_write_case(case):
    """把当前用例使用的数据大小/周期传给 ECU (参数文件)。"""
    content = (f"CASE_ID={case['id']}\nDIRECTION={case['dir']}\n"
               f"PAYLOAD_SIZE={case['size']}\nCYCLE_US={case['cycle_us']}\n"
               f"DURATION_MS={case['duration_s'] * 1000}\n")
    lines = " ".join(f"'{l}'" for l in content.strip().splitlines())
    ssh_run(f"printf '%s\\n' {lines} > {ECU_CASE_FILE}")


def ecu_app_cmd(case, timeout_ms):
    app = DIR_INFO[case["dir"]][2]
    tpl = MYCLIENT_ARGS if app == "myClient" else MYSERVER_ARGS
    argv = tpl.format(size=case["size"], cycle_us=case["cycle_us"],
                      cycle_ms=case["cycle_us"] / 1000.0, chunk=MYSERVER_CHUNK,
                      timeout_ms=timeout_ms)
    extra = {
        "NEUSOMEIP_CONFIGURATION": f"{ECU_OPT_DIR}/{app}/etc/neusomeip.json",
        "NEUSAR_AppId": app,
        "IOTEST_PAYLOAD_SIZE": str(case["size"]),
        "IOTEST_CYCLE_US": str(case["cycle_us"]),
    }
    return (env_prefix(extra) +
            f"cd {ECU_OPT_DIR}/{app} && ./bin/{app} {argv}")


ECU_RESULT_RE = re.compile(
    r"(receive|send)\s+pkt\s*(\d+)\D+?([\d.]+)\s*milliseconds\.?\s*"
    r"throughput\s+is\s*([\d.eE+-]+)\s*Gbps", re.I)


def parse_ecu_output(text):
    ms = list(ECU_RESULT_RE.finditer(text))
    if not ms:
        return None
    m = ms[-1]
    return {"kind": m.group(1).lower(), "pkts": int(m.group(2)),
            "ms": float(m.group(3)), "gbps": float(m.group(4)),
            "line": m.group(0).strip()}


# ============================== CANoe COM ==============================
class CANoe:
    def __init__(self, cfg):
        try:
            import pythoncom
            import win32com.client
        except ImportError:
            fail("缺少 pywin32, 请执行: pip install pywin32")
        self._pythoncom = pythoncom
        log("[CANoe] 连接 CANoe.Application ...", "STEP")
        self.app = win32com.client.Dispatch("CANoe.Application")
        self.meas = self.app.Measurement
        if self.meas.Running:
            self.stop()
        cur = ""
        try:
            cur = self.app.Configuration.FullName
        except Exception:
            pass
        if os.path.normcase(os.path.abspath(cur)) != os.path.normcase(os.path.abspath(cfg)):
            log(f"[CANoe] 打开配置 {cfg}")
            self.app.Open(cfg, False, False)
        else:
            log(f"[CANoe] 已打开配置 {cfg}")
        self.ns = self._ensure_sysvars()

    def _pump(self, sec):
        end = time.monotonic() + sec
        while time.monotonic() < end:
            self._pythoncom.PumpWaitingMessages()
            time.sleep(0.05)

    def _ensure_sysvars(self):
        nss = self.app.System.Namespaces
        ns = None
        for i in range(1, nss.Count + 1):
            if nss.Item(i).Name == SYSVAR_NS:
                ns = nss.Item(i)
                break
        if ns is None:
            log(f"[CANoe] 创建系统变量命名空间 {SYSVAR_NS}")
            ns = nss.Add(SYSVAR_NS)
        existing = {ns.Variables.Item(i).Name for i in range(1, ns.Variables.Count + 1)}
        for name in SYSVARS_INT:
            if name not in existing:
                ns.Variables.Add(name, 0)
        for name in SYSVARS_FLOAT:
            if name not in existing:
                ns.Variables.Add(name, 0.0)
        self.vars = {ns.Variables.Item(i).Name: ns.Variables.Item(i)
                     for i in range(1, ns.Variables.Count + 1)}
        return ns

    def set_nodes(self, enable, disable):
        if not enable and not disable:
            return
        try:
            nodes = self.app.Configuration.SimulationSetup.Nodes
            names = {}
            for i in range(1, nodes.Count + 1):
                names[nodes.Item(i).Name] = nodes.Item(i)
            for n, active in [(n, True) for n in enable] + [(n, False) for n in disable]:
                if n in names:
                    names[n].Active = active
                    log(f"[CANoe] 节点 {n} -> {'Active' if active else 'Block Active'}")
                else:
                    log(f"[CANoe] 未找到节点 {n} (现有: {', '.join(names)})", "WARN")
        except Exception as exc:
            log(f"[CANoe] 设置节点状态失败, 请手动设置: {exc}", "WARN")

    def get(self, name):
        return self.vars[name].Value

    def set(self, name, value):
        self.vars[name].Value = value

    def wait_state(self, states, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = self.get("State")
            if st in states or st == -1:
                return st
            self._pump(0.1)
        return self.get("State")

    def start(self):
        self.meas.Start()
        end = time.monotonic() + 60
        while not self.meas.Running:
            if time.monotonic() > end:
                raise RuntimeError("CANoe measurement 启动超时 (CAPL 编译错误?)")
            self._pump(0.2)
        self._pump(1.0)

    def stop(self):
        try:
            self.meas.Stop()
        except Exception:
            pass
        end = time.monotonic() + 30
        while self.meas.Running and time.monotonic() < end:
            self._pump(0.2)
        self._pump(1.0)

    def write_clear(self):
        try:
            self.app.UI.Write.Clear()
        except Exception:
            pass

    def write_text(self):
        try:
            return self.app.UI.Write.Text
        except Exception:
            return ""


# ============================== 单个用例 ==============================
def run_case(canoe, case, case_dir, sub_wait):
    dir_no, dir_name, app = DIR_INFO[case["dir"]]
    dur = case["duration_s"]
    res = dict(case, direction=dir_name, canoe=None, ecu=None, verdict="FAIL", note="")
    log(f"===== {case['id']}: {dir_name} payload={size_label(case['size'])} "
        f"cycle={cycle_label(case['cycle_us'])} duration={dur}s =====", "STEP")

    ecu_kill(app)
    ecu_write_case(case)
    canoe.write_clear()
    canoe.start()
    try:
        canoe.set("State", 0)
        canoe.set("Direction", dir_no)
        canoe.set("PayloadSize", case["size"])
        canoe.set("CycleUs", case["cycle_us"])
        canoe.set("DurationMs", dur * 1000)
        canoe.set("Cmd", 0)
        canoe.set("Cmd", 1)
        if canoe.wait_state((1,), 15) != 1:
            raise RuntimeError("CANoe Prepare 失败 (State != 1), 请看 Write 窗口")

        timeout_ms = (sub_wait + dur + 5) * 1000
        cmd = ecu_app_cmd(case, timeout_ms)
        ecu_out = case_dir / f"{case['id']}_ecu_{app}.txt"
        log(f"  ECU> cd {cmd.rsplit('; cd ', 1)[-1]}")
        if case["dir"] == "c2e":
            proc = ssh_popen(cmd, ecu_out)
            canoe._pump(sub_wait)
            canoe.set("Cmd", 2)
            if canoe.wait_state((3,), dur + 20) != 3:
                res["note"] += "CANoe 未在时限内输出结果; "
        else:
            canoe.set("Cmd", 2)
            proc = ssh_popen(cmd, ecu_out)
        try:
            deadline = time.monotonic() + timeout_ms / 1000.0 + 30
            while proc.poll() is None and time.monotonic() < deadline:
                canoe._pump(0.5)
            if proc.poll() is None:
                res["note"] += f"{app} 超时被终止; "
                proc.kill()
        finally:
            proc.wait()
            proc._io_fh.close()
        if case["dir"] == "e2c":
            canoe._pump(1.0)
            canoe.set("Cmd", 3)
            canoe.wait_state((3,), 10)

        if canoe.get("State") == 3:
            res["canoe"] = {
                "count": int(canoe.get("Count")), "err": int(canoe.get("ErrCount")),
                "bytes": float(canoe.get("Bytes")),
                "elapsed_s": float(canoe.get("ElapsedMs")) / 1000.0,
                "gbps": float(canoe.get("ThroughputGbps")),
            }
        res["ecu"] = parse_ecu_output(ecu_out.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        res["note"] += str(exc)
        log(f"  用例异常: {exc}", "ERROR")
    finally:
        canoe.stop()
        (case_dir / f"{case['id']}_canoe_write.txt").write_text(
            canoe.write_text() or "", encoding="utf-8")
        try:
            ecu_kill(app)
        except Exception:
            pass

    c, e = res["canoe"], res["ecu"]
    if c and e and c["count"] > 0 and e["pkts"] > 0:
        res["verdict"] = "PASS"
    else:
        if not c:
            res["note"] += "无 CANoe 吞吐量结果; "
        if not e:
            res["note"] += "无 ECU 吞吐量输出; "
    if c and e:
        tx, rx = (c["count"], e["pkts"]) if case["dir"] == "c2e" else (e["pkts"], c["count"])
        res["loss_pct"] = round((1 - rx / tx) * 100, 3) if tx else None
    log(f"  结果: {res['verdict']}  CANoe={c}  ECU={e and {k: e[k] for k in ('pkts', 'ms', 'gbps')}}"
        f"  {res['note']}")
    return res


# ============================== 报告 ==============================
def offered_gbps(case):
    return case["size"] * 8 / (case["cycle_us"] / 1e6) / 1e9


def fmt(v, nd=6):
    return "" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def write_reports(results, out_dir, meta):
    rows = []
    for r in results:
        c, e = r.get("canoe") or {}, r.get("ecu") or {}
        rows.append({
            "TestCaseID": r["id"], "Description": r.get("desc", ""),
            "Direction": r["direction"],
            "Payload": size_label(r["size"]), "PayloadBytes": r["size"],
            "Cycle": cycle_label(r["cycle_us"]), "DurationS": r["duration_s"],
            "OfferedLoadGbps": f"{offered_gbps(r):.6g}",
            "CANoe_Count": c.get("count"), "CANoe_Err": c.get("err"),
            "CANoe_Bytes": fmt(c.get("bytes"), 0), "CANoe_ElapsedS": fmt(c.get("elapsed_s"), 3),
            "CANoe_Gbps": fmt(c.get("gbps")),
            "ECU_Pkts": e.get("pkts"), "ECU_ms": fmt(e.get("ms"), 0),
            "ECU_Gbps": fmt(e.get("gbps")),
            "LossPct": r.get("loss_pct"), "Verdict": r["verdict"], "Note": r["note"],
        })
    with open(out_dir / "results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["TestCaseID"])
        w.writeheader()
        w.writerows(rows)
    (out_dir / "results.json").write_text(
        json.dumps({"meta": meta, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    n_pass = sum(r["verdict"] == "PASS" for r in results)
    heads = [("TestCaseID", "Test Case ID"), ("Payload", "数据大小"), ("Cycle", "周期"),
             ("DurationS", "时长 s"),
             ("OfferedLoadGbps", "理论负载 Gbps"), ("CANoe_Count", "CANoe 帧数"),
             ("CANoe_Gbps", "CANoe 吞吐 Gbps"), ("ECU_Pkts", "ECU 帧数"),
             ("ECU_Gbps", "ECU 吞吐 Gbps"), ("LossPct", "丢包 %"),
             ("Verdict", "结果"), ("Note", "备注")]
    sections = []
    for d in ("c2e", "e2c"):
        dname = DIR_INFO[d][1]
        sub = [row for row, r in zip(rows, results) if r["dir"] == d]
        if not sub:
            continue
        maxg = max([float(x["CANoe_Gbps"] or 0) for x in sub] +
                   [float(x["ECU_Gbps"] or 0) for x in sub] + [1e-9])
        trs = []
        for row in sub:
            tds = []
            for key, _ in heads:
                val = html.escape("" if row[key] is None else str(row[key]))
                cls = ""
                if key == "Verdict":
                    cls = ' class="pass"' if val == "PASS" else ' class="fail"'
                if key in ("CANoe_Gbps", "ECU_Gbps") and val:
                    pct = float(val) / maxg * 100
                    val = (f'<div class="bar"><span style="width:{pct:.1f}%"></span></div>'
                           f'{val}')
                tds.append(f"<td{cls}>{val}</td>")
            trs.append("<tr>" + "".join(tds) + "</tr>")
        sections.append(
            f"<h2>{html.escape(dname)}</h2><table><thead><tr>"
            + "".join(f"<th>{h}</th>" for _, h in heads)
            + "</tr></thead><tbody>" + "".join(trs) + "</tbody></table>")
    meta_rows = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td></tr>"
                        for k, v in meta.items())
    page = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>CANoe IO SOME/IP TCP 吞吐量测试报告</title>
<style>
body{{font-family:"Segoe UI","Microsoft YaHei",sans-serif;margin:24px;color:#222}}
h1{{font-size:22px}} h2{{font-size:17px;margin-top:28px}}
table{{border-collapse:collapse;font-size:13px;margin-top:8px}}
th,td{{border:1px solid #ccc;padding:4px 8px;text-align:left;vertical-align:middle}}
th{{background:#eef2f7}}
td.pass{{color:#0a7a2f;font-weight:600}} td.fail{{color:#c0392b;font-weight:600}}
.bar{{display:inline-block;width:80px;height:8px;background:#eee;margin-right:6px}}
.bar span{{display:block;height:100%;background:#3b7dd8}}
.summary{{font-size:15px;margin:10px 0}}
</style></head><body>
<h1>CANoe IO 吞吐量测试报告 — CM SOME/IP (TCP)</h1>
<div class="summary">用例总数 {len(results)}，PASS {n_pass}，FAIL {len(results) - n_pass}</div>
<table>{meta_rows}</table>
{''.join(sections)}
<p style="font-size:12px;color:#666;margin-top:20px">
判定: CANoe Write 窗口输出 "Throughput: xxx Gbps in xxx seconds" 且 ECU 输出
"receive/send pkt xxx in xxx milliseconds. throughput is xxx Gbps." 即 PASS。
理论负载 = payload × 8 / 周期；丢包 % = 1 − 接收帧数 / 发送帧数。
每个用例的 CANoe Write 窗口内容与 ECU 控制台输出保存在 cases/ 目录。</p>
</body></html>"""
    (out_dir / "report.html").write_text(page, encoding="utf-8")
    return out_dir / "report.html"


# ============================== 用例表 ==============================
def build_cases(args):
    """从用例表 (CSV) 读取用例: 每行一个 TestCaseID = 一个方向 + 一个数据大小 + 一个周期。

    列: TestCaseID, Enable, Direction(c2e/e2c), PayloadSize(1B/10KB/1MB...),
        Cycle(500us/100ms/1s), DurationS(空=--duration), Description
    """
    path = Path(args.cases)
    if not path.is_file():
        fail(f"用例表不存在: {path}")
    want = {x.strip() for x in args.ids.split(",") if x.strip()} if args.ids else None
    cases, seen = [], set()
    with open(path, newline="", encoding="utf-8-sig") as f:
        for lineno, row in enumerate(csv.DictReader(f), 2):
            row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            cid = row.get("TestCaseID", "")
            if not cid or cid.startswith("#"):
                continue
            if cid in seen:
                fail(f"{path.name} 第 {lineno} 行: TestCaseID 重复 {cid}")
            seen.add(cid)
            if want is not None:
                if cid not in want:
                    continue
            elif row.get("Enable", "1") in ("0", "N", "n", "no", "false", "FALSE"):
                continue
            d = row.get("Direction", "").lower()
            if d not in DIR_INFO:
                fail(f"{path.name} 第 {lineno} 行 {cid}: 未知方向 '{d}' (可选 c2e / e2c)")
            try:
                size = parse_size(row["PayloadSize"])
                cyc = parse_cycle_us(row["Cycle"])
                dur = int(row["DurationS"]) if row.get("DurationS") else args.duration
            except (KeyError, ValueError, argparse.ArgumentTypeError) as exc:
                fail(f"{path.name} 第 {lineno} 行 {cid}: 参数错误 {exc}")
            if size > 10485760 or cyc <= 0:
                fail(f"{path.name} 第 {lineno} 行 {cid}: 数据大小需 <= 10MB 且周期 > 0")
            cases.append({"id": cid, "dir": d, "size": size, "cycle_us": cyc,
                          "duration_s": dur, "desc": row.get("Description", "")})
    if want is not None:
        missing = want - {c["id"] for c in cases}
        if missing:
            fail(f"用例表中找不到: {', '.join(sorted(missing))}")
    if not cases:
        fail("没有可执行的用例 (检查 Enable 列 / --ids)")
    return cases


# ============================== Main ==============================
def main():
    global LOG_FILE
    ap = argparse.ArgumentParser(description="CANoe IO SOME/IP TCP 吞吐量自动化测试")
    ap.add_argument("--cfg", help="CANoe 配置文件 (.cfg) 路径")
    ap.add_argument("--cases", default=str(DEFAULT_CASES_FILE),
                    help="用例表 CSV (默认 test_cases.csv)")
    ap.add_argument("--ids", help="只执行指定 TestCaseID (逗号分隔, 忽略 Enable 列)")
    ap.add_argument("--duration", type=int, default=DEFAULT_DURATION_S,
                    help="用例表 DurationS 为空时的发送时长 s")
    ap.add_argument("--sub-wait", type=int, default=DEFAULT_SUB_WAIT_S,
                    help="启动 ECU 应用后等待订阅的秒数")
    ap.add_argument("--enable-nodes", default="IO_TCP_Server", help="需激活的 CANoe 节点 (逗号分隔, 空=不改)")
    ap.add_argument("--disable-nodes", default="UDP", help="需 Block Active 的 CANoe 节点")
    ap.add_argument("--no-deploy", action="store_true", help="不向 ECU 拷贝 myClient/myServer")
    ap.add_argument("--restart-neusomeipd", action="store_true",
                    help="执行 kill/重启 neusomeipd (默认不重启, 与手动测试一致)")
    ap.add_argument("--skip-neusomeipd-restart", action="store_true",
                    help="(兼容旧参数) 不执行 kill/重启 neusomeipd, 现已是默认行为")
    ap.add_argument("--dry-run", action="store_true", help="只打印用例与 ECU 命令")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cases = build_cases(args)
    if args.dry_run:
        for c in cases:
            print(f"{c['id']:<16} {DIR_INFO[c['dir']][1]:<13} {size_label(c['size']):>6} "
                  f"{cycle_label(c['cycle_us']):>6} {c['duration_s']:>3}s  "
                  f"offered={offered_gbps(c):.6g} Gbps\n"
                  f"    ECU> {ecu_app_cmd(c, (args.sub_wait + c['duration_s'] + 5) * 1000)}")
        print(f"共 {len(cases)} 个用例")
        return
    if not args.cfg or not Path(args.cfg).is_file():
        fail("请用 --cfg 指定存在的 CANoe 配置文件")
    for cmd in ("ssh", "scp"):
        if not shutil.which(cmd):
            fail(f"未找到 {cmd}, 请启用 Windows OpenSSH 客户端")

    out_dir = SCRIPT_ROOT / "reports" / datetime.now().strftime("%Y%m%d_%H%M%S")
    case_dir = out_dir / "cases"
    case_dir.mkdir(parents=True)
    LOG_FILE = out_dir / "run.log"
    t0 = datetime.now()
    log(f"共 {len(cases)} 个用例, 报告目录 {out_dir}")

    ecu_setup(args)
    canoe = CANoe(str(Path(args.cfg).resolve()))
    canoe.set_nodes([n for n in args.enable_nodes.split(",") if n],
                    [n for n in args.disable_nodes.split(",") if n])

    results = []
    meta = {"开始时间": t0.strftime("%Y-%m-%d %H:%M:%S"), "CANoe 配置": args.cfg,
            "ECU": f"{REMOTE_IP} ({ECU_OPT_DIR})", "传输协议": "SOME/IP Event over TCP",
            "用例表": str(Path(args.cases).resolve()),
            "执行用例": ", ".join(c["id"] for c in cases)}
    try:
        for c in cases:
            results.append(run_case(canoe, c, case_dir, args.sub_wait))
            write_reports(results, out_dir, meta)      # 每个用例后刷新报告, 中断也有结果
    except KeyboardInterrupt:
        log("用户中断", "WARN")
    finally:
        meta["结束时间"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if results:
            report = write_reports(results, out_dir, meta)
            log(f"报告: {report}")
            log(f"CSV : {out_dir / 'results.csv'}")


if __name__ == "__main__":
    main()
