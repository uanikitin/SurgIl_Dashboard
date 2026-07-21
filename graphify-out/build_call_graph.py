#!/usr/bin/env python3
"""
Гибридный граф проекта: Call Graph + Data Flow.

Выходные файлы:
  - call_graph.json      : функции → функции (кто кого вызывает)
  - data_flow.json       : dict-поля и их использование
  - template_vars.json   : переменные, передаваемые в Jinja-шаблоны
  - graph_hybrid.html    : интерактивная визуализация

Запуск:
  python graphify-out/build_call_graph.py [--root backend]
"""

import ast
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# ═══════════════════════════════════════════════════════════════════
# Конфигурация
# ═══════════════════════════════════════════════════════════════════

ROOT_DIR = Path(__file__).parent.parent
BACKEND_DIR = ROOT_DIR / "backend"
OUTPUT_DIR = ROOT_DIR / "graphify-out"

EXCLUDE_DIRS = {
    "__pycache__", ".git", ".venv", "venv", "node_modules",
    ".pytest_cache", ".mypy_cache", "migrations", "alembic",
}

# ═══════════════════════════════════════════════════════════════════
# AST Visitor для сбора информации
# ═══════════════════════════════════════════════════════════════════

class CodeAnalyzer(ast.NodeVisitor):
    """Собирает информацию о функциях, классах, вызовах и dict-доступах."""

    def __init__(self, module_name: str, source_lines: list[str]):
        self.module = module_name
        self.source_lines = source_lines

        # Результаты
        self.functions: list[dict] = []       # Определения функций
        self.classes: list[dict] = []         # Определения классов
        self.calls: list[dict] = []           # Вызовы функций
        self.dict_accesses: list[dict] = []   # Доступ к dict-полям
        self.template_renders: list[dict] = [] # Рендеры шаблонов
        self.imports: list[dict] = []         # Импорты

        # Контекст
        self._current_func = None
        self._current_class = None

    def _get_full_name(self, name: str) -> str:
        """Полное имя с учётом класса."""
        if self._current_class:
            return f"{self.module}.{self._current_class}.{name}"
        return f"{self.module}.{name}"

    def _get_source_context(self, node: ast.AST, context_lines: int = 1) -> str:
        """Получить строку исходного кода для узла."""
        try:
            start = max(0, node.lineno - 1)
            end = min(len(self.source_lines), node.lineno + context_lines)
            return "\n".join(self.source_lines[start:end]).strip()
        except:
            return ""

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            self.imports.append({
                "type": "import",
                "module": alias.name,
                "alias": alias.asname,
                "line": node.lineno,
            })
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        for alias in node.names:
            self.imports.append({
                "type": "from",
                "module": module,
                "name": alias.name,
                "alias": alias.asname,
                "line": node.lineno,
            })
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef):
        bases = []
        for base in node.bases:
            if isinstance(base, ast.Name):
                bases.append(base.id)
            elif isinstance(base, ast.Attribute):
                bases.append(ast.unparse(base))

        self.classes.append({
            "name": node.name,
            "full_name": f"{self.module}.{node.name}",
            "bases": bases,
            "line": node.lineno,
            "methods": [],
        })

        old_class = self._current_class
        self._current_class = node.name
        self.generic_visit(node)
        self._current_class = old_class

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._visit_function(node, is_async=True)

    def _visit_function(self, node, is_async: bool = False):
        # Собираем параметры
        params = []
        for arg in node.args.args:
            param = {"name": arg.arg}
            if arg.annotation:
                param["type"] = ast.unparse(arg.annotation)
            params.append(param)

        # Return type
        return_type = None
        if node.returns:
            return_type = ast.unparse(node.returns)

        func_info = {
            "name": node.name,
            "full_name": self._get_full_name(node.name),
            "params": params,
            "return_type": return_type,
            "is_async": is_async,
            "line": node.lineno,
            "docstring": ast.get_docstring(node),
        }

        self.functions.append(func_info)

        # Если это метод класса, добавляем в класс
        if self._current_class and self.classes:
            for cls in self.classes:
                if cls["name"] == self._current_class:
                    cls["methods"].append(node.name)
                    break

        # Посещаем тело функции
        old_func = self._current_func
        self._current_func = self._get_full_name(node.name)
        self.generic_visit(node)
        self._current_func = old_func

    def visit_Call(self, node: ast.Call):
        caller = self._current_func or f"{self.module}.<module>"

        # Определяем имя вызываемой функции
        callee = None
        call_type = "function"

        if isinstance(node.func, ast.Name):
            callee = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee = ast.unparse(node.func)
            # Проверяем dict-методы
            if node.func.attr in ("get", "pop", "setdefault"):
                self._track_dict_access(node, node.func.attr)
            # Проверяем template renders
            if node.func.attr in ("TemplateResponse", "render_template", "render"):
                self._track_template_render(node)

        if callee:
            self.calls.append({
                "caller": caller,
                "callee": callee,
                "line": node.lineno,
                "args_count": len(node.args),
            })

        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript):
        """Отслеживаем доступ по ключу: obj["key"]"""
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            self._track_dict_subscript(node, node.slice.value)
        self.generic_visit(node)

    def _track_dict_access(self, node: ast.Call, method: str):
        """Отслеживаем .get("key"), .pop("key")"""
        if not node.args:
            return

        key_node = node.args[0]
        if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
            key = key_node.value

            # Пытаемся определить объект
            obj_name = "?"
            if isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name):
                    obj_name = node.func.value.id
                elif isinstance(node.func.value, ast.Attribute):
                    obj_name = ast.unparse(node.func.value)

            self.dict_accesses.append({
                "caller": self._current_func or f"{self.module}.<module>",
                "object": obj_name,
                "key": key,
                "method": method,
                "line": node.lineno,
            })

    def _track_dict_subscript(self, node: ast.Subscript, key: str):
        """Отслеживаем obj["key"]"""
        obj_name = "?"
        if isinstance(node.value, ast.Name):
            obj_name = node.value.id
        elif isinstance(node.value, ast.Attribute):
            obj_name = ast.unparse(node.value)

        self.dict_accesses.append({
            "caller": self._current_func or f"{self.module}.<module>",
            "object": obj_name,
            "key": key,
            "method": "subscript",
            "line": node.lineno,
        })

    def _track_template_render(self, node: ast.Call):
        """Отслеживаем передачу переменных в шаблоны."""
        template_name = None
        context_vars = []

        # Первый аргумент — имя шаблона
        if node.args and isinstance(node.args[0], ast.Constant):
            template_name = node.args[0].value

        # Keyword arguments — переменные контекста
        for kw in node.keywords:
            if kw.arg:
                context_vars.append(kw.arg)

        # Если есть dict в аргументах
        for arg in node.args[1:]:
            if isinstance(arg, ast.Dict):
                for key in arg.keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        context_vars.append(key.value)

        if template_name:
            self.template_renders.append({
                "caller": self._current_func or f"{self.module}.<module>",
                "template": template_name,
                "variables": context_vars,
                "line": node.lineno,
            })


# ═══════════════════════════════════════════════════════════════════
# Сканирование файлов
# ═══════════════════════════════════════════════════════════════════

def get_module_name(file_path: Path, root: Path) -> str:
    """Преобразует путь файла в имя модуля Python."""
    rel_path = file_path.relative_to(root)
    parts = list(rel_path.parts)
    if parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def scan_python_files(root: Path) -> list[Path]:
    """Находит все .py файлы."""
    files = []
    for path in root.rglob("*.py"):
        # Пропускаем исключённые директории
        if any(excl in path.parts for excl in EXCLUDE_DIRS):
            continue
        files.append(path)
    return sorted(files)


def analyze_file(file_path: Path, root: Path) -> CodeAnalyzer | None:
    """Анализирует один Python-файл."""
    try:
        source = file_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(file_path))

        module_name = get_module_name(file_path, root)
        source_lines = source.splitlines()

        analyzer = CodeAnalyzer(module_name, source_lines)
        analyzer.visit(tree)

        return analyzer
    except SyntaxError as e:
        print(f"  [SKIP] {file_path}: SyntaxError at line {e.lineno}")
        return None
    except Exception as e:
        print(f"  [SKIP] {file_path}: {e}")
        return None


# ═══════════════════════════════════════════════════════════════════
# Построение графов
# ═══════════════════════════════════════════════════════════════════

def build_call_graph(analyzers: list[CodeAnalyzer]) -> dict:
    """Строит граф вызовов."""
    nodes = {}  # full_name → info
    edges = []  # (caller, callee)

    # Собираем все функции как узлы
    for a in analyzers:
        for func in a.functions:
            nodes[func["full_name"]] = {
                "type": "function",
                "name": func["name"],
                "module": a.module,
                "params": func["params"],
                "return_type": func["return_type"],
                "line": func["line"],
            }
        for cls in a.classes:
            nodes[cls["full_name"]] = {
                "type": "class",
                "name": cls["name"],
                "module": a.module,
                "bases": cls["bases"],
                "methods": cls["methods"],
                "line": cls["line"],
            }

    # Собираем рёбра (вызовы)
    all_func_names = set(nodes.keys())
    simple_names = {n.split(".")[-1]: n for n in all_func_names}

    for a in analyzers:
        for call in a.calls:
            caller = call["caller"]
            callee_raw = call["callee"]

            # Пытаемся разрешить callee
            callee = None
            if callee_raw in all_func_names:
                callee = callee_raw
            elif callee_raw in simple_names:
                callee = simple_names[callee_raw]
            elif "." in callee_raw:
                # Пробуем найти метод
                parts = callee_raw.split(".")
                method_name = parts[-1]
                if method_name in simple_names:
                    callee = simple_names[method_name]

            if callee and caller in all_func_names:
                edges.append({
                    "from": caller,
                    "to": callee,
                    "line": call["line"],
                })

    return {
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "total_functions": sum(1 for n in nodes.values() if n["type"] == "function"),
            "total_classes": sum(1 for n in nodes.values() if n["type"] == "class"),
            "total_edges": len(edges),
        }
    }


def build_data_flow(analyzers: list[CodeAnalyzer]) -> dict:
    """Строит граф потока данных (dict-поля)."""
    # Группируем по ключам
    key_usage = defaultdict(list)

    for a in analyzers:
        for access in a.dict_accesses:
            key = access["key"]
            key_usage[key].append({
                "caller": access["caller"],
                "object": access["object"],
                "method": access["method"],
                "module": a.module,
                "line": access["line"],
            })

    # Сортируем по частоте использования
    sorted_keys = sorted(key_usage.items(), key=lambda x: -len(x[1]))

    return {
        "keys": {k: v for k, v in sorted_keys},
        "stats": {
            "total_keys": len(key_usage),
            "total_accesses": sum(len(v) for v in key_usage.values()),
        }
    }


def build_template_vars(analyzers: list[CodeAnalyzer]) -> dict:
    """Строит карту переменных шаблонов."""
    template_vars = defaultdict(lambda: {"callers": [], "variables": set()})

    for a in analyzers:
        for render in a.template_renders:
            tpl = render["template"]
            template_vars[tpl]["callers"].append({
                "function": render["caller"],
                "line": render["line"],
            })
            template_vars[tpl]["variables"].update(render["variables"])

    # Конвертируем set в list для JSON
    result = {}
    for tpl, info in template_vars.items():
        result[tpl] = {
            "callers": info["callers"],
            "variables": sorted(info["variables"]),
        }

    return {
        "templates": result,
        "stats": {
            "total_templates": len(result),
            "total_variables": sum(len(t["variables"]) for t in result.values()),
        }
    }


# ═══════════════════════════════════════════════════════════════════
# HTML визуализация
# ═══════════════════════════════════════════════════════════════════

def generate_html(call_graph: dict, data_flow: dict, template_vars: dict) -> str:
    """Генерирует HTML с интерактивной визуализацией."""

    # Подготовка данных для vis.js
    nodes_data = []
    edges_data = []

    # Группируем узлы по модулям
    modules = defaultdict(list)
    for full_name, info in call_graph["nodes"].items():
        modules[info["module"]].append(full_name)

    # Цвета для модулей
    module_colors = {}
    colors = ["#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231",
              "#911eb4", "#46f0f0", "#f032e6", "#bcf60c", "#fabebe"]
    for i, mod in enumerate(sorted(modules.keys())):
        module_colors[mod] = colors[i % len(colors)]

    # Создаём узлы
    for full_name, info in call_graph["nodes"].items():
        node = {
            "id": full_name,
            "label": info["name"],
            "title": f"{full_name}\n{info['type']}\nline {info['line']}",
            "color": module_colors[info["module"]],
            "group": info["module"],
        }
        if info["type"] == "class":
            node["shape"] = "box"
        nodes_data.append(node)

    # Создаём рёбра
    for edge in call_graph["edges"]:
        edges_data.append({
            "from": edge["from"],
            "to": edge["to"],
            "arrows": "to",
        })

    # Статистика для sidebar
    top_keys = list(data_flow["keys"].items())[:20]
    top_templates = list(template_vars["templates"].items())[:10]

    html = f'''<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <title>SurgIl Dashboard — Hybrid Code Graph</title>
    <script src="https://unpkg.com/vis-network/standalone/umd/vis-network.min.js"></script>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; }}
        .container {{ display: flex; height: 100vh; }}
        .sidebar {{
            width: 320px;
            background: #1a1a2e;
            color: #eee;
            padding: 16px;
            overflow-y: auto;
        }}
        .sidebar h2 {{ font-size: 14px; margin: 16px 0 8px; color: #ffd700; }}
        .sidebar h2:first-child {{ margin-top: 0; }}
        .stat {{ font-size: 12px; margin: 4px 0; }}
        .stat-value {{ color: #4fc3f7; }}
        .key-item {{
            font-size: 11px;
            padding: 4px 8px;
            background: #16213e;
            margin: 2px 0;
            border-radius: 4px;
            cursor: pointer;
        }}
        .key-item:hover {{ background: #0f3460; }}
        .key-name {{ color: #f9ca24; }}
        .key-count {{ color: #888; float: right; }}
        .graph {{ flex: 1; }}
        #network {{ width: 100%; height: 100%; }}
        .legend {{
            position: absolute;
            bottom: 16px;
            right: 16px;
            background: rgba(0,0,0,0.8);
            color: #fff;
            padding: 12px;
            border-radius: 8px;
            font-size: 11px;
        }}
        .legend-item {{ display: flex; align-items: center; margin: 4px 0; }}
        .legend-color {{
            width: 12px;
            height: 12px;
            border-radius: 2px;
            margin-right: 8px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="sidebar">
            <h2>📊 Статистика</h2>
            <div class="stat">Функций: <span class="stat-value">{call_graph["stats"]["total_functions"]}</span></div>
            <div class="stat">Классов: <span class="stat-value">{call_graph["stats"]["total_classes"]}</span></div>
            <div class="stat">Связей: <span class="stat-value">{call_graph["stats"]["total_edges"]}</span></div>
            <div class="stat">Dict-ключей: <span class="stat-value">{data_flow["stats"]["total_keys"]}</span></div>
            <div class="stat">Шаблонов: <span class="stat-value">{template_vars["stats"]["total_templates"]}</span></div>

            <h2>🔑 Top Dict Keys</h2>
            {"".join(f'<div class="key-item"><span class="key-name">{k}</span><span class="key-count">{len(v)}</span></div>' for k, v in top_keys)}

            <h2>📄 Templates</h2>
            {"".join(f'<div class="key-item"><span class="key-name">{t}</span><span class="key-count">{len(info["variables"])} vars</span></div>' for t, info in top_templates)}
        </div>
        <div class="graph">
            <div id="network"></div>
        </div>
    </div>

    <div class="legend">
        <div style="margin-bottom: 8px; font-weight: bold;">Модули:</div>
        {"".join(f'<div class="legend-item"><div class="legend-color" style="background:{c}"></div>{m}</div>' for m, c in list(module_colors.items())[:8])}
    </div>

    <script>
        const nodes = new vis.DataSet({json.dumps(nodes_data)});
        const edges = new vis.DataSet({json.dumps(edges_data)});

        const container = document.getElementById('network');
        const data = {{ nodes, edges }};
        const options = {{
            physics: {{
                enabled: true,
                solver: 'forceAtlas2Based',
                forceAtlas2Based: {{
                    gravitationalConstant: -50,
                    centralGravity: 0.01,
                    springLength: 100,
                    springConstant: 0.08,
                }},
                stabilization: {{ iterations: 150 }},
            }},
            nodes: {{
                shape: 'dot',
                size: 16,
                font: {{ size: 12, color: '#333' }},
            }},
            edges: {{
                smooth: {{ type: 'continuous' }},
                color: {{ color: '#888', opacity: 0.6 }},
            }},
            interaction: {{
                hover: true,
                tooltipDelay: 100,
            }},
        }};

        const network = new vis.Network(container, data, options);
    </script>
</body>
</html>'''

    return html


# ═══════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("Hybrid Code Graph Builder")
    print("=" * 60)

    # Определяем корневую директорию
    root = BACKEND_DIR
    if len(sys.argv) > 1:
        root = Path(sys.argv[1])

    print(f"\n📁 Сканирование: {root}")

    # Находим файлы
    files = scan_python_files(root)
    print(f"   Найдено .py файлов: {len(files)}")

    # Анализируем файлы
    print("\n🔍 Анализ файлов...")
    analyzers = []
    for f in files:
        analyzer = analyze_file(f, ROOT_DIR)
        if analyzer:
            analyzers.append(analyzer)
            funcs = len(analyzer.functions)
            calls = len(analyzer.calls)
            if funcs > 0 or calls > 10:
                print(f"   {f.relative_to(ROOT_DIR)}: {funcs} func, {calls} calls")

    print(f"\n   Успешно проанализировано: {len(analyzers)} файлов")

    # Строим графы
    print("\n📊 Построение графов...")

    call_graph = build_call_graph(analyzers)
    print(f"   Call Graph: {call_graph['stats']['total_functions']} функций, "
          f"{call_graph['stats']['total_edges']} связей")

    data_flow = build_data_flow(analyzers)
    print(f"   Data Flow: {data_flow['stats']['total_keys']} уникальных ключей, "
          f"{data_flow['stats']['total_accesses']} использований")

    template_vars = build_template_vars(analyzers)
    print(f"   Templates: {template_vars['stats']['total_templates']} шаблонов, "
          f"{template_vars['stats']['total_variables']} переменных")

    # Сохраняем JSON
    OUTPUT_DIR.mkdir(exist_ok=True)

    with open(OUTPUT_DIR / "call_graph.json", "w", encoding="utf-8") as f:
        json.dump(call_graph, f, ensure_ascii=False, indent=2)

    with open(OUTPUT_DIR / "data_flow.json", "w", encoding="utf-8") as f:
        json.dump(data_flow, f, ensure_ascii=False, indent=2)

    with open(OUTPUT_DIR / "template_vars.json", "w", encoding="utf-8") as f:
        json.dump(template_vars, f, ensure_ascii=False, indent=2)

    print(f"\n💾 Сохранено:")
    print(f"   - {OUTPUT_DIR / 'call_graph.json'}")
    print(f"   - {OUTPUT_DIR / 'data_flow.json'}")
    print(f"   - {OUTPUT_DIR / 'template_vars.json'}")

    # Генерируем HTML
    html = generate_html(call_graph, data_flow, template_vars)
    html_path = OUTPUT_DIR / "graph_hybrid.html"
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"   - {html_path}")

    print("\n✅ Готово!")
    print(f"   Открыть визуализацию: open {html_path}")


if __name__ == "__main__":
    main()
