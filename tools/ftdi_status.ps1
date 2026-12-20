# Read-only: report the FTDI VCP receive latency without opening any COM port.
$ErrorActionPreference='Stop'
$ftdiBase='HKLM:\SYSTEM\CurrentControlSet\Enum\FTDIBUS'
$ftdiPresent=@([System.IO.Ports.SerialPort]::GetPortNames())
$ftdiRows=@()
if(Test-Path -LiteralPath $ftdiBase){
 foreach($ftdiDevice in Get-ChildItem -LiteralPath $ftdiBase){
  foreach($ftdiInstance in Get-ChildItem -LiteralPath $ftdiDevice.PSPath){
   $ftdiParameters=Join-Path $ftdiInstance.PSPath 'Device Parameters'
   if(!(Test-Path -LiteralPath $ftdiParameters)){continue}
   $ftdiValues=Get-ItemProperty -LiteralPath $ftdiParameters
   if(!$ftdiValues.PortName){continue}
   $ftdiRows += [pscustomobject]@{
    Port=$ftdiValues.PortName
    Connected=($ftdiValues.PortName -in $ftdiPresent)
    LatencyTimerMs=$ftdiValues.LatencyTimer
   }
  }
 }
}
if(!$ftdiRows.Count){Write-Output 'No FTDI VCP port found in the registry.'}
else{$ftdiRows|Sort-Object Port|Format-Table -AutoSize}
