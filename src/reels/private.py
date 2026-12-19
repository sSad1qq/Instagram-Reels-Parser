"""Личные данные владельца. Проверки ACL Windows и прав POSIX."""

import os
import stat
import sys
from pathlib import Path

if sys.platform == "win32":
    from ctypes import c_int32
    from importlib import import_module

    nt = import_module("ntsecuritycon")
    api = import_module("win32api")
    security = import_module("win32security")
    _error = import_module("pywintypes").error

    def _user() -> object:
        token = security.OpenProcessToken(api.GetCurrentProcess(), nt.TOKEN_QUERY)
        try:
            return security.GetTokenInformation(token, security.TokenUser)[0]
        finally:
            token.Close()

    def _private_acl(path: Path) -> bool:
        sid = security.ConvertSidToStringSid(_user())
        info = security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION
        descriptor = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, info)
        if (
            descriptor is None
            or security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) != sid
        ):
            return False
        acl = descriptor.GetSecurityDescriptorDacl()
        if acl is None:  # NULL DACL разрешает доступ всем.
            return False
        user_access = False
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            kind, flags = ace[0]
            if kind != nt.ACCESS_ALLOWED_ACE_TYPE:
                return False
            trustee = security.ConvertSidToStringSid(ace[2])
            # ОС может добавить SYSTEM и локальных администраторов при наследовании.
            if trustee not in (sid, "S-1-5-18", "S-1-5-32-544"):
                return False
            if trustee == sid and not flags & nt.INHERIT_ONLY_ACE and ace[1] & nt.FILE_READ_DATA:
                user_access = True
        return user_access

    def _protect(path: Path, directory: bool) -> None:
        user = _user()
        acl = security.ACL()
        flags = nt.OBJECT_INHERIT_ACE | nt.CONTAINER_INHERIT_ACE if directory else 0
        acl.AddAccessAllowedAceEx(security.ACL_REVISION_DS, flags, nt.FILE_ALL_ACCESS, user)
        info = (
            security.OWNER_SECURITY_INFORMATION
            | security.DACL_SECURITY_INFORMATION
            | security.PROTECTED_DACL_SECURITY_INFORMATION
        )
        # В pywin32 параметр SECURITY_INFORMATION читается как знаковый Windows long.
        security.SetNamedSecurityInfo(
            str(path), security.SE_FILE_OBJECT, c_int32(info).value, user, None, acl, None
        )
        if not _private_acl(path):
            raise ValueError("Не удалось ограничить доступ к личным данным. Используйте NTFS.")

    def _permitted(path: Path, info: os.stat_result, allow_read: bool) -> bool:
        try:
            return _private_acl(path)
        except _error:
            return False

    def _set_mode(path: Path, directory: bool, fd: int | None) -> None:
        try:
            _protect(path, directory)
        except _error:
            raise ValueError("Не удалось защитить данные. Проверьте права на NTFS.") from None

else:

    def _permitted(path: Path, info: os.stat_result, allow_read: bool) -> bool:
        mask = 0o022 if allow_read else 0o077
        return info.st_uid == os.getuid() and not info.st_mode & mask

    def _set_mode(path: Path, directory: bool, fd: int | None) -> None:
        mode = 0o700 if directory else 0o600
        if fd is None:
            path.chmod(mode)
        else:
            os.fchmod(fd, mode)


def is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def is_private(path: Path, *, directory: bool = False, allow_read: bool = False) -> bool:
    """На POSIX настройки без секретов могут разрешать чтение другим пользователям."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if not check(info.st_mode) or is_link(path):
        return False
    return _permitted(path, info, allow_read)


def make_private(path: Path, *, directory: bool = False, fd: int | None = None) -> None:
    """Вызывать только для нового объекта, до записи личных данных."""
    if is_link(path) or not (path.is_dir() if directory else path.is_file()):
        raise ValueError("Для личных данных нужен обычный файл или каталог без ссылки")
    _set_mode(path, directory, fd)


def private_mkdir(path: Path, *, parents: bool = False, exist_ok: bool = False) -> None:
    """Не переписываем права уже существующих каталогов."""
    if is_link(path):
        raise ValueError("Каталог личных данных не должен быть ссылкой")
    try:
        path.mkdir(mode=0o700, parents=parents)
    except FileExistsError:
        if not exist_ok or not path.is_dir() or is_link(path):
            raise
        if os.name == "nt" and not is_private(path, directory=True):
            raise ValueError("Нужен каталог с доступом только для своей учётной записи") from None
    else:
        if os.name == "nt":
            make_private(path, directory=True)
