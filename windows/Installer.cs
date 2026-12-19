using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

// Одна копия программы на пользователя. Личные данные не входят в каталог версий.
public sealed class Installer
{
    const string Repo = "sSad1qq/Instagram-Reels-Parser";
    const string Latest = "https://api.github.com/repos/" + Repo + "/commits/main";
    const string Uv = "https://github.com/astral-sh/uv/releases/download/0.13.7/uv-x86_64-pc-windows-msvc.zip";
    const string UvArchive = "0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021";
    const string UvBinary = "1791d7a9ed5b6df13ccf80f102e025c333010d96326b4ff0262aa3b578835c5a";
    const string Package = "Install-Reels-Windows.zip";
    const string Launcher = "Install Reels.exe";
    const string Python = @".venv\Scripts\python.exe";
    const string Check = "-X utf8 -I -m reels setup --check-installation";
    static readonly Regex Sha = new Regex(@"\A(?:[a-f0-9]{40}|[a-f0-9]{64})\z");
    static readonly Regex Id = new Regex(@"\A[a-f0-9]{12}\.[a-f0-9]{8}\z");
    readonly string root, versions, active;
    readonly string[] shortcuts;
    readonly Action<string, string> download;
    string current = "", previous = "";

    public Installer(string directory, string[] destinations, Action<string, string> fetch)
    {
        root = Path.GetFullPath(directory);
        versions = Path.Combine(root, "v");
        active = Path.Combine(root, "active");
        shortcuts = destinations;
        download = fetch;
    }

    static void CheckPath(string path)
    {
        try
        {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("В папке программы обнаружена ссылка. Проверьте путь к Reels.");
        }
        catch (FileNotFoundException) { }
        catch (DirectoryNotFoundException) { }
    }

    static string RandomName() => Guid.NewGuid().ToString("N").Substring(0, 8);

    static void Remove(string path)
    {
        try
        {
            CheckPath(path);
            if (Directory.Exists(path)) Directory.Delete(path, true);
        }
        catch (Exception e) when (e is IOException || e is UnauthorizedAccessException)
        {
            Console.Error.WriteLine("Не удалось очистить папку «" + path + "».");
        }
    }

    public static void Download(string url, string path)
    {
        bool latest = url == Latest;
        var request = (HttpWebRequest)WebRequest.Create(url);
        request.UserAgent = "Reels-Windows";
        request.Accept = latest ? "application/vnd.github.sha" : "application/octet-stream";
        request.Timeout = request.ReadWriteTimeout = latest ? 12000 : 120000;
        using var response = (HttpWebResponse)request.GetResponse();
        if (response.StatusCode != HttpStatusCode.OK || response.ResponseUri.Scheme != "https")
            throw new InvalidDataException("Проверьте доступ к GitHub.");
        using var input = response.GetResponseStream();
        using var output = new FileStream(path, FileMode.CreateNew);
        byte[] buffer = new byte[65536];
        int left = latest ? 256 : 32 * 1024 * 1024;
        int n;
        while ((n = input.Read(buffer, 0, buffer.Length)) > 0)
        {
            if ((left -= n) < 0) throw new InvalidDataException("Превышен размер загрузки.");
            output.Write(buffer, 0, n);
        }
    }

    static void Verify(string path, string expected)
    {
        CheckPath(path);
        using var input = File.OpenRead(path);
        using var hash = SHA256.Create();
        if (BitConverter.ToString(hash.ComputeHash(input)).Replace("-", "").ToLowerInvariant() != expected)
            throw new InvalidDataException("Не совпала контрольная сумма uv. Запуск отменён.");
    }

    static void ExtractTool(string archive, string name, string target, int limit)
    {
        using var zip = ZipFile.OpenRead(archive);
        var file = zip.GetEntry(name);
        if (file == null || file.Length == 0 || file.Length > limit)
            throw new InvalidDataException("В архиве отсутствует корректный " + name);
        file.ExtractToFile(target);
    }

    string PrepareUv(string work)
    {
        string tool = Path.Combine(root, "uv-0.13.7.exe");
        if (!File.Exists(tool))
        {
            Console.WriteLine("Скачиваем менеджер Python с GitHub и проверяем контрольную сумму…");
            string zip = Path.Combine(work, "uv.zip"), exe = Path.Combine(work, "uv.exe");
            download(Uv, zip);
            Verify(zip, UvArchive);
            ExtractTool(zip, "uv.exe", exe, 40 * 1024 * 1024);
            Verify(exe, UvBinary);
            File.Move(exe, tool);
        }
        Verify(tool, UvBinary);
        return tool;
    }

    static void Unpack(string archive, string sha, string dest)
    {
        string prefix = "Instagram-Reels-Parser-" + sha + "/";
        string[] required = { "pyproject.toml", "uv.lock", "README.md", "LICENSE", ".python-version", Package };
        using var zip = ZipFile.OpenRead(archive);
        long left = 64 * 1024 * 1024;
        foreach (var file in zip.Entries)
        {
            if (!file.FullName.StartsWith(prefix, StringComparison.Ordinal))
                throw new InvalidDataException("Получен архив другой версии.");
            string name = file.FullName.Substring(prefix.Length);
            if (file.Name == "" || !(required.Contains(name) || name.StartsWith("src/reels/", StringComparison.Ordinal)))
                continue;
            // Записываем только обычные файлы. Исключаем пути к устройствам, потоки NTFS и выход из папки.
            if (name.Split('/').Any(s => !Regex.IsMatch(s, @"\A[\w.\-]+\z") || s.EndsWith(".") ||
                Regex.IsMatch(s, @"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", RegexOptions.IgnoreCase)) ||
                (file.ExternalAttributes >> 16 & 0xF000) == 0xA000 || (left -= file.Length) < 0)
                throw new InvalidDataException("Недопустимый файл в архиве программы.");
            string path = Path.Combine(dest, name);
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            file.ExtractToFile(path);
        }
        if (required.Any(f => !File.Exists(Path.Combine(dest, f))) ||
            !File.Exists(Path.Combine(dest, "src/reels/runtime/setup_web.py")))
            throw new InvalidDataException("Получен неполный архив Reels.");
        ExtractTool(Path.Combine(dest, Package), Launcher, Path.Combine(dest, Launcher), 1024 * 1024);
    }

    static void Execute(string folder, string program, string args)
    {
        var info = new ProcessStartInfo(Path.Combine(folder, program), args)
        {
            WorkingDirectory = folder,
            UseShellExecute = false
        };
        var env = info.EnvironmentVariables;
        foreach (var name in env.Keys.Cast<string>().ToArray())
            if (name.StartsWith("UV_", StringComparison.OrdinalIgnoreCase) ||
                name.StartsWith("PYTHON", StringComparison.OrdinalIgnoreCase) || name == "VIRTUAL_ENV")
                env.Remove(name);
        env["PYTHONUTF8"] = "1";
        using var process = Process.Start(info);
        process.WaitForExit();
        if (process.ExitCode != 0)
            throw new InvalidOperationException("Ошибка запуска " + Path.GetFileName(program) +
                                                " (код " + process.ExitCode + "). Проверьте сообщения выше.");
    }

    string Folder(string id) => Path.Combine(versions, id);

    string Version(string id)
    {
        if (!Id.IsMatch(id)) return "";
        string dir = Folder(id);
        CheckPath(dir);
        string marker = Path.Combine(dir, ".ready");
        CheckPath(marker);
        if (!File.Exists(marker) || !File.Exists(Path.Combine(dir, Python)) ||
            !File.Exists(Path.Combine(dir, Launcher))) return "";
        string sha = File.ReadAllText(marker);
        return Sha.IsMatch(sha) && id.StartsWith(sha.Substring(0, 12) + ".", StringComparison.Ordinal) ? sha : "";
    }

    void Activate(string id, string work)
    {
        string sha = Version(id);
        if (sha == "") throw new InvalidDataException("Версия не готова к запуску.");
        string pending = Path.Combine(work, "active");
        File.WriteAllLines(pending, new[] { id, current });
        if (File.Exists(active)) File.Replace(pending, active, null);
        else File.Move(pending, active);
        previous = current;
        current = id;
        Console.WriteLine("Активная версия Reels — " + sha.Substring(0, 12));
    }

    void Update(string work)
    {
        Console.WriteLine("Проверяем обновления Reels на GitHub…");
        string head = Path.Combine(work, "latest");
        download(Latest, head);
        string sha = File.ReadAllText(head).Trim();
        if (!Sha.IsMatch(sha)) throw new InvalidDataException("Не удалось узнать версию Reels.");
        if (sha == Version(current) || sha == Version(previous)) return;

        Console.WriteLine("Загружаем Reels " + sha.Substring(0, 12) + "…");
        string archive = Path.Combine(work, "source.zip");
        download("https://codeload.github.com/" + Repo + "/zip/" + sha, archive);
        // Виртуальное окружение привязано к полному пути. Готовим версию на месте.
        string id = sha.Substring(0, 12) + "." + RandomName(), dest = Folder(id);
        CheckPath(dest);
        if (Directory.Exists(dest)) throw new IOException("Папка версии уже занята.");
        Directory.CreateDirectory(dest);
        try
        {
            Unpack(archive, sha, dest);
            string uv = PrepareUv(work);
            Console.WriteLine("Готовим Python 3.13 и библиотеки. Первая установка займёт несколько минут…");
            Execute(dest, uv, "sync --link-mode copy --no-config --locked --managed-python --python 3.13 --no-dev --no-editable --extra probe --extra media");
            Execute(dest, Python, Check);
            File.WriteAllText(Path.Combine(dest, ".ready"), sha);
            Activate(id, work);
        }
        finally
        {
            if (current != id) Remove(dest);
        }
    }

    // IShellLinkW сохраняет пути на кириллице и при другой системной кодировке.
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    class ShellLink { }

    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, IntPtr data, int flags);
        void GetIDList(out IntPtr list);
        void SetIDList(IntPtr list);
        void GetDescription(IntPtr text, int size);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory(IntPtr path, int size);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments(IntPtr args, int size);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
        void GetHotkey(out short key);
        void SetHotkey(short key);
        void GetShowCmd(out int command);
        void SetShowCmd(int command);
        void GetIconLocation(IntPtr path, int size, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, int reserved);
        void Resolve(IntPtr window, int flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }

    bool Shortcut()
    {
        string target = Path.Combine(Folder(current), Launcher);
        foreach (string dir in shortcuts.Where(Directory.Exists))
        {
            try
            {
                string path = Path.Combine(dir, "Запустить Reels.lnk");
                CheckPath(path);
                if (File.Exists(path))
                {
                    var existing = (IShellLinkW)new ShellLink();
                    ((IPersistFile)existing).Load(path, 0);
                    var buffer = new StringBuilder(1024);
                    existing.GetPath(buffer, buffer.Capacity, IntPtr.Zero, 4);
                    string old = buffer.ToString();
                    string id = Path.GetFileName(Path.GetDirectoryName(old));
                    if (String.IsNullOrEmpty(id) || Version(id) == "" ||
                        !String.Equals(old, Path.Combine(Folder(id), Launcher), StringComparison.OrdinalIgnoreCase))
                        continue;
                }
                var link = (IShellLinkW)new ShellLink();
                link.SetPath(target);
                link.SetWorkingDirectory(root);
                ((IPersistFile)link).Save(path, true);
                Console.WriteLine("Для следующего запуска откройте «" + path + "».");
                return true;
            }
            catch (Exception e)
            {
                Console.Error.WriteLine("Не удалось создать ярлык в «" + dir + "». " + e.Message);
            }
        }
        Console.Error.WriteLine("Ярлык недоступен. Для следующего запуска используйте Install Reels.exe.");
        return false;
    }

    public void Run(bool rollback, bool check)
    {
        string data = Environment.GetEnvironmentVariable("REELS_HOME");
        if (!String.IsNullOrEmpty(data) && (Path.GetFullPath(data).TrimEnd('\\') + "\\")
            .StartsWith(root + "\\", StringComparison.OrdinalIgnoreCase))
            throw new ArgumentException("Укажите каталог данных вне папки установки программы.");
        string lockPath = Path.Combine(root, "install.lock");
        foreach (var path in new[] { root, versions, active, lockPath }) CheckPath(path);
        Directory.CreateDirectory(versions);
        using var guard = new FileStream(lockPath, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        string work = Path.Combine(root, ".install." + RandomName());
        if (Directory.Exists(work)) throw new IOException("Временная папка уже занята.");
        Directory.CreateDirectory(work);
        try
        {
            current = previous = "";
            if (File.Exists(active))
            {
                string[] lines = File.ReadAllLines(active);
                if (lines.Length != 2) throw new InvalidDataException("Не удалось прочитать список версий Reels.");
                if (Version(lines[0]) != "") current = lines[0];
                if (Version(lines[1]) != "") previous = lines[1];
                if (current == "") { current = previous; previous = ""; }
            }
            string old = previous;
            if (rollback)
            {
                if (previous == "") throw new InvalidOperationException("Предыдущая версия не найдена.");
                Execute(Folder(previous), Python, Check);
                Activate(previous, work);
            }
            else
            {
                try { Update(work); }
                catch (Exception e) when (current != "")
                {
                    Console.Error.WriteLine(e.Message);
                    Console.Error.WriteLine("Обновление недоступно. Запускаем последнюю рабочую версию.");
                }
            }
            if (Shortcut() && old != "" && old != previous && old != current && Version(old) != "")
                Remove(Folder(old));
        }
        finally { Remove(work); }
        Execute(Folder(current), Python, check ? Check : "-X utf8 -I -m reels setup");
    }

    [STAThread]
    static int Main(string[] args)
    {
        Console.OutputEncoding = new UTF8Encoding(false);
        try
        {
            if (args.Length > 1 || (args.Length == 1 && args[0] != "--rollback" && args[0] != "--check"))
                throw new ArgumentException("Поддерживаются только --rollback и --check.");
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (local == "") throw new IOException("Не найдена личная папка приложений.");
            string[] shortcuts = { Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
                                   Environment.GetFolderPath(Environment.SpecialFolder.Programs) };
            if (!args.Contains("--check") && !new[] { local, Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                    Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86) }
                .Any(dir => File.Exists(Path.Combine(dir, @"Google\Chrome\Application\chrome.exe"))))
                throw new FileNotFoundException("Установите Google Chrome с https://www.google.com/chrome/ и запустите Reels ещё раз.");
            Console.CancelKeyPress += (_, e) => e.Cancel = true; // Ctrl+C получит и дочерний мастер.
            new Installer(Path.Combine(local, "ReelsApp"), shortcuts, Download)
                .Run(args.Contains("--rollback"), args.Contains("--check"));
            return 0;
        }
        catch (Exception e)
        {
            Console.Error.WriteLine("Не удалось запустить Reels. " + e.Message);
            if (!Console.IsInputRedirected && !args.Contains("--check"))
            {
                Console.WriteLine("Если уже открыто окно Reels, закройте его. Для выхода нажмите Enter.");
                Console.ReadLine();
            }
            return 1;
        }
    }
}
