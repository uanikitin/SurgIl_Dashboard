#!/usr/bin/env bash
# UserPromptSubmit hook: напоминание про knowledge-граф (graphify-out/).
# 1) Всегда напоминает свериться с графом перед задачей.
# 2) Проверяет свежесть: если код менялся после сборки графа — просит обновить.
# Вывод — JSON с additionalContext для Claude Code.

set -euo pipefail

DIR="${CLAUDE_PROJECT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
GRAPH="$DIR/graphify-out/graph.json"

if [[ ! -f "$GRAPH" ]]; then
  MSG="ГРАФ: graphify-out/ отсутствует — построй граф через /graphify перед серьёзной работой по коду."
else
  # сколько исходников новее графа
  STALE=$(find "$DIR/backend" -name '*.py' -newer "$GRAPH" 2>/dev/null | wc -l | tr -d ' ')
  BASE="ГРАФ: перед задачей сверяйся с graphify-out/ (graph.json, GRAPH_REPORT.md) — это карта кода."
  if [[ "${STALE:-0}" -gt 0 ]]; then
    MSG="$BASE ⚠️ Граф УСТАРЕЛ: $STALE .py-файлов изменено после сборки. Обнови через /graphify перед тем как полагаться на граф."
  else
    MSG="$BASE Граф актуален."
  fi
fi

python3 -c "import json,sys; print(json.dumps({'hookSpecificOutput':{'hookEventName':'UserPromptSubmit','additionalContext':sys.argv[1]}}, ensure_ascii=False))" "$MSG"
