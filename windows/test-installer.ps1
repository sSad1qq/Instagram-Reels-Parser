# Запускаем код из публичного EXE. Подменяем только адрес ветки и архив исходников
# на снимок этого коммита до его слияния с main. uv и Python устанавливаются реально.
$ErrorActionPreference = 'Stop'
$test = Join-Path $env:RUNNER_TEMP 'Тест Reels'
$root = Join-Path $test 'App'
$desktop = Join-Path $test 'Рабочий стол'
$env:REELS_HOME = Join-Path $test 'Личные данные'
New-Item $desktop -ItemType Directory | Out-Null
Expand-Archive -LiteralPath 'Install-Reels-Windows.zip' -DestinationPath $test
$exe = Join-Path $test 'Install Reels.exe'
[Reflection.Assembly]::LoadFile($exe) | Out-Null
$first = (git rev-parse HEAD)
$second = 'a2' * 20
$bad = 'ee' * 32
$active = Join-Path $root 'active'
$link = Join-Path $desktop 'Запустить Reels.lnk'
$script:head = $first
$fetch = [Action[string,string]]{
    param($url, $dest)
    if ($url -eq 'https://api.github.com/repos/sSad1qq/Instagram-Reels-Parser/commits/main') {
        if (!$script:head) { throw 'GitHub недоступен' }
        [IO.File]::WriteAllText($dest, $script:head)
    } elseif ($url -eq "https://codeload.github.com/sSad1qq/Instagram-Reels-Parser/zip/$script:head") {
        if ($script:head -eq $bad) { [IO.File]::WriteAllText($dest, 'неполный архив') }
        else {
            git archive --format=zip "--prefix=Instagram-Reels-Parser-$script:head/" "--output=$dest" HEAD
            if ($LASTEXITCODE) { throw 'Не удалось подготовить архив исходников' }
        }
    } else {
        [Installer]::Download($url, $dest)
    }
}
$installer = [Installer]::new($root, [string[]]@($desktop), $fetch)
function Test-ReelsVersion([string]$sha) {
    $id = (Get-Content -LiteralPath $active)[0]
    $folder = Join-Path "$root\v" $id
    if ((Get-Content "$folder\.ready") -ne $sha) { throw 'Неправильная активная версия' }
    if (!(Test-Path -LiteralPath $link)) { throw 'Ярлык не создан' }
    $shortcut = (New-Object -ComObject Shell.Application).NameSpace($desktop).ParseName('Запустить Reels.lnk').GetLink
    if ($shortcut.Path -ne "$folder\Install Reels.exe") { throw "Некорректный ярлык $($shortcut.Path)" }
    if (Test-Path $env:REELS_HOME) { throw 'Установка изменила личные данные' }
    if (Test-Path "$root\.install.*") { throw 'Остались временные файлы' }
}
$installer.Run($false, $true)
Test-ReelsVersion $first
$script:head = $second
$installer.Run($false, $true)
Test-ReelsVersion $second
$installer.Run($true, $true)
Test-ReelsVersion $first
foreach ($version in @($second, $bad, 'некорректный SHA', '')) {
    $script:head = $version
    $installer.Run($false, $true)
    Test-ReelsVersion $first
}
if (@(Get-ChildItem "$root\v").Count -ne 2) { throw 'Осталась лишняя версия' }
$python = Join-Path "$root\v\$((Get-Content $active)[0])" '.venv\Scripts\python.exe'
"REELS_PYTHON=$python" | Out-File -Append -Encoding utf8 -FilePath $env:GITHUB_ENV
