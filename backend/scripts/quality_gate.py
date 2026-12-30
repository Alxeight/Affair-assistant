"""M5 质量门禁（FR-OPS-04）—— 零新依赖，只用标准库 + 已装的 pytest/coverage。

跑四件事，任一硬失败即退出码非 0：

    ① 全量测试必须全绿，且用例数不得少于基线（防止删测试凑绿）
    ② 全模块覆盖率 ≥ 阈值（默认 85%，规格下限 70%）
    ③ 启动自检（selfcheck 工具集）
    ④ AST 静态检查（12 类规则，分 BLOCK / WARN 两级）

为什么不用 ruff：
    项目约定不引入额外依赖。ruff 的价值集中在第 ④ 项，而这一项对 M5 的真实作用
    是「别在改排序/解析/备份时写坏东西」—— 用标准库 ast 足够覆盖高频问题，
    且能实现 ruff 不做的两条：测试数不得减少、覆盖率采集范围必须完整。

用法：
    python scripts/quality_gate.py                # 全量门禁
    python scripts/quality_gate.py --fast         # 跳过测试，只跑静态检查
    python scripts/quality_gate.py --update-baseline   # 用例数增加后刷新基线
    python scripts/quality_gate.py --threshold 80 # 临时降低覆盖率阈值
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
BASELINE_FILE = BASE_DIR / ".gate_baseline.json"

# 交付范围：这些目录/文件必须被覆盖率采集，漏一个就等于「有代码没被测试」
SCAN_DIRS: tuple[str, ...] = ("core", "gateway", "affairs", "meeting", "notes", "ops", "selfcheck", "scripts")
SCAN_FILES: tuple[str, ...] = ("app.py", "run.py")

# 静态检查跳过：迁移脚本是自动生成的历史文件，第三方与虚拟环境不扫
SKIP_DIRS: frozenset[str] = frozenset({
    ".venv", "venv", "__pycache__", "migrations", "node_modules", ".git", "data", "logs",
})

MAX_LINE = 120
MAX_PRINT_REPORT = 12      # 每类问题最多打印几条


@dataclass
class Issue:
    severity: str          # BLOCK | WARN
    rule: str
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"  [{self.severity}] {self.rule:22} {self.path}:{self.line}  {self.message}"


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)
    files: int = 0

    def add(self, severity: str, rule: str, path: Path, line: int, message: str) -> None:
        self.issues.append(
            Issue(severity, rule, str(path.relative_to(BASE_DIR)), line, message)
        )

    @property
    def blocks(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "BLOCK"]

    @property
    def warns(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "WARN"]


# ---------------------------------------------------------------------------
# 静态检查
# ---------------------------------------------------------------------------
SECRET_NAME = re.compile(r"(api_key|apikey|token|secret|password|passwd|authorization)", re.I)
SECRET_VALUE = re.compile(r"^(sk-|[A-Za-z0-9_\-]{24,})$")
DANGEROUS_CALLS: frozenset[str] = frozenset({"eval", "exec", "os.system", "pickle.loads", "marshal.loads"})
SQL_EXEC_HINT = re.compile(r"\.(execute|executemany|text)\s*\(\s*(f[\"']|[\"'][^\"']*%|[\"'][^\"']*\+)")


def _targets() -> list[Path]:
    out: list[Path] = []
    for d in SCAN_DIRS:
        root = BASE_DIR / d
        if root.is_dir():
            for p in root.rglob("*.py"):
                if not any(part in SKIP_DIRS for part in p.parts):
                    out.append(p)
    for f in SCAN_FILES:
        p = BASE_DIR / f
        if p.exists():
            out.append(p)
    return sorted(set(out))


def _noqa_lines(source: str) -> set[int]:
    return {
        i for i, line in enumerate(source.splitlines(), start=1) if "noqa" in line
    }


def _check_syntax(report: Report, path: Path, source: str) -> ast.Module | None:
    lines = source.splitlines()
    for i, line in enumerate(lines, start=1):
        if line.rstrip() != line:
            report.add("WARN", "trailing-whitespace", path, i, "行尾有空白")
        if len(line) > MAX_LINE:
            report.add("WARN", "line-too-long", path, i, f"{len(line)} 字符 > {MAX_LINE}")
        if "\t" in line and line.startswith(" "):
            report.add("WARN", "mixed-indent", path, i, "空格与 Tab 混用")
    if not source.endswith("\n"):
        report.add("WARN", "no-final-newline", path, len(lines) or 1, "文件末尾缺换行")
    try:
        return ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        report.add("BLOCK", "syntax-error", path, exc.lineno or 0, str(exc.msg))
        return None


def _check_tree(report: Report, path: Path, source: str, tree: ast.Module) -> None:
    noqa = _noqa_lines(source)
    rel_parts = path.relative_to(BASE_DIR).parts
    in_package = rel_parts[0] in {"core", "gateway", "affairs", "meeting", "notes", "ops", "selfcheck"}
    # 控制台格式化器与命令行入口本来就用 print，不算「误用」
    print_allowed = (
        not in_package
        or path.name in ("logging.py", "__main__.py", "cli.py", "run.py")
        or path.name.startswith("_")
    )
    imported: dict[str, int] = {}      # 本地名 -> 行号
    used: set[str] = set()
    assigned: dict[str, int] = {}
    exported: set[str] = set()
    # 格式说明符（{x:>5} 里的 ">5"）在 AST 里也是 JoinedStr，会误判成「无用 f-string」
    format_specs = {
        id(n.format_spec)
        for n in ast.walk(tree)
        if isinstance(n, ast.FormattedValue) and n.format_spec is not None
    }
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            if isinstance(node.value, (ast.List, ast.Tuple)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        exported.add(elt.value)

    for node in ast.walk(tree):
        # 收集使用
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                used.add(node.id)
        elif isinstance(node, ast.Attribute):
            cur: ast.AST = node
            while isinstance(cur, ast.Attribute):
                cur = cur.value
            if isinstance(cur, ast.Name):
                used.add(cur.id)

        # 裸 except / 静默吞异常
        if isinstance(node, ast.ExceptHandler):
            if node.lineno in noqa:
                continue
            if node.type is None:
                report.add("BLOCK", "bare-except", path, node.lineno, "裸 except 会吞掉 KeyboardInterrupt")
            elif (
                isinstance(node.type, ast.Name)
                and node.type.id in ("Exception", "BaseException")
                and len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
            ):
                report.add("BLOCK", "silent-except", path, node.lineno, "except ...: pass 静默吞异常")

        # 可变默认参数
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    report.add(
                        "BLOCK", "mutable-default", path, default.lineno,
                        f"{node.name}() 的默认参数是可变对象",
                    )

        # == None / != None
        if isinstance(node, ast.Compare):
            if node.lineno in noqa:
                continue
            for op, comp in zip(node.ops, node.comparators):
                if isinstance(comp, ast.Constant) and comp.value is None and isinstance(op, (ast.Eq, ast.NotEq)):
                    report.add("WARN", "eq-none", path, node.lineno, "应使用 is / is not None")

        # f-string 无占位符
        if isinstance(node, ast.JoinedStr) and id(node) not in format_specs:
            if node.lineno in noqa:
                continue
            if not any(isinstance(v, ast.FormattedValue) for v in node.values):
                report.add("WARN", "useless-fstring", path, node.lineno, "f-string 没有占位符")

        # 危险调用
        if isinstance(node, ast.Call):
            fn = node.func
            name = ""
            if isinstance(fn, ast.Name):
                name = fn.id
            elif isinstance(fn, ast.Attribute):
                base = fn.value
                if isinstance(base, ast.Name):
                    name = f"{base.id}.{fn.attr}"
            if name in DANGEROUS_CALLS and node.lineno not in noqa:
                report.add("BLOCK", "dangerous-call", path, node.lineno, f"禁止使用 {name}()")
            if (
                isinstance(fn, ast.Name)
                and fn.id == "print"
                and not print_allowed
                and node.lineno not in noqa
            ):
                report.add("WARN", "print-stat", path, node.lineno, "生产代码应走 logger 而非 print")

        # 未使用的局部变量（只查函数体首层，避免嵌套推断误报）
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    for t in stmt.targets:
                        if isinstance(t, ast.Name) and t.id != "_":
                            assigned.setdefault(t.id, stmt.lineno)

    # import 收集（__future__ 是编译指令，不算未使用）
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                local = a.asname or a.name.split(".")[0]
                imported[local] = node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            for a in node.names:
                if a.name == "*":
                    continue
                imported[a.asname or a.name] = node.lineno

    for name, line in imported.items():
        # 包 __init__ 的 re-export（写进 __all__ 的）不算未使用
        if name in exported:
            continue
        if name not in used and line not in noqa:
            report.add("WARN", "unused-import", path, line, f"未使用的导入 {name}")

    for name, line in assigned.items():
        if name not in used and line not in noqa:
            report.add("WARN", "unused-var", path, line, f"赋值后未使用 {name}")

    # SQL 拼接 / 硬编码密钥（文本级，AST 抓不到 f-string 内容以外的形态）
    for i, line in enumerate(source.splitlines(), start=1):
        if i in noqa or line.lstrip().startswith("#"):
            continue
        if SQL_EXEC_HINT.search(line):
            # 运维脚本里的表名插值是受控常量；包内代码一律 BLOCK
            report.add(
                "BLOCK" if in_package else "WARN",
                "sql-string-format", path, i,
                "SQL 使用 f-string/格式化/拼接，改用具名参数",
            )
        m = re.search(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*[\"']([^\"']+)[\"']", line)
        if m and SECRET_NAME.search(m.group(1)) and SECRET_VALUE.match(m.group(2)):
            report.add("BLOCK", "hardcoded-secret", path, i, f"{m.group(1)} 疑似硬编码密钥")


def run_static() -> Report:
    report = Report()
    for path in _targets():
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        report.files += 1
        tree = _check_syntax(report, path, source)
        if tree is not None:
            _check_tree(report, path, source, tree)
    return report


# ---------------------------------------------------------------------------
# 覆盖率采集范围必须完整（M4 交付时漏了 4 个包，导致 87% 只在手动加参数时成立）
# ---------------------------------------------------------------------------
def check_coverage_scope() -> list[str]:
    problems: list[str] = []
    pyproject = BASE_DIR / "pyproject.toml"
    if not pyproject.exists():
        return ["缺少 pyproject.toml"]
    text = pyproject.read_text(encoding="utf-8")
    m = re.search(r"\[tool\.coverage\.run\](.*?)(\n\[|\Z)", text, re.S)
    if not m:
        return ["pyproject.toml 缺少 [tool.coverage.run]"]
    block = m.group(1)
    for pkg in ("core", "gateway", "affairs", "meeting", "notes", "ops"):
        if not (BASE_DIR / pkg).is_dir():
            continue
        if f'"{pkg}"' not in block:
            problems.append(f"覆盖率采集范围漏了 {pkg}/")
    return problems


# ---------------------------------------------------------------------------
# 测试 + 覆盖率
# ---------------------------------------------------------------------------
def run_pytest(threshold: float) -> tuple[bool, int, float, str]:
    cmd = [
        sys.executable, "-m", "pytest", "--tb=short",
        "--cov=core", "--cov=gateway", "--cov=affairs", "--cov=meeting",
        "--cov=notes", "--cov=selfcheck", "--cov=app",
        "--cov-report=",
    ]
    started = time.perf_counter()
    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True)
    elapsed = time.perf_counter() - started
    output = (proc.stdout or "") + (proc.stderr or "")
    passed = sum(int(n) for n in re.findall(r"(\d+) passed", output))

    pct = 0.0
    try:
        import coverage as cov_mod

        cov_file = BASE_DIR / ".coverage"
        if cov_file.exists():
            cov = cov_mod.Coverage(data_file=str(cov_file))
            cov.load()
            buf = io.StringIO()
            pct = float(cov.report(file=buf, show_missing=False))
    except Exception as exc:  # noqa: BLE001
        output += f"\n[coverage] 读取失败：{exc}"

    ok = proc.returncode == 0 and pct >= threshold
    return ok, passed, pct, output + f"\n[耗时] {elapsed:.1f}s"


def run_selfcheck() -> tuple[bool, str]:
    """启动自检：临时库上跑真实启动序列 + 三个工具调用（见 scripts/smoke_boot.py）。"""
    proc = subprocess.run(
        [sys.executable, str(BASE_DIR / "scripts" / "smoke_boot.py")],
        cwd=BASE_DIR, capture_output=True, text=True,
    )
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0, out.splitlines()[-1] if out else "(无输出)"


# ---------------------------------------------------------------------------
def load_baseline() -> dict:
    if BASELINE_FILE.exists():
        try:
            return json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M5 质量门禁")
    ap.add_argument("--fast", action="store_true", help="跳过测试，只做静态检查")
    ap.add_argument("--threshold", type=float, default=85.0, help="覆盖率阈值（%%）")
    ap.add_argument("--update-baseline", action="store_true", help="用本次结果刷新基线")
    ap.add_argument("--verbose", action="store_true", help="打印 WARN 明细（默认只给数量）")
    args = ap.parse_args(argv)

    baseline = load_baseline()
    failures: list[str] = []

    print("=" * 72)
    print("M5 质量门禁")
    print("=" * 72)

    # ① 静态检查
    print("\n[4/4] 静态检查（AST）…")
    report = run_static()
    print(f"  扫描 {report.files} 个文件，BLOCK {len(report.blocks)} 项，WARN {len(report.warns)} 项")
    for sev in ("BLOCK", "WARN"):
        group = report.blocks if sev == "BLOCK" else report.warns
        if not group:
            continue
        by_rule: dict[str, list[Issue]] = {}
        for i in group:
            by_rule.setdefault(i.rule, []).append(i)
        for rule, items in sorted(by_rule.items(), key=lambda kv: -len(kv[1])):
            print(f"  · {rule}（{len(items)}）")
            if sev == "WARN" and not args.verbose:
                continue
            for i in items[:MAX_PRINT_REPORT]:
                print(f"      {i.path}:{i.line}  {i.message}")
            if len(items) > MAX_PRINT_REPORT:
                print(f"      …另有 {len(items) - MAX_PRINT_REPORT} 条")
    if report.blocks:
        failures.append(f"静态检查存在 {len(report.blocks)} 个 BLOCK 问题")

    # ① 覆盖率采集范围
    scope_problems = check_coverage_scope()
    if scope_problems:
        print("\n[!] 覆盖率采集范围不完整：")
        for p in scope_problems:
            print(f"  · {p}")
        failures.append("覆盖率采集范围不完整")

    passed = 0
    pct = 0.0
    if not args.fast:
        print(f"\n[1/4] 测试 + 覆盖率（阈值 {args.threshold:.0f}%）…")
        ok, passed, pct, output = run_pytest(args.threshold)
        tail = [ln for ln in output.strip().splitlines() if ln.strip()][-6:]
        for ln in tail:
            print(f"  {ln}")
        print(f"  用例 {passed} 个，覆盖率 {pct:.2f}%")
        if not ok:
            failures.append(f"测试或覆盖率未达标（passed={passed}, cov={pct:.2f}%）")

        base_tests = int(baseline.get("tests", 0))
        if base_tests and passed < base_tests:
            print(f"  [!] 用例数从 {base_tests} 降到 {passed}，疑似删测试凑绿")
            failures.append(f"用例数减少：{base_tests} → {passed}")

        print("\n[2/4] 启动自检…")
        sc_ok, sc_out = run_selfcheck()
        print("  " + ("通过" if sc_ok else f"失败：{sc_out.strip()[:400]}"))
        if not sc_ok:
            failures.append("启动自检失败")

    if args.update_baseline and passed:
        BASELINE_FILE.write_text(
            json.dumps(
                {"tests": passed, "coverage": round(pct, 2), "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                ensure_ascii=False, indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        print(f"\n[baseline] 已刷新：{passed} 个用例 / {pct:.2f}%")

    print("\n" + "-" * 72)
    if failures:
        print("门禁未通过：")
        for f in failures:
            print(f"  ✗ {f}")
        return 1
    print(f"门禁通过：{passed or '—'} 个用例 / 覆盖率 {pct:.2f}% / 静态检查 BLOCK 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
