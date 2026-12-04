# Firecrawl local API
$apiUrl = "http://localhost:3002/v2/scrape"

# Websites to test
$urls = @(
    # "https://example.com"
    # "https://www.metro-online.pk"
    # "https://www.aliexpress.com"
    # "https://www.ec21.com/ec-market/steel.html",
    # "https://www.ebay.com"
    "https://www.aliexpress.com"
)

$results = @()

foreach ($url in $urls) {

    Write-Host "`nTesting: $url" -ForegroundColor Cyan

    $body = @{
        url = $url
        formats = @("markdown", "html")
        proxy = "basic"
    } | ConvertTo-Json -Depth 10

    try {
        $response = Invoke-RestMethod `
            -Uri $apiUrl `
            -Method POST `
            -ContentType "application/json" `
            -Body $body `
            -TimeoutSec 120

        $status = $response.data.metadata.statusCode
        $markdownLength = [string]$response.data.markdown

        $results += [PSCustomObject]@{
            URL           = $url
            APISuccess    = $response.success
            HTTPStatus    = $status
            MarkdownChars = $markdownLength.Length
            Error         = $response.data.metadata.error
        }

        Write-Host "HTTP Status: $status"
    }
    catch {
        Write-Host "Request failed: $($_.Exception.Message)" -ForegroundColor Red

        $results += [PSCustomObject]@{
            URL           = $url
            APISuccess    = $false
            HTTPStatus    = "N/A"
            MarkdownChars = 0
            Error         = $_.Exception.Message
        }
    }
}

Write-Host "`n--- FINAL RESULTS ---" -ForegroundColor Green
$results | Format-Table -AutoSize

# Export summary
$results | Export-Csv -Path "firecrawl_test_results.csv" -NoTypeInformation