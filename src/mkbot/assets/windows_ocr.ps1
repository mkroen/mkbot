$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $engineType = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $decoderType = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
    $bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
    $resultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
    $engine = $engineType::TryCreateFromUserProfileLanguages()
    if ($null -eq $engine) {
        $language = $engineType::AvailableRecognizerLanguages | Select-Object -First 1
        if ($null -eq $language) { exit 3 }
        $engine = $engineType::TryCreateFromLanguage($language)
    }
    if ($null -eq $engine) { exit 3 }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 3
}
try {
    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and
        $_.GetParameters().Length -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    } | Select-Object -First 1
    function Get-Result($operation, [Type]$result) {
        $task = $asTask.MakeGenericMethod($result).Invoke($null, @($operation))
        return ,$task.GetAwaiter().GetResult()
    }
    $stream = [IO.MemoryStream]::new()
    [Console]::OpenStandardInput().CopyTo($stream)
    $stream.Position = 0
    $inputStream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($stream)
    $decoder = Get-Result ($decoderType::CreateAsync($inputStream)) $decoderType
    $bitmap = Get-Result ($decoder.GetSoftwareBitmapAsync()) $bitmapType
    $result = Get-Result ($engine.RecognizeAsync($bitmap)) $resultType
    $lines = @($result.Lines | ForEach-Object { $_.Text })
    [Console]::Write((@{ language=$engine.RecognizerLanguage.LanguageTag; text=($lines -join [char]10) } | ConvertTo-Json -Compress))
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
