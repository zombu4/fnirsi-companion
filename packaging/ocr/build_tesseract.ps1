# build_tesseract.ps1 - the OCR engine that reads a photographed reference certificate (Windows x64, MSVC).
#
#   pwsh -File packaging\ocr\build_tesseract.ps1 OUT_DIR
#
# The Windows counterpart of build_tesseract.sh, with the same pinned sources and the same options (see the header of
# build_tesseract.sh for each option and why).  Builds with CMake's Visual Studio generator of the newest Visual Studio
# that has the x64 C++ tools (vswhere names its major version, `cmake --help` the generator of that version), x64, Release,
# every library static and every part with the static C / C++ runtime (/MT: CMAKE_MSVC_RUNTIME_LIBRARY MultiThreaded,
# applied to Leptonica, whose cmake_minimum_required is 3.10, through CMAKE_POLICY_DEFAULT_CMP0091 NEW; Tesseract's
# own switch for it is WIN32_MT_BUILD), so tesseract.exe needs no Visual C++ runtime on the user's machine.
# Leptonica's SW_BUILD defaults to ON on Windows (its CMakeLists.txt) and is turned off.
# Output, as the package build takes it through OCR_DIR (packaging/companion.spec):
#   OUT_DIR\tesseract.exe, OUT_DIR\tessdata\eng.traineddata, OUT_DIR\tessdata\configs\
# Needs: CMake 3.22 or later that knows the installed Visual Studio, Visual Studio 2022 or later with the C++ tools
# (vswhere.exe in its Installer folder), tar.exe (part of Windows, %SystemRoot%\System32).
param([Parameter(Mandatory = $true)][string]$Out)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$Pins = @(
    @{ Name = 'zlib.tar.gz'; Sha = 'bb329a0a2cd0274d05519d61c667c062e06990d72e125ee2dfa8de64f0119d16';
       Url = 'https://github.com/madler/zlib/releases/download/v1.3.2/zlib-1.3.2.tar.gz' },
    @{ Name = 'libpng.tar.gz'; Sha = '2540302a1844ad2b2b501977abecfa850f265f97b78f065a712ab4074a89f5b5';
       Url = 'https://github.com/pnggroup/libpng/archive/refs/tags/v1.6.59.tar.gz' },
    @{ Name = 'leptonica.tar.gz'; Sha = 'c73363397f96eb1295602bf44d708a994ad42046c791bf03ea0505d829bdb6a7';
       Url = 'https://github.com/DanBloomberg/leptonica/releases/download/1.87.0/leptonica-1.87.0.tar.gz' },
    @{ Name = 'tesseract.tar.gz'; Sha = 'a8dbf8b8c8ee427ff6ad1d99116502feaf59440af1adb893caf60a6576826cf4';
       Url = 'https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.5.4.tar.gz' },
    @{ Name = 'eng.traineddata'; Sha = '7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2';
       Url = 'https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/eng.traineddata' }
)

# Windows' own tar.exe (bsdtar), named by path: a GNU tar earlier on PATH (Git's) would read "D:\..." as a remote host.
$Tar = Join-Path $env:SystemRoot 'System32\tar.exe'
$Work = Join-Path ([System.IO.Path]::GetTempPath()) ("tess-" + [guid]::NewGuid().ToString('N'))
$Prefix = Join-Path $Work 'prefix'
New-Item -ItemType Directory -Path $Work | Out-Null

# Runs a native program and stops on a non-zero exit status (PowerShell does not stop on one by itself).
function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "build_tesseract: $Exe $($Arguments -join ' ') ended with status $LASTEXITCODE" }
}

# The Visual Studio generator: the newest installation with the x64 C++ tools (vswhere), and the generator of CMake's
# list whose major version is that installation's ("Visual Studio 17 2022" for 17.x).
function Get-VsGenerator {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path $vswhere)) { throw "build_tesseract: $vswhere not found (no Visual Studio installer)" }
    $ver = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
        -property installationVersion
    if ($LASTEXITCODE -ne 0 -or -not $ver) { throw 'build_tesseract: no Visual Studio with the x64 C++ tools' }
    $major = ([string]$ver).Trim().Split('.')[0]
    $help = (& cmake --help) -join "`n"
    $m = [regex]::Match($help, "(?m)^\W*(Visual Studio $major \d{4})\b")
    if (-not $m.Success) { throw "build_tesseract: CMake $(& cmake --version | Select-Object -First 1) has no generator for Visual Studio $major ($ver)" }
    Write-Host "build_tesseract: Visual Studio $ver, generator '$($m.Groups[1].Value)'"
    return $m.Groups[1].Value
}

# Configure, build and install one source tree into $Prefix (Release, static, /MT).
function Build-Part([string]$Src, [string]$Name, [string[]]$Options) {
    $bld = Join-Path $Work "build-$Name"
    $common = @('-S', $Src, '-B', $bld, '-G', $Generator, '-A', 'x64',
                "-DCMAKE_INSTALL_PREFIX=$Prefix", '-DCMAKE_INSTALL_LIBDIR=lib',
                '-DCMAKE_POLICY_DEFAULT_CMP0091=NEW', '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded')
    Invoke-Checked 'cmake' ($common + $Options)
    Invoke-Checked 'cmake' @('--build', $bld, '--config', 'Release', '--parallel')
    Invoke-Checked 'cmake' @('--install', $bld, '--config', 'Release')
}

try {
    $Generator = Get-VsGenerator
    foreach ($p in $Pins) {
        $file = Join-Path $Work $p.Name
        Invoke-WebRequest -Uri $p.Url -OutFile $file -MaximumRetryCount 3 -RetryIntervalSec 5
        $got = (Get-FileHash -Algorithm SHA256 -Path $file).Hash.ToLowerInvariant()
        if ($got -ne $p.Sha) { throw "build_tesseract: $($p.Name) has SHA-256 $got, pinned $($p.Sha)" }
    }
    foreach ($a in @('zlib', 'libpng', 'leptonica', 'tesseract')) {
        Invoke-Checked $Tar @('-xzf', (Join-Path $Work "$a.tar.gz"), '-C', $Work)
    }
    $inc = Join-Path $Prefix 'include'
    $zlib = Join-Path $Prefix 'lib\zs.lib'                  # zlib 1.3.2: static library "z" + suffix "s" on WIN32
    $png = Join-Path $Prefix 'lib\libpng16_static.lib'      # libpng 1.6.59: PNG_STATIC_OUTPUT_NAME with MSVC

    Build-Part (Join-Path $Work 'zlib-1.3.2') 'zlib' @('-DZLIB_BUILD_SHARED=OFF', '-DZLIB_BUILD_STATIC=ON',
        '-DZLIB_BUILD_TESTING=OFF')
    if (-not (Test-Path $zlib)) { throw "build_tesseract: $zlib was not installed" }
    Build-Part (Join-Path $Work 'libpng-1.6.59') 'libpng' @('-DPNG_SHARED=OFF', '-DPNG_STATIC=ON', '-DPNG_TESTS=OFF',
        '-DPNG_TOOLS=OFF', "-DZLIB_LIBRARY=$zlib", "-DZLIB_INCLUDE_DIR=$inc")
    if (-not (Test-Path $png)) { throw "build_tesseract: $png was not installed" }
    Build-Part (Join-Path $Work 'leptonica-1.87.0') 'leptonica' @('-DBUILD_SHARED_LIBS=OFF', '-DBUILD_PROG=OFF',
        '-DSW_BUILD=OFF', '-DSTRICT_CONF=ON', '-DENABLE_ZLIB=ON', '-DENABLE_PNG=ON', '-DENABLE_GIF=OFF',
        '-DENABLE_JPEG=OFF', '-DENABLE_TIFF=OFF', '-DENABLE_WEBP=OFF', '-DENABLE_OPENJPEG=OFF',
        "-DZLIB_LIBRARY=$zlib", "-DZLIB_INCLUDE_DIR=$inc", "-DPNG_LIBRARY=$png", "-DPNG_PNG_INCLUDE_DIR=$inc")
    Build-Part (Join-Path $Work 'tesseract-5.5.4') 'tesseract' @('-DBUILD_SHARED_LIBS=OFF',
        '-DBUILD_TRAINING_TOOLS=OFF', '-DBUILD_TESTS=OFF', '-DOPENMP_BUILD=OFF', '-DGRAPHICS_DISABLED=ON',
        '-DDISABLE_ARCHIVE=ON', '-DDISABLE_CURL=ON', '-DDISABLE_TIFF=ON', '-DENABLE_CCACHE=OFF',
        '-DINSTALL_CONFIGS=ON', '-DWIN32_MT_BUILD=ON', "-DLeptonica_DIR=$(Join-Path $Prefix 'lib\cmake\leptonica')")

    if (Test-Path $Out) { Remove-Item -Recurse -Force $Out }
    New-Item -ItemType Directory -Path (Join-Path $Out 'tessdata') | Out-Null
    Copy-Item (Join-Path $Prefix 'bin\tesseract.exe') (Join-Path $Out 'tesseract.exe')
    Copy-Item (Join-Path $Work 'eng.traineddata') (Join-Path $Out 'tessdata\eng.traineddata')
    Copy-Item -Recurse (Join-Path $Prefix 'share\tessdata\configs') (Join-Path $Out 'tessdata\configs')
    if (-not (Test-Path (Join-Path $Out 'tessdata\configs\tsv'))) { throw 'build_tesseract: configs\tsv was not installed' }

    $env:TESSDATA_PREFIX = (Resolve-Path (Join-Path $Out 'tessdata')).Path
    $exe = (Resolve-Path (Join-Path $Out 'tesseract.exe')).Path
    Invoke-Checked $exe @('--version')
    $langs = & $exe --list-langs
    if ($LASTEXITCODE -ne 0 -or -not ($langs -contains 'eng')) { throw 'build_tesseract: --list-langs does not list eng' }
    Write-Host "build_tesseract: $Out (Windows x64)"
}
finally {
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}
