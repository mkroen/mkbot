$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$reader = [IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.UTF8Encoding]::new($false, $true))
$utterance = $reader.ReadToEnd()
$synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
$wave = [IO.MemoryStream]::new()
try {
    if ($env:MKBOT_TTS_VOICE) {
        $synth.SelectVoice($env:MKBOT_TTS_VOICE)
    } elseif ($utterance -match '[\u3400-\u9fff]') {
        $voice = $synth.GetInstalledVoices() | Where-Object {
            $_.Enabled -and $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'zh'
        } | Select-Object -First 1
        if (!$voice) { throw 'No installed Chinese desktop voice' }
        $synth.SelectVoice($voice.VoiceInfo.Name)
    }
    $synth.SetOutputToWaveStream($wave)
    $synth.Speak($utterance)
    $synth.SetOutputToNull()
    $bytes = $wave.ToArray()
    [Console]::OpenStandardOutput().Write($bytes, 0, $bytes.Length)
} finally {
    $synth.Dispose()
    $wave.Dispose()
    $reader.Dispose()
}
