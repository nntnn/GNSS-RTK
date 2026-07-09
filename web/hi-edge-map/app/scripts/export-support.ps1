param(
    [string]$BaseUrl = "http://127.0.0.1:8765",
    [Parameter(Mandatory=$true)][string]$Token,
    [string]$SessionId = ""
)

$uri = "$BaseUrl/api/export?kind=support&token=$Token"
if ($SessionId) {
    $uri += "&session_id=$SessionId"
}
Invoke-RestMethod -Method Post -Uri $uri
