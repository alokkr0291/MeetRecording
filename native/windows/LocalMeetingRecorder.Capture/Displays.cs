using System.Runtime.InteropServices;

namespace LocalMeetingRecorder.Capture;

/// <summary>One enumerated monitor. ``Id`` is this process's own 0-based index into
/// the monitor list — stable for the lifetime of one helper invocation (which only
/// ever lives for one logical operation, same as the macOS helper), not a persistent
/// Windows display identifier. ``DeviceName`` (e.g. ``\\.\DISPLAY1``) is kept alongside so
/// Recorder.cs can correlate this entry with the matching DXGI output by name — GDI
/// and DXGI enumerate monitors independently and are not guaranteed to agree on order.</summary>
internal sealed record DisplayEntry(
    int Id,
    string DeviceName,
    string Name,
    int Width,
    int Height,
    bool IsMain);

internal static class Displays
{
    /// <summary>Width/height reported here are DEVICE PIXELS, not DPI-scaled "points" —
    /// unverified against a real multi-monitor, mixed-DPI Windows setup (no Windows
    /// hardware available to this project). ``pixel_width``/``pixel_height`` are reported
    /// identical to ``width``/``height`` since GDI monitor bounds are already in
    /// physical pixels on a per-monitor-DPI-aware process, unlike macOS's distinct
    /// points-vs-pixels split — a human with real hardware should confirm this holds across
    /// monitors of different DPI scale factors before relying on it.</summary>
    public static List<DisplayEntry> Enumerate()
    {
        // Without this, Windows reports sizes divided by the display's scale factor.
        SetProcessDpiAwarenessContext(PerMonitorAwareV2);
        var result = new List<DisplayEntry>();
        EnumDisplayMonitors(0, 0, (monitor, _, _, _) =>
        {
            var info = new MonitorInfo { Size = Marshal.SizeOf<MonitorInfo>() };
            if (GetMonitorInfo(monitor, ref info))
            {
                result.Add(new DisplayEntry(
                    Id: result.Count,
                    DeviceName: info.DeviceName,
                    Name: info.DeviceName,
                    Width: info.Right - info.Left,
                    Height: info.Bottom - info.Top,
                    IsMain: (info.Flags & MonitorInfoPrimary) != 0));
            }
            return true;
        }, 0);
        return result;
    }

    private const uint MonitorInfoPrimary = 1;
    private const nint PerMonitorAwareV2 = -4;

    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(nint context);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct MonitorInfo // MONITORINFOEXW
    {
        public int Size;
        public int Left, Top, Right, Bottom;
        public int WorkLeft, WorkTop, WorkRight, WorkBottom;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string DeviceName;
    }

    private delegate bool MonitorCallback(nint monitor, nint hdc, nint rect, nint data);

    [DllImport("user32.dll")]
    private static extern bool EnumDisplayMonitors(nint hdc, nint clip, MonitorCallback callback, nint data);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool GetMonitorInfo(nint monitor, ref MonitorInfo info);

    public static Dictionary<string, object?> ToJson(DisplayEntry d) => new()
    {
        ["id"] = d.Id,
        ["name"] = d.Name,
        ["width"] = d.Width,
        ["height"] = d.Height,
        ["pixel_width"] = d.Width,
        ["pixel_height"] = d.Height,
        ["is_main"] = d.IsMain,
    };
}
