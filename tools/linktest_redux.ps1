# linktest_redux.ps1 - two PCSX-Redux instances playing PSX Doom over the tolerant netcode.
#
#   PCSX-Redux A (SIO1 server :6699, Raw) --tcp-- netbridge A ==UDP (simulated lag)== netbridge B --tcp-- PCSX-Redux B (SIO1 server :6700, Raw)
#
# One-time setup per instance (the emulator has no command-line flag for SIO1):
#   Configuration > Emulation > Enable SIO1 Server = on, SIO1Mode = Raw,
#   SIO1 Server Port = 6699 (instance A) / 6700 (instance B). Then close the emulator so it saves.
#
# Usage:  .\linktest_redux.ps1 [-DelayMs 60] [-JitterMs 20] [-LossPct 5]

param(
    [double]$DelayMs = 60,
    [double]$JitterMs = 20,
    [double]$LossPct = 5,
    [string]$Emu = "pcsx-redux.exe",
    [Parameter(Mandatory)][string]$Cue,
    [string]$InstA = "$PSScriptRoot\instA",
    [string]$InstB = "$PSScriptRoot\instB"
)

$bridge = Join-Path (Split-Path $PSScriptRoot -Parent) "netbridge.py"
$sim = @("--sim-delay", $DelayMs, "--sim-jitter", $JitterMs, "--sim-loss", $LossPct)

New-Item -ItemType Directory -Force $InstA, $InstB | Out-Null

Start-Process $Emu -WorkingDirectory $InstA -ArgumentList @("-portable", $InstA, "-iso", "`"$Cue`"", "-fastboot", "-run")
Start-Process $Emu -WorkingDirectory $InstB -ArgumentList @("-portable", $InstB, "-iso", "`"$Cue`"", "-fastboot", "-run")

# the bridges keep retrying until the emulators' SIO1 servers are listening
Start-Process python -ArgumentList (@("`"$bridge`"", "--tcp-connect", "127.0.0.1:6699", "--udp-bind", "127.0.0.1:5101", "--peer", "127.0.0.1:5102") + $sim)
Start-Process python -ArgumentList (@("`"$bridge`"", "--tcp-connect", "127.0.0.1:6700", "--udp-bind", "127.0.0.1:5102", "--peer", "127.0.0.1:5101") + $sim)

Write-Host "Started. In each emulator: pick Deathmatch or Cooperative, start the game; the second console joins."
Write-Host "Bridge windows print packet stats every 5 s (HELLO/START/TICS counts)."
