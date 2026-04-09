param(
    [string]$WindowsPython = "$env:LocalAppData\Programs\Python\Python311\python.exe",
    [string]$MsysRoot = "C:\msys64"
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$essentiaRoot = Join-Path $projectRoot "build\essentia-src"
$sourceFile = Join-Path $projectRoot "native\essentia_detector.cpp"
$outputDir = Join-Path $projectRoot "vendor\essentia"
$outputExe = Join-Path $outputDir "essentia_detector.exe"
$projectRootMsys = ((Resolve-Path $projectRoot).Path -replace '\\', '/')
$driveLetter = $projectRootMsys.Substring(0, 1).ToLowerInvariant()
$projectRootMsys = "/$driveLetter" + $projectRootMsys.Substring(2)
$outputExeMsys = "$projectRootMsys/vendor/essentia/essentia_detector.exe"

if (-not (Test-Path $WindowsPython)) {
    throw "Windows Python was not found: $WindowsPython"
}

if (-not (Test-Path $essentiaRoot)) {
    throw "Essentia source tree was not found: $essentiaRoot"
}

if (-not (Test-Path $sourceFile)) {
    throw "Detector source was not found: $sourceFile"
}

$env:PATH = "$MsysRoot\mingw64\bin;$MsysRoot\usr\bin;C:\Program Files\Git\cmd;$env:PATH"
$env:PYTHONIOENCODING = "utf-8"
$env:LANG = "C.UTF-8"

New-Item -ItemType Directory -Force -Path $outputDir | Out-Null

Push-Location $essentiaRoot
& $WindowsPython waf distclean configure --std=c++14 --build-static --with-example=streaming_key
& $WindowsPython waf -j4
Pop-Location

$pkgLibs = & "$MsysRoot\usr\bin\bash.exe" -lc "export PATH=/mingw64/bin:/usr/bin:`$PATH; pkg-config --libs --static fftw3f libavformat libavcodec libavutil libswresample samplerate taglib yaml-0.1"
if ($LASTEXITCODE -ne 0) {
    throw "pkg-config failed while resolving Essentia dependencies."
}

$libArgs = ($pkgLibs.Trim() -split '\s+') | Where-Object { $_ -and $_ -ne '-ldl' }
$compileArgs = @(
    "-std=c++14",
    "-O2",
    "-pipe",
    "-Wall",
    "-I$essentiaRoot\src",
    "-I$essentiaRoot\src\3rdparty",
    "-I$essentiaRoot\src\essentia",
    "-I$essentiaRoot\src\essentia\scheduler",
    "-I$essentiaRoot\src\essentia\streaming",
    "-I$essentiaRoot\src\essentia\streaming\algorithms",
    "-I$MsysRoot\mingw64\include",
    "-I$MsysRoot\mingw64\include\eigen3",
    "-I$MsysRoot\mingw64\include\taglib",
    $sourceFile,
    "$essentiaRoot\build\src\libessentia.a",
    "-o",
    $outputExe
) + $libArgs

& "$MsysRoot\mingw64\bin\g++.exe" @compileArgs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to compile essentia_detector.exe"
}

$lddOutput = & "$MsysRoot\usr\bin\bash.exe" -lc "PATH=/mingw64/bin:/usr/bin:`$PATH; ldd '$outputExeMsys'"
if ($LASTEXITCODE -ne 0) {
    throw "Failed to inspect runtime dependencies for essentia_detector.exe"
}

$mingwDlls = $lddOutput |
    Select-String -Pattern '/mingw64/bin/[^ ]+\.dll' -AllMatches |
    ForEach-Object { $_.Matches.Value } |
    Sort-Object -Unique

foreach ($dllPath in $mingwDlls) {
    $windowsPath = $dllPath -replace '^/mingw64/bin/', "$MsysRoot/mingw64/bin/" -replace '/', '\'
    if (-not (Test-Path $windowsPath)) {
        throw "Resolved dependency was not found on disk: $windowsPath"
    }
    Copy-Item $windowsPath -Destination (Join-Path $outputDir (Split-Path $windowsPath -Leaf)) -Force
}

Write-Host "Built detector: $outputExe"
