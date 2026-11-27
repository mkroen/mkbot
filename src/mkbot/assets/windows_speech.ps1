$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
try {
    Add-Type -AssemblyName System.Speech
    $installed = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
} catch {
    exit 3
}
$language = $env:MKBOT_SPEECH_LANG
if (!$language) { $language = [Globalization.CultureInfo]::CurrentUICulture.Name }
$selected = $installed | Where-Object { $_.Culture.Name -eq $language } | Select-Object -First 1
if (!$selected -and !$env:MKBOT_SPEECH_LANG) { $selected = $installed | Select-Object -First 1 }
if (!$selected) { exit 3 }
$engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($selected)
$wave = [IO.MemoryStream]::new()
try {
    [Console]::OpenStandardInput().CopyTo($wave)
    $wave.Position = 0
    $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
    $engine.SetInputToWaveStream($wave)
    $engine.InitialSilenceTimeout = [TimeSpan]::Zero
    $engine.BabbleTimeout = [TimeSpan]::Zero
    Register-ObjectEvent $engine SpeechRecognized -SourceIdentifier utterance
    Register-ObjectEvent $engine RecognizeCompleted -SourceIdentifier finished
    $segments = [Collections.Generic.List[object]]::new()
    $engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
    while ($true) {
        $eventItem = Wait-Event
        Remove-Event -EventIdentifier $eventItem.EventIdentifier
        if ($eventItem.SourceIdentifier -eq 'finished') {
            if ($eventItem.SourceEventArgs.Error -or $eventItem.SourceEventArgs.Cancelled) { exit 2 }
            break
        }
        $result = $eventItem.SourceEventArgs.Result
        $left = $result.Audio.AudioPosition.TotalMilliseconds
        $segments.Add(@{
            text = $result.Text
            start_ms = [int][Math]::Floor($left)
            end_ms = [int][Math]::Ceiling($left + $result.Audio.Duration.TotalMilliseconds)
        })
    }
    [Console]::Write((@{
        engine = 'Windows Speech'
        language = $selected.Culture.Name
        segments = $segments.ToArray()
    } | ConvertTo-Json -Depth 4 -Compress))
} finally {
    $engine.Dispose()
    $wave.Dispose()
}
