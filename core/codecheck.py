# -*- coding: utf-8 -*-
"""代码体检：静态检查 + 测试执行 + 内存泄漏检测。

工作流的"测试"环节依赖本模块：
- check_python_syntax / check_js_syntax   语法门
- static_issues                          常见逻辑/泄漏模式启发式
- run_python_code                        子进程带超时执行
- memory_leak_check                      tracemalloc 重复调用增长检测
"""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from core.config import cfg

PY = sys.executable

_LEAK_RUNNER = textwrap.dedent("""
import json, sys, gc, tracemalloc, importlib.util
spec = importlib.util.spec_from_file_location("solution", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
fn = getattr(mod, sys.argv[2])
rounds = int(sys.argv[3])
args_spec = json.loads(sys.argv[4])   # list of arg-lists; "$i" 会被替换为轮次i
def build(a, i):
    return [i if x == "$i" else x for x in a]
tracemalloc.start()
for i in range(rounds):
    for a in args_spec:
        try:
            fn(*build(a, i))
        except Exception:
            pass  # 个别轮次输入非法不视为失败
gc.collect()
_, base = tracemalloc.get_traced_memory()
base_cur, _ = tracemalloc.get_traced_memory()
snap_base = base_cur
for i in range(rounds):
    for a in args_spec:
        try:
            fn(*build(a, i))
        except Exception:
            pass
gc.collect()
cur, peak = tracemalloc.get_traced_memory()
print(json.dumps({"base": snap_base, "final": cur, "peak": peak,
                  "growth": cur - snap_base, "rounds": rounds}))
""")


# ---------------- 语法 ----------------
def check_python_syntax(code: str):
    try:
        ast.parse(code)
        return []
    except SyntaxError as e:
        return [f"语法错误: 第{e.lineno}行 {e.msg}"]


def check_js_syntax(code: str):
    """借助本机 node --check（可用时）。"""
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(code)
            p = f.name
        r = subprocess.run(["node", "--check", p], capture_output=True,
                           text=True, timeout=15, encoding="utf-8", errors="replace")
        Path(p).unlink(missing_ok=True)
        if r.returncode != 0:
            return ["JS语法错误: " + (r.stderr or r.stdout)[:300]]
        return []
    except FileNotFoundError:
        return []  # 无 node 则跳过
    except Exception as e:
        return [f"JS检查失败: {e}"]


# ---------------- 静态启发式 ----------------
def static_issues(code: str, lang: str = "python"):
    """常见问题启发式：返回 [描述]。用于初审与代码评审补充。"""
    issues = []
    if lang == "python":
        if re.search(r"(?m)^\s*while\s+True\s*:", code) and \
           not re.search(r"\b(break|return|raise|sys\.exit|sleep)\b", code):
            issues.append("while True 循环内未发现 break/return/raise，可能死循环")
        for m in re.finditer(r"open\(([^)]*)\)", code):
            ctx = code[max(0, m.start() - 80):m.start()]
            if "with" not in ctx.split("\n")[-1] and ".close()" not in code[m.end():m.end() + 200]:
                issues.append("open() 未用 with 或未显式 close，可能文件句柄泄漏: " +
                              code[m.start():m.end() + 30].splitlines()[0])
        if re.search(r"except\s*:\s*$", code, re.M) or re.search(r"except\s+Exception\s*:\s*pass", code):
            issues.append("存在裸 except / except:pass，异常被静默吞掉，易掩盖逻辑错误")
        if re.search(r"def\s+\w+\s*\([^)]*=\s*(\[\]|\{\})", code):
            issues.append("函数使用了可变默认参数([]/{})，跨调用共享状态")
        if re.search(r"requests\.(get|post)\((?![^)]*timeout)", code):
            issues.append("requests 请求未设置 timeout，可能永久阻塞")
        if re.search(r"\bthreading\.Thread\(.*\)\.(?!.*\.join)", code) and ".join()" not in code:
            issues.append("创建线程后未见 join/daemon 说明，可能产生悬挂线程")
        if re.search(r"(?m)^\s*global\s+", code) and "lock" not in code.lower():
            issues.append("使用 global 可变状态且未见加锁，存在并发风险")
        if re.search(r"\blist\s*\+\s*list\b.*\bfor\b.*\bfor\b", code):
            issues.append("多重循环内拼接列表，疑似 O(n^2) 以上复杂度")
        if re.search(r"\bnew\s+\w+", code):
            issues.append("Python 中误用 new 关键字")
    elif lang == "javascript":
        if re.search(r"(?<![=!<>])==(?!=)", code):
            issues.append("使用 == 比较，建议 === 避免隐式转换")
        if re.search(r"(?m)\bvar\s+", code):
            issues.append("使用 var 声明，建议 let/const（块级作用域）")
        if re.search(r"\beval\s*\(", code):
            issues.append("使用 eval，存在注入与性能风险")
        if re.search(r"setInterval\(", code) and "clearInterval" not in code:
            issues.append("setInterval 未配对 clearInterval，定时器泄漏")
        # addEventListener: 顶层一次性绑定(页面生命周期)可豁免；嵌套/循环内的绑定可能重复注册，须配对移除
        if re.search(r"addEventListener\(", code) and "removeEventListener" not in code:
            dangling = re.findall(r"(?m)^[ \t]+.*addEventListener\(", code)
            if dangling:
                issues.append("嵌套作用域中的 addEventListener 未配对移除，可能重复注册造成监听器泄漏")
        if re.search(r"fetch\(", code) and "catch" not in code and "try" not in code:
            issues.append("fetch 未处理 reject/catch")
    elif lang == "java":
        if re.search(r"new\s+(FileInputStream|FileOutputStream|BufferedReader|InputStreamReader)\(", code) \
           and "close()" not in code and "try (" not in code and "try(" not in code:
            issues.append("流资源未用 try-with-resources 或显式 close，句柄泄漏")
        if re.search(r"catch\s*\([^)]*\)\s*\{\s*\}", code):
            issues.append("空 catch 块，异常被吞掉")
        if re.search(r"\bnew\s+Thread\(", code) and ".join" not in code:
            issues.append("Thread 未 join/管理，线程生命周期失控")
        if re.search(r"System\.out\.println.*for\s*\(", code) or \
           re.search(r"for\s*\(.*\)\s*\{[^}]*System\.out\.print", code, re.S):
            issues.append("循环内打印，注意输出量与性能")
    return issues


# ---------------- 测试执行 ----------------
def run_python_code(code: str, func: str = None, args_spec: list = None,
                    rounds: int = None, timeout: int = None,
                    extra_files: dict = None) -> dict:
    """把 code 写入临时文件执行。
    - extra_files: 同项目兄弟文件（支持多文件互相 import）
    - func+args_spec 给定时：执行 leak 检测（args_spec 中 "$i" 表示轮次）
    - 否则：直接运行脚本，捕获 stdout
    返回 {ok, output, leak:{growth,...}, error}
    """
    tc = cfg()["testing"]
    timeout = timeout or tc["timeout"]
    rounds = rounds or tc["leak_rounds"]
    # 强制子进程输出 UTF-8，避免 Windows 上默认 GBK(cp936) 导致的乱码/解码错乱。
    # 父进程用 bytes 捕获后统一按 UTF-8 解码，不再依赖 text=True 的 locale 编码。
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    with tempfile.TemporaryDirectory() as d:
        sol = Path(d) / "solution.py"
        sol.write_text(code, encoding="utf-8")
        for name, content in (extra_files or {}).items():
            safe = name.replace("\\", "_").replace("/", "_").replace("..", "_")
            (Path(d) / safe).write_text(content, encoding="utf-8", errors="replace")
        if func:
            runner = Path(d) / "_leak_runner.py"
            runner.write_text(_LEAK_RUNNER, encoding="utf-8")
            cmd = [PY, str(runner), str(sol), func, str(rounds),
                   json.dumps(args_spec or [])]
        else:
            cmd = [PY, str(sol)]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               env=env, cwd=d)
        except subprocess.TimeoutExpired:
            return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)，疑似死循环或超时逻辑",
                    "leak": None}
        out_bytes = (r.stdout or b"") + (("\n[stderr] ".encode("utf-8") + r.stderr)
                                          if (r.stderr or b"").strip() else b"")
        out = out_bytes.decode("utf-8", errors="replace")
        res = {"ok": r.returncode == 0, "output": out[-4000:], "error": None,
               "leak": None}
        if func and r.returncode == 0:
            for line in reversed(out.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        res["leak"] = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    break
            res["ok"] = True
        elif func:
            res["error"] = out[-1500:]
        return res


def memory_leak_check(code: str, func: str, args_spec: list,
                      extra_files: dict = None) -> dict:
    """专项泄漏检测：growth 为两轮 N 次调用之间的堆增长。"""
    tc = cfg()["testing"]
    r = run_python_code(code, func=func, args_spec=args_spec, extra_files=extra_files,
                        rounds=tc["leak_rounds"], timeout=tc["timeout"] + 30)
    verdict = {"leaky": False, "growth": None, "detail": ""}
    if r.get("leak"):
        g = r["leak"]["growth"]
        verdict["growth"] = g
        verdict["detail"] = f"{tc['leak_rounds']}轮重复调用堆增长 {g} 字节"
        if g > tc["leak_growth_bytes"]:
            verdict["leaky"] = True
    elif r.get("error"):
        verdict["detail"] = "泄漏检测运行失败: " + r["error"][:300]
    return verdict


def full_check(code: str, lang: str = "python") -> list:
    """语法 + 静态启发式，返回问题列表。"""
    if lang == "python":
        issues = check_python_syntax(code)
    elif lang == "javascript":
        issues = check_js_syntax(code)
    else:
        issues = []
    if not issues:
        issues = static_issues(code, lang)
    return issues


# ---------------- 多语言执行 ----------------
# 为什么需要：原先只有 run_python_code()，练习判题与代码运行全走 Python。
# 用户选 JavaScript / Java 出题后，判题阶段拿 Python 去跑必然失败；
# 更糟的是出题校验器用 ast.parse() 检查 JS 代码，会把题目全部过滤掉，
# 表现为"出题结果无效"。
#
# 本机实测可用：python（自带）、node、javac+java、dotnet。
# 缺运行时的语言由 available_langs() 如实报告，UI 据此提示安装，
# 绝不静默失败让用户对着报错猜。

LANG_SPECS = {
    "python":     {"label": "Python",      "exe": None,    "install": "Python 3.8+（本项目自带）"},
    "javascript": {"label": "JavaScript",  "exe": "node",  "install": "Node.js 18+（https://nodejs.org）"},
    "typescript": {"label": "TypeScript",  "exe": "node",  "ts": True,
                   "install": "Node.js + `npm i -g ts-node`"},
    "java":       {"label": "Java",        "exe": "javac", "install": "JDK 17+（https://adoptium.net）"},
    "csharp":     {"label": "C#",          "exe": "dotnet", "install": ".NET SDK 8+（https://dotnet.microsoft.com/download）"},
    "shell":      {"label": "Shell/Bash",  "exe": "bash",  "install": "Git Bash 或 WSL（Windows）"},
    # 以下为常见补充语言：本机无工具链时 available_langs 会如实报告不可用，
    # 并给出安装指引；有了工具链即自动可用，无需改代码。
    "go":         {"label": "Go",          "exe": "go",    "install": "Go 1.21+（https://go.dev/dl/）"},
    "rust":       {"label": "Rust",        "exe": "rustc", "install": "Rustup（https://rustup.rs）"},
    "c":          {"label": "C",           "exe": "gcc",   "install": "MinGW-w64 / GCC 或 Visual Studio Build Tools"},
    "cpp":        {"label": "C++",         "exe": "g++",   "install": "MinGW-w64 / G++ 或 Visual Studio Build Tools"},
}


def available_langs() -> dict:
    """探测本机实际可执行的语言：{key: {label, available, install, exe}}。"""
    import shutil
    out = {}
    for key, spec in LANG_SPECS.items():
        if key == "python":
            out[key] = {"label": spec["label"], "available": True,
                        "install": spec["install"], "exe": "python"}
            continue
        found = shutil.which(spec["exe"]) if spec.get("exe") else None
        if spec.get("ts") and found:
            # TypeScript 还要 ts-node / tsx 之一
            found = found if (shutil.which("ts-node") or shutil.which("tsx")) else None
        out[key] = {"label": spec["label"], "available": bool(found),
                    "install": spec["install"], "exe": spec.get("exe") or "python"}
    return out


def available_runnable_langs() -> list:
    """当前本机真正能跑的语言 key。"""
    return [k for k, v in available_langs().items() if v["available"]]


def missing_runtime_hint(lang: str) -> str:
    """缺运行时时给用户的指引；语言可用则返回空串。"""
    spec = LANG_SPECS.get(lang)
    if not spec:
        return ("暂不支持该语言的代码执行，当前支持："
                + "、".join(LANG_SPECS[k]["label"] for k in LANG_SPECS))
    if available_langs().get(lang, {}).get("available"):
        return ""
    return f"运行 {spec['label']} 代码需要：{spec['install']}"


def _wrap_java(code: str, workdir, timeout: int) -> dict:
    """Java：JDK 11+ 支持 java Foo.java 单文件直接运行（免手写 javac）。

    练习代码通常是含 main 的完整文件；若是顶层脚本风格，自动包进 Main 类。
    """
    import re as _re
    src = code
    if "static void main" not in src and "class" not in src:
        body = "\n".join("        " + ln for ln in src.splitlines())
        src = ("public class Main {\n"
               "    public static void main(String[] args) {\n"
               + body + "\n    }\n}\n")
    m = _re.search(r"(?:public\s+)?class\s+(\w+)", src)
    cls = m.group(1) if m else "Main"
    f = workdir / (cls + ".java")
    f.write_text(src, encoding="utf-8")
    env = dict(os.environ)
    env["JAVA_TOOL_OPTIONS"] = "-Dfile.encoding=UTF-8"
    try:
        r = subprocess.run(["java", str(f)], capture_output=True,
                           timeout=timeout, env=env, cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    # JVM 启动提示不算用户输出
    err_lines = [ln for ln in err.splitlines()
                 if ln.strip() and "JAVA_TOOL_OPTIONS" not in ln and "Picked up" not in ln]
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[stderr] " + "\n".join(err_lines)) if err_lines else ""))[-4000:],
            "error": None if r.returncode == 0 else "\n".join(err_lines)[-1500:]}


def _exe(name: str):
    """找可执行文件的真实路径。

    Windows 上 npm 全局包只有 .cmd / .ps1 包装器，没有裸可执行文件：
        shutil.which('ts-node') → ...\npm\ts-node.CMD
        subprocess.run(['ts-node', ...]) → FileNotFoundError [WinError 2]
    which 能找到是靠 PATHEXT，但 subprocess 不做这层解析。
    所以这里显式补全扩展名，避免"装了却跑不起来"。
    """
    import shutil, os as _os
    p = shutil.which(name)
    if p:
        return p
    if _os.name == "nt":
        for ext in (".cmd", ".exe", ".bat"):
            p = shutil.which(name + ext)
            if p:
                return p
    return None


def _wrap_node(code: str, workdir, timeout: int, ts: bool = False) -> dict:
    """JavaScript / TypeScript。"""
    import shutil as _sh
    ext = ".ts" if ts else ".js"
    f = workdir / ("main" + ext)
    f.write_text(code, encoding="utf-8")
    node = _exe("node")
    if not node:
        return {"ok": False, "output": "",
                "error": missing_runtime_hint("javascript")}

    if ts:
        # 首选 tsc 编译 + node 运行。
        # 为什么不用 ts-node：本机实测 Node v24 + ts-node 10.9.2 组合下
        # ts-node 内部 ts.sys 为 undefined（configuration.js:91 抛
        # "Cannot read properties of undefined"），设 NODE_PATH 也无效，
        # 属版本兼容问题。tsc 是 typescript 包自带编译器，链路更稳。
        tsc = _exe("tsc")
        if tsc:
            outdir = workdir / "tsout"
            outdir.mkdir(exist_ok=True)
            c = subprocess.run(
                [tsc, str(f), "--target", "ES2020", "--module", "commonjs",
                 "--outDir", str(outdir), "--skipLibCheck", "--esModuleInterop"],
                capture_output=True, timeout=timeout, cwd=str(workdir))
            if c.returncode != 0:
                err = (c.stderr or b"").decode("utf-8", errors="replace")
                return {"ok": False, "output": "", "error": err[-1500:]}
            js = outdir / "main.js"
            if not js.exists():
                # tsc 可能按源文件名放在别处，兜底找一下
                cands = list(outdir.rglob("*.js"))
                if not cands:
                    return {"ok": False, "output": "",
                            "error": "TypeScript 编译未产出 JS"}
                js = cands[0]
            cmd = [node, str(js)]
        else:
            # 后备：ts-node / tsx
            runner = _exe("ts-node") or _exe("tsx")
            if not runner:
                return {"ok": False, "output": "",
                        "error": "运行 TypeScript 需要 typescript：npm i -g typescript"}
            cmd = [runner, str(f)]
    else:
        cmd = [node, str(f)]
    env = dict(os.environ)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[stderr] " + err) if err.strip() else ""))[-4000:],
            "error": None if r.returncode == 0 else err[-1500:]}


def _find_real_bash():
    """找一个真能用的 bash。

    Windows 上 shutil.which("bash") 常命中 C:\\Windows\\System32\\bash.exe，
    那是 WSL 入口；WSL 未装时它输出 UTF-16 报错，判题会拿到乱码。
    所以优先 Git Bash，并对候选逐个做"能否真跑"校验。
    """
    import shutil, os
    from pathlib import Path as _P
    candidates = []
    for prog in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("LOCALAPPDATA")):
        if not prog:
            continue
        candidates += [
            str(_P(prog) / "Git" / "bin" / "bash.exe"),
            str(_P(prog) / "Git" / "usr" / "bin" / "bash.exe"),
        ]
    which = shutil.which("bash")
    if which:
        candidates.append(which)
    for c in candidates:
        if not c or not _P(c).exists():
            continue
        # 跳过 WSL 入口（System32 下的 bash.exe 基本都指向 WSL）
        if "system32" in c.lower() or "syswow64" in c.lower():
            continue
        try:
            r = subprocess.run([c, "-c", "echo ok"], capture_output=True, timeout=8)
            txt = (r.stdout or b"").decode("utf-8", errors="replace").strip()
            if r.returncode == 0 and txt == "ok":
                return c
        except Exception:
            continue
    return None


def _decode_smart(b: bytes) -> str:
    """UTF-8 / UTF-16 双路解码：WSL 与部分工具输出 UTF-16LE。"""
    if not b:
        return ""
    try:
        s = b.decode("utf-8")
        # UTF-16LE 的 ASCII 文本解码成 UTF-8 后常带大量 \x00
        if s.count("\x00") > len(s) * 0.2:
            raise UnicodeDecodeError("utf-8", b, 0, 1, "looks like utf-16")
        return s
    except Exception:
        try:
            return b.decode("utf-16", errors="replace")
        except Exception:
            return b.decode("utf-8", errors="replace")


def _wrap_shell(code: str, workdir, timeout: int) -> dict:
    bash = _find_real_bash()
    if not bash:
        return {"ok": False, "output": "",
                "error": "运行 Shell 需要可用的 bash：Windows 上请安装 Git Bash"
                         "（https://git-scm.com）或启用 WSL"}
    f = workdir / "main.sh"
    f.write_text(code, encoding="utf-8")
    try:
        r = subprocess.run([bash, str(f)], capture_output=True, timeout=timeout,
                           cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = _decode_smart(r.stdout or b"")
    err = _decode_smart(r.stderr or b"")
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[stderr] " + err) if err.strip() else ""))[-4000:],
            "error": None if r.returncode == 0 else err[-1500:]}


# ---- C#：dotnet run 配合最小工程模板（实测约 4 秒）----
_CSHARP_PROJ = """<Project Sdk=\"Microsoft.NET.Sdk\">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net8.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>disable</Nullable>
    <AssemblyName>app</AssemblyName>
  </PropertyGroup>
</Project>
"""


# C# 单独给更长超时：dotnet run 首次要还原 NuGet 依赖并编译，
# CI 干净环境实测远超全局 testing.timeout（12 秒），本机有缓存才快。
# 用 180 秒兜住首次还原；之后有缓存会快很多。
_CSHARP_TIMEOUT = 180


def _wrap_csharp(code: str, workdir, timeout: int = None) -> dict:
    """C#：写 Program.cs + 最小 csproj，用 dotnet run 执行。

    注意：首次执行会还原依赖，可能耗时数十秒；超时上限见 _CSHARP_TIMEOUT。
    源码若未显式 using System，靠 ImplicitUsings 补上（模板已开启）。
    """
    timeout = timeout or _CSHARP_TIMEOUT
    (workdir / "Program.cs").write_text(code, encoding="utf-8")
    (workdir / "app.csproj").write_text(_CSHARP_PROJ, encoding="utf-8")
    env = dict(os.environ)
    env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
    env["DOTNET_NOLOGO"] = "1"
    try:
        r = subprocess.run(["dotnet", "run", "--nologo", "-v", "q"],
                           capture_output=True, timeout=timeout, env=env,
                           cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    # dotnet 的构建噪声不进用户输出
    noise = ("Determining projects", "Restoring", "warning NU",
             "Microsoft (R) .NET", "耗时", "已用时间")
    def _clean(text):
        return [ln for ln in text.splitlines()
                if ln.strip() and not any(n in ln for n in noise)]

    if r.returncode == 0:
        return {"ok": True, "output": out[-4000:], "error": None}

    # 失败时：dotnet 把真正的编译错误（CSxxxx）写在 stdout 的构建输出里，
    # stderr 往往只有一句"生成失败"。两边都要看，否则用户看不到错在哪。
    diag = _clean(out) + _clean(err)
    # 优先挑出带错误码的行，放最前面，便于定位
    import re as _re
    errs = [ln for ln in diag if _re.search(r"\b(error|CS\d{4})\b", ln)]
    others = [ln for ln in diag if ln not in errs]
    ordered = (errs + others)[:12]
    return {"ok": False, "output": "",
            "error": ("\n".join(ordered) or "编译/运行失败")[-1800:]}


# ---- Go ----
# 首次 go run 要初始化构建缓存（GOCACHE），实测 8~13 秒；之后约 1.4 秒。
# 全局 testing.timeout（12 秒）对首次运行太紧，机器稍慢就误判超时。
_GO_TIMEOUT = 120


def _wrap_go(code: str, workdir, timeout: int = None) -> dict:
    """Go：go run main.go（自动补 package main 骨架）。"""
    timeout = timeout or _GO_TIMEOUT
    import re as _re
    src = code
    if "package " not in src:
        body = "\n".join("\t" + ln for ln in src.splitlines())
        src = ("package main\n\nimport \"fmt\"\n\nfunc main() {\n"
               + body + "\n}\n")
    f = workdir / "main.go"
    f.write_text(src, encoding="utf-8")
    (workdir / "go.mod").write_text("module app\n\ngo 1.21\n", encoding="utf-8")
    try:
        r = subprocess.run(["go", "run", "main.go"], capture_output=True,
                           timeout=timeout, cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[错误] " + err) if err.strip() else ""))[-4000:],
            "error": None if r.returncode == 0 else err[-1500:]}


# ---- Rust ----
# rustc 首次编译要初始化构建缓存，CI 干净环境实测超过全局 12 秒
# （master 分支曾因此失败：rust 执行超时(>12s)）。与 Go/C# 同理：
# 编译型语言的首次运行不该受解释型语言的超时约束。
_RUST_TIMEOUT = 180

_RUST_GNU_TARGET = None      # 缓存探测结果，避免每次编译都查一遍


def _rust_target():
    """探测可用的 GNU 目标；没有则返回 None（回退默认 msvc 目标）。

    为什么优先 GNU：msvc 目标需要 link.exe（Visual Studio Build Tools，
    数 GB）。而本项目为 C/C++ 已装 MinGW-w64，rustc 可直接拿它当链接器，
    零额外安装。实测 `rustc --target x86_64-pc-windows-gnu` 可正常产出 exe。
    """
    global _RUST_GNU_TARGET
    if _RUST_GNU_TARGET is not None:
        return _RUST_GNU_TARGET or None
    import shutil, subprocess as _sp
    try:
        out = _sp.run(["rustup", "target", "list", "--installed"],
                      capture_output=True, timeout=20)
        installed = (out.stdout or b"").decode("utf-8", errors="replace")
    except Exception:
        _RUST_GNU_TARGET = ""
        return None
    for tgt in ("x86_64-pc-windows-gnu", "i686-pc-windows-gnu"):
        if tgt in installed:
            _RUST_GNU_TARGET = tgt
            return tgt
    _RUST_GNU_TARGET = ""
    return None


def _wrap_rust(code: str, workdir, timeout: int = None) -> dict:
    """Rust：rustc 编译后运行（自动补 fn main 骨架）。

    优先用 GNU 目标 + MinGW 链接器；没有 GNU 目标时回退默认目标
    （此时需要 Visual Studio Build Tools，错误信息会提示）。

    超时默认走 _RUST_TIMEOUT：rustc 首次编译要建缓存，全局 12 秒不够。
    """
    timeout = timeout or _RUST_TIMEOUT
    src = code
    if "fn main" not in src:
        body = "\n".join("    " + ln for ln in src.splitlines())
        src = "fn main() {\n" + body + "\n}\n"
    f = workdir / "main.rs"
    f.write_text(src, encoding="utf-8")
    exe = workdir / "main.exe"
    cmd = ["rustc"]
    tgt = _rust_target()
    if tgt:
        cmd += ["--target", tgt]
    cmd += [str(f), "-o", str(exe)]
    try:
        c = subprocess.run(cmd, capture_output=True,
                           timeout=timeout, cwd=str(workdir))
        if c.returncode != 0:
            err = (c.stderr or b"").decode("utf-8", errors="replace")
            # link.exe 缺失是 msvc 目标的典型问题，给出可操作的指引
            if "link.exe" in err or "linker" in err.lower():
                err += ("\n\n提示：msvc 目标需要 Visual Studio Build Tools。"
                        "更省事的做法是安装 GNU 目标（复用已装的 MinGW）：\n"
                        "    rustup target add x86_64-pc-windows-gnu")
            return {"ok": False, "output": "", "error": err[-1500:]}
        r = subprocess.run([str(exe)], capture_output=True, timeout=timeout,
                           cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[错误] " + err) if err.strip() else ""))[-4000:],
            "error": None if r.returncode == 0 else err[-1500:]}


# ---- C / C++ ----
def _wrap_c(code: str, workdir, timeout: int, cpp: bool = False) -> dict:
    """C / C++：gcc/g++ 编译后运行（自动补 main 骨架）。"""
    name = "g++" if cpp else "gcc"
    ext = ".cpp" if cpp else ".c"
    src = code
    if "int main" not in src:
        body = "\n".join("    " + ln for ln in src.splitlines())
        head = '#include <iostream>\nusing namespace std;\n\n' if cpp else '#include <stdio.h>\n\n'
        src = head + "int main() {\n" + body + "\n    return 0;\n}\n"
    f = workdir / ("main" + ext)
    f.write_text(src, encoding="utf-8")
    exe = workdir / ("main.exe" if os.name == "nt" else "main")
    try:
        c = subprocess.run([name, str(f), "-o", str(exe), "-std=c++17" if cpp else "-std=c11"],
                           capture_output=True, timeout=timeout, cwd=str(workdir))
        if c.returncode != 0:
            err = (c.stderr or b"").decode("utf-8", errors="replace")
            return {"ok": False, "output": "", "error": err[-1500:]}
        r = subprocess.run([str(exe)], capture_output=True, timeout=timeout,
                           cwd=str(workdir))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "", "error": f"执行超时(>{timeout}s)"}
    out = (r.stdout or b"").decode("utf-8", errors="replace")
    err = (r.stderr or b"").decode("utf-8", errors="replace")
    return {"ok": r.returncode == 0,
            "output": (out + (("\n[错误] " + err) if err.strip() else ""))[-4000:],
            "error": None if r.returncode == 0 else err[-1500:]}


def run_code(code: str, lang: str = "python", timeout: int = None) -> dict:
    """按语言执行代码，统一返回 {ok, output, error}。

    缺运行时时 error 里带明确的安装指引，而不是含糊的失败。
    """
    lang = (lang or "python").strip().lower()
    tc = cfg()["testing"]
    timeout = timeout or tc["timeout"]

    if lang == "python":
        return run_python_code(code, timeout=timeout)

    spec = LANG_SPECS.get(lang)
    if not spec:
        return {"ok": False, "output": "",
                "error": "暂不支持该语言的代码执行，当前支持："
                         + "、".join(LANG_SPECS[k]["label"] for k in LANG_SPECS)}

    if not available_langs().get(lang, {}).get("available"):
        return {"ok": False, "output": "", "error": missing_runtime_hint(lang)}

    # ignore_cleanup_errors：Windows 上子进程（尤其 bash）退出后文件句柄
    # 释放有延迟，rmtree 抢在前面会抛 PermissionError，导致判题接口 500。
    # 清理失败不影响执行结果，临时目录交给系统回收即可。
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        wd = Path(d)
        if lang == "java":
            return _wrap_java(code, wd, timeout)
        if lang in ("javascript", "typescript"):
            return _wrap_node(code, wd, timeout, ts=(lang == "typescript"))
        if lang == "shell":
            return _wrap_shell(code, wd, timeout)
        if lang == "csharp":
            # 不传全局 timeout：C# 有自己的（更长的）超时，
            # 因为首次 dotnet run 要还原依赖，全局 12 秒在 CI 上必然超时
            return _wrap_csharp(code, wd)
        if lang == "go":
            # 同 C#：不传全局 timeout，Go 有自己的（首次建缓存较慢）
            return _wrap_go(code, wd)
        if lang == "rust":
            # 同 Go/C#：不传全局 timeout，Rust 有自己的（首次编译较慢）
            return _wrap_rust(code, wd)
        if lang in ("c", "cpp"):
            return _wrap_c(code, wd, timeout, cpp=(lang == "cpp"))
        return {"ok": False, "output": "", "error": f"未实现 {lang} 的执行器"}
