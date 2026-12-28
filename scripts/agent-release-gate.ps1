$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$frontend = Join-Path $root 'client\ui'
$node = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
$reports = Join-Path $root 'logs\agent-release-gate'
$env:PYTHONIOENCODING = 'utf-8'
$env:QTRADER_SQL_DB = 'QTrader_test'
$env:QTRADER_DISABLE_MCP = '1'

function Invoke-GateStep($label, $command, [string[]]$arguments) {
    Write-Host "检查：$label"
    & $command @arguments
    if ($LASTEXITCODE -ne 0) { throw "$label 未通过，退出码 $LASTEXITCODE。" }
}

Push-Location $root
try {
    Invoke-GateStep '现行行为用例断言' $python @(
        '-m', 'tests.eval.runner', '--skip-memory', '--report', $reports
    )
    Invoke-GateStep '正式用例契约' $python @('-m', 'tests.eval.runner', '--suite', 'outcomes', '--check-cases')
    Invoke-GateStep '独立路由用例契约' $python @(
        '-m', 'tests.eval.runner', '--suite', 'outcomes', '--check-cases',
        '--cases', 'tests/eval/cases/routing_regression_cases.json'
    )
    foreach ($cases in @('robustness_cases', 'dialogue_cases', 'recovery_cases', 'concurrent_reuse_cases')) {
        Invoke-GateStep "覆盖集契约 $cases" $python @(
            '-m', 'tests.eval.runner', '--suite', 'outcomes', '--check-cases',
            '--cases', "tests/eval/cases/$cases.json"
        )
    }
    $toolReport = Join-Path $reports ("tool-contracts-{0:yyyyMMdd-HHmmss-fffffff}.json" -f (Get-Date))
    Invoke-GateStep '内置工具输入输出评测' $python @('-m', 'tests.eval.tool_contracts', '--report', $toolReport)
    Invoke-GateStep '工具、路由、审批恢复、Trace 与 Spec 账本' $python @(
        '-m', 'pytest', '-q', '-rs', '-k', 'not configured-provider',
        'tests/test_action_registration.py', 'tests/test_agent_tools_patch.py', 'tests/test_regression.py', 'tests/test_tools_market_coverage.py',
        'tests/test_role_agents.py', 'tests/test_supervisor.py::TestRoleOnlyToolFilter',
        'tests/test_supervisor.py::TestActionLoopGuard',
        'tests/test_memory_tools.py::test_role_tool_pools',
        'tests/test_agent_memory.py::test_archive_sessions_with_extractor',
        'tests/test_mcp_registration.py::TestSearchFallbackChain', 'tests/test_mcp_registration.py::TestSearchDedup',
        'tests/test_mcp_registration.py::TestDdgsLevel', 'tests/test_tools_strategy_file_coverage.py::TestWebSearch',
        'tests/test_news_refresh.py', 'tests/test_qmt_shared_source.py', 'tests/test_qmt_fallback.py',
        'tests/test_qmt_shared_client.py', 'tests/test_qmt_shared_service.py',
        'tests/test_chat_subtasks.py', 'tests/test_chat_controls.py', 'tests/test_chat_track_dispatch.py', 'tests/test_chat_api_plan_preview.py',
        'tests/test_plan_prompt_fundamentals.py', 'tests/test_plan_workflow_route.py', 'tests/test_trade_plan_flow.py',
        'tests/test_trade_plan_tool.py', 'tests/test_trade_plan_chat_regression.py', 'tests/test_approval_gate.py', 'tests/test_plan_monitor.py',
        'tests/test_plan_review.py', 'tests/test_agent_observability.py', 'tests/test_trace_tree.py',
        'tests/test_log_redaction.py', 'tests/test_eval_report.py', 'tests/test_metrics_api.py',
        'tests/test_mcp_client.py::TestLoadMcpConfig::test_release_gate_does_not_read_configured_mcp',
        'tests/test_health_api.py', 'tests/test_spec_ledger.py', 'tests/eval/test_eval_harness.py',
        'tests/eval/test_autonomous_evidence.py',
        'tests/eval/test_outcome_pipeline.py', 'tests/eval/test_robustness.py',
        'tests/eval/test_domain_routes.py::test_domain_route_contracts', 'tests/test_execution_evidence.py',
        'tests/test_agently_execution_evidence.py', 'tests/test_ai_tools.py',
        'tests/test_market_review.py', 'tests/test_observability.py', 'tests/test_agent_call_storage.py',
        'tests/test_task_api.py', 'tests/test_tdx_daily_check_cache.py'
    )
    Set-Location $frontend
    Invoke-GateStep '前端验证配置类型' $node @('node_modules/typescript/bin/tsc', '--project', 'tsconfig.node.json', '--noEmit')
    Invoke-GateStep '前端类型' $node @('node_modules/vue-tsc/bin/vue-tsc.js', '--noEmit')
    Invoke-GateStep '前端交互回归与覆盖率' $node @('node_modules/vitest/vitest.mjs', 'run', '--coverage', '--maxWorkers=4')
    Invoke-GateStep '前端发布构建' $node @('node_modules/vite/bin/vite.js', 'build')
    Write-Host '确定性检查通过；真实数据源与人工复核按发布清单独立验收。'
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    Pop-Location
}
