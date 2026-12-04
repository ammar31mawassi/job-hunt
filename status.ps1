function Format-HuntStatusTime($Value) {
    if (!$Value) { return 'Time unavailable' }
    $zone = [TimeZoneInfo]::FindSystemTimeZoneById('Israel Standard Time')
    $date = if ($Value -is [datetime] -or $Value -is [datetimeoffset]) {
        [datetimeoffset]$Value
    } else {
        [datetimeoffset]::Parse($Value, [Globalization.CultureInfo]::InvariantCulture)
    }
    [TimeZoneInfo]::ConvertTime($date, $zone).ToString('d MMM, HH:mm', [Globalization.CultureInfo]::InvariantCulture)
}

function Format-HuntStatus($Snapshot) {
    $scan = $Snapshot.runs.scan
    $review = $Snapshot.runs.process
    $counts = if ($null -ne $Snapshot.queue_counts) { $Snapshot.queue_counts } else { $Snapshot.counts }
    $history = $Snapshot.counts
    $activity = if ($scan -and !$scan.finished) { 'Searching job sites' }
        elseif ($review -and !$review.finished) { 'Reviewing the queue' }
        elseif ($Snapshot.busy) { 'Working' }
        else { 'Waiting for the next run' }

    "Job Hunt   $activity"
    ''

    $scanText = if (!$scan) { 'No scan yet' }
        elseif (!$scan.finished) { 'Started ' + (Format-HuntStatusTime $scan.started) }
        elseif ($scan.result.error -or $null -eq $scan.result.records) {
            (Format-HuntStatusTime $scan.finished) + ' | Scan failed'
        } else {
            $feeds = @($scan.result.sources | Where-Object { $_ -and !$_.error }).Count
            $feedLabel = if ($feeds -eq 1) { 'feed' } else { 'feeds' }
            '{0} | {1} listings checked across {2} {3}' -f (Format-HuntStatusTime $scan.finished), $scan.result.records, $feeds, $feedLabel
        }
    '{0,-14} {1}' -f 'Latest scan', $scanText

    $sourceIssues = @(
        $failed = @($scan.result.sources | Where-Object { $_.error }).Count
        $coolingDown = @($scan.result.cooldown | Where-Object { $_ }).Count
        if ($failed) { "$failed unavailable" }
        if ($coolingDown) { "$coolingDown cooling down" }
    )
    if ($sourceIssues) { '{0,-14} {1}' -f 'Source issues', ($sourceIssues -join ' | ') }

    $linkedin = $scan.result.sources | Where-Object id -eq 'linkedin-alerts' | Select-Object -First 1
    if ($linkedin -and !$linkedin.error) {
        '{0,-14} {1} leads from email | {2} newly linked to postings' -f 'LinkedIn', $linkedin.count, $linkedin.matched_to_posting
    }

    $hireme = $scan.result.sources | Where-Object id -eq 'hireme-alerts' | Select-Object -First 1
    if ($hireme -and !$hireme.error) {
        $unreadable = @($Snapshot.hireme_unreadable | Where-Object { $_ }).Count
        '{0,-14} {1} leads from email | {2} newly linked | {3} need a readable posting' -f 'HireMe', $hireme.count, $hireme.matched_to_posting, $unreadable
    }
    $secretHunter = $scan.result.sources | Where-Object id -eq 'secret-hunter' | Select-Object -First 1
    if ($secretHunter -and !$secretHunter.error) {
        '{0,-14} {1} public cards | {2} newly linked to postings' -f 'Secret Hunter', $secretHunter.count, $secretHunter.matched_to_posting
    }

    $pending = @(
        if ($counts.new) { "$($counts.new) to review" }
        if ($counts.qualified -or $counts.cv) {
            $preparing = [int]$counts.qualified + [int]$counts.cv
            "$preparing in CV preparation"
        }
        if ($counts.ready) { "$($counts.ready) ready to email" }
    )
    $queue = if ($pending) { $pending -join ' | ' } else { 'No jobs waiting' }
    '{0,-14} {1}' -f 'Queue', $queue

    if ($counts.hold) { '{0,-14} {1} jobs need your review' -f 'On hold', $counts.hold }
    foreach ($job in $Snapshot.experience_shortlist) {
        '{0,-14} #{1} {2} | {3} | {4}/100' -f 'Experience fit', $job.id, $job.company, $job.title, $job.score
    }
    if ($counts.unverified) { '{0,-14} {1} postings could not be verified' -f 'Unverified', $counts.unverified }

    $mailMode = if ($Snapshot.email_enabled) { 'On' } else { 'Paused' }
    $lastDelivery = $Snapshot.deliveries | Select-Object -First 1
    $mail = @(
        $mailMode
        if ($Snapshot.last_sent_by_kind.match) { 'Last sent ' + (Format-HuntStatusTime $Snapshot.last_sent_by_kind.match) }
        elseif (!$history.sent) { 'No matches emailed yet' }
        if ($history.sent) { "$($history.sent) jobs emailed" }
    )
    '{0,-14} {1}' -f 'Email', ($mail -join ' | ')
    $reviewMail = @(
        if ($Snapshot.review_email_enabled) { 'On' } else { 'Paused' }
        if ($Snapshot.review_email_enabled -and $null -ne $Snapshot.minimum_review_fit) { "Minimum fit $($Snapshot.minimum_review_fit)/100" }
        if ($Snapshot.last_sent_by_kind.review) { 'Last sent ' + (Format-HuntStatusTime $Snapshot.last_sent_by_kind.review) }
        if ($Snapshot.review_notices_sent) { "$($Snapshot.review_notices_sent) jobs emailed for review" }
    )
    '{0,-14} {1}' -f 'Review emails', ($reviewMail -join ' | ')

    if ($lastDelivery.status -eq 'uncertain' -or $history.uncertain) {
        '{0,-14} {1}' -f 'Action needed', 'Check Gmail for an email with unconfirmed delivery.'
    } elseif ($lastDelivery.status -eq 'failed') {
        '{0,-14} {1}' -f 'Action needed', 'Latest email delivery failed.'
    }
    if ($review.finished -and $review.result.error) {
        '{0,-14} {1}' -f 'Latest review', 'Queue review failed.'
    }

    $labels = @{qualified = 'Waiting for CV'; cv = 'Preparing CV'; ready = 'Ready to email'}
    $matches = if ($null -ne $Snapshot.active_matches) { $Snapshot.active_matches }
        else { @($Snapshot.jobs | Where-Object { $_.status -in @('qualified', 'cv', 'ready') } | Select-Object -First 3) }
    if ($matches) {
        ''
        'Matches in progress'
        foreach ($job in $matches) {
            '  {0} | {1} | {2}/100 | {3}' -f $job.company, $job.title, $job.score, $labels[$job.status]
        }
    }
}
