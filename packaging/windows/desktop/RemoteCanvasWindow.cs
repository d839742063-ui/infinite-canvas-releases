using System;
using System.Drawing;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class RemoteCanvasWindow : Form
{
    private static readonly Regex FunnelHost =
        new Regex(@"\A[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\z", RegexOptions.CultureInvariant);
    private readonly WebView2 view;
    private readonly TextBox address;
    private readonly Button connect;
    private readonly Button devices;
    private readonly Button signOut;
    private readonly Label status;
    private readonly string profileDirectory;
    private readonly string lastAddressFile;
    private readonly bool deviceWindow;
    private Uri account;
    private Uri pending;
    private Uri afterSignOut;
    private SignOutStep signOutStep;
    private string signOutNotice = "";
    private Uri deviceAddress;
    private string devicePortal;
    private string deviceTicket;

    private enum SignOutStep { None, OpenPortal, Submit }

    internal RemoteCanvasWindow(string dataDirectory, Icon icon, bool deviceWindow = false)
    {
        this.deviceWindow = deviceWindow;
        profileDirectory = Path.Combine(dataDirectory, "WebView2");
        lastAddressFile = Path.Combine(dataDirectory, "account-url.txt");
        Text = deviceWindow ? "无限画布 · 远端画布" : "无限画布 · 账号管理";
        Icon = icon;
        StartPosition = FormStartPosition.CenterScreen;
        Rectangle screen = Screen.PrimaryScreen.WorkingArea;
        ClientSize = new Size(Math.Min(1280, screen.Width - 40), Math.Min(830, screen.Height - 65));
        MinimumSize = new Size(Math.Min(590, screen.Width), Math.Min(430, screen.Height));
        BackColor = Color.FromArgb(25, 25, 25);
        ForeColor = Color.FromArgb(235, 235, 235);

        var layout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 3, ColumnCount = 1 };
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        Controls.Add(layout);
        var toolbar = new TableLayoutPanel
        {
            Dock = DockStyle.Fill, AutoSize = true, ColumnCount = 5, Padding = new Padding(12, 6, 12, 6),
            BackColor = Color.FromArgb(35, 35, 35)
        };
        toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
        var addressLabel = new Label { Text = "账号入口网址", AutoSize = true, Anchor = AnchorStyles.Left };
        address = new TextBox
        {
            AccessibleName = "账号入口网址", Anchor = AnchorStyles.Left | AnchorStyles.Right,
            MaxLength = 260, BorderStyle = BorderStyle.FixedSingle,
            BackColor = Color.FromArgb(24, 24, 24), ForeColor = ForeColor
        };
        connect = ToolButton("登录账号");
        devices = ToolButton("账号与设备");
        signOut = ToolButton("退出登录");
        devices.Enabled = false;
        signOut.Enabled = false;
        toolbar.Controls.Add(addressLabel, 0, 0);
        toolbar.Controls.Add(address, 1, 0);
        toolbar.Controls.Add(connect, 2, 0);
        toolbar.Controls.Add(devices, 3, 0);
        toolbar.Controls.Add(signOut, 4, 0);
        layout.Controls.Add(toolbar, 0, 0);
        toolbar.Visible = !deviceWindow;

        view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = BackColor, Margin = Padding.Empty };
        layout.Controls.Add(view, 0, 1);
        status = new Label
        {
            AutoSize = true, Dock = DockStyle.Fill, Padding = new Padding(12, 7, 12, 7),
            Margin = Padding.Empty, Text = deviceWindow ? "正在打开远端画布…" : "打开对方的账号入口，再用该账号和密码登录。"
        };
        layout.Controls.Add(status, 0, 2);
        connect.Click += delegate { ConnectAddress(); };
        devices.Click += delegate { if (account != null) GoToAccount(account); };
        signOut.Click += delegate { if (account != null) BeginSignOut(account); };
        address.KeyDown += delegate(object sender, KeyEventArgs args)
        {
            if (args.KeyCode != Keys.Enter) return;
            args.SuppressKeyPress = true;
            ConnectAddress();
        };
        Shown += InitializeView;
        if (deviceWindow)
        {
            FormClosing += delegate
            {
                if (view.CoreWebView2 != null) view.CoreWebView2.CookieManager.DeleteAllCookies();
            };
        }
        else
            LoadLastAddress();
    }

    private static Button ToolButton(string label)
    {
        var button = new Button
        {
            Text = label, AutoSize = true, MinimumSize = new Size(70, 30), FlatStyle = FlatStyle.Flat,
            BackColor = Color.FromArgb(52, 52, 52), ForeColor = Color.White, UseVisualStyleBackColor = false
        };
        button.FlatAppearance.BorderColor = Color.FromArgb(75, 75, 75);
        return button;
    }

    internal static bool IsCanvasAddress(Uri target)
    {
        return target != null && target.IsAbsoluteUri && target.Scheme == Uri.UriSchemeHttps &&
            (target.Port == 443 || target.Port == 8443 || target.Port == 10000) &&
            target.UserInfo.Length == 0 && FunnelHost.IsMatch(target.Host);
    }

    private static Uri AccountUri(string value)
    {
        Uri target;
        if (!Uri.TryCreate(value.Trim(), UriKind.Absolute, out target) || !IsCanvasAddress(target) ||
            (target.AbsolutePath != "/" && target.AbsolutePath != "/account" && target.AbsolutePath != "/account/") ||
            target.Query.Length != 0 || target.Fragment.Length != 0)
            return null;
        return new Uri(target.GetLeftPart(UriPartial.Authority) + "/account");
    }

    internal void GoToAccount(Uri target)
    {
        Uri normalized = AccountUri(target.AbsoluteUri);
        if (normalized == null || signOutStep != SignOutStep.None) return;
        if (account != null && account != normalized)
        {
            BeginSignOut(normalized);
            return;
        }
        signOutNotice = "";
        QueueAccount(normalized);
    }

    internal void GoToDevice(Uri target, string portal, string ticket)
    {
        deviceAddress = target;
        devicePortal = portal;
        deviceTicket = ticket;
        ShowStatus("正在打开远端画布…");
        NavigateDevice();
    }

    private void NavigateDevice()
    {
        var core = view.CoreWebView2;
        if (core == null || deviceAddress == null || deviceTicket == null) return;
        var target = new Uri(deviceAddress, "/account/connect-desktop");
        string fields = "portal=" + Uri.EscapeDataString(devicePortal) + "&ticket=" + Uri.EscapeDataString(deviceTicket);
        deviceTicket = null;
        var request = core.Environment.CreateWebResourceRequest(target.AbsoluteUri, "POST",
            new MemoryStream(Encoding.ASCII.GetBytes(fields)), "Content-Type: application/x-www-form-urlencoded");
        core.NavigateWithWebResourceRequest(request);
    }

    private void QueueAccount(Uri destination)
    {
        address.Text = destination.AbsoluteUri;
        pending = destination;
        ShowStatus("正在连接账号入口…");
        NavigatePending();
    }

    private void ConnectAddress()
    {
        Uri target = AccountUri(address.Text);
        if (target == null)
        {
            ShowStatus("请输入完整的 Tailscale HTTPS 账号入口网址。");
            address.Focus();
            return;
        }
        GoToAccount(target);
    }

    private void LoadLastAddress()
    {
        try
        {
            var file = new FileInfo(lastAddressFile);
            if (file.Exists && file.Length <= 1024)
            {
                Uri saved = AccountUri(File.ReadAllText(lastAddressFile, Encoding.UTF8));
                if (saved != null) address.Text = saved.AbsoluteUri;
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private void NavigatePending()
    {
        if (view.CoreWebView2 == null || pending == null) return;
        account = pending;
        pending = null;
        devices.Enabled = true;
        signOut.Enabled = true;
        try { File.WriteAllText(lastAddressFile, account.AbsoluteUri, Encoding.UTF8); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        view.CoreWebView2.Navigate(account.AbsoluteUri + "?desktop=1");
    }

    private void BeginSignOut(Uri destination)
    {
        if (view.CoreWebView2 == null || signOutStep != SignOutStep.None) return;
        afterSignOut = destination;
        signOutStep = SignOutStep.OpenPortal;
        address.Enabled = connect.Enabled = devices.Enabled = signOut.Enabled = false;
        ShowStatus("正在退出登录…");
        view.CoreWebView2.Navigate(account.AbsoluteUri);
    }

    private void FinishSignOut(bool confirmed)
    {
        var destination = afterSignOut ?? account;
        signOutStep = SignOutStep.None;
        afterSignOut = null;
        view.CoreWebView2.CookieManager.DeleteAllCookies();
        address.Enabled = connect.Enabled = true;
        account = null;
        signOutNotice = confirmed ? "已退出登录。" : "已在本机退出。账号入口暂时未确认退出。";
        QueueAccount(destination);
    }

    private async void NavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs navigation)
    {
        if (navigation.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled || IsDisposed || Disposing) return;
        var core = view.CoreWebView2;
        Uri page;
        bool atPortal = Uri.TryCreate(core.Source, UriKind.Absolute, out page) && account != null &&
            page.GetLeftPart(UriPartial.Authority) == account.GetLeftPart(UriPartial.Authority) &&
            page.AbsolutePath == "/account";

        if (signOutStep == SignOutStep.OpenPortal && navigation.IsSuccess && atPortal)
        {
            signOutStep = SignOutStep.Submit;
            try
            {
                await core.ExecuteScriptAsync("(function(){var form=document.createElement('form');" +
                    "form.method='POST';form.action='/account/logout';document.body.appendChild(form);form.submit();})();");
            }
            catch (Exception)
            {
                if (!IsDisposed && !Disposing && signOutStep == SignOutStep.Submit) FinishSignOut(false);
            }
            return;
        }
        bool signedOut = atPortal && page.Query == "?signedOut=1";
        if (signOutStep != SignOutStep.None || signedOut)
        {
            FinishSignOut(signedOut);
            return;
        }
        if (!navigation.IsSuccess && navigation.HttpStatusCode == 0)
        {
            // 显示真实 WebView 错误码，便于定位（之前只有笼统提示，无法区分 DNS/证书/代理等）
            string detail = navigation.WebErrorStatus.ToString() + " / HTTP " + navigation.HttpStatusCode;
            string at = "";
            try { at = " @ " + core.Source; } catch (Exception) { }
            ShowStatus((deviceWindow ? "连接远端画布失败" : "连接失败") + "（" + detail + at + "）。请确认网址正确且对方已开启公网共享。");
        }
        else
        {
            ShowStatus(signOutNotice);
            signOutNotice = "";
        }
    }

    private async void InitializeView(object sender, EventArgs args)
    {
        try
        {
            Directory.CreateDirectory(profileDirectory);
            // 使用默认 WebView2 环境（跟随系统代理）。之前尝试强制 --no-proxy-server，
            // 但在代理/直连都可达的网络里反而让账号窗口无法加载，已回退。
            var environment = await CoreWebView2Environment.CreateAsync(null, profileDirectory);
            if (IsDisposed || Disposing) return;
            await view.EnsureCoreWebView2Async(environment);
            if (IsDisposed || Disposing) return;

            var core = view.CoreWebView2;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsWebMessageEnabled = false;
            core.Settings.IsPasswordAutosaveEnabled = false;
            core.Settings.IsGeneralAutofillEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            core.Settings.AreBrowserAcceleratorKeysEnabled = false;
            core.NavigationStarting += CheckNavigation;
            core.FrameNavigationStarting += CheckNavigation;
            core.NewWindowRequested += delegate(object _, CoreWebView2NewWindowRequestedEventArgs request)
            {
                request.Handled = true;
            };
            core.NavigationCompleted += NavigationCompleted;
            if (deviceWindow)
            {
                NavigateDevice();
                return;
            }
            if (pending == null)
            {
                address.Focus();
                address.SelectAll();
            }
            NavigatePending();
        }
        catch (Exception error)
        {
            if (IsDisposed || Disposing) return;
            connect.Enabled = false;
            ShowStatus("远端窗口初始化失败，请检查 WebView2 运行时。");
            CanvasDesktop.ShowFailure("无法打开远端画布窗口。", error, null);
        }
    }

    private static void CheckNavigation(object sender, CoreWebView2NavigationStartingEventArgs args)
    {
        Uri target;
        if (args.Uri != "about:blank" &&
            (!Uri.TryCreate(args.Uri, UriKind.Absolute, out target) || !IsCanvasAddress(target)))
            args.Cancel = true;
    }

    private void ShowStatus(string message)
    {
        status.Text = message;
        status.Visible = message.Length != 0;
    }
}
