#!/usr/bin/env bash
# 在你自己的终端里运行本脚本，Codex 会继承你当前终端的网络/代理环境。
# 用法：cd ~/Documents/src/llmwiki-mcp-proxy && bash scripts/run-codex-in-terminal.sh
set -euo pipefail

CODEX="/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
PROJ="/Users/kuangyue/Documents/src/llmwiki-mcp-proxy"
PROMPT_FILE="/tmp/llmwiki_proxy_codex_prompt.txt"
LOG_FILE="/tmp/llmwiki_proxy_codex_run.log"
LAST_FILE="/tmp/llmwiki_proxy_codex_last.txt"

cat > "$PROMPT_FILE" <<'PROMPT'
请在这个项目里实现 llmwiki-mcp-proxy（感知式 MCP 路由代理）。

第一步：完整阅读 docs/HANDOFF.md、README.md、docs/llmwiki-internals.md、config/backends.example.yaml。HANDOFF 是权威规格，里面有架构、选型、分阶段计划、技术坑和验收清单，务必严格遵守。

你的任务：
1. 按 HANDOFF 第 6 节实施 Phase 0（骨架/依赖/配置加载）、Phase 1（单后端透明转发, MCP server + session + SSE）、Phase 2（多后端 knowledge_base 路由 + list_knowledge_bases/guide 聚合）、Phase 3（健壮性 + Dockerfile/compose 部署编排）。
2. 重点处理 HANDOFF 第 5 节的三个难点：双 session 管理、SSE 流透传、工具清单一致性。llmwiki local 的 MCP 是 stateful 的，别把它当无状态处理。
3. 运行环境：本机可能有 Python 依赖，用 uv 或 pip 安装 mcp/httpx/pyyaml/uvicorn（网络可用）。若无法联网，在报告里说明并给出依赖清单。
4. 本地已有 llmwiki 实例在 127.0.0.1:3000/mcp（slug 目前是 workspace）可用于 Phase 1 自测；也可用 mock 后端做单元测试。
5. 写关键的单元测试/自测脚本，证明路由与聚合逻辑正确。
6. 完成后更新 README 为真实的安装/运行/配置说明，并把所有改动 commit 到 git（当前分支 main）。

交付报告请写清楚：实现了哪些 Phase、每个 Phase 的关键文件路径、自测方法与结果、已知限制、需要 WorkBuddy 配合的验收操作。遇到规格与实测冲突,以实测为准并在报告中指出。不要修改 llmwiki 源码,不要碰它的 SQLite 数据。
PROMPT

echo ">>> 工作目录: $PROJ"
echo ">>> 开始 Codex（日志: $LOG_FILE）"
echo ">>> 如果报 sandbox-exec / Operation not permitted，把下面的 -s workspace-write 改成 --dangerously-bypass-approvals-and-sandbox"

cd "$PROJ"
"$CODEX" exec \
  -C "$PROJ" \
  -s workspace-write \
  --skip-git-repo-check \
  -c 'mcp_servers={}' \
  --output-last-message "$LAST_FILE" \
  "$(cat "$PROMPT_FILE")" 2>&1 | tee "$LOG_FILE"

echo ">>> Codex 结束。最终报告: $LAST_FILE"
echo ">>> 项目 git 状态:"
git -C "$PROJ" log --oneline -3
git -C "$PROJ" status --short
