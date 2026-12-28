param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'stop', 'restart')]
    [string]$Action
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$frontend = Join-Path $root 'client\ui'
$logs = Join-Path $root 'logs'
$statePath = Join-Path $logs 'local-services.json'
$lockPath = Join-Path $logs 'local-services.lock'

function Save-State {
    $temporary = "$statePath.tmp"
    $state | ConvertTo-Json | Set-Content -LiteralPath $temporary -Encoding UTF8
    if ([System.IO.File]::Exists($statePath)) {
        [System.IO.File]::Replace($temporary, $statePath, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [System.IO.File]::Move($temporary, $statePath)
    }
}

function Get-OwnedProcess($record) {
    if ($null -eq $record) { return }
    $process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($process -and !$process.HasExited -and $process.StartTime.ToFileTimeUtc().ToString() -eq $record.started) {
        return $process
    }
}

function Stop-OwnedServices {
    foreach ($key in @('frontend', 'backend')) {
        foreach ($record in @($state[$key], $state[$key + 'Listener'])) {
            $process = Get-OwnedProcess $record
            if (!$process) { continue }
            # Python 虚拟环境在 Windows 上可能由启动进程转发给子进程。
            $ErrorActionPreference = 'Continue'
            & "$env:SystemRoot\System32\taskkill.exe" /F /T /PID $process.Id 2>&1 | Out-Null
            $ErrorActionPreference = 'Stop'
            if ((Get-OwnedProcess $record) -and !$process.WaitForExit(5000)) {
                throw "无法关闭本目录的服务进程 PID=$($process.Id)。"
            }
        }
        $state[$key] = $null
        $state[$key + 'Listener'] = $null
        Save-State
    }
}

function New-ServiceRecord($process) {
    return @{ id = $process.Id; started = $process.StartTime.ToFileTimeUtc().ToString() }
}

function Start-OwnedService($key, $command, $arguments, $directory) {
    $process = Start-Process -FilePath $command -ArgumentList $arguments -WorkingDirectory $directory `
        -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "$key.stdout.log") `
        -RedirectStandardError (Join-Path $logs "$key.stderr.log") -PassThru
    if ($process.HasExited) { throw "$key 启动失败，请检查 logs/$key.stderr.log。" }
    $state[$key] = New-ServiceRecord $process
    Save-State
}

function Start-BackendService {
    # 旧终端可能未继承 Windows 后来配置的变量。仅在启动后端时补齐缺失的值。
    $imported = @()
    try {
        foreach ($name in @('TAVILY_API_KEY', 'DEEPSEEK_API_KEY', 'SILICONFLOW_API_KEY', 'DASHSCOPE_API_KEY')) {
            if ([Environment]::GetEnvironmentVariable($name, 'Process')) { continue }
            $value = [Environment]::GetEnvironmentVariable($name, 'User')
            if (!$value) { $value = [Environment]::GetEnvironmentVariable($name, 'Machine') }
            if (!$value) { continue }
            [Environment]::SetEnvironmentVariable($name, $value, 'Process')
            $imported += $name
        }
        Start-OwnedService 'backend' $python '-u -m client.app.server' $root
    } finally {
        foreach ($name in $imported) {
            [Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
    }
}

function Get-HealthyListener($key, $address, $port, $url) {
    $rootProcess = Get-OwnedProcess $state[$key]
    if (!$rootProcess) { return }
    $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
    if ($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne $address) { return }
    $listenerId = $listeners[0].OwningProcess
    if ($listenerId -ne $rootProcess.Id) {
        $listener = Get-CimInstance Win32_Process -Filter "ProcessId=$listenerId"
        if ($listener.ParentProcessId -ne $rootProcess.Id) { return }
    }
    try {
        $response = Invoke-RestMethod -Uri $url -TimeoutSec 2
    } catch {
        return
    }
    if ($response.status -ne 'ok') { return }
    if (($response.mode -eq 'recovery_read_only') -ne $recoveryMode) { return }
    return Get-Process -Id $listenerId -ErrorAction SilentlyContinue
}

function Wait-Service($key, $address, $port, $url) {
    $timeout = [DateTime]::UtcNow.AddSeconds(90)
    do {
        if (!(Get-OwnedProcess $state[$key])) { break }
        $listener = Get-HealthyListener $key $address $port $url
        if ($listener) {
            $state[$key + 'Listener'] = New-ServiceRecord $listener
            Save-State
            return
        }
        Start-Sleep -Milliseconds 400
    } while ([DateTime]::UtcNow -lt $timeout)
    throw "$key 未通过健康检查，请查看 logs/$key.stderr.log 和 logs/$key.stdout.log。"
}

$lock = $null
try {
    New-Item -Path $logs -ItemType Directory -Force | Out-Null
    try {
        $lock = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
    } catch [System.IO.IOException] {
        throw '当前目录已有启停操作，请等待完成后再试。'
    }
    $state = @{ root = $root }
    if (Test-Path -LiteralPath $statePath) {
        $saved = Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($saved.root -eq $root) {
            foreach ($key in @('frontend', 'backend', 'frontendListener', 'backendListener')) {
                $state[$key] = $saved.$key
            }
        }
    }

    if ($Action -eq 'stop') {
        Stop-OwnedServices
        Write-Output '已关闭当前目录由一键启动管理的服务。'
        exit 0
    }

    $vite = Join-Path $frontend 'node_modules\vite\bin\vite.js'
    if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw '请先创建 .venv 并安装后端依赖。' }
    Push-Location $root
    try {
        $config = & $python -m client.app.server --check-config
        if ($LASTEXITCODE -ne 0) { throw '服务配置校验未通过。' }
        $config = $config | ConvertFrom-Json
    } finally {
        Pop-Location
    }
    $backendHost = if ($config.host -eq '::1') { '[::1]' } else { $config.host }
    $backendUrl = "http://${backendHost}:$($config.port)"
    $frontendUrl = "http://127.0.0.1:$($config.frontend_port)"
    $recoveryMode = $config.mode -eq 'recovery_read_only'
    if (!$recoveryMode) {
        if (!(Test-Path -LiteralPath $vite -PathType Leaf)) { throw '请先在 client/ui 安装前端依赖。' }
        $node = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
    }

    if ($Action -eq 'start' -and
        (Get-HealthyListener 'backend' $config.host $config.port "$backendUrl/api/health") -and
        (($recoveryMode -and !(Get-OwnedProcess $state.frontend)) -or
         (!$recoveryMode -and (Get-HealthyListener 'frontend' '127.0.0.1' $config.frontend_port "$frontendUrl/api/health")))) {
        $entryUrl = if ($recoveryMode) { $backendUrl } else { $frontendUrl }
        Write-Output "服务已运行：$entryUrl"
        exit 0
    }

    $ownedIds = @(foreach ($key in @('frontend', 'backend', 'frontendListener', 'backendListener')) {
        $process = Get-OwnedProcess $state[$key]
        if ($process) { $process.Id }
    })
    $ports = if ($recoveryMode) { @($config.port) } else { @($config.port, $config.frontend_port) }
    $busy = @(Get-NetTCPConnection -State Listen -LocalPort $ports `
        -ErrorAction SilentlyContinue | Where-Object { $_.OwningProcess -notin $ownedIds })
    if ($busy.Count) {
        throw "端口 $($busy[0].LocalPort) 被非本目录管理的进程占用（PID $($busy[0].OwningProcess)）；请先手动关闭该实例或修改端口。"
    }
    Stop-OwnedServices

    try {
        Start-BackendService
        Wait-Service 'backend' $config.host $config.port "$backendUrl/api/health"
        if ($recoveryMode) {
            Write-Output "只读恢复已启动：$backendUrl"
            exit 0
        }
        $env:QTRADER_VITE_BACKEND_URL = $backendUrl
        # Vite 默认随父进程的标准输入结束而退出。隐藏窗口由脚本记录并关闭。
        $previousCi = $env:CI
        try {
            $env:CI = 'true'
            Start-OwnedService 'frontend' $node "node_modules/vite/bin/vite.js --port $($config.frontend_port)" $frontend
        } finally {
            $env:CI = $previousCi
        }
        Wait-Service 'frontend' '127.0.0.1' $config.frontend_port "$frontendUrl/api/health"
    } catch {
        $startupError = $_
        Stop-OwnedServices
        throw $startupError
    }
    Write-Output "启动完成：前端 $frontendUrl；后端 $backendUrl"
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($lock) { $lock.Dispose() }
}
