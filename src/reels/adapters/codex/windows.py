"""Ограниченный дочерний процесс Codex на Windows. Требует NTFS и pywin32."""

import os
import subprocess
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any
from uuid import uuid4

from reels.application.judge import ExecutionError
from reels.private import is_link, is_private, make_private

if os.name == "nt":
    api = import_module("win32api")
    process = import_module("win32process")
    security = import_module("win32security")
    job = import_module("win32job")
    event = import_module("win32event")
    nt = import_module("ntsecuritycon")
    crt = import_module("msvcrt")
    win_types = import_module("pywintypes")
    win_error = win_types.error
    service = import_module("win32service")

_RESTRICTED_CODE = "S-1-5-12"


def _grant(path: Path, sid: Any, *, directory: bool) -> None:
    # Дополняем ACL только нового исполняемого файла и временных папок этого вызова.
    # ACL базы, привязок пользователя и основного профиля Chrome не меняются.
    if not is_private(path, directory=directory):
        raise ExecutionError
    info = security.DACL_SECURITY_INFORMATION
    obj = security.SE_FILE_OBJECT
    acl = security.GetNamedSecurityInfo(str(path), obj, info).GetSecurityDescriptorDacl()
    flags = nt.OBJECT_INHERIT_ACE | nt.CONTAINER_INHERIT_ACE if directory else 0
    mask = nt.FILE_ALL_ACCESS if directory else (nt.FILE_GENERIC_READ | nt.FILE_GENERIC_EXECUTE)
    acl.AddAccessAllowedAceEx(security.ACL_REVISION_DS, flags, mask, sid)
    security.SetNamedSecurityInfo(str(path), obj, info, None, None, acl, None)


def allow_execution(path: Path) -> None:
    """Разрешаем запуск проверенного публичного exe, не давая права его изменить."""
    try:
        _grant(path, security.ConvertStringSidToSid(_RESTRICTED_CODE), directory=False)
    except (win_error, ExecutionError):
        raise ValueError("Не удалось настроить права запуска Codex на NTFS.") from None


def _restricted(work: Path, session: Path) -> Any:
    # Две проверки доступа. Вторая не содержит SID владельца личной базы.
    access = nt.TOKEN_DUPLICATE | nt.TOKEN_QUERY | nt.TOKEN_ASSIGN_PRIMARY
    source = security.OpenProcessToken(api.GetCurrentProcess(), access)
    try:
        ids = ["S-1-1-0", "S-1-5-11", "S-1-5-32-545", _RESTRICTED_CODE]
        restrict = [(security.ConvertStringSidToSid(value), 0) for value in ids]
        groups = security.GetTokenInformation(source, security.TokenGroups)
        logon = next((s for s, attrs in groups if attrs & 0xC0000000 == 0xC0000000), None)
        if logon is None:
            raise ExecutionError("У сеанса Windows отсутствует идентификатор входа.")
        restrict.append((logon, 0))
        for folder in (work, session):
            _grant(folder, logon, directory=True)
        return security.CreateRestrictedToken(
            source, 1, None, None, restrict
        )  # DISABLE_MAX_PRIVILEGE
    finally:
        source.Close()


def _start(
    token: Any, args: list[str], env: dict[str, str], work: Path, startup: Any, timeout: int
) -> int:
    group = job.CreateJobObject(None, "Local\\Reels-Codex-" + uuid4().hex)
    try:
        kind = job.JobObjectExtendedLimitInformation
        limits = job.QueryInformationJobObject(group, kind)
        basic = limits["BasicLimitInformation"]
        basic["LimitFlags"] = (
            job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        )
        basic["ActiveProcessLimit"] = 1  # Не разрешаем запуск оболочки и других процессов.
        job.SetInformationJobObject(group, kind, limits)
        # CREATE_NO_WINDOW создаёт консоль, недоступную ограниченному токену.
        # У CLI уже есть все три потока. Дополнительная консоль ему не нужна.
        flags = 0x8 | 0x400 | 0x4  # DETACHED_PROCESS, UNICODE_ENVIRONMENT, SUSPENDED
        child, thread, _, _ = process.CreateProcessAsUser(
            token,
            args[0],
            subprocess.list2cmdline(args),
            None,
            None,
            True,
            flags,
            env,
            str(work),
            startup,
        )
        try:
            job.AssignProcessToJobObject(group, child)
            process.ResumeThread(thread)
            if event.WaitForSingleObject(child, timeout * 1000) != event.WAIT_OBJECT_0:
                raise ExecutionError
            return int(process.GetExitCodeProcess(child))
        except BaseException:
            api.TerminateProcess(child, 1)
            event.WaitForSingleObject(child, 5000)
            raise
        finally:
            thread.Close()
            child.Close()
    finally:
        group.Close()


def _execute(
    token: Any, args: list[str], env: dict[str, str], work: Path, prompt: bytes, timeout: int
) -> tuple[int, bytes, bytes]:
    with ExitStack() as stack:
        stack.callback(token.Close)
        stdin, stdout, stderr = [stack.enter_context(TemporaryFile(dir=work)) for _ in range(3)]
        stdin.write(prompt)
        stdin.seek(0)
        # Даже консольной программе Windows нужен рабочий стол для инициализации DLL.
        # Передаём отдельный дескриптор, не меняя доступ к рабочему столу владельца.
        station = service.GetProcessWindowStation()
        station_name = service.GetUserObjectInformation(station, 2)  # UOI_NAME
        access = 0x0001 | 0x0002 | 0x0020  # ENUMDESKTOPS, READATTRIBUTES, ACCESSGLOBALATOMS
        inherited = service.OpenWindowStation(station_name, True, access)
        stack.callback(inherited.CloseWindowStation)
        attributes = win_types.SECURITY_ATTRIBUTES()
        attributes.bInheritHandle = True
        name = "Reels-" + uuid4().hex
        desktop = service.CreateDesktop(name, 0, 0x02000000, attributes)  # MAXIMUM_ALLOWED
        stack.callback(desktop.CloseDesktop)
        startup = process.STARTUPINFO()
        startup.lpDesktop = station_name + "\\" + name
        startup.dwFlags = 0x100  # STARTF_USESTDHANDLES
        handles = []
        own = api.GetCurrentProcess()
        for stream in (stdin, stdout, stderr):
            raw = crt.get_osfhandle(stream.fileno())
            handle = api.DuplicateHandle(own, raw, own, 0, True, 2)  # DUPLICATE_SAME_ACCESS
            stack.callback(handle.Close)
            handles.append(handle)
        startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
        code = _start(token, args, env, work, startup, timeout)
        stdout.seek(0)
        stderr.seek(0)
        return code, stdout.read(), stderr.read()


def run(
    root: Path, work: Path, args: list[str], env: dict[str, str], prompt: bytes, *, login: bool
) -> tuple[int, bytes, bytes]:
    """Доступ только к временной копии авторизации. Нет запуска без ограничений при сбое."""
    home = Path(env["CODEX_HOME"])
    auth = home / "auth.json"
    if not is_private(root, directory=True) or not is_private(home, directory=True):
        raise ExecutionError
    if not is_private(auth):
        return 1, b"", b"ERROR: not logged in"
    stage = "профиль"
    try:
        with TemporaryDirectory(dir=work.parent) as temp:
            session = Path(temp)
            make_private(session, directory=True)
            data = auth.read_bytes()
            copy = session / "auth.json"
            copy.write_bytes(data)
            stage = "токен Windows"
            token = _restricted(work, session)
            stage = "запуск"
            result = _execute(
                token, args, {**env, "CODEX_HOME": temp}, work, prompt, 15 if login else 120
            )
            # Если CLI обновил авторизацию, сохраняем её без изменения прав профиля.
            if not login and not result[0] and copy.is_file() and not is_link(copy):
                refreshed = copy.read_bytes()
                stage = "обновление входа"
                if (
                    refreshed
                    and refreshed != data
                    and is_private(auth)
                    and auth.read_bytes() == data
                ):
                    with TemporaryDirectory(dir=home) as pending:
                        path = Path(pending) / "auth.json"
                        with path.open("xb") as out:
                            make_private(path, fd=out.fileno())
                            out.write(refreshed)
                        path.replace(auth)
            return result
    except (OSError, ValueError, win_error) as exc:
        # Не выдаём пути и содержимое профиля в сообщениях системных функций.
        code = getattr(exc, "winerror", None)
        raise ExecutionError(f"Codex, {stage}, код Windows {code}") from None
