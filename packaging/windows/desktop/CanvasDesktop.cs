using System;
using System.Collections.Specialized;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Cache;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class CanvasDesktop
{
    internal const string AppTitle = "无限画布";
    private static readonly string AppDirectory = AppDomain.CurrentDomain.BaseDirectory;
    private static readonly string InstanceName = GetInstanceName();
    private static readonly Regex LocalServiceMarker = GetLocalServiceMarker();
    private static readonly string DefaultProfile = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "InfiniteCanvas", "WebView2");

    [STAThread]
    private static int Main(string[] args)
    {
        string smokeMarker = null;
        try
        {
            if (args.Length == 0)
            {
                RunLocalLauncher("");
                return 0;
            }
            if (args.Length == 1 && args[0] == "--close")
                return CloseInstalledWindow();

            string address = null;
            string profile = DefaultProfile;
            for (int i = 0; i < args.Length; i += 2)
            {
                if (i + 1 >= args.Length) throw new ArgumentException("启动参数不完整。");
                switch (args[i])
                {
                    case "--url":
                        address = args[i + 1];
                        break;
                    case "--profile":
                        profile = Path.GetFullPath(args[i + 1]);
                        break;
                    case "--smoke-marker":
                        smokeMarker = Path.GetFullPath(args[i + 1]);
                        break;
                    default:
                        throw new ArgumentException("无法识别启动参数。");
                }
            }

            Uri url;
            if (!Uri.TryCreate(address, UriKind.Absolute, out url) ||
                url.Scheme != Uri.UriSchemeHttp ||
                (url.Host != "localhost" && url.Host != "127.0.0.1") ||
                url.AbsolutePath != "/index.html" ||
                url.UserInfo.Length != 0)
                throw new ArgumentException("画布地址必须是本机服务的首页。");

            using (var owner = new Mutex(false, InstanceName))
            {
                if (!TakeMutex(owner, 0))
                {
                    SignalWindow("-activate", 20);
                    return 0;
                }
                try
                {
                    Application.EnableVisualStyles();
                    Application.SetCompatibleTextRenderingDefault(false);
                    using (var window = new CanvasWindow(url, profile, smokeMarker, InstanceName))
                    {
                        Application.Run(window);
                        return window.ExitCode;
                    }
                }
                finally
                {
                    owner.ReleaseMutex();
                }
            }
        }
        catch (Exception error)
        {
            ShowFailure("无法打开无限画布。", error, smokeMarker);
            return 1;
        }
    }

    private static void RunLocalLauncher(string arguments)
    {
        string python = Path.Combine(AppDirectory, "runtime", "pythonw.exe");
        string launcher = Path.Combine(AppDirectory, "canvas_packaged_launcher.py");
        if (!File.Exists(python) || !File.Exists(launcher))
            throw new FileNotFoundException("缺少本地启动组件，请重新安装无限画布。");

        var info = new ProcessStartInfo(python, "-B \"" + launcher + "\"" + arguments);
        info.WorkingDirectory = AppDirectory;
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        using (Process process = Process.Start(info))
        {
            if (process == null) throw new InvalidOperationException("本地服务启动失败。");
        }
    }

    internal static void StopLocalService(int port)
    {
        try
        {
            RunLocalLauncher(" --shutdown --server-only --quiet --port " + port);
        }
        catch (System.ComponentModel.Win32Exception) { }
        catch (IOException) { }
        catch (InvalidOperationException) { }
    }

    internal static void RestartLocalService(int port)
    {
        RunLocalLauncher(" --no-browser --quiet --port " + port);
    }

    internal enum ServiceHealth
    {
        Ready,
        Missing,
        Unverified
    }

    internal static ServiceHealth ProbeLocalService(int port)
    {
        var request = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + port + "/_canvas/status");
        request.Proxy = null;
        request.AllowAutoRedirect = false;
        request.KeepAlive = false;
        request.Accept = "application/json";
        request.CachePolicy = new RequestCachePolicy(RequestCacheLevel.NoCacheNoStore);
        request.Timeout = 1500;
        request.ReadWriteTimeout = 1500;
        try
        {
            using (var response = (HttpWebResponse)request.GetResponse())
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
            {
                var buffer = new char[256];
                int length = reader.ReadBlock(buffer, 0, buffer.Length);
                if (response.StatusCode == HttpStatusCode.OK && length < buffer.Length &&
                    LocalServiceMarker.IsMatch(new string(buffer, 0, length)))
                    return ServiceHealth.Ready;
            }
        }
        catch (WebException error)
        {
            if (error.Response != null) error.Response.Dispose();
            if (error.Status == WebExceptionStatus.ConnectFailure || error.Status == WebExceptionStatus.Timeout)
                return ProbeLoopbackPort(port);
        }
        catch (IOException) { }
        return ServiceHealth.Unverified;
    }

    private static ServiceHealth ProbeLoopbackPort(int port)
    {
        using (var socket = new TcpClient(AddressFamily.InterNetwork))
        {
            try
            {
                IAsyncResult connection = socket.BeginConnect(IPAddress.Loopback, port, null, null);
                using (var ready = connection.AsyncWaitHandle)
                {
                    if (ready.WaitOne(3500)) socket.EndConnect(connection);
                }
            }
            catch (SocketException error)
            {
                if (error.SocketErrorCode == SocketError.ConnectionRefused)
                    return ServiceHealth.Missing;
            }
        }
        return ServiceHealth.Unverified;
    }

    private static string GetInstanceName()
    {
        return "Local\\InfiniteCanvasWindow-" + HashInstallDirectory(AppDirectory.ToUpperInvariant());
    }

    private static Regex GetLocalServiceMarker()
    {
        string id = HashInstallDirectory(AppDirectory.ToLowerInvariant()).ToLowerInvariant();
        return new Regex(@"\A\s*\{\s*""application""\s*:\s*""infinite-canvas-packaged-v1""\s*,\s*""installation""\s*:\s*""" +
            id + @"""\s*\}\s*\z", RegexOptions.CultureInvariant);
    }

    private static string HashInstallDirectory(string path)
    {
        string directory = Path.GetFullPath(path).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        using (var hash = SHA256.Create())
        {
            byte[] bytes = hash.ComputeHash(Encoding.UTF8.GetBytes(directory));
            return BitConverter.ToString(bytes, 0, 12).Replace("-", "");
        }
    }

    private static bool TakeMutex(Mutex mutex, int milliseconds)
    {
        try { return mutex.WaitOne(milliseconds); }
        catch (AbandonedMutexException) { return true; }
    }

    private static bool SignalWindow(string suffix, int attempts)
    {
        for (int i = 0; i < attempts; i++)
        {
            EventWaitHandle signal;
            if (EventWaitHandle.TryOpenExisting(InstanceName + suffix, out signal))
            {
                using (signal) signal.Set();
                return true;
            }
            Thread.Sleep(50);
        }
        return false;
    }

    private static int CloseInstalledWindow()
    {
        Mutex owner;
        if (!Mutex.TryOpenExisting(InstanceName, out owner)) return 0;
        using (owner)
        {
            if (!TakeMutex(owner, 0))
            {
                SignalWindow("-close", 20);
                if (!TakeMutex(owner, 5000)) return 1;
            }
            owner.ReleaseMutex();
        }
        return 0;
    }

    internal static void ShowFailure(string summary, Exception error, string smokeMarker)
    {
        if (smokeMarker != null)
        {
            try { File.WriteAllText(smokeMarker, "ERROR\n" + summary + "\n" + error.Message, Encoding.UTF8); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            return;
        }
        MessageBox.Show(summary + "\n\n" + error.Message, AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Error);
    }
}

internal sealed class CanvasWindow : Form
{
    private const int MaxRecoveryAttempts = 3;
    private readonly Uri url;
    private readonly string profile;
    private readonly string smokeMarker;
    private readonly WebView2 view;
    private RemoteCanvasWindow remoteCanvas;
    private RemoteCanvasWindow remoteDevice;
    private readonly NotifyIcon trayIcon;
    private readonly ContextMenuStrip trayMenu;
    private readonly string clipboardDownloadPrefix = "canvas-clipboard-" + Guid.NewGuid().ToString("N") + "-";
    private bool clipboardDownloadInProgress;
    private readonly EventWaitHandle closeSignal;
    private readonly EventWaitHandle activateSignal;
    private readonly System.Windows.Forms.Timer healthTimer;
    private RegisteredWaitHandle closeWait;
    private RegisteredWaitHandle activateWait;
    private bool reported;
    private bool exitRequested;
    private bool stopServiceOnExit = true;
    private bool closing;
    private bool closePending;
    private bool healthCheckInFlight;
    private bool verifiedLocalService;
    private int missingChecks;
    private int recoveryAttempts;
    private DateTime nextRecoveryAt;
    private DateTime lastRecoveryAt;

    internal int ExitCode { get; private set; }

    internal CanvasWindow(Uri url, string profile, string smokeMarker, string instanceName)
    {
        this.url = url;
        this.profile = profile;
        this.smokeMarker = smokeMarker;
        Text = CanvasDesktop.AppTitle;
        StartPosition = FormStartPosition.CenterScreen;
        Rectangle area = Screen.PrimaryScreen.WorkingArea;
        ClientSize = new Size(Math.Min(1360, area.Width - 40), Math.Min(860, area.Height - 64));
        MinimumSize = new Size(Math.Min(760, area.Width), Math.Min(500, area.Height));
        BackColor = Color.FromArgb(16, 16, 22);
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);

        trayMenu = new ContextMenuStrip();
        trayMenu.Items.Add("打开画布", null, (sender, args) => BringCanvasForward());
        trayMenu.Items.Add("退出", null, (sender, args) => ExitCanvas());
        trayIcon = new NotifyIcon
        {
            Icon = Icon ?? SystemIcons.Application,
            Text = CanvasDesktop.AppTitle,
            ContextMenuStrip = trayMenu,
            Visible = true
        };
        trayIcon.MouseDoubleClick += (sender, args) =>
        {
            if (args.Button == MouseButtons.Left) BringCanvasForward();
        };

        view = new WebView2();
        view.Dock = DockStyle.Fill;
        view.DefaultBackgroundColor = BackColor;
        Controls.Add(view);

        closeSignal = new EventWaitHandle(false, EventResetMode.AutoReset, instanceName + "-close");
        activateSignal = new EventWaitHandle(false, EventResetMode.AutoReset, instanceName + "-activate");
        healthTimer = new System.Windows.Forms.Timer { Interval = 5000 };
        healthTimer.Tick += CheckLocalService;
        Shown += WindowShown;
        FormClosing += WindowClosing;
        FormClosed += WindowClosed;
    }

    private async void WindowShown(object sender, EventArgs args)
    {
        closeWait = ThreadPool.RegisterWaitForSingleObject(closeSignal,
            delegate { PostToWindow(ExitForMaintenance); }, null, Timeout.Infinite, true);
        activateWait = ThreadPool.RegisterWaitForSingleObject(activateSignal,
            delegate { PostToWindow(BringCanvasForward); }, null, Timeout.Infinite, false);
        try
        {
            Directory.CreateDirectory(profile);
            var environment = await CoreWebView2Environment.CreateAsync(null, profile);
            if (IsDisposed || Disposing) return;
            await view.EnsureCoreWebView2Async(environment);
            if (IsDisposed || Disposing) return;

            var core = view.CoreWebView2;
            core.Settings.AreBrowserAcceleratorKeysEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.IsPasswordAutosaveEnabled = false;
            core.NavigationStarting += NavigationStarting;
            core.NewWindowRequested += NewWindowRequested;
            core.WebMessageReceived += WebMessageReceived;
            core.DownloadStarting += DownloadStarting;
            core.NavigationCompleted += NavigationCompleted;
            await core.AddScriptToExecuteOnDocumentCreatedAsync(
                "if (window === window.top && location.origin === '" + url.GetLeftPart(UriPartial.Authority) +
                "' && location.pathname === '/index.html') Object.defineProperty(window," +
                "'__canvasClipboardDownloadPrefix',{value:'" + clipboardDownloadPrefix + "'});");
            if (IsDisposed || Disposing) return;
            core.Navigate(url.AbsoluteUri);
        }
        catch (Exception error)
        {
            if (IsDisposed || Disposing) return;
            ExitCode = 1;
            CanvasDesktop.ShowFailure("无法初始化画布窗口。请确认 Microsoft Edge WebView2 运行时可用。", error, smokeMarker);
            ExitCanvas();
        }
    }

    private void NavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
    {
        Uri target;
        if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out target) ||
            target.Scheme != url.Scheme || target.Host != url.Host || target.Port != url.Port)
            e.Cancel = true;
    }

    private void WebMessageReceived(object sender, CoreWebView2WebMessageReceivedEventArgs e)
    {
        Uri source;
        if (!Uri.TryCreate(e.Source, UriKind.Absolute, out source) ||
            source.GetLeftPart(UriPartial.Authority) != url.GetLeftPart(UriPartial.Authority) ||
            source.AbsolutePath != "/index.html")
            return;
        string command;
        try { command = e.TryGetWebMessageAsString(); }
        catch (ArgumentException) { return; }
        if (command == "canvas-close-remote-device")
        {
            PostToWindow(CloseRemoteDevice);
            return;
        }
        if (command == null || command.Length > 650 || !command.StartsWith("canvas-open-device|", StringComparison.Ordinal))
            return;
        string[] parts = command.Split('|');
        Uri target, portal;
        if (parts.Length == 4 && TryRemoteOrigin(parts[1], out target) && TryRemoteOrigin(parts[2], out portal) &&
            Regex.IsMatch(parts[3], @"\A[A-Za-z0-9_-]{43}\z"))
            PostToWindow(() => OpenRemoteDevice(target, portal.GetLeftPart(UriPartial.Authority), parts[3]));
    }

    private static bool TryRemoteOrigin(string value, out Uri target)
    {
        return Uri.TryCreate(value, UriKind.Absolute, out target) && RemoteCanvasWindow.IsCanvasAddress(target) &&
            target.AbsolutePath == "/" && target.Query.Length == 0 && target.Fragment.Length == 0;
    }

    private void OpenRemoteDevice(Uri target, string portal, string ticket)
    {
        if (remoteDevice == null || remoteDevice.IsDisposed)
        {
            var directory = Path.Combine(Path.GetDirectoryName(profile), "RemoteDevice");
            remoteDevice = new RemoteCanvasWindow(directory, Icon, deviceWindow: true);
            remoteDevice.GoToDevice(target, portal, ticket);
            remoteDevice.Show();
            return;
        }
        remoteDevice.GoToDevice(target, portal, ticket);
        if (remoteDevice.WindowState == FormWindowState.Minimized) remoteDevice.WindowState = FormWindowState.Normal;
        remoteDevice.Activate();
    }

    private void CloseRemoteDevice()
    {
        if (remoteDevice != null && !remoteDevice.IsDisposed) remoteDevice.Close();
    }

    private void ShowRemoteCanvas(Uri target)
    {
        if (remoteCanvas == null || remoteCanvas.IsDisposed)
        {
            var directories = Path.Combine(Path.GetDirectoryName(profile), "RemoteCanvas");
            remoteCanvas = new RemoteCanvasWindow(directories, Icon);
            if (target != null) remoteCanvas.GoToAccount(target);
            remoteCanvas.Show();
            return;
        }
        if (target != null) remoteCanvas.GoToAccount(target);
        if (remoteCanvas.WindowState == FormWindowState.Minimized) remoteCanvas.WindowState = FormWindowState.Normal;
        remoteCanvas.Activate();
    }

    private void NewWindowRequested(object sender, CoreWebView2NewWindowRequestedEventArgs e)
    {
        e.Handled = true;
        Uri target;
        if (!e.IsUserInitiated || !Uri.TryCreate(e.Uri, UriKind.Absolute, out target) ||
            target.Scheme != Uri.UriSchemeHttps || target.UserInfo.Length != 0)
            return;
        bool arkLink = target.Port == 443 && (target.Host == "ark.volcengine.com" ||
            target.Host == "console.volcengine.com" || target.Host == "docs.volcengine.com");
        bool updateLink = target.Port == 443 && target.Host == "github.com" && target.Query.Length == 0 && target.Fragment.Length == 0 &&
            Regex.IsMatch(target.AbsolutePath, @"\A/[\w.-]+/[\w.-]+/releases/download/v?[0-9]+\.[0-9]+\.[0-9]+/[^/]+-Setup-Windows-x64\.exe\z");
        if (RemoteCanvasWindow.IsCanvasAddress(target) && target.AbsolutePath == "/account" &&
            target.Query.Length == 0 && target.Fragment.Length == 0)
        {
            PostToWindow(() => ShowRemoteCanvas(target));
            return;
        }
        if (!arkLink && !updateLink) return;

        PostToWindow(delegate
        {
            try
            {
                using (Process external = Process.Start(new ProcessStartInfo(target.AbsoluteUri) { UseShellExecute = true })) { }
            }
            catch (System.ComponentModel.Win32Exception error)
            {
                CanvasDesktop.ShowFailure("无法在默认浏览器打开链接。", error, null);
            }
        });
    }

    private void NavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
    {
        if (reported) return;
        reported = true;
        if (!e.IsSuccess)
        {
            ExitCode = 1;
            CanvasDesktop.ShowFailure("本地画布页面加载失败。请关闭窗口，再从无限画布快捷方式打开。", new IOException(e.WebErrorStatus.ToString()), smokeMarker);
            ExitCanvas();
            return;
        }
        healthTimer.Start();
        CheckLocalService(this, EventArgs.Empty);
        if (smokeMarker == null) return;
        try
        {
            var core = view.CoreWebView2;
            File.WriteAllText(smokeMarker, "READY\n" + core.DocumentTitle + "\n" + core.Source, Encoding.UTF8);
        }
        catch (Exception error)
        {
            ExitCode = 1;
            CanvasDesktop.ShowFailure("无法保存窗口测试结果。", error, smokeMarker);
            ExitCanvas();
        }
    }

    private async void CheckLocalService(object sender, EventArgs args)
    {
        if (closing || healthCheckInFlight)
            return;

        healthCheckInFlight = true;
        try
        {
            var health = await Task.Run(() => CanvasDesktop.ProbeLocalService(url.Port));
            if (closing || IsDisposed || Disposing) return;
            if (health == CanvasDesktop.ServiceHealth.Ready) verifiedLocalService = true;
            if (health != CanvasDesktop.ServiceHealth.Missing)
            {
                missingChecks = 0;
                return;
            }

            if (!verifiedLocalService || ++missingChecks < 2 || recoveryAttempts >= MaxRecoveryAttempts ||
                DateTime.UtcNow < nextRecoveryAt)
                return;
            missingChecks = 0;
            recoveryAttempts++;
            nextRecoveryAt = DateTime.UtcNow.AddSeconds(10 * (1 << (recoveryAttempts - 1)));
            try
            {
                CanvasDesktop.RestartLocalService(url.Port);
                lastRecoveryAt = DateTime.UtcNow;
            }
            catch (System.ComponentModel.Win32Exception) { }
            catch (IOException) { }
            catch (InvalidOperationException) { }
        }
        finally
        {
            healthCheckInFlight = false;
        }
    }

    private void DownloadStarting(object sender, CoreWebView2DownloadStartingEventArgs e)
    {
        string suggestedName = Path.GetFileName(e.ResultFilePath);
        if (suggestedName != null && suggestedName.StartsWith(clipboardDownloadPrefix, StringComparison.Ordinal))
        {
            DownloadVideoForClipboard(e, suggestedName.Substring(clipboardDownloadPrefix.Length));
            return;
        }

        var deferral = e.GetDeferral();
        e.Handled = true;
        if (PostToWindow(delegate
        {
            try
            {
                using (var dialog = new SaveFileDialog())
                {
                    dialog.Title = "保存画布文件";
                    dialog.FileName = Path.GetFileName(e.ResultFilePath);
                    dialog.Filter = "所有文件 (*.*)|*.*";
                    dialog.AddExtension = true;
                    dialog.DefaultExt = Path.GetExtension(dialog.FileName).TrimStart('.');
                    dialog.OverwritePrompt = true;
                    dialog.RestoreDirectory = true;
                    if (dialog.ShowDialog(this) == DialogResult.OK) e.ResultFilePath = dialog.FileName;
                    else e.Cancel = true;
                }
            }
            catch (Exception error)
            {
                e.Cancel = true;
                CanvasDesktop.ShowFailure("无法保存画布文件。", error, smokeMarker);
            }
            finally
            {
                deferral.Complete();
            }
        })) return;
        e.Cancel = true;
        deferral.Complete();
    }

    private void DownloadVideoForClipboard(CoreWebView2DownloadStartingEventArgs e, string request)
    {
        e.Handled = true;
        Match match = Regex.Match(request, @"\A([0-9a-f]{32})-(.+)\z");
        if (!match.Success)
        {
            e.Cancel = true;
            return;
        }
        string id = match.Groups[1].Value;
        string fileName = match.Groups[2].Value;
        var operation = e.DownloadOperation;
        Uri source;
        if (clipboardDownloadInProgress ||
            !Uri.TryCreate(view.CoreWebView2.Source, UriKind.Absolute, out source) ||
            source.GetLeftPart(UriPartial.Path) != url.GetLeftPart(UriPartial.Path) ||
            !operation.Uri.StartsWith("blob:" + url.GetLeftPart(UriPartial.Authority) + "/", StringComparison.Ordinal) ||
            fileName.Length > 110 || fileName.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0 ||
            fileName != Path.GetFileName(fileName) ||
            !Regex.IsMatch(Path.GetExtension(fileName), @"\A\.(mp4|webm|mov|mkv|avi|m4v|wmv|mpg|mpeg|m2ts|mts|ts|ogv|3gp|3g2|flv|asf|mxf|vob)\z", RegexOptions.IgnoreCase))
        {
            e.Cancel = true;
            ReportClipboardDownload(id, false);
            return;
        }

        string cacheRoot = Path.Combine(profile, "ClipboardFiles");
        string directory = Path.Combine(cacheRoot, Guid.NewGuid().ToString("N"));
        string filePath = Path.Combine(directory, fileName);
        try
        {
            Directory.CreateDirectory(directory);
            e.ResultFilePath = filePath;
            EventHandler<object> completed = null;
            completed = delegate
            {
                if (operation.State == CoreWebView2DownloadState.InProgress) return;
                operation.StateChanged -= completed;
                clipboardDownloadInProgress = false;
                bool copied = false;
                try
                {
                    if (closing || operation.State != CoreWebView2DownloadState.Completed) return;
                    long length = new FileInfo(filePath).Length;
                    ulong? expectedLength = operation.TotalBytesToReceive;
                    if (length <= 0 || (expectedLength.HasValue && (ulong)length != expectedLength.Value)) return;
                    var data = new DataObject();
                    data.SetFileDropList(new StringCollection { filePath });
                    using (var effect = new MemoryStream(BitConverter.GetBytes((int)DragDropEffects.Copy)))
                    {
                        data.SetData("Preferred DropEffect", false, effect);
                        Clipboard.SetDataObject(data, true, 10, 50);
                    }
                    copied = true;
                    Task.Run(() => CleanOldClipboardFiles(cacheRoot, directory));
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                catch (System.Runtime.InteropServices.ExternalException) { }
                finally
                {
                    if (!copied) DeleteClipboardDirectory(directory);
                    ReportClipboardDownload(id, copied);
                }
            };
            operation.StateChanged += completed;
            clipboardDownloadInProgress = true;
        }
        catch (IOException)
        {
            e.Cancel = true;
            DeleteClipboardDirectory(directory);
            ReportClipboardDownload(id, false);
        }
        catch (UnauthorizedAccessException)
        {
            e.Cancel = true;
            DeleteClipboardDirectory(directory);
            ReportClipboardDownload(id, false);
        }
    }

    private void ReportClipboardDownload(string id, bool copied)
    {
        if (!closing && !IsDisposed && !Disposing)
            view.CoreWebView2.PostWebMessageAsString("canvas-clipboard-video:" + id + (copied ? ":ok" : ":error"));
    }

    private static void CleanOldClipboardFiles(string root, string currentDirectory)
    {
        try
        {
            DateTime oldest = DateTime.UtcNow.AddDays(-7);
            foreach (var directory in new DirectoryInfo(root).EnumerateDirectories())
                if (directory.FullName != currentDirectory && directory.LastWriteTimeUtc < oldest &&
                    Regex.IsMatch(directory.Name, @"\A[0-9a-f]{32}\z") && (directory.Attributes & FileAttributes.ReparsePoint) == 0)
                    DeleteClipboardDirectory(directory.FullName);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private static void DeleteClipboardDirectory(string directory)
    {
        try
        {
            foreach (string file in Directory.EnumerateFiles(directory)) File.Delete(file);
            Directory.Delete(directory);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private bool PostToWindow(Action action)
    {
        if (!IsHandleCreated || IsDisposed || Disposing) return false;
        try
        {
            BeginInvoke(action);
            return true;
        }
        catch (InvalidOperationException) { return false; }
    }

    private void BringCanvasForward()
    {
        if (closing) return;
        if (!Visible) Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    private void ExitCanvas()
    {
        if (IsDisposed || Disposing) return;
        exitRequested = true;
        Close();
    }

    private void ExitForMaintenance()
    {
        // The launcher that signalled --close is already shutting down the service.
        stopServiceOnExit = false;
        ExitCanvas();
    }

    private async void WindowClosing(object sender, FormClosingEventArgs args)
    {
        if (args.CloseReason == CloseReason.UserClosing && !exitRequested)
        {
            args.Cancel = true;
            Hide();
            return;
        }

        closing = true;
        healthTimer.Stop();
        var pendingStart = lastRecoveryAt.AddSeconds(1.5) - DateTime.UtcNow;
        if (args.CloseReason != CloseReason.UserClosing || pendingStart <= TimeSpan.Zero)
            return;

        args.Cancel = true;
        if (closePending) return;
        closePending = true;
        await Task.Delay(pendingStart);
        closePending = false;
        if (!IsDisposed && !Disposing) Close();
    }

    private void WindowClosed(object sender, FormClosedEventArgs args)
    {
        CloseRemoteDevice();
        if (remoteCanvas != null && !remoteCanvas.IsDisposed) remoteCanvas.Close();
        trayIcon.Visible = false;
        trayIcon.Dispose();
        trayMenu.Dispose();
        healthTimer.Dispose();
        if (closeWait != null) closeWait.Unregister(null);
        if (activateWait != null) activateWait.Unregister(null);
        closeSignal.Dispose();
        activateSignal.Dispose();
        if (stopServiceOnExit) CanvasDesktop.StopLocalService(url.Port);
    }
}
