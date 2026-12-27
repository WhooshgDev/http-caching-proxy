# Draw demo/capture.json as a 1080p MP4, keeping the captured timing.
# Uses only what Windows includes: System.Drawing and Windows.Media.Editing.
param([string]$FrameDir = (Join-Path $env:TEMP "proxy-demo-frames"))
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing, System.Runtime.WindowsRuntime
$events = Get-Content (Join-Path $PSScriptRoot "capture.json") -Raw -Encoding UTF8 | ConvertFrom-Json
New-Item -ItemType Directory -Force $FrameDir | Out-Null

function New-Brush($hex) { New-Object Drawing.SolidBrush ([Drawing.ColorTranslator]::FromHtml($hex)) }
$white = New-Brush "#E6EDF3"; $grey = New-Brush "#8B949E"; $panel = New-Brush "#161B22"; $blue = New-Brush "#79C0FF"
$colours = @{ HIT = New-Brush "#56D364"; MISS = New-Brush "#FFA657"; REVALIDATED = $blue
              STALE = New-Brush "#E3B341"; TUNNEL = New-Brush "#D2A8FF" }
$px = [Drawing.GraphicsUnit]::Pixel
$mono = New-Object Drawing.Font "Consolas", 20, ([Drawing.FontStyle]::Regular), $px
$head = New-Object Drawing.Font "Segoe UI", 20, ([Drawing.FontStyle]::Bold), $px
$big = New-Object Drawing.Font "Segoe UI", 38, ([Drawing.FontStyle]::Bold), $px
$panes = @(
    @{ id = "client"; name = "CLIENT (curl)"; x = 20; y = 90; w = 1880; h = 560 },
    @{ id = "proxy"; name = "PROXY  127.0.0.1:8080"; x = 20; y = 665; w = 1080; h = 395 },
    @{ id = "origin"; name = "ORIGIN SERVER  127.0.0.1:9000"; x = 1115; y = 665; w = 785; h = 395 })
$lines = @{ client = @(); proxy = @(); origin = @() }
$title = ""

function Save-Frame($path) {
    $bitmap = New-Object Drawing.Bitmap 1920, 1080
    $g = [Drawing.Graphics]::FromImage($bitmap)
    $g.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear([Drawing.ColorTranslator]::FromHtml("#0D1117"))
    $g.DrawString($title, $big, $white, 14, 18)
    foreach ($p in $panes) {
        $g.FillRectangle($panel, $p.x, $p.y, $p.w, $p.h)
        $g.DrawString($p.name, $head, $grey, ($p.x + 10), ($p.y + 8))
        $columns = [int][Math]::Floor(($p.w - 30) / 11)
        $rows = [int][Math]::Floor(($p.h - 50) / 25)
        $wrapped = @(foreach ($line in $lines[$p.id]) {
            $rest = $line
            do { $n = [Math]::Min($columns, $rest.Length)
                 [pscustomobject]@{ text = $rest.Substring(0, $n); source = $line }
                 $rest = $rest.Substring($n) } while ($rest.Length) })
        $y = $p.y + 42
        foreach ($row in ($wrapped | Select-Object -Last $rows)) {
            $brush = $white
            if ($row.source.StartsWith(">")) { $brush = $blue }
            elseif ($row.source -cmatch "(?:^X-Cache: |^\S+  )(HIT|MISS|REVALIDATED|STALE|TUNNEL)\b") { $brush = $colours[$Matches[1]] }
            $g.DrawString($row.text, $mono, $brush, ($p.x + 10), $y)
            $y += 25
        }
    }
    $g.Dispose(); $bitmap.Save($path, [Drawing.Imaging.ImageFormat]::Png); $bitmap.Dispose()
}

# Events less than 40 ms apart share one frame.
$frames = @()
for ($i = 0; $i -lt $events.Count; $i++) {
    $e = $events[$i]
    if ($e.pane -eq "title") { $title = $e.text } else { $lines[$e.pane] += $e.text }
    $next = if ($i + 1 -lt $events.Count) { $events[$i + 1].t } else { $e.t + 5 }
    $from = if ($frames.Count) { $frames[-1].until } else { 0 }
    if ($next - $from -lt 0.04) { continue }
    $path = Join-Path $FrameDir ("{0:d3}.png" -f $frames.Count)
    Save-Frame $path
    $frames += [pscustomobject]@{ path = $path; seconds = $next - $from; until = $next }
}
"$($frames.Count) frames, $([Math]::Round($frames[-1].until, 1)) s"

# Windows Runtime calls are asynchronous; these helpers wait for them.
$tasks = [WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 }
$plain = $tasks | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
$progress = $tasks | Where-Object { $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperationWithProgress`2' } | Select-Object -First 1
function Wait-Operation($op, [type]$type) { $t = $plain.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(); $t.Result }
$null = [Windows.Media.Editing.MediaComposition, Windows.Media.Editing, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFolder, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.MediaProperties.MediaEncodingProfile, Windows.Media.MediaProperties, ContentType = WindowsRuntime]
$null = [Windows.Media.Transcoding.TranscodeFailureReason, Windows.Media.Transcoding, ContentType = WindowsRuntime]

$addMethod = [Collections.Generic.ICollection[Windows.Media.Editing.MediaClip]].GetMethod("Add")
function Add-Clip($to, $clip) { $null = $addMethod.Invoke($to.Clips, [object[]]@($clip)) }

$composition = New-Object Windows.Media.Editing.MediaComposition
foreach ($f in $frames) {
    $file = Wait-Operation ([Windows.Storage.StorageFile]::GetFileFromPathAsync($f.path)) ([Windows.Storage.StorageFile])
    $clip = Wait-Operation ([Windows.Media.Editing.MediaClip]::CreateFromImageFileAsync($file, [TimeSpan]::FromSeconds($f.seconds))) ([Windows.Media.Editing.MediaClip])
    Add-Clip $composition $clip
}
$folder = Wait-Operation ([Windows.Storage.StorageFolder]::GetFolderFromPathAsync($PSScriptRoot)) ([Windows.Storage.StorageFolder])
$output = Wait-Operation ($folder.CreateFileAsync("proxy-demo.mp4", [Windows.Storage.CreationCollisionOption]::ReplaceExisting)) ([Windows.Storage.StorageFile])
$quality = [Windows.Media.MediaProperties.VideoEncodingQuality]::HD1080p
$mp4 = [Windows.Media.MediaProperties.MediaEncodingProfile]::CreateMp4($quality)
$render = $composition.RenderToFileAsync($output, [Windows.Media.Editing.MediaTrimmingPreference]::Precise, $mp4)
$task = $progress.MakeGenericMethod([Windows.Media.Transcoding.TranscodeFailureReason], [double]).Invoke($null, @($render))
$task.Wait()
"Render result: $($task.Result)"

# Read the finished file back: its length, and three pictures for checking.
$movie = Wait-Operation ([Windows.Media.Editing.MediaClip]::CreateFromFileAsync($output)) ([Windows.Media.Editing.MediaClip])
"Video length: $($movie.OriginalDuration)"
$check = New-Object Windows.Media.Editing.MediaComposition
Add-Clip $check $movie
$null = [Windows.Graphics.Imaging.ImageStream, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$asStream = [IO.WindowsRuntimeStreamExtensions].GetMethods() | Where-Object { $_.Name -eq "AsStreamForRead" -and $_.GetParameters().Count -eq 1 } | Select-Object -First 1
foreach ($share in 0.1, 0.6, 0.97) {
    $at = [TimeSpan]::FromSeconds($movie.OriginalDuration.TotalSeconds * $share)
    $image = Wait-Operation ($check.GetThumbnailAsync($at, 1920, 1080, [Windows.Media.Editing.VideoFramePrecision]::NearestFrame)) ([Windows.Graphics.Imaging.ImageStream])
    $source = $asStream.Invoke($null, @($image))
    $target = [IO.File]::Create((Join-Path $FrameDir "check-$share.jpg"))
    $source.CopyTo($target); $target.Close()
}
