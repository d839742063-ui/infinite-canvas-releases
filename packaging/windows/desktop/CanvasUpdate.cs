using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class CanvasUpdate
{
    private const string InstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\InfiniteCanvas";

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length == 2 && args[0] == "--wait-for-exit")
            return WaitForInstalledProcesses(args[1]);
        if (args.Length != 3) return 1;
        string installer = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "update.exe");
        string desktop = null;
        int result = 1;
        try
        {
            string installDir = Path.GetFullPath(args[0]).TrimEnd(Path.DirectorySeparatorChar);
            Version target = new Version(args[1]);
            string flags;
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(InstallKey))
            {
                string current = key == null ? null : key.GetValue("DisplayVersion") as string;
                Version installed;
                if (!Version.TryParse(current, out installed) || installed.CompareTo(target) >= 0 ||
                    !MatchesDirectory(key, installDir) || !File.Exists(Path.Combine(installDir, ".infinite-canvas-install")))
                    throw new InvalidOperationException("无法确认当前画布安装或更新版本。");
                flags = "/CANVASUPDATE" + (object.Equals(key.GetValue("HasShortcuts"), 1) ? "" : " /NOICONS");
            }
            desktop = Path.Combine(installDir, "InfiniteCanvas.exe");

            // 安装前再次检查本地文件，防止下载之后文件被替换。
            using (FileStream file = File.Open(installer, FileMode.Open, FileAccess.Read, FileShare.Read))
            using (SHA256 sha = SHA256.Create())
            {
                string digest = BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
                if (!digest.Equals(args[2], StringComparison.OrdinalIgnoreCase) ||
                    !String.Equals(FileVersionInfo.GetVersionInfo(installer).FileVersion, args[1], StringComparison.Ordinal))
                    throw new InvalidOperationException("安装包校验失败，未执行安装。");
                // NSIS 要求 /D= 为最后一个参数，安装目录即使有空格也不能加引号。
                using (Process process = Process.Start(new ProcessStartInfo(installer, flags + " /D=" + installDir)
                {
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    WorkingDirectory = Path.GetDirectoryName(installer)
                }))
                {
                    process.WaitForExit();
                    if (process.ExitCode != 0)
                        throw new InvalidOperationException("安装程序返回错误 " + process.ExitCode + "。");
                }
            }
            using (RegistryKey key = Registry.CurrentUser.OpenSubKey(InstallKey))
            {
                if (!MatchesDirectory(key, installDir) || !object.Equals(key.GetValue("DisplayVersion"), args[1]))
                    throw new InvalidOperationException("安装结束后无法确认新版本。");
            }
            result = 0;
        }
        catch (Exception error)
        {
            MessageBox.Show("无限画布更新失败。 " + error.Message, "无限画布", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        finally
        {
            try { File.Delete(installer); }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }

        if (desktop != null && File.Exists(desktop))
        {
            try
            {
                using (Process reopened = Process.Start(new ProcessStartInfo(desktop)
                {
                    UseShellExecute = false,
                    WorkingDirectory = Path.GetDirectoryName(desktop)
                })) { }
            }
            catch (System.ComponentModel.Win32Exception error)
            {
                MessageBox.Show("请从开始菜单重新打开无限画布。 " + error.Message, "无限画布",
                    MessageBoxButtons.OK, MessageBoxIcon.Information);
            }
        }
        return result;
    }

    private static int WaitForInstalledProcesses(string directory)
    {
        var elapsed = Stopwatch.StartNew();
        foreach (string file in new[] { "InfiniteCanvas.exe", @"runtime\pythonw.exe", @"runtime\python.exe" })
        {
            string expected = Path.GetFullPath(Path.Combine(directory, file));
            foreach (Process process in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(file)))
            {
                using (process)
                {
                    try
                    {
                        if (process.HasExited || !String.Equals(process.MainModule.FileName, expected, StringComparison.OrdinalIgnoreCase))
                            continue;
                        int remaining = Math.Max(0, 8000 - (int)elapsed.ElapsedMilliseconds);
                        if (!process.WaitForExit(remaining)) return 1;
                    }
                    catch (InvalidOperationException) { }
                    catch (System.ComponentModel.Win32Exception) { }
                }
            }
        }
        return 0;
    }

    private static bool MatchesDirectory(RegistryKey key, string expected)
    {
        string location = key == null ? null : key.GetValue("InstallLocation") as string;
        return !String.IsNullOrEmpty(location) &&
            String.Equals(Path.GetFullPath(location).TrimEnd(Path.DirectorySeparatorChar),
                          expected, StringComparison.OrdinalIgnoreCase);
    }
}
