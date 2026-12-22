param(
    [ValidateSet('compact', 'ud-q4')][string]$Modelo = 'compact',
    [ValidateSet(64, 96, 128)][int]$Contexto = 128,
    [switch]$Detener
)
$ErrorActionPreference = 'Stop'
$taskPython = Join-Path $env:LOCALAPPDATA 'Strata/terminal/current/python/python.exe'
$taskRouter = Join-Path $PSScriptRoot 'router.py'
if ($Detener) {
    & $taskPython $taskRouter --client unload
    if ($LASTEXITCODE -ne 0) { throw 'No se confirmó la liberación de memoria.' }
    return
}
& $taskPython $taskRouter --client load --variant $Modelo --context $Contexto
if ($LASTEXITCODE -ne 0) { throw 'No se confirmó la carga coordinada del modelo.' }
$taskProvider = if ($Modelo -eq 'compact') { 'strata' } else { 'strata-q4' }
if ($Contexto -ne 128) { $taskProvider += "-${Contexto}k" }
$taskModelID = if ($Modelo -eq 'compact') { 'qwen4-35b-a3b-compact' } else { 'qwen4-35b-a3b-ud-q4_k_xl' }
Write-Output "Modelo para seleccionar en OpenCode: $taskProvider/$taskModelID#low"
