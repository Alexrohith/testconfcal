function Read-StagingConfigValue {
    param(
        [string]$Path,
        [string]$Name
    )

    $pattern = '^\s*' + [regex]::Escape($Name) + '\s*=\s*(.*?)\s*$'
    $found = $false
    $value = $null

    foreach ($line in [System.IO.File]::ReadLines($Path)) {
        if ($line -match $pattern) {
            if ($found) {
                throw "Duplicate staging setting."
            }

            $found = $true
            $value = $Matches[1].Trim()
        }
    }

    if (-not $found -or [string]::IsNullOrWhiteSpace($value)) {
        throw "Required staging setting is missing."
    }

    if (
        ($value.StartsWith('"') -and $value.EndsWith('"')) -or
        ($value.StartsWith("'") -and $value.EndsWith("'"))
    ) {
        $value = $value.Substring(1, $value.Length - 2)
    }

    if ([string]::IsNullOrWhiteSpace($value)) {
        throw "Required staging setting is empty."
    }

    return $value
}

function Get-SupabaseHttpStatusCode {
    param([System.Management.Automation.ErrorRecord]$ErrorRecord)

    try {
        $statusCode = [int]$ErrorRecord.Exception.Response.StatusCode
        if ($statusCode -ge 100 -and $statusCode -le 599) {
            return $statusCode
        }
    }
    catch {
    }

    return $null
}

function Get-SupabaseErrorText {
    param([System.Management.Automation.ErrorRecord]$ErrorRecord)

    $parts = @()
    $response = $null
    $reader = $null
    $stream = $null
    try {
        if (
            $null -ne $ErrorRecord.ErrorDetails -and
            -not [string]::IsNullOrWhiteSpace($ErrorRecord.ErrorDetails.Message)
        ) {
            $parts += $ErrorRecord.ErrorDetails.Message
        }

        $response = $ErrorRecord.Exception.Response
        if ($response -is [System.Net.HttpWebResponse]) {
            $stream = $response.GetResponseStream()
            if ($null -ne $stream) {
                $reader = New-Object System.IO.StreamReader($stream)
                $parts += $reader.ReadToEnd()
            }
        }
        elseif ($null -ne $response.Content) {
            $parts += $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        }

        return ([string]::Join(" ", $parts)).ToLowerInvariant()
    }
    catch {
        return ([string]::Join(" ", $parts)).ToLowerInvariant()
    }
    finally {
        if ($null -ne $reader) {
            $reader.Dispose()
        }
        $parts = $null
        $response = $null
        $stream = $null
        $reader = $null
    }
}

function Get-SupabaseAuthFailureCategory {
    param(
        [System.Management.Automation.ErrorRecord]$ErrorRecord,
        [Nullable[int]]$StatusCode,
        [string]$ErrorText
    )

    if ($ErrorText -match 'email_not_confirmed|email not confirmed|email.*not confirmed') {
        return "email_not_confirmed"
    }
    if ($ErrorText -match 'user_not_found|user not found|no user found|user does not exist') {
        return "user_not_found"
    }
    if ($ErrorText -match 'invalid_api_key|invalid api key|no api key found|api key.*invalid') {
        return "invalid_api_key"
    }
    if (
        $ErrorText -match
        'invalid_credentials|invalid login credentials|invalid email or password|invalid password'
    ) {
        return "invalid_credentials_or_user_not_found"
    }

    if ($null -ne $StatusCode) {
        if ($StatusCode -eq 404) {
            return "incorrect_project_url_or_auth_endpoint"
        }
        if ($StatusCode -eq 429) {
            return "supabase_rate_limited"
        }
        if ($StatusCode -ge 500) {
            return "supabase_service_error"
        }
        if ($StatusCode -eq 401 -or $StatusCode -eq 403) {
            return "auth_unauthorized_or_api_key_rejected"
        }
        if ($StatusCode -ge 400) {
            return "auth_request_rejected"
        }
        if ($StatusCode -eq 200) {
            return "malformed_response"
        }
    }

    $exception = $ErrorRecord.Exception
    while ($null -ne $exception) {
        if ($exception -is [System.Net.WebException]) {
            switch ($exception.Status.ToString()) {
                "NameResolutionFailure" { return "dns_failure" }
                "ProxyNameResolutionFailure" { return "dns_failure" }
                "Timeout" { return "network_timeout" }
                "ConnectFailure" { return "network_connection_failure" }
                "TrustFailure" { return "tls_certificate_failure" }
                "SecureChannelFailure" { return "tls_connection_failure" }
            }
        }

        $message = [string]$exception.Message
        if ($message -match 'name resolution|could not resolve|no such host|host not found') {
            return "dns_failure"
        }
        if ($message -match 'timed out|timeout') {
            return "network_timeout"
        }
        if ($message -match 'certificate|ssl|tls|secure channel') {
            return "tls_connection_failure"
        }
        if ($message -match 'connection refused|actively refused') {
            return "network_connection_refused"
        }
        $exception = $exception.InnerException
    }

    if ($ErrorText -match 'json|deserialize|unexpected character|invalid response') {
        return "malformed_response"
    }
    return "network_or_unclassified_error"
}

function Format-AuthDiagnostic {
    param(
        [string]$Category,
        [Nullable[int]]$HttpStatus
    )

    if ($null -eq $HttpStatus) {
        return "$Category (HTTP N/A)"
    }
    return "$Category (HTTP $HttpStatus)"
}

function Get-StagingAccessToken {
    param(
        [string]$SupabaseUrl,
        [string]$AnonKey,
        [string]$Email,
        [System.Security.SecureString]$SecurePassword
    )

    $passwordPointer = [IntPtr]::Zero
    $plainPassword = $null
    $requestBody = $null
    $authResponse = $null
    $accessToken = $null
    $httpStatus = $null

    try {
        $passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(
            $SecurePassword
        )
        $plainPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR(
            $passwordPointer
        )
        $requestBody = @{
            email = $Email
            password = $plainPassword
        } | ConvertTo-Json -Compress

        $authUri = $SupabaseUrl.TrimEnd("/") +
            "/auth/v1/token?grant_type=password"
        $authResponse = Invoke-RestMethod `
            -Uri $authUri `
            -Method Post `
            -Headers @{ apikey = $AnonKey; Accept = "application/json" } `
            -ContentType "application/json" `
            -Body $requestBody `
            -TimeoutSec 20 `
            -ErrorAction Stop

        $httpStatus = 200
        if (
            $null -ne $authResponse.access_token -and
            $authResponse.access_token -is [string] -and
            -not [string]::IsNullOrWhiteSpace($authResponse.access_token)
        ) {
            $accessToken = $authResponse.access_token
        }

        if ($null -ne $authResponse.PSObject.Properties["access_token"]) {
            $authResponse.access_token = $null
        }
        if ($null -ne $authResponse.PSObject.Properties["refresh_token"]) {
            $authResponse.refresh_token = $null
        }

        $category = if ($null -ne $accessToken) { "success" } else { "malformed_response" }
        return [pscustomobject]@{
            AccessToken = $accessToken
            HttpStatus = $httpStatus
            Category = $category
        }
    }
    catch {
        $httpStatus = Get-SupabaseHttpStatusCode $_
        $errorText = Get-SupabaseErrorText $_
        $category = Get-SupabaseAuthFailureCategory `
            -ErrorRecord $_ `
            -StatusCode $httpStatus `
            -ErrorText $errorText
        $errorText = $null
        return [pscustomobject]@{
            AccessToken = $null
            HttpStatus = $httpStatus
            Category = $category
        }
    }
    finally {
        if ($passwordPointer -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer)
        }
        $plainPassword = $null
        $requestBody = $null
        $authResponse = $null
    }
}

function Invoke-StagingTestTokenSetup {
    $userAStatus = "FAILED"
    $userBStatus = "FAILED"
    $userADiagnostic = "not_attempted (HTTP N/A)"
    $userBDiagnostic = "not_attempted (HTTP N/A)"
    $tokensStoredStatus = "NO"
    $supabaseUrl = $null
    $anonKey = $null
    $projectRef = $null
    $emailA = $null
    $emailB = $null
    $securePasswordA = $null
    $securePasswordB = $null
    $tokenA = $null
    $tokenB = $null
    $authAttemptA = $null
    $authAttemptB = $null
    $existingTokenA = $null
    $existingTokenB = $null
    $storedTokenA = $null
    $storedTokenB = $null
    $replaceConfirmed = $false
    $newTokensSet = $false

    try {
        $configPath = [System.IO.Path]::GetFullPath(
            (Join-Path $PSScriptRoot "..\.env.staging")
        )
        if (-not [System.IO.File]::Exists($configPath)) {
            $userADiagnostic = "staging_configuration_error (HTTP N/A)"
            $userBDiagnostic = "staging_configuration_error (HTTP N/A)"
            return
        }

        $supabaseUrl = Read-StagingConfigValue $configPath "SUPABASE_URL"
        $anonKey = Read-StagingConfigValue $configPath "SUPABASE_ANON_KEY"
        $projectRef = Read-StagingConfigValue $configPath "CONFCAL_STAGING_PROJECT_REF"

        $parsedUrl = $null
        if (-not [Uri]::TryCreate(
            $supabaseUrl,
            [UriKind]::Absolute,
            [ref]$parsedUrl
        )) {
            $userADiagnostic = "incorrect_staging_project_url (HTTP N/A)"
            $userBDiagnostic = "incorrect_staging_project_url (HTTP N/A)"
            return
        }
        $hostProjectRef = $parsedUrl.DnsSafeHost.Split(".")[0]
        if (
            $parsedUrl.Scheme -cne "https" -or
            $hostProjectRef -ine $projectRef
        ) {
            $userADiagnostic = "incorrect_staging_project_url (HTTP N/A)"
            $userBDiagnostic = "incorrect_staging_project_url (HTTP N/A)"
            return
        }

        $existingTokenA = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
            "Process"
        )
        $existingTokenB = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
            "Process"
        )
        if (
            -not [string]::IsNullOrWhiteSpace($existingTokenA) -or
            -not [string]::IsNullOrWhiteSpace($existingTokenB)
        ) {
            $replaceExisting = Read-Host (
                "Existing staging token variable(s) detected. " +
                "Type REPLACE to clear and replace them"
            )
            if ($replaceExisting -cne "REPLACE") {
                $userADiagnostic = "existing_tokens_not_replaced (HTTP N/A)"
                $userBDiagnostic = "existing_tokens_not_replaced (HTTP N/A)"
                return
            }

            $replaceConfirmed = $true
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
                $null,
                "Process"
            )
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
                $null,
                "Process"
            )
        }

        $emailA = Read-Host "User A disposable staging account email"
        $emailB = Read-Host "User B disposable staging account email"
        if (
            [string]::IsNullOrWhiteSpace($emailA) -or
            [string]::IsNullOrWhiteSpace($emailB) -or
            [string]::Equals(
                $emailA.Trim(),
                $emailB.Trim(),
                [StringComparison]::OrdinalIgnoreCase
            )
        ) {
            $userADiagnostic = "invalid_test_account_input (HTTP N/A)"
            $userBDiagnostic = "invalid_test_account_input (HTTP N/A)"
            return
        }

        $securePasswordA = Read-Host `
            -Prompt "User A password" `
            -AsSecureString
        $authAttemptA = Get-StagingAccessToken `
            -SupabaseUrl $supabaseUrl `
            -AnonKey $anonKey `
            -Email $emailA.Trim() `
            -SecurePassword $securePasswordA
        $tokenA = $authAttemptA.AccessToken
        $userADiagnostic = Format-AuthDiagnostic `
            -Category $authAttemptA.Category `
            -HttpStatus $authAttemptA.HttpStatus
        $securePasswordA.Dispose()
        $securePasswordA = $null
        if (-not [string]::IsNullOrWhiteSpace($tokenA)) {
            $userAStatus = "SUCCESS"
        }

        $securePasswordB = Read-Host `
            -Prompt "User B password" `
            -AsSecureString
        $authAttemptB = Get-StagingAccessToken `
            -SupabaseUrl $supabaseUrl `
            -AnonKey $anonKey `
            -Email $emailB.Trim() `
            -SecurePassword $securePasswordB
        $tokenB = $authAttemptB.AccessToken
        $userBDiagnostic = Format-AuthDiagnostic `
            -Category $authAttemptB.Category `
            -HttpStatus $authAttemptB.HttpStatus
        $securePasswordB.Dispose()
        $securePasswordB = $null
        if (-not [string]::IsNullOrWhiteSpace($tokenB)) {
            $userBStatus = "SUCCESS"
        }

        if (
            [string]::IsNullOrWhiteSpace($tokenA) -or
            [string]::IsNullOrWhiteSpace($tokenB) -or
            [string]::Equals($tokenA, $tokenB, [StringComparison]::Ordinal)
        ) {
            if (
                -not [string]::IsNullOrWhiteSpace($tokenA) -and
                -not [string]::IsNullOrWhiteSpace($tokenB)
            ) {
                $userADiagnostic = "duplicate_user_tokens (HTTP 200)"
                $userBDiagnostic = "duplicate_user_tokens (HTTP 200)"
            }
            return
        }

        $newTokensSet = $true
        [Environment]::SetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
            $tokenA,
            "Process"
        )
        [Environment]::SetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
            $tokenB,
            "Process"
        )

        $storedTokenA = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
            "Process"
        )
        $storedTokenB = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
            "Process"
        )
        if (
            -not [string]::IsNullOrWhiteSpace($storedTokenA) -and
            -not [string]::IsNullOrWhiteSpace($storedTokenB) -and
            -not [string]::Equals(
                $storedTokenA,
                $storedTokenB,
                [StringComparison]::Ordinal
            )
        ) {
            $tokensStoredStatus = "YES"
        }
        else {
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
                $null,
                "Process"
            )
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
                $null,
                "Process"
            )
        }

        $storedTokenA = $null
        $storedTokenB = $null
    }
    catch {
        $tokensStoredStatus = "NO"
        if ($userADiagnostic -eq "not_attempted (HTTP N/A)") {
            $userADiagnostic = "staging_setup_error (HTTP N/A)"
        }
        if ($userBDiagnostic -eq "not_attempted (HTTP N/A)") {
            $userBDiagnostic = "staging_setup_error (HTTP N/A)"
        }
        if ($newTokensSet) {
            $userADiagnostic = "process_token_storage_failure (HTTP N/A)"
            $userBDiagnostic = "process_token_storage_failure (HTTP N/A)"
        }
        if ($replaceConfirmed -or $newTokensSet) {
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
                $null,
                "Process"
            )
            [Environment]::SetEnvironmentVariable(
                "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
                $null,
                "Process"
            )
        }
    }
    finally {
        if ($null -ne $securePasswordA) {
            $securePasswordA.Dispose()
        }
        if ($null -ne $securePasswordB) {
            $securePasswordB.Dispose()
        }
        $supabaseUrl = $null
        $anonKey = $null
        $projectRef = $null
        $emailA = $null
        $emailB = $null
        $tokenA = $null
        $tokenB = $null
        if ($null -ne $authAttemptA) {
            $authAttemptA.AccessToken = $null
        }
        if ($null -ne $authAttemptB) {
            $authAttemptB.AccessToken = $null
        }
        $authAttemptA = $null
        $authAttemptB = $null
        $existingTokenA = $null
        $existingTokenB = $null
        $storedTokenA = $null
        $storedTokenB = $null
        $currentTokenA = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_A_ACCESS_TOKEN",
            "Process"
        )
        $currentTokenB = [Environment]::GetEnvironmentVariable(
            "CONFCAL_STAGING_TEST_USER_B_ACCESS_TOKEN",
            "Process"
        )
        if (
            -not [string]::IsNullOrWhiteSpace($currentTokenA) -and
            -not [string]::IsNullOrWhiteSpace($currentTokenB) -and
            -not [string]::Equals(
                $currentTokenA,
                $currentTokenB,
                [StringComparison]::Ordinal
            )
        ) {
            $tokensStoredStatus = "YES"
        }
        else {
            $tokensStoredStatus = "NO"
        }
        $currentTokenA = $null
        $currentTokenB = $null

        Write-Output "User A authentication: $userAStatus - $userADiagnostic"
        Write-Output "User B authentication: $userBStatus - $userBDiagnostic"
        Write-Output "Both tokens stored in current process: $tokensStoredStatus"
    }
}

Invoke-StagingTestTokenSetup
