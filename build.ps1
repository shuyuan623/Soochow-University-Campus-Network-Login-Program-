[CmdletBinding()]
param(
    [string]$PythonPath = (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')
)

$ErrorActionPreference = 'Stop'
$previousCache = $env:PYINSTALLER_CONFIG_DIR

try {
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
        throw "Python executable not found: $PythonPath"
    }
    $python = (Get-Item -LiteralPath $PythonPath).FullName

    Push-Location -LiteralPath $PSScriptRoot
    try {
        foreach ($file in @('README.md', 'CHANGELOG.md', 'ico\aniya.ico')) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
                throw "Required build input not found: $file"
            }
        }

        $readVersion = @'
import sysconfig
from version import APP_NAME, VERSION

if sysconfig.get_platform() != 'win-amd64':
    raise SystemExit('Windows x64 Python is required.')
print(VERSION)
print(ascii(APP_NAME))
'@
        $metadata = & $python -E -B -X utf8 -c $readVersion
        if ($LASTEXITCODE -ne 0 -or $metadata.Count -ne 2) {
            throw 'Could not read release metadata with Windows x64 Python.'
        }
        $version, $productName = $metadata
        if ($version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') {
            throw "Expected a major.minor.patch version, got $version."
        }

        & $python -E -B -X utf8 -m unittest discover
        if ($LASTEXITCODE -ne 0) {
            throw 'Unit tests failed. Packaging stopped.'
        }

        $buildDir = Join-Path $PSScriptRoot 'build'
        $stagingDir = Join-Path $buildDir ([guid]::NewGuid().ToString('N'))
        $distDir = Join-Path $PSScriptRoot 'dist'
        New-Item -ItemType Directory -Path $stagingDir, $distDir -Force | Out-Null
        $env:PYINSTALLER_CONFIG_DIR = Join-Path $buildDir 'cache'

        $versionFile = Join-Path $stagingDir 'version-info.txt'
        $fileVersion = ($version.Split('.') -join ', ') + ', 0'
        $versionInfo = @"
VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=($fileVersion), prodvers=($fileVersion),
        mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0),
    ),
    kids=[
        StringFileInfo([StringTable('080404b0', [
            StringStruct('FileDescription', $productName),
            StringStruct('FileVersion', '$version'),
            StringStruct('OriginalFilename', 'SudaNetwork.exe'),
            StringStruct('ProductName', $productName),
            StringStruct('ProductVersion', '$version'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0804, 1200])]),
    ],
)
"@
        [System.IO.File]::WriteAllText($versionFile, $versionInfo)

        $icon = Join-Path $PSScriptRoot 'ico\aniya.ico'
        $installerArgs = @(
            '--noconfirm', '--onefile', '--windowed', '--noupx',
            '--name', 'SudaNetwork',
            '--icon', $icon,
            '--add-data', "${icon}:ico",
            '--hidden-import', 'pystray._win32',
            '--version-file', $versionFile,
            '--distpath', $stagingDir,
            '--specpath', $stagingDir,
            '--workpath', (Join-Path $stagingDir 'work'),
            (Join-Path $PSScriptRoot 'main.py')
        )
        & $python -E -B -X utf8 -m PyInstaller @installerArgs
        if ($LASTEXITCODE -ne 0) {
            throw 'PyInstaller failed. Check that requirements-build.txt is installed.'
        }

        $exe = Join-Path $stagingDir 'SudaNetwork.exe'
        $archiveName = "SudaNetwork-v$version-Windows-x64.zip"
        $archive = Join-Path $stagingDir $archiveName
        Compress-Archive -LiteralPath @($exe, 'README.md', 'CHANGELOG.md') -DestinationPath $archive

        Move-Item -LiteralPath $exe -Destination (Join-Path $distDir 'SudaNetwork.exe') -Force
        $releaseArchive = Join-Path $distDir $archiveName
        Move-Item -LiteralPath $archive -Destination $releaseArchive -Force
        Write-Output $releaseArchive
    }
    finally {
        Pop-Location
    }
}
catch {
    Write-Error -ErrorRecord $_ -ErrorAction Continue
    exit 1
}
finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
}
