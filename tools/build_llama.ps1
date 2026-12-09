<#
.SYNOPSIS
  Build targets of a llama.cpp checkout with the Visual Studio toolchain, gently (few jobs) and until nothing is left to do.

.DESCRIPTION
  Finds Visual Studio with vswhere, loads the x64 compiler environment, and runs `cmake --build` on an existing CMake build folder
  (create it once with the patcher card in the tray, or `cmake -S . -B build-telecode -G Ninja -DGGML_CUDA=ON`).
  A CUDA build of llama.cpp compiles for a long time; -Jobs 2 keeps a laptop usable and cool. The command runs again until ninja reports that
  there is nothing to do, because a build that was stopped half way (a closed window, a tool timeout) leaves the last steps undone.

.PARAMETER Source    the checkout, default build\llama.cpp (relative to the telecode repo)
.PARAMETER BuildDir  the CMake build folder inside the checkout, default build-telecode
.PARAMETER Target    cmake targets, default llama-server llama-bench (e.g. llama-fit-params, llama-cli)
.PARAMETER Jobs      parallel compile jobs, default 2
.PARAMETER Repeat    how many times to run the build at most, default 4
.PARAMETER Log       the full output of the last run, default <Source>\<BuildDir>\build.log

.EXAMPLE
  powershell -NoProfile -File tools\build_llama.ps1 -Target llama-server,llama-bench,llama-fit-params -Jobs 4
#>
param(
    [string]$Source = "build\llama.cpp",
    [string]$BuildDir = "build-telecode",
    [string[]]$Target = @("llama-server", "llama-bench"),
    [int]$Jobs = 2,
    [int]$Repeat = 4,
    [string]$Log = ""
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$src = if ([System.IO.Path]::IsPathRooted($Source)) { $Source } else { Join-Path $repo $Source }
if (-not $Log) { $Log = Join-Path (Join-Path $src $BuildDir) "build.log" }

$vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
if (-not (Test-Path $vswhere)) { throw "vswhere.exe not found: install Visual Studio with the C++ workload" }
$vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vs) { throw "no Visual Studio with the C++ tools found" }
$vcvars = Join-Path $vs "VC\Auxiliary\Build\vcvars64.bat"
# The MSVC toolset the build folder was configured with, not the newest one: a Visual Studio update installs a newer MSVC the
# configured CUDA may not support (2026-12-09: CUDA 13.3's cudafe++ crashed on every .cu with MSVC 14.52). Keep that toolset
# installed side by side (Visual Studio Installer -> Individual components -> "MSVC Build Tools v14.xx for x64/x86").
$vcvarsArgs = ""
$cache = Join-Path (Join-Path $src $BuildDir) "CMakeCache.txt"
if (Test-Path $cache) {
    $m = Select-String -Path $cache -Pattern '^CMAKE_CXX_COMPILER:FILEPATH=.*/MSVC/([0-9.]+)/' | Select-Object -First 1
    if ($m) {
        $ver = $m.Matches[0].Groups[1].Value
        if (Test-Path (Join-Path $vs "VC\Tools\MSVC\$ver")) {
            $vcvarsArgs = " -vcvars_ver=$ver"
        } else {
            Write-Host "warning: the build folder was configured with MSVC $ver, which is no longer installed; using the newest toolset"
        }
    }
}
$cmake = Join-Path $vs "Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
if (-not (Test-Path $cmake)) { $cmake = "cmake" }

# nvcc and cl write their intermediates (tmpxft_*.ii, *.cudafe1.gpu: up to ~2 GB per CUDA source) to %TMP%. On the system
# drive that was ~10 GB of SSD writes a day during build loops, plus System Restore copies of the churn (2026-11-25/26).
# Keep them in <BuildDir>\tmp next to the build output (git-ignored); emptied per build in case a killed compiler left files.
$tmp = Join-Path (Join-Path $src $BuildDir) "tmp"
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $tmp | Out-Null

$targets = $Target -join " "
for ($i = 1; $i -le $Repeat; $i++) {
    $cmd = "call `"$vcvars`"$vcvarsArgs >nul 2>&1 && set `"TMP=$tmp`" && set `"TEMP=$tmp`" && cd /d `"$src`" && `"$cmake`" --build `"$BuildDir`" --target $targets -j $Jobs > `"$Log`" 2>&1"
    cmd /c $cmd
    $code = $LASTEXITCODE
    $tail = Get-Content $Log -Tail 3 -ErrorAction SilentlyContinue
    Write-Host "run $i exit $code : $($tail | Select-Object -Last 1)"
    if ($code -ne 0) { Write-Host "errors:"; Select-String -Path $Log -Pattern "error C|error:|FAILED" | Select-Object -First 8 | ForEach-Object { $_.Line }; exit $code }
    if (($tail -join "`n") -match "no work to do") { Write-Host "up to date"; exit 0 }
    # since b13043 the UI asset step runs on every build, so ninja never says "no work to do": a run whose only steps
    # are that one built nothing
    $steps = @(Select-String -Path $Log -Pattern '^\[\d+/\d+\] ' | ForEach-Object { $_.Line })
    if ($steps.Count -gt 0 -and -not ($steps | Where-Object { $_ -notmatch 'Provisioning UI assets' })) { Write-Host "up to date"; exit 0 }
}
Write-Host "still not up to date after $Repeat runs (run again)"
exit 0
