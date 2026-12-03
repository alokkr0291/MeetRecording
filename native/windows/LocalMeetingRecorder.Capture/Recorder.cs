// Screen + system-audio + microphone recorder. Mirrors native/macos/Sources/main.swift's
// Recorder class in shape and in the counters it tracks (StatsInfo/StoppedInfo in
// capture/protocols.py require the same fields regardless of platform), but the capture
// mechanism is necessarily different:
//
//   macOS: ScreenCaptureKit (SCStream) delivers video + BOTH audio sources already
//          separated, and AVAssetWriter encodes/muxes everything in one object.
//   Windows: DXGI Desktop Duplication (video only — no audio) + NAudio WASAPI loopback
//          (system audio) + NAudio WASAPI capture (microphone) are three independent
//          sources that must be fed into one Media Foundation IMFSinkWriter by hand.
//
// Why DXGI Desktop Duplication instead of the product spec's suggested
// Windows.Graphics.Capture: see README.md "Why DXGI Desktop Duplication, not
// Windows.Graphics.Capture" — in short, Graphics.Capture's WinRT projection toolchain
// (cswinrt.exe) is a native Windows executable that cannot run during development on this
// project's (non-Windows) build machine, making that code path completely unverifiable —
// not even compilable. DXGI Desktop Duplication, Media Foundation, and NAudio are all pure
// COM-interop/managed bindings with no native code-generation step, so this file's code
// (unlike a Graphics.Capture version would have been) was at least confirmed to compile
// and type-check correctly via `dotnet build` during development — see README.md for
// exactly what that does, and does not, prove.

using System.Diagnostics;
using NAudio.CoreAudioApi;
using NAudio.Wave;
using Vortice.Direct3D;
using Vortice.Direct3D11;
using Vortice.DXGI;
using Vortice.MediaFoundation;

namespace LocalMeetingRecorder.Capture;

internal sealed class Recorder
{
    private readonly StartRequest _request;
    private readonly Action<int> _onFinished;
    private readonly object _lock = new();
    private readonly Stopwatch _clock = new();

    private ID3D11Device? _device;
    private ID3D11DeviceContext? _context;
    private IDXGIOutputDuplication? _duplication;
    private ID3D11Texture2D? _stagingTexture;
    private int _sourceWidth; // captured desktop size; the sink writer scales it to _width x _height
    private int _sourceHeight;
    private int _width;
    private int _height;

    private IMFSinkWriter? _writer;
    private int _videoStreamIndex = -1;
    private int _systemAudioStreamIndex = -1;
    private int _micAudioStreamIndex = -1;

    private WasapiLoopbackCapture? _systemCapture;
    private WasapiCapture? _micCapture;

    private Thread? _videoThread;
    private volatile bool _stopping;
    private bool _finished;
    private bool _sessionStarted;
    private long _sessionStartTicks100ns;

    private System.Threading.Timer? _statsTimer;
    private readonly DateTime _startDate = DateTime.UtcNow;
    private readonly string _outputPath;

    // -- system-audio silence fill --------------------------------------------------------
    // WASAPI loopback delivers NO packets while nothing is rendering (confirmed on real
    // hardware 2026-11-16: first system-audio sample arrived 3.17s into a recording whose
    // first sound started 3.2s in, failing the hardware test's A/V-sync check). Without
    // fill, the system track starts at the first sound and has holes across every silent
    // stretch. A pump timer writes zeroed PCM to keep the track continuous from session
    // start, staying SilenceLag100ns behind the clock so it never races ahead of a real
    // buffer that is about to arrive. All system-track writes and position accounting are
    // serialized by _systemAudioFillLock; _systemAudioNextPos100ns is the track's end
    // position relative to _sessionStartTicks100ns and is only touched under that lock.
    private const int SilencePumpIntervalMs = 100;
    private const long SilenceLag100ns = 1_500_000; // fill up to 150 ms behind "now"
    private const long SilenceMinGap100ns = 300_000; // ignore holes under 30 ms (arrival jitter)
    private const long SilenceChunk100ns = 1_000_000; // write silence in <= 100 ms samples
    private static readonly byte[] SilenceBytes = new byte[48000 / 10 * 2 * 2]; // 100 ms, 16-bit stereo
    private readonly object _systemAudioFillLock = new();
    private long _systemAudioNextPos100ns;
    private long _systemAudioSilenceBuffers;
    private System.Threading.Timer? _silencePumpTimer;

    private const long MicResync100ns = 1_000_000; // 100 ms
    private long _micNextPos100ns; // only touched by the microphone callback

    // Counters — field names chosen to match ../../macos/PROTOCOL.md's `stats`/`stopped`
    // JSON keys once converted via Counters() below, not Swift's own private field names.
    private long _videoFrames;
    private long _videoSkippedIncomplete;
    private long _videoDroppedNotReady;
    private long _systemAudioBuffers;
    private long _systemAudioDroppedEarly;
    private long _micAudioBuffers;
    private long _micAudioDroppedEarly;
    private long? _firstVideoTicks100ns;
    private long? _firstSystemAudioTicks100ns;
    private long? _firstMicAudioTicks100ns;
    private long _lastTicks100ns;
    private bool _lastTicksValid;

    public Recorder(StartRequest request, Action<int> onFinished)
    {
        _request = request;
        _onFinished = onFinished;
        _outputPath = request.OutputPath;
    }

    public void Start()
    {
        try
        {
            StartInternal();
        }
        catch (HelperError e)
        {
            Out.Error(e.Code, e.Message, fatal: true, permission: e.Permission);
            AbortAfterStartFailure();
            _onFinished(e.Fatal ? 5 : 1);
        }
        catch (Exception e)
        {
            Out.Error("capture_failed", e.Message, fatal: true);
            AbortAfterStartFailure();
            _onFinished(5);
        }
    }

    private void StartInternal()
    {
        if (File.Exists(_outputPath))
        {
            throw new HelperError("output_exists", $"refusing to overwrite existing file {_outputPath}");
        }
        var parent = Path.GetDirectoryName(Path.GetFullPath(_outputPath));
        if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);

        var displays = Displays.Enumerate();
        if (displays.Count == 0) throw new HelperError("no_displays", "no displays available for capture");
        var chosen = _request.DisplayId is int wantedId
            ? displays.FirstOrDefault(d => d.Id == wantedId)
                ?? throw new HelperError("display_not_found", $"display {wantedId} is not available")
            : displays.FirstOrDefault(d => d.IsMain) ?? displays[0];

        SetUpDuplication(chosen);
        SetUpWriter();
        SetUpAudio();

        _writer!.BeginWriting();
        _clock.Start();
        _videoThread = new Thread(VideoLoop) { IsBackground = true, Name = "lmr-video-capture" };
        _videoThread.Start();
        _systemCapture?.StartRecording();
        _micCapture?.StartRecording();
        StartStatsTimer();
        _silencePumpTimer = new System.Threading.Timer(
            _ => PumpSystemSilence(), null, SilencePumpIntervalMs, SilencePumpIntervalMs);

        var tracks = new List<object?>
        {
            new Dictionary<string, object?> { ["index"] = 0, ["kind"] = "video", ["codec"] = "h264" },
            new Dictionary<string, object?> { ["index"] = 1, ["kind"] = "audio", ["role"] = "system", ["codec"] = "aac" },
        };
        if (_request.CaptureMicrophone)
        {
            tracks.Add(new Dictionary<string, object?> { ["index"] = 2, ["kind"] = "audio", ["role"] = "microphone", ["codec"] = "aac" });
        }
        Out.Event("started", new Dictionary<string, object?>
        {
            ["output_path"] = _outputPath,
            ["display_id"] = chosen.Id,
            ["width"] = _width,
            ["height"] = _height,
            ["fps"] = _request.Fps,
            ["capture_microphone"] = _request.CaptureMicrophone,
            ["tracks"] = tracks,
        });
    }

    // -- DXGI Desktop Duplication setup --------------------------------------------------

    private void SetUpDuplication(DisplayEntry chosen)
    {
        using var factory = DXGI.CreateDXGIFactory1<IDXGIFactory1>();
        IDXGIOutput1? output1 = null;
        for (uint ai = 0; factory.EnumAdapters1(ai, out var adapter).Success; ai++)
        {
            for (uint oi = 0; adapter.EnumOutputs(oi, out var output).Success; oi++)
            {
                if (output.Description.DeviceName == chosen.DeviceName)
                {
                    output1 = output.QueryInterface<IDXGIOutput1>();
                    break;
                }
            }
            if (output1 is not null) break;
        }
        if (output1 is null)
        {
            throw new HelperError("display_not_found", $"could not locate DXGI output for display {chosen.Id}");
        }

        var featureLevels = new[] { FeatureLevel.Level_11_1, FeatureLevel.Level_11_0 };
        _device = D3D11.D3D11CreateDevice(DriverType.Hardware, DeviceCreationFlags.BgraSupport, featureLevels);
        _context = _device.ImmediateContext;
        _duplication = output1.DuplicateOutput(_device);

        // Use the duplicated surface's own size: Screen.Bounds (chosen.Width/Height) can be
        // DPI-virtualized, and CopyResource needs an exact match.
        var mode = _duplication.Description.ModeDescription;
        var (desktopWidth, desktopHeight) = ((int)mode.Width, (int)mode.Height);
        _sourceWidth = EvenDown(desktopWidth);
        _sourceHeight = EvenDown(desktopHeight);
        var longest = Math.Max(desktopWidth, desktopHeight);
        var scale = longest > _request.MaxDimension ? (double)_request.MaxDimension / longest : 1.0;
        _width = EvenDown((int)(desktopWidth * scale));
        _height = EvenDown((int)(desktopHeight * scale));

        _stagingTexture = _device.CreateTexture2D(new Texture2DDescription
        {
            Width = (uint)desktopWidth,
            Height = (uint)desktopHeight,
            MipLevels = 1,
            ArraySize = 1,
            Format = Format.B8G8R8A8_UNorm,
            SampleDescription = new SampleDescription(1, 0),
            Usage = ResourceUsage.Staging,
            CPUAccessFlags = CpuAccessFlags.Read,
            BindFlags = BindFlags.None,
        });
    }

    private static int EvenDown(int v) => Math.Max(2, v - v % 2);

    // -- Media Foundation sink writer setup ----------------------------------------------

    private void SetUpWriter()
    {
        MediaFactory.MFStartup();
        using var attributes = MediaFactory.MFCreateAttributes(1);
        attributes.Set(SinkWriterAttributeKeys.ReadwriteEnableHardwareTransforms, 1u);
        _writer = MediaFactory.MFCreateSinkWriterFromURL(_outputPath, null, attributes);

        using var videoOut = MediaFactory.MFCreateMediaType();
        videoOut.Set(MediaTypeAttributeKeys.MajorType, MediaTypeGuids.Video);
        videoOut.Set(MediaTypeAttributeKeys.Subtype, VideoFormatGuids.H264);
        videoOut.Set(MediaTypeAttributeKeys.AvgBitrate, (uint)(_request.VideoBitrateKbps * 1000));
        videoOut.Set(MediaTypeAttributeKeys.InterlaceMode, (uint)VideoInterlaceMode.Progressive);
        SetFrameSize(videoOut, _width, _height);
        SetFrameRate(videoOut, _request.Fps, 1);
        _videoStreamIndex = _writer.AddStream(videoOut);

        using var videoIn = MediaFactory.MFCreateMediaType();
        videoIn.Set(MediaTypeAttributeKeys.MajorType, MediaTypeGuids.Video);
        videoIn.Set(MediaTypeAttributeKeys.Subtype, VideoFormatGuids.Argb32);
        videoIn.Set(MediaTypeAttributeKeys.InterlaceMode, (uint)VideoInterlaceMode.Progressive);
        SetFrameSize(videoIn, _sourceWidth, _sourceHeight);
        // Positive stride = top-down rows. RGB defaults to bottom-up, which flips scaled video.
        videoIn.Set(MediaTypeAttributeKeys.DefaultStride, (uint)(_sourceWidth * 4));
        SetFrameRate(videoIn, _request.Fps, 1);
        _writer.SetInputMediaType(_videoStreamIndex, videoIn, null);

        _systemAudioStreamIndex = AddAacAudioStream(channels: 2, sampleRate: 48000);
        if (_request.CaptureMicrophone)
        {
            _micAudioStreamIndex = AddAacAudioStream(channels: 2, sampleRate: 48000);
        }
    }

    private static void SetFrameSize(IMFMediaType type, int width, int height) =>
        type.Set(MediaTypeAttributeKeys.FrameSize, ((ulong)(uint)width << 32) | (uint)height);

    private static void SetFrameRate(IMFMediaType type, int numerator, int denominator) =>
        type.Set(MediaTypeAttributeKeys.FrameRate, ((ulong)(uint)numerator << 32) | (uint)denominator);

    /// <summary>Takes 16-bit PCM, the format SetUpAudio asks WASAPI to deliver.</summary>
    private int AddAacAudioStream(int channels, int sampleRate)
    {
        using var aacOut = MediaFactory.MFCreateMediaType();
        aacOut.Set(MediaTypeAttributeKeys.MajorType, MediaTypeGuids.Audio);
        aacOut.Set(MediaTypeAttributeKeys.Subtype, AudioFormatGuids.Aac);
        aacOut.Set(MediaTypeAttributeKeys.AudioBitsPerSample, (uint)16);
        aacOut.Set(MediaTypeAttributeKeys.AudioSamplesPerSecond, (uint)sampleRate);
        aacOut.Set(MediaTypeAttributeKeys.AudioNumChannels, (uint)channels);
        aacOut.Set(MediaTypeAttributeKeys.AudioAvgBytesPerSecond, (uint)(_request.AudioBitrateKbps * 1000 / 8));
        var streamIndex = _writer!.AddStream(aacOut);

        using var pcmIn = MediaFactory.MFCreateMediaType();
        pcmIn.Set(MediaTypeAttributeKeys.MajorType, MediaTypeGuids.Audio);
        pcmIn.Set(MediaTypeAttributeKeys.Subtype, AudioFormatGuids.Pcm);
        pcmIn.Set(MediaTypeAttributeKeys.AudioBitsPerSample, (uint)16);
        pcmIn.Set(MediaTypeAttributeKeys.AudioSamplesPerSecond, (uint)sampleRate);
        pcmIn.Set(MediaTypeAttributeKeys.AudioNumChannels, (uint)channels);
        pcmIn.Set(MediaTypeAttributeKeys.AudioBlockAlignment, (uint)(channels * 2));
        pcmIn.Set(MediaTypeAttributeKeys.AudioAvgBytesPerSecond, (uint)(sampleRate * channels * 2));
        _writer.SetInputMediaType(streamIndex, pcmIn, null);
        return streamIndex;
    }

    // -- NAudio WASAPI setup --------------------------------------------------------------

    private void SetUpAudio()
    {
        // Devices differ (e.g. 16 kHz mono speakerphones, 4-channel laptop mic arrays).
        // Setting WaveFormat makes Windows resample and remix to what the encoder expects.
        var format = new WaveFormat(48000, 16, 2);
        _systemCapture = new WasapiLoopbackCapture { WaveFormat = format };
        _systemCapture.DataAvailable += (_, e) => OnAudioData(e, isMic: false);
        _systemCapture.RecordingStopped += (_, e) =>
        {
            if (e.Exception is not null) ReportRuntimeFailure("system audio loopback stopped: " + e.Exception.Message);
        };

        if (_request.CaptureMicrophone)
        {
            var enumerator = new MMDeviceEnumerator();
            var device = string.IsNullOrEmpty(_request.MicrophoneDeviceId)
                ? enumerator.GetDefaultAudioEndpoint(NAudio.CoreAudioApi.DataFlow.Capture, NAudio.CoreAudioApi.Role.Communications)
                : enumerator.GetDevice(_request.MicrophoneDeviceId);
            _micCapture = new WasapiCapture(device) { WaveFormat = format };
            _micCapture.DataAvailable += (_, e) => OnAudioData(e, isMic: true);
            _micCapture.RecordingStopped += (_, e) =>
            {
                if (e.Exception is not null) ReportRuntimeFailure("microphone capture stopped: " + e.Exception.Message);
            };
        }
    }

    // -- video loop -------------------------------------------------------------------------

    // While the screen is static, DXGI delivers no frames. Repeat the last one so the video
    // track keeps advancing; otherwise the sink writer blocks audio waiting for video.
    private const long RepeatFrameAfter100ns = 5_000_000;
    private const int AcquireTimeoutMs = 250;

    private void VideoLoop()
    {
        // Idle standby stops capture. The request belongs to this thread and ends with it.
        if (SetThreadExecutionState(EsContinuous | EsSystemRequired | EsDisplayRequired) == 0)
        {
            Log("could not ask Windows to stay awake during the recording");
        }
        try
        {
            CaptureFrames();
        }
        finally
        {
            SetThreadExecutionState(EsContinuous);
        }
    }

    private void CaptureFrames()
    {
        var frameInterval = 10_000_000L / Math.Max(1, _request.Fps);
        long nextFrameDue = 0;
        long lastWrite = 0;
        var haveFrame = false;
        while (!_stopping)
        {
            // Wait before acquiring, not after: DXGI accumulates updates meanwhile, so the
            // next acquire returns the latest desktop image and nothing is lost.
            var wait = nextFrameDue - NowTicks100ns();
            if (wait > 0) Thread.Sleep((int)(wait / 10_000) + 1);

            var result = _duplication!.AcquireNextFrame(AcquireTimeoutMs, out var frameInfo, out var desktopResource);
            var fresh = false;
            if (result != Vortice.DXGI.ResultCode.WaitTimeout)
            {
                if (result.Failure)
                {
                    if (!_stopping) ReportRuntimeFailure($"AcquireNextFrame failed: {result}");
                    return;
                }
                try
                {
                    if (frameInfo.LastPresentTime == 0)
                    {
                        // No new image since the last acquire (cursor-only or metadata-only update).
                        lock (_lock) _videoSkippedIncomplete++;
                    }
                    else
                    {
                        using var texture = desktopResource!.QueryInterface<ID3D11Texture2D>();
                        _context!.CopyResource(_stagingTexture!, texture);
                        fresh = haveFrame = true;
                    }
                }
                catch (Exception e)
                {
                    CountDroppedFrame(e);
                }
                finally
                {
                    desktopResource?.Dispose();
                    _duplication!.ReleaseFrame();
                }
            }

            var now = NowTicks100ns();
            if (!haveFrame || (!fresh && now - lastWrite < RepeatFrameAfter100ns)) continue;
            try
            {
                var mapped = _context!.Map(_stagingTexture!, 0, MapMode.Read, Vortice.Direct3D11.MapFlags.None);
                try
                {
                    WriteVideoSample(mapped);
                }
                finally
                {
                    _context.Unmap(_stagingTexture!, 0);
                }
            }
            catch (Exception e)
            {
                CountDroppedFrame(e);
            }
            lastWrite = now;
            // Keep to a steady schedule, but never burst to catch up after a pause.
            nextFrameDue = Math.Max(nextFrameDue + frameInterval, now);
        }
    }

    private void CountDroppedFrame(Exception e)
    {
        lock (_lock) _videoDroppedNotReady++;
        Log($"video frame handling error: {e.Message}");
    }

    private const uint EsContinuous = 0x80000000;
    private const uint EsSystemRequired = 0x00000001;
    private const uint EsDisplayRequired = 0x00000002;

    [System.Runtime.InteropServices.DllImport("kernel32.dll")]
    private static extern uint SetThreadExecutionState(uint flags);

    private void WriteVideoSample(MappedSubresource mapped)
    {
        var ticks100ns = NowTicks100ns();
        if (!EnsureSession(ticks100ns)) return;

        var rowBytes = _sourceWidth * 4;
        // Dispose our reference to every media buffer: AddBuffer takes its own, and the sink
        // writer frees the memory when done. Without this each frame leaked ~9 MB.
        using var buffer = MediaFactory.MFCreateAlignedMemoryBuffer(rowBytes * _sourceHeight, 16);
        buffer.Lock(out var dest, out _, out _);
        try
        {
            unsafe
            {
                var src = (byte*)mapped.DataPointer;
                var dst = (byte*)dest;
                for (var row = 0; row < _sourceHeight; row++)
                {
                    Buffer.MemoryCopy(src + row * mapped.RowPitch, dst + row * rowBytes, rowBytes, rowBytes);
                }
            }
        }
        finally
        {
            buffer.CurrentLength = rowBytes * _sourceHeight;
            buffer.Unlock();
        }

        using var sample = MediaFactory.MFCreateSample();
        sample.AddBuffer(buffer);
        sample.SampleTime = ticks100ns - _sessionStartTicks100ns;
        sample.SampleDuration = 10_000_000 / Math.Max(1, _request.Fps);
        _writer!.WriteSample(_videoStreamIndex, sample);

        lock (_lock)
        {
            _videoFrames++;
            _firstVideoTicks100ns ??= ticks100ns;
            UpdateLastTicks(ticks100ns);
        }
    }

    // -- audio handling -----------------------------------------------------------------

    private void OnAudioData(WaveInEventArgs e, bool isMic)
    {
        if (_stopping || e.BytesRecorded == 0) return;
        var ticks100ns = NowTicks100ns();
        if (!EnsureSession(ticks100ns))
        {
            lock (_lock) { if (isMic) _micAudioDroppedEarly++; else _systemAudioDroppedEarly++; }
            return;
        }

        using var buffer = MediaFactory.MFCreateAlignedMemoryBuffer(e.BytesRecorded, 16);
        buffer.Lock(out var dest, out _, out _);
        try
        {
            System.Runtime.InteropServices.Marshal.Copy(e.Buffer, 0, dest, e.BytesRecorded);
        }
        finally
        {
            buffer.CurrentLength = e.BytesRecorded;
            buffer.Unlock();
        }

        using var sample = MediaFactory.MFCreateSample();
        sample.AddBuffer(buffer);
        var frames = e.BytesRecorded / (2 * 2); // 16-bit stereo
        var duration100ns = (long)(10_000_000.0 * frames / 48000);
        sample.SampleDuration = duration100ns;
        if (isMic)
        {
            // Buffers arrive with some jitter. Join them end to end, and only follow the clock
            // again after a real gap or accumulated drift.
            var relTime = ticks100ns - _sessionStartTicks100ns;
            var stamp = Math.Abs(relTime - _micNextPos100ns) < MicResync100ns ? _micNextPos100ns : relTime;
            sample.SampleTime = stamp;
            _writer!.WriteSample(_micAudioStreamIndex, sample);
            _micNextPos100ns = stamp + duration100ns;
        }
        else
        {
            lock (_systemAudioFillLock)
            {
                var relTime = ticks100ns - _sessionStartTicks100ns;
                FillSystemSilenceUpTo(relTime);
                // Stamp monotonically: if the pump already filled past this buffer's
                // arrival time (bounded by SilenceLag100ns), continue from the track's
                // end instead of overlapping the silence just written.
                var stamp = Math.Max(relTime, _systemAudioNextPos100ns);
                sample.SampleTime = stamp;
                _writer!.WriteSample(_systemAudioStreamIndex, sample);
                _systemAudioNextPos100ns = stamp + duration100ns;
            }
        }

        lock (_lock)
        {
            if (isMic)
            {
                _micAudioBuffers++;
                _firstMicAudioTicks100ns ??= ticks100ns;
            }
            else
            {
                _systemAudioBuffers++;
                _firstSystemAudioTicks100ns ??= ticks100ns;
            }
            UpdateLastTicks(ticks100ns);
        }
    }

    /// <summary>Timer callback: keeps the system-audio track filled with silence up to
    /// (now - SilenceLag100ns) while WASAPI loopback is delivering nothing. Skips the tick
    /// entirely (TryEnter) when a real buffer currently holds the fill lock.</summary>
    private void PumpSystemSilence()
    {
        if (_stopping || _finished) return;
        long sessionStart;
        lock (_lock)
        {
            if (!_sessionStarted || _stopping || _finished) return;
            sessionStart = _sessionStartTicks100ns;
        }
        if (!Monitor.TryEnter(_systemAudioFillLock)) return;
        try
        {
            FillSystemSilenceUpTo(NowTicks100ns() - sessionStart - SilenceLag100ns);
        }
        catch (Exception e)
        {
            Log($"system-audio silence fill error: {e.Message}");
        }
        finally
        {
            Monitor.Exit(_systemAudioFillLock);
        }
    }

    /// <summary>Writes zeroed 16-bit stereo PCM to the system-audio stream from its current
    /// end position up to ``targetPos100ns`` (relative to session start), in chunks of at
    /// most SilenceChunk100ns. Holes smaller than SilenceMinGap100ns are left alone — they
    /// are ordinary arrival jitter, not loopback starvation. Caller must hold
    /// _systemAudioFillLock.</summary>
    private void FillSystemSilenceUpTo(long targetPos100ns)
    {
        while (!_stopping && targetPos100ns - _systemAudioNextPos100ns >= SilenceMinGap100ns)
        {
            var gap100ns = Math.Min(SilenceChunk100ns, targetPos100ns - _systemAudioNextPos100ns);
            var frames = (int)(gap100ns * 48000 / 10_000_000);
            if (frames <= 0) return;
            var byteCount = Math.Min(frames * 2 * 2, SilenceBytes.Length);

            using var buffer = MediaFactory.MFCreateAlignedMemoryBuffer(byteCount, 16);
            buffer.Lock(out var dest, out _, out _);
            try
            {
                System.Runtime.InteropServices.Marshal.Copy(SilenceBytes, 0, dest, byteCount);
            }
            finally
            {
                buffer.CurrentLength = byteCount;
                buffer.Unlock();
            }

            var pos100ns = _systemAudioNextPos100ns;
            using var sample = MediaFactory.MFCreateSample();
            sample.AddBuffer(buffer);
            sample.SampleTime = pos100ns;
            var written100ns = (long)(10_000_000.0 * (byteCount / 4) / 48000);
            sample.SampleDuration = written100ns;
            _writer!.WriteSample(_systemAudioStreamIndex, sample);
            _systemAudioNextPos100ns = pos100ns + written100ns;

            lock (_lock)
            {
                _systemAudioSilenceBuffers++;
                _firstSystemAudioTicks100ns ??= _sessionStartTicks100ns + pos100ns;
                UpdateLastTicks(_sessionStartTicks100ns + _systemAudioNextPos100ns);
            }
        }
    }

    // -- session/time helpers -------------------------------------------------------------

    private long NowTicks100ns() =>
        (long)(_clock.ElapsedTicks * (10_000_000.0 / Stopwatch.Frequency));

    private bool EnsureSession(long ticks100ns)
    {
        lock (_lock)
        {
            if (_stopping || _finished) return false;
            if (_sessionStarted) return true;
            _sessionStarted = true;
            _sessionStartTicks100ns = ticks100ns;
            Log($"writer session started at {ticks100ns / 10_000_000.0}s");
            return true;
        }
    }

    private void UpdateLastTicks(long ticks100ns)
    {
        if (!_lastTicksValid || ticks100ns > _lastTicks100ns)
        {
            _lastTicks100ns = ticks100ns;
            _lastTicksValid = true;
        }
    }

    // -- stats ----------------------------------------------------------------------------

    private void StartStatsTimer()
    {
        var intervalMs = Math.Max(500, (int)(_request.StatsIntervalS * 1000));
        _statsTimer = new System.Threading.Timer(_ => EmitStats(), null, intervalMs, intervalMs);
    }

    private Dictionary<string, object?> Counters()
    {
        lock (_lock)
        {
            var c = new Dictionary<string, object?>
            {
                ["video_frames"] = _videoFrames,
                ["video_skipped_incomplete"] = _videoSkippedIncomplete,
                ["video_dropped_not_ready"] = _videoDroppedNotReady,
                ["system_audio_buffers"] = _systemAudioBuffers,
                ["system_audio_dropped_early"] = _systemAudioDroppedEarly,
                ["system_audio_dropped_not_ready"] = 0,
                // Windows-only diagnostic (ignored by the Python models, extra="ignore"):
                // zeroed samples written while WASAPI loopback delivered nothing.
                ["system_audio_silence_buffers"] = _systemAudioSilenceBuffers,
                ["mic_audio_buffers"] = _micAudioBuffers,
                ["mic_audio_dropped_early"] = _micAudioDroppedEarly,
                ["mic_audio_dropped_not_ready"] = 0,
                ["session_started"] = _sessionStarted,
            };
            if (_sessionStarted)
            {
                if (_firstVideoTicks100ns is long fv) c["first_video_offset_s"] = (fv - _sessionStartTicks100ns) / 10_000_000.0;
                if (_firstSystemAudioTicks100ns is long fs) c["first_system_audio_offset_s"] = (fs - _sessionStartTicks100ns) / 10_000_000.0;
                if (_firstMicAudioTicks100ns is long fm) c["first_mic_audio_offset_s"] = (fm - _sessionStartTicks100ns) / 10_000_000.0;
                if (_lastTicksValid) c["media_duration_s"] = (_lastTicks100ns - _sessionStartTicks100ns) / 10_000_000.0;
            }
            return c;
        }
    }

    private void EmitStats()
    {
        if (_stopping || _finished) return;
        var f = Counters();
        f["elapsed_s"] = (DateTime.UtcNow - _startDate).TotalSeconds;
        f["bytes"] = FileSize();
        var free = FreeMegabytes();
        f["free_mb"] = free;
        Out.Event("stats", f);
        if (free >= 0 && free < _request.MinFreeMB)
        {
            Out.Event("warning", new Dictionary<string, object?>
            {
                ["code"] = "low_disk_space",
                ["message"] = $"free disk space is {(int)free} MB, below the {(int)_request.MinFreeMB} MB threshold",
                ["free_mb"] = free,
            });
        }
    }

    private long FileSize()
    {
        try { return new FileInfo(_outputPath).Length; } catch { return 0; }
    }

    private double FreeMegabytes()
    {
        try
        {
            var root = Path.GetPathRoot(Path.GetFullPath(_outputPath));
            if (string.IsNullOrEmpty(root)) return -1;
            return new DriveInfo(root).AvailableFreeSpace / (1024.0 * 1024.0);
        }
        catch { return -1; }
    }

    // -- stop -------------------------------------------------------------------------------

    public void Stop(string reason = "requested", int exitCode = 0)
    {
        lock (_lock)
        {
            if (_stopping) return;
            _stopping = true;
        }
        _statsTimer?.Dispose();
        if (_silencePumpTimer is not null)
        {
            // Wait for any in-flight pump callback: a WriteSample racing Finalize() would
            // be undefined behavior on the sink writer.
            using var pumpDone = new ManualResetEvent(false);
            if (_silencePumpTimer.Dispose(pumpDone)) pumpDone.WaitOne(2000);
        }
        Out.Event("stopping", new Dictionary<string, object?> { ["reason"] = reason });

        var watchdog = new System.Threading.Timer(_ =>
        {
            bool done;
            lock (_lock) done = _finished;
            if (!done)
            {
                Out.Error("stop_timeout", "finalization did not complete within 25 s", fatal: true);
                FinishAndExit(6);
            }
        }, null, 25_000, Timeout.Infinite);

        try
        {
            FinishWriter(reason, exitCode);
        }
        finally
        {
            watchdog.Dispose();
        }
    }

    private void FinishWriter(string reason, int exitCode)
    {
        _videoThread?.Join(TimeSpan.FromSeconds(5));
        _systemCapture?.StopRecording();
        _micCapture?.StopRecording();
        _duplication?.Dispose();

        bool finalized = false;
        string? failure = null;
        try
        {
            if (_sessionStarted && _writer is not null)
            {
                _writer.Finalize();
                finalized = true;
            }
            else
            {
                failure = "no media samples were received; nothing to save";
            }
        }
        catch (Exception e)
        {
            failure = e.Message;
        }

        var f = Counters();
        f["reason"] = reason;
        f["finalized"] = finalized;
        f["output_path"] = _outputPath;
        f["bytes"] = FileSize();
        f["duration_s"] = _sessionStarted && _lastTicksValid
            ? Math.Max(0, (_lastTicks100ns - _sessionStartTicks100ns) / 10_000_000.0)
            : 0.0;
        f["elapsed_s"] = (DateTime.UtcNow - _startDate).TotalSeconds;
        f["error"] = failure;
        Out.Event("stopped", f);

        lock (_lock) _finished = true;
        FinishAndExit(finalized ? exitCode : Math.Max(exitCode, 5));
    }

    private void FinishAndExit(int code)
    {
        _device?.Dispose();
        _onFinished(code);
    }

    private void AbortAfterStartFailure()
    {
        try { _duplication?.Dispose(); } catch { /* best effort */ }
        try { _device?.Dispose(); } catch { /* best effort */ }
    }

    private void ReportRuntimeFailure(string message)
    {
        lock (_lock)
        {
            if (_stopping || _finished) return;
        }
        Out.Error("capture_failed", message, fatal: true);
        Stop(reason: "stream_error", exitCode: 4);
    }

    private static void Log(string message) => Console.Error.WriteLine($"{DateTime.UtcNow:O} INFO {message}");
}
