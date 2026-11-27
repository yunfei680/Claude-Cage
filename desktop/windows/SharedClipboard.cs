using System.Collections.Specialized;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;

namespace Cage.Windows;

internal static class SharedClipboard
{
    private static int generation;
    private static CancellationTokenSource sends = new();
    private static readonly Dictionary<string, string[]> copies = new();
    private static readonly List<string[]> readers = new();
    private static readonly HashSet<string> pending = new();
    private static readonly System.Windows.Forms.Timer timer = new() { Interval = 1000 };
    private static bool watching, loaded, collecting;
    private static string? lastImageDigest;
    private const int MaxImageBytes = 20 * 1024 * 1024;

    // Hash dimensions and RGB pixels so an external clipboard manager (e.g.
    // remote desktop software) rewriting the same image as CF_DIB/PNG does not
    // trigger an endless clipboard ownership loop.
    private static string ComputeImageDigest(Image image)
    {
        var ownsBitmap = image is not Bitmap;
        var bitmap = image as Bitmap ?? new Bitmap(image);
        try
        {
            var rect = new Rectangle(0, 0, bitmap.Width, bitmap.Height);
            var data = bitmap.LockBits(rect, ImageLockMode.ReadOnly, PixelFormat.Format24bppRgb);
            try
            {
                using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
                Span<byte> dims = stackalloc byte[8];
                BitConverter.TryWriteBytes(dims[..4], bitmap.Width);
                BitConverter.TryWriteBytes(dims[4..], bitmap.Height);
                hash.AppendData(dims);
                var rowBytes = bitmap.Width * 3;
                var row = new byte[rowBytes];
                for (var y = 0; y < bitmap.Height; y++)
                {
                    Marshal.Copy(IntPtr.Add(data.Scan0, y * data.Stride), row, 0, rowBytes);
                    hash.AppendData(row);
                }
                return Convert.ToHexString(hash.GetHashAndReset());
            }
            finally { bitmap.UnlockBits(data); }
        }
        finally
        {
            if (ownsBitmap) bitmap.Dispose();
        }
    }

    public static void Cancel()
    {
        generation++;
        var canceled = sends; sends = new();
        canceled.Cancel(); canceled.Dispose();
    }
    [DllImport("user32.dll")]
    private static extern uint GetClipboardSequenceNumber();

    // Clipboard managers, input methods, chat apps and Clipboard History open
    // the clipboard after every copy, so Cage often meets it held for a few
    // milliseconds. Every access here therefore follows one policy (Attempt):
    // a few short tries that never block the window, then "busy". A busy read
    // is not an empty clipboard: synchronization reports it and the workbench
    // reads again, explicit actions say the clipboard is in use.
    //
    // Reads use Win32 rather than the WinForms Clipboard class, whose every
    // call reopens the OLE clipboard and, while another application holds it,
    // sleeps 100 ms on the UI thread up to ten times before returning empty
    // text. Format checks do not open the clipboard; the data read opens it
    // once. Writes use WinForms with its own retries disabled.
    [DllImport("user32.dll", SetLastError = true)] private static extern bool OpenClipboard(IntPtr owner);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool CloseClipboard();
    [DllImport("user32.dll", SetLastError = true)] private static extern bool EmptyClipboard();
    [DllImport("user32.dll")] private static extern bool IsClipboardFormatAvailable(uint format);
    [DllImport("user32.dll")] private static extern IntPtr GetClipboardData(uint format);
    [DllImport("user32.dll", EntryPoint = "RegisterClipboardFormatW", CharSet = CharSet.Unicode)] private static extern uint RegisterClipboardFormat(string name);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalLock(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern bool GlobalUnlock(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern UIntPtr GlobalSize(IntPtr memory);
    [DllImport("shell32.dll", EntryPoint = "DragQueryFileW", CharSet = CharSet.Unicode)] private static extern uint DragQueryFile(IntPtr drop, uint index, [Out] char[]? path, uint length);
    private const uint BitmapFormat = 2, DibFormat = 8, UnicodeTextFormat = 13, FileDropFormat = 15, DibV5Format = 17;
    private static readonly uint RichTextFormat = RegisterClipboardFormat(DataFormats.Rtf);
    private static readonly uint HtmlFormat = RegisterClipboardFormat(DataFormats.Html);
    // The PNG stream modern apps publish next to the bitmap; it keeps transparency.
    private static readonly uint PngFormat = RegisterClipboardFormat("PNG");
    // Formats that make a copy a spreadsheet cell range.
    internal static readonly string[] CellFormatNames = ["Biff12", "Biff8", "Biff5", "XML Spreadsheet", DataFormats.CommaSeparatedValue];
    private static readonly uint[] CellFormats = CellFormatNames.Select(RegisterClipboardFormat).ToArray();

    internal sealed class ClipboardBusyException() : IOException("本机剪贴板正被其他程序占用，请稍后重试。");

    private static readonly object Done = new();

    private static async Task<T> Attempt<T>(Func<T?> attempt, CancellationToken token) where T : class
    {
        for (var round = 0; ; round++)
        {
            if (attempt() is { } value) return value;
            if (round == 6) throw new ClipboardBusyException();
            await Task.Delay(round < 3 ? 5 : 20, token);
        }
    }

    // Never hold the clipboard across an await: other applications wait for it.
    private static Task<T> ReadOpen<T>(Func<T?> read, CancellationToken token) where T : class =>
        Attempt<T>(() =>
        {
            if (!OpenClipboard(IntPtr.Zero)) return null;
            T? value;
            try { value = read(); }
            finally { CloseClipboard(); }
            // A listed format without data was replaced or failed to render.
            return value ?? throw new ClipboardBusyException();
        }, token);

    // WinForms retries a refused write by sleeping on the window's thread;
    // with no retries of its own, a refusal is retried here like a read.
    private static Task WriteOpen(Action write, CancellationToken token) =>
        Attempt<object>(() =>
        {
            try { write(); return Done; }
            catch (ExternalException) { return null; }
        }, token);

    // Copy (flush) the data so it outlives Cage; no retries of WinForms' own.
    private static void Publish(DataObject data) => Clipboard.SetDataObject(data, true, 0, 0);

    private static void EmptyOpen()
    {
        if (!OpenClipboard(IntPtr.Zero)) throw new ExternalException("clipboard_busy");
        try { if (!EmptyClipboard()) throw new ExternalException("clipboard_busy"); }
        finally { CloseClipboard(); }
    }

    private static Task SetText(string text, CancellationToken token) =>
        WriteOpen(text.Length == 0 ? new Action(EmptyOpen) : () => Publish(new DataObject(DataFormats.UnicodeText, text)), token);

    private static bool HasPng() => PngFormat != 0 && IsClipboardFormatAvailable(PngFormat);

    private static bool HasImage() =>
        HasPng() || IsClipboardFormatAvailable(BitmapFormat) || IsClipboardFormatAvailable(DibFormat) || IsClipboardFormatAvailable(DibV5Format);

    private static string? OpenText()
    {
        var memory = GetClipboardData(UnicodeTextFormat);
        if (memory == IntPtr.Zero) return null;
        var pointer = GlobalLock(memory);
        if (pointer == IntPtr.Zero) return null;
        try
        {
            var text = Marshal.PtrToStringUni(pointer, (int)Math.Min((ulong)GlobalSize(memory) / 2, int.MaxValue));
            var end = text.IndexOf('\0');
            return end < 0 ? text : text[..end];
        }
        finally { GlobalUnlock(memory); }
    }

    private static string[]? OpenFiles()
    {
        var drop = GetClipboardData(FileDropFormat);
        if (drop == IntPtr.Zero) return null;
        var paths = new string[DragQueryFile(drop, uint.MaxValue, null, 0)];
        for (uint index = 0; index < paths.Length; index++)
        {
            var length = DragQueryFile(drop, index, null, 0);
            var path = new char[length + 1];
            if (DragQueryFile(drop, index, path, length + 1) != length) return null;
            paths[index] = new string(path, 0, (int)length);
        }
        return paths;
    }

    private sealed record CopiedImage(byte[]? Png, Bitmap? Bitmap);

    private static byte[]? OpenPng()
    {
        var memory = GetClipboardData(PngFormat);
        if (memory == IntPtr.Zero) return null;
        var pointer = GlobalLock(memory);
        if (pointer == IntPtr.Zero) return null;
        try
        {
            var size = (ulong)GlobalSize(memory);
            // One byte over the limit is enough to reject it.
            var bytes = new byte[(int)Math.Min(size, (ulong)MaxImageBytes + 1)];
            Marshal.Copy(pointer, bytes, 0, bytes.Length);
            return bytes.Length > 0 ? bytes : null;
        }
        finally { GlobalUnlock(memory); }
    }

    // Prefer a published PNG. Otherwise apply the conversion WinForms applies
    // to a copied picture: the clipboard keeps its bitmap; FromHbitmap copies
    // the pixels.
    private static CopiedImage? OpenImage()
    {
        if (HasPng() && OpenPng() is { } png) return new(png, null);
        var bitmap = GetClipboardData(BitmapFormat);
        return bitmap == IntPtr.Zero ? null : new(null, Image.FromHbitmap(bitmap));
    }

    // The clipboard is closed by now; decoding and encoding a screenshot takes
    // long enough to freeze the window, so callers run this elsewhere.
    // Returns the picture's digest, and the PNG to share unless the digest is
    // `unchanged`. A published PNG is shared as it is.
    private static (string Digest, byte[]? Png) Picture(CopiedImage copied, string? unchanged = null)
    {
        if (copied.Png is { Length: > MaxImageBytes }) throw new IOException("图片不能超过 20 MB");
        using var image = copied.Bitmap ?? Decode(copied.Png!);
        if ((long)image.Width * image.Height > 40_000_000) throw new IOException("图片不能超过 4000 万像素");
        var digest = ComputeImageDigest(image);
        if (digest == unchanged) return (digest, null);
        if (copied.Png != null) return (digest, copied.Png);
        using var output = new MemoryStream();
        image.Save(output, ImageFormat.Png);
        if (output.Length > MaxImageBytes) throw new IOException("图片不能超过 20 MB");
        return (digest, output.ToArray());
    }

    private static string? PictureDigest(CopiedImage copied)
    {
        if (copied.Png is { Length: > MaxImageBytes }) return null;
        using var image = copied.Bitmap ?? Decode(copied.Png!);
        return (long)image.Width * image.Height <= 40_000_000 ? ComputeImageDigest(image) : null;
    }

    private static Bitmap Decode(byte[] png)
    {
        using var stream = new MemoryStream(png, writable: false);
        using var image = Image.FromStream(stream);
        return new Bitmap(image);
    }

    private static async Task<string[]> SelectedFiles(CancellationToken token) =>
        IsClipboardFormatAvailable(FileDropFormat) ? await ReadOpen(OpenFiles, token) : [];

    // The names of the formats that decide whether a copy is text.
    private static List<string> TextFormats()
    {
        var formats = CellFormatNames.Where((_, index) => CellFormats[index] != 0 && IsClipboardFormatAvailable(CellFormats[index])).ToList();
        if (RichTextFormat != 0 && IsClipboardFormatAvailable(RichTextFormat)) formats.Add(DataFormats.Rtf);
        if (IsClipboardFormatAvailable(UnicodeTextFormat)) formats.Add(DataFormats.UnicodeText);
        return formats;
    }

    // A spreadsheet cell range or rich text is text, even when it also offers
    // a rendered picture (a cell range can offer one without RTF), and an
    // empty formatted cell stays empty text rather than becoming its picture.
    // Null means neither applies: a picture or plain text decides.
    internal static async Task<string?> CellOrRichText(IReadOnlyCollection<string> formats, Func<Task<string>> readText)
    {
        var cells = formats.Any(format => CellFormatNames.Contains(format));
        if (!cells && !formats.Contains(DataFormats.Rtf)) return null;
        var text = formats.Contains(DataFormats.UnicodeText) ? await readText() : "";
        return text.Length > 0 || cells ? text : null;
    }

    private static Task<string?> CellOrRichText(CancellationToken token) =>
        CellOrRichText(TextFormats(), () => ReadOpen(OpenText, token));

    public static uint Revision
    {
        get
        {
            if (!watching)
            {
                watching = true;
                timer.Tick += async (_, _) => await Collect();
                timer.Start();
            }
            return GetClipboardSequenceNumber();
        }
    }

    private static async Task<JsonElement> Cache(string action, string id = "")
    {
        var request = JsonSerializer.Serialize(new { action, cache_id = id });
        var result = await Backend.Json(["clipboard-files", "--json", "cache", request], CancellationToken.None, TimeSpan.FromSeconds(10), outputLimit: 30 << 20);
        if (result.Exit != 0) throw new IOException("clipboard_cache_operation_failed");
        return result.Data;
    }

    private static bool References(string[] selected, string[] owned)
    {
        var root = Path.GetDirectoryName(owned[0])!;
        return selected.Any(path => Path.GetFullPath(path).Equals(root, StringComparison.OrdinalIgnoreCase)
            || Path.GetFullPath(path).StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
            || root.StartsWith(Path.GetFullPath(path).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase));
    }

    private static async Task ReleaseLocal(string id)
    {
        try { await Cache("release", id); copies.Remove(id); }
        catch { /* The receipt remains available for the next ownership check. */ }
    }

    private static async Task Collect()
    {
        if (collecting) return;
        collecting = true;
        try
        {
            if (!loaded)
            {
                var result = await Cache("list");
                foreach (var item in result.GetProperty("selections").EnumerateArray())
                    copies.TryAdd(item.Text("cache_id"), item.GetProperty("paths").EnumerateArray().Select(path => path.GetString()!).ToArray());
                loaded = true;
            }
            if (copies.Count == 0) return;
            // Read the selection once per check; a busy clipboard retains its
            // files. Releasing a copy waits for a helper process, and the user
            // may copy one of the remaining copies meanwhile: once the
            // clipboard changes, this selection is stale, so stop and let the
            // next check read it again.
            var revision = GetClipboardSequenceNumber();
            var selected = await SelectedFiles(CancellationToken.None);
            foreach (var copy in copies.ToArray())
            {
                if (GetClipboardSequenceNumber() != revision) return;
                if (pending.Contains(copy.Key) || References(selected, copy.Value) || readers.Any(paths => References(paths, copy.Value))) continue;
                await ReleaseLocal(copy.Key);
            }
        }
        catch { /* An unreadable OS clipboard retains its files. */ }
        finally { collecting = false; }
    }

    private static string ConnectionID(JsonElement request)
    {
        var connection = request.Text("connection_id");
        return string.IsNullOrEmpty(connection) ? "local" : connection;
    }

    private static async Task ReleaseRemote(string connection, string id, CancellationToken token)
    {
        var response = await Backend.Json(["clipboard-files", "--json", "--connection", string.IsNullOrEmpty(connection) ? "local" : connection, "release", id], token, TimeSpan.FromSeconds(10));
        if (response.Exit != 0) throw new IOException("clipboard_selection_release_failed");
    }

    public static async Task<object> Release(JsonElement request, CancellationToken token)
    {
        var id = request.Text("files");
        if (!Guid.TryParse(id, out _)) throw new InvalidDataException("剪贴板文件标识无效");
        await ReleaseRemote(ConnectionID(request), id, token);
        return new { ok = true };
    }

    // Explicit actions outside synchronization: a copy button, an upload or a
    // paste without the shared clipboard. Same reads and order as
    // synchronization; a busy clipboard is an error the user can retry.
    public sealed record HostCopy(string[]? Files, string? Text, byte[]? Png);

    public static async Task<HostCopy> ReadContent(CancellationToken token)
    {
        if (IsClipboardFormatAvailable(FileDropFormat)) return new(await ReadOpen(OpenFiles, token), null, null);
        if (await CellOrRichText(token) is { } text) return new(null, text, null);
        if (HasImage())
        {
            var copied = await ReadOpen(OpenImage, token);
            return new(null, null, (await Task.Run(() => Picture(copied), token)).Png);
        }
        return new(null, await ReadText(token), null);
    }

    public static async Task<string> ReadText(CancellationToken token) =>
        IsClipboardFormatAvailable(UnicodeTextFormat) ? await ReadOpen(OpenText, token) : "";

    public static Task WriteText(string text, CancellationToken token) => SetText(text, token);

    // Write-side only: text that a guest echo must not replace. Besides RTF and
    // cells this covers CF_HTML (e.g. Figma layers, browser selections), which
    // CellOrRichText deliberately leaves out so an image copied with HTML and a
    // URL keeps its image priority on reads.
    internal static async Task<string?> PreservedText(IReadOnlyCollection<string> formats, Func<Task<string>> readText)
    {
        if (await CellOrRichText(formats, readText) is { } rich) return rich;
        if (!formats.Contains(DataFormats.Html) || !formats.Contains(DataFormats.UnicodeText)) return null;
        var text = await readText();
        return text.Length > 0 ? text : null;
    }

    // A guest may echo the host text with Unix line endings. Keep the original
    // clipboard owner and its native formats; genuinely new text still writes.
    internal static async Task<bool> IsHostEcho(IReadOnlyCollection<string> formats, Func<Task<string>> readText, string incoming) =>
        await PreservedText(formats, readText) is { } existing && existing.Replace("\r\n", "\n") == incoming.Replace("\r\n", "\n");

    private static Task<bool> IsHostEcho(string incoming, CancellationToken token)
    {
        var formats = TextFormats();
        if (HtmlFormat != 0 && IsClipboardFormatAvailable(HtmlFormat)) formats.Add(DataFormats.Html);
        return IsHostEcho(formats, () => ReadOpen(OpenText, token), incoming);
    }

    public static async Task<object> Read(JsonElement request, CancellationToken token)
    {
        var revision = Revision;
        try { return await ReadSnapshot(request, revision, token); }
        catch (ClipboardBusyException) { return new { revision, busy = true }; }
    }

    private static async Task<object> ReadSnapshot(JsonElement request, uint revision, CancellationToken token)
    {
        var capturedGeneration = generation;
        if (IsClipboardFormatAvailable(FileDropFormat))
        {
            var selected = await ReadOpen(OpenFiles, token);
            lastImageDigest = null;
            if (request.TryGetProperty("defer_files", out var defer) && defer.ValueKind == JsonValueKind.True)
                return new { revision, files_pending = true, count = selected.Length };
            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(token, sends.Token);
            readers.Add(selected);
            try
            {
                var connection = ConnectionID(request);
                var arguments = new List<string> { "clipboard-files", "--json", "--connection", connection, "send" };
                arguments.AddRange(selected);
                var response = await Backend.Json(arguments.ToArray(), cancellation.Token, TimeSpan.FromMinutes(30));
                if (response.Exit != 0) throw new IOException(response.Data.Text("message"));
                var files = response.Data.Text("files");
                if (capturedGeneration != generation || revision != Revision)
                {
                    try { await ReleaseRemote(connection, files, CancellationToken.None); } catch { }
                }
                return new { revision, files };
            }
            catch (OperationCanceledException) { throw new IOException("剪贴板文件传递已取消"); }
            finally { readers.Remove(selected); await Collect(); }
        }
        if (await CellOrRichText(token) is { } copied)
        {
            lastImageDigest = null;
            return new { revision, text = copied };
        }
        if (HasImage())
        {
            var picture = await ReadOpen(OpenImage, token);
            var initial = request.TryGetProperty("initial", out var initProp) && initProp.ValueKind == JsonValueKind.True;
            var previous = initial ? null : lastImageDigest;
            var (digest, png) = await Task.Run(() => Picture(picture, previous), token);
            if (png == null) return new { revision, unchanged = true };
            lastImageDigest = digest;
            return new { revision, png = Convert.ToBase64String(png) };
        }
        lastImageDigest = null;
        // An empty clipboard and one holding only other formats share as
        // empty text. A text copy that cannot be read now is busy, not empty.
        return new { revision, text = await ReadText(token) };
    }

    public static async Task<object> Write(JsonElement request, CancellationToken token)
    {
        _ = Revision;
        var currentGeneration = generation;
        string[]? paths = null;
        var cache = "";
        if (request.Text("files") is { Length: > 0 } id)
        {
            if (!Guid.TryParse(id, out _)) throw new InvalidDataException("剪贴板文件标识无效");
            try
            {
                var response = await Backend.Json(["clipboard-files", "--json", "--connection", ConnectionID(request), "receive", id], token, TimeSpan.FromMinutes(30));
                if (response.Exit != 0) throw new IOException(response.Data.Text("message"));
                paths = response.Data.GetProperty("paths").EnumerateArray().Select(value => value.GetString()!).ToArray();
                cache = response.Data.Text("cache_id");
                if (cache.Length != 0) { copies[cache] = paths; pending.Add(cache); }
            }
            catch { loaded = false; throw; }
        }
        try
        {
            if (currentGeneration != generation || request.TryGetProperty("revision", out var expected) && expected.GetUInt32() != Revision)
            {
                if (cache.Length != 0) await ReleaseLocal(cache);
                return new { revision = Revision, superseded = true };
            }
            if (paths != null)
            {
                lastImageDigest = null;
                var files = new StringCollection(); files.AddRange(paths);
                var data = new DataObject(); data.SetFileDropList(files);
                await WriteOpen(() => Publish(data), token);
            }
            else if (request.Text("png") is { Length: > 0 } png)
            {
                var bytes = Convert.FromBase64String(png);
                if (bytes.Length > MaxImageBytes) throw new InvalidDataException("图片不能超过 20 MB");
                using var input = new MemoryStream(bytes);
                using var image = Image.FromStream(input);
                if ((long)image.Width * image.Height > 40_000_000) throw new InvalidDataException("图片不能超过 4000 万像素");
                var digest = ComputeImageDigest(image);
                string? existing = null;
                if (HasImage())
                {
                    var current = await ReadOpen(OpenImage, token);
                    // Replace a picture that cannot be inspected.
                    try { existing = await Task.Run(() => PictureDigest(current), token); }
                    catch (Exception error) when (error is ArgumentException or ExternalException or OutOfMemoryException) { }
                }
                if (existing != digest)
                {
                    // Publish both DIB/Bitmap and PNG stream so transparency survives in modern Windows apps.
                    using var pngCopy = new MemoryStream(bytes, writable: false);
                    var data = new DataObject();
                    data.SetImage(image);
                    data.SetData("PNG", false, pngCopy);
                    await WriteOpen(() => Publish(data), token);
                }
                lastImageDigest = digest;
            }
            else if (request.TryGetProperty("text", out var text))
            {
                lastImageDigest = null;
                var value = text.GetString() ?? "";
                if (System.Text.Encoding.UTF8.GetByteCount(value) > 2 * 1024 * 1024) throw new InvalidDataException("文本不能超过 2 MB");
                if (!await IsHostEcho(value, token))
                    await SetText(value, token);
            }
            else throw new InvalidDataException("剪贴板格式无效");
            var writtenRevision = Revision;
            if (cache.Length != 0) { try { await Cache("publish", cache); } catch { } }
            return new { revision = writtenRevision };
        }
        catch (ClipboardBusyException) { return new { revision = Revision, busy = true }; }
        finally { pending.Remove(cache); await Collect(); }
    }
}
