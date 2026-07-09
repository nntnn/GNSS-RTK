<#
.SYNOPSIS
Starts and checks the Windows Mobile Hotspot path used for the EDGE GNSS link.

.DESCRIPTION
Windows on this laptop does not support the legacy netsh hostednetwork path.
This script uses the WinRT Mobile Hotspot API, then optionally pins the active
Microsoft Wi-Fi Direct virtual adapter to the Ubuntu-compatible EDGE subnet:

  laptop AP: 10.42.0.1/24
  EDGE:      10.42.0.185:12345

The AP passphrase is never stored by this script. Pass -ConfigureAccessPoint to
set the Windows hotspot SSID/passphrase, or omit it to reuse the current Windows
Mobile Hotspot settings.
#>

[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Start,
    [switch]$Stop,
    [switch]$ConfigureAccessPoint,
    [string]$Ssid = 'GNSS-EDGE-LINK',
    [string]$Passphrase,
    [switch]$SetStaticApAddress,
    [string]$ApAddress = '10.42.0.1',
    [byte]$PrefixLength = 24,
    [string]$EdgeAddress = '10.42.0.185',
    [int]$EdgePort = 12345,
    [switch]$OpenInboundFirewall,
    [switch]$SkipReachability
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function ConvertTo-PlainText {
    param([Parameter(Mandatory = $true)][Security.SecureString]$SecureString)

    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecureString)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Initialize-WinRtTethering {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime

    $null = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType = WindowsRuntime]
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringAccessPointConfiguration, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult, Windows.Networking.NetworkOperators, ContentType = WindowsRuntime]
}

function Wait-WinRtAction {
    param([Parameter(Mandatory = $true)]$Action)

    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object {
            $_.Name -eq 'AsTask' -and
            $_.GetParameters().Count -eq 1 -and
            $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
        } |
        Select-Object -First 1

    $task = $asTask.Invoke($null, @($Action))
    $task.Wait()
}

function Wait-WinRtOperation {
    param(
        [Parameter(Mandatory = $true)]$Operation,
        [Parameter(Mandatory = $true)][type]$ResultType
    )

    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object {
            $_.Name -eq 'AsTask' -and
            $_.GetParameters().Count -eq 1 -and
            $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
        } |
        Select-Object -First 1

    $task = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $task.Wait()
    return $task.Result
}

function Get-TetheringManager {
    Initialize-WinRtTethering

    $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
    if ($null -eq $profile) {
        throw 'No active internet connection profile was found. Connect the laptop to Wi-Fi or Ethernet first, then retry.'
    }

    $capability = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::GetTetheringCapabilityFromConnectionProfile($profile)
    if ($capability -ne 'Enabled') {
        Write-Warning "Windows reports tethering capability '$capability' for profile '$($profile.ProfileName)'. Start may fail."
    }

    return [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
}

function Get-HotspotAdapter {
    $adapters = Get-NetAdapter -IncludeHidden |
        Where-Object { $_.InterfaceDescription -like 'Microsoft Wi-Fi Direct Virtual Adapter*' } |
        Sort-Object @{ Expression = { if ($_.Status -eq 'Up') { 0 } else { 1 } } }, ifIndex

    return $adapters | Select-Object -First 1
}

function Set-HotspotAdapterAddress {
    param(
        [Parameter(Mandatory = $true)]$Adapter,
        [Parameter(Mandatory = $true)][string]$Address,
        [Parameter(Mandatory = $true)][byte]$Prefix
    )

    if (-not (Test-IsAdministrator)) {
        throw 'Run this script from an elevated PowerShell session to change the hotspot adapter IP address.'
    }

    $existing = @(Get-NetIPAddress -InterfaceIndex $Adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
    $matching = $existing | Where-Object { $_.IPAddress -eq $Address -and $_.PrefixLength -eq $Prefix }

    if ($matching) {
        Write-Host "Hotspot adapter already has $Address/$Prefix on '$($Adapter.Name)'."
        return
    }

    if ($PSCmdlet.ShouldProcess($Adapter.Name, "Assign IPv4 address $Address/$Prefix to the hotspot adapter")) {
        Set-NetIPInterface -InterfaceIndex $Adapter.ifIndex -AddressFamily IPv4 -Dhcp Disabled | Out-Null

        foreach ($ip in $existing) {
            if ($ip.IPAddress -ne $Address) {
                Write-Host "Removing hotspot adapter IPv4 address $($ip.IPAddress)/$($ip.PrefixLength) from '$($Adapter.Name)'."
                Remove-NetIPAddress -InputObject $ip -Confirm:$false
            }
        }

        Write-Host "Assigning hotspot adapter IPv4 address $Address/$Prefix to '$($Adapter.Name)'."
        New-NetIPAddress -InterfaceIndex $Adapter.ifIndex -IPAddress $Address -PrefixLength $Prefix -AddressFamily IPv4 | Out-Null
    }
}

function Enable-EdgeInboundFirewallRule {
    param([Parameter(Mandatory = $true)][int]$Port)

    if (-not (Test-IsAdministrator)) {
        throw 'Run this script from an elevated PowerShell session to add firewall rules.'
    }

    $ruleName = "GNSS EDGE inbound TCP $Port"
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "Firewall rule already exists: $ruleName"
        return
    }

    if ($PSCmdlet.ShouldProcess($ruleName, 'Add inbound TCP firewall rule')) {
        New-NetFirewallRule `
            -DisplayName $ruleName `
            -Direction Inbound `
            -Action Allow `
            -Protocol TCP `
            -LocalPort $Port `
            -Profile Any | Out-Null
        Write-Host "Added firewall rule: $ruleName"
    }
}

function Show-HotspotStatus {
    param([Parameter(Mandatory = $true)]$Manager)

    $config = $Manager.GetCurrentAccessPointConfiguration()
    Write-Host "Mobile Hotspot state: $($Manager.TetheringOperationalState)"
    Write-Host "Mobile Hotspot SSID:  $($config.Ssid)"
    Write-Host "Connected clients:    $($Manager.ClientCount)/$($Manager.MaxClientCount)"

    $adapter = Get-HotspotAdapter
    if ($adapter) {
        Write-Host "Wi-Fi Direct adapter: $($adapter.Name) [$($adapter.Status)] ifIndex=$($adapter.ifIndex)"
        $addresses = @(Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue)
        foreach ($address in $addresses) {
            Write-Host "  IPv4: $($address.IPAddress)/$($address.PrefixLength) $($address.AddressState)"
        }
    }
    else {
        Write-Warning 'No Microsoft Wi-Fi Direct virtual adapter was found.'
    }
}

$manager = Get-TetheringManager

if ($ConfigureAccessPoint) {
    if ([string]::IsNullOrWhiteSpace($Passphrase)) {
        $securePassphrase = Read-Host -Prompt "Passphrase for SSID '$Ssid'" -AsSecureString
        $Passphrase = ConvertTo-PlainText -SecureString $securePassphrase
    }

    if ($Passphrase.Length -lt 8 -or $Passphrase.Length -gt 63) {
        throw 'Wi-Fi hotspot passphrase must be 8 to 63 characters.'
    }

    $apConfig = New-Object 'Windows.Networking.NetworkOperators.NetworkOperatorTetheringAccessPointConfiguration'
    $apConfig.Ssid = $Ssid
    $apConfig.Passphrase = $Passphrase

    if ($PSCmdlet.ShouldProcess("SSID '$Ssid'", 'Configure Windows Mobile Hotspot access point')) {
        Wait-WinRtAction -Action $manager.ConfigureAccessPointAsync($apConfig)
        Write-Host "Configured Windows Mobile Hotspot SSID '$Ssid'."
    }
}

if ($Stop) {
    if ($PSCmdlet.ShouldProcess('Windows Mobile Hotspot', 'Stop tethering')) {
        $result = Wait-WinRtOperation `
            -Operation $manager.StopTetheringAsync() `
            -ResultType ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])

        if ($result.Status -ne 'Success') {
            throw "StopTetheringAsync failed: $($result.Status) $($result.AdditionalErrorMessage)"
        }

        Write-Host 'Stopped Windows Mobile Hotspot.'
    }
}

if ($Start) {
    if ($PSCmdlet.ShouldProcess('Windows Mobile Hotspot', 'Start tethering')) {
        $result = Wait-WinRtOperation `
            -Operation $manager.StartTetheringAsync() `
            -ResultType ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])

        if ($result.Status -ne 'Success') {
            throw "StartTetheringAsync failed: $($result.Status) $($result.AdditionalErrorMessage)"
        }

        Write-Host 'Started Windows Mobile Hotspot.'
        Start-Sleep -Seconds 3
    }
}

if ($SetStaticApAddress) {
    $adapter = Get-HotspotAdapter
    if ($null -eq $adapter) {
        throw 'No Microsoft Wi-Fi Direct virtual adapter found. Start Mobile Hotspot first, then retry.'
    }

    Set-HotspotAdapterAddress -Adapter $adapter -Address $ApAddress -Prefix $PrefixLength
}

if ($OpenInboundFirewall) {
    Enable-EdgeInboundFirewallRule -Port $EdgePort
}

Show-HotspotStatus -Manager $manager

if (-not $SkipReachability) {
    Write-Host "Testing EDGE reachability: ${EdgeAddress}:$EdgePort"
    Test-Connection -ComputerName $EdgeAddress -Count 2 -Quiet | ForEach-Object {
        Write-Host "Ping $EdgeAddress`: $_"
    }
    Test-NetConnection -ComputerName $EdgeAddress -Port $EdgePort -InformationLevel Detailed
}
